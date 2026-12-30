"""Wyzie Subs REST API provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import io
import json
import logging
import os
import re
import socket
import zipfile
from urllib import error, parse, request

logger = logging.getLogger(__name__)

PROVIDER_ID = "wyzie"
API_BASE_URL = "https://sub.wyzie.io"
USER_AGENT = "BazarrProviderHub/1.0"

_SUPPORTED_MEDIA = frozenset({"movie", "episode"})
_SUPPORTED_FORMATS = frozenset({"srt", "ass", "ssa", "vtt", "sub"})
_DEFAULT_TIMEOUT = 20
_DOWNLOAD_TIMEOUT = 30
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")

_IMDB_ID_RE = re.compile(r"^tt\d{7,10}$")
_OSHASH_RE = re.compile(r"^[0-9a-f]{16}$")
_SOURCE_TOKEN_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_KEY_QUERY_RE = re.compile(r"([?&]key=)[^&\s]+", re.I)
_RELEASE_TOKEN_RE = re.compile(r"[a-z0-9]+")

_CONTENT_TYPES = {
    "srt": "application/x-subrip",
    "ass": "text/x-ssa",
    "ssa": "text/x-ssa",
    "vtt": "text/vtt",
    "sub": "text/plain",
}

_SOURCE_ALIASES = {
    "bluray": ("bluray", "bdrip", "brrip"),
    "web": ("web", "webdl", "webrip"),
    "webdl": ("webdl", "web"),
    "webrip": ("webrip", "web"),
    "hdtv": ("hdtv",),
    "dvd": ("dvd", "dvdrip"),
}

_VIDEO_CODEC_ALIASES = {
    "h264": ("h264", "x264", "avc"),
    "x264": ("h264", "x264", "avc"),
    "h265": ("h265", "x265", "hevc"),
    "x265": ("h265", "x265", "hevc"),
}

# ISO 639-2/B bibliographic aliases -> ISO 639-2/T alpha3
_ALPHA3_ALIASES = {
    "alb": "sqi",
    "arm": "hye",
    "baq": "eus",
    "bur": "mya",
    "chi": "zho",
    "cmn": "zho",
    "cze": "ces",
    "dut": "nld",
    "fre": "fra",
    "geo": "kat",
    "ger": "deu",
    "gre": "ell",
    "ice": "isl",
    "mac": "mkd",
    "may": "msa",
    "per": "fas",
    "rum": "ron",
    "scc": "srp",
    "scr": "hrv",
    "slo": "slk",
    "tib": "bod",
    "wel": "cym",
}

# Canonical (alpha3, country_alpha2_or_None) -> (wyzie_code, alpha2)
_LANGUAGE_TO_WYZIE = {
    ("afr", None): ("af", "af"),
    ("amh", None): ("am", "am"),
    ("ara", None): ("ar", "ar"),
    ("aze", None): ("az", "az"),
    ("bel", None): ("be", "be"),
    ("ben", None): ("bn", "bn"),
    ("bos", None): ("bs", "bs"),
    ("bul", None): ("bg", "bg"),
    ("cat", None): ("ca", "ca"),
    ("ces", None): ("cs", "cs"),
    ("cym", None): ("cy", "cy"),
    ("dan", None): ("da", "da"),
    ("deu", None): ("de", "de"),
    ("ell", None): ("el", "el"),
    ("eng", None): ("en", "en"),
    ("est", None): ("et", "et"),
    ("eus", None): ("eu", "eu"),
    ("fas", None): ("fa", "fa"),
    ("fil", None): ("fil", "tl"),
    ("fin", None): ("fi", "fi"),
    ("fra", None): ("fr", "fr"),
    ("fra", "CA"): ("fr-CA", "fr"),
    ("gle", None): ("ga", "ga"),
    ("glg", None): ("gl", "gl"),
    ("guj", None): ("gu", "gu"),
    ("heb", None): ("he", "he"),
    ("hin", None): ("hi", "hi"),
    ("hrv", None): ("hr", "hr"),
    ("hun", None): ("hu", "hu"),
    ("hye", None): ("hy", "hy"),
    ("ind", None): ("id", "id"),
    ("isl", None): ("is", "is"),
    ("ita", None): ("it", "it"),
    ("jav", None): ("jv", "jv"),
    ("jpn", None): ("ja", "ja"),
    ("kan", None): ("kn", "kn"),
    ("kat", None): ("ka", "ka"),
    ("kaz", None): ("kk", "kk"),
    ("khm", None): ("km", "km"),
    ("kir", None): ("ky", "ky"),
    ("kor", None): ("ko", "ko"),
    ("kur", None): ("ku", "ku"),
    ("lao", None): ("lo", "lo"),
    ("lav", None): ("lv", "lv"),
    ("lit", None): ("lt", "lt"),
    ("mal", None): ("ml", "ml"),
    ("mar", None): ("mr", "mr"),
    ("mkd", None): ("mk", "mk"),
    ("mlt", None): ("mt", "mt"),
    ("mon", None): ("mn", "mn"),
    ("msa", None): ("ms", "ms"),
    ("mya", None): ("my", "my"),
    ("nep", None): ("ne", "ne"),
    ("nld", None): ("nl", "nl"),
    ("nob", None): ("nb", "nb"),
    ("nor", None): ("no", "no"),
    ("pan", None): ("pa", "pa"),
    ("pol", None): ("pl", "pl"),
    ("por", None): ("pt", "pt"),
    ("por", "BR"): ("pt-BR", "pt"),
    ("por", "PT"): ("pt-PT", "pt"),
    ("ron", None): ("ro", "ro"),
    ("rus", None): ("ru", "ru"),
    ("sin", None): ("si", "si"),
    ("slk", None): ("sk", "sk"),
    ("slv", None): ("sl", "sl"),
    ("spa", None): ("es", "es"),
    ("spa", "MX"): ("es-419", "es"),
    ("spa", "ES"): ("es-ES", "es"),
    ("sqi", None): ("sq", "sq"),
    ("srp", None): ("sr", "sr"),
    ("sun", None): ("su", "su"),
    ("swa", None): ("sw", "sw"),
    ("swe", None): ("sv", "sv"),
    ("tam", None): ("ta", "ta"),
    ("tel", None): ("te", "te"),
    ("tgl", None): ("tl", "tl"),
    ("tha", None): ("th", "th"),
    ("tur", None): ("tr", "tr"),
    ("ukr", None): ("uk", "uk"),
    ("urd", None): ("ur", "ur"),
    ("uzb", None): ("uz", "uz"),
    ("vie", None): ("vi", "vi"),
    ("zho", None): ("zh-CN", "zh"),
    ("zho", "CN"): ("zh-CN", "zh"),
    ("zho", "TW"): ("zh-TW", "zh"),
    ("zho", "HK"): ("zh-HK", "zh"),
}

# Wyzie returned BCP 47 / ISO 639-1 / legacy codes -> (alpha3, alpha2, country_alpha2_or_None)
_WYZIE_TO_LANGUAGE = {
    code.lower(): (alpha3, alpha2, country)
    for (alpha3, country), (code, alpha2) in _LANGUAGE_TO_WYZIE.items()
}
_WYZIE_TO_LANGUAGE.update(
    {
        "zh": ("zho", "zh", None),
        "zh-cn": ("zho", "zh", None),
        "zh-hans": ("zho", "zh", None),
        "zh-tw": ("zho", "zh", "TW"),
        "zh-hant": ("zho", "zh", "TW"),
        "zh-hk": ("zho", "zh", "HK"),
        "yue": ("zho", "zh", "HK"),
        "pt-br": ("por", "pt", "BR"),
        "pt-pt": ("por", "pt", None),
        "pt": ("por", "pt", None),
        "es-419": ("spa", "es", "MX"),
        "es-mx": ("spa", "es", "MX"),
        "es-es": ("spa", "es", None),
        "es": ("spa", "es", None),
        "en-us": ("eng", "en", None),
        "en-gb": ("eng", "en", None),
        "en-au": ("eng", "en", None),
        "en-ca": ("eng", "en", None),
        "fr-ca": ("fra", "fr", "CA"),
        "iw": ("heb", "he", None),
        "tl": ("tgl", "tl", None),
        "fil": ("fil", "tl", None),
        # Deprecated legacy Wyzie codes if ever returned
        "pb": ("por", "pt", "BR"),
        "zt": ("zho", "zh", "TW"),
        "zc": ("zho", "zh", None),
        "ze": ("zho", "zh", None),
        "ea": ("spa", "es", "MX"),
        "sp": ("spa", "es", None),
    }
)

_ALPHA2_TO_ALPHA3 = {
    alpha2: alpha3
    for (alpha3, country), (_code, alpha2) in _LANGUAGE_TO_WYZIE.items()
    if country is None
}
_ALPHA2_TO_ALPHA3["iw"] = "heb"


class AuthenticationError(ValueError):
    """Wyzie API key is missing, invalid, or held."""


class ConfigurationError(ValueError):
    """Wyzie provider configuration is invalid for this key/plan."""


class DownloadLimitExceeded(RuntimeError):
    """Wyzie daily request cap or Pro request balance has been exhausted."""


class ServiceUnavailable(RuntimeError):
    """The Wyzie Subs API is unreachable or returned an unexpected response."""


def _redact_secret(text, api_key=None):
    cleaned = str(text or "")
    if api_key and api_key in cleaned:
        cleaned = cleaned.replace(api_key, "<redacted>")
    cleaned = _KEY_QUERY_RE.sub(r"\1<redacted>", cleaned)
    return cleaned


def _validate_wyzie_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Wyzie URL must use an allowed HTTPS host")
    try:
        parsed = parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Wyzie URL must use an allowed HTTPS host") from exc
    host = (parsed.hostname or "").lower()
    allowed_host = host == "sub.wyzie.io" or host == "wyzie.io" or host.endswith(".wyzie.io")
    if (
        parsed.scheme.lower() != "https"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not allowed_host
    ):
        raise ValueError("Wyzie URL must use an allowed HTTPS host")
    return raw


class _WyzieRedirectGuard(request.HTTPRedirectHandler):
    """Follow redirects only within allowed Wyzie HTTPS hosts and strip auth headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _validate_wyzie_url(parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        redirected = super().redirect_request(req, fp, code, msg, headers, target)
        if redirected is not None:
            old_host = (parse.urlsplit(req.full_url).hostname or "").lower()
            new_host = (parse.urlsplit(target).hostname or "").lower()
            if old_host != new_host:
                for header in ("Authorization", "X-Api-Key", "X-API-Key"):
                    redirected.headers.pop(header, None)
                    redirected.unredirected_hdrs.pop(header, None)
        return redirected


class WyzieHttpClient:
    def __init__(self, timeout=_DEFAULT_TIMEOUT, download_timeout=_DOWNLOAD_TIMEOUT):
        self.timeout = int(timeout)
        self.download_timeout = int(download_timeout)
        self._opener = request.build_opener(_WyzieRedirectGuard())

    def get(self, url, *, timeout=None, max_bytes=_MAX_JSON_BYTES, accept=None):
        safe_url = _validate_wyzie_url(url)
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        req = request.Request(safe_url, headers=headers)
        effective_timeout = self.timeout if timeout is None else timeout
        try:
            with self._opener.open(req, timeout=effective_timeout) as response:
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("Wyzie response exceeded size limit")
                content_type = response.headers.get("Content-Type", "") if response.headers else ""
                resp_headers = dict(response.headers.items()) if response.headers else {}
                return int(response.status), content_type, resp_headers, body
        except error.HTTPError as exc:
            try:
                status = int(exc.code)
                content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
                resp_headers = dict(exc.headers.items()) if exc.headers else {}
                err_limit = min(max_bytes, _MAX_ERROR_BYTES)
                body = exc.read(err_limit)
            finally:
                exc.close()
            return status, content_type, resp_headers, body
        except (socket.timeout, TimeoutError):
            raise TimeoutError("Wyzie request timed out") from None
        except error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError("Wyzie request timed out") from None
            raise ServiceUnavailable("Wyzie network error") from None
        except OSError:
            raise ServiceUnavailable("Wyzie network error") from None


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _coerce_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _coerce_int(item)
            if parsed is not None:
                return parsed
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _positive_int(value):
    parsed = _coerce_int(value)
    return parsed if parsed is not None and parsed > 0 else None


def _imdb_id(value):
    cleaned = _coerce_text(value).strip()
    return cleaned if _IMDB_ID_RE.fullmatch(cleaned) else None


def _oshash(video):
    hashes = (video or {}).get("hashes") or {}
    if not isinstance(hashes, dict):
        return None
    for key in ("opensubtitlescom", "opensubtitles", "wyzie", "bsplayer"):
        raw = hashes.get(key)
        if isinstance(raw, str):
            cleaned = raw.strip().lower()
            if _OSHASH_RE.fullmatch(cleaned):
                return cleaned
    return None


def _video_basename(video):
    for key in ("name", "original_name", "original_path", "path"):
        raw = (video or {}).get(key)
        if isinstance(raw, str) and raw.strip():
            return os.path.basename(raw.strip())[:300]
    return None


def _api_key(config):
    key = str((config or {}).get("api_key") or "").strip()
    if not key:
        raise AuthenticationError("Wyzie requires a configured api_key")
    return key


def _sources_param(config):
    raw = str((config or {}).get("sources") or "all").strip().lower()
    if not raw or raw == "all":
        return "all"
    tokens = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if cleaned == "all":
            return "all"
        if not _SOURCE_TOKEN_RE.fullmatch(cleaned):
            raise ConfigurationError(f"Invalid Wyzie source codename: {cleaned}")
        if cleaned not in tokens:
            tokens.append(cleaned)
    return ",".join(tokens) if tokens else "all"


def _normalize_requested_language(item):
    payload = dict(item) if isinstance(item, dict) else {"alpha3": str(item or "")}
    if payload.get("forced"):
        # Wyzie does not distinguish forced subtitles.
        return None
    alpha3 = str(payload.get("alpha3") or "").strip().lower()
    alpha2 = str(payload.get("alpha2") or "").strip().lower()
    country = str(payload.get("country_alpha2") or payload.get("country") or "").strip().upper() or None
    script = str(payload.get("script") or "").strip().lower()

    if "-" in alpha3:
        base, suffix = alpha3.split("-", 1)
        alpha3 = base
        if not country and len(suffix) == 2:
            country = suffix.upper()
    if "-" in alpha2:
        base, suffix = alpha2.split("-", 1)
        alpha2 = base
        if not country and len(suffix) == 2:
            country = suffix.upper()

    alpha3 = _ALPHA3_ALIASES.get(alpha3, alpha3)
    if not alpha3 and alpha2:
        alpha3 = _ALPHA2_TO_ALPHA3.get(alpha2, "")
    elif len(alpha3) == 2 and alpha3 in _ALPHA2_TO_ALPHA3:
        alpha3 = _ALPHA2_TO_ALPHA3[alpha3]

    if alpha3 == "zho" and not country:
        if script in ("hant", "traditional"):
            country = "TW"

    entry = _LANGUAGE_TO_WYZIE.get((alpha3, country))
    matched_country = country
    if entry is None:
        entry = _LANGUAGE_TO_WYZIE.get((alpha3, None))
        matched_country = None
    if entry is None:
        return None

    wyzie_code, norm_alpha2 = entry
    lang_out = {
        "alpha3": alpha3,
        "alpha2": norm_alpha2,
        "hi": bool(payload.get("hi")),
        "forced": False,
    }
    if matched_country:
        lang_out["country_alpha2"] = matched_country
    return wyzie_code, lang_out


def map_wyzie_language(code, requested_entries):
    """Map a Wyzie BCP 47 language code to the best matching requested language dict."""
    raw = str(code or "").strip().lower().replace("_", "-")
    if not raw:
        return None
    mapped = _WYZIE_TO_LANGUAGE.get(raw)
    if mapped is None and "-" in raw:
        mapped = _WYZIE_TO_LANGUAGE.get(raw.split("-", 1)[0])
    if mapped is None:
        return None

    alpha3, alpha2, country = mapped

    # Exact (alpha3, country) match first, then base alpha3 match when the
    # returned language is not a distinct regional variant (e.g. pt-BR must not
    # silently satisfy plain pt-PT, and zh-TW must not satisfy plain Simplified zh).
    for req in requested_entries:
        if req["alpha3"] != alpha3:
            continue
        req_country = req.get("country_alpha2")
        if req_country == country:
            return dict(req)
        if alpha3 == "zho" and req_country == "CN" and country is None:
            return dict(req)
        if alpha3 == "zho" and req_country is None and country == "CN":
            return dict(req)
        if country is None and req_country is None:
            return dict(req)

    # Allow plain Portuguese/Spanish fallback only if caller requested generic (no country)
    # and the variant is compatible (never return pt-BR as plain por without country_alpha2="BR").
    if country is not None:
        for req in requested_entries:
            if req["alpha3"] == alpha3 and req.get("country_alpha2") is None:
                if alpha3 == "por" and country == "BR":
                    return None
                if alpha3 == "zho" and country in ("TW", "HK"):
                    return None
                out = {
                    "alpha3": alpha3,
                    "alpha2": alpha2,
                    "country_alpha2": country,
                    "hi": req["hi"],
                    "forced": False,
                }
                return out
    return None


def resolve_media_identifiers(video):
    """Resolve Wyzie search identifier params (id or anime id + season/episode)."""
    video = video or {}
    kind = video.get("kind")
    if kind not in _SUPPORTED_MEDIA:
        return None

    if kind == "movie":
        imdb = _imdb_id(video.get("imdb_id"))
        if imdb:
            return {"id": imdb, "_id_type": "imdb_id"}
        tmdb = _positive_int(video.get("tmdb_id"))
        if tmdb is not None:
            return {"id": str(tmdb), "_id_type": "tmdb_id"}
        for video_key, param_name in (
            ("anilist_id", "anilist"),
            ("mal_id", "mal"),
            ("anidb_id", "anidb"),
            ("kitsu_id", "kitsu"),
        ):
            val = _positive_int(video.get(video_key))
            if val is not None:
                return {param_name: str(val), "_id_type": param_name}
        return None

    # Episode
    season = _coerce_int(video.get("season"))
    episode = _coerce_int(video.get("episode"))
    abs_episode = _positive_int(video.get("series_anidb_episode_no")) or _positive_int(
        video.get("absolute_episode")
    )

    series_imdb = _imdb_id(video.get("series_imdb_id"))
    if series_imdb and season is not None and episode is not None:
        return {
            "id": series_imdb,
            "season": str(season),
            "episode": str(episode),
            "_id_type": "series_imdb_id",
        }

    series_tmdb = _positive_int(video.get("series_tmdb_id"))
    if series_tmdb is not None and season is not None and episode is not None:
        return {
            "id": str(series_tmdb),
            "season": str(season),
            "episode": str(episode),
            "_id_type": "series_tmdb_id",
        }

    # Anime IDs: Wyzie accepts `episode` alone (or `season` + `episode`).
    anime_episode = episode if episode is not None else abs_episode
    if anime_episode is not None:
        anime_candidates = (
            ("anilist_id", "anilist"),
            ("series_anilist_id", "anilist"),
            ("mal_id", "mal"),
            ("series_mal_id", "mal"),
            ("series_anidb_id", "anidb"),
            ("series_anidb_series_id", "anidb"),
            ("anidb_id", "anidb"),
            ("kitsu_id", "kitsu"),
            ("series_kitsu_id", "kitsu"),
        )
        for video_key, param_name in anime_candidates:
            val = _positive_int(video.get(video_key))
            if val is not None:
                resolved = {param_name: str(val), "episode": str(anime_episode), "_id_type": param_name}
                if season is not None:
                    resolved["season"] = str(season)
                return resolved

    # Fallback to plain tmdb_id/imdb_id if series_* keys were omitted by a caller.
    if season is not None and episode is not None:
        fallback_imdb = _imdb_id(video.get("imdb_id"))
        if fallback_imdb:
            return {
                "id": fallback_imdb,
                "season": str(season),
                "episode": str(episode),
                "_id_type": "series_imdb_id",
            }
        fallback_tmdb = _positive_int(video.get("tmdb_id"))
        if fallback_tmdb is not None:
            return {
                "id": str(fallback_tmdb),
                "season": str(season),
                "episode": str(episode),
                "_id_type": "series_tmdb_id",
            }
    return None


def build_search_params(video, wyzie_lang_codes, config, *, hi_only=False):
    """Build query parameters for GET /search."""
    resolved = resolve_media_identifiers(video)
    if not resolved:
        return None, None
    id_type = resolved.pop("_id_type")
    params = dict(resolved)
    if wyzie_lang_codes:
        params["language"] = ",".join(sorted(set(wyzie_lang_codes)))
    params["source"] = _sources_param(config)
    if hi_only:
        params["hi"] = "true"
    if (config or {}).get("exclude_machine"):
        params["machine"] = "exclude"
    video_name = _video_basename(video)
    if video_name:
        params["video"] = video_name
    movie_hash = _oshash(video)
    if movie_hash:
        params["hash"] = movie_hash
    params["key"] = _api_key(config)
    return params, id_type


def build_season_search_params(video, wyzie_lang_code, config, *, episodes=None, as_zip=False):
    """Build query parameters for GET /search/season."""
    video = video or {}
    season = _coerce_int(video.get("season"))
    if season is None:
        return None
    media_id = _imdb_id(video.get("series_imdb_id")) or _imdb_id(video.get("imdb_id"))
    if not media_id:
        tmdb = _positive_int(video.get("series_tmdb_id")) or _positive_int(video.get("tmdb_id"))
        if tmdb is not None:
            media_id = str(tmdb)
    if not media_id:
        return None
    params = {
        "id": media_id,
        "season": str(season),
        "source": _sources_param(config),
        "key": _api_key(config),
    }
    if wyzie_lang_code:
        params["language"] = wyzie_lang_code
    if episodes:
        params["episodes"] = str(episodes)
    if as_zip:
        params["zip"] = "1"
    if (config or {}).get("exclude_machine"):
        params["machine"] = "exclude"
    return params


def parse_season_pack_response(body, api_key=None):
    """Parse a GET /search/season JSON payload into a normalized episode->subtitle map."""
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable("Wyzie season search returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ServiceUnavailable(_redact_secret("Wyzie season search returned unexpected shape", api_key))
    by_episode = {}
    for entry in payload["results"]:
        if not isinstance(entry, dict):
            continue
        ep = _coerce_int(entry.get("episode"))
        if ep is None or not entry.get("ok"):
            continue
        sub = entry.get("subtitle")
        if isinstance(sub, dict):
            by_episode[ep] = sub
    return {
        "id": payload.get("id"),
        "season": _coerce_int(payload.get("season")),
        "episodes": _coerce_int(payload.get("episodes")) or 0,
        "found": _coerce_int(payload.get("found")) or 0,
        "pending": list(payload.get("pending") or []),
        "by_episode": by_episode,
    }


def parse_sources_response(body):
    """Parse GET /sources JSON response."""
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable("Wyzie /sources returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("sources"), list):
        raise ServiceUnavailable("Wyzie /sources returned unexpected shape")
    return payload


def parse_status_response(body):
    """Parse GET /api/status JSON response."""
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable("Wyzie /api/status returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ServiceUnavailable("Wyzie /api/status returned unexpected shape")
    return payload


def _api_error_message(body, api_key=None):
    try:
        parsed = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    msg = parsed.get("message") or parsed.get("error")
    if isinstance(msg, str) and msg.strip():
        return _redact_secret(msg.strip(), api_key)[:300]
    return None


def _raise_api_error(status, body, api_key=None, *, for_download=False):
    msg = _api_error_message(body, api_key=api_key)
    lower = (msg or "").lower()
    if status == 401:
        raise AuthenticationError(msg or "Wyzie API key required or download token expired")
    if status == 403:
        if "free plan" in lower or "paid feature" in lower:
            raise ConfigurationError(msg or "Requested Wyzie source or feature requires a Pro key")
        raise AuthenticationError(msg or "Invalid or held Wyzie API key")
    if status in (402, 429):
        raise DownloadLimitExceeded(msg or f"Wyzie request limit exceeded (HTTP {status})")
    if status == 400:
        raise ValueError(msg or "Invalid Wyzie request parameters")
    if for_download:
        raise ServiceUnavailable(msg or f"Wyzie download failed (HTTP {status})")
    raise ServiceUnavailable(msg or f"Wyzie search failed (HTTP {status})")


def parse_search_response(body):
    """Parse GET /search JSON array of subtitle rows."""
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable("Wyzie returned invalid JSON") from exc
    if not isinstance(payload, list):
        raise ServiceUnavailable("Wyzie search response must be a JSON array")
    rows = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        try:
            safe_url = _validate_wyzie_url(url)
        except ValueError:
            continue
        rows.append({**row, "url": safe_url})
    return rows


def _subtitle_format(row):
    raw_fmt = str(row.get("format") or "").strip().lower().lstrip(".")
    if raw_fmt in _SUPPORTED_FORMATS:
        return raw_fmt
    filename = str(row.get("fileName") or "").strip()
    if filename:
        _, ext = os.path.splitext(filename)
        cleaned = ext.lstrip(".").lower()
        if cleaned in _SUPPORTED_FORMATS:
            return cleaned
    return "srt"


def _tokens(value):
    return _RELEASE_TOKEN_RE.findall(_coerce_text(value).lower())


def _compact(value):
    return "".join(_tokens(value))


def _release_terms(text):
    toks = _tokens(text)
    terms = set(toks)
    for idx in range(len(toks) - 1):
        terms.add(toks[idx] + toks[idx + 1])
    return terms


def _matches_any_release(value, term_sets, aliases=None):
    key = _compact(value)
    if not key or not term_sets:
        return False
    wanted = aliases.get(key, (key,)) if aliases else (key,)
    return any(any(candidate in terms for candidate in wanted) for terms in term_sets)


def _match_reasons(row):
    match_obj = row.get("match")
    if isinstance(match_obj, dict) and isinstance(match_obj.get("reasons"), list):
        return [str(r).strip().lower() for r in match_obj["reasons"] if isinstance(r, str)]
    return []


def derive_matches(video, row, id_type):
    """Derive Bazarr match keys from Wyzie search response metadata."""
    video = video or {}
    kind = video.get("kind")
    matches = []

    def add(field):
        if field not in matches:
            matches.append(field)

    reasons = set(_match_reasons(row))
    if "hash" in reasons:
        add("hash")

    if kind == "movie":
        if id_type == "imdb_id":
            add("imdb_id")
        if video.get("title"):
            add("title")
    elif kind == "episode":
        if id_type == "series_imdb_id":
            add("series_imdb_id")
        if video.get("series"):
            add("series")
        if _coerce_int(video.get("season")) is not None and "wrong_season" not in reasons:
            add("season")
        if _coerce_int(video.get("episode")) is not None and "wrong_episode" not in reasons:
            add("episode")

    release_texts = []
    for key in ("release", "matchedRelease", "fileName", "media"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            release_texts.append(val)
    for rel in row.get("releases") or []:
        if isinstance(rel, str) and rel.strip():
            release_texts.append(rel)
    term_sets = [_release_terms(text) for text in release_texts]

    if kind == "movie":
        year = _coerce_int(video.get("year"))
        if year is not None and any(str(year) in terms for terms in term_sets):
            add("year")

    if "resolution" in reasons or _matches_any_release(video.get("resolution"), term_sets):
        add("resolution")
    if "source" in reasons or _matches_any_release(video.get("source"), term_sets, _SOURCE_ALIASES):
        add("source")
    if "codec" in reasons or _matches_any_release(video.get("video_codec"), term_sets, _VIDEO_CODEC_ALIASES):
        add("video_codec")
    if _matches_any_release(video.get("audio_codec"), term_sets):
        add("audio_codec")
    if "group" in reasons or _matches_any_release(video.get("release_group"), term_sets):
        add("release_group")
    return matches


def compute_score(row, matches, *, prefer_hi=False, is_hi=False):
    reasons = set(_match_reasons(row))
    if "hash" in reasons:
        return 100
    if "wrong_season" in reasons or "wrong_episode" in reasons:
        return 5

    match_obj = row.get("match")
    if isinstance(match_obj, dict) and isinstance(match_obj.get("score"), (int, float)):
        base = int(match_obj["score"])
    else:
        rank_obj = row.get("rank")
        if isinstance(rank_obj, dict) and isinstance(rank_obj.get("score"), (int, float)):
            base = int(rank_obj["score"])
        else:
            base = 65
            if "imdb_id" in matches or "series_imdb_id" in matches:
                base += 10
            if "season" in matches and "episode" in matches:
                base += 10
            for field in ("resolution", "source", "video_codec", "audio_codec", "release_group"):
                if field in matches:
                    base += 3

    if row.get("ai") or row.get("machine"):
        base -= 10
    if prefer_hi and is_hi:
        base += 5
    return max(0, min(100, base))


def _is_archive_body(body):
    return bool(body) and (body.startswith(_ARCHIVE_SIGNATURES) or zipfile.is_zipfile(io.BytesIO(body)))


def _is_html_body(body):
    head = (body or b"")[:1024].lstrip().lower()
    return (
        head.startswith((b"<!doctype html", b"<html", b"<?xml", b"<!--"))
        or b"<body" in head
        or b"<head" in head
    )


def _is_json_error_body(body):
    head = (body or b"")[:256].lstrip()
    if not head.startswith(b"{"):
        return False
    try:
        parsed = json.loads(body.decode("utf-8"))
        return isinstance(parsed, dict)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False


def _empty_download_payload(fmt="srt"):
    return {
        "content_b64": "",
        "content_sha256": "",
        "content_type": _CONTENT_TYPES.get(fmt, _CONTENT_TYPES["srt"]),
        "format": fmt or "srt",
        "encoding": None,
        "empty": True,
    }


def _download_response(status, body, fmt="srt", episode=None, api_key=None):
    if status == 404:
        return _empty_download_payload(fmt)
    if not 200 <= status < 300:
        _raise_api_error(status, body, api_key=api_key, for_download=True)
    if not body or not body.strip():
        raise ServiceUnavailable("Wyzie returned an empty subtitle body")
    if _is_archive_body(body):
        payload = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        if episode is not None:
            payload["episode"] = episode
        return payload
    if _is_html_body(body) or _is_json_error_body(body):
        raise ServiceUnavailable("Wyzie returned a non-subtitle error page")
    clean_fmt = fmt if fmt in _SUPPORTED_FORMATS else "srt"
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _CONTENT_TYPES.get(clean_fmt, _CONTENT_TYPES["srt"]),
        "format": clean_fmt,
        "encoding": None,
        "empty": False,
    }


def _strip_key_from_url(url):
    """Ensure no `key` query parameter is ever persisted in provider_payload."""
    parsed = parse.urlsplit(url)
    if not parsed.query:
        return url
    pairs = [(k, v) for k, v in parse.parse_qsl(parsed.query, keep_blank_values=True) if k.lower() != "key"]
    return parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parse.urlencode(pairs), ""))


class WyzieProvider:
    def __init__(self, http_client=None):
        self.http_client = http_client or WyzieHttpClient()

    def search(self, video, languages, config):
        video = video or {}
        if video.get("kind") not in _SUPPORTED_MEDIA:
            return []

        key = _api_key(config)
        normalized = []
        for item in languages or []:
            entry = _normalize_requested_language(item)
            if entry is not None:
                normalized.append(entry)
        if not normalized:
            return []

        hi_requested = [lang for _code, lang in normalized if lang["hi"]]
        normal_requested = [lang for _code, lang in normalized if not lang["hi"]]
        hi_only = bool(hi_requested) and not bool(normal_requested)
        wyzie_codes = [code for code, _lang in normalized]

        params, id_type = build_search_params(video, wyzie_codes, config, hi_only=hi_only)
        if params is None:
            return []

        url = f"{API_BASE_URL}/search?{parse.urlencode(params)}"
        status, _content_type, _headers, body = self.http_client.get(
            url,
            timeout=self.http_client.timeout,
            max_bytes=_MAX_JSON_BYTES,
            accept="application/json",
        )
        if status == 404:
            return []
        if not 200 <= status < 300:
            _raise_api_error(status, body, api_key=key)

        rows = parse_search_response(body)
        return self._build_candidates(
            video,
            rows,
            id_type=id_type,
            hi_requested=hi_requested,
            normal_requested=normal_requested,
            prefer_hi=bool((config or {}).get("prefer_hi")),
        )

    def _build_candidates(self, video, rows, *, id_type, hi_requested, normal_requested, prefer_hi):
        results = []
        seen = set()
        want_season = _coerce_int(video.get("season")) if video.get("kind") == "episode" else None
        want_episode = _coerce_int(video.get("episode")) if video.get("kind") == "episode" else None

        for row in rows:
            reasons = set(_match_reasons(row))
            if "wrong_season" in reasons or "wrong_episode" in reasons:
                continue

            raw_hi = row.get("isHearingImpaired")
            hi_verifiable = isinstance(raw_hi, bool)
            is_hi = bool(raw_hi) if hi_verifiable else False

            if is_hi:
                lang_match = map_wyzie_language(row.get("language"), hi_requested)
            else:
                lang_match = map_wyzie_language(row.get("language"), normal_requested)
            if lang_match is None:
                continue

            lang_match["hi"] = is_hi
            lang_match["forced"] = False

            sub_id = str(row.get("id") or "").strip()
            safe_download_url = _strip_key_from_url(row["url"])
            if not sub_id:
                sub_id = hashlib.sha256(safe_download_url.encode("utf-8")).hexdigest()[:16]

            fmt = _subtitle_format(row)
            source_name = str(row.get("source") or "wyzie").strip()
            dedupe = (sub_id, source_name, lang_match["alpha3"], lang_match.get("country_alpha2"), is_hi)
            if dedupe in seen:
                continue
            seen.add(dedupe)

            matches = derive_matches(video, row, id_type)
            hash_matched = "hash" in matches
            matches_without_hash = [m for m in matches if m != "hash"]
            score = compute_score(row, matches, prefer_hi=prefer_hi, is_hi=is_hi)
            if hash_matched:
                score_without_hash = compute_score(
                    {**row, "match": None},
                    matches_without_hash,
                    prefer_hi=prefer_hi,
                    is_hi=is_hi,
                )
            else:
                score_without_hash = score

            release_info = (
                str(row.get("matchedRelease") or row.get("release") or "").strip()
                or ", ".join(r for r in (row.get("releases") or []) if isinstance(r, str) and r.strip())
                or None
            )
            filename = str(row.get("fileName") or "").strip() or f"wyzie.{sub_id}.{fmt}"
            if not filename.lower().endswith(f".{fmt}"):
                filename = f"{filename}.{fmt}"

            payload = {
                "provider": PROVIDER_ID,
                "schema": 1,
                "download_url": safe_download_url,
                "subtitle_id": sub_id,
                "source": source_name,
                "format": fmt,
            }
            if want_season is not None:
                payload["season"] = want_season
            if want_episode is not None:
                payload["episode"] = want_episode

            results.append(
                {
                    "provider": PROVIDER_ID,
                    "id": f"wyzie-{source_name}-{sub_id}",
                    "language": lang_match,
                    "release_info": release_info,
                    "filename": filename,
                    "page_link": None,
                    "matches": matches,
                    "score": score,
                    "score_without_hash": score_without_hash,
                    "score_out_of": 100,
                    "hash_verifiable": hash_matched,
                    "hearing_impaired_verifiable": hi_verifiable,
                    "hearing_impaired": is_hi,
                    "display": {
                        "source": source_name,
                        "media": row.get("media"),
                        "origin": row.get("origin"),
                        "download_count": row.get("downloadCount"),
                        "ai": bool(row.get("ai")),
                        "machine": bool(row.get("machine")),
                    },
                    "provider_payload": payload,
                }
            )

        return sorted(results, key=lambda item: item["score"], reverse=True)

    def fetch_sources(self, config=None):
        """Fetch live Wyzie sources (optionally scoped to api_key)."""
        params = {}
        key = str((config or {}).get("api_key") or "").strip()
        if key:
            params["key"] = key
        query = f"?{parse.urlencode(params)}" if params else ""
        status, _ct, _hdrs, body = self.http_client.get(
            f"{API_BASE_URL}/sources{query}",
            timeout=self.http_client.timeout,
            max_bytes=_MAX_JSON_BYTES,
            accept="application/json",
        )
        if not 200 <= status < 300:
            _raise_api_error(status, body, api_key=key or None)
        return parse_sources_response(body)

    def fetch_status(self):
        """Fetch live Wyzie /api/status health data."""
        status, _ct, _hdrs, body = self.http_client.get(
            f"{API_BASE_URL}/api/status",
            timeout=self.http_client.timeout,
            max_bytes=_MAX_JSON_BYTES,
            accept="application/json",
        )
        if not 200 <= status < 300:
            _raise_api_error(status, body)
        return parse_status_response(body)

    def download(self, provider_payload, language, config):
        del language
        key = str((config or {}).get("api_key") or "").strip() or None
        payload = dict(provider_payload or {})
        if payload.get("provider") != PROVIDER_ID:
            raise ValueError("Wyzie provider payload has wrong provider")
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("Wyzie download_url is required")
        download_url = _validate_wyzie_url(download_url)
        status, _content_type, _headers, body = self.http_client.get(
            download_url,
            timeout=self.http_client.download_timeout,
            max_bytes=_MAX_DOWNLOAD_BYTES,
        )
        return _download_response(
            status,
            body,
            fmt=str(payload.get("format") or "srt").lower(),
            episode=_coerce_int(payload.get("episode")),
            api_key=key,
        )
