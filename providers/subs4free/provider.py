"""Subs4Free provider for the Bazarr+ Provider Hub catalog."""

import base64
import contextlib
import contextvars
import datetime
import email.utils
import hashlib
import html
import http.client
import io
import json
import logging
import math
import random
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import Cookie, CookieJar

import ua_generator
from ua_generator.options import Options

logger = logging.getLogger(__name__)

PROVIDER_ID = "subs4free"
BASE_URL = "https://www.subs4free.info"
# The host whose Anubis clearance cookie the search, detail and getSub.php calls need.
# Only a failed gate here renews the identity; other subs4free.info hosts do not.
_SITE_HOST = urllib.parse.urlparse(BASE_URL).hostname
SEARCH_URL = f"{BASE_URL}/search_report.php"
DOWNLOAD_URL = f"{BASE_URL}/getSub.php"
HTTP_TIMEOUT_SECONDS = 15
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 2 * 1024 * 1024
MAX_FLARESOLVERR_BYTES = 16 * 1024 * 1024
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 25000
MIN_FLARESOLVERR_TIMEOUT_MS = 5000
MAX_FLARESOLVERR_TIMEOUT_MS = 60000
FLARESOLVERR_ANUBIS_ATTEMPTS = 3
MAX_POW_DIFFICULTY = 8
MAX_POW_ITERATIONS = 2_000_000
MAX_ANUBIS_DELAY_SECONDS = 30
# subs4free.info sits behind Anubis (itself behind Cloudflare). Every page answers 200 with
# a proof-of-work challenge until the session holds an Anubis auth cookie. Solve inline,
# and on a failed solve renew the browser identity (UA + cookies) before trying again.
CHALLENGE_RETRY_ATTEMPTS = 3
# One site call, all attempts, solves and backoff included. Running out aborts the call;
# it is never retried.
SITE_CALL_BUDGET_SECONDS = 60
# One search or download, every site call and request delay included, gets the
# operation_timeout_seconds config value. The host reads every *_timeout_seconds key and
# gives the worker that much plus 30 s (and never less than its own worker timeout), so
# the provider stops first and reports ServiceUnavailable, instead of the host killing the
# worker and backing the provider off for an hour. A search that runs out after finding
# results returns them.
DEFAULT_OPERATION_TIMEOUT_SECONDS = 90
MIN_OPERATION_TIMEOUT_SECONDS = 30
MAX_OPERATION_TIMEOUT_SECONDS = 600
RETRY_BACKOFF_SECONDS = 0.5
ANUBIS_PASS_PATH = "/.within.website/x/cmd/anubis/api/pass-challenge"
SUPPORTED_LANGUAGES = {
    "ell": "el",
    "eng": "en",
}
ALPHA2_TO_ALPHA3 = {value: key for key, value in SUPPORTED_LANGUAGES.items()}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")

_ROW_RE = re.compile(
    r"<div\s+class=[\"'][^\"']*\bmovie-details\b[^\"']*[\"'][^>]*>(?P<body>.*?)(?=<div\s+class=[\"'][^\"']*\bmovie-details\b|\Z)",
    re.I | re.S,
)
_HEADING_RE = re.compile(
    r"<a\b(?=[^>]*\bclass=[\"'][^\"']*\bmovie-heading\b)[^>]*>",
    re.I | re.S,
)
_FIRST_ANCHOR_RE = re.compile(r"<a\b[^<>]*>", re.I | re.ASCII)
_A_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_DATES_HEADER_RE = re.compile(r"dates_header", re.I | re.ASCII)
_TD_CLOSE_RE = re.compile(r"</td>", re.I | re.ASCII)
_MOVIE_INFO_RE = re.compile(r"movie-info", re.I | re.ASCII)
_P_OPEN_RE = re.compile(r"<p\b[^<>]*>", re.I | re.ASCII)
_P_CLOSE_RE = re.compile(r"</p>", re.I | re.ASCII)
_SPAN_RE = re.compile(r"<span\b[^>]*>(?P<text>.*?)</span>", re.I | re.S)
_UNDERLINE_RE = re.compile(r"<u\b[^<>]*>(?P<text>[^<>]*)</u>", re.I | re.ASCII)
_PAREN_YEAR_RE = re.compile(r"\(((?:19|20)\d{2})\)")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_OPTION_OPEN_RE = re.compile(r"<option\b(?P<attrs>[^<>]*)>", re.I)
_OPTION_CLOSE_RE = re.compile(r"</option>", re.I | re.ASCII)
_VALUE_ATTR_RE = re.compile(r"""\bvalue\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_UPLOADER_RE = re.compile(r"Uploaded\s+by\s*<a\b[^>]*>(?P<name>.*?)</a>", re.I | re.S)
_DOWNLOADS_RE = re.compile(r"<b>\s*(?P<count>\d+)\s*</b>\s*DLs", re.I)
_ID_INPUT_RE = re.compile(
    r"<input\b(?=[^>]*\bname=[\"']id[\"'])(?=[^>]*\bvalue=[\"'](?P<id>[^\"']+)[\"'])[^>]*>",
    re.I | re.S,
)
_IMAGE_INPUT_RE = re.compile(
    r"<input\b(?=[^>]*\btype=[\"']image[\"'])[^>]*>",
    re.I | re.S,
)
_META_REFRESH_RE = re.compile(
    r"""<meta\s+http-equiv=["']refresh["']\s+content=["'](?P<delay>\d+);\s*url=(?P<url>[^"']+)["']""",
    re.I,
)
_ANUBIS_CHALLENGE_MARKER_RE = re.compile(
    r"""<script\b[^>]*\bid\s*=\s*["']anubis_challenge["']""", re.I
)
_ANUBIS_CHALLENGE_OPEN_RE = re.compile(
    r"""<script\s+id=["']anubis_challenge["'][^<>]*>""",
    re.I,
)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.I | re.ASCII)
# Anubis can append a hash of its cookie settings to the name (DynamicCookieSuffix), as in
# techaro.lol-anubis-auth-347ddb4a.
_ANUBIS_AUTH_COOKIE_RE = re.compile(r"-anubis-auth(?:-[0-9a-f]+)?\Z")
# getSub.php answers a flagged client with "Refresh timorias [1]" or "Polla alla isxiei
# timoria..." (Greeklish for "punishment"): an anti-flood penalty on the client IP.
_PENALTY_RE = re.compile(rb"^(?:Refresh\s+timorias\b|Polla\s+alla\s+isxiei\s+timoria\b)", re.I)
_PENALTY_BODY_MAX_BYTES = 512
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_FORCED_MEMBER_RE = re.compile(r"(?:^|/)forced(?:subs?)?(?=/|$)|[._\-\s\[(]forced(?:subs?)?(?:$|[._\-\s\])])", re.I)


def build_queries(video):
    video = video or {}
    if video.get("kind") != "movie":
        return []
    titles = []
    seen_titles = set()
    for raw in [video.get("title")] + list(video.get("alternative_titles") or []):
        cleaned = (_coerce_text(raw) or "").strip()
        key = cleaned.lower()
        if cleaned and key not in seen_titles:
            seen_titles.add(key)
            titles.append(cleaned)
    if not titles:
        return []
    year = video.get("year")
    queries = []
    for title in titles:
        if year:
            queries.append(f"{title} {year}")
        queries.append(title)
    return queries


def _extract_dates_header(text):
    source = text or ""
    marker = _DATES_HEADER_RE.search(source)
    if not marker:
        return None, None
    td_close = _TD_CLOSE_RE.search(source, marker.end())
    snippet = source[marker.end():td_close.start()] if td_close else source[marker.end():marker.end() + 2048]
    title_match = _UNDERLINE_RE.search(snippet)
    header_title = _clean_text(title_match.group("text")) if title_match else None
    year_match = _PAREN_YEAR_RE.search(snippet)
    header_year = int(year_match.group(1)) if year_match else None
    return header_title or None, header_year


def parse_search_results(body):
    text = _decode(body)
    header_title, header_year = _extract_dates_header(text)
    rows = []
    seen = set()
    for match in _ROW_RE.finditer(text):
        row = match.group("body")
        heading = _HEADING_RE.search(row) or _FIRST_ANCHOR_RE.search(row)
        if not heading:
            continue
        tag = heading.group(0)
        href = _attr(tag, "href")
        if not href:
            continue
        release_info = _release_from_row(row, tag)
        if not release_info:
            continue
        language = _language_from_row(row, tag, href)
        if not language:
            continue
        detail_url = _absolute_url(href)
        key = (detail_url, language)
        if key in seen:
            continue
        seen.add(key)
        alpha2 = SUPPORTED_LANGUAGES[language]
        years = _years_from_text(release_info)
        if not years and header_year:
            years = [header_year]
        rows.append(
            {
                "id": _subtitle_id_from_url(detail_url),
                "detail_url": detail_url,
                "language": language,
                "alpha2": alpha2,
                "release_info": release_info,
                "title": _movie_title_from_release(release_info) or header_title or "",
                "year": _release_year_from_text(release_info) or header_year,
                "years": years,
                "page_title": header_title,
                "page_year": header_year,
                "uploader": _uploader_from_row(row),
                "downloads": _downloads_from_row(row),
            }
        )
    return rows


def _iter_options(text):
    source = text or ""
    pos = 0
    while True:
        match = _OPTION_OPEN_RE.search(source, pos)
        if not match:
            break
        val_match = _VALUE_ATTR_RE.search(match.group("attrs"))
        if not val_match:
            pos = match.end()
            continue
        raw_value = val_match.group("dq") if val_match.group("dq") is not None else val_match.group("sq")
        if not raw_value:
            pos = match.end()
            continue
        close_match = _OPTION_CLOSE_RE.search(source, match.end())
        if not close_match:
            break
        yield raw_value, source[match.end():close_match.start()]
        pos = close_match.end()


def parse_suggestions(body):
    rows = []
    for raw_value, raw_title in _iter_options(_decode(body)):
        row = _suggestion_from_option(raw_value, raw_title)
        if row:
            rows.append(row)
    return rows


def parse_download_form(body):
    text = _decode(body)
    id_match = _ID_INPUT_RE.search(text)
    if not id_match:
        raise ValueError("subs4free download form id was not found")
    image_match = _IMAGE_INPUT_RE.search(text)
    image_tag = image_match.group(0) if image_match else ""
    return {
        "id": html.unescape(id_match.group("id")),
        "width": _dimension(_attr(image_tag, "width")),
        "height": _dimension(_attr(image_tag, "height")),
    }


class APIThrottled(Exception):
    """subs4free refused the download because of its anti-flood penalty.

    The penalty is short (it cleared within minutes in live checks), so this is a rate
    limit rather than a quota. The worker maps this class name onto the host's counted
    APIThrottled: the provider sits out the current run, and repeated refusals pause it
    for 10 minutes by default.
    """


def extract_download(body, payload=None):
    payload = payload or {}
    # Reject broken responses: getSub.php can answer with an empty stream or an HTML/error
    # page that otherwise looks like a successful download.
    if not body or not body.strip():
        raise ValueError("subs4free returned an empty download")
    if _is_refused_download(body):
        raise APIThrottled(
            "subs4free refused the download: the site's anti-flood penalty is active for this IP"
        )
    if _is_html_body(body):
        raise ValueError("subs4free returned an HTML/error page instead of a subtitle")
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back to the
        # host, which lists it, detects encoding, and picks the member. A subs4free zip is
        # one release for one movie in one language, but it can still bundle several subtitle
        # members (e.g. variant cuts). This is a movie-only provider, so there is no episode
        # to select on: the host's episode pick has no signal. When we can list a zip we pin
        # the member whose filename overlaps the scored release_info (the old
        # select_subtitle_file intent); on rar, a single member, or no unique winner we fall
        # back to the host (carrying the always-None movie episode).
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_release_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            archive["episode"] = payload.get("episode")
        return archive
    # Direct, non-archive subtitle body.
    return _content_payload(body, _format_from_filename(payload.get("filename")))


def _select_release_member(body, payload):
    # Pin the zip member matching the scored release_info, reproducing the old
    # select_subtitle_file() intent: choose the filename whose tokens overlap the provider's
    # release_info (its filename slug carries the same release string). Listing only, no
    # extraction or decoding: the host reads the named member and runs chardet. Returns None
    # for rar/7z (not stdlib-listable), a single member (nothing to disambiguate), no
    # release_info to score on, or no unique winner, so the caller defers to the host.
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body)):
        return None
    wants_forced = bool(payload.get("forced"))
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        all_names = archive.namelist()
    visible = [
        entry
        for entry in all_names
        if not entry.endswith(("/", "\\"))
        and _subtitle_extension(entry)
        and not any(seg == "__MACOSX" or seg.startswith(".") for seg in entry.replace("\\", "/").split("/") if seg)
    ]
    members = [entry for entry in visible if wants_forced or not _FORCED_MEMBER_RE.search(entry.replace("\\", "/").rsplit(".", 1)[0])]
    if len(members) < len(visible):
        if not members:
            raise ValueError("subs4free archive contains only forced subtitles")
        if len(members) == 1:
            return members[0]
    if len(members) < 2:
        return None  # a lone member: the host's episode pick already lands here
    release_tokens = set(_tokens(payload.get("release_info") or payload.get("filename")))
    if not release_tokens:
        return None  # nothing to disambiguate on; let the host pick
    best, best_score, tied = None, 0, False
    for name in members:
        score = _member_release_score(name, release_tokens)
        if score > best_score:
            best, best_score, tied = name, score, False
        elif score == best_score and best is not None:
            tied = True
    if best is None or best_score <= 0 or tied:
        return None  # cannot confidently disambiguate; defer to the host
    return best


def _member_release_score(name, release_tokens):
    # Mirror the old select_subtitle_file scoring: overlap count between the release_info
    # tokens and the member filename tokens.
    name_tokens = set(_tokens(name.replace("\\", "/").rsplit("/", 1)[-1]))
    return len(release_tokens.intersection(name_tokens))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _is_refused_download(body):
    # A refused download is a 302 from getSub.php back to the subtitle's detail page. Its
    # short body names the penalty; once the redirect is followed the response is that
    # detail page, which still carries the getSub.php form. Archives are never refusals,
    # and only the site's short refusal messages count, so subtitle dialogue is safe.
    if _is_archive_body(body):
        return False
    if len(body) <= _PENALTY_BODY_MAX_BYTES and _PENALTY_RE.search(body.lstrip()):
        return True
    if not _is_html_body(body):
        return False
    text = _decode(body)
    return "getSub.php" in text and _ID_INPUT_RE.search(text) is not None


def _is_html_body(body):
    if not body:
        return False
    head = body[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or head.startswith(b"<!--")
        or b"<body" in head
        or b"<head" in head
    )


def _parse_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def derive_matches(video, item):
    video = video or {}
    release = item.get("release_info") if isinstance(item, dict) else item
    release_norm = _normalize(release)
    release_tokens = set(release_norm.split())
    page_title_tokens = set(_tokens(item.get("page_title"))) if isinstance(item, dict) and item.get("page_title") else set()
    page_year = item.get("page_year") if isinstance(item, dict) else None
    matches = []
    candidate_titles = [video.get("title")] + list(video.get("alternative_titles") or [])
    for candidate_title in candidate_titles:
        title_tokens = _tokens(candidate_title)
        if title_tokens and (
            all(token in release_tokens for token in title_tokens)
            or (page_title_tokens and all(token in page_title_tokens for token in title_tokens))
        ):
            matches.append("title")
            break
    year = video.get("year")
    parsed_year = _parse_int(year)
    parsed_page_year = _parse_int(page_year)
    if year and not isinstance(year, bool) and (
        str(year) in release_tokens
        or (parsed_year is not None and parsed_page_year is not None and parsed_page_year == parsed_year)
    ):
        matches.append("year")
    if _coerce_text(video.get("resolution")) and _normalize(video.get("resolution")) in release_tokens:
        matches.append("resolution")
    if _matches_token_table(video.get("source"), _SOURCE_TOKENS, release_tokens):
        matches.append("source")
    if _matches_token_table(video.get("video_codec"), _VIDEO_CODEC_TOKENS, release_tokens):
        matches.append("video_codec")
    if _matches_token_table(video.get("audio_codec"), _AUDIO_CODEC_TOKENS, release_tokens):
        matches.append("audio_codec")
    release_group = _coerce_text(video.get("release_group"))
    if release_group and _normalize_release_group(release_group) in _normalize_release_group(release):
        matches.append("release_group")
    return matches


def compute_score(video, item):
    matches = set(derive_matches(video, item))
    if {"title", "year"}.issubset(matches):
        return 100
    if "title" in matches:
        return 90
    return 60


class Subs4FreeError(RuntimeError):
    """Base class for Subs4Free failures."""


class RateLimited(Subs4FreeError):
    """The upstream service asked the caller to slow down.

    retry_after is the site's Retry-After in seconds, when it sent a usable one. The
    worker passes it to the host, which keeps the provider out at least that long.
    """

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after_seconds(value):
    # Retry-After is either delta-seconds or an HTTP-date (RFC 9110, section 10.2.3).
    # Anything unparseable, non-finite, or already past is ignored.
    value = (value or "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        seconds = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


class ServiceUnavailable(Subs4FreeError):
    """The upstream service is not currently usable."""

    # Set when the provider's own time budget ran out. The host only sees the class name,
    # so this never crosses the worker boundary; search uses it to keep partial results.
    budget_exhausted = False


def _budget_exhausted(stage):
    error = ServiceUnavailable(f"subs4free stage={stage} budget_exhausted")
    error.budget_exhausted = True
    return error


def is_anubis_challenge(url, status_code=0):
    return "/.within.website/" in (url or "") or (
        status_code in (307, 401, 403) and ".within.website" in (url or "")
    )


def _extract_anubis_challenge(html_text):
    meta_match = _META_REFRESH_RE.search(html_text or "")
    if meta_match and "/.within.website/" in meta_match.group("url"):
        return {
            "method": "metarefresh",
            "redirect_url": html.unescape(meta_match.group("url")),
            "delay": int(meta_match.group("delay")),
            "difficulty": 0,
        }
    text = html_text or ""
    match = _ANUBIS_CHALLENGE_OPEN_RE.search(text)
    if not match:
        return None
    close_match = _SCRIPT_CLOSE_RE.search(text, match.end())
    if not close_match:
        return None
    try:
        data = json.loads(text[match.end():close_match.start()].strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    challenge = data.get("challenge")
    if isinstance(challenge, str):
        # Older Anubis builds publish the random data as a bare string, with the id (if
        # any) at the top level and the policy only under "rules".
        challenge = {"id": data.get("id") or challenge, "randomData": challenge}
    if not isinstance(challenge, dict) or "randomData" not in challenge or "id" not in challenge:
        return None
    if any(not isinstance(challenge[key], str) or not challenge[key] for key in ("id", "randomData")):
        return None
    # Anubis >= 1.2x also publishes the policy under "rules"; older builds only carry the
    # values on the challenge itself.
    rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
    try:
        raw_difficulty = challenge.get("difficulty", rules.get("difficulty", 4))
        if isinstance(raw_difficulty, bool):
            return None
        difficulty = int(raw_difficulty)
    except (TypeError, ValueError, OverflowError):
        return None
    if difficulty < 0:
        return None
    method = (
        challenge.get("method")
        or challenge.get("algorithm")
        or rules.get("method")
        or rules.get("algorithm")
        or "fast"
    )
    return {
        "id": challenge["id"],
        "randomData": challenge["randomData"],
        "difficulty": difficulty,
        "method": method,
    }


def _solve_pow(random_data, difficulty, deadline=None):
    if not (0 <= difficulty <= MAX_POW_DIFFICULTY):
        raise _budget_exhausted("proof_of_work")
    prefix = "0" * difficulty
    nonce = 0
    while nonce < MAX_POW_ITERATIONS:
        if deadline is not None and time.monotonic() >= deadline:
            raise _budget_exhausted("proof_of_work")
        digest = hashlib.sha256(f"{random_data}{nonce}".encode("utf-8")).hexdigest()
        if digest.startswith(prefix):
            return nonce, digest
        nonce += 1
    raise _budget_exhausted("proof_of_work")


def _solve_preact(random_data, difficulty):
    return hashlib.sha256(random_data.encode("utf-8")).hexdigest(), min(max(difficulty, 0) * 0.125, MAX_ANUBIS_DELAY_SECONDS)


def _is_anubis_response(url, status_code, body):
    text = _decode(body[:65536] if isinstance(body, bytes) else body)
    return bool(
        is_anubis_challenge(url, status_code)
        or _ANUBIS_CHALLENGE_MARKER_RE.search(text)
        or _extract_anubis_challenge(text)
    )


def _renews_identity(url):
    return (urllib.parse.urlparse(url or "").hostname or "").lower() == _SITE_HOST


def _remaining(deadline, stage):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _budget_exhausted(stage)
    return remaining


def _request_timeout(timeout, deadline, stage):
    return min(timeout, _remaining(deadline, stage))


def _budget_sleep(seconds, deadline, stage):
    if seconds >= _remaining(deadline, stage):
        raise _budget_exhausted(stage)
    time.sleep(seconds)


_CLOUDFLARE_MARKERS = (
    b"just a moment",
    b"cf-chl",
    b"/cdn-cgi/challenge-platform",
    b"attention required! | cloudflare",
    b"checking your browser",
)


def _is_cloudflare_response(status_code, headers, body):
    if headers:
        mitigated = str(headers.get("cf-mitigated") or headers.get("CF-Mitigated") or "").lower()
        if "challenge" in mitigated:
            return True
    if status_code not in (403, 503, 520, 521, 522, 523, 524):
        return False
    sample = (body or b"")[:65536].lower()
    return any(marker in sample for marker in _CLOUDFLARE_MARKERS)


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    value = (config or {}).get("flaresolverr_timeout_ms")
    parsed = _parse_int(value)
    raw = parsed if parsed else DEFAULT_FLARESOLVERR_TIMEOUT_MS
    return min(max(raw, MIN_FLARESOLVERR_TIMEOUT_MS), MAX_FLARESOLVERR_TIMEOUT_MS)


def _validate_flaresolverr_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("subs4free flaresolverr_url must use http or https")
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise ValueError("subs4free flaresolverr_url must use http or https") from exc
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        raise ValueError("subs4free flaresolverr_url must use http or https")
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return raw, (scheme, host, effective_port)


class _FlareSolverrRedirectGuard(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin):
        self._origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
            _, origin = _validate_flaresolverr_url(resolved)
            if origin != self._origin:
                raise ValueError("subs4free FlareSolverr redirect changed origin")
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _check_subs4free_url(url):
    p = urllib.parse.urlsplit(str(url or ""))
    host = (p.hostname or "").lower()
    if p.scheme.lower() != "https" or p.port not in (None, 443) or p.username is not None or p.password is not None:
        raise ValueError("subs4free URL must target https://www.subs4free.info")
    if host != "subs4free.info" and not host.endswith(".subs4free.info"):
        raise ValueError("subs4free URL must target https://www.subs4free.info")
    return str(url)


class _Subs4FreeRedirectGuard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            resolved = _check_subs4free_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # The pass endpoint answers 302 with the auth cookie. Keep that response (the cookie
    # processor has already stored the cookie) instead of following it to the resource.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _DeadlineWatch:
    """Cut every socket of a site call at its deadline, including after TLS wraps it.

    A socket timeout only limits inactivity. Duplicates keep the same underlying
    connection reachable while urllib reads trickling headers, bodies or redirects.
    DNS lookup itself is not interruptible; connect checks the deadline when it returns.
    """

    def __init__(self, deadline):
        self.deadline = deadline
        self.fired = False
        self._done = False
        self._cutters = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(_remaining(deadline, "request"), self.cut)
        self._timer.name = "subs4free-deadline"
        self._timer.daemon = True
        self._timer.start()

    def add(self, sock):
        cutter = sock.dup()
        with self._lock:
            if not self.fired:
                self._cutters.append(cutter)
                return
        cutter.close()
        raise _budget_exhausted("connect")

    def cut(self):
        with self._lock:
            if self._done:
                return
            self.fired = True
            for cutter in self._cutters:
                try:
                    cutter.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def finish(self):
        self._timer.cancel()
        with self._lock:
            self._done = True
            expired = self.fired or time.monotonic() >= self.deadline
            cutters, self._cutters = self._cutters, []
        for cutter in cutters:
            cutter.close()
        self._timer.join()
        return expired

    def connect(self, address, timeout, source_address=None):
        host, port = address
        limit = timeout if isinstance(timeout, (int, float)) else None
        failure = None
        for family, kind, proto, _name, target in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
            remaining = _remaining(self.deadline, "connect")
            sock = socket.socket(family, kind, proto)
            try:
                self.add(sock)
                sock.settimeout(remaining if limit is None else min(limit, remaining))
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                _remaining(self.deadline, "connect")
                return sock
            except OSError as error:
                sock.close()
                failure = error
            except BaseException:
                sock.close()
                raise
        _remaining(self.deadline, "connect")
        raise failure or OSError("name resolution returned no address")


_ACTIVE_WATCH = contextvars.ContextVar("subs4free_request_watch", default=None)


class _WatchedConnection:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        watch = _ACTIVE_WATCH.get()
        if watch is not None:
            self._create_connection = watch.connect


class _WatchedHTTPConnection(_WatchedConnection, http.client.HTTPConnection):
    pass


class _WatchedHTTPSConnection(_WatchedConnection, http.client.HTTPSConnection):
    pass


class _WatchedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_WatchedHTTPConnection, req)


class _WatchedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_WatchedHTTPSConnection, req, context=self._context)


class Subs4FreeProvider:
    def __init__(self):
        self._user_agent = None
        self._operation_deadline = None
        self._operation_config = None
        self._last_response_headers = {}
        self._new_identity()

    def _new_identity(self):
        # A rejected identity includes its browser header and cookies. Keep the next
        # attempt isolated instead of replaying either half of that pair.
        previous = self._user_agent
        user_agent = previous
        for _ in range(3):
            user_agent = ua_generator.generate(
                device="desktop",
                platform=("linux", "windows"),
                browser=("firefox", "chrome"),
                options=Options(latest_versions=True),
            ).text
            if user_agent != previous:
                break
        self._user_agent = user_agent
        self._cookie_jar = CookieJar()
        cookies = urllib.request.HTTPCookieProcessor(self._cookie_jar)
        self._opener = urllib.request.build_opener(
            cookies, _Subs4FreeRedirectGuard(), _WatchedHTTPHandler, _WatchedHTTPSHandler
        )
        self._pass_opener = urllib.request.build_opener(
            cookies, _NoRedirect(), _WatchedHTTPHandler, _WatchedHTTPSHandler
        )

    @contextlib.contextmanager
    def _operation_budget(self, config):
        self._operation_deadline = time.monotonic() + _operation_timeout_seconds(config)
        self._operation_config = dict(config or {})
        try:
            yield
        finally:
            self._operation_deadline = None
            self._operation_config = None

    def search(self, video, languages, config):
        if (video or {}).get("kind") != "movie":
            return []
        requested = {
            _alpha3_for_language(language)
            for language in languages or []
            if not (isinstance(language, dict) and (language.get("forced") or language.get("hi")))
        }
        requested = {language for language in requested if language in SUPPORTED_LANGUAGES}
        if not requested:
            return []
        with self._operation_budget(config):
            return self._search(video, requested, config)

    def _search(self, video, requested, config):
        results = []
        seen = set()
        covered_languages = set()
        exhausted = None
        for query in build_queries(video):
            candidates = []
            try:
                self._collect_candidates(video, query, config, candidates)
            except ServiceUnavailable as error:
                if not error.budget_exhausted:
                    raise
                exhausted = error
            accepted = _accepted_candidates(video, candidates, requested, seen)
            covered_languages.update(item["language"] for item in accepted)
            results.extend(self._result(video, item) for item in accepted)
            if exhausted or requested.issubset(covered_languages):
                break
        if exhausted:
            if not results:
                raise exhausted
            logger.warning("subs4free search ran out of its time budget; returning the %s results found", len(results))
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _collect_candidates(self, video, query, config, candidates):
        # Appends as it goes, so rows already parsed survive a budget that runs out later.
        _sleep(config, self._operation_deadline)
        search_url = _search_url(query)
        body = self._http_get(search_url, referer=BASE_URL)
        candidates.extend(parse_search_results(body))
        for suggestion in parse_suggestions(body):
            if not _suggestion_matches(video, suggestion):
                continue
            _sleep(config, self._operation_deadline)
            candidates.extend(parse_search_results(self._http_get(suggestion["url"], referer=search_url)))

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        detail_url = payload.get("detail_url")
        if not detail_url:
            raise ValueError("subs4free download requires detail_url")
        detail_url = _check_subs4free_url(detail_url)
        with self._operation_budget(config):
            return self._download(payload, detail_url, config)

    def _download(self, payload, detail_url, config):
        _sleep(config, self._operation_deadline)
        page = self._http_get(detail_url, referer=BASE_URL)
        form = parse_download_form(page)
        # The legacy "anti-block" calls (images.subs4free.info and two subs4series.com
        # pages) only detected ISP blocking for visitors in Greece; getSub.php does not
        # depend on them, so the POST follows the detail page directly.
        post_data = {
            "id": form["id"],
            "x": str(random.randint(0, max(form["width"], 1))),
            "y": str(random.randint(0, max(form["height"], 1))),
        }
        _sleep(config, self._operation_deadline)
        body = self._http_post(DOWNLOAD_URL, post_data, referer=detail_url)
        return extract_download(body, payload)

    def _result(self, video, item):
        alpha3 = item["language"]
        alpha2 = SUPPORTED_LANGUAGES[alpha3]
        matches = derive_matches(video, item)
        score = compute_score(video, item)
        filename = f"subs4free.{_slug(item['release_info'])}.{alpha2}.zip"
        return {
            "provider": PROVIDER_ID,
            "id": f"subs4free-{item['id']}-{alpha3}",
            "language": {
                "alpha3": alpha3,
                "alpha2": alpha2,
                "hi": False,
                "forced": False,
            },
            "release_info": item["release_info"],
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": item["detail_url"],
            "display": {
                "source": "subs4free",
                "release": item["release_info"],
                "uploader": item.get("uploader"),
                "downloads": item.get("downloads"),
                "detail_url": item["detail_url"],
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "detail_url": item["detail_url"],
                "filename": filename,
                "release_info": item["release_info"],
                "language": alpha3,
                "season": item.get("season"),
                "episode": item.get("episode"),
            },
        }

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, config=None):
        safe_url = _check_subs4free_url(url)

        def build():
            return urllib.request.Request(safe_url, headers=_headers(self._user_agent, referer))

        return self._open_with_anubis(
            build, safe_url, timeout, config=config if config is not None else self._operation_config
        )

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, referer=None, config=None):
        safe_url = _check_subs4free_url(url)
        encoded = urllib.parse.urlencode(data).encode("utf-8")

        def build():
            headers = _headers(self._user_agent, referer)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            return urllib.request.Request(safe_url, data=encoded, headers=headers, method="POST")

        # A POST interrupted by a challenge is re-sent once the gate clears; the pass
        # endpoint redirects back to the page the form lives on. A failed gate here never
        # renews the identity: getSub.php only serves a session that has opened the
        # subtitle's page, so a POST from a new session bounces to that page and would be
        # misread as the anti-flood penalty.
        return self._open_with_anubis(
            build,
            safe_url,
            timeout,
            redir_url=referer,
            renew_identity=False,
            is_post=True,
            config=config if config is not None else self._operation_config,
        )

    def _fetch(self, request, timeout, opener=None):
        # Return error bodies too: a gate can ride on a 401/403 and must still be read.
        self._last_response_headers = {}
        try:
            with (opener or self._opener).open(request, timeout=timeout) as response:
                self._last_response_headers = response.headers or {}
                body = response.read(MAX_DOWNLOAD_BYTES + 1)
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("subs4free response exceeded size limit")
                return response.getcode(), response.geturl(), body
        except urllib.error.HTTPError as error:
            try:
                self._last_response_headers = error.headers or {}
                if error.code == 429:
                    # Raised here, where the headers are still at hand, so the site's
                    # Retry-After reaches the host on every request (page, challenge, pass).
                    raise RateLimited(
                        "subs4free rate limited the request",
                        retry_after=_retry_after_seconds((error.headers or {}).get("Retry-After")),
                    ) from None
                try:
                    body = error.read(MAX_ERROR_BYTES + 1)[:MAX_ERROR_BYTES]
                except Exception:
                    body = b""
                return error.code, error.geturl() or request.full_url, body
            finally:
                error.close()

    def _open_with_anubis(
        self,
        build_request,
        url,
        timeout,
        redir_url=None,
        renew_identity=True,
        is_post=False,
        config=None,
    ):
        # Only a failed gate on www.subs4free.info renews the identity and retries. Every
        # request targets that host today; a gate on any other host (one a redirect lands
        # on) gets one attempt, so it can never wipe the clearance cookie the getSub.php
        # POST needs. Running out of the call budget raises ServiceUnavailable from
        # wherever it happens and is not retried: a new identity cannot make the proof of
        # work cheaper.
        deadline = time.monotonic() + SITE_CALL_BUDGET_SECONDS
        if self._operation_deadline is not None:
            deadline = min(deadline, self._operation_deadline)
        watch = _DeadlineWatch(deadline)
        token = _ACTIVE_WATCH.set(watch)
        try:
            try:
                body = self._open_attempts(
                    build_request,
                    url,
                    timeout,
                    redir_url,
                    deadline,
                    renew_identity,
                    is_post=is_post,
                    config=config,
                )
            except (OSError, http.client.HTTPException) as error:
                if watch.finish():
                    if isinstance(error, urllib.error.HTTPError):
                        error.close()
                    raise _budget_exhausted("request") from error
                raise
            if watch.finish():
                raise _budget_exhausted("request")
            return body
        finally:
            _ACTIVE_WATCH.reset(token)
            watch.finish()

    def _open_attempts(
        self,
        build_request,
        url,
        timeout,
        redir_url,
        deadline,
        renew_identity,
        is_post=False,
        config=None,
    ):
        attempts = CHALLENGE_RETRY_ATTEMPTS if renew_identity and _renews_identity(url) else 1
        for attempt in range(1, attempts + 1):
            self._last_response_headers = {}
            status, landed, body = self._fetch(build_request(), _request_timeout(timeout, deadline, "resource_fetch"))
            headers = self._last_response_headers
            if status == 429:
                raise RateLimited("subs4free rate limited the request")
            if _is_cloudflare_response(status, headers, body):
                return self._recover_via_flaresolverr(
                    build_request, url, timeout, redir_url, is_post, config, deadline, "Cloudflare"
                )
            if _is_anubis_response(landed, status, body):
                if self._solve_anubis(landed or url, redir_url or url, body, timeout, deadline):
                    self._last_response_headers = {}
                    status, landed, body = self._fetch(
                        build_request(), _request_timeout(timeout, deadline, "resource_refetch")
                    )
                    headers = self._last_response_headers
                    if status == 429:
                        raise RateLimited("subs4free rate limited the request")
                    if _is_cloudflare_response(status, headers, body):
                        return self._recover_via_flaresolverr(
                            build_request, url, timeout, redir_url, is_post, config, deadline, "Cloudflare"
                        )
            if not _is_anubis_response(landed, status, body):
                if status >= 400:
                    # Same failure as before the gate: an ordinary HTTP error, not a
                    # provider-wide throttle.
                    raise urllib.error.HTTPError(landed or url, status, f"subs4free HTTP {status}", None, None)
                return body
            if not _renews_identity(landed or url):
                attempts = attempt
            logger.warning("subs4free Anubis stage=recovery attempt=%s/%s status=%s", attempt, attempts, status)
            if attempt >= attempts:
                break
            if attempt < attempts:
                _budget_sleep(RETRY_BACKOFF_SECONDS * attempt, deadline, "recovery_backoff")
                self._new_identity()
        if _flaresolverr_url(config):
            return self._recover_via_flaresolverr(
                build_request, url, timeout, redir_url, is_post, config, deadline, "Anubis"
            )
        raise ServiceUnavailable(f"subs4free Anubis challenge could not be solved after {attempts} attempts")

    def _recover_via_flaresolverr(
        self, build_request, url, timeout, redir_url, is_post, config, deadline, reason
    ):
        endpoint = _flaresolverr_url(config)
        if not endpoint:
            raise ServiceUnavailable(
                f"subs4free blocked by {reason}; configure optional flaresolverr_url"
            )
        target_url = (redir_url or BASE_URL) if is_post else url
        solved_body = self._fetch_via_flaresolverr(target_url, config, deadline)
        if not is_post:
            return solved_body
        # POST /getSub.php returns binary archives or subtitles; replay via urllib
        # with the clearance cookies and User-Agent adopted from FlareSolverr.
        self._last_response_headers = {}
        status, landed, body = self._fetch(
            build_request(), _request_timeout(timeout, deadline, "flaresolverr_post_retry")
        )
        if status == 429:
            raise RateLimited("subs4free rate limited the request")
        if _is_cloudflare_response(status, self._last_response_headers, body) or _is_anubis_response(landed, status, body):
            raise ServiceUnavailable(f"subs4free {reason} challenge persisted after FlareSolverr")
        if status >= 400:
            raise urllib.error.HTTPError(landed or url, status, f"subs4free HTTP {status}", None, None)
        return body

    def _fetch_via_flaresolverr(self, target_url, config, deadline):
        safe_target = _check_subs4free_url(target_url)
        endpoint, origin = _validate_flaresolverr_url(_flaresolverr_url(config))
        configured_ms = _flaresolverr_timeout_ms(config)
        opener = urllib.request.build_opener(
            _FlareSolverrRedirectGuard(origin), _WatchedHTTPHandler, _WatchedHTTPSHandler
        )
        for attempt in range(1, FLARESOLVERR_ANUBIS_ATTEMPTS + 1):
            remaining_s = _remaining(deadline, "flaresolverr")
            max_timeout_ms = min(configured_ms, max(1000, int(remaining_s * 1000)))
            payload = {
                "cmd": "request.get",
                "url": safe_target,
                "maxTimeout": max_timeout_ms,
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            call_timeout = min(max_timeout_ms / 1000.0 + 5.0, remaining_s)
            solution = self._call_flaresolverr(opener, req, call_timeout)
            self._adopt_flaresolverr_solution(solution)
            raw_status = solution.get("status")
            if isinstance(raw_status, bool) or raw_status is None:
                sol_status = 200
            else:
                try:
                    sol_status = int(raw_status)
                except (TypeError, ValueError):
                    sol_status = 200
            raw_html = solution.get("response")
            body = raw_html.encode("utf-8") if isinstance(raw_html, str) else b""
            sol_url = str(solution.get("url") or safe_target)
            if _is_anubis_response(sol_url, sol_status, body):
                if attempt < FLARESOLVERR_ANUBIS_ATTEMPTS:
                    _budget_sleep(RETRY_BACKOFF_SECONDS * attempt, deadline, "flaresolverr_retry")
                    continue
                raise ServiceUnavailable("subs4free FlareSolverr still received an Anubis challenge")
            if _is_cloudflare_response(sol_status, {}, body):
                raise ServiceUnavailable("subs4free FlareSolverr still received a Cloudflare challenge")
            if sol_status >= 400:
                raise ServiceUnavailable(f"subs4free FlareSolverr returned HTTP {sol_status}")
            if not body:
                raise ServiceUnavailable("subs4free FlareSolverr returned an empty page body")
            return body

    def _call_flaresolverr(self, opener, req, timeout):
        try:
            with opener.open(req, timeout=timeout) as response:
                raw = response.read(MAX_FLARESOLVERR_BYTES + 1)
                if len(raw) > MAX_FLARESOLVERR_BYTES:
                    raise ServiceUnavailable("subs4free FlareSolverr response exceeded size limit")
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ServiceUnavailable(f"subs4free FlareSolverr failed with HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
            raise ServiceUnavailable(f"subs4free FlareSolverr request failed: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceUnavailable("subs4free FlareSolverr returned invalid JSON") from exc
        if not isinstance(parsed, dict):
            raise ServiceUnavailable("subs4free FlareSolverr returned non-object JSON")
        if parsed.get("status") != "ok":
            raise ServiceUnavailable(f"subs4free FlareSolverr error: {parsed.get('message') or 'request failed'}")
        solution = parsed.get("solution")
        if not isinstance(solution, dict):
            raise ServiceUnavailable("subs4free FlareSolverr response missing solution")
        return solution

    def _adopt_flaresolverr_solution(self, solution):
        user_agent = solution.get("userAgent")
        if isinstance(user_agent, str) and user_agent.strip():
            self._user_agent = user_agent.strip()
        raw_cookies = solution.get("cookies")
        if not isinstance(raw_cookies, list):
            return
        for entry in raw_cookies:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            value = entry.get("value")
            if not isinstance(name, str) or not name or value is None:
                continue
            domain = str(entry.get("domain") or ".subs4free.info").strip()
            bare = domain.lstrip(".").lower()
            if bare != "subs4free.info" and not bare.endswith(".subs4free.info"):
                continue
            cookie = Cookie(
                version=0,
                name=name,
                value=str(value),
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith("."),
                path=str(entry.get("path") or "/"),
                path_specified=True,
                secure=bool(entry.get("secure", False)),
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
            self._cookie_jar.set_cookie(cookie)

    def _solve_anubis(self, challenge_url, original_url, body, timeout, deadline):
        # Returns False when the site rejects the solve (the caller may retry with a new
        # identity). Budget exhaustion raises instead and ends the whole call.
        started = time.monotonic()
        parsed = urllib.parse.urlparse(challenge_url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        original = urllib.parse.urlparse(original_url)
        original_target = urllib.parse.urlunparse(("", "", original.path or "/", original.params, original.query, ""))
        redir = urllib.parse.parse_qs(parsed.query).get("redir", [original_target])[0]
        challenge = _extract_anubis_challenge(_decode(body))
        if not challenge and "/.within.website/" in challenge_url:
            # Redirected to a challenge page without the inline payload: fetch it once.
            _, _, page = self._fetch(
                self._anubis_request(challenge_url, original_url),
                _request_timeout(timeout, deadline, "challenge_fetch"),
            )
            challenge = _extract_anubis_challenge(_decode(page))
        if not challenge:
            logger.warning("subs4free Anubis stage=challenge_parse")
            return False

        method = challenge["method"]
        if method == "metarefresh":
            pass_url = urllib.parse.urljoin(base + "/", challenge["redirect_url"])
            target = urllib.parse.urlparse(pass_url)
            if (
                target.scheme.lower() not in ("http", "https")
                or target.scheme.lower() != parsed.scheme.lower()
                or (target.hostname or "").lower() != (parsed.hostname or "").lower()
                or (target.port or (443 if target.scheme.lower() == "https" else 80))
                != (parsed.port or (443 if parsed.scheme.lower() == "https" else 80))
            ):
                raise ValueError("subs4free Anubis metarefresh left challenge origin")
            delay = challenge.get("delay", 1)
            if not (0 <= delay <= MAX_ANUBIS_DELAY_SECONDS):
                raise _budget_exhausted("pass_submit")
            _budget_sleep(delay, deadline, "pass_submit")
        elif method == "preact":
            result, delay = _solve_preact(challenge["randomData"], challenge["difficulty"])
            if delay > 0:
                _budget_sleep(delay, deadline, "pass_submit")
            params = {
                "id": challenge["id"],
                "result": result,
                "redir": redir,
                "elapsedTime": str(int((time.monotonic() - started) * 1000)),
            }
            pass_url = f"{base}{ANUBIS_PASS_PATH}?{urllib.parse.urlencode(params)}"
        else:
            nonce, digest = _solve_pow(challenge["randomData"], challenge["difficulty"], deadline=deadline)
            params = {
                "id": challenge["id"],
                "response": digest,
                "nonce": str(nonce),
                "redir": redir,
                "elapsedTime": str(int((time.monotonic() - started) * 1000)),
            }
            pass_url = f"{base}{ANUBIS_PASS_PATH}?{urllib.parse.urlencode(params)}"

        status, _, _ = self._fetch(
            self._anubis_request(pass_url, original_url),
            _request_timeout(timeout, deadline, "pass_submit"),
            opener=self._pass_opener,
        )
        if status == 429:
            raise RateLimited("subs4free rate limited the Anubis request")
        if not 200 <= status < 400:
            logger.warning("subs4free Anubis stage=pass_status status=%s", status)
            return False
        if not self._has_anubis_auth(parsed.hostname):
            logger.warning("subs4free Anubis stage=auth_cookie status=%s", status)
            return False
        return True

    def _anubis_request(self, url, referer):
        return urllib.request.Request(url, headers=_headers(self._user_agent, referer))

    def _has_anubis_auth(self, host):
        host = (host or "").lower()
        for cookie in self._cookie_jar:
            if not _ANUBIS_AUTH_COOKIE_RE.search(cookie.name) or not cookie.value or cookie.is_expired():
                continue
            domain = (cookie.domain or "").lstrip(".").lower()
            if not domain or host == domain or host.endswith(f".{domain}"):
                return True
        return False


def _search_url(query):
    return f"{SEARCH_URL}?{urllib.parse.urlencode({'search': query, 'searchType': '1'})}"


def _headers(user_agent, referer=None):
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "el-GR,el;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _operation_timeout_seconds(config):
    try:
        seconds = int((config or {}).get("operation_timeout_seconds") or DEFAULT_OPERATION_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        seconds = DEFAULT_OPERATION_TIMEOUT_SECONDS
    return min(max(seconds, MIN_OPERATION_TIMEOUT_SECONDS), MAX_OPERATION_TIMEOUT_SECONDS)


def _sleep(config, deadline=None):
    try:
        delay_ms = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms <= 0:
        return
    seconds = min(delay_ms, 5000) / 1000.0
    if deadline is None:
        time.sleep(seconds)
    else:
        _budget_sleep(seconds, deadline, "request_delay")


def _release_from_row(row, heading_tag):
    span = _SPAN_RE.search(row)
    if span:
        release = _strip_tags(span.group("text"))
        if release:
            return release
    title = _attr(heading_tag, "title")
    title = re.sub(r"^\s*(?:Greek|English)\s+subtitles\s+for\s+", "", title or "", flags=re.I)
    return _clean_text(title)


def _language_from_row(row, heading_tag, href):
    lowered = f"{row} {heading_tag} {href}".lower()
    if "elgif" in lowered or "/greek-subtitles/" in lowered or "greek subtitles" in lowered:
        return "ell"
    if "engif" in lowered or "/english-subtitles/" in lowered or "english subtitles" in lowered:
        return "eng"
    return None


def _uploader_from_row(row):
    match = _UPLOADER_RE.search(row)
    if match:
        return _strip_tags(match.group("name")) or None
    source = row or ""
    info_match = _MOVIE_INFO_RE.search(source)
    if not info_match:
        return None
    p_open = _P_OPEN_RE.search(source, info_match.end())
    if not p_open:
        return None
    p_close = _P_CLOSE_RE.search(source, p_open.end())
    if not p_close:
        return None
    paragraph = source[p_open.end():p_close.start()]
    anchor = _FIRST_ANCHOR_RE.search(paragraph)
    if not anchor:
        return None
    close_match = _A_CLOSE_RE.search(paragraph, anchor.end())
    if not close_match:
        return None
    return _strip_tags(paragraph[anchor.end():close_match.start()]) or None


def _downloads_from_row(row):
    match = _DOWNLOADS_RE.search(row)
    return int(match.group("count")) if match else None


def _movie_title_from_release(release):
    title = _YEAR_RE.split(release or "", maxsplit=1)[0]
    return _clean_text(title)


def _years_from_text(text):
    return [int(match.group(1)) for match in _YEAR_RE.finditer(text or "")]


def _release_year_from_text(text):
    years = _years_from_text(text)
    return years[-1] if years else None


def _suggestion_matches(video, suggestion):
    suggestion_tokens = set(_tokens(suggestion.get("title")))
    title_tokens = _tokens((video or {}).get("title"))
    if title_tokens and not all(token in suggestion_tokens for token in title_tokens):
        return False
    year = (video or {}).get("year")
    return not year or str(year) in suggestion_tokens


def _suggestion_from_option(raw_value, raw_title):
    value = html.unescape(raw_value)
    title = _strip_tags(raw_title).split("\u2605", 1)[0].strip()
    if not value or not title:
        return None
    return {"title": title, "url": _absolute_url(value)}


def _accepted_candidates(video, candidates, requested, seen):
    accepted = []
    for item in candidates:
        if item["language"] not in requested:
            continue
        if not _candidate_matches_video(video, item):
            continue
        key = (item["detail_url"], item["language"])
        if key in seen:
            continue
        seen.add(key)
        accepted.append(item)
    return accepted


def _candidate_matches_video(video, item):
    matches = set(derive_matches(video, item))
    if "title" not in matches:
        return False
    requested_year = (video or {}).get("year")
    candidate_years = list((item or {}).get("years") or [])
    candidate_year = (item or {}).get("year")
    if not candidate_years and candidate_year:
        candidate_years.append(candidate_year)
    if requested_year and candidate_years and int(requested_year) not in {int(year) for year in candidate_years}:
        return False
    return True


def _attr(tag, name):
    match = re.search(rf"\b{name}\s*=\s*([\"'])(.*?)\1", tag or "", re.I | re.S)
    return html.unescape(match.group(2)) if match else ""


def _absolute_url(url):
    if not url:
        return ""
    value = html.unescape(url).strip()
    parsed = urllib.parse.urlparse(value)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    legacy_path = (query.get("p") or [""])[0]
    if legacy_path.startswith(("movie-details/", "/movie-details/")):
        return urllib.parse.urljoin(f"{BASE_URL}/", legacy_path.lstrip("/"))
    return urllib.parse.urljoin(f"{BASE_URL}/", value)


def _subtitle_id_from_url(url):
    path = urllib.parse.urlparse(url).path.strip("/")
    return path.split("/")[-2] if "/" in path else _slug(path)


def _dimension(value):
    match = re.search(r"\d+", value or "")
    return int(match.group(0)) if match else 0


def _decode(body):
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    return body.decode("utf-8", errors="replace")


def _strip_tags(fragment):
    return _clean_text(_TAG_RE.sub("", fragment or ""))


def _clean_text(value):
    return _WS_RE.sub(" ", html.unescape(value or "")).strip()


def _normalize(text):
    text = _coerce_text(text) or ""
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _tokens(text):
    return [token for token in _normalize(text).split() if token]


def _coerce_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def _alpha3_for_language(language):
    if isinstance(language, str):
        value = language
    else:
        value = (language or {}).get("alpha3") or (language or {}).get("alpha2") or ""
    value = value.lower()
    if value in SUPPORTED_LANGUAGES:
        return value
    return ALPHA2_TO_ALPHA3.get(value, value)


def _matches_token_table(value, table, release_tokens):
    text = _coerce_text(value)
    if not text:
        return False
    for item in text.split():
        normalized = _normalize(item)
        candidates = table.get(item) or table.get(normalized) or []
        if any(_normalize(candidate) in release_tokens for candidate in candidates):
            return True
    normalized = _normalize(text)
    candidates = table.get(text) or table.get(normalized) or []
    return any(_normalize(candidate) in release_tokens for candidate in candidates)


def _normalize_release_group(value):
    return re.sub(r"[^a-z0-9]+", "", (_coerce_text(value) or "").lower())


def _slug(value):
    slug = "-".join(_tokens(value))[:80]
    return slug or "subtitle"


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _format_from_filename(filename):
    return _subtitle_extension(filename or "") or "srt"


def _is_rar_archive(body):
    return bool(body) and (
        body.startswith(b"Rar!\x1a\x07\x00")
        or body.startswith(b"Rar!\x1a\x07\x01\x00")
    )


def _content_payload(content, subtitle_format="srt", empty=False):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially latin-1, which never fails to decode) only reintroduces mojibake.
    content = _normalize_line_endings(content or b"")
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": "text/plain",
        "format": subtitle_format or "srt",
        "empty": bool(empty),
    }


def _normalize_line_endings(content):
    normalized = content.replace(b"\r\n", b"\n")
    return normalized.replace(b"\r", b"\n")


def _decode_payload_text(payload):
    return base64.b64decode(payload["content_b64"]).decode("utf-8", errors="replace")


_SOURCE_TOKENS = {
    "blu ray": ["bluray", "brrip", "bdrip"],
    "bluray": ["bluray", "brrip", "bdrip"],
    "web": ["web", "webdl", "webrip"],
    "web dl": ["webdl", "web"],
    "webrip": ["webrip", "web"],
    "hdtv": ["hdtv"],
    "dvd": ["dvd", "dvdrip"],
    "hdrip": ["hdrip"],
}
_VIDEO_CODEC_TOKENS = {
    "h 264": ["h264", "x264"],
    "h264": ["h264", "x264"],
    "h 265": ["h265", "x265", "hevc"],
    "h265": ["h265", "x265", "hevc"],
    "divx": ["divx"],
    "xvid": ["xvid"],
}
_AUDIO_CODEC_TOKENS = {
    "ac3": ["ac3"],
    "eac3": ["eac3", "ddp"],
    "aac": ["aac"],
    "dts": ["dts"],
    "flac": ["flac"],
    "mp3": ["mp3"],
    "truehd": ["truehd"],
}
