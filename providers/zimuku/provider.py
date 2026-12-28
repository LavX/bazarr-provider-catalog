"""Zimuku provider for the Bazarr+ Provider Hub catalog."""

import base64
import binascii
import functools
import hashlib
import html
import io
import json
import logging
import os
import random
import re
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from http.cookiejar import Cookie, CookieJar

import ua_generator
from ua_generator.options import Options

_PROVIDER_DIR = os.path.dirname(__file__)
if _PROVIDER_DIR and _PROVIDER_DIR not in sys.path:
    sys.path.insert(0, _PROVIDER_DIR)

from yunsuo_templates import YUNSUO_CAPTCHA_TEMPLATE_ROWS  # noqa: E402

logger = logging.getLogger(__name__)

PROVIDER_ID = "zimuku"
BASE_URL = "https://zimuku.org"
SEARCH_URL = f"{BASE_URL}/search"
HTTP_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 4 * 1024 * 1024
MAX_SOLVER_BYTES = 2 * 1024 * 1024
MAX_MERGED_TITLE_SEARCHES = 2
MAX_FALLBACK_TITLE_SEARCHES = 5
YUNSUO_MAX_VERIFY_ATTEMPTS = 8
YUNSUO_COORDINATE_X_RANGE = (800, 1920)
YUNSUO_COORDINATE_Y_RANGE = (600, 1080)
EXTERNAL_SOLVER_COOLDOWN_SECONDS = 15 * 60
SUPPORTED_LANGUAGES = {"eng", "zho", "zho-CN", "zho-TW"}
# Exclude .txt so release instruction files are never treated as subtitle members.
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".smi", ".mpl")

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_ITEM_RE = re.compile(
    r"<div\b(?=[^>]*\bclass=[\"'][^\"']*\bitem\b)[^>]*>(?P<body>.*?)(?=<div\b(?=[^>]*\bclass=[\"'][^\"']*\bitem\b)|</body>|</html>|\Z)",
    re.I | re.S,
)
_ANCHOR_RE = re.compile(r"<a\b[^>]*>(?P<text>.*?)</a>", re.I | re.S)
_ROW_RE = re.compile(r"<tr\b[^>]*>(?P<body>.*?)</tr>", re.I | re.S)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.I | re.S)
_SPAN_RE = re.compile(r"<span\b[^>]*>(?P<text>.*?)</span>", re.I | re.S)
_SUP_TITLE_RE = re.compile(r"\.sup(?:\.|$|\s)", re.I)
_SXXEXX_RE = re.compile(r"\bs0*(?P<season>\d{1,2})[\s._-]*e0*(?P<episode>\d{1,3})\b", re.I)
_X_EPISODE_RE = re.compile(r"\b0*(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})\b", re.I)
_SXXEXX_RANGE_RE = re.compile(
    r"(?<![a-z0-9])s(?P<season>\d{1,2})[\s._-]{0,3}e(?P<ep_start>\d{1,3})(?:[\s._-]{0,3}e(?P<ep_end>\d{1,3}))?(?!\d)",
    re.I,
)
_X_EPISODE_STRICT_RE = re.compile(r"(?<![a-z0-9])(?P<season>\d{1,2})x(?P<episode>\d{1,3})(?!\d)", re.I)
_CN_DIGITS = {char: index for index, char in enumerate("零一二三四五六七八九")}
_ROMAN_SEASONS = {
    "Ⅱ": 2,
    "Ⅲ": 3,
    "Ⅳ": 4,
    "Ⅴ": 5,
    "Ⅵ": 6,
    "Ⅶ": 7,
    "Ⅷ": 8,
    "Ⅸ": 9,
    "Ⅹ": 10,
    "II": 2,
    "III": 3,
    "IV": 4,
    "VI": 6,
    "VII": 7,
    "VIII": 8,
    "IX": 9,
}
_SEASON_CN_RE = re.compile(r"第\s{0,4}([0-9零一二三四五六七八九十]{1,6})\s{0,4}[季期]")
_SEASON_QI_RE = re.compile(r"(?<![0-9A-Za-z])(\d{1,2})\s{0,4}期")
_SEASON_EN_RE = re.compile(r"\b(?:season\s{0,4}|s)(\d{1,2})\b", re.I)
_SEASON_ORDINAL_EN_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s{0,4}season\b", re.I)
_DIR_SEASON_EN_RE = re.compile(r"(?<![0-9A-Za-z])(?:season[\s._-]{0,4}|s)0*(\d{1,2})(?![0-9A-Za-z])", re.I)
_DIR_MULTI_SEASON_RE = re.compile(r"(?<![0-9A-Za-z])(?:season[\s._-]{0,4}|s)0*(\d{1,2})\s{0,4}[-~～+]\s{0,4}(?:(?:season[\s._-]{0,4}|s)0*)?(\d{1,2})(?![0-9A-Za-z])", re.I)
_SEASON_ROMAN_RE = re.compile(
    r"(?<![A-Za-z])(Ⅱ|Ⅲ|Ⅳ|Ⅴ|Ⅵ|Ⅶ|Ⅷ|Ⅸ|Ⅹ|VIII|VII|III|II|IV|VI|IX)(?![A-Za-z])"
)
_EP_CN_RE = re.compile(r"第\s{0,4}(\d{1,3})\s{0,4}[集话話]")
_EP_RANGE_RE = re.compile(r"(?<![0-9A-Za-z.])(\d{1,3})\s{0,4}[-~～]\s{0,4}(\d{1,3})(?![0-9])")
_EP_FANSUB_RE = re.compile(r"(?:\[|【|\s-\s)(\d{1,3})(?:v\d)?(?:\]|】|\s|\.)")
# Archive member labels are release-name conventions rather than ISO codes.
_CHINESE_VARIANT_LABELS = {
    "chs": (
        re.compile(r"(?<![a-z0-9])(?:chs|chn|sc|zh[-_.](?:cn|sg|hans)|gb(?:2312|k|18030)?)(?![a-z0-9])"),
        ("简体", "簡體", "简中", "簡中", "简英", "簡英", "简日", "簡日"),
    ),
    "cht": (
        re.compile(r"(?<![a-z0-9])(?:cht|twn|tc|zh[-_.](?:tw|hk|mo|hant)|big5)(?![a-z0-9])"),
        ("繁体", "繁體", "繁中", "繁英", "繁日"),
    ),
}
_ENGLISH_LABEL_RE = re.compile(r"(?<![a-z0-9])(?:eng|english)(?![a-z0-9])")
_CHINESE_GENERIC_RE = re.compile(r"(?<![a-z0-9])(?:zh|zho|chi)(?![a-z0-9])")


class SolveCooldown:
    """Cooldown gate shared across provider instances for one external solver endpoint."""

    def __init__(self, cooldown_seconds, clock=time.time):
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._cooldown_until = 0.0
        self._lock = threading.Lock()

    def is_available(self):
        with self._lock:
            return self._clock() >= self._cooldown_until

    def report_failure(self):
        with self._lock:
            self._cooldown_until = self._clock() + self._cooldown_seconds

    def report_success(self):
        with self._lock:
            self._cooldown_until = 0.0


_solve_cooldowns = {}
_solve_cooldowns_lock = threading.Lock()


def get_solve_cooldown(key):
    """Return the shared solve cooldown for an external solver key, creating it if needed."""
    with _solve_cooldowns_lock:
        if key not in _solve_cooldowns:
            _solve_cooldowns[key] = SolveCooldown(EXTERNAL_SOLVER_COOLDOWN_SECONDS)
        return _solve_cooldowns[key]


@dataclass
class HttpResponse:
    status: int
    content: bytes
    headers: dict
    url: str


def string_to_hex(value):
    return "".join(hex(ord(char))[2:] for char in value or "")


def parse_yunsuo_challenge(body):
    text = _decode(body)
    location_match = re.search(
        r"self\.location\s*=\s*([\"'])(?P<prefix>.*?)\1\s*\+\s*stringToHex\(",
        text,
        re.I | re.S,
    )
    image_match = re.search(
        r"src\s*=\s*([\"'])data:image/(?P<mime>[^;\"']+);base64,(?P<image>.*?)\1",
        text,
        re.I | re.S,
    )
    if not location_match:
        return None
    return {
        "verify_prefix": html.unescape(location_match.group("prefix")),
        "image_b64": html.unescape(image_match.group("image")) if image_match else "",
        "image_mime": f"image/{image_match.group('mime')}" if image_match else "",
    }


def solve_yunsuo_captcha_image(image_bytes):
    rows = _read_bmp_rows(image_bytes)
    glyphs = _extract_yunsuo_glyphs(rows)
    if len(glyphs) != 5:
        raise ValueError("zimuku yunsuo solver expected 5 glyphs")
    templates = _yunsuo_digit_templates()
    solved = []
    for glyph in glyphs:
        matching = [template for template in templates if template[1] == glyph[0] and template[2] == glyph[1]]
        candidates = matching or templates
        best = min(candidates, key=lambda template: _yunsuo_bitmap_distance(glyph, template[1:]))
        score = _yunsuo_bitmap_distance(glyph, best[1:])
        if score > max(8, glyph[0] * glyph[1] // 3):
            raise ValueError("zimuku yunsuo solver confidence too low")
        solved.append(best[0])
    return "".join(solved)


def _read_bmp_rows(image_bytes):
    if not image_bytes or image_bytes[:2] != b"BM" or len(image_bytes) < 54:
        raise ValueError("zimuku yunsuo captcha is not a BMP image")
    pixel_offset = struct.unpack_from("<I", image_bytes, 10)[0]
    dib_size = struct.unpack_from("<I", image_bytes, 14)[0]
    if dib_size < 40:
        raise ValueError("zimuku yunsuo captcha BMP header is unsupported")
    width = struct.unpack_from("<i", image_bytes, 18)[0]
    height = struct.unpack_from("<i", image_bytes, 22)[0]
    bits_per_pixel = struct.unpack_from("<H", image_bytes, 28)[0]
    compression = struct.unpack_from("<I", image_bytes, 30)[0]
    if width <= 0 or height == 0 or bits_per_pixel != 24 or compression != 0:
        raise ValueError("zimuku yunsuo captcha BMP format is unsupported")
    row_count = abs(height)
    stride = ((width * 3 + 3) // 4) * 4
    if pixel_offset + stride * row_count > len(image_bytes):
        raise ValueError("zimuku yunsuo captcha BMP data is truncated")
    rows = []
    for y in range(row_count):
        source_y = row_count - 1 - y if height > 0 else y
        source = pixel_offset + source_y * stride
        row = []
        for x in range(width):
            blue, green, red = image_bytes[source + x * 3 : source + x * 3 + 3]
            row.append((red, green, blue))
        rows.append(row)
    return rows


def _extract_yunsuo_glyphs(rows):
    if not rows or not rows[0]:
        return []
    width = len(rows[0])
    column_counts = [
        sum(1 for y in range(len(rows)) if _is_yunsuo_digit_pixel(rows[y][x]))
        for x in range(width)
    ]
    runs = []
    start = None
    for index, count in enumerate(column_counts + [0]):
        if count and start is None:
            start = index
        elif start is not None and not count:
            if index - start >= 3:
                runs.append((start, index - 1))
            start = None
    glyphs = []
    for left, right in runs:
        ys = [
            y
            for y, row in enumerate(rows)
            for x in range(left, right + 1)
            if _is_yunsuo_digit_pixel(row[x])
        ]
        if not ys:
            continue
        top = min(ys)
        bottom = max(ys)
        glyph_width = right - left + 1
        bits = []
        for y in range(top, bottom + 1):
            value = 0
            for x in range(left, right + 1):
                value = (value << 1) | (1 if _is_yunsuo_digit_pixel(rows[y][x]) else 0)
            bits.append(value)
        glyphs.append((glyph_width, bottom - top + 1, tuple(bits)))
    return glyphs


def _is_yunsuo_digit_pixel(pixel):
    red, green, blue = pixel
    return green > red + 18 and green > blue + 18 and green < 190


@functools.lru_cache(maxsize=1)
def _yunsuo_digit_templates():
    templates = []
    for line in YUNSUO_CAPTCHA_TEMPLATE_ROWS.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) < 4:
            raise ValueError("zimuku yunsuo captcha template row is invalid")
        digit = parts[0]
        width = int(parts[1])
        height = int(parts[2])
        rows = tuple(int(value, 16) for value in parts[3:])
        if len(rows) != height:
            raise ValueError("zimuku yunsuo captcha template height is invalid")
        templates.append((digit, width, height, rows))
    return tuple(templates)


def _yunsuo_bitmap_distance(left, right):
    left_width, left_height, left_rows = left
    right_width, right_height, right_rows = right
    penalty = (abs(left_width - right_width) + abs(left_height - right_height)) * 100
    height = min(left_height, right_height)
    distance = sum((left_rows[index] ^ right_rows[index]).bit_count() for index in range(height))
    return penalty + distance


def parse_search_results(body, video):
    video = video or {}
    rows = []
    for match in _ITEM_RE.finditer(_decode(body)):
        item_body = match.group("body")
        anchor = _item_title_anchor(item_body) or _first_anchor(item_body)
        if not anchor:
            continue
        title = _strip_tags(anchor["text"])
        if not title:
            continue
        entry_season = None
        if video.get("kind") == "episode":
            if not _season_matches(title, video.get("season")):
                continue
            entry_season = _season_from_title(title) or 1
        url = _absolute_url(anchor["href"])
        if not _is_zimuku_url(url):
            continue
        rows.append(
            {
                "title": title,
                "url": url,
                "year": _result_year(title, video),
                "season": entry_season,
            }
        )
    return rows


def _append_subtitle_rows(rows, seen, row_html, anchor, raw_name, entry_title, season, year):
    if not raw_name or _is_sup_row(row_html, raw_name):
        return
    release = _extract_name(raw_name)
    release = os.path.splitext(release)[0] or os.path.splitext(raw_name)[0]
    if not release:
        return
    detail_url = _absolute_url(anchor["href"])
    if not _is_zimuku_url(detail_url):
        return
    row_languages = _languages_from_row(row_html, release)
    mixed_chinese = "zho-CN" in row_languages and "zho-TW" in row_languages
    for language in row_languages:
        key = (anchor["href"], language)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "language": language,
                "detail_url": detail_url,
                "release_info": release,
                "raw_name": raw_name,
                "entry_title": entry_title,
                "season": season,
                "mixed_chinese": mixed_chinese,
                "year": year,
            }
        )


def parse_search_subtitle_rows(body, video):
    video = video or {}
    rows = []
    seen = set()
    for match in _ITEM_RE.finditer(_decode(body)):
        item = match.group("body")
        title = _item_title(item)
        if not _item_matches_video(title, video):
            continue
        year = _result_year(title, video)
        entry_season = (_season_from_title(title) or 1) if video.get("kind") == "episode" else None
        for row_match in _ROW_RE.finditer(item):
            row = row_match.group("body")
            anchor = _first_anchor(row)
            if not anchor or "/detail/" not in anchor["href"]:
                continue
            raw_name = _strip_tags(anchor.get("title") or anchor["text"])
            _append_subtitle_rows(rows, seen, row, anchor, raw_name, title, entry_season, year)
    return rows


def parse_episode_page(body, year=None, entry_title=None, season=None):
    rows = []
    seen = set()
    for match in _ROW_RE.finditer(_decode(body)):
        row = match.group("body")
        anchor = _first_anchor(row)
        if not anchor:
            continue
        raw_name = _strip_tags(anchor["text"])
        _append_subtitle_rows(rows, seen, row, anchor, raw_name, entry_title, season, year)
    return rows


def extract_download(body, payload=None):
    payload = payload or {}
    # Reject broken responses up front: the download endpoint can answer with an empty
    # stream or an HTML/error page that would otherwise look like a successful download.
    if not body or not body.strip():
        raise ValueError("zimuku empty download response")
    if _is_html_body(body):
        raise ValueError("zimuku returned an HTML/error page instead of a subtitle")
    if _is_archive_body(body):
        # Host-side extraction with worker member selection. A Zimuku archive routinely
        # bundles several languages (CHS + CHT + ENG) for one release; the host lists the
        # members (zip/rar/7z alike) and calls select_archive_member so we language-pin one
        # with our own tagging. Works for rar/7z too, which the worker cannot list itself.
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "select_member": True,
        }
    filename = _coerce_text(payload.get("filename")).lower()
    if filename.endswith(".sup") or body.startswith(b"PG"):
        raise ValueError("zimuku returned an unsupported SUP/PGS bitmap subtitle")
    # Direct, non-archive subtitle body.
    return _content_payload(body, _format_from_filename(payload.get("filename")))


def derive_matches(video, item):
    video = video or {}
    release = item.get("release_info") if isinstance(item, dict) else item
    entry_title = item.get("entry_title") if isinstance(item, dict) else None
    raw_name = (item.get("raw_name") if isinstance(item, dict) else None) or release
    normalized = _normalize(release)
    token_pool = set(normalized.split()) | set(_tokens(entry_title))
    candidates = _title_candidates(video)
    matches = []
    year = item.get("year") if isinstance(item, dict) else None
    if video.get("year") and year and int(video.get("year")) == int(year):
        matches.append("year")
    season, episode = _episode_markers(normalized)
    try:
        video_season = int(video.get("season"))
        video_episode = int(video.get("episode"))
    except (TypeError, ValueError):
        video_season = video_episode = None
    if video.get("kind") == "episode":
        if _matches_any_candidate(candidates, token_pool, (raw_name, entry_title)):
            matches.append("series")
        if video_season is not None and season == video_season:
            matches.append("season")
        if video_episode is not None and episode == video_episode:
            matches.append("episode")
        # Anime releases on Zimuku use Chinese/Japanese titles and season packs
        # ("[Group][Title 第三季][01-12][1080P]..."), so latin token extraction
        # misses series, season, and episode. The parent search result identifies
        # the show and season; episode ranges/numbers come from the raw row name.
        item_season = _coerce_int(item.get("season")) if isinstance(item, dict) else None
        if (
            video_season is not None
            and item_season == video_season
            and _title_in_entry(entry_title, candidates)
        ):
            if "series" not in matches:
                matches.append("series")
            if "season" not in matches:
                matches.append("season")
            if video_episode is not None and video_episode in _episodes_in_name(raw_name):
                if "episode" not in matches:
                    matches.append("episode")
        if not video.get("year") and {"series", "season", "episode"}.issubset(matches):
            matches.append("year")
    else:
        if _matches_any_candidate(candidates, token_pool, (raw_name, entry_title)):
            matches.append("title")
    if _matches_source(video.get("source"), normalized):
        matches.append("source")
    release_group = _coerce_text(video.get("release_group"))
    if release_group and _normalize_release_group(release_group) in _normalize_release_group(release):
        matches.append("release_group")
    return matches


def _score_for_matches(video, matches):
    match_set = set(matches)
    if (video or {}).get("kind") == "episode" and {"series", "season", "episode"}.issubset(match_set):
        return 100
    if (video or {}).get("kind") == "movie" and "title" in match_set:
        return 90
    return 70 if match_set else 40


def compute_score(video, item):
    return _score_for_matches(video, derive_matches(video, item))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Returning None stops urllib from following the redirect so the caller
        # receives the 30x response itself. The Yunsuo verification request must
        # not follow its 302 target, which on a one-use download URL would read
        # and discard the subtitle before download() can fetch it.
        return None


class _ZimukuRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _check_zimuku_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


class ZimukuProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._cookie_jar = CookieJar()
        cookie_processor = urllib.request.HTTPCookieProcessor(self._cookie_jar)
        self._opener = urllib.request.build_opener(cookie_processor, _ZimukuRedirectHandler())
        self._no_redirect_opener = urllib.request.build_opener(cookie_processor, _NoRedirectHandler())
        self._solver_opener = urllib.request.build_opener(_NoRedirectHandler())

    def search(self, video, languages, config):
        video = video or {}
        if video.get("kind") not in {"movie", "episode"}:
            return []
        requested = {_language_code(language) for language in languages or []}
        requested = {language for language in requested if language in SUPPORTED_LANGUAGES}
        if not requested:
            return []
        titles = _title_candidates(video)
        results_by_key = {}
        primary_matched = False
        title_searches = 0
        for index, title in enumerate(titles):
            if index > 0:
                if primary_matched and title_searches >= MAX_MERGED_TITLE_SEARCHES:
                    break
                if title_searches >= MAX_FALLBACK_TITLE_SEARCHES:
                    break
                _sleep(config)
            try:
                title_rows = self._search_title_rows(
                    title,
                    video,
                    requested,
                    config or {},
                    has_prior_hits=bool(results_by_key),
                )
            except Exception as error:
                if results_by_key:
                    logger.warning(
                        "Zimuku complementary search for %r failed (%s); keeping primary hits",
                        title,
                        error,
                    )
                    break
                raise
            title_searches += 1
            for row in title_rows:
                key = (_canonical_detail_key(row["detail_url"]), row["language"])
                _merge_result(results_by_key, key, self._result(video, row, requested=requested), video)
            has_valid_match = any(_title_in_entry(row.get("entry_title"), titles) for row in title_rows)
            if index == 0:
                primary_matched = has_valid_match
            elif primary_matched or has_valid_match:
                break
        return sorted(results_by_key.values(), key=lambda result: result["score"], reverse=True)

    def _search_title_rows(self, title, video, requested, config, has_prior_hits=False):
        query = _query_for_title(title, video)
        search_url = f"{SEARCH_URL}?q={urllib.parse.quote_plus(query)}"
        search_response = self._bypass_get(search_url, config)
        title_rows = self._collect_search_rows(
            search_response,
            search_url,
            video,
            requested,
            config,
            has_prior_hits=has_prior_hits,
        )
        if (
            not title_rows
            and video.get("kind") == "episode"
            and video.get("season")
            and query != title
        ):
            # Zimuku lists anime under Chinese/Japanese titles without "S02",
            # and the ".S02" suffix can turn a matching title into zero results
            # or only unrelated season hits. Seasons are still filtered below.
            _sleep(config)
            search_url = f"{SEARCH_URL}?q={urllib.parse.quote_plus(title)}"
            search_response = self._bypass_get(search_url, config)
            title_rows = self._collect_search_rows(
                search_response,
                search_url,
                video,
                requested,
                config,
                has_prior_hits=has_prior_hits,
            )
        return title_rows

    def _collect_search_rows(self, search_response, search_url, video, requested, config, has_prior_hits=False):
        title_rows = []
        seen_local = set()
        for row in parse_search_subtitle_rows(search_response.content, video):
            if not _requested(row["language"], requested) or not _row_matches_episode(video, row):
                continue
            key = (_canonical_detail_key(row["detail_url"]), row["language"])
            if key in seen_local:
                continue
            seen_local.add(key)
            title_rows.append(row)
        if title_rows:
            return title_rows
        for result_page in parse_search_results(search_response.content, video):
            _sleep(config)
            try:
                page_response = self._bypass_get(result_page["url"], config, referer=search_url)
            except Exception as error:
                if has_prior_hits or title_rows:
                    logger.warning("Zimuku result page %s failed (%s); keeping collected hits", result_page["url"], error)
                    break
                raise
            rows = parse_episode_page(
                page_response.content,
                result_page["year"],
                entry_title=result_page["title"],
                season=result_page.get("season"),
            )
            for row in rows:
                if not _requested(row["language"], requested) or not _row_matches_episode(video, row):
                    continue
                key = (_canonical_detail_key(row["detail_url"]), row["language"])
                if key in seen_local:
                    continue
                seen_local.add(key)
                title_rows.append(row)
        return title_rows

    def download(self, provider_payload, language, config):
        provider_payload = dict(provider_payload or {})
        config = dict(config or {})
        detail_url = provider_payload.get("detail_url")
        if not detail_url:
            raise ValueError("zimuku detail_url missing from provider payload")
        detail_url = _resolve_url(BASE_URL, detail_url)
        selected_language = provider_payload.get("language") or _language_code(language)
        detail = self._bypass_get(detail_url, config)
        down_page_url = _download_page_url(detail.content, detail_url)
        down_page = self._bypass_get(down_page_url, config, referer=detail_url)
        file_url = _final_download_url(down_page.content, down_page_url)
        file_response = self._bypass_get(file_url, config, referer=detail_url)
        filename = _filename_from_headers(file_response.headers) or provider_payload.get("filename")
        payload = dict(provider_payload)
        payload.update({"filename": filename, "language": selected_language})
        return extract_download(file_response.content, payload)

    def select_archive_member(self, provider_payload, language, members, config):
        # Host lists the archive members (zip/rar/7z); we language-pin one with the same
        # tagging _languages_from_row uses. Returns {member, decision: pin|defer|reject}.
        payload = dict(provider_payload or {})
        payload["language"] = payload.get("language") or _language_code(language)
        member, decision = _pick_archive_member(members, payload)
        return {"member": member, "decision": decision}

    def _result(self, video, item, requested=None):
        video = video or {}
        matches = derive_matches(video, item)
        score = compute_score(video, item)
        language_payload = _language_payload(item["language"], requested=requested)
        filename = f"zimuku.{_slug(item.get('release_info'))}.{item['language']}.zip"
        # Store episode (and season) so download() can pass episode for host-side
        # member selection by the Provider Hub.
        episode = _coerce_int(video.get("episode")) if video.get("kind") == "episode" else None
        season = _coerce_int(video.get("season")) if video.get("kind") == "episode" else None
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "detail_url": item["detail_url"],
            "release_info": item["release_info"],
            "filename": filename,
            "language": item["language"],
            "year": item.get("year"),
            "season": season,
            "episode": episode,
            "mixed_chinese": bool(item.get("mixed_chinese")),
        }
        return {
            "id": hashlib.sha1(f"{item['detail_url']}|{item['language']}".encode("utf-8")).hexdigest(),
            "provider": PROVIDER_ID,
            "language": language_payload,
            "release_info": item["release_info"],
            "filename": filename,
            "title": item["release_info"],
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "matches": matches,
            "hash_verifiable": False,
            # Zimuku does not mark hearing-impaired subtitles.
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": item["detail_url"],
            "provider_payload": payload,
            "display": {
                "source": "zimuku.org",
                "title": item.get("entry_title") or item["release_info"],
                "release": item["release_info"],
            },
        }

    def _bypass_get(self, url, config, referer=None):
        config = config or {}
        current_url = url
        solver_state = {"external_attempted": False, "pending_solver_key": None}
        previous_state = getattr(self, "_yunsuo_solver_state", None)
        self._yunsuo_solver_state = solver_state
        try:
            for _attempt in range(YUNSUO_MAX_VERIFY_ATTEMPTS):
                response = self._http_get_response(current_url, referer=referer)
                challenge = parse_yunsuo_challenge(response.content)
                if challenge:
                    if solver_state["pending_solver_key"] is not None:
                        logger.warning(
                            "Zimuku paid captcha answer was rejected, pausing external solver for %ss",
                            EXTERNAL_SOLVER_COOLDOWN_SECONDS,
                        )
                        get_solve_cooldown(solver_state["pending_solver_key"]).report_failure()
                        solver_state["pending_solver_key"] = None
                    code = self._solve_yunsuo_image(challenge, config)
                    if not code:
                        if solver_state["external_attempted"]:
                            code = _fallback_yunsuo_coordinate()
                        else:
                            raise ValueError("zimuku yunsuo captcha response required")
                    self._set_cookie("srcurl", string_to_hex(_yunsuo_source_url(challenge, response.url)), response.url)
                    verify_url = _challenge_verify_url(challenge, response.url, code)
                    self._http_get_response(verify_url, referer=response.url, allow_redirects=False)
                    current_url = url
                    continue
                if response.status >= 400:
                    raise RuntimeError(f"zimuku request failed with HTTP {response.status}: {current_url}")
                return response
            if solver_state["pending_solver_key"] is not None:
                get_solve_cooldown(solver_state["pending_solver_key"]).report_failure()
                solver_state["pending_solver_key"] = None
            raise RuntimeError("zimuku yunsuo verification did not complete")
        finally:
            self._yunsuo_solver_state = previous_state

    def _solve_yunsuo_image(self, challenge, config):
        config = config or {}
        if config.get("captcha_response"):
            return str(config["captcha_response"])
        image_b64 = _coerce_text(challenge.get("image_b64"))
        if not image_b64:
            return _fallback_yunsuo_coordinate()
        try:
            return solve_yunsuo_captcha_image(base64.b64decode(image_b64, validate=True))
        except (binascii.Error, ValueError):
            pass
        solver_url = _coerce_text(config.get("captcha_solver_url"))
        if not solver_url:
            return None
        solver_state = getattr(self, "_yunsuo_solver_state", None)
        if solver_state is not None:
            if solver_state["external_attempted"]:
                return None
            solver_state["external_attempted"] = True
        solved = self._solve_with_external_solver(challenge, config, solver_url)
        if solved and solver_state is not None:
            solver_state["pending_solver_key"] = solver_url
        return solved

    def _solve_with_external_solver(self, challenge, config, solver_url):
        try:
            solver_url = _validate_external_solver_url(solver_url)
        except ValueError as error:
            logger.warning("Zimuku external captcha solver URL rejected: %s", error)
            return None
        cooldown = get_solve_cooldown(solver_url)
        if not cooldown.is_available():
            logger.debug("Zimuku external captcha solver is in cooldown, skipping")
            return None
        timeout = max(1, int(config.get("captcha_solver_timeout_ms") or 30000) / 1000)
        payload = {
            "provider": PROVIDER_ID,
            "type": "image_to_text",
            "image_b64": challenge.get("image_b64") or "",
            "image_mime": challenge.get("image_mime") or "image/bmp",
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token = _coerce_text(config.get("captcha_solver_token"))
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            body = self._raw_request(
                solver_url,
                method="POST",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                timeout=timeout,
            )
            response = json.loads(body.decode("utf-8"))
        except Exception as error:
            cooldown.report_failure()
            logger.warning("Zimuku external captcha solver failed: %s", error)
            return None
        if isinstance(response, dict):
            for key in ("response", "text", "token", "captcha_response"):
                if response.get(key):
                    cooldown.report_success()
                    return str(response[key])
        cooldown.report_failure()
        logger.warning(
            "Zimuku external captcha solver returned no answer, pausing for %ss",
            EXTERNAL_SOLVER_COOLDOWN_SECONDS,
        )
        return None

    def _http_get_response(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, allow_redirects=True):
        url = _check_zimuku_url(url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if referer and _is_zimuku_url(referer):
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers, method="GET")
        opener = self._opener if allow_redirects else self._no_redirect_opener
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("zimuku response exceeded maximum size")
                return HttpResponse(
                    getattr(response, "status", 200),
                    body,
                    dict(response.headers.items()),
                    response.geturl(),
                )
        except urllib.error.HTTPError as error:
            try:
                body = error.read(MAX_ERROR_BYTES)
            finally:
                error.close()
            return HttpResponse(error.code, body, dict(error.headers.items()), error.geturl())

    def _raw_request(self, url, method="GET", data=None, headers=None, timeout=HTTP_TIMEOUT_SECONDS):
        url = _validate_external_solver_url(url)
        request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            with self._solver_opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_SOLVER_BYTES + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        if len(body) > MAX_SOLVER_BYTES:
            raise ValueError("zimuku captcha solver response exceeded maximum size")
        return body

    def _set_cookie(self, name, value, url):
        host = urllib.parse.urlparse(url).hostname or urllib.parse.urlparse(BASE_URL).hostname
        cookie = Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=host,
            domain_specified=True,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        self._cookie_jar.set_cookie(cookie)


def _validate_external_solver_url(url):
    text = str(url or "").strip()
    try:
        parts = urllib.parse.urlsplit(text)
        _ = parts.port
    except ValueError as exc:
        raise ValueError("captcha_solver_url is invalid") from exc
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("captcha_solver_url must use http:// or https:// with a host and no credentials")
    return text


def _query_for_title(title, video):
    video = video or {}
    if video.get("kind") == "episode" and video.get("season"):
        return f"{title}.S{int(video['season']):02d}"
    if video.get("year"):
        return f"{title} {int(video['year'])}"
    return str(title)


def _queries(video):
    return [_query_for_title(title, video) for title in _title_candidates(video)]


def _has_search_items(body):
    return _ITEM_RE.search(_decode(body)) is not None


def _requested(language, requested):
    if language in requested:
        return True
    return language.startswith("zho") and "zho" in requested


def _language_code(language):
    if isinstance(language, str):
        lowered = language.strip().lower()
        if lowered in {"zho-tw", "zho-hk", "zho-mo", "zho-hant"}:
            return "zho-TW"
        if lowered in {"zho-cn", "zho-sg", "zho-hans"}:
            return "zho-CN"
        return language.strip()
    if isinstance(language, dict):
        alpha3 = (language.get("alpha3") or "").strip()
        if alpha3 in {"zho-CN", "zho-TW"}:
            return alpha3
        if alpha3 == "zho":
            script = (language.get("script") or "").strip().lower()
            if script == "hant":
                return "zho-TW"
            if script == "hans":
                return "zho-CN"
            country = (language.get("country_alpha2") or language.get("country") or "").strip().upper()
            if country in {"TW", "HK", "MO"}:
                return "zho-TW"
            if country in {"CN", "SG"}:
                return "zho-CN"
        return alpha3
    return ""


def _language_payload(language, requested=None):
    if language == "zho-TW":
        return {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"}
    if language == "zho-CN":
        if requested and "zho-CN" not in requested and "zho" in requested:
            return {"alpha3": "zho", "alpha2": "zh"}
        return {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "CN"}
    if language == "zho":
        return {"alpha3": "zho", "alpha2": "zh"}
    return {"alpha3": "eng", "alpha2": "en"}


def _anchors(text):
    for match in _ANCHOR_RE.finditer(text or ""):
        tag = match.group(0)
        href = _attr(tag, "href")
        if href:
            yield {"href": href, "text": match.group("text"), "title": _attr(tag, "title")}


def _first_anchor(text):
    return next(_anchors(text), None)


def _item_title_anchor(item):
    title_match = re.search(
        r"<p\b(?=[^>]*\bclass=[\"'][^\"']*\btt\b)[^>]*>(?P<body>.*?)</p>",
        item or "",
        re.I | re.S,
    )
    candidates = [title_match.group("body")] if title_match else []
    candidates.append(item)
    for candidate in candidates:
        for anchor in _anchors(candidate):
            if _strip_tags(anchor["text"]):
                return anchor
    return None


def _item_title(item):
    anchor = _item_title_anchor(item)
    return _strip_tags(anchor["text"]) if anchor else None


def _item_matches_video(title, video):
    if not title:
        return False
    video = video or {}
    if video.get("kind") == "episode" and not _season_matches(title, video.get("season")):
        return False
    if video.get("kind") != "episode":
        try:
            expected_year = int(video.get("year")) if video.get("year") else None
            actual_year = int(_result_year(title, video)) if _result_year(title, video) else None
        except (TypeError, ValueError):
            expected_year = actual_year = None
        if expected_year and actual_year and expected_year != actual_year:
            return False
    item_tokens = _title_latin_tokens(title)
    if not item_tokens:
        return True
    for candidate in _title_candidates(video):
        if _has_non_ascii_letter(candidate) and _title_in_entry(title, [candidate]):
            return True
        candidate_tokens = _title_latin_tokens(candidate)
        if candidate_tokens:
            if item_tokens == candidate_tokens:
                return True
            if len(candidate_tokens) > 1 and item_tokens[: len(candidate_tokens)] == candidate_tokens:
                return True
            if (
                video.get("kind") == "episode"
                and item_tokens[: len(candidate_tokens)] == candidate_tokens
                and _only_season_tail(item_tokens[len(candidate_tokens) :])
            ):
                return True
        elif _title_in_entry(title, [candidate]):
            return True
    return False


def _only_season_tail(tokens):
    if not tokens:
        return False
    roman_lower = {key.lower() for key in _ROMAN_SEASONS}
    for token in tokens:
        if token == "season" or token in roman_lower:
            continue
        if token.isdigit() and len(token) <= 2:
            continue
        if re.fullmatch(r"s\d{1,2}|\d{1,2}(?:st|nd|rd|th)", token):
            continue
        return False
    return True


def _has_non_ascii_letter(value):
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", _coerce_text(value))
        if not unicodedata.combining(ch)
    )
    return any(ch.isalpha() and not ch.isascii() for ch in folded)


def _title_candidates(video):
    title_key = "series" if (video or {}).get("kind") == "episode" else "title"
    alt_key = "alternative_series" if (video or {}).get("kind") == "episode" else "alternative_titles"
    values = [video.get(title_key)] if video else []
    alternatives = (video or {}).get(alt_key) or []
    if isinstance(alternatives, str):
        values.append(alternatives)
    elif isinstance(alternatives, (list, tuple)):
        values.extend(alternatives)
    deduped = {}
    for raw in values:
        text = _coerce_text(raw)
        if text:
            deduped.setdefault(_normalize_title(text) or text.casefold(), text)
    unique = list(deduped.values())
    if len(unique) <= 2:
        return unique
    lead_non_ascii = _has_non_ascii_letter(unique[0])
    return [unique[0]] + sorted(unique[1:], key=lambda item: _has_non_ascii_letter(item) == lead_non_ascii)


def _matches_any_candidate(candidates, token_pool, raw_texts):
    compact_texts = [_normalize_title(text) for text in raw_texts if text]
    for candidate in candidates or ():
        if _has_non_ascii_letter(candidate):
            compact = _normalize_title(candidate)
            if len(compact) >= 2 and any(compact in text for text in compact_texts):
                return True
        else:
            tokens = _tokens(candidate)
            if tokens and all(token in token_pool for token in tokens):
                return True
    return False


def _canonical_detail_key(url):
    parts = urllib.parse.urlsplit(_coerce_text(url))
    path = parts.path.rstrip("/")
    return f"{(parts.hostname or '').lower()}{path}" if parts.hostname else path


def _merge_result(results_by_key, key, candidate, video):
    existing = results_by_key.get(key)
    if existing is None:
        results_by_key[key] = candidate
        return
    winner = (
        candidate
        if (candidate["score"], len(candidate["matches"]), len(candidate.get("release_info") or ""))
        > (existing["score"], len(existing["matches"]), len(existing.get("release_info") or ""))
        else existing
    )
    merged = list(dict.fromkeys([*winner["matches"], *existing["matches"], *candidate["matches"]]))
    score = max(existing["score"], candidate["score"], _score_for_matches(video, merged))
    results_by_key[key] = {**winner, "matches": merged, "score": score, "score_without_hash": score}


def _normalize_title(title):
    """Lowercase and drop punctuation/spaces (half- and full-width); keeps CJK and kana."""
    return _NON_ALNUM_RE.sub("", _coerce_text(title).lower())


def _title_in_entry(entry_title, titles):
    """True if one of the video's titles appears in a Zimuku search result title."""
    entry = _normalize_title(entry_title)
    if not entry:
        return False
    for title in titles or ():
        normalized = _normalize_title(title)
        if len(normalized) >= 2 and normalized in entry:
            return True
    return False


def _title_latin_tokens(value):
    tokens = re.findall(r"[a-z0-9]+", _coerce_text(value).lower())
    return [token for token in tokens if not re.fullmatch(r"(?:19|20)\d{2}", token)]


def _season_matches(title, season):
    try:
        expected = int(season)
    except (TypeError, ValueError):
        return True
    actual = _season_from_title(title)
    return (actual or 1) == expected


def _season_from_title(title):
    """Extract an explicit season number from a Zimuku result title, or None if absent.

    Recognizes Chinese seasons ("第三季", "第二期", "2期"), English markers
    ("Season 4", "S4"), and roman numerals ("Ⅲ", "III").
    """
    text = title or ""
    match = _SEASON_CN_RE.search(text)
    if match:
        parsed = _cn_to_int(match.group(1))
        if parsed:
            return parsed
    match = _SEASON_QI_RE.search(text)
    if match:
        return int(match.group(1))
    match = _SEASON_EN_RE.search(text)
    if match:
        return int(match.group(1))
    match = _SEASON_ORDINAL_EN_RE.search(text)
    if match:
        return int(match.group(1))
    match = _SEASON_ROMAN_RE.search(text)
    if match:
        return _ROMAN_SEASONS[match.group(1)]
    return None


def _cn_to_int(value):
    """Convert "3", "三", "十二", or "二十" (1-99) to an int; None if invalid."""
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    if not text or any(char not in _CN_DIGITS and char != "十" for char in text):
        return None
    if "十" not in text:
        return _CN_DIGITS[text] if len(text) == 1 else None
    tens, _, ones = text.partition("十")
    if (tens and tens not in _CN_DIGITS) or (ones and ones not in _CN_DIGITS):
        return None
    return (_CN_DIGITS[tens] if tens else 1) * 10 + (_CN_DIGITS[ones] if ones else 0)


def _episodes_in_name(name):
    """Return episode numbers covered by a subtitle or archive member name; empty if unknown.

    Handles "S03E11", "S03E01-E02", "第11集", ranges like "[01-12]" or "01-11TV全集",
    and single numbers in fansub style "[11]" or " - 11 ".
    """
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    match = _SXXEXX_RANGE_RE.search(base)
    if match:
        first = int(match.group("ep_start"))
        last = int(match.group("ep_end") or first)
        return set(range(first, last + 1)) if first <= last else {first}
    match = _EP_CN_RE.search(base)
    if match:
        return {int(match.group(1))}
    for match in _EP_RANGE_RE.finditer(base):
        first, last = int(match.group(1)), int(match.group(2))
        if first < last:
            return set(range(first, last + 1))
    match = _EP_FANSUB_RE.search(base)
    if match:
        return {int(match.group(1))}
    return set()


def _result_year(title, video):
    years = [int(item) for item in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", title or "")]
    if not years:
        return video.get("year")
    if video.get("kind") == "episode" and video.get("season"):
        return years[0] - int(video.get("season")) + 1
    return years[0]


def _languages_from_row(row, release):
    found = []
    searchable = f"{row} {release}".lower()
    for tag_match in _IMG_RE.finditer(row):
        tag = tag_match.group(0)
        src_alt = f"{_attr(tag, 'src') or ''} {_attr(tag, 'alt') or ''}".lower()
        if "hongkong" in src_alt or "繁" in src_alt or "cht" in src_alt:
            found.append("zho-TW")
        if "china" in src_alt or "jollyroger" in src_alt or "简" in src_alt or "chs" in src_alt:
            found.append("zho-CN")
        if "english" in src_alt or "英文" in src_alt or re.search(r"\beng\b", src_alt):
            found.append("eng")
    # Always merge filename/text-derived languages with the flag-derived ones.
    # A row can carry a Chinese flag plus a bilingual release such as
    # *.CHS.ENG.srt, and gating the text scan behind "if not found" would drop
    # the English half so English requests never see a valid candidate.
    if any(token in searchable for token in ("cht", "big5", "繁体", "繁體")):
        found.append("zho-TW")
    if any(token in searchable for token in ("chs", "gb", "简体", "簡體")):
        found.append("zho-CN")
    if "简繁" in searchable or "繁简" in searchable:
        found.append("zho-CN")
        found.append("zho-TW")
    if re.search(r"\beng(?:lish)?\b|英文", searchable):
        found.append("eng")
    deduped = []
    for language in found:
        if language not in deduped:
            deduped.append(language)
    return deduped


def _is_sup_row(row, raw_name):
    for match in _SPAN_RE.finditer(row or ""):
        classes = (_attr(match.group(0), "class") or "").lower().split()
        if "label-info" in classes and _strip_tags(match.group("text")).upper() == "SUP":
            return True
    if _SUP_TITLE_RE.search(raw_name or "") and not any(
        ext in (raw_name or "").lower() for ext in (".srt", ".ass", ".ssa")
    ):
        return True
    return False


def _download_page_url(body, base_url):
    text = _decode(body)
    for match in _ANCHOR_RE.finditer(text):
        tag = match.group(0)
        if _attr(tag, "id") == "down1":
            href = _attr(tag, "href")
            if href:
                return _resolve_url(base_url, href)
    raise ValueError("zimuku download page link was not found")


def _final_download_url(body, base_url):
    text = _decode(body)
    for match in _ANCHOR_RE.finditer(text):
        tag = match.group(0)
        if (_attr(tag, "rel") or "").lower() == "nofollow":
            href = _attr(tag, "href")
            if href:
                return _resolve_url(base_url, href)
    raise ValueError("zimuku final download link was not found")


def _filename_from_headers(headers):
    value = ""
    for key, header_value in (headers or {}).items():
        if key.lower() == "content-disposition":
            value = header_value
            break
    match = re.search(r"filename\*?=(?:UTF-8''|[\"']?)(?P<name>[^\"';]+)", value or "", re.I)
    return urllib.parse.unquote(match.group("name")) if match else None


def _extract_name(name):
    name, suffix = os.path.splitext(name or "")
    chinese = [match.start(0) for match in re.finditer(r"[\u4e00-\u9fff]", name)]
    latin = [match.start(0) for match in re.finditer(r"[a-zA-Z0-9]", name)]
    if not latin:
        return ""
    first_latin, last_latin = latin[0], latin[-1]
    first_chinese = chinese[0] if chinese else -1
    last_chinese = chinese[-1] if chinese else -1
    if last_chinese < first_latin:
        cleaned = name[first_latin:]
    elif last_latin < first_chinese:
        cleaned = name[:first_chinese]
    else:
        best = (0, 0)
        start = None
        for index, char in enumerate(name):
            if re.match(r"[a-zA-Z0-9 ._\-\[\]()]+", char):
                if start is None:
                    start = index
            elif start is not None:
                if index - start > best[1] - best[0]:
                    best = (start, index)
                start = None
        if start is not None and len(name) - start > best[1] - best[0]:
            best = (start, len(name))
        cleaned = name[best[0]:best[1]]
    return cleaned.strip(" ._-") + suffix


def _absolute_url(value):
    return _quote_url(_raw_absolute_url(value))


def _raw_absolute_url(value):
    value = html.unescape((value or "").strip())
    if value.startswith("http://") or value.startswith("https://"):
        return value
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("/"):
        return f"{BASE_URL}{value}"
    return f"{BASE_URL}/{value.lstrip('/')}"


def _check_zimuku_url(url):
    text = str(url or "").strip()
    parsed = urllib.parse.urlsplit(text)
    host = parsed.netloc.lower().removesuffix(":443")
    allowed = host in {"zimuku.org", "srtku.com"} or host.endswith((".zimuku.org", ".srtku.com"))
    if parsed.scheme.lower() != "https" or not allowed or not all(ch.isalnum() or ch in ".-" for ch in host):
        raise ValueError("zimuku URL must stay on https://zimuku.org")
    return text


def _is_zimuku_url(url):
    try:
        _check_zimuku_url(url)
        return True
    except ValueError:
        return False


def _resolve_url(base_url, href):
    href = html.unescape((href or "").strip())
    if href.startswith("//"):
        return _check_zimuku_url(_quote_url(f"https:{href}"))
    base = html.unescape((base_url or BASE_URL).strip())
    if base.startswith("//"):
        base = f"https:{base}"
    joined = urllib.parse.urljoin(base, href)
    if joined.startswith("//"):
        joined = f"https:{joined}"
    return _check_zimuku_url(_quote_url(joined))


def _yunsuo_source_url(challenge, fallback_url):
    prefix = _coerce_text((challenge or {}).get("verify_prefix")) or ""
    source, marker, _tail = prefix.partition("&security_verify_img=")
    if marker and source:
        source_text = html.unescape(source.strip())
        if source_text.startswith("//"):
            return f"https:{source_text}"
        base = fallback_url or BASE_URL
        if base.startswith("//"):
            base = f"https:{base}"
        joined = urllib.parse.urljoin(base, source_text)
        return f"https:{joined}" if joined.startswith("//") else joined
    return fallback_url


def _challenge_verify_url(challenge, response_url, code):
    prefix = _coerce_text((challenge or {}).get("verify_prefix"))
    return _resolve_url(response_url, f"{prefix}{string_to_hex(code)}")


def _fallback_yunsuo_coordinate():
    x = random.randrange(*YUNSUO_COORDINATE_X_RANGE)
    y = random.randrange(*YUNSUO_COORDINATE_Y_RANGE)
    return f"{x},{y}"


def _quote_url(value):
    parts = urllib.parse.urlsplit(value)
    path = urllib.parse.quote(parts.path, safe="/%")
    query = urllib.parse.quote(parts.query, safe="=&%+")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _attr(tag, name):
    match = re.search(rf"\b{name}\s*=\s*([\"'])(?P<value>.*?)\1", tag or "", re.I | re.S)
    return html.unescape(match.group("value")) if match else None


def _strip_tags(value):
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", value or ""))).strip()


def _decode(body):
    if isinstance(body, str):
        return body
    return (body or b"").decode("utf-8", errors="replace")


def _coerce_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _normalize(value):
    value = unicodedata.normalize("NFKD", _coerce_text(value)).encode("ascii", "ignore").decode("ascii")
    return _NON_ALNUM_RE.sub(" ", value.lower()).strip()


def _tokens(value):
    return _normalize(value).split()


def _slug(value):
    slug = "-".join(_tokens(value))[:90]
    return slug or "subtitle"


def _episode_markers(normalized):
    for pattern in (_SXXEXX_RE, _X_EPISODE_RE):
        match = pattern.search(normalized or "")
        if match:
            return int(match.group("season")), int(match.group("episode"))
    return None, None


def _row_matches_episode(video, row):
    # Episode searches can surface season packs or sibling episodes (S01E02,
    # S01E03, [05]) under the same season result. When a row carries an explicit
    # episode marker or range it must include the requested episode, otherwise a
    # request for S01E01 would offer the wrong-episode subtitle for download.
    video = video or {}
    if video.get("kind") != "episode":
        return True
    try:
        video_episode = int(video.get("episode"))
    except (TypeError, ValueError):
        return True
    video_season = _coerce_int(video.get("season"))
    raw_name = row.get("raw_name") or row.get("release_info") or ""
    season, episode = _episode_markers(_normalize(row.get("release_info")))
    episodes = _episodes_in_name(raw_name)
    if episodes:
        if video_episode not in episodes:
            return False
        if season is not None and video_season is not None and season != video_season:
            return False
        return True
    if episode is None:
        return True
    if episode != video_episode:
        return False
    if season is not None and video_season is not None and season != video_season:
        return False
    return True


def _matches_source(value, normalized_text):
    if not _coerce_text(value):
        return False
    token = _normalize(value)
    aliases = {
        "blu ray": {"bluray", "brrip", "bdrip"},
        "bluray": {"bluray", "brrip", "bdrip"},
        "web": {"web", "webdl", "webrip"},
        "hdtv": {"hdtv"},
    }
    return token in normalized_text.split() or bool(aliases.get(token, set()) & set(normalized_text.split()))


def _normalize_release_group(value):
    return re.sub(r"[^a-z0-9]+", "", (_coerce_text(value) or "").lower())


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


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_archive_body(body):
    # The host extracts zip, rar, and 7z. Detect all three by signature so the raw
    # archive bytes are handed back for host-side member selection and encoding.
    return (
        _is_rar_archive(body)
        or _is_7z_archive(body)
        or zipfile.is_zipfile(io.BytesIO(body or b""))
    )


def _is_hidden_member(name):
    parts = (name or "").replace("\\", "/").split("/")
    return any(part.startswith(".") or part == "__MACOSX" for part in parts if part)


def _requested_chinese_variant(language):
    if isinstance(language, dict):
        alpha3 = (language.get("alpha3") or "").strip()
        if alpha3 in {"zho-TW", "zho-HK", "zho-MO"}:
            return "cht"
        if alpha3 in {"zho-CN", "zho-SG"}:
            return "chs"
        if alpha3 != "zho":
            return None
        script = (language.get("script") or "").strip().lower()
        if script == "hant":
            return "cht"
        if script == "hans":
            return "chs"
        country = (language.get("country_alpha2") or language.get("country") or "").strip().upper()
        return "cht" if country in {"TW", "HK", "MO"} else "chs"
    code = _language_code(language)
    if code == "zho-TW":
        return "cht"
    if code in {"zho", "zho-CN"}:
        return "chs"
    return None


def _decode_gbk_member_name(value):
    try:
        return (value or "").encode("cp437").decode("gbk", "ignore")
    except (UnicodeError, LookupError):
        return value or ""


def _chinese_variant_labels(name):
    """Return explicit Chinese script labels, checking the filename before parent folders."""
    for raw_part in reversed((name or "").replace("\\", "/").split("/")):
        names = [raw_part.lower()]
        decoded = _decode_gbk_member_name(raw_part).lower()
        if decoded != names[0]:
            names.append(decoded)
        labels = {
            variant
            for variant, (pattern, markers) in _CHINESE_VARIANT_LABELS.items()
            if any(pattern.search(candidate) or any(marker in candidate for marker in markers) for candidate in names)
        }
        if labels:
            return labels
    return set()


def _has_english_label(name):
    raw_base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    lowered = raw_base.lower()
    if _ENGLISH_LABEL_RE.search(lowered) or "英文" in lowered:
        return True
    return "英文" in _decode_gbk_member_name(raw_base).lower()


def _has_chinese_generic_label(name):
    raw_base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    lowered = raw_base.lower()
    if _CHINESE_GENERIC_RE.search(lowered) or any(marker in lowered for marker in ("中英", "双语", "雙語", "中文")):
        return True
    decoded = _decode_gbk_member_name(raw_base).lower()
    return any(marker in decoded for marker in ("中英", "双语", "雙語", "中文"))


def _is_english_only_member(name):
    return _has_english_label(name) and not _has_chinese_generic_label(name)


def _member_language_for_english(name):
    if _chinese_variant_labels(name):
        return "zho"
    if _has_english_label(name):
        return "eng"
    if _has_chinese_generic_label(name):
        return "zho"
    return None


def _explicit_season_in_segment(segment):
    """Extract a single unambiguous explicit season marker from a filename or directory segment."""
    candidates = [segment or ""]
    decoded = _decode_gbk_member_name(segment or "")
    if decoded != candidates[0]:
        candidates.append(decoded)
    seasons = []
    for text in candidates:
        if _DIR_MULTI_SEASON_RE.search(text):
            return None
        for match in _SEASON_CN_RE.finditer(text):
            parsed = _cn_to_int(match.group(1))
            if parsed is not None and parsed not in seasons:
                seasons.append(parsed)
        for match in _SEASON_QI_RE.finditer(text):
            parsed = int(match.group(1))
            if parsed not in seasons:
                seasons.append(parsed)
        for match in _DIR_SEASON_EN_RE.finditer(text):
            parsed = int(match.group(1))
            if parsed not in seasons:
                seasons.append(parsed)
        for match in _SEASON_ORDINAL_EN_RE.finditer(text):
            parsed = int(match.group(1))
            if parsed not in seasons:
                seasons.append(parsed)
    return seasons[0] if len(seasons) == 1 else None


def _parent_directory_season(name):
    """Return the season from the nearest enclosing directory that names one, or None."""
    parts = [part for part in (name or "").replace("\\", "/").split("/")[:-1] if part]
    for raw_part in reversed(parts):
        season = _explicit_season_in_segment(raw_part)
        if season is not None:
            return season
    return None


def _member_episode_info(name):
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    match = _SXXEXX_RANGE_RE.search(base)
    if match:
        file_season = int(match.group("season"))
        first = int(match.group("ep_start"))
        last = int(match.group("ep_end") or first)
        return file_season, set(range(first, last + 1)) if first <= last else {first}
    match = _X_EPISODE_STRICT_RE.search(base)
    if match:
        return int(match.group("season")), {int(match.group("episode"))}
    episodes = _episodes_in_name(base)
    if not episodes:
        decoded_base = _decode_gbk_member_name(base)
        if decoded_base != base:
            episodes = _episodes_in_name(decoded_base)
    if episodes:
        file_season = _explicit_season_in_segment(base)
        if file_season is None:
            file_season = _parent_directory_season(name)
        return file_season, episodes
    return None, set()


def _filter_members_by_episode(subs, season, episode):
    parsed = {name: _member_episode_info(name) for name in subs}
    has_markers = any(episodes for _file_season, episodes in parsed.values())
    if not has_markers and season is not None:
        target_compact = f"{season}{episode:02d}"
        compact_hits = [
            name for name in subs if target_compact in _normalize(os.path.basename(name)).split()
        ]
        if compact_hits:
            return compact_hits, True
        return subs, False
    if not has_markers:
        return subs, False
    matched = [
        name
        for name in subs
        if episode in parsed[name][1]
        and (season is None or parsed[name][0] is None or parsed[name][0] == season)
    ]
    return matched, True


def _archive_member_score(name):
    name_lower = (name or "").lower()
    decoded_name = _decode_gbk_member_name(name).lower()
    score = 0
    if any(token in name_lower for token in ("chs.eng", "chs&eng", "cht.eng", "cht&eng", "zh-en")):
        score += 2
    if any(token in decoded_name for token in ("中英", "简英", "繁英", "双语", "雙語", "简体&英文", "繁体&英文")):
        score += 4
    if any(token in decoded_name for token in ("简体", "簡體")) or any(token in name_lower for token in ("chs", ".gb.")):
        score += 2
    if any(token in decoded_name for token in ("繁体", "繁體")) or any(token in name_lower for token in ("cht", ".big5.")):
        score += 2
    return score


def _is_forced_member(name):
    stem = os.path.splitext((name or "").replace("\\", "/").rsplit("/", 1)[-1])[0]
    return "forced" in _normalize(stem).split()


def _pick_archive_member(members, payload):
    # Language- and episode-pin one member from host-listed archive names
    # (tri-state pin/defer/reject). Excludes .txt instruction files and forced
    # tracks, and enforces requested Chinese script variants so Simplified and
    # Traditional never cross.
    payload = payload or {}
    language = _language_code(payload.get("language"))
    requested_variant = _requested_chinese_variant(payload.get("language"))
    mixed_chinese = bool(payload.get("mixed_chinese"))

    raw_members = list(members or [])
    has_txt = any(
        not name.endswith("/")
        and not _is_hidden_member(name)
        and name.lower().endswith(".txt")
        for name in raw_members
    )
    subs = [
        name
        for name in raw_members
        if not name.endswith("/")
        and not _is_hidden_member(name)
        and _subtitle_extension(name)
    ]
    non_forced = [name for name in subs if not _is_forced_member(name)]
    has_forced = len(non_forced) < len(subs)
    subs = non_forced
    if not subs:
        return None, "reject"

    season = _coerce_int(payload.get("season"))
    episode = _coerce_int(payload.get("episode"))
    narrowed_by_episode = False
    if episode is not None:
        filtered, has_episode_markers = _filter_members_by_episode(subs, season, episode)
        if has_episode_markers:
            if not filtered:
                return None, "reject"
            narrowed_by_episode = len(filtered) < len(subs)
            subs = filtered

    if requested_variant:
        # Never substitute a known opposite Chinese variant. With an explicitly
        # labelled archive or a page advertising both Chinese variants, an
        # unlabelled member is ambiguous. Retain single-variant compatibility
        # when the archive has no explicit variant labels and mixed_chinese is False.
        chinese_labels = {name: _chinese_variant_labels(name) for name in subs}
        labelled = any(chinese_labels.values())
        if labelled or mixed_chinese:
            pool = [name for name in subs if chinese_labels[name] == {requested_variant}]
            if not pool:
                return None, "reject"
        else:
            pool = [name for name in subs if not _is_english_only_member(name)]
            if not pool:
                return None, "reject"
    elif language == "eng":
        english_tagged = {name: _member_language_for_english(name) for name in subs}
        if any(tag == "eng" for tag in english_tagged.values()):
            pool = [name for name in subs if english_tagged[name] == "eng"]
        elif any(tag == "zho" for tag in english_tagged.values()):
            return None, "reject"
        else:
            pool = list(subs)
    else:
        pool = list(subs)

    if len(pool) == 1:
        return pool[0], "pin"

    ranked = sorted(pool, key=_archive_member_score, reverse=True)
    if (
        len(pool) == len(subs)
        and not has_txt
        and not has_forced
        and not narrowed_by_episode
        and _archive_member_score(ranked[0]) == _archive_member_score(ranked[-1])
    ):
        return None, "defer"
    return ranked[0], "pin"


def _language_from_subtitle_filename(name):
    labels = _chinese_variant_labels(name)
    if labels == {"cht"}:
        return "zho-TW"
    if labels == {"chs"}:
        return "zho-CN"
    if labels:
        return None
    if _has_english_label(name):
        return "eng"
    return None


def _file_matches_episode(normalized_name, season, episode):
    # _normalize collapses separators to spaces, so compare whole tokens. The bare
    # "{season}{episode:02d}" form (S01E01 written as "101") is matched against split
    # tokens; a substring match would read the "720" in "720p" as S07E20.
    compact = normalized_name.lower()
    # SxxExx, tolerating the separator _normalize leaves between season and episode
    # (S01.E02 / S01 E02 normalize to "s01 e02"), as well as contiguous S01E02.
    if re.search(rf"(?<![a-z0-9])s0*{season}[\s._-]*e0*{episode}(?!\d)", compact):
        return True
    tokens = compact.split()
    if f"{season}x{episode:02d}" in tokens or f"{season}x{episode}" in tokens:
        return True
    return f"{season}{episode:02d}" in tokens


def _file_has_episode_marker(normalized_name):
    compact = normalized_name.lower()
    return bool(
        re.search(r"\bs\d{1,2}[\s._-]*e\d{1,3}\b", compact)
        or re.search(r"\b\d{1,2}x\d{1,3}\b", compact)
        or any(token.isdigit() and len(token) == 3 for token in compact.split())
    )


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


def _content_payload(content, subtitle_format="srt"):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially a legacy codepage that never fails to decode) only reintroduces
    # mojibake. Leave encoding unset and let the host normalize.
    content = _normalize_line_endings(content or b"")
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format or "srt",
        "empty": False,
    }


def _coerce_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    return "application/x-subrip"


def _normalize_line_endings(content):
    return content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _decode_payload_text(payload):
    return base64.b64decode(payload["content_b64"]).decode("utf-8", errors="replace")


def _sleep(config):
    try:
        delay_ms = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000)
