"""Subsland provider for the Bazarr+ Provider Hub catalog.

Scrapes https://subsland.com for Bulgarian, English, and Russian movie and
episode subtitles (including season packs). Downloads require a logged-in
session supplied through browser cookies (only ``uid`` and ``pass`` are kept).
"""

import base64
import hashlib
import http.cookiejar
import io
import logging
import math
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from html.parser import HTMLParser

import ua_generator
from ua_generator.options import Options

logger = logging.getLogger(__name__)

PROVIDER_ID = "subsland"
BASE_URL = "https://subsland.com"
SEARCH_URL = BASE_URL + "/"
ALLOWED_HOSTS = frozenset({"subsland.com", "www.subsland.com"})
HTML_ENCODING = "cp1251"
MAX_PAGES = 3
HTTP_TIMEOUT_SECONDS = 20
DOWNLOAD_TIMEOUT_SECONDS = 30
HTTP_MAX_ATTEMPTS = 2
RETRY_BACKOFF_CAP_SECONDS = 5.0
RETRYABLE_STATUS = frozenset({500, 502, 503, 504})
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 256 * 1024
MAX_ARCHIVE_MEMBERS = 5000
MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024

SESSION_COOKIE_NAMES = ("uid", "pass")
BADGE_LANGUAGES = {
    "b-bg": ("bul", "bg"),
    "b-en": ("eng", "en"),
    "b-ru": ("rus", "ru"),
}
ALPHA3_TO_ALPHA2 = {"bul": "bg", "eng": "en", "rus": "ru"}
ALPHA2_TO_ALPHA3 = {"bg": "bul", "en": "eng", "ru": "rus"}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi", ".mpl")
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
VOID_HTML_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_CODE_RE = re.compile(r"\bS(\d{1,2})(?:E(\d{1,3}))?\b", re.IGNORECASE)
_FPS_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,4})?)\s*fps\b", re.IGNORECASE)
_PAGE_ID_RE = re.compile(r"-(\d{1,12})\.html$")
_IMDB_URL_RE = re.compile(r"^https?://(?:www\.)?imdb\.com/title/(tt\d{5,12})/?$", re.IGNORECASE)
_PCT_HEX_RE = re.compile(r"%[0-9A-Fa-f]{2}")
_MEMBER_SXE_RE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[\s._-]?e(\d{1,3})(?!\d)", re.IGNORECASE)
_MEMBER_NXNN_RE = re.compile(r"(?<!\d)(\d{1,2})x(\d{1,3})(?!\d)", re.IGNORECASE)
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_SANITIZE_TABLE = str.maketrans({"-": " ", ":": " ", "(": " ", ")": " ", ".": " ", "'": "", "\u00b4": "", "`": "", "\u2019": ""})

_SOURCE_SYNONYMS = {
    "Blu-ray": ("bluray", "blueray", "bdrip", "brrip"),
    "Web": ("web", "webrip", "webdl", "web-dl"),
    "WEB-DL": ("webdl", "web-dl", "web"),
    "WEBRip": ("webrip", "web-rip", "web"),
    "HDTV": ("hdtv",),
    "DVD": ("dvd", "dvdrip"),
    "HDRip": ("hdrip",),
}
_VIDEO_CODEC_SYNONYMS = {
    "H.264": ("h264", "x264", "avc"),
    "H.265": ("h265", "x265", "hevc"),
    "XviD": ("xvid",),
    "DivX": ("divx",),
    "AV1": ("av1",),
    "VP9": ("vp9",),
}
_AUDIO_CODEC_SYNONYMS = {
    "AAC": ("aac",),
    "AC3": ("ac3", "dd"),
    "EAC3": ("eac3", "ddp"),
    "DTS": ("dts",),
    "DTS-HD": ("dtshd",),
    "FLAC": ("flac",),
    "MP3": ("mp3",),
    "TrueHD": ("truehd",),
}
_STREAMING_SYNONYMS = {
    "Amazon Prime": ("amzn", "amazon"),
    "Apple TV+": ("atvp",),
    "Disney+": ("dsnp", "disney"),
    "HBO Max": ("hmax", "hbo"),
    "Hulu": ("hulu",),
    "Netflix": ("nf", "netflix"),
    "Paramount+": ("pmtp", "paramount"),
    "Peacock": ("pcok", "peacock"),
}


class ConfigurationError(ValueError):
    """Raised when required Subsland cookies are missing or malformed."""


class AuthenticationError(PermissionError):
    """Raised when Subsland rejects expired or invalid session cookies."""


class ServiceUnavailable(RuntimeError):
    """Raised when Subsland cannot be reached or returns repeated 5xx errors."""


class HttpResponse:
    """Status code, raw bytes, and headers from a single HTTP response."""

    def __init__(self, status, body, headers=None):
        self.status = int(status)
        self.body = body or b""
        if hasattr(headers, "items"):
            headers = headers.items()
        self.headers = list(headers or [])

    def header(self, name):
        target = name.lower()
        for key, value in self.headers:
            if str(key).lower() == target:
                return str(value or "")
        return ""


def _decode_html(content, content_type=""):
    if isinstance(content, str):
        return content
    raw = content or b""
    ct = str(content_type or "").lower()
    if "utf-8" in ct or "utf8" in ct:
        return raw.decode("utf-8", errors="replace")
    return raw.decode(HTML_ENCODING, errors="replace")


def _requote_component(value, safe):
    pieces = []
    pos = 0
    for match in _PCT_HEX_RE.finditer(value):
        if match.start() > pos:
            pieces.append(urllib.parse.quote(value[pos : match.start()], safe=safe))
        pieces.append(match.group(0))
        pos = match.end()
    if pos < len(value):
        pieces.append(urllib.parse.quote(value[pos:], safe=safe))
    return "".join(pieces)


def _validate_subsland_url(raw_url, allow_relative=False):
    """Validate and ASCII-quote a URL, restricting it to https://subsland.com."""
    if not isinstance(raw_url, str):
        raise ValueError("subsland URL must target https://subsland.com")
    cleaned = raw_url.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("subsland URL must target https://subsland.com")
    resolved = urllib.parse.urljoin(BASE_URL + "/", cleaned) if allow_relative else cleaned
    try:
        parsed = urllib.parse.urlsplit(resolved)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("subsland URL must target https://subsland.com") from exc
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in ALLOWED_HOSTS
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise ValueError("subsland URL must target https://subsland.com")
    unquoted_path = urllib.parse.unquote(parsed.path)
    if (
        "\\" in parsed.path
        or "\\" in unquoted_path
        or ".." in parsed.path.split("/")
        or ".." in unquoted_path.split("/")
    ):
        raise ValueError("subsland URL contains an unsafe path")
    quoted_path = _requote_component(parsed.path or "/", safe="/:@!$&'()*+,;=-._~")
    quoted_query = _requote_component(parsed.query, safe="/?:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit(("https", host, quoted_path, quoted_query, ""))


def _is_valid_cookie(name, value):
    """Return True when a Subsland session cookie value is well-formed."""
    if not isinstance(value, str) or not value:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == ";" for ch in value):
        return False
    return name != "uid" or (value.isascii() and value.isdigit())


def parse_cookies(text):
    """Extract required ``uid`` and ``pass`` session cookies from a Cookie header."""
    if not isinstance(text, str) or not text.strip():
        raise ConfigurationError("subsland: session cookies are required")

    cleaned = text.strip()
    head, colon, tail = cleaned.partition(":")
    if colon and head.strip().lower() == "cookie":
        cleaned = tail.lstrip()

    cookies = {}
    for pair in cleaned.split(";"):
        name, sep, value = pair.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or name not in SESSION_COOKIE_NAMES:
            continue
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1]
        if not _is_valid_cookie(name, value):
            raise ConfigurationError(
                f"subsland: invalid value of cookie {name!r}, copy it again as one line"
            )
        cookies[name] = value

    missing = [name for name in SESSION_COOKIE_NAMES if name not in cookies]
    if missing:
        raise ConfigurationError(
            "subsland: missing cookies "
            + ", ".join(missing)
            + ", copy the whole 'Cookie' request header while logged in"
        )
    return cookies


def _parse_code(text):
    """Parse a release code such as 'S04E09' or 'S01' into (season, episode)."""
    match = _CODE_RE.search(text or "")
    if not match:
        return None, None
    ep_text = match.group(2)
    return int(match.group(1)), int(ep_text) if ep_text is not None else None


def _parse_fps(text):
    match = _FPS_RE.search(text or "")
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _parse_page_id(page_link):
    match = _PAGE_ID_RE.search(page_link or "")
    return match.group(1) if match else None


def _sanitize_title(text):
    if not text:
        return ""
    return " ".join(str(text).translate(_SANITIZE_TABLE).lower().split())


def _non_negative_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _coerce_str(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _collapse_ws(parts):
    return " ".join(" ".join(parts).split())


def _requested_languages(languages):
    """Map requested language dicts onto supported Subsland alpha3 codes."""
    wanted = {}
    for entry in languages or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("hi") or entry.get("forced"):
            continue
        country = str(entry.get("country_alpha2") or entry.get("country") or "").strip()
        raw_alpha3 = str(entry.get("alpha3") or "").strip().lower()
        if "-" in raw_alpha3:
            raw_alpha3, suffix = raw_alpha3.split("-", 1)
            country = country or suffix
        if country:
            continue
        alpha3 = raw_alpha3 if raw_alpha3 in ALPHA3_TO_ALPHA2 else None
        if alpha3 is None:
            alpha2 = str(entry.get("alpha2") or "").strip().lower()
            alpha3 = ALPHA2_TO_ALPHA3.get(alpha2)
        if alpha3 in ALPHA3_TO_ALPHA2:
            wanted[alpha3] = ALPHA3_TO_ALPHA2[alpha3]
    return wanted


def _search_title(video):
    if (video or {}).get("kind") == "episode":
        return _coerce_str(video.get("series")).strip()
    if (video or {}).get("kind") == "movie":
        return _coerce_str(video.get("title")).strip()
    return ""


def _wanted_titles(video):
    video = video or {}
    if video.get("kind") == "episode":
        raw_alts = video.get("alternative_series")
        primary = video.get("series")
    else:
        raw_alts = video.get("alternative_titles")
        primary = video.get("title")
    titles = [primary]
    if isinstance(raw_alts, (list, tuple, set)):
        titles.extend(raw_alts)
    elif isinstance(raw_alts, str):
        titles.append(raw_alts)
    return {cleaned for item in titles if (cleaned := _sanitize_title(item))}


class _SearchResultsParser(HTMLParser):
    """Single-pass linear-time HTML parser for Subsland search result pages."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.has_next = False
        self._pager_depth = 0
        self._article_depth = 0
        self._current = None
        self._stack = []
        self._tag_counts = {}
        self._roles = {
            "title_link": 0,
            "t_en": 0,
            "t_code": 0,
            "t_bg": 0,
            "sub_year": 0,
            "sub_code": 0,
            "sub_rel": 0,
            "uploader": 0,
        }

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()

        if tag == "nav":
            if self._pager_depth > 0 or "pager" in classes:
                self._pager_depth += 1
            return

        if self._pager_depth > 0:
            if tag == "a" and "next" in attr_map.get("rel", "").lower().split():
                self.has_next = True
            return

        if tag == "article":
            if self._current is None and "sub" in classes:
                self._start_article()
            elif self._current is not None:
                self._article_depth += 1
            return

        if self._current is None:
            return

        role = self._inspect_article_tag(tag, attr_map, classes)
        if tag not in VOID_HTML_TAGS:
            self._push(tag, role)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "nav" and self._pager_depth > 0:
            self._pager_depth -= 1
            return
        if self._current is None:
            return
        if tag == "article":
            self._article_depth -= 1
            if self._article_depth <= 0:
                self._finish_article()
            return
        if self._tag_counts.get(tag, 0) <= 0:
            return
        while self._stack:
            popped_tag, popped_role = self._stack.pop()
            self._tag_counts[popped_tag] -= 1
            if popped_role is not None:
                self._roles[popped_role] -= 1
            if popped_tag == tag:
                break

    def handle_data(self, data):
        if self._current is None or not data:
            return
        current = self._current
        current["all_text"].append(data)
        roles = self._roles
        if roles["t_code"] == 0:
            if roles["t_en"] > 0:
                current["title_en"].append(data)
            if roles["title_link"] > 0:
                current["title_link"].append(data)
        if roles["t_bg"] > 0:
            current["title_bg"].append(data)
        if roles["sub_year"] > 0:
            current["year"].append(data)
        if roles["sub_code"] > 0:
            current["code"].append(data)
        if roles["sub_rel"] > 0:
            current["releases"].append(data)
        if roles["uploader"] > 0:
            current["uploader"].append(data)

    def _start_article(self):
        self._article_depth = 1
        self._stack = []
        self._tag_counts = {}
        for key in self._roles:
            self._roles[key] = 0
        self._current = {
            "title_href": "",
            "download_href": "",
            "lang": None,
            "imdb_id": None,
            "title_en": [],
            "title_link": [],
            "title_bg": [],
            "year": [],
            "code": [],
            "releases": [],
            "uploader": [],
            "all_text": [],
        }

    def _push(self, tag, role):
        self._stack.append((tag, role))
        self._tag_counts[tag] = self._tag_counts.get(tag, 0) + 1
        if role is not None:
            self._roles[role] += 1

    def _inspect_article_tag(self, tag, attr_map, classes):
        current = self._current
        if tag == "a":
            href = attr_map.get("href", "").strip()
            if "sub-title" in classes and not current["title_href"]:
                current["title_href"] = href
                return "title_link"
            if "sub-dl" in classes and not current["download_href"]:
                current["download_href"] = href
                return None
            if "badge" in classes and current["lang"] is None:
                for cls in classes:
                    if cls in BADGE_LANGUAGES:
                        current["lang"] = BADGE_LANGUAGES[cls]
                        break
                return None
            if href.startswith("/user/") and not current["uploader"]:
                return "uploader"
            if current["imdb_id"] is None:
                imdb_match = _IMDB_URL_RE.match(href)
                if imdb_match:
                    current["imdb_id"] = imdb_match.group(1)
            return None
        if tag == "span":
            if self._roles["title_link"] > 0:
                if "t-code" in classes:
                    return "t_code"
                if "t-en" in classes:
                    return "t_en"
                if "t-bg" in classes:
                    return "t_bg"
            if "sub-year" in classes and not current["year"]:
                return "sub_year"
            if "sub-code" in classes and not current["code"]:
                return "sub_code"
            return None
        if tag == "div" and "sub-rel" in classes and not current["releases"]:
            return "sub_rel"
        return None

    def _finish_article(self):
        raw = self._current
        self._current = None
        self._article_depth = 0
        self._stack = []
        self._tag_counts = {}
        for key in self._roles:
            self._roles[key] = 0

        if not raw or not raw["title_href"] or not raw["download_href"]:
            return
        try:
            page_link = _validate_subsland_url(raw["title_href"], allow_relative=True)
            download_link = _validate_subsland_url(raw["download_href"], allow_relative=True)
        except ValueError:
            return

        title = _collapse_ws(raw["title_en"]) or _collapse_ws(raw["title_link"])
        title_bg = _collapse_ws(raw["title_bg"]) or None
        season, episode = _parse_code(_collapse_ws(raw["code"]))
        year_text = _collapse_ws(raw["year"])
        try:
            year = int(year_text) if year_text else None
        except ValueError:
            year = None

        rel_raw = "".join(raw["releases"])
        releases = [part.strip() for part in rel_raw.split("\u00b7") if part.strip()]
        uploader = _collapse_ws(raw["uploader"]) or None

        self.items.append(
            {
                "id": _parse_page_id(page_link) or raw["download_href"],
                "title": title,
                "title_bg": title_bg,
                "language": raw["lang"],
                "season": season,
                "episode": episode,
                "year": year,
                "releases": releases,
                "fps": _parse_fps(" ".join(raw["all_text"])),
                "uploader": uploader,
                "imdb_id": raw["imdb_id"],
                "page_link": page_link,
                "download_link": download_link,
            }
        )


def parse_search_page(body, content_type=""):
    """Parse a Subsland search HTML response into ``(items, has_next)``."""
    parser = _SearchResultsParser()
    parser.feed(_decode_html(body, content_type))
    parser.close()
    return parser.items, parser.has_next


def matches_video(item, video):
    """Return True when a parsed Subsland article matches the target video."""
    wanted = _wanted_titles(video)
    if not wanted or _sanitize_title(item.get("title")) not in wanted:
        return False

    kind = (video or {}).get("kind")
    if kind == "episode":
        wanted_season = _non_negative_int(video.get("season"))
        wanted_episode = _non_negative_int(video.get("episode"))
        if wanted_season is None or wanted_episode is None:
            return False
        if item.get("season") is None or item["season"] != wanted_season:
            return False
        return item.get("episode") is None or item["episode"] == wanted_episode

    if kind != "movie":
        return False
    if item.get("season") is not None:
        return False
    video_year = _non_negative_int(video.get("year"))
    item_year = item.get("year")
    if video_year and item_year:
        return abs(item_year - video_year) <= 1
    return True


def _release_tokens(text):
    normalized = str(text or "").lower().replace("dd+", "ddp")
    return {chunk for chunk in _TOKEN_SPLIT_RE.split(normalized) if chunk}


def _tokens_match_any(tokens, candidates):
    for candidate in candidates:
        parts = [part for part in _TOKEN_SPLIT_RE.split(candidate.lower()) if part]
        if parts and all(part in tokens for part in parts):
            return True
    return False


def _matches_synonym_table(tokens, value, table):
    synonyms = table.get(value)
    if synonyms:
        return _tokens_match_any(tokens, synonyms)
    return _tokens_match_any(tokens, (value,))


def _release_group_present(release_line, wanted_group):
    group_tokens = [part for part in _TOKEN_SPLIT_RE.split(wanted_group.lower()) if part]
    if not group_tokens:
        return False
    line_tokens = [part for part in _TOKEN_SPLIT_RE.split(str(release_line or "").lower()) if part]
    span = len(group_tokens)
    for idx in range(len(line_tokens) - span + 1):
        if line_tokens[idx : idx + span] == group_tokens:
            return True
    return False


def derive_matches(video, item):
    """Derive subliminal-shaped match keys for a matched Subsland article."""
    video = video or {}
    kind = video.get("kind")
    matches = []

    if kind == "episode":
        matches.append("series")
        wanted_season = _non_negative_int(video.get("season"))
        wanted_episode = _non_negative_int(video.get("episode"))
        if wanted_season is not None and item.get("season") == wanted_season:
            matches.append("season")
        if wanted_episode is not None and (item.get("episode") is None or item.get("episode") == wanted_episode):
            matches.append("episode")
    else:
        matches.append("title")

    video_year = _non_negative_int(video.get("year"))
    if video_year and item.get("year") == video_year:
        matches.append("year")

    release_lines = list(item.get("releases") or [])
    if not release_lines:
        release_lines = [_filename_from_download_link(item.get("download_link"))]

    combined_tokens = set()
    for line in release_lines:
        combined_tokens.update(_release_tokens(line))

    source = _coerce_str(video.get("source")).strip()
    if source and _matches_synonym_table(combined_tokens, source, _SOURCE_SYNONYMS):
        matches.append("source")

    resolution = _coerce_str(video.get("resolution")).strip().lower()
    if resolution and resolution in combined_tokens:
        matches.append("resolution")

    video_codec = _coerce_str(video.get("video_codec")).strip()
    if video_codec and _matches_synonym_table(combined_tokens, video_codec, _VIDEO_CODEC_SYNONYMS):
        matches.append("video_codec")

    audio_codec = _coerce_str(video.get("audio_codec")).strip()
    if audio_codec and _matches_synonym_table(combined_tokens, audio_codec, _AUDIO_CODEC_SYNONYMS):
        matches.append("audio_codec")

    streaming = _coerce_str(video.get("streaming_service")).strip()
    if streaming and _matches_synonym_table(combined_tokens, streaming, _STREAMING_SYNONYMS):
        matches.append("streaming_service")

    release_group = _coerce_str(video.get("release_group")).strip()
    if release_group and any(_release_group_present(line, release_group) for line in release_lines):
        matches.append("release_group")

    edition = _coerce_str(video.get("edition")).strip()
    if kind == "movie" and edition and _tokens_match_any(combined_tokens, (edition,)):
        matches.append("edition")

    return list(dict.fromkeys(matches))


def compute_score(video, matches, is_season_pack=False):
    """Compute a normalized candidate score in [0, 100] from match keys."""
    match_set = set(matches or [])
    if (video or {}).get("kind") == "episode":
        weights = {
            "series": 40,
            "season": 15,
            "episode": 15 if not is_season_pack else 10,
            "year": 8,
            "release_group": 10,
            "source": 6,
            "resolution": 3,
            "video_codec": 2,
            "audio_codec": 1,
            "streaming_service": 1,
        }
    else:
        weights = {
            "title": 45,
            "year": 25,
            "release_group": 12,
            "source": 8,
            "edition": 5,
            "resolution": 3,
            "video_codec": 1,
            "audio_codec": 1,
            "streaming_service": 1,
        }
    return min(100, sum(weight for key, weight in weights.items() if key in match_set))


def _filename_from_download_link(download_link):
    path = urllib.parse.urlsplit(str(download_link or "")).path
    base = urllib.parse.unquote(path.rsplit("/", 1)[-1]).strip()
    lower = base.lower()
    for ext in ARCHIVE_EXTENSIONS:
        if lower.endswith(ext):
            base = base[: -len(ext)]
            break
    return base


def _candidate_filename(item, alpha2):
    releases = item.get("releases") or []
    if releases:
        stem = releases[0].strip()
    else:
        stem = _filename_from_download_link(item.get("download_link")) or f"subsland.{item['id']}"
    if stem.lower().endswith(SUBTITLE_EXTENSIONS):
        return stem
    return f"{stem}.{alpha2}.srt"


def _is_bot_check_response(response):
    """Return True when Subsland answered a download with an auth/Turnstile gate."""
    content_type = response.header("content-type").lower()
    return "text/html" in content_type or b"cf-turnstile" in (response.body or b"")


def _looks_like_html_body(body):
    head = (body or b"")[:2048].lstrip().lower()
    if not head:
        return False
    return (
        head.startswith((b"<!doctype html", b"<html", b"<?xml", b"<!--"))
        or b"<html" in head
        or b"<body" in head
        or b"<head" in head
    )


def _is_rar_archive(body):
    return bool(body) and body.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _detect_direct_subtitle_format(body):
    if not body or b"\x00" in body[:1024] or _looks_like_html_body(body):
        return None
    sample = body[:4096]
    stripped = sample.lstrip(b"\xef\xbb\xbf \t\r\n")
    if stripped.startswith(b"WEBVTT"):
        return "vtt"
    if b"[script info]" in sample.lower():
        return "ass"
    if b"-->" in sample:
        return "srt"
    return None


def _is_safe_member_name(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or ".." in normalized.split("/"):
        return False
    return not (len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":")


def _is_hidden_or_macos_member(name):
    normalized = str(name or "").replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return True
    return any(part.upper() == "__MACOSX" or part.startswith(".") for part in parts)


def _is_subtitle_member(name):
    if not _is_safe_member_name(name) or _is_hidden_or_macos_member(name):
        return False
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    return os.path.splitext(base)[1].lower() in SUBTITLE_EXTENSIONS


def _is_forced_member(name):
    normalized = str(name or "").replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return False
    segments = [*parts[:-1], os.path.splitext(parts[-1])[0]]
    return any(
        "forced" in [chunk for chunk in _TOKEN_SPLIT_RE.split(segment.lower()) if chunk]
        for segment in segments
    )


def _extract_episode_tags(text):
    tags = set()
    for match in _MEMBER_SXE_RE.finditer(text):
        tags.add((int(match.group(1)), int(match.group(2))))
    for match in _MEMBER_NXNN_RE.finditer(text):
        tags.add((int(match.group(1)), int(match.group(2))))
    return tags


def _member_episode_tags(name):
    normalized = str(name or "").replace("\\", "/")
    base = normalized.rsplit("/", 1)[-1]
    base_tags = _extract_episode_tags(base)
    return base_tags if base_tags else _extract_episode_tags(normalized)


def _rank_member(name, release_tokens):
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    member_tokens = _release_tokens(base)
    overlap = len(member_tokens & release_tokens) if release_tokens else 0
    is_srt = 1 if base.lower().endswith(".srt") else 0
    return (overlap, is_srt)


def _repack_zip_members(bundle, selected_names):
    output = io.BytesIO()
    total_bytes = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as filtered:
        for name in selected_names:
            info = bundle.getinfo(name)
            if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                raise ValueError("subsland archive member exceeds size limit")
            if total_bytes + info.file_size > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError("subsland archive decompresses past size limit")
            read_limit = min(MAX_ARCHIVE_MEMBER_BYTES, MAX_ARCHIVE_TOTAL_BYTES - total_bytes)
            try:
                with bundle.open(info, "r") as handle:
                    data = handle.read(read_limit + 1)
            except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
                raise ValueError("subsland archive contains an unreadable member") from exc
            if len(data) > MAX_ARCHIVE_MEMBER_BYTES:
                raise ValueError("subsland archive member exceeds size limit")
            total_bytes += len(data)
            if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError("subsland archive decompresses past size limit")
            filtered.writestr(name, data)
    repacked = output.getvalue()
    if len(repacked) > MAX_DOWNLOAD_BYTES:
        raise ValueError("subsland repacked archive exceeds size limit")
    return repacked


def _select_best_member(candidates, release_tokens):
    if len(candidates) == 1:
        return candidates[0]
    scored = [(_rank_member(name, release_tokens), idx, name) for idx, name in enumerate(candidates)]
    best_rank = max(item[0] for item in scored)
    winners = [name for rank, _idx, name in scored if rank == best_rank]
    return winners[0] if len(winners) == 1 else None


def _build_zip_archive_payload(body, payload, want_forced=False):
    """Validate a ZIP archive and prepare a safe Provider Hub archive payload."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as bundle:
            infos = bundle.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise ValueError("subsland archive contains too many members")
            for info in infos:
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError("subsland archive contains a symbolic link")
                if not _is_safe_member_name(info.filename):
                    raise ValueError("subsland archive contains an unsafe member path")

            idx_stems = {
                info.filename.replace("\\", "/").lower()[:-4]
                for info in infos
                if not info.is_dir()
                and not info.filename.endswith(("/", "\\"))
                and not _is_hidden_or_macos_member(info.filename)
                and info.filename.lower().endswith(".idx")
            }

            raw_sub_members = [
                info.filename
                for info in infos
                if not info.is_dir()
                and not info.filename.endswith(("/", "\\"))
                and _is_subtitle_member(info.filename)
            ]
            sub_members = [
                name
                for name in raw_sub_members
                if not (
                    name.lower().endswith(".sub")
                    and name.replace("\\", "/").lower()[:-4] in idx_stems
                )
            ]
            if not sub_members:
                raise ValueError("subsland archive contains no supported subtitle files")

            if want_forced:
                eligible = [name for name in sub_members if _is_forced_member(name)]
                if not eligible:
                    raise ValueError("subsland archive contains no forced subtitle files")
            else:
                eligible = [name for name in sub_members if not _is_forced_member(name)]
                if not eligible:
                    raise ValueError("subsland archive contains only forced subtitles")
            had_filtered = (len(eligible) < len(sub_members)) or (len(sub_members) < len(raw_sub_members))

            release_tokens = _release_tokens(payload.get("release_info"))
            archive_body = body
            member = None
            is_episode = payload.get("kind") == "episode"
            season = _non_negative_int(payload.get("season")) if is_episode else None
            episode = _non_negative_int(payload.get("episode")) if is_episode else None

            if is_episode:
                member, archive_body = _choose_episode_zip_member(
                    bundle,
                    body,
                    sub_members,
                    eligible,
                    had_filtered,
                    season,
                    episode,
                    release_tokens,
                    want_forced=want_forced,
                )
            else:
                member = _select_best_member(eligible, release_tokens)
                if member is None and had_filtered:
                    archive_body = _repack_zip_members(bundle, eligible)
                elif member is None:
                    member = eligible[0]
    except zipfile.BadZipFile as exc:
        raise ValueError("subsland download is not a valid ZIP archive") from exc

    return _pack_archive_payload(archive_body, payload, member=member)


def _matches_requested_episode(tags, season, episode):
    if season is not None and episode is not None:
        return (season, episode) in tags
    if episode is not None:
        return any(tag_ep == episode for _tag_season, tag_ep in tags)
    if season is not None:
        return any(tag_season == season for tag_season, _tag_ep in tags)
    return False


def _choose_episode_zip_member(
    bundle,
    raw_body,
    all_members,
    eligible,
    had_filtered,
    season,
    episode,
    release_tokens,
    want_forced=False,
):
    """Validate episode membership before pinning any sole remaining ZIP member."""
    if season is not None or episode is not None:
        matched = [
            name
            for name in eligible
            if _matches_requested_episode(_member_episode_tags(name), season, episode)
        ]
        if matched:
            pinned = _select_best_member(matched, release_tokens)
            if pinned is not None:
                return pinned, raw_body
            return None, _repack_zip_members(bundle, matched) if had_filtered else raw_body

        if any(_member_episode_tags(name) for name in all_members):
            if had_filtered:
                label = "forced" if want_forced else "non-forced"
                raise ValueError(f"subsland archive contains no {label} subtitle for requested episode")
            return None, raw_body

    if len(eligible) == 1 and (not any(_member_episode_tags(name) for name in all_members)):
        return eligible[0], raw_body
    if had_filtered:
        return None, _repack_zip_members(bundle, eligible)
    return None, raw_body


def _make_session_cookie(name, value, domain="subsland.com"):
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def _retry_delay_seconds(attempt, retry_after=None):
    if retry_after:
        try:
            seconds = float(str(retry_after).strip())
            if math.isfinite(seconds) and seconds > 0:
                return min(seconds, RETRY_BACKOFF_CAP_SECONDS)
        except ValueError:
            pass
    return min(0.5 * attempt, RETRY_BACKOFF_CAP_SECONDS)


def _sleep(config):
    delay = _non_negative_int((config or {}).get("request_delay_ms"))
    if delay:
        time.sleep(min(delay, 5000) / 1000.0)


class _SubslandRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTPS redirects only within subsland.com and close rejected sockets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            target = _validate_subsland_url(resolved)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


class SubslandProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            _SubslandRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )
        self._configured_cookies = None
        self._active_cookies = None
        self._cookies_verified = False

    def _sync_configured_cookies(self, cookies):
        if self._configured_cookies != cookies:
            self._cookie_jar.clear()
            self._configured_cookies = dict(cookies)
            self._active_cookies = dict(cookies)
            self._cookies_verified = False
            self._write_session_cookies()
            return
        self._ensure_session_cookies_present()

    def _write_session_cookies(self):
        for cookie in list(self._cookie_jar):
            if cookie.name in SESSION_COOKIE_NAMES:
                self._cookie_jar.clear(cookie.domain, cookie.path, cookie.name)
        for name in SESSION_COOKIE_NAMES:
            self._cookie_jar.set_cookie(_make_session_cookie(name, self._active_cookies[name]))

    def _ensure_session_cookies_present(self):
        if self._active_cookies is None:
            return
        present = {cookie.name for cookie in self._cookie_jar}
        if any(name not in present for name in SESSION_COOKIE_NAMES):
            self._write_session_cookies()

    def _reconcile_session_cookies(self):
        """Adopt valid updated uid/pass cookies from responses and drop bad ones."""
        if self._active_cookies is None:
            return
        updated = {}
        needs_rewrite = False
        for cookie in list(self._cookie_jar):
            if cookie.name not in SESSION_COOKIE_NAMES:
                continue
            if _is_valid_cookie(cookie.name, cookie.value or ""):
                if cookie.value != self._active_cookies[cookie.name]:
                    updated[cookie.name] = cookie.value
                    needs_rewrite = True
            else:
                logger.debug("Dropping invalid Subsland cookie %r", cookie.name)
                self._cookie_jar.clear(cookie.domain, cookie.path, cookie.name)
                needs_rewrite = True
        if updated:
            self._active_cookies.update(updated)
        present = {cookie.name for cookie in self._cookie_jar}
        if needs_rewrite or any(name not in present for name in SESSION_COOKIE_NAMES):
            self._write_session_cookies()

    def _request_headers(self, referer=None):
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "bg,en-US;q=0.8,en;q=0.6",
            "Referer": _validate_subsland_url(referer) if referer else SEARCH_URL,
        }
        return headers

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_PAGE_BYTES, referer=None):
        return self._http_fetch(url, timeout=timeout, max_bytes=max_bytes, referer=referer).body

    def _http_fetch(
        self,
        url,
        timeout=HTTP_TIMEOUT_SECONDS,
        max_bytes=MAX_PAGE_BYTES,
        referer=None,
        return_http_errors=False,
    ):
        safe_url = _validate_subsland_url(url)
        headers = self._request_headers(referer=referer)
        for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
            request = urllib.request.Request(safe_url, headers=dict(headers), method="GET")
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    body = response.read(max_bytes + 1)
                    if len(body) > max_bytes:
                        raise ValueError(f"subsland response exceeded {max_bytes} bytes")
                    result = HttpResponse(response.getcode(), body, response.headers.items())
                self._reconcile_session_cookies()
                return result
            except urllib.error.HTTPError as error:
                try:
                    err_body = error.read(min(max_bytes, MAX_ERROR_BYTES))
                    code = error.code
                    err_headers = list(error.headers.items()) if error.headers else []
                finally:
                    error.close()
                self._reconcile_session_cookies()
                if code in RETRYABLE_STATUS and attempt < HTTP_MAX_ATTEMPTS:
                    time.sleep(_retry_delay_seconds(attempt, HttpResponse(code, b"", err_headers).header("retry-after")))
                    continue
                if return_http_errors:
                    return HttpResponse(code, err_body, err_headers)
                if code in RETRYABLE_STATUS or code == 429:
                    raise ServiceUnavailable(f"subsland answered HTTP {code}") from None
                raise RuntimeError(f"subsland request failed with HTTP {code}") from None
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt < HTTP_MAX_ATTEMPTS:
                    time.sleep(_retry_delay_seconds(attempt))
                    continue
                reason = getattr(error, "reason", None) or error
                raise ServiceUnavailable(f"subsland request failed: {reason}") from None
        raise ServiceUnavailable("subsland request exhausted retries")

    def _ensure_cookies_verified(self, config):
        if self._cookies_verified:
            return
        _sleep(config)
        response = self._http_fetch(SEARCH_URL, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_PAGE_BYTES)
        if 'href="/login"' in _decode_html(response.body, response.header("content-type")):
            self._cookies_verified = False
            raise AuthenticationError("subsland: cookies are not valid anymore")
        self._cookies_verified = True

    def _search_pages(self, title, config):
        items = []
        params = {"s": title, "w": "name", "category": 0}
        for page in range(MAX_PAGES):
            if page:
                params["page"] = page
            url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
            _sleep(config)
            response = self._http_fetch(url, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_PAGE_BYTES)
            content_type = response.header("content-type")
            html_text = _decode_html(response.body, content_type)
            if 'href="/login"' in html_text:
                self._cookies_verified = False
                raise AuthenticationError("subsland: cookies are not valid anymore")
            page_items, has_next = parse_search_page(html_text)
            items.extend(page_items)
            if not has_next:
                break
        return items

    def search(self, video, languages, config):
        config = dict(config or {})
        cookies = parse_cookies(config.get("cookies"))
        self._sync_configured_cookies(cookies)

        wanted_langs = _requested_languages(languages)
        if not wanted_langs:
            return []
        video = dict(video or {})
        title = _search_title(video)
        if not title:
            return []
        kind = video.get("kind")
        wanted_season = _non_negative_int(video.get("season")) if kind == "episode" else None
        wanted_episode = _non_negative_int(video.get("episode")) if kind == "episode" else None
        if kind == "episode" and (wanted_season is None or wanted_episode is None):
            return []

        self._ensure_cookies_verified(config)

        results = []
        seen = set()
        for item in self._search_pages(title, config):
            lang_pair = item.get("language")
            if not lang_pair:
                continue
            alpha3, alpha2 = lang_pair
            if alpha3 not in wanted_langs:
                continue
            if not matches_video(item, video):
                continue
            dedupe_key = (item["id"], alpha3)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            is_season_pack = kind == "episode" and item.get("episode") is None
            release_info = "\n".join(item.get("releases") or []) or item["title"]
            matches = derive_matches(video, item)
            score = compute_score(video, matches, is_season_pack=is_season_pack)

            display = {
                "source": "subsland.com",
                "title": item["title"],
            }
            if item.get("title_bg"):
                display["title_bg"] = item["title_bg"]
            if item.get("fps") is not None:
                display["fps"] = item["fps"]
            if item.get("year") is not None:
                display["year"] = item["year"]
            if item.get("uploader"):
                display["uploader"] = item["uploader"]

            payload = {
                "provider": PROVIDER_ID,
                "schema": 1,
                "subtitle_id": str(item["id"]),
                "download_link": item["download_link"],
                "page_link": item["page_link"],
                "kind": kind,
                "title": item["title"],
                "season": wanted_season,
                "episode": wanted_episode,
                "is_season_pack": is_season_pack,
                "release_info": release_info,
            }

            results.append(
                {
                    "provider": PROVIDER_ID,
                    "id": f"{PROVIDER_ID}-{item['id']}",
                    "language": {
                        "alpha3": alpha3,
                        "alpha2": alpha2,
                        "hi": False,
                        "forced": False,
                    },
                    "release_info": release_info,
                    "filename": _candidate_filename(item, alpha2),
                    "matches": matches,
                    "score": score,
                    "score_without_hash": score,
                    "score_out_of": 100,
                    "hash_verifiable": False,
                    "hearing_impaired_verifiable": False,
                    "hearing_impaired": False,
                    "page_link": item["page_link"],
                    "display": display,
                    "provider_payload": payload,
                }
            )
        results.sort(key=lambda entry: entry["score"], reverse=True)
        return results

    def download(self, provider_payload, language, config):
        config = dict(config or {})
        cookies = parse_cookies(config.get("cookies"))
        self._sync_configured_cookies(cookies)

        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("subsland download payload belongs to another provider")
        download_link = _validate_subsland_url(payload.get("download_link"))
        page_link = payload.get("page_link")
        referer = _validate_subsland_url(page_link) if page_link else SEARCH_URL

        _sleep(config)
        response = self._http_fetch(
            download_link,
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            max_bytes=MAX_DOWNLOAD_BYTES,
            referer=referer,
            return_http_errors=True,
        )
        content_type = response.header("content-type")

        if response.status == 403 or _is_bot_check_response(response):
            self._cookies_verified = False
            raise AuthenticationError(
                "subsland: download refused, log in again and update the cookies"
            )
        if response.status in RETRYABLE_STATUS or response.status == 429:
            logger.error(
                "Subsland download failed (status %s, type %s)",
                response.status,
                content_type or "unknown",
            )
            raise ServiceUnavailable(f"subsland download failed with HTTP {response.status}")
        if response.status >= 400:
            logger.error(
                "Subsland download failed (status %s, type %s)",
                response.status,
                content_type or "unknown",
            )
            raise RuntimeError(f"subsland download failed with HTTP {response.status}")

        want_forced = bool(language.get("forced")) if isinstance(language, dict) else False
        return _decode_download_response(response, payload, want_forced=want_forced)


def _decode_download_response(response, payload, want_forced=False):
    content_type = response.header("content-type") or "unknown"
    body = response.body
    if not body:
        logger.error("Empty Subsland download (status %s, type %s)", response.status, content_type)
        raise ValueError("subsland download returned an empty body")
    if _looks_like_html_body(body):
        logger.error("HTML error page on Subsland download (status %s, type %s)", response.status, content_type)
        raise ValueError("subsland download returned an HTML error page")

    if zipfile.is_zipfile(io.BytesIO(body)):
        try:
            return _build_zip_archive_payload(body, payload, want_forced=want_forced)
        except ValueError:
            logger.error(
                "No usable subtitle in Subsland ZIP archive (status %s, type %s)",
                response.status,
                content_type,
            )
            raise

    if _is_rar_archive(body) or _is_7z_archive(body):
        return _pack_archive_payload(body, payload)

    subtitle_format = _detect_direct_subtitle_format(body)
    if subtitle_format is not None:
        return _direct_subtitle_payload(body, subtitle_format)

    logger.error("Unsupported Subsland archive (status %s, type %s)", response.status, content_type)
    raise ValueError("subsland download did not return a supported archive or subtitle")


def _pack_archive_payload(raw_bytes, payload, member=None):
    encoded = {
        "archive_b64": base64.b64encode(raw_bytes).decode("ascii"),
        "archive_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }
    if member is not None:
        encoded["member"] = member
        return encoded
    if payload.get("kind") != "episode":
        encoded["first_subtitle"] = True
        return encoded
    for key in ("season", "episode"):
        value = _non_negative_int(payload.get(key))
        if value is not None:
            encoded[key] = value
    return encoded


def _direct_subtitle_payload(body, subtitle_format):
    normalized = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return {
        "content_b64": base64.b64encode(normalized).decode("ascii"),
        "content_sha256": hashlib.sha256(normalized).hexdigest(),
        "content_type": "application/x-subrip" if subtitle_format == "srt" else "text/plain",
        "format": subtitle_format,
        "empty": False,
    }
