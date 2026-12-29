"""SubSource provider for the Bazarr+ Provider Hub catalog."""

import base64
import copy
import datetime
import hashlib
import io
import json
import logging
import math
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib


import ua_generator
from ua_generator.options import Options

logger = logging.getLogger(__name__)


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "subsource"
BASE_API_URL = "https://api.subsource.net/api/v1"
SITE_URL = "https://subsource.net"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BazarrProviderHub"
)
HTTP_TIMEOUT_SECONDS = 30
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
_SUBTITLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Transport-level retry for transient network failures only. Upstream subliminal
# uses a RetryingSession/ProviderRetryMixin with a few tries plus backoff so a
# single connection blip does not abort a search or download. We mirror that at
# the raw urllib call: at most RETRY_ATTEMPTS total tries (RETRY_ATTEMPTS - 1
# retries), exponential backoff capped at RETRY_BACKOFF_MAX_SECONDS. Only
# connection errors, timeouts, and HTTP 5xx/429 are retried. Every other error
# (4xx, auth failures, parse errors) propagates unchanged on the first attempt.
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_MAX_SECONDS = 8.0
MAX_INLINE_RATE_LIMIT_WAIT_SECONDS = 60
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_SUBTITLE_PAGES = 50
MAX_TITLE_SEARCH_QUERIES = 4

TITLE_CACHE_TTL_SECONDS = 12 * 3600
QUERY_CACHE_TTL_SECONDS = 10 * 60
TITLE_CACHE_MAX_ENTRIES = 512
QUERY_CACHE_MAX_ENTRIES = 256


class TooManyRequests(RuntimeError):
    """Raised when SubSource refuses requests with a rate limit that cannot be waited inline."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


# The SubSource quota is per API key, while searches can run across instances or
# threads in the same worker process. Every request goes through one shared
# schedule paced by X-RateLimit-* headers so concurrent callers stay under quota.
_rate_lock = threading.Lock()
_rate_state = {"blocked_until": 0.0, "last_sent": 0.0, "interval": 0.0}


def _header_get(headers, name):
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    if isinstance(headers, dict):
        target = name.lower()
        for key, item in headers.items():
            if isinstance(key, str) and key.lower() == target:
                return item
    return None


def _parse_reset(value):
    if not value:
        return None
    try:
        reset_at = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=datetime.timezone.utc)
        return reset_at.timestamp()
    except (TypeError, ValueError):
        logger.debug("Unparsable X-RateLimit-Reset value: %s", value)
        return None


def _throttle():
    with _rate_lock:
        now = time.time()
        slot = max(
            now,
            _rate_state["last_sent"] + _rate_state["interval"],
            _rate_state["blocked_until"],
        )
        wait = slot - now
        if wait > MAX_INLINE_RATE_LIMIT_WAIT_SECONDS:
            wait_seconds = math.ceil(wait)
            raise TooManyRequests(
                f"SubSource rate limit exceeded, blocked for {wait_seconds} more seconds",
                retry_after=wait_seconds,
            )
        _rate_state["last_sent"] = slot

    if wait > 0:
        logger.debug("Pacing SubSource request, waiting %.2f seconds", wait)
        time.sleep(wait)


def _record_rate_limit(headers):
    raw_remaining = _header_get(headers, "X-RateLimit-Remaining")
    if raw_remaining is None:
        return
    try:
        remaining = int(raw_remaining)
    except (TypeError, ValueError):
        return

    reset = _parse_reset(_header_get(headers, "X-RateLimit-Reset"))
    if reset is None:
        return

    time_left = reset - time.time()
    with _rate_lock:
        if remaining <= 0:
            _rate_state["blocked_until"] = max(_rate_state["blocked_until"], reset)
        if time_left > 0:
            _rate_state["interval"] = time_left / max(remaining, 1)


def _block_for(seconds):
    if seconds is None:
        return
    try:
        delay = float(seconds)
    except (TypeError, ValueError):
        return
    if not math.isfinite(delay) or delay <= 0:
        return
    with _rate_lock:
        _rate_state["blocked_until"] = max(_rate_state["blocked_until"], time.time() + delay)


class _TTLCache:
    def __init__(self, max_entries):
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries = {}

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                return None
            return value

    def set(self, key, value, ttl_seconds):
        if ttl_seconds <= 0:
            return
        now = time.monotonic()
        expires_at = now + ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, value)
            if len(self._entries) > self._max_entries:
                expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
                for k in expired:
                    self._entries.pop(k, None)
                while len(self._entries) > self._max_entries:
                    oldest_key = min(self._entries, key=lambda k: self._entries[k][0])
                    self._entries.pop(oldest_key, None)


def _retry_after_seconds(exc):
    # Prefer SubSource's absolute reset time, then its JSON retryAfter, and finally
    # the standard Retry-After header used by older API responses.
    headers = getattr(exc, "headers", None)
    reset_ts = _parse_reset(_header_get(headers, "X-RateLimit-Reset"))
    if reset_ts is not None:
        delay = reset_ts - time.time()
        return max(math.ceil(delay), 1)

    try:
        body = exc.read(64 * 1024)
        payload = json.loads(body.decode("utf-8")) if body else None
        body_delay = payload.get("retryAfter") if isinstance(payload, dict) else None
    except (OSError, UnicodeError, ValueError, AttributeError, TypeError):
        body_delay = None
    if isinstance(body_delay, (int, float)) and not isinstance(body_delay, bool):
        if body_delay >= 0:
            return max(math.ceil(body_delay), 1)

    value = _header_get(headers, "Retry-After")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return max(math.ceil(seconds), 1)


def _is_retriable_http_error(exc):
    return isinstance(exc, urllib.error.HTTPError) and exc.code in RETRY_STATUS_CODES


def _is_retriable_transport_error(exc):
    # A urllib.error.HTTPError is a subclass of URLError, so check it first and
    # only retry the transient status codes; other 4xx HTTPErrors must propagate.
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRY_STATUS_CODES
    if isinstance(exc, urllib.error.URLError):
        return True
    return isinstance(exc, (socket.timeout, TimeoutError))


def _retry_delay(attempt, exc):
    if _is_retriable_http_error(exc) and exc.code == 429:
        if hasattr(exc, "_subsource_retry_after"):
            retry_after = exc._subsource_retry_after
        else:
            retry_after = _retry_after_seconds(exc)
        if retry_after is not None:
            return retry_after
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    return min(delay, RETRY_BACKOFF_MAX_SECONDS)


def _with_transport_retry(do_request):
    # Run do_request (a single raw urllib request that returns the response body)
    # under a bounded retry loop. Transient transport failures are retried with
    # exponential backoff up to RETRY_ATTEMPTS total tries; 429 refusals with a
    # server-provided wait update the shared rate-limit schedule and wait inline
    # at most once when the wait fits within MAX_INLINE_RATE_LIMIT_WAIT_SECONDS.
    # 429 refusals without a server-provided wait fall back to exponential backoff.
    rate_limit_retried = False
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return do_request()
        except Exception as exc:  # noqa: BLE001 - re-raised below unless transient
            if _is_retriable_http_error(exc) and exc.code == 429:
                retry_after = _retry_after_seconds(exc)
                exc._subsource_retry_after = retry_after
                _block_for(retry_after)
                if attempt >= RETRY_ATTEMPTS:
                    raise
                if retry_after is not None:
                    if retry_after > MAX_INLINE_RATE_LIMIT_WAIT_SECONDS or rate_limit_retried:
                        raise
                    rate_limit_retried = True
                    exc.close()
                    logger.debug(
                        "Rate limit exceeded, waiting %s seconds and trying again",
                        retry_after,
                    )
                    # The next attempt goes through _throttle(), which holds it until the block lifts.
                    continue
                delay = _retry_delay(attempt, exc)
                exc.close()
                if delay > 0:
                    time.sleep(delay)
                continue

            if attempt >= RETRY_ATTEMPTS or not _is_retriable_transport_error(exc):
                raise
            delay = _retry_delay(attempt, exc)
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            if delay > 0:
                time.sleep(delay)


_SUBSOURCE_TO_LANGUAGE = {
    "English": ("eng", None, None),
    "Farsi_persian": ("fas", None, None),
    "Abkhazian": ("abk", None, None),
    "Afrikaans": ("afr", None, None),
    "Albanian": ("sqi", None, None),
    "Amharic": ("amh", None, None),
    "Arabic": ("ara", None, None),
    "Aragonese": ("arg", None, None),
    "Armenian": ("hye", None, None),
    "Assamese": ("asm", None, None),
    "Azerbaijani": ("aze", None, None),
    "Basque": ("eus", None, None),
    "Belarusian": ("bel", None, None),
    "Bengali": ("ben", None, None),
    "Bosnian": ("bos", None, None),
    "Brazillian Portuguese": ("por", "BR", None),
    "Breton": ("bre", None, None),
    "Bulgarian": ("bul", None, None),
    "Burmese": ("mya", None, None),
    "Catalan": ("cat", None, None),
    "Chinese BG code": ("zho", None, None),
    "Croatian": ("hrv", None, None),
    "Czech": ("ces", None, None),
    "Danish": ("dan", None, None),
    "Dutch": ("nld", None, None),
    "Espranto": ("epo", None, None),
    "Estonian": ("est", None, None),
    "Finnish": ("fin", None, None),
    "French": ("fra", None, None),
    "Gaelic": ("gla", None, None),
    "Georgian": ("kat", None, None),
    "German": ("deu", None, None),
    "Greek": ("ell", None, None),
    "Hebrew": ("heb", None, None),
    "Hindi": ("hin", None, None),
    "Hungarian": ("hun", None, None),
    "Icelandic": ("isl", None, None),
    "Igbo": ("ibo", None, None),
    "Indonesian": ("ind", None, None),
    "Interlingua": ("ina", None, None),
    "Irish": ("gle", None, None),
    "Italian": ("ita", None, None),
    "Japanese": ("jpn", None, None),
    "Kannada": ("kan", None, None),
    "Kazakh": ("kaz", None, None),
    "Khmer": ("khm", None, None),
    "Korean": ("kor", None, None),
    "Kurdish": ("kur", None, None),
    "Latvian": ("lav", None, None),
    "Lithuanian": ("lit", None, None),
    "Luxembourgish": ("ltz", None, None),
    "Macedonian": ("mkd", None, None),
    "Malay": ("msa", None, None),
    "Malayalam": ("mal", None, None),
    "Marathi": ("mar", None, None),
    "Mongolian": ("mon", None, None),
    "Navajo": ("nav", None, None),
    "Nepali": ("nep", None, None),
    "Northen Sami": ("sme", None, None),
    "Norwegian": ("nor", None, None),
    "Occitan": ("oci", None, None),
    "Polish": ("pol", None, None),
    "Portuguese": ("por", None, None),
    "Pushto": ("pus", None, None),
    "Romanian": ("ron", None, None),
    "Russian": ("rus", None, None),
    "Serbian": ("srp", None, None),
    "Sindhi": ("snd", None, None),
    "Sinhala": ("sin", None, None),
    "Slovak": ("slk", None, None),
    "Slovenian": ("slv", None, None),
    "Somali": ("som", None, None),
    "Spanish": ("spa", None, None),
    "Swahili": ("swa", None, None),
    "Swedish": ("swe", None, None),
    "Tagalog": ("tgl", None, None),
    "Tamil": ("tam", None, None),
    "Tatar": ("tat", None, None),
    "Telugu": ("tel", None, None),
    "Thai": ("tha", None, None),
    "Turkish": ("tur", None, None),
    "Turkmen": ("tuk", None, None),
    "Ukrainian": ("ukr", None, None),
    "Urdu": ("urd", None, None),
    "Uzbek": ("uzb", None, None),
    "Vietnamese": ("vie", None, None),
    "Welsh": ("cym", None, None),
}
_LANGUAGE_TO_SUBSOURCE = {value: key for key, value in _SUBSOURCE_TO_LANGUAGE.items()}
_NAME_TO_LANGUAGE = {key.lower(): value for key, value in _SUBSOURCE_TO_LANGUAGE.items()}
_NAME_TO_LANGUAGE["farsi/persian"] = ("fas", None, None)
_NAME_TO_ALPHA3 = {key: value[0] for key, value in _NAME_TO_LANGUAGE.items()}
SUPPORTED_ALPHA3 = sorted({value[0] for value in _SUBSOURCE_TO_LANGUAGE.values()})

_WS_RE = re.compile(r"\s+")
_SEASON_EPISODE_RE = re.compile(r"\bS(?P<season>\d{1,2})E(?P<episode>\d{1,4})\b", re.I)
_ALT_EPISODE_RE = re.compile(r"\b(?P<season>\d{1,2})x(?P<episode>\d{1,4})\b", re.I)
_SEASON_RE = re.compile(r"\bS(?P<season>\d{1,2})(?!E\d)\b", re.I)
# Member-level episode matcher. Tolerates a separator between the season and
# episode parts (S01E02, S01.E02, S01 E02, S01-E02) and the NxNN form, plus the
# contiguous whole-token "{season}{episode:02d}" form (e.g. "101" for S01E01).
# The (?!\d) / delimited guards stop "720" matching "720p" or "264" matching
# "x264", and stop "e02" matching "e020".


def _member_has_episode(name, season, episode):
    if season is None or episode is None:
        return False
    text = _coerce_text(name).lower()
    return bool(
        re.search(rf"\bs0*{season}[\s._-]*e0*{episode}(?!\d)", text)
        or re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", text)
        # Whole-token "{season}{episode:02d}" form (e.g. "101"). Require a
        # non-alphanumeric boundary on both sides so "720" never matches inside
        # "720p" and "264" never matches inside "x264".
        or re.search(rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])", text)
    )


def _coerce_int(value):
    if value is None or value == "" or isinstance(value, bool):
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


def _valid_subtitle_id(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or not _SUBTITLE_ID_RE.fullmatch(text):
        return None
    return text


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _clean_text(value):
    return _WS_RE.sub(" ", _coerce_text(value)).strip()


def _language_payload(language):
    if isinstance(language, dict):
        payload = dict(language)
    else:
        payload = {"alpha3": str(language)}
    payload.setdefault("alpha3", payload.get("alpha2") or "")
    if not payload.get("country") and payload.get("country_alpha2"):
        payload["country"] = payload.get("country_alpha2")
    payload.setdefault("hi", False)
    payload.setdefault("forced", False)
    return payload


def _subsource_name(language):
    payload = _language_payload(language)
    alpha3 = payload.get("alpha3")
    country = payload.get("country")
    script = payload.get("script")
    candidates = [
        (alpha3, country, script),
        (alpha3, country, None),
        (alpha3, None, script),
        (alpha3, None, None),
    ]
    for candidate in candidates:
        name = _LANGUAGE_TO_SUBSOURCE.get(candidate)
        if name:
            return name
    return None


def language_names(languages):
    names = {_subsource_name(language) for language in languages or []}
    return sorted(name for name in names if name)


def auth_headers(api_key, user_agent=USER_AGENT):
    return {
        "Accept": "application/json",
        "User-Agent": os.environ.get("SZ_USER_AGENT") or user_agent,
        "X-API-Key": api_key,
    }


def _alpha3_from_name(name):
    key = _clean_text(name).lower()
    return _NAME_TO_ALPHA3.get(key)


def _language_dict(name, hi=False, forced=False):
    key = _clean_text(name).lower()
    mapped = _NAME_TO_LANGUAGE.get(key)
    if not mapped:
        return None
    alpha3, country, script = mapped
    language = {"alpha3": alpha3, "hi": bool(hi), "forced": bool(forced)}
    if country:
        language["country_alpha2"] = country
    if script:
        language["script"] = script
    return language


def _request_delay(config):
    value = _coerce_int((config or {}).get("request_delay_ms"))
    if value is None:
        return 0
    return max(0, min(value, 5000)) / 1000.0


def _require_api_key(config):
    api_key = _clean_text((config or {}).get("api_key"))
    if not api_key:
        raise ValueError("SubSource api_key is required")
    return api_key


def _normalize_imdb_id(value):
    text = _clean_text(value).lower()
    if text.startswith("tt"):
        text = text[2:]
    text = text.lstrip("0")
    return text if text.isdigit() else None


def _result_imdb_id(result):
    if not isinstance(result, dict):
        return None
    for key in ("imdb_id", "imdbId", "imdb"):
        normalized = _normalize_imdb_id(result.get(key))
        if normalized:
            return normalized
    return None


def _ordered_candidate_titles(video, limit=None):
    video = video or {}
    if video.get("kind") == "episode":
        primary = _clean_text(video.get("series"))
        alt_series = video.get("alternative_series")
        alt_titles = video.get("alternative_titles")
        raw_alts = (
            (list(alt_series) if isinstance(alt_series, (list, tuple, set)) else [])
            + (list(alt_titles) if isinstance(alt_titles, (list, tuple, set)) else [])
        )
    else:
        primary = _clean_text(video.get("title"))
        alt_titles = video.get("alternative_titles")
        raw_alts = list(alt_titles) if isinstance(alt_titles, (list, tuple, set)) else []

    ordered = []
    seen = set()
    if primary:
        ordered.append(primary)
        seen.add(primary.casefold())

    alts = []
    for raw in raw_alts:
        cleaned = _clean_text(raw)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            seen.add(key)
            alts.append(cleaned)
    alts.sort(key=lambda item: not any("a" <= ch.lower() <= "z" for ch in item))
    ordered.extend(alts)
    return ordered[:limit] if limit is not None else ordered


def _candidate_titles(video):
    return {title.lower() for title in _ordered_candidate_titles(video)}


def _result_matches_video_title(result, video):
    video = video or {}
    expected_imdb = _normalize_imdb_id(
        video.get("series_imdb_id") if video.get("kind") == "episode" else video.get("imdb_id")
    )
    returned_imdb = _result_imdb_id(result)
    if expected_imdb and returned_imdb and returned_imdb != expected_imdb:
        return False

    titles = _candidate_titles(video)
    if not titles:
        return False
    result_titles = {_clean_text(result.get("title")).lower()}
    alternate = _clean_text(result.get("alternateTitle")).lower()
    if alternate:
        result_titles.add(alternate)
    if not any(title and (title in item or item in title) for title in titles for item in result_titles if item):
        return False
    video_year = _coerce_int(video.get("year"))
    result_year = _coerce_int(result.get("releaseYear"))
    return video_year is None or result_year is None or video_year == result_year


def _select_imdb_title_result(results, requested_imdb, video):
    raw_items = [item for item in (results or []) if isinstance(item, dict)]
    if not raw_items:
        return None
    wanted = _normalize_imdb_id(requested_imdb)
    compatible = []
    for item in raw_items:
        returned = _result_imdb_id(item)
        if wanted and returned and returned != wanted:
            continue
        if item.get("movieId") is None:
            continue
        if wanted and returned == wanted:
            return item
        compatible.append(item)
    for item in compatible:
        if _result_matches_video_title(item, video):
            return item
    # Single exact IMDb lookup hit with no conflicting IMDb ID: accept even when
    # video.title is localized and differs from SubSource's English catalog title.
    if len(raw_items) == 1 and len(compatible) == 1:
        return compatible[0]
    return None


def _title_search_params(video):
    video = video or {}
    kind = video.get("kind")
    if kind == "episode":
        imdb_id = _clean_text(video.get("series_imdb_id"))
    elif kind == "movie":
        imdb_id = _clean_text(video.get("imdb_id"))
    else:
        return []

    params = []
    season = video.get("season") if kind == "episode" else None
    if imdb_id:
        imdb = {"searchType": "imdb", "imdb": imdb_id}
        if season is not None:
            imdb["season"] = season
        params.append(imdb)
    for title in _ordered_candidate_titles(video, limit=MAX_TITLE_SEARCH_QUERIES):
        text = {"searchType": "text", "q": title.lower()}
        if season is not None:
            text["season"] = season
        params.append(text)
    return params


def parse_release_season_episode(release_info):
    season = None
    episode = None
    if isinstance(release_info, str):
        releases = (release_info,)
    elif isinstance(release_info, (list, tuple, set)):
        releases = release_info
    else:
        releases = ()
    for release in releases:
        text = _coerce_text(release)
        match = _SEASON_EPISODE_RE.search(text) or _ALT_EPISODE_RE.search(text)
        if match:
            season = int(match.group("season"))
            episode = int(match.group("episode"))
            break
        season_match = _SEASON_RE.search(text)
        if season is None and season_match:
            season = int(season_match.group("season"))
    return season, episode


def is_hearing_impaired(item):
    if item.get("hearingImpaired"):
        return True
    commentary = _clean_text(item.get("commentary")).lower()
    non_hi_tags = (
        "hi remove",
        "non hi",
        "nonhi",
        "non-hi",
        "non-sdh",
        "non sdh",
        "nonsdh",
        "sdh remove",
    )
    if any(tag in commentary for tag in non_hi_tags):
        return False
    hi_tags = ("_hi_", " hi ", ".hi.", "sdh", "_cc_", " cc ", ".cc.", "closed caption")
    return any(tag in commentary for tag in hi_tags)


def is_forced(item):
    if item.get("foreignParts"):
        return True
    commentary = _clean_text(item.get("commentary")).lower()
    return "forced" in commentary or "foreign" in commentary


def _uploader_name(item):
    uploader_id = item.get("uploaderId")
    contributors = item.get("contributors")
    if not isinstance(contributors, list):
        return ""
    for contributor in contributors:
        if isinstance(contributor, dict) and contributor.get("id") == uploader_id:
            return _clean_text(contributor.get("displayname"))
    return ""


def _release_names(item):
    releases = item.get("releaseInfo")
    if isinstance(releases, list):
        return [_clean_text(release) for release in releases if _clean_text(release)]
    text = _clean_text(releases)
    return [text] if text else []


def _release_info(item):
    return ", ".join(_release_names(item))


def _requested_variants_for_language(requested_languages, target_language):
    if isinstance(target_language, dict):
        target_name = _subsource_name(target_language)
        if not target_name:
            return []
        return [
            _language_payload(language)
            for language in requested_languages or []
            if _subsource_name(language) == target_name
        ]
    return [
        _language_payload(language)
        for language in requested_languages or []
        if _language_payload(language).get("alpha3") == target_language
    ]


def _variant_allowed(requested_languages, target_language, hi, forced):
    variants = _requested_variants_for_language(requested_languages, target_language)
    if not variants:
        return False
    for variant in variants:
        if variant.get("forced") and not forced:
            continue
        if not variant.get("forced") and forced:
            continue
        if variant.get("hi") and not hi:
            continue
        return True
    return False


def _matches_for_item(video, item, season, episode, is_pack, matched_imdb=False):
    video = video or {}
    matches = set()
    if video.get("kind") == "episode":
        matches.add("series")
        # Only claim an IMDb match when the title was actually selected by IMDb
        # id; a text-search fallback must not inflate the score with it.
        if matched_imdb and video.get("series_imdb_id"):
            matches.add("series_imdb_id")
        if season is not None and season == _coerce_int(video.get("season")):
            matches.add("season")
        if episode is not None and episode == _coerce_int(video.get("episode")):
            matches.add("episode")
        if is_pack:
            matches.add("episode")
    elif video.get("kind") == "movie":
        matches.add("title")
        if matched_imdb and video.get("imdb_id"):
            matches.add("imdb_id")
    return sorted(matches)


def _payload_for_item(video, item, season, episode, is_pack, forced=False):
    video = video or {}
    payload_season = season if season is not None else _coerce_int(video.get("season"))
    return {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": item.get("subtitleId"),
        "page_link": urllib.parse.urljoin(SITE_URL, _clean_text(item.get("link"))),
        "release_info": _release_info(item),
        "format": "zip",
        "kind": video.get("kind"),
        "season": payload_season,
        "episode": _coerce_int(video.get("episode")) if is_pack else episode,
        "is_pack": bool(is_pack),
        "forced": bool(forced),
    }


def _candidate_from_item(video, requested_languages, item, matched_imdb=False):
    if _valid_subtitle_id(item.get("subtitleId")) is None:
        return None
    hi = is_hearing_impaired(item)
    forced = is_forced(item)
    language = _language_dict(item.get("language"), hi=hi, forced=forced)
    if not language:
        return None
    if not _variant_allowed(requested_languages, language, hi, forced):
        return None

    season = None
    episode = None
    is_pack = False
    if (video or {}).get("kind") == "episode":
        season, episode = parse_release_season_episode(item.get("releaseInfo"))
        requested_season = _coerce_int((video or {}).get("season"))
        # The subtitles request already filters server side by seasonNumber and
        # episodeNumber, so only reject when a release token is present and
        # actually mismatches. Missing tokens (miniseries/DVD releases or
        # season-page packs) are treated as unknown, not as a mismatch.
        if season is not None and season != requested_season:
            return None
        if episode is not None and episode != _coerce_int((video or {}).get("episode")):
            return None
        is_pack = episode is None

    matches = _matches_for_item(video, item, season, episode, is_pack, matched_imdb)
    payload = _payload_for_item(video, item, season, episode, is_pack, forced=forced)
    score = min(100, 40 + len(matches) * 12)
    uploader = _uploader_name(item)
    return {
        "provider": PROVIDER_ID,
        "id": item.get("subtitleId"),
        "language": language,
        "release_info": _release_info(item),
        "filename": f"subsource-{item.get('subtitleId')}.zip",
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": hi,
        "display": {
            "source": "subsource-api",
            "uploader": uploader,
            "page_link": payload["page_link"],
        },
        "provider_payload": payload,
    }


def _is_subtitle_member(name):
    # Real subtitle members only: skip directory entries, archive sidecars
    # (__MACOSX/._x.srt, .DS_Store) and any AppleDouble/dotfile whose basename
    # starts with ".". The host does an exact "member in namelist" check and
    # hard-fails on a mismatch, so pinning one of these would silently deliver a
    # garbage resource fork instead of the subtitle.
    norm = str(name or "").replace("\\", "/")
    parts = norm.split("/")
    base = parts[-1]
    if norm.endswith("/") or any(part.lower() == "__macosx" for part in parts):
        return False
    if not base.lower().endswith(SUBTITLE_EXTENSIONS):
        return False
    return not base.startswith(".")


def _is_forced_member(name):
    stem = os.path.splitext(str(name or "").replace("\\", "/").rsplit("/", 1)[-1])[0].lower()
    return bool(re.search(r"(?:^|[\W_])forced(?:$|[\W_])", stem))


def _select_zip_member(data, payload):
    # List the archive with stdlib zipfile and pick the member ourselves; the host
    # then reads the named member and decodes it. We only pin a member on a
    # confident, unique match (the requested episode in a pack, or a lone
    # subtitle); otherwise we return None so the caller defers to host-side
    # episode selection, which fails loudly on a true no-match instead of
    # silently delivering the wrong member.
    payload = payload or {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        subtitles = [name for name in archive.namelist() if _is_subtitle_member(name)]
    if not subtitles:
        return None
    want_forced = bool(payload.get("forced"))
    names = subtitles if want_forced else [name for name in subtitles if not _is_forced_member(name)]
    if not names:
        raise ValueError("SubSource archive contains only forced subtitles")
    if payload.get("is_pack") and payload.get("kind") == "episode":
        season = _coerce_int(payload.get("season"))
        episode = _coerce_int(payload.get("episode"))
        episode_names = [name for name in names if _member_has_episode(name, season, episode)]
        # Pin only when exactly one member carries the requested season+episode.
        # Zero matches or several ambiguous matches defer to the host.
        if len(episode_names) == 1:
            return episode_names[0]
        return None
    # Non-pack (movie or single episode): pin only a lone subtitle. A multi-member
    # archive has nothing here to disambiguate it confidently, so defer.
    if len(names) == 1:
        return names[0]
    return None


_RAR4_MAGIC = b"Rar!\x1a\x07\x00"
_RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
_SEVEN_Z_MAGIC = b"7z\xbc\xaf\x27\x1c"


def _read_rar5_vint(body, pos, limit):
    value = 0
    shift = 0
    for _ in range(10):
        if pos >= limit:
            return None, pos
        byte = body[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
    return None, pos


def _is_valid_rar4(body):
    if not body or not body.startswith(_RAR4_MAGIC):
        return False
    pos = len(_RAR4_MAGIC)
    length = len(body)
    has_main = False
    has_file = False
    while pos < length:
        if pos + 7 > length:
            return False
        head_crc, head_type, head_flags, head_size = struct.unpack_from("<HBHH", body, pos)
        if head_size < 7 or pos + head_size > length:
            return False
        calc_crc = zlib.crc32(body[pos + 2 : pos + head_size]) & 0xFFFF
        if calc_crc != head_crc:
            return False
        if head_type == 0x73:
            # Encrypted headers (MHD_PASSWORD) cannot be extracted without a password.
            if head_flags & 0x0080:
                return False
            has_main = True
        add_size = 0
        if head_type == 0x74 or (head_flags & 0x8000):
            if head_size < 11:
                return False
            add_size = struct.unpack_from("<I", body, pos + 7)[0]
            if head_type in (0x74, 0x7A) and (head_flags & 0x0100):
                if head_size < 36:
                    return False
                high_pack = struct.unpack_from("<I", body, pos + 32)[0]
                add_size |= high_pack << 32
        if head_type == 0x74:
            # Reject split volumes and password-protected entries before handing off to host.
            if head_flags & (0x0001 | 0x0002 | 0x0004):
                return False
            if (head_flags & 0x00E0) != 0x00E0:
                has_file = True
        if pos + head_size + add_size > length:
            return False
        pos += head_size + add_size
        if head_type == 0x7B:
            break
    return has_main and has_file


def _is_valid_rar5(body):
    if not body or not body.startswith(_RAR5_MAGIC):
        return False
    pos = len(_RAR5_MAGIC)
    length = len(body)
    has_main = False
    has_file = False
    while pos < length:
        if pos + 4 > length:
            return False
        head_crc = struct.unpack_from("<I", body, pos)[0]
        head_size, header_start = _read_rar5_vint(body, pos + 4, length)
        if head_size is None or head_size <= 0 or header_start + head_size > length:
            return False
        header_end = header_start + head_size
        calc_crc = zlib.crc32(body[pos + 4 : header_end]) & 0xFFFFFFFF
        if calc_crc != head_crc:
            return False
        head_type, cursor = _read_rar5_vint(body, header_start, header_end)
        head_flags, cursor = _read_rar5_vint(body, cursor, header_end)
        if head_type is None or head_flags is None:
            return False
        extra_size = 0
        if head_flags & 0x0001:
            extra_size, cursor = _read_rar5_vint(body, cursor, header_end)
            if extra_size is None or extra_size > header_end - cursor:
                return False
        data_size = 0
        if head_flags & 0x0002:
            data_size, cursor = _read_rar5_vint(body, cursor, header_end)
            if data_size is None:
                return False
        # Reject encrypted archive headers (type 4) and split volumes.
        if head_type == 4 or (head_flags & (0x0008 | 0x0010)):
            return False
        if head_type == 1:
            has_main = True
        elif head_type == 2:
            file_limit = header_end - extra_size
            file_flags, _ = _read_rar5_vint(body, cursor, file_limit)
            if file_flags is None:
                return False
            if extra_size > 0:
                extra_pos = file_limit
                while extra_pos < header_end:
                    rec_size, extra_pos = _read_rar5_vint(body, extra_pos, header_end)
                    if rec_size is None or rec_size <= 0 or extra_pos + rec_size > header_end:
                        return False
                    rec_end = extra_pos + rec_size
                    rec_type, _ = _read_rar5_vint(body, extra_pos, rec_end)
                    if rec_type is None:
                        return False
                    # FHEXTRA_CRYPT (1): encrypted file entry.
                    if rec_type == 1:
                        return False
                    extra_pos = rec_end
            if not (file_flags & 0x0001):
                has_file = True
        if header_end + data_size > length:
            return False
        pos = header_end + data_size
        if head_type == 5:
            break
    return has_main and has_file


def _is_valid_rar(body):
    if not body:
        return False
    if body.startswith(_RAR5_MAGIC):
        return _is_valid_rar5(body)
    if body.startswith(_RAR4_MAGIC):
        return _is_valid_rar4(body)
    return False


def _is_archive_body(body):
    if not body:
        return False
    if zipfile.is_zipfile(io.BytesIO(body)):
        return True
    if body.startswith(b"Rar!"):
        return _is_valid_rar(body)
    return body.startswith(_SEVEN_Z_MAGIC)


def _is_html_body(body):
    head = (body or b"")[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or b"<body" in head
        or b"<head" in head
    )


def _archive_payload(body, payload, is_zip=None):
    # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back to the
    # host. When we can list the zip cheaply we pin the member; otherwise the host picks
    # by episode via guessit. The host detects the encoding via Subtitle.normalize().
    result = {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
    }
    member = None
    if is_zip is None:
        is_zip = zipfile.is_zipfile(io.BytesIO(body))
    if is_zip:
        member = _select_zip_member(body, payload)
    if member:
        result["member"] = member
    else:
        episode = _coerce_int((payload or {}).get("episode"))
        result["episode"] = episode if (episode is not None and episode >= 0) else None
        season = _coerce_int((payload or {}).get("season"))
        if season is not None and season >= 0:
            result["season"] = season
    return result


def _validate_payload(payload, request):
    if not isinstance(payload, dict):
        raise RuntimeError(f"SubSource returned a non-object JSON payload to {request}")
    if "success" in payload and not payload["success"]:
        logger.debug("SubSource answered unsuccessfully to %s: %s", request, str(payload)[:300])
        raise RuntimeError(f"SubSource answered unsuccessfully to {request}")
    return payload


def _api_key_digest(config):
    api_key = _clean_text((config or {}).get("api_key"))
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _title_cache_key(video, config):
    video = video or {}
    kind = video.get("kind")
    if kind == "episode":
        title = _clean_text(video.get("series")).lower()
        imdb_id = _clean_text(video.get("series_imdb_id"))
        season = _coerce_int(video.get("season"))
    else:
        title = _clean_text(video.get("title")).lower()
        imdb_id = _clean_text(video.get("imdb_id"))
        season = None
    return (
        _api_key_digest(config),
        kind,
        title,
        imdb_id,
        season,
        _coerce_int(video.get("year")),
        tuple(sorted(_candidate_titles(video))),
    )


def _query_cache_key(title_id, matched_imdb, video, requested_languages, config):
    video = video or {}
    normalized_languages = tuple(
        sorted(
            {
                (
                    _subsource_name(language) or "",
                    language.get("alpha3") or "",
                    language.get("country") or "",
                    language.get("script") or "",
                    bool(language.get("hi")),
                    bool(language.get("forced")),
                )
                for language in requested_languages
            }
        )
    )
    return (
        _api_key_digest(config),
        title_id,
        bool(matched_imdb),
        video.get("kind"),
        _coerce_int(video.get("season")),
        _coerce_int(video.get("episode")),
        normalized_languages,
    )


_STDLIB_URLOPEN = urllib.request.urlopen


class _SubSourceRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep redirects on HTTPS subsource.net hosts and never leak X-API-Key off api.subsource.net."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        parts = urllib.parse.urlsplit(resolved)
        host = (parts.hostname or "").lower()
        try:
            port = parts.port
        except ValueError:
            port = -1
        if (
            parts.scheme.lower() != "https"
            or port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
            or not (host == "subsource.net" or host.endswith(".subsource.net"))
        ):
            if fp is not None:
                fp.close()
            raise ValueError("SubSource redirect target is not allowed")
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None and host != "api.subsource.net":
            for hdr_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in [k for k in list(hdr_map) if k.lower() in {"x-api-key", "authorization", "cookie"}]:
                    del hdr_map[key]
        return redirected


class SubSourceProvider:
    def __init__(self):
        self._user_agent = _new_user_agent()
        self._opener = urllib.request.build_opener(_SubSourceRedirectHandler())
        self._title_cache = _TTLCache(TITLE_CACHE_MAX_ENTRIES)
        self._query_cache = _TTLCache(QUERY_CACHE_MAX_ENTRIES)

    def _open_request(self, request, timeout):
        if urllib.request.urlopen is not _STDLIB_URLOPEN:
            return urllib.request.urlopen(request, timeout=timeout)
        return self._opener.open(request, timeout=timeout)

    def _sleep(self, config):
        delay = _request_delay(config)
        if delay:
            time.sleep(delay)

    def _url_for_path(self, path, params=None):
        url = f"{BASE_API_URL}/{path.lstrip('/')}"
        clean_params = {key: value for key, value in (params or {}).items() if value is not None}
        if clean_params:
            url = f"{url}?{urllib.parse.urlencode(clean_params)}"
        return url

    def _http_get_json(self, path, params, config):
        api_key = _require_api_key(config)
        url = self._url_for_path(path, params)
        headers = auth_headers(api_key, self._user_agent)

        def do_request():
            _throttle()
            request = urllib.request.Request(url, headers=headers)
            with self._open_request(request, HTTP_TIMEOUT_SECONDS) as response:
                _record_rate_limit(getattr(response, "headers", None))
                try:
                    body = response.read(MAX_JSON_BYTES + 1)
                except TypeError:
                    body = response.read()
                if len(body) > MAX_JSON_BYTES:
                    raise ValueError("SubSource JSON response exceeded maximum size")
                return body

        try:
            body = _with_transport_retry(do_request)
        except urllib.error.HTTPError as exc:
            try:
                if exc.code == 429:
                    retry_after = getattr(exc, "_subsource_retry_after", None)
                    raise TooManyRequests("SubSource rate limit exceeded", retry_after=retry_after) from exc
                body = exc.read(64 * 1024).decode("utf-8", errors="replace")
                if exc.code == 400:
                    raise RuntimeError("SubSource request parameters are invalid") from exc
                if exc.code == 401:
                    raise ValueError("SubSource api_key is invalid or missing") from exc
                if exc.code == 403:
                    raise RuntimeError("SubSource access denied") from exc
                raise RuntimeError(f"SubSource API error {exc.code}: {body}") from exc
            finally:
                exc.close()
        return json.loads(body.decode("utf-8"))

    def _http_get_bytes(self, path, config):
        api_key = _require_api_key(config)
        url = self._url_for_path(path)
        headers = auth_headers(api_key, self._user_agent)

        def do_request():
            _throttle()
            request = urllib.request.Request(url, headers=headers)
            with self._open_request(request, HTTP_TIMEOUT_SECONDS) as response:
                _record_rate_limit(getattr(response, "headers", None))
                try:
                    body = response.read(MAX_DOWNLOAD_BYTES + 1)
                except TypeError:
                    body = response.read()
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("SubSource download exceeded maximum size")
                return body

        try:
            return _with_transport_retry(do_request)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                exc.close()
                raise ValueError("SubSource api_key is invalid or missing") from exc
            if exc.code == 429:
                retry_after = getattr(exc, "_subsource_retry_after", None)
                exc.close()
                raise TooManyRequests("SubSource rate limit exceeded", retry_after=retry_after) from exc
            exc.close()
            raise

    def _search_title_id(self, video, config):
        params_list = _title_search_params(video)
        if not params_list:
            return None, False
        cache_key = _title_cache_key(video, config)
        cached = self._title_cache.get(cache_key)
        if cached is not None:
            return cached

        title_label = (
            _clean_text((video or {}).get("series"))
            if (video or {}).get("kind") == "episode"
            else _clean_text((video or {}).get("title"))
        )
        for params in params_list:
            self._sleep(config)
            data = _validate_payload(
                self._http_get_json("movies/search", params, config),
                f"a title search for {title_label or 'unknown title'}",
            )
            items = data.get("data")
            if not isinstance(items, list):
                items = []
            if params.get("searchType") == "imdb":
                selected = _select_imdb_title_result(items, params.get("imdb"), video)
                if selected is not None:
                    found = (selected.get("movieId"), True)
                    self._title_cache.set(cache_key, found, TITLE_CACHE_TTL_SECONDS)
                    return found
                continue
            for result in items:
                if not isinstance(result, dict):
                    continue
                if _result_matches_video_title(result, video):
                    movie_id = result.get("movieId")
                    if movie_id is not None:
                        found = (movie_id, False)
                        self._title_cache.set(cache_key, found, TITLE_CACHE_TTL_SECONDS)
                        return found
        # A title that was not found is never cached so later additions are discovered.
        return None, False

    def search(self, video, languages, config):
        _require_api_key(config)
        video = video or {}
        config = config or {}
        requested_languages = [_language_payload(language) for language in languages or []]
        names = language_names(requested_languages)
        if not names:
            return []

        title_id, matched_imdb = self._search_title_id(video, config)
        if not title_id:
            return []

        cache_key = _query_cache_key(title_id, matched_imdb, video, requested_languages, config)
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

        # Request all wanted languages in a single comma-separated call and follow pagination.
        languages_param = ",".join(sorted({name.lower() for name in names}))
        results = []
        page = 1
        while True:
            params = {
                "language": languages_param,
                "limit": 100,
                "page": page,
                "movieId": title_id,
            }
            if video.get("kind") == "episode":
                params["seasonNumber"] = _coerce_int(video.get("season"))
                params["episodeNumber"] = _coerce_int(video.get("episode"))
            self._sleep(config)
            data = _validate_payload(
                self._http_get_json("subtitles", params, config),
                f"a subtitles search on page {page}",
            )
            raw_items = data.get("data")
            items = raw_items if isinstance(raw_items, list) else []
            logger.debug("Query returned %d subtitles on page %d", len(items), page)
            for item in items:
                if not isinstance(item, dict):
                    continue
                candidate = _candidate_from_item(video, requested_languages, item, matched_imdb)
                if candidate:
                    results.append(candidate)

            pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
            total_pages = _coerce_int(pagination.get("pages")) or 1
            if not items or page >= total_pages or page >= MAX_SUBTITLE_PAGES:
                break
            page += 1

        if results:
            self._query_cache.set(cache_key, copy.deepcopy(results), QUERY_CACHE_TTL_SECONDS)
        else:
            logger.debug("No SubSource subtitles found for title %s in languages %s", title_id, languages_param)
        return results

    def download(self, provider_payload, language, config):
        del language
        _require_api_key(config)
        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("SubSource download payload belongs to another provider")
        subtitle_id = _valid_subtitle_id(payload.get("subtitle_id"))
        if subtitle_id is None:
            raise ValueError("SubSource download requires a valid subtitle_id")
        body = self._http_get_bytes(f"subtitles/{subtitle_id}/download", config or {})
        if not body or not body.strip():
            raise ValueError(f"SubSource empty download for subtitle {subtitle_id}")
        if _is_html_body(body):
            raise ValueError(f"SubSource returned an HTML/error page for subtitle {subtitle_id}")
        if body.startswith(b"Rar!"):
            if not _is_valid_rar(body):
                logger.error("Could not read RAR subtitle from SubSource subtitle %s", subtitle_id)
                return None
            return _archive_payload(body, payload, is_zip=False)
        if zipfile.is_zipfile(io.BytesIO(body)):
            try:
                return _archive_payload(body, payload, is_zip=True)
            except (zipfile.BadZipFile, OSError) as exc:
                logger.error("Could not read ZIP subtitle from SubSource subtitle %s: %r", subtitle_id, exc)
                return None
        if body.startswith(b"PK\x03\x04"):
            logger.error("Could not read ZIP subtitle from SubSource subtitle %s", subtitle_id)
            return None
        if body.startswith(_SEVEN_Z_MAGIC):
            return _archive_payload(body, payload, is_zip=False)
        logger.error("Could not read subtitle archive from SubSource subtitle %s", subtitle_id)
        return None
