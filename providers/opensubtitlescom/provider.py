"""OpenSubtitles.com provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import io
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROVIDER_ID = "opensubtitlescom"
DEFAULT_HOST = "api.opensubtitles.com"
# OpenSubtitles.com gates API access on a registered User-Agent and returns
# 403 "You cannot consume this service" for unregistered ones. Match the
# proven Bazarr-ecosystem consumer UA (honoring SZ_USER_AGENT like the native
# subliminal_patch provider) so login is accepted.
USER_AGENT = os.environ.get("SZ_USER_AGENT", "Sub-Zero/2")
# Shared Bazarr-ecosystem OpenSubtitles.com API consumer key - the same built-in key
# the native (shipped) provider uses (bazarr app/get_providers.py). Users only supply a
# username + password; the API key is intentionally NOT user-configurable (no api_key
# config field), matching the native provider and avoiding consumer-key confusion (and
# ignoring any leftover api_key value a user may have pasted before).
DEFAULT_API_KEY = "s38zmzVlW7IlYruWi7mHwDYl2SfMQoC1"
HTTP_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 1 * 1024 * 1024
# Transport-level retry for transient network failures (connection reset, DNS,
# timeouts, 5xx, 429). Non-transient failures (4xx other than 429, auth, parse)
# propagate on the first occurrence. Upstream subliminal uses a similar 3-try
# RetryingSession/ProviderRetryMixin.
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8
TOKEN_TTL_SECONDS = 12 * 60 * 60
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
# Format we always ask the OpenSubtitles.com download endpoint to convert to.
DOWNLOAD_SUB_FORMAT = "srt"
_EP_PATTERN = re.compile(
    r"(?:^|[^a-z0-9])(?:s0*(\d{1,2})[._\-\s]*e0*(\d{1,3})|(\d{1,2})x0*(\d{1,3})|ep?0*(\d{1,3}))(?!\d)",
    re.I,
)
_FORCED_MEMBER_RE = re.compile(r"(?:^|/)forced(?:subs?)?(?=/|$)|[._\-\s\[(]forced(?:subs?)?(?:$|[._\-\s\])])", re.I)

ALPHA3_TO_API = {
    "abk": "ab",
    "afr": "af",
    "amh": "am",
    "ara": "ar",
    "arg": "an",
    "asm": "as",
    "aze": "az-az",
    "hye": "hy",
    "ast": "at",
    "eus": "eu",
    "bel": "be",
    "ben": "bn",
    "bos": "bs",
    "bre": "br",
    "bul": "bg",
    "mya": "my",
    "cat": "ca",
    "cnr": "me",
    "zho": "zh-CN",
    "ces": "cs",
    "cym": "cy",
    "dan": "da",
    "nld": "nl",
    "eng": "en",
    "epo": "eo",
    "est": "et",
    "fin": "fi",
    "fra": "fr",
    "gla": "gd",
    "gle": "ga",
    "kat": "ka",
    "deu": "de",
    "glg": "gl",
    "ell": "el",
    "heb": "he",
    "hin": "hi",
    "hrv": "hr",
    "hun": "hu",
    "ibo": "ig",
    "ina": "ia",
    "isl": "is",
    "ind": "id",
    "ita": "it",
    "jpn": "ja",
    "kan": "kn",
    "kaz": "kk",
    "khm": "km",
    "kor": "ko",
    "kur": "ku",
    "lav": "lv",
    "lit": "lt",
    "ltz": "lb",
    "mkd": "mk",
    "mal": "ml",
    "mar": "mr",
    "msa": "ms",
    "mni": "ma",
    "mon": "mn",
    "nav": "nv",
    "nep": "ne",
    "nor": "no",
    "oci": "oc",
    "ori": "or",
    "fas": "fa",
    "pol": "pl",
    "por": "pt-PT",
    "pus": "ps",
    "rus": "ru",
    "sat": "sx",
    "srp": "sr",
    "snd": "sd",
    "sin": "si",
    "slk": "sk",
    "slv": "sl",
    "sme": "se",
    "som": "so",
    "spa": "es",
    "sqi": "sq",
    "swa": "sw",
    "swe": "sv",
    "syr": "sy",
    "tam": "ta",
    "tat": "tt",
    "tel": "te",
    "tet": "tm-td",
    "tgl": "tl",
    "tha": "th",
    "tuk": "tk",
    "tur": "tr",
    "ukr": "uk",
    "urd": "ur",
    "uzb": "uz",
    "vie": "vi",
    "ron": "ro",
}
API_TO_ALPHA3 = {value.lower(): key for key, value in ALPHA3_TO_API.items()}
API_TO_ALPHA3.update({"ea": "spa", "me": "cnr", "pt-br": "por", "pt-pt": "por", "zh-cn": "zho", "zh-tw": "zho", "ze": "zho"})
NON_ALNUM_RE = re.compile(r"[\W_]+")
# Search params that scope a /subtitles query to a specific title. Episode and
# season numbers only narrow an already scoped parent, so they do not count.
MEDIA_SCOPE_KEYS = {"imdb_id", "parent_imdb_id", "tmdb_id", "parent_tmdb_id", "parent_feature_id", "id"}
MAX_FEATURE_QUERIES = 4


class RateLimited(RuntimeError):
    pass


class DownloadLimitExceeded(RuntimeError):
    pass


class AuthenticationRequired(ValueError):
    pass


def sanitize_external_id(external_id):
    if external_id is None:
        return None
    value = str(external_id).strip().lower()
    if value.startswith("tt"):
        value = value[2:]
    value = value.lstrip("0") or "0"
    return int(value)


def api_language_code(language):
    if not language:
        return None
    alpha3 = str(language.get("alpha3") if isinstance(language, dict) else language or "").strip()
    alpha2 = language.get("alpha2") if isinstance(language, dict) else None
    country = (language.get("country") if isinstance(language, dict) else None) or ""
    if not country and isinstance(language, dict):
        country = language.get("country_alpha2") or ""
    if not country and "-" in alpha3:
        alpha3, country = alpha3.split("-", 1)
    alpha3 = alpha3.lower()
    country = str(country).upper()
    if alpha3 == "por" and country.upper() == "BR":
        return "pt-BR"
    if alpha3 == "spa" and country.upper() == "MX":
        return "ea"
    if alpha3 == "srp" and country.upper() == "ME":
        return "me"
    if alpha3 == "zho":
        if country.upper() == "TW":
            return "zh-TW"
        return "zh-CN"
    if alpha2 and not alpha3:
        return str(alpha2).lower()
    return ALPHA3_TO_API.get(alpha3)


def language_payload_from_api_code(api_code, hearing_impaired=False, forced=False, requested_languages=None):
    code = str(api_code or "").strip()
    lower = code.lower()
    alpha3 = API_TO_ALPHA3.get(lower, lower)
    payload = {
        "alpha3": alpha3,
        "alpha2": _alpha2_for_alpha3(alpha3, lower),
        "hi": bool(hearing_impaired),
        "forced": bool(forced),
    }
    if lower == "ea":
        payload["country_alpha2"] = "MX"
    elif lower == "pt-br":
        payload["country_alpha2"] = "BR"
    elif lower == "zh-tw":
        payload["country_alpha2"] = "TW"
    elif lower == "me":
        matching_requests = [
            language for language in requested_languages or []
            if isinstance(language, dict) and api_language_code(language) == "me"
            and bool(language.get("hi")) == bool(hearing_impaired)
            and bool(language.get("forced")) == bool(forced)
        ]
        requested_alpha3 = {str(language.get("alpha3") or "").strip().lower() for language in matching_requests}
        # Keep accepted legacy requests contract-compatible without changing cnr profiles.
        if "cnr" not in requested_alpha3 and requested_alpha3 & {"srp", "srp-me"}:
            payload.update(alpha3="srp", alpha2="sr", country_alpha2="ME")
    # pt-PT and zh-CN match the host's unqualified base-language profiles.
    return payload


# OpenSubtitles.com ships a few custom two-letter codes that are not valid
# ISO-639-1 language codes (e.g. "ea" for Mexican Spanish, "me" for Montenegrin,
# "ze" for bilingual Chinese). Montenegrin has no ISO-639-1 equivalent.
CUSTOM_API_ALPHA2 = {
    "ea": "es",
    "me": None,
    "ze": "zh",
}


def _alpha2_for_alpha3(alpha3, api_code=None):
    lower = str(api_code or "").lower()
    if lower in CUSTOM_API_ALPHA2:
        return CUSTOM_API_ALPHA2[lower]
    if api_code and len(api_code) == 2:
        return api_code
    for key, value in ALPHA3_TO_API.items():
        if key == alpha3 and len(value) == 2:
            return value
    if alpha3 == "por":
        return "pt"
    if alpha3 == "zho":
        return "zh"
    if alpha3 == "spa":
        return "es"
    if alpha3 == "srp":
        return "sr"
    return None


def _requested_language_codes(languages):
    codes = []
    for language in languages or []:
        code = api_language_code(language)
        if code and code not in codes:
            codes.append(code)
    return sorted(codes, key=lambda item: item.lower())


def _requested_language_variants(languages):
    variants = {}
    for language in languages or []:
        code = api_language_code(language)
        if not code:
            continue
        hi = bool((language or {}).get("hi")) if isinstance(language, dict) else False
        forced = bool((language or {}).get("forced")) if isinstance(language, dict) else False
        variants.setdefault(code.lower(), set()).add((hi, forced))
    return variants


def _all_requested(languages, flag):
    values = [bool((item or {}).get(flag)) for item in languages or [] if isinstance(item, dict)]
    return bool(values) and all(values)


def _any_requested(languages, flag):
    return any(bool((item or {}).get(flag)) for item in languages or [] if isinstance(item, dict))


def is_real_forced(attributes):
    return bool((attributes or {}).get("foreign_parts_only")) and not bool((attributes or {}).get("hearing_impaired"))


class OpenSubtitlesComProvider:
    def __init__(self):
        self.token = None
        self.base_host = DEFAULT_HOST
        self.token_started = 0

    def search(self, video, languages, config):
        config = dict(config or {})
        self._require_config(config)
        language_codes = _requested_language_codes(languages)
        if not language_codes:
            return []
        self._ensure_login(config)
        video = video or {}
        params = self._build_search_params(video, languages, language_codes, config)
        if not params:
            return []
        result = self._with_auth_retry(
            lambda: self._http_get_json(
                self._api_url("subtitles"),
                params,
                self._search_headers(config),
                timeout=HTTP_TIMEOUT_SECONDS,
            ),
            config,
        )
        attempted_scopes = [params]
        if not (result.get("data") or []) and any(key == "moviehash" for key, _value in params):
            params_no_hash = [(key, value) for key, value in params if key != "moviehash"]
            if any(key in MEDIA_SCOPE_KEYS for key, _value in params_no_hash):
                params = params_no_hash
                attempted_scopes = [params]
                result = self._with_auth_retry(
                    lambda: self._http_get_json(
                        self._api_url("subtitles"),
                        params,
                        self._search_headers(config),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    ),
                    config,
                )
        if not (result.get("data") or []):
            tmdb_fallback_params = self._tmdb_fallback_params(video, params)
            if tmdb_fallback_params:
                params = tmdb_fallback_params
                attempted_scopes.append(params)
                result = self._with_auth_retry(
                    lambda: self._http_get_json(
                        self._api_url("subtitles"),
                        params,
                        self._search_headers(config),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    ),
                    config,
                )
        if not (result.get("data") or []):
            feature_fallback_params = self._feature_fallback_params(video, params, config)
            if feature_fallback_params:
                params = feature_fallback_params
                attempted_scopes.append(params)
                result = self._with_auth_retry(
                    lambda: self._http_get_json(
                        self._api_url("subtitles"),
                        params,
                        self._search_headers(config),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    ),
                    config,
                )
        results = self._results_from_response(video, languages, result, config)
        if not results:
            seen_absolute = set()
            for scope_params in attempted_scopes:
                absolute_params = self._absolute_search_params(video, scope_params, config)
                if not absolute_params:
                    continue
                absolute_key = tuple(absolute_params)
                if absolute_key in seen_absolute:
                    continue
                seen_absolute.add(absolute_key)
                fallback_result = self._with_auth_retry(
                    lambda ap=absolute_params: self._http_get_json(
                        self._api_url("subtitles"),
                        ap,
                        self._search_headers(config),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    ),
                    config,
                )
                resolved_numbering = (1, _positive_int(video.get("absolute_episode")))
                results = self._results_from_response(
                    video,
                    languages,
                    fallback_result,
                    config,
                    resolved_numbering=resolved_numbering,
                )
                if results:
                    break
        return results

    def _absolute_search_params(self, video, params, config):
        if video.get("kind") != "episode":
            return []
        absolute_episode = _positive_int(video.get("absolute_episode"))
        if absolute_episode is None:
            return []
        season_number = _int_or_none(video.get("season"))
        episode_number = _int_or_none(video.get("episode"))
        if season_number == 1 and episode_number == absolute_episode:
            return []

        fallback_params = [
            (key, value)
            for key, value in params
            if key not in {"moviehash", "season_number", "episode_number", "imdb_id"}
        ]
        has_parent_scope = any(
            key in {"parent_imdb_id", "parent_tmdb_id", "parent_feature_id"} for key, _value in fallback_params
        )
        if not has_parent_scope:
            series_imdb_id = _imdb_id(video.get("series_imdb_id"))
            series_tmdb_id = _positive_int(video.get("series_tmdb_id"))
            if series_imdb_id:
                fallback_params.append(("parent_imdb_id", series_imdb_id))
            elif series_tmdb_id:
                fallback_params.append(("parent_tmdb_id", series_tmdb_id))
            else:
                title_id = self._search_title_id(video, config, episode=True)
                if title_id is None:
                    return []
                fallback_params.append(("parent_feature_id", title_id))

        fallback_params.append(("season_number", 1))
        fallback_params.append(("episode_number", absolute_episode))
        return sorted(fallback_params, key=lambda item: item[0])

    def _tmdb_fallback_params(self, video, params):
        param_keys = {key for key, _value in params}
        if video.get("kind") == "episode":
            series_tmdb_id = _positive_int(video.get("series_tmdb_id"))
            if not series_tmdb_id or "parent_tmdb_id" in param_keys or "parent_imdb_id" not in param_keys:
                return []
            next_params = [
                (key, value)
                for key, value in params
                if key not in {"moviehash", "parent_imdb_id", "imdb_id"}
            ]
            next_params.append(("parent_tmdb_id", series_tmdb_id))
            return sorted(next_params, key=lambda item: item[0])
        if video.get("kind") == "movie":
            tmdb_id = _positive_int(video.get("tmdb_id"))
            if not tmdb_id or "tmdb_id" in param_keys or "imdb_id" not in param_keys:
                return []
            next_params = [
                (key, value)
                for key, value in params
                if key not in {"moviehash", "imdb_id"}
            ]
            next_params.append(("tmdb_id", tmdb_id))
            return sorted(next_params, key=lambda item: item[0])
        return []

    def _feature_fallback_params(self, video, params, config):
        param_keys = {key for key, _value in params}
        if param_keys & {"id", "parent_feature_id", "imdb_id", "parent_imdb_id"}:
            return []
        episode = video.get("kind") == "episode"
        if video.get("kind") not in {"movie", "episode"}:
            return []
        title_id = self._search_title_id(video, config, episode=episode)
        if title_id is None:
            return []
        next_params = [
            (key, value)
            for key, value in params
            if key not in {"moviehash", "tmdb_id", "parent_tmdb_id"}
        ]
        next_params.append(("parent_feature_id" if episode else "id", title_id))
        return sorted(next_params, key=lambda item: item[0])

    def _build_search_params(self, video, languages, language_codes, config):
        params = [("languages", ",".join(language_codes))]
        moviehash = _moviehash(video) if _bool_config(config, "use_hash", True) else None
        if moviehash:
            params.append(("moviehash", moviehash))
        episode_number = _int_or_none(video.get("episode"))
        season_number = _int_or_none(video.get("season"))
        imdb_id = _imdb_id(video.get("imdb_id"))
        if video.get("kind") == "episode":
            series_imdb_id = _imdb_id(video.get("series_imdb_id"))
            series_tmdb_id = _positive_int(video.get("series_tmdb_id"))
            if imdb_id and not series_imdb_id:
                params.append(("imdb_id", imdb_id))
            elif series_imdb_id:
                params.append(("parent_imdb_id", series_imdb_id))
                if episode_number is not None:
                    params.append(("episode_number", episode_number))
                if season_number is not None:
                    params.append(("season_number", season_number))
            elif series_tmdb_id:
                params.append(("parent_tmdb_id", series_tmdb_id))
                if episode_number is not None:
                    params.append(("episode_number", episode_number))
                if season_number is not None:
                    params.append(("season_number", season_number))
            elif moviehash:
                if episode_number is not None:
                    params.append(("episode_number", episode_number))
                if season_number is not None:
                    params.append(("season_number", season_number))
            else:
                title_id = self._search_title_id(video, config, episode=True)
                if title_id is None:
                    return []
                params.append(("parent_feature_id", title_id))
                if episode_number is not None:
                    params.append(("episode_number", episode_number))
                if season_number is not None:
                    params.append(("season_number", season_number))
        elif video.get("kind") == "movie":
            tmdb_id = _positive_int(video.get("tmdb_id"))
            if imdb_id:
                params.append(("imdb_id", imdb_id))
            elif tmdb_id:
                params.append(("tmdb_id", tmdb_id))
            elif moviehash:
                pass
            else:
                title_id = self._search_title_id(video, config, episode=False)
                if title_id is None:
                    return []
                params.append(("id", title_id))
        else:
            return []
        if not _bool_config(config, "include_ai_translated", False):
            params.append(("ai_translated", "exclude"))
        if _bool_config(config, "include_machine_translated", False):
            params.append(("machine_translated", "include"))
        if _all_requested(languages, "hi"):
            params.append(("hearing_impaired", "only"))
        elif not _any_requested(languages, "hi"):
            params.append(("hearing_impaired", "exclude"))
        if _all_requested(languages, "forced"):
            params.append(("foreign_parts_only", "only"))
        return sorted(params, key=lambda item: item[0])

    def _search_title_id(self, video, config, episode=False):
        queries, all_titles = _feature_query_candidates(video, episode=episode)
        if not queries:
            return None
        wanted_year = _int_or_none(video.get("year"))
        wanted_imdb = _imdb_id(video.get("series_imdb_id") if episode else video.get("imdb_id"))
        wanted_tmdb = _positive_int(video.get("series_tmdb_id") if episode else video.get("tmdb_id"))
        wanted_types = {"movie"} if not episode else {"series", "tvshow", "tv show", "show"}
        for query in queries:
            data = self._with_auth_retry(
                lambda q=query: self._http_get_json(
                    self._api_url("features"),
                    [("query", q.lower())],
                    self._search_headers(config),
                    timeout=HTTP_TIMEOUT_SECONDS,
                ),
                config,
            )
            for item in (data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), list) else []):
                if not isinstance(item, dict):
                    continue
                attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
                feature_type = _feature_type(attrs)
                if feature_type and feature_type not in wanted_types:
                    continue
                item_imdb = _imdb_id(attrs.get("imdb_id"))
                if wanted_imdb and item_imdb and item_imdb != wanted_imdb:
                    continue
                item_tmdb = _positive_int(attrs.get("tmdb_id"))
                if wanted_tmdb and item_tmdb and item_tmdb != wanted_tmdb:
                    continue
                item_titles = {
                    str(attrs.get(field) or "").strip().lower()
                    for field in ("title", "original_title")
                    if str(attrs.get(field) or "").strip()
                }
                item_year = _int_or_none(attrs.get("year"))
                if (item_titles & all_titles) and (wanted_year is None or item_year == wanted_year):
                    feature_id = _imdb_id(item.get("id") or attrs.get("feature_id"))
                    if feature_id is not None:
                        return feature_id
        return None

    def _results_from_response(self, video, languages, result, config, resolved_numbering=None):
        if not isinstance(result, dict):
            return []
        include_ai = _bool_config(config, "include_ai_translated", False)
        include_machine = _bool_config(config, "include_machine_translated", False)
        requested_codes = {code.lower() for code in _requested_language_codes(languages)}
        requested_variants = _requested_language_variants(languages)
        wanted_feature_types = _wanted_feature_types(video.get("kind"))
        results = []
        seen = set()
        raw_items = result.get("data")
        for item in raw_items if isinstance(raw_items, list) else []:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes")
            if not isinstance(attrs, dict):
                continue
            forced = is_real_forced(attrs)
            if attrs.get("ai_translated") and not include_ai:
                continue
            if attrs.get("machine_translated") and not include_machine:
                continue
            feature_details = attrs.get("feature_details") if isinstance(attrs.get("feature_details"), dict) else {}
            feature_type = _feature_type(feature_details)
            if wanted_feature_types and feature_type and feature_type not in wanted_feature_types:
                continue
            language_code = str(attrs.get("language") or "").lower()
            if language_code not in requested_codes:
                continue
            if (bool(attrs.get("hearing_impaired")), forced) not in requested_variants.get(language_code, set()):
                continue
            files = attrs.get("files")
            if not isinstance(files, list):
                continue
            file_info = next(
                (
                    entry
                    for entry in files
                    if isinstance(entry, dict)
                    and entry.get("file_id") not in (None, "")
                    and not isinstance(entry.get("file_id"), bool)
                ),
                None,
            )
            if file_info is None:
                continue
            result_item = self._result(
                video,
                item,
                attrs,
                file_info,
                forced,
                languages,
                resolved_numbering=resolved_numbering,
            )
            if result_item["id"] in seen:
                continue
            seen.add(result_item["id"])
            results.append(result_item)
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, item, attrs, file_info, forced, languages=None, resolved_numbering=None):
        feature = attrs.get("feature_details") if isinstance(attrs.get("feature_details"), dict) else {}
        uploader = attrs.get("uploader") if isinstance(attrs.get("uploader"), dict) else {}
        language = language_payload_from_api_code(
            attrs.get("language"),
            hearing_impaired=attrs.get("hearing_impaired"),
            forced=forced,
            requested_languages=languages,
        )
        release = attrs.get("release") or file_info.get("file_name") or feature.get("movie_name") or str(item.get("id"))
        matches = derive_matches(video, attrs, feature)
        score = compute_score(matches)
        score_without_hash = compute_score([match for match in matches if match != "hash"])
        file_id = file_info["file_id"]
        subtitle_id = attrs.get("subtitle_id") or item.get("id")
        season = _int_or_none(video.get("season"))
        episode = _int_or_none(video.get("episode"))
        resolved_season, resolved_episode = _resolve_episode_numbering(
            video, feature, season, episode, resolved_numbering=resolved_numbering
        )
        provider_payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": subtitle_id,
            "file_id": file_id,
            "filename": file_info.get("file_name") or f"opensubtitlescom.{file_id}.srt",
            "language": language,
            "release_info": release,
            "season": season,
            "episode": episode,
        }
        if resolved_episode is not None:
            if resolved_season is not None:
                provider_payload["resolved_season"] = resolved_season
            provider_payload["resolved_episode"] = resolved_episode
        return {
            "provider": PROVIDER_ID,
            "id": f"opensubtitlescom-{file_id}-{language['alpha3']}",
            "language": language,
            "release_info": release,
            "filename": file_info.get("file_name") or f"opensubtitlescom.{file_id}.srt",
            "matches": matches,
            "score": score,
            "score_without_hash": score_without_hash,
            "score_out_of": 100,
            "hash_verifiable": bool(attrs.get("moviehash_match")),
            "hearing_impaired_verifiable": True,
            "hearing_impaired": bool(attrs.get("hearing_impaired")),
            # The host reads AI and machine-translation provenance from these
            # top-level fields separately.
            "ai_translated": bool(attrs.get("ai_translated")),
            "machine_translated": bool(attrs.get("machine_translated")),
            "page_link": attrs.get("url"),
            "display": {
                "source": "opensubtitles.com",
                "title": feature.get("movie_name"),
                "release": release,
                "uploader": uploader.get("name"),
                "downloads": attrs.get("download_count", 0),
                "ratings": attrs.get("ratings", 0),
                "trusted": bool(attrs.get("from_trusted")),
                "ai_translated": bool(attrs.get("ai_translated")),
                "machine_translated": bool(attrs.get("machine_translated")),
            },
            "provider_payload": provider_payload,
        }

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        self._require_config(config)
        payload = provider_payload or {}
        file_id = _int_or_none(payload.get("file_id"))
        if file_id is None:
            raise ValueError("opensubtitlescom download requires file_id")
        self._ensure_login(config)
        download_data = self._with_auth_retry(
            lambda: self._http_post_json(
                self._api_url("download"),
                {"file_id": file_id, "sub_format": DOWNLOAD_SUB_FORMAT},
                self._auth_headers(config, include_token=True),
                timeout=HTTP_TIMEOUT_SECONDS,
            ),
            config,
        )
        link = download_data.get("link") if isinstance(download_data, dict) else None
        if not link:
            raise RuntimeError("OpenSubtitles.com download response did not include link")
        link = _validate_download_link(link)
        body = self._http_get_bytes(link, {"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT_SECONDS)
        return _download_payload(body, payload, link)

    def select_archive_member(self, provider_payload, language, members, config):
        """Select the archive member for host-listed RAR/7z archives."""
        del config
        payload = dict(provider_payload or {})
        if isinstance(language, dict) and language and not payload.get("language"):
            payload["language"] = language
        try:
            member = _select_archive_member_from_entries(members or [], payload)
        except ValueError:
            return {"member": None, "decision": "reject"}
        return {"member": member, "decision": "pin"}

    def _ensure_login(self, config):
        if self.token and (time.time() - self.token_started) < TOKEN_TTL_SECONDS:
            return
        data = self._http_post_json(
            _base_api_url(DEFAULT_HOST, "login"),
            {"username": config["username"], "password": config["password"]},
            self._auth_headers(config, include_token=False),
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        token = data.get("token")
        base_url = data.get("base_url")
        if not token:
            raise RuntimeError("OpenSubtitles.com login response did not include token")
        if not base_url:
            raise RuntimeError("OpenSubtitles.com login response did not include base_url")
        self.token = token
        self.base_host = _host_from_base_url(base_url)
        self.token_started = time.time()

    def _with_auth_retry(self, operation, config):
        try:
            return operation()
        except AuthenticationRequired:
            self.token = None
            self.token_started = 0
            self._ensure_login(config)
            return operation()

    def _api_url(self, path):
        return _base_api_url(self.base_host, path)

    def _search_headers(self, config):
        include_token = bool(self.token and self.base_host.startswith("vip"))
        return self._auth_headers(config, include_token=include_token)

    def _auth_headers(self, config, include_token=False):
        headers = {
            "Accept": "application/json",
            "Api-Key": DEFAULT_API_KEY,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if include_token and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _require_config(self, config):
        # api_key is optional: blank falls back to the bundled DEFAULT_API_KEY, matching
        # the shipped provider, so a username + password alone is enough.
        for key in ("username", "password"):
            if not str((config or {}).get(key) or "").strip():
                raise ValueError(f"OpenSubtitles.com {key} is required")

    def _http_get_json(self, path, params, headers, timeout=HTTP_TIMEOUT_SECONDS):
        body = self._http_request("GET", _url_with_params(path, params), headers, timeout=timeout)
        return _decode_json(body)

    def _http_post_json(self, path, payload, headers, timeout=HTTP_TIMEOUT_SECONDS):
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        body = self._http_request("POST", path, headers, data=data, timeout=timeout)
        return _decode_json(body)

    def _http_get_bytes(self, path, headers, timeout=HTTP_TIMEOUT_SECONDS):
        return self._http_request("GET", path, headers, timeout=timeout)

    def _http_request(self, method, url, headers, data=None, timeout=HTTP_TIMEOUT_SECONDS):
        _validate_download_link(url)
        opener = getattr(self, "_opener", None)
        if opener is None:
            opener = urllib.request.build_opener(_OpenSubtitlesRedirectGuard())
            self._opener = opener
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        # Bounded retry only for transient transport failures. Everything else
        # (4xx other than 429, auth, parse) is mapped and raised on first sight.
        for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
            last_attempt = attempt >= HTTP_MAX_ATTEMPTS
            try:
                with opener.open(request, timeout=timeout) as response:
                    body = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError("OpenSubtitles.com response exceeded size limit")
                    return body
            except urllib.error.HTTPError as exc:
                try:
                    body = exc.read(MAX_ERROR_BYTES + 1)[:MAX_ERROR_BYTES]
                    retry_after = _retry_after_seconds(exc) if exc.code == 429 else None
                finally:
                    exc.close()
                # 429 and 5xx are transient: back off and retry while attempts remain.
                if exc.code == 429 and not last_attempt:
                    _sleep_for_retry(attempt, retry_after)
                    continue
                if exc.code >= 500 and not last_attempt:
                    _sleep_for_retry(attempt, None)
                    continue
                raise self._map_http_error(exc, body) from exc
            except (socket.timeout, TimeoutError) as exc:
                if last_attempt:
                    raise RuntimeError(f"OpenSubtitles.com request failed: {exc}") from exc
                _sleep_for_retry(attempt, None)
                continue
            except urllib.error.URLError as exc:
                if last_attempt:
                    raise RuntimeError(f"OpenSubtitles.com request failed: {exc.reason}") from exc
                _sleep_for_retry(attempt, None)
                continue
        # Unreachable: the loop either returns, retries, or raises on every path.
        raise RuntimeError("OpenSubtitles.com request failed after retries")

    def _map_http_error(self, exc, body):
        message = _error_message(body) or exc.reason or f"status {exc.code}"
        if exc.code in (400, 401):
            if exc.code == 401:
                return AuthenticationRequired(message)
            return ValueError(message)
        if exc.code == 406:
            return DownloadLimitExceeded(message)
        if exc.code == 410:
            return RuntimeError("OpenSubtitles.com download link expired")
        if exc.code == 429:
            return RateLimited(message)
        if exc.code >= 500:
            return RuntimeError(f"OpenSubtitles.com server error {exc.code}")
        return RuntimeError(f"OpenSubtitles.com request failed with status {exc.code}: {message}")


def _feature_query_candidates(video, episode=False):
    video = video or {}
    primary = str((video.get("series") if episode else video.get("title")) or "").strip()
    alt_field = "alternative_series" if episode else "alternative_titles"
    raw_alts = video.get(alt_field)
    seen = set()
    ordered = []
    if primary:
        ordered.append(primary)
        seen.add(primary.lower())
    if isinstance(raw_alts, (list, tuple, set)):
        alt_items = []
        for entry in raw_alts:
            text = str(entry or "").strip()
            lower = text.lower()
            if text and lower not in seen:
                seen.add(lower)
                alt_items.append(text)
        alt_items.sort(key=lambda item: 0 if any(c.isascii() and c.isalpha() for c in item) else 1)
        ordered.extend(alt_items)
    return ordered[:MAX_FEATURE_QUERIES], set(seen)


def derive_matches(video, attrs, feature):
    video = video or {}
    matches = []
    id_match = False

    def add(value):
        if value not in matches:
            matches.append(value)

    if video.get("kind") == "episode":
        add("series")
        video_season = _int_or_none(video.get("season"))
        video_episode = _int_or_none(video.get("episode"))
        feature_season = _int_or_none(feature.get("season_number"))
        feature_episode = _int_or_none(feature.get("episode_number"))
        absolute_episode = _positive_int(video.get("absolute_episode"))
        if video_season is not None and video_season == feature_season:
            add("season")
        if video_episode is not None and video_episode == feature_episode:
            add("episode")
        if (
            absolute_episode is not None
            and feature_episode == absolute_episode
            and feature_season in (None, 1)
        ):
            add("season")
            add("episode")
        series_imdb_id = _imdb_id(video.get("series_imdb_id"))
        if series_imdb_id and series_imdb_id == _imdb_id(feature.get("parent_imdb_id")):
            add("series_imdb_id")
            id_match = True
        series_tmdb_id = _positive_int(video.get("series_tmdb_id"))
        if series_tmdb_id and series_tmdb_id == _positive_int(feature.get("parent_tmdb_id")):
            add("series_tmdb_id")
            id_match = True
        episode_imdb_id = _imdb_id(video.get("imdb_id"))
        if episode_imdb_id and episode_imdb_id == _imdb_id(feature.get("imdb_id")):
            add("imdb_id")
            id_match = True
    else:
        add("title")
        movie_imdb_id = _imdb_id(video.get("imdb_id"))
        if movie_imdb_id and movie_imdb_id == _imdb_id(feature.get("imdb_id")):
            add("imdb_id")
            id_match = True
        movie_tmdb_id = _positive_int(video.get("tmdb_id"))
        if movie_tmdb_id and movie_tmdb_id == _positive_int(feature.get("tmdb_id")):
            add("tmdb_id")
            id_match = True
    video_year = _int_or_none(video.get("year"))
    feature_year = _int_or_none(feature.get("year"))
    if id_match or (video_year is not None and video_year == feature_year):
        add("year")
    if attrs.get("moviehash_match"):
        add("hash")
    release_group = str(video.get("release_group") or "").lower()
    release = str(attrs.get("release") or "").lower()
    if release_group and release_group in release:
        add("release_group")
    return matches


def compute_score(matches):
    weights = {
        "series": 20,
        "title": 25,
        "season": 15,
        "episode": 20,
        "series_imdb_id": 30,
        "series_tmdb_id": 25,
        "imdb_id": 30,
        "tmdb_id": 25,
        "year": 10,
        "hash": 35,
        "release_group": 15,
    }
    return min(100, sum(weights.get(match, 0) for match in matches))


def _is_opensubtitles_host(host):
    lowered = (host or "").lower()
    return lowered == "opensubtitles.com" or lowered.endswith(".opensubtitles.com")


def _validate_download_link(url):
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("OpenSubtitles.com URL must use http or https")
    return str(url)


class _OpenSubtitlesRedirectGuard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
            parsed = urllib.parse.urlsplit(target)
            host = (parsed.hostname or "").lower()
            port = parsed.port
            has_creds = any(req.has_header(k) for k in ("Api-key", "Authorization"))
            if has_creds:
                if (
                    parsed.scheme.lower() != "https"
                    or port not in (None, 443)
                    or parsed.username is not None
                    or parsed.password is not None
                    or not _is_opensubtitles_host(host)
                ):
                    raise ValueError("OpenSubtitles.com authenticated redirect left opensubtitles.com")
            elif parsed.scheme.lower() not in {"http", "https"} or not host:
                raise ValueError("OpenSubtitles.com download redirect must use http or https")
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def _base_api_url(host, path):
    host = _host_from_base_url(host)
    return f"https://{host}/api/v1/{str(path).lstrip('/')}"


def _host_from_base_url(value):
    text = str(value or DEFAULT_HOST).strip()
    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() != "https" or parsed.port not in (None, 443) or parsed.username is not None or parsed.password is not None:
            raise ValueError("OpenSubtitles.com base_url must use https on opensubtitles.com")
        host = (parsed.hostname or "").lower()
    else:
        candidate = text.strip("/").split("/", 1)[0]
        parsed = urllib.parse.urlsplit(f"https://{candidate}")
        if parsed.port not in (None, 443) or parsed.username is not None or parsed.password is not None:
            raise ValueError("OpenSubtitles.com base_url must use https on opensubtitles.com")
        host = (parsed.hostname or "").lower()
    if not _is_opensubtitles_host(host):
        raise ValueError("OpenSubtitles.com base_url must stay on opensubtitles.com")
    return host


def _url_with_params(url, params):
    if not params:
        return url
    separator = "&" if urllib.parse.urlparse(url).query else "?"
    return f"{url}{separator}{urllib.parse.urlencode(params)}"


def _decode_json(body):
    try:
        parsed = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("OpenSubtitles.com returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("OpenSubtitles.com returned non-object JSON")
    return parsed


def _error_message(body):
    try:
        data = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("message") or data.get("error") or data.get("detail")


def _retry_after_seconds(exc):
    # Honor a Retry-After header on 429 responses when it is a plain delay in
    # seconds. Ignore HTTP-date forms and anything unparseable.
    headers = getattr(exc, "headers", None)
    value = headers.get("Retry-After") if headers else None
    if value is None:
        return None
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return min(seconds, RETRY_BACKOFF_CAP_SECONDS)


def _sleep_for_retry(attempt, retry_after):
    # Module-level time.sleep so tests can monkeypatch it.
    if retry_after is not None:
        delay = retry_after
    else:
        delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    time.sleep(min(delay, RETRY_BACKOFF_CAP_SECONDS))


def _bool_config(config, key, default):
    value = (config or {}).get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _moviehash(video):
    hashes = (video or {}).get("hashes") or {}
    return (
        hashes.get("opensubtitlescom")
        or hashes.get("opensubtitles")
        or (video or {}).get("moviehash")
    )


def imdb_ids_match(feature_details, video):
    """Compare applicable IMDb IDs between OpenSubtitles feature_details and video.

    Episodes match on parent_imdb_id (series) or own imdb_id; movies only match
    on their own imdb_id and never check the episode-only series ID.
    """
    if not isinstance(feature_details, dict) or not isinstance(video, dict):
        return False
    if video.get("kind") == "episode":
        series_imdb_id = _imdb_id(video.get("series_imdb_id"))
        if series_imdb_id and series_imdb_id == _imdb_id(feature_details.get("parent_imdb_id")):
            return True
    video_imdb_id = _imdb_id(video.get("imdb_id"))
    if video_imdb_id:
        return video_imdb_id == _imdb_id(feature_details.get("imdb_id"))
    return False


def _imdb_id(value):
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        parsed = sanitize_external_id(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed is not None and parsed > 0 else None


def _int_or_none(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            converted = _int_or_none(item)
            if converted is not None:
                return converted
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _positive_int(value):
    parsed = _int_or_none(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _non_negative_int(value):
    parsed = _int_or_none(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _resolve_episode_numbering(video, feature, season, episode, resolved_numbering=None):
    resolved_season = None
    resolved_episode = None
    if resolved_numbering is not None:
        resolved_season = _non_negative_int(resolved_numbering[0])
        resolved_episode = _non_negative_int(resolved_numbering[1])
    elif video.get("kind") == "episode":
        absolute_episode = _positive_int(video.get("absolute_episode"))
        feature_season = _non_negative_int(feature.get("season_number"))
        feature_episode = _non_negative_int(feature.get("episode_number"))
        if (
            absolute_episode is not None
            and feature_episode == absolute_episode
            and feature_season in (None, 1)
        ):
            resolved_season = feature_season if feature_season is not None else 1
            resolved_episode = absolute_episode
    if resolved_episode is None or (resolved_season, resolved_episode) == (season, episode):
        return None, None
    return resolved_season, resolved_episode


def _episode_targets(payload):
    targets = []
    resolved_s = _non_negative_int(payload.get("resolved_season"))
    resolved_e = _non_negative_int(payload.get("resolved_episode"))
    if resolved_e is not None:
        targets.append((resolved_s, resolved_e))
    wanted_s = _non_negative_int(payload.get("season"))
    wanted_e = _non_negative_int(payload.get("episode"))
    if wanted_e is not None and (wanted_s, wanted_e) not in targets:
        targets.append((wanted_s, wanted_e))
    abs_e = _positive_int(payload.get("absolute_episode"))
    if abs_e is not None and (1, abs_e) not in targets:
        targets.append((1, abs_e))
    return targets


def _match_episode_targets(match, targets):
    ep_num = int(match.group(2) or match.group(4) or match.group(5))
    season_str = match.group(1) or match.group(3)
    season_num = int(season_str) if season_str else None
    return any(
        ep_num == target_e
        and (season_num is None or target_s is None or season_num == target_s)
        for target_s, target_e in targets
    )


def _feature_type(attrs):
    value = str((attrs or {}).get("feature_type") or (attrs or {}).get("type") or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _wanted_feature_types(kind):
    if kind == "episode":
        return {"episode"}
    if kind == "movie":
        return {"movie"}
    return set()


def _download_payload(body, payload, link):
    payload = payload or {}
    if not body:
        raise ValueError("opensubtitlescom downloaded empty subtitle")
    if _is_html_body(body):
        raise ValueError("opensubtitlescom returned an HTML/error page instead of a subtitle")
    if zipfile.is_zipfile(io.BytesIO(body)):
        # Host-side extraction (Provider Hub v1.1+): we list the zip cheaply with stdlib
        # to pick the member, then hand the raw archive bytes back. The host extracts the
        # member and detects the encoding via Subtitle.normalize().
        member = _select_zip_member(body, payload)
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "member": member,
        }
    if _is_rar_archive(body) or _is_7z_archive(body):
        # rar/7z cannot be listed with stdlib; ask the host to list members and
        # call select_archive_member so forced filtering and both resolved and
        # seasonal episode targets behave identically to ZIP archives.
        season = _non_negative_int(payload.get("season"))
        episode = _non_negative_int(payload.get("episode"))
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "select_member": True,
            "season": season,
            "episode": episode,
        }
    # Direct, non-archive subtitle body. The API converts plain downloads to the
    # requested format, so report that instead of any stale extension from the link.
    return _content_payload(_normalize_line_endings(body), DOWNLOAD_SUB_FORMAT or _format_from_filename(link))


def _select_archive_member_from_entries(entries, payload=None):
    payload = payload or {}
    lang_info = payload.get("language")
    wants_forced = bool(lang_info.get("forced")) if isinstance(lang_info, dict) else bool(payload.get("forced"))
    targets = _episode_targets(payload)
    names = []
    for entry in entries:
        if not isinstance(entry, str):
            continue
        clean = entry.replace("\\", "/")
        if not clean or clean.endswith("/") or not _subtitle_extension(clean):
            continue
        if any(s == "__MACOSX" or s.startswith(".") for s in clean.split("/") if s):
            continue
        if not wants_forced and _FORCED_MEMBER_RE.search(clean.rsplit(".", 1)[0]):
            continue
        names.append(entry)
    if not names:
        raise ValueError("opensubtitlescom archive contains no supported subtitle files")
    if targets:
        tagged = [
            (e, m)
            for e in names
            if (p := e.replace("\\", "/"))
            and (m := _EP_PATTERN.search(p.rsplit("/", 1)[-1]) or _EP_PATTERN.search(p))
        ]
        matched = [e for e, m in tagged if _match_episode_targets(m, targets)]
        if matched:
            names = matched
        elif tagged:
            raise ValueError("opensubtitlescom archive does not match requested episode")
    names.sort(key=lambda name: (not name.lower().endswith(".srt"), len(name), name.lower()))
    return names[0]


def _select_zip_member(body, payload=None):
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        entries = archive.namelist()
    return _select_archive_member_from_entries(entries, payload)


def _is_rar_archive(body):
    return bool(body) and body[:4] == b"Rar!"


def _is_7z_archive(body):
    return bool(body) and body[:6] == b"7z\xbc\xaf\x27\x1c"


def _is_html_body(body):
    head = (body or b"")[:1024].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<?xml")) or b"<body" in head or b"<head" in head


def _subtitle_extension(name):
    lower = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower.endswith(extension):
            return extension.lstrip(".")
    return None


def _format_from_filename(filename):
    return _subtitle_extension(urllib.parse.urlparse(str(filename)).path) or "srt"


def _normalize_line_endings(body):
    return body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _content_payload(body, fmt):
    if not body:
        raise ValueError("opensubtitlescom downloaded empty subtitle")
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially a legacy codepage that never fails to decode) only reintroduces
    # mojibake. Leave encoding unset and let the host normalize.
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": False,
    }


def _content_type(fmt):
    if fmt in {"ass", "ssa"}:
        return "text/x-ssa"
    if fmt == "vtt":
        return "text/vtt"
    if fmt == "sub":
        return "text/plain"
    return "application/x-subrip"
