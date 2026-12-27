"""AltyaziDB provider for the Bazarr+ Provider Hub catalog.

AltyaziDB (https://altyazidb.com) is a Turkish and English subtitle database
with a JSON REST API authenticated via the X-API-Key header.
"""

import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile


logger = logging.getLogger(__name__)

PROVIDER_ID = "altyazidb"
SITE_URL = "https://altyazidb.com"
SERVER_URL = "https://altyazidb.com/api/v1"
USER_AGENT = "BazarrProviderHub/1.0"
HTTP_TIMEOUT_SECONDS = 30
# The API caps a search page at 20 results. Paging is deliberately shallow so
# library-wide scans stay within rate limits.
MAX_PAGES = 3
MAX_SEARCH_BYTES = 4 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
PAYLOAD_RELEASE_MAX_CHARS = 512
PAYLOAD_RELEASE_MAX_COUNT = 16
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")

# The API only indexes Turkish and English subtitles.
API_LANGUAGE_CODES = {"tur": "tr", "eng": "en"}
API_LANGUAGES = {"tr": ("tur", "tr"), "en": ("eng", "en")}
_ALPHA2_TO_ALPHA3 = {"tr": "tur", "en": "eng"}

_WS_RE = re.compile(r"\s+")
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_MICRODVD_RE = re.compile(r"^\{\d{1,10}\}\{\d{1,10}\}")
_SXXEYY_RE = re.compile(
    r"(?<![a-z0-9])s(?P<season>\d{1,4})[\s._-]{0,3}e(?P<episode>\d{1,4})(?!\d)",
    re.IGNORECASE,
)
_NXNN_RE = re.compile(
    r"(?<!\d)(?P<season>\d{1,3})x(?P<episode>\d{1,4})(?!\d)",
    re.IGNORECASE,
)
_EP_ONLY_RE = re.compile(
    r"(?<![a-z0-9])ep?[\s._-]?(?P<episode>\d{1,4})(?!\d)",
    re.IGNORECASE,
)
_DD_PLUS_RE = re.compile(r"(?<![A-Za-z0-9])dd\+", re.IGNORECASE)

_SOURCE_TOKENS = {
    "Blu-ray": ["bluray", "blueray", "brrip", "bdrip", "bd"],
    "Web": ["web", "webrip", "webdl", "web-dl"],
    "WEB-DL": ["webdl", "web-dl", "web"],
    "WEBRip": ["webrip", "web-rip", "web"],
    "HDTV": ["hdtv"],
    "DVD": ["dvd", "dvdrip"],
    "TS": ["ts", "telesync"],
    "CAM": ["cam", "camrip"],
    "HDRip": ["hdrip"],
}
_VIDEO_CODEC_TOKENS = {
    "H.264": ["h264", "x264", "avc"],
    "H.265": ["h265", "x265", "hevc"],
    "DivX": ["divx"],
    "XviD": ["xvid"],
}
_AUDIO_CODEC_TOKENS = {
    "AAC": ["aac"],
    "DTS": ["dts"],
    "DTS-HD": ["dtshd", "dts-hd"],
    "FLAC": ["flac"],
    "MP3": ["mp3"],
    "TrueHD": ["truehd"],
}
_AC3_TOKENS = ["ac3", "dd", "dolby digital"]
_EAC3_TOKENS = ["eac3", "ddp", "dolby digital plus"]
_DOLBY_DIGITAL_PLUS_TOKENS = frozenset({"dolby", "digital", "plus"})
_STREAMING_SERVICE_TOKENS = {
    "HBO Max": ["hmax", "hbo"],
    "Amazon Prime": ["amzn", "amazon", "prime"],
    "Netflix": ["nf", "netflix"],
    "Disney+": ["dsnp", "disney"],
    "Apple TV+": ["atvp", "apple tv"],
    "Hulu": ["hulu"],
    "Peacock": ["pcok", "peacock"],
    "Paramount+": ["pmtp", "paramount"],
    "Crunchyroll": ["crch", "crunchyroll"],
    "HIDIVE": ["hidive"],
}
_ATTRIBUTE_KEYS = (
    "source",
    "resolution",
    "video_codec",
    "audio_codec",
    "release_group",
    "streaming_service",
    "edition",
)


class ConfigurationError(ValueError):
    """Required provider settings are missing or invalid."""


class AuthenticationError(ValueError):
    """AltyaziDB rejected the configured API key (HTTP 401)."""


class APIThrottled(RuntimeError):
    """AltyaziDB throttled or refused access (HTTP 403 or 429)."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class ServiceUnavailable(RuntimeError):
    """AltyaziDB returned a server error (HTTP 5xx) or could not be reached."""

    def __init__(self, message, is_http_status=False):
        super().__init__(message)
        self.is_http_status = bool(is_http_status)


class AltyaziDBRequestRejected(RuntimeError):
    """One request was refused for a reason specific to that request.

    Raised for 4xx responses (such as 404) that say nothing about the
    provider's overall health and should be absorbed per request or subtitle.
    """


def _is_allowed_altyazidb_url(url):
    """True when url is an HTTPS URL pointing to altyazidb.com without credentials."""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port not in (None, 443):
        return False
    hostname = (parts.hostname or "").lower().rstrip(".")
    return hostname == "altyazidb.com" or hostname.endswith(".altyazidb.com")


class _SameSiteRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects on altyazidb.com only, refusing foreign hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        except ValueError:
            return None
        if not _is_allowed_altyazidb_url(resolved):
            return None
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_OPENER = urllib.request.build_opener(_SameSiteRedirectHandler)


def _int_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_episode_range(episode_field):
    """Parse an episode range like '1-4' into (start, end) integers."""
    start_text, sep, end_text = str(episode_field or "").partition("-")
    if not sep:
        return None, None
    start = _int_or_none(start_text)
    end = _int_or_none(end_text)
    if start is None or end is None or start < 0 or end < start:
        return None, None
    return start, end


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _clean_text(value):
    return _WS_RE.sub(" ", _coerce_text(value)).strip()


def _require_api_key(config):
    api_key = _clean_text((config or {}).get("api_key"))
    if not api_key:
        raise ConfigurationError("API key must be specified")
    return api_key


def _request_delay(config):
    value = _int_or_none((config or {}).get("request_delay_ms"))
    if value is None:
        return 0.0
    return max(0, min(value, 5000)) / 1000.0


def _retry_after_seconds(headers):
    if headers is None:
        return None
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(86400.0, float(math.ceil(seconds)))


def _safe_json_bytes(body):
    if not body:
        return {}
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _canonical_alpha3(value):
    text = str(value or "").strip().lower()
    if not text:
        return None
    if "-" in text:
        text = text.partition("-")[0]
    if "_" in text:
        text = text.partition("_")[0]
    if text in API_LANGUAGE_CODES:
        return text
    return _ALPHA2_TO_ALPHA3.get(text)


def _requested_languages(languages):
    requested = []
    seen = set()
    for language in languages or []:
        if isinstance(language, dict):
            code = (
                language.get("alpha3")
                or language.get("code")
                or language.get("alpha2")
                or language.get("ietf")
            )
            hi = bool(language.get("hi") or language.get("hearing_impaired"))
            forced = bool(language.get("forced"))
        else:
            code = language
            hi = False
            forced = False
        alpha3 = _canonical_alpha3(code)
        if not alpha3:
            continue
        key = (alpha3, hi, forced)
        if key in seen:
            continue
        seen.add(key)
        requested.append(
            {
                "alpha3": alpha3,
                "alpha2": API_LANGUAGE_CODES[alpha3],
                "hi": hi,
                "forced": forced,
            }
        )
    return requested


def _variant_allowed(requested_languages, alpha3, hi, forced):
    """Return True when a candidate's language variant matches a requested language.

    Forced subtitles are matched strictly. For hearing-impaired subtitles, an
    explicit hi=True request accepts only HI candidates, while a base request
    (hi=False) accepts both non-HI and HI candidates with their true
    hearing_impaired flag preserved: Bazarr+ Provider Hub searches HI profiles
    using the base language and enforces force HI / force non-HI host-side
    using hearing_impaired and hearing_impaired_verifiable.
    """
    for variant in requested_languages or []:
        if variant.get("alpha3") != alpha3:
            continue
        if bool(variant.get("forced")) != bool(forced):
            continue
        if variant.get("hi") and not hi:
            continue
        return True
    return False


def _default_download_url(sub_id):
    return f"{SERVER_URL}/download?sub_id={urllib.parse.quote(str(sub_id), safe='')}"


def _resolve_download_url(raw_url, sub_id):
    if raw_url:
        try:
            candidate = urllib.parse.urljoin(f"{SERVER_URL}/", str(raw_url).strip())
        except ValueError:
            candidate = ""
        if _is_allowed_altyazidb_url(candidate):
            return candidate
    return _default_download_url(sub_id)


def _release_tokens(text):
    if not text:
        return set()
    return {chunk for chunk in _TOKEN_SPLIT_RE.split(str(text).lower()) if chunk}


def _has_token(release_tokens, candidates):
    for token in candidates:
        if not token:
            continue
        chunks = [chunk for chunk in _TOKEN_SPLIT_RE.split(str(token).lower()) if chunk]
        if chunks and all(chunk in release_tokens for chunk in chunks):
            return True
    return False


def _multi_token_present(release_tokens, value):
    if not value:
        return False
    chunks = [chunk for chunk in _TOKEN_SPLIT_RE.split(str(value).lower()) if chunk]
    return bool(chunks) and all(chunk in release_tokens for chunk in chunks)


def _without_release_group(release):
    text = str(release or "")
    head, sep, tail = text.rpartition("-")
    if sep and tail and not any(ch.isspace() for ch in tail):
        return head
    return text


def _audio_tokens(release):
    text = _DD_PLUS_RE.sub("ddp", str(release or ""))
    tokens = _release_tokens(text)
    stripped = set()
    for token in tokens:
        base = token.rstrip("0123456789")
        if base and base != token and base[-1].isalpha():
            stripped.add(base)
    return tokens | stripped


def _audio_codec_matches(audio_codec, release):
    tokens = _audio_tokens(release)
    if audio_codec == "EAC3":
        return _has_token(tokens, _EAC3_TOKENS)
    if audio_codec == "AC3":
        if _DOLBY_DIGITAL_PLUS_TOKENS <= tokens:
            return False
        return _has_token(tokens, _AC3_TOKENS)
    token_list = _AUDIO_CODEC_TOKENS.get(audio_codec)
    if token_list:
        return _has_token(tokens, token_list)
    return _multi_token_present(tokens, audio_codec)


def _release_attribute_matches(video, releases):
    video = video or {}
    media_title = video.get("series") if video.get("kind") == "episode" else video.get("title")
    title_tokens = _release_tokens(_coerce_text(media_title))
    matched = set()
    for release in releases or []:
        tokens = _release_tokens(release)
        source = _coerce_text(video.get("source"))
        if source:
            source_tokens = {
                token
                for token in _release_tokens(_without_release_group(release))
                if token not in title_tokens
            }
            token_list = _SOURCE_TOKENS.get(source)
            if (token_list and _has_token(source_tokens, token_list)) or (
                token_list is None and _multi_token_present(source_tokens, source)
            ):
                matched.add("source")
        resolution = _coerce_text(video.get("resolution"))
        if resolution and resolution.lower() in tokens:
            matched.add("resolution")
        video_codec = _coerce_text(video.get("video_codec"))
        if video_codec:
            token_list = _VIDEO_CODEC_TOKENS.get(video_codec)
            if (token_list and _has_token(tokens, token_list)) or (
                token_list is None and _multi_token_present(tokens, video_codec)
            ):
                matched.add("video_codec")
        audio_codec = _coerce_text(video.get("audio_codec"))
        if audio_codec and _audio_codec_matches(audio_codec, release):
            matched.add("audio_codec")
        release_group = _coerce_text(video.get("release_group"))
        if release_group and _multi_token_present(tokens, release_group):
            matched.add("release_group")
        streaming_service = _coerce_text(video.get("streaming_service"))
        if streaming_service:
            token_list = _STREAMING_SERVICE_TOKENS.get(streaming_service)
            if (token_list and _has_token(tokens, token_list)) or (
                token_list is None and _multi_token_present(tokens, streaming_service)
            ):
                matched.add("streaming_service")
        edition = _coerce_text(video.get("edition"))
        if edition and _multi_token_present(tokens, edition):
            matched.add("edition")
    return [key for key in _ATTRIBUTE_KEYS if key in matched]


def _derive_matches(video, season, episode, is_pack, releases, matched_id=False, matched_title=False):
    video = video or {}
    matches = []
    if video.get("kind") == "episode":
        if matched_id and _clean_text(video.get("series_imdb_id")):
            matches.extend(["series", "series_imdb_id"])
            if _int_or_none(video.get("year")) is not None:
                matches.append("year")
        elif matched_title:
            matches.append("series")
        target_season = _int_or_none(video.get("season"))
        target_episode = _int_or_none(video.get("episode"))
        if target_season is not None and season == target_season:
            matches.append("season")
        if is_pack or (target_episode is not None and episode == target_episode):
            matches.append("episode")
    else:
        if matched_id:
            if _clean_text(video.get("imdb_id")):
                matches.append("imdb_id")
            if _clean_text(video.get("tmdb_id")):
                matches.append("tmdb_id")
            matches.append("title")
            if _int_or_none(video.get("year")) is not None:
                matches.append("year")
        elif matched_title:
            matches.append("title")

    matches.extend(_release_attribute_matches(video, releases))
    return list(dict.fromkeys(matches))


def _compute_score(matches):
    return min(100, 40 + len(matches) * 12)


def _extract_releases(item):
    raw_releases = item.get("releases")
    if isinstance(raw_releases, list):
        releases = [_clean_text(r) for r in raw_releases if _clean_text(r)]
    elif isinstance(raw_releases, str) and _clean_text(raw_releases):
        releases = [_clean_text(raw_releases)]
    else:
        releases = []
    versions = item.get("versions")
    if isinstance(versions, list):
        for version in versions:
            if isinstance(version, dict):
                file_name = _clean_text(version.get("file"))
                if file_name:
                    releases.append(file_name)
    return list(dict.fromkeys(releases))


def _result_filename(sub_id, releases, alpha2):
    if releases:
        name = releases[0][:PAYLOAD_RELEASE_MAX_CHARS]
        if name.lower().endswith(SUBTITLE_EXTENSIONS):
            return name
        return f"{name}.srt"
    return f"{PROVIDER_ID}-{sub_id}.{alpha2}.srt"


def _build_search_params(video):
    """Build base search query params and (matched_id, matched_title) flags."""
    video = video or {}
    kind = video.get("kind")
    if kind not in ("movie", "episode"):
        return None, False, False

    params = {}
    matched_id = False
    if kind == "episode":
        season = _int_or_none(video.get("season"))
        episode = _int_or_none(video.get("episode"))
        if season is None or episode is None:
            return None, False, False
        series_imdb_id = _clean_text(video.get("series_imdb_id"))
        if series_imdb_id:
            params["imdb_id"] = series_imdb_id
            matched_id = True
        else:
            series = _clean_text(video.get("series"))
            if not series:
                return None, False, False
            params["title"] = series
            year = _int_or_none(video.get("year"))
            if year is not None:
                params["year"] = year
            params["type"] = "series"
        params["season"] = season
        params["episode"] = episode
    else:
        imdb_id = _clean_text(video.get("imdb_id"))
        tmdb_id = _clean_text(video.get("tmdb_id"))
        if imdb_id:
            params["imdb_id"] = imdb_id
            matched_id = True
        elif tmdb_id:
            params["tmdb_id"] = tmdb_id
            matched_id = True
        else:
            title = _clean_text(video.get("title"))
            if not title:
                return None, False, False
            params["title"] = title
            year = _int_or_none(video.get("year"))
            if year is not None:
                params["year"] = year
            params["type"] = "movie"

    return params, matched_id, not matched_id


def _candidate_from_item(
    item,
    lang_code,
    video,
    requested_languages,
    matched_id=False,
    matched_title=False,
):
    """Build a Provider Hub candidate dict from one API result, or None."""
    if not isinstance(item, dict):
        return None
    raw_id = item.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    sub_id = str(raw_id).strip()
    if not sub_id:
        return None

    item_lang = str(item.get("language") or lang_code).strip().lower()
    mapped = API_LANGUAGES.get(item_lang)
    if mapped is None:
        logger.debug(
            "altyazidb: skipping subtitle with unsupported language %r (sub_id=%s)",
            item.get("language"),
            sub_id,
        )
        return None
    alpha3, alpha2 = mapped

    hi = bool(item.get("hearing_impaired"))
    forced = bool(item.get("forced"))
    if not _variant_allowed(requested_languages, alpha3, hi, forced):
        return None

    kind = (video or {}).get("kind")
    is_episode = kind == "episode"
    season = _int_or_none(item.get("season")) if is_episode else None
    episode = None
    is_pack = False
    target_episode = _int_or_none((video or {}).get("episode")) if is_episode else None

    if is_episode:
        target_season = _int_or_none((video or {}).get("season"))
        if season != target_season:
            logger.debug(
                "altyazidb: skipping subtitle for season %r (sub_id=%s)",
                item.get("season"),
                sub_id,
            )
            return None

        episode_field = str(item.get("episode") if item.get("episode") is not None else "").strip()
        episode_start = _int_or_none(item.get("episode_start"))
        episode_end = _int_or_none(item.get("episode_end"))
        package_type = str(item.get("package_type") or "").strip().lower()

        if episode_field.upper() == "PAKET" or package_type == "full":
            is_pack = True
        elif "-" in episode_field or (episode_start is not None and episode_end is not None):
            if episode_start is None or episode_end is None:
                episode_start, episode_end = _parse_episode_range(episode_field)
            if episode_start is None or episode_end is None or episode_end < episode_start:
                logger.debug(
                    "altyazidb: skipping pack with unreadable episode range %r (sub_id=%s)",
                    episode_field,
                    sub_id,
                )
                return None
            if target_episode is None or not (episode_start <= target_episode <= episode_end):
                logger.debug(
                    "altyazidb: skipping pack %s-%s not covering episode %r (sub_id=%s)",
                    episode_start,
                    episode_end,
                    target_episode,
                    sub_id,
                )
                return None
            is_pack = True
        else:
            episode = _int_or_none(episode_field)
            if episode is None:
                logger.debug(
                    "altyazidb: skipping subtitle with unreadable episode %r (sub_id=%s)",
                    episode_field,
                    sub_id,
                )
                return None
            if target_episode is None or episode != target_episode:
                logger.debug(
                    "altyazidb: skipping subtitle for episode %s (sub_id=%s)",
                    episode,
                    sub_id,
                )
                return None

    releases = _extract_releases(item)
    release_info = ", ".join(releases)
    download_url = _resolve_download_url(
        item.get("download_url") or item.get("archive_url"),
        sub_id,
    )
    page_link = f"{SITE_URL}/index.php?do=subtitle&id={urllib.parse.quote(sub_id, safe='')}"
    uploader = _clean_text(item.get("translator") or item.get("uploader"))
    fps = _float_or_none(item.get("fps"))
    matches = _derive_matches(
        video,
        season=season,
        episode=episode,
        is_pack=is_pack,
        releases=releases,
        matched_id=matched_id,
        matched_title=matched_title,
    )
    score = _compute_score(matches)

    payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": sub_id,
        "download_url": download_url,
        "page_link": page_link,
        "kind": kind,
        "season": season,
        "episode": target_episode if is_episode else None,
        "is_pack": is_pack,
        "releases": [r[:PAYLOAD_RELEASE_MAX_CHARS] for r in releases[:PAYLOAD_RELEASE_MAX_COUNT]],
        "language": alpha2,
        "forced": forced,
    }
    display = {
        "source": "altyazidb-api",
        "uploader": uploader,
        "page_link": page_link,
        "is_pack": is_pack,
    }
    if fps is not None:
        display["fps"] = fps

    return {
        "provider": PROVIDER_ID,
        "id": sub_id,
        "language": {
            "alpha3": alpha3,
            "alpha2": alpha2,
            "hi": hi,
            "forced": forced,
        },
        "release_info": release_info,
        "filename": _result_filename(sub_id, releases, alpha2),
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": hi,
        "page_link": page_link,
        "uploader": uploader,
        "display": display,
        "provider_payload": payload,
    }


def _is_zip_body(body):
    return bool(body) and body.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def _is_rar_body(body):
    return bool(body) and body.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"))


def _is_7z_body(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _subtitle_extension(name):
    lower_name = str(name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower_name.endswith(extension):
            return extension.lstrip(".")
    return None


def _is_subtitle_member(name):
    if not name or name.endswith("/"):
        return False
    parts = name.replace("\\", "/").split("/")
    if any(part == "__MACOSX" for part in parts):
        return False
    basename = parts[-1]
    if not basename or basename.startswith("."):
        return False
    return _subtitle_extension(basename) is not None


def _member_has_episode(name, season, episode):
    if episode is None:
        return False
    text = str(name or "").lower()
    sxx_matches = list(_SXXEYY_RE.finditer(text))
    if sxx_matches:
        return any(
            (season is None or int(match.group("season")) == season)
            and int(match.group("episode")) == episode
            for match in sxx_matches
        )
    nx_matches = list(_NXNN_RE.finditer(text))
    if nx_matches:
        return any(
            (season is None or int(match.group("season")) == season)
            and int(match.group("episode")) == episode
            for match in nx_matches
        )
    if season is not None:
        compact = f"{season}{episode:02d}"
        if re.search(rf"(?<![a-z0-9]){re.escape(compact)}(?![a-z0-9])", text):
            return True
    ep_matches = list(_EP_ONLY_RE.finditer(text))
    if ep_matches:
        return any(int(match.group("episode")) == episode for match in ep_matches)
    return False


def _is_forced_member(name):
    stem = os.path.splitext(str(name or "").replace("\\", "/").rsplit("/", 1)[-1].lower())[0]
    tokens = [chunk for chunk in _TOKEN_SPLIT_RE.split(stem) if chunk]
    return "forced" in tokens


def _select_zip_member(members, payload, forced=False):
    if not members:
        return None
    if forced:
        forced_members = [name for name in members if _is_forced_member(name)]
        pool = forced_members if forced_members else members
    else:
        pool = [name for name in members if not _is_forced_member(name)]
        if not pool:
            return None

    payload = payload or {}
    if payload.get("kind") == "episode":
        season = _int_or_none(payload.get("season"))
        episode = _int_or_none(payload.get("episode"))
        if episode is not None:
            ep_matches = [name for name in pool if _member_has_episode(name, season, episode)]
            if len(ep_matches) == 1:
                return ep_matches[0]
            if payload.get("is_pack"):
                return None
    if len(pool) == 1:
        return pool[0]
    return None


def _sniff_text(body, limit):
    sample = (body or b"")[:limit]
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return sample.decode("utf-16", errors="ignore").lower()
    return sample.lstrip(b"\xef\xbb\xbf \t\r\n").decode("utf-8", "replace").lower()


def _looks_like_html(body):
    sample = _sniff_text(body, 512)
    while True:
        sample = sample.lstrip(" \t\r\n")
        if not sample.startswith("<!--"):
            return sample.startswith(("<!doctype", "<html", "<head", "<body", "<?xml"))
        end = sample.find("-->", 4)
        if end < 0:
            return True
        sample = sample[end + 3:]


def _normalize_line_endings(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _detect_format(body, payload):
    sample = _sniff_text(body, 4096)
    if sample.startswith("webvtt"):
        return "vtt"
    if "[script info]" in sample:
        if "[v4+ styles]" in sample:
            return "ass"
        if "[v4 styles]" in sample:
            return "ssa"
        if any(
            isinstance(release, str) and release.lower().endswith(".ssa")
            for release in (payload or {}).get("releases") or []
        ):
            return "ssa"
        return "ass"
    if "-->" in sample:
        return "srt"
    if _MICRODVD_RE.match(sample):
        return "sub"
    for release in (payload or {}).get("releases") or []:
        if isinstance(release, str):
            extension = _subtitle_extension(release)
            if extension:
                return extension
    return "srt"


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    if subtitle_format == "sub":
        return "text/plain"
    return "application/x-subrip"


def _content_payload(body, subtitle_format):
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


def _archive_download_payload(body, payload, forced=False):
    season = _int_or_none((payload or {}).get("season"))
    episode = _int_or_none((payload or {}).get("episode"))

    if _is_zip_body(body):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                members = [name for name in archive.namelist() if _is_subtitle_member(name)]
        except (zipfile.BadZipFile, OSError) as error:
            logger.warning("altyazidb: could not read zip archive: %s", error)
            return {"empty": True}
        if not members:
            logger.warning("altyazidb: zip archive contained no subtitle members")
            return {"empty": True}
        if not forced:
            non_forced = [name for name in members if not _is_forced_member(name)]
            if not non_forced:
                logger.warning("altyazidb: zip archive contained only forced subtitle members")
                return {"empty": True}
        member = _select_zip_member(members, payload, forced=forced)
        if (
            not forced
            and member is None
            and (payload or {}).get("kind") == "episode"
            and episode is not None
            and not any(_member_has_episode(name, season, episode) for name in non_forced)
            and any(
                _is_forced_member(name) and _member_has_episode(name, season, episode)
                for name in members
            )
        ):
            logger.warning("altyazidb: requested episode exists only as a forced subtitle member")
            return {"empty": True}
        result = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        if member is not None:
            result["member"] = member
        else:
            if season is not None and season >= 0:
                result["season"] = season
            if episode is not None and episode >= 0:
                result["episode"] = episode
        return result

    # RAR and 7z archives are handed to the Bazarr+ host for extraction.
    result = {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
    }
    if season is not None and season >= 0:
        result["season"] = season
    if episode is not None and episode >= 0:
        result["episode"] = episode
    return result


class AltyaziDBProvider:
    """AltyaziDB Provider Hub plugin."""

    def _sleep(self, config):
        delay = _request_delay(config)
        if delay > 0:
            time.sleep(delay)

    def _http_get(
        self,
        url,
        api_key,
        timeout=HTTP_TIMEOUT_SECONDS,
        max_bytes=MAX_SEARCH_BYTES,
        accept="application/json",
    ):
        if not _is_allowed_altyazidb_url(url):
            raise ValueError("AltyaziDB request URL must use HTTPS on altyazidb.com")
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "X-API-Key": api_key,
        }
        request = urllib.request.Request(url, headers=headers)
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                status = response.getcode()
                body = response.read(max_bytes + 1)
        except urllib.error.HTTPError as error:
            try:
                status_code = error.code
                if status_code == 401:
                    raise AuthenticationError("Invalid API key") from None
                if status_code == 403:
                    raise APIThrottled("Request rejected with 403") from None
                if status_code == 404:
                    raise AltyaziDBRequestRejected("Resource not found") from None
                if status_code == 429:
                    raise APIThrottled(
                        "API rate limit hit",
                        retry_after=_retry_after_seconds(error.headers),
                    ) from None
                if 400 <= status_code < 500:
                    err_body = error.read(64 * 1024)
                    payload = _safe_json_bytes(err_body)
                    message = (
                        payload.get("message")
                        or payload.get("error")
                        or f"HTTP {status_code}"
                    )
                    raise AltyaziDBRequestRejected(
                        f"Request rejected ({status_code}): {message}"
                    ) from None
                if status_code >= 500:
                    raise ServiceUnavailable(
                        f"Service unavailable (HTTP {status_code})",
                        is_http_status=True,
                    ) from None
                raise ServiceUnavailable(
                    f"Unexpected HTTP status ({status_code})",
                    is_http_status=True,
                ) from None
            finally:
                error.close()
        except urllib.error.URLError as error:
            raise ServiceUnavailable(f"AltyaziDB request failed: {error.reason}") from None
        except TimeoutError:
            raise ServiceUnavailable("AltyaziDB request timed out") from None

        if status is not None and status >= 400:
            raise ServiceUnavailable(
                f"Service unavailable (HTTP {status})",
                is_http_status=True,
            )
        if len(body) > max_bytes:
            raise ValueError(f"AltyaziDB response exceeds {max_bytes} bytes")
        return body

    def _search_items(self, params, api_key, config):
        """Run one paginated search and return (items, had_success, last_transport_error)."""
        items = []
        had_success = False
        last_transport_error = None
        page = 1

        while True:
            call_params = dict(params)
            if page > 1:
                call_params["page"] = page
            url = f"{SERVER_URL}/search?{urllib.parse.urlencode(call_params)}"
            self._sleep(config)
            try:
                body = self._http_get(
                    url,
                    api_key=api_key,
                    timeout=HTTP_TIMEOUT_SECONDS,
                    max_bytes=MAX_SEARCH_BYTES,
                    accept="application/json",
                )
            except AltyaziDBRequestRejected as error:
                logger.debug("altyazidb: search rejected, continuing without it: %s", error)
                had_success = True
                break
            except ServiceUnavailable as error:
                # Account/service HTTP 5xx must escape immediately; preserve
                # partial results only if a transport glitch hits a later page.
                if error.is_http_status:
                    raise
                logger.debug("altyazidb: search transport error: %s", error)
                last_transport_error = error
                break

            had_success = True
            payload = _safe_json_bytes(body)
            if payload.get("success") is False:
                logger.debug("altyazidb: search returned an error payload: %s", payload)
                break

            data = payload.get("data")
            if isinstance(data, dict):
                data = data.get("subtitles") or data.get("results") or []
            if isinstance(data, list):
                items.extend(data)

            pagination = payload.get("pagination")
            total_pages = (
                pagination.get("total_pages")
                if isinstance(pagination, dict)
                else None
            )
            if (
                page >= MAX_PAGES
                or not isinstance(total_pages, int)
                or isinstance(total_pages, bool)
                or page >= total_pages
            ):
                break
            page += 1

        return items, had_success, last_transport_error

    def search(self, video, languages, config):
        api_key = _require_api_key(config)
        requested = _requested_languages(languages)
        lang_codes = sorted({item["alpha2"] for item in requested})
        if not lang_codes:
            logger.debug("altyazidb: none of the wanted languages are indexed by the API")
            return []

        params, matched_id, matched_title = _build_search_params(video)
        if params is None:
            return []

        results = []
        seen_keys = set()
        any_success = False
        last_transport_error = None

        for lang_code in lang_codes:
            lang_params = dict(params, lang=lang_code)
            items, had_success, transport_error = self._search_items(
                lang_params, api_key, config or {}
            )
            if had_success:
                any_success = True
            if transport_error is not None:
                last_transport_error = transport_error

            for item in items:
                candidate = _candidate_from_item(
                    item,
                    lang_code=lang_code,
                    video=video,
                    requested_languages=requested,
                    matched_id=matched_id,
                    matched_title=matched_title,
                )
                if candidate is None:
                    continue
                dedupe_key = (candidate["id"], candidate["language"]["alpha2"])
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                results.append(candidate)

        if not any_success and last_transport_error is not None:
            raise last_transport_error

        logger.debug("altyazidb: found %d subtitles", len(results))
        return results

    def download(self, provider_payload, language, config):
        api_key = _require_api_key(config)
        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("AltyaziDB download payload belongs to another provider")

        download_url = payload.get("download_url")
        if not download_url:
            sub_id = payload.get("subtitle_id")
            if sub_id is None or str(sub_id).strip() == "":
                raise ValueError("AltyaziDB download requires download_url or subtitle_id")
            download_url = _default_download_url(str(sub_id).strip())
        else:
            download_url = str(download_url).strip()

        if not _is_allowed_altyazidb_url(download_url):
            raise ValueError("AltyaziDB download URL must use HTTPS on altyazidb.com")

        self._sleep(config or {})
        try:
            body = self._http_get(
                download_url,
                api_key=api_key,
                timeout=HTTP_TIMEOUT_SECONDS,
                max_bytes=MAX_DOWNLOAD_BYTES,
                accept="*/*",
            )
        except AltyaziDBRequestRejected as error:
            # A subtitle that no longer exists fails this download only; Bazarr
            # falls through to the next candidate without throttling.
            logger.warning("altyazidb: download rejected for %s: %s", download_url, error)
            return {"empty": True}

        if not body or not body.strip():
            logger.error("altyazidb: no data returned for %s", download_url)
            return {"empty": True}

        forced = bool(
            (language.get("forced") if isinstance(language, dict) else False)
            or payload.get("forced")
        )
        if _is_zip_body(body) or _is_rar_body(body) or _is_7z_body(body):
            return _archive_download_payload(body, payload, forced=forced)

        if _looks_like_html(body):
            logger.warning("altyazidb: received HTML instead of subtitle from %s", download_url)
            return {"empty": True}

        if b"\x00" not in body:
            body = _normalize_line_endings(body)
        return _content_payload(body, _detect_format(body, payload))
