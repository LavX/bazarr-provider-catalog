"""Fansubs.ru provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "fansubs"
BASE_URL = "http://fansubs.ru"
HTTP_TIMEOUT_SECONDS = 15
MAX_HTTP_BYTES = 16 * 1024 * 1024
SUPPORTED_ALPHA3 = "rus"
SUPPORTED_ALPHA2 = "ru"
MAX_CANDIDATES_PER_QUERY = 8
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")


def _coerce_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def build_queries(video):
    video = video or {}
    kind = video.get("kind")
    if kind == "movie":
        title = (_coerce_text(video.get("title")) or "").strip()
        if not title:
            return []
        year = video.get("year")
        if year:
            return [f"{title} {year}", title]
        return [title]
    if kind == "episode":
        series = (_coerce_text(video.get("series")) or "").strip()
        if not series:
            return []
        return [series]
    return []


def decode_page(body):
    if not body:
        return ""
    if body.startswith(b"\xef\xbb\xbf"):
        return body[3:].decode("utf-8", errors="replace")
    return body.decode("cp1251", errors="replace")


_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _strip_tags(fragment):
    text = _TAG_RE.sub("", fragment or "")
    return _WHITESPACE_RE.sub(" ", html.unescape(text)).strip()


_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_INPUT_OPEN_RE = re.compile(r"<input\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_TD_OPEN_RE = re.compile(r"<td\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(
    r"""\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
_NAME_ATTR_RE = re.compile(
    r"""\bname\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
_VALUE_ATTR_RE = re.compile(
    r"""\bvalue\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
_CLASS_ATTR_RE = re.compile(
    r"""\bclass\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.IGNORECASE | re.ASCII)
_TD_CLOSE_RE = re.compile(r"</td>", re.IGNORECASE | re.ASCII)
_B_OPEN_RE = re.compile(r"<b>", re.IGNORECASE | re.ASCII)
_B_CLOSE_RE = re.compile(r"</b>", re.IGNORECASE | re.ASCII)
_BASE_ID_HREF_RE = re.compile(r"^base\.php\?id=(\d+)$", re.IGNORECASE)
_BASE_AU_HREF_RE = re.compile(r"^base\.php\?au=\d+$", re.IGNORECASE)
_SMALL_RE = re.compile(r"<small\b[^>]*>.*?</small>", re.IGNORECASE | re.DOTALL)


def _attr_value(attr_re, attrs):
    match = attr_re.search(attrs or "")
    if not match:
        return ""
    for group in ("dq", "sq", "bare"):
        value = match.group(group)
        if value is not None:
            return value
    return ""


def parse_search_results(body):
    text = decode_page(body)
    results = []
    seen = set()
    pos = 0
    while True:
        match = _ANCHOR_OPEN_RE.search(text, pos)
        if not match:
            break
        href = _attr_value(_HREF_ATTR_RE, match.group("attrs"))
        id_match = _BASE_ID_HREF_RE.match(href)
        if not id_match:
            pos = match.end()
            continue
        close_match = _ANCHOR_CLOSE_RE.search(text, match.end())
        if not close_match:
            break
        pos = close_match.end()
        media_id = id_match.group(1)
        if media_id in seen:
            continue
        title = _strip_tags(_SMALL_RE.sub("", text[match.end():close_match.start()]))
        if not title:
            continue
        seen.add(media_id)
        results.append(
            {
                "media_id": media_id,
                "title": title,
                "detail_url": f"{BASE_URL}/base.php?id={media_id}",
            }
        )
    return results


def _is_rate_limited(body):
    text = decode_page(body).lower()
    return (
        "repeat the search in 5 seconds" in text
        or "повторите запрос через 5 секунд" in text
    )


_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_FORM_OPEN_RE = re.compile(r"<form\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_FORM_CLOSE_RE = re.compile(r"</form>", re.IGNORECASE | re.ASCII)
_TABLE_OPEN_RE = re.compile(r"<table\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_TABLE_CLOSE_RE = re.compile(r"</table>", re.IGNORECASE | re.ASCII)
_ACTION_ATTR_RE = re.compile(
    r"""\baction\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"'<>]+))""",
    re.IGNORECASE,
)
_BOLD_RE = re.compile(r"<b>(.*?)</b>", re.IGNORECASE | re.DOTALL)


def _iter_subtitle_forms(text):
    pos = 0
    length = len(text)
    while pos < length:
        form_open = _FORM_OPEN_RE.search(text, pos)
        if not form_open:
            break
        if _attr_value(_ACTION_ATTR_RE, form_open.group("attrs")).lower() != "base.php":
            pos = form_open.end()
            continue
        form_close = _FORM_CLOSE_RE.search(text, form_open.end())
        if not form_close:
            break
        form_html = text[form_open.start():form_close.end()]
        pos = form_close.end()
        cursor = pos
        while cursor < length and text[cursor].isspace():
            cursor += 1
        table_close = _TABLE_CLOSE_RE.match(text, cursor)
        if table_close:
            cursor = table_close.end()
        while cursor < length and text[cursor].isspace():
            cursor += 1
        author_html = ""
        author_open = _TABLE_OPEN_RE.match(text, cursor)
        if author_open and _attr_value(_CLASS_ATTR_RE, author_open.group("attrs")).lower() == "row1":
            author_close = _TABLE_CLOSE_RE.search(text, author_open.end())
            if author_close:
                author_html = text[author_open.start():author_close.end()]
                pos = author_close.end()
        yield form_html, author_html


def _find_srt_input_value(form_html):
    for match in _INPUT_OPEN_RE.finditer(form_html or ""):
        attrs = match.group("attrs")
        if _attr_value(_NAME_ATTR_RE, attrs).lower() != "srt":
            continue
        value = _attr_value(_VALUE_ATTR_RE, attrs)
        if value and value.isascii() and value.isdigit():
            return value
    return None


def _find_td_bodies(form_html):
    text = form_html or ""
    bodies = []
    pos = 0
    while True:
        match = _TD_OPEN_RE.search(text, pos)
        if not match:
            break
        close_match = _TD_CLOSE_RE.search(text, match.end())
        if not close_match:
            break
        bodies.append(text[match.end():close_match.start()])
        pos = close_match.end()
    return bodies


def parse_detail_page(body, media_id):
    text = decode_page(body)
    title_match = _TITLE_RE.search(text)
    page_title = _strip_tags(title_match.group(1)) if title_match else ""
    subtitles = []

    for form_html, author_html in _iter_subtitle_forms(text):
        srt_value = _find_srt_input_value(form_html)
        if not srt_value:
            continue
        raw_cells = _find_td_bodies(form_html)
        dl_index = next(
            (idx for idx, cell in enumerate(raw_cells) if "<input" in cell.lower()),
            1 if len(raw_cells) >= 6 else 0,
        )
        if dl_index + 3 >= len(raw_cells):
            continue
        columns = [_strip_tags(item) for item in raw_cells]
        subtitle_title = columns[dl_index + 1]
        subtitle_format = (columns[dl_index + 2] or "srt").lower()
        date = columns[dl_index + 3]
        author = _parse_author(author_html)
        subtitles.append(
            {
                "subtitle_id": srt_value,
                "media_id": str(media_id),
                "media_title": page_title,
                "title": subtitle_title,
                "format": subtitle_format,
                "date": date,
                "author": author,
                "has_note": f"base.php?note={srt_value}" in form_html,
            }
        )

    return {"media_id": str(media_id), "title": page_title, "subtitles": subtitles}


def _parse_author(author_html):
    text = author_html or ""
    for match in _ANCHOR_OPEN_RE.finditer(text):
        if not _BASE_AU_HREF_RE.match(_attr_value(_HREF_ATTR_RE, match.group("attrs"))):
            continue
        idx = match.end()
        while idx < len(text) and text[idx].isspace():
            idx += 1
        b_open = _B_OPEN_RE.match(text, idx)
        if b_open:
            b_close = _B_CLOSE_RE.search(text, b_open.end())
            if b_close:
                return _strip_tags(text[b_open.end():b_close.start()])
    match = _BOLD_RE.search(text)
    if match:
        return _strip_tags(match.group(1))
    return ""


_NUMBER_RE = re.compile(r"(?<!\d)(\d{1,3})(?!\d)")
_RANGE_RE = re.compile(r"(?<!\d)(\d{1,3})\s*-\s*(\d{1,3})(?!\d)")
_SEASON_RE = re.compile(
    r"(?:season|сезон|сез\.?|s)\s*0*(\d{1,2})\b",
    re.IGNORECASE,
)


def _episode_match_kind(title, episode):
    """Return "matched", "missed", or "absent" for a subtitle title vs. episode."""
    try:
        episode = int(episode)
    except (TypeError, ValueError):
        return "absent"
    text = _coerce_text(title) or ""
    saw_marker = False
    for start, end in _RANGE_RE.findall(text):
        saw_marker = True
        if int(start) <= episode <= int(end):
            return "matched"
    for number in _NUMBER_RE.findall(text):
        saw_marker = True
        if int(number) == episode:
            return "matched"
    return "missed" if saw_marker else "absent"


def episode_range_matches(title, episode):
    return _episode_match_kind(title, episode) != "missed"


def episode_explicitly_matches(title, episode):
    return _episode_match_kind(title, episode) == "matched"


def _season_in_text(text, season):
    try:
        season = int(season)
    except (TypeError, ValueError):
        return None
    coerced = _coerce_text(text) or ""
    found = False
    for marker in _SEASON_RE.findall(coerced):
        found = True
        if int(marker) == season:
            return True
    return False if found else None


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _is_non_zip_archive(body):
    return bool(body) and body.startswith(
        (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
    )


def _is_html_body(body):
    if not body:
        return False
    head = body[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or b"<head" in head
        or b"<body" in head
    )


def extract_download(body, filename="", content_type="", episode=None, season=None):
    del content_type
    if not body or not body.strip():
        raise ValueError("fansubs download returned an empty body")

    stream = io.BytesIO(body)
    if zipfile.is_zipfile(stream) or _is_non_zip_archive(body):
        # Host-side archive extraction (Provider Hub v1.1+): hand the raw archive
        # back to the host, which extracts the member and detects the encoding.
        # A single fansubs subtitle row can be an episode pack ("ONA 1-12") whose
        # zip holds one file per episode; the old worker selected that file by its
        # episode number. The host's generic episode pick (guessit) does not align
        # with fansubs' bare-number anime naming, so when we can list the zip we pin
        # the member matching the requested episode. Otherwise (rar, a single
        # member, or no unique winner) we defer to host-side episode selection.
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_zip_member(body, season, episode)
        if member is not None:
            archive["member"] = member
        else:
            archive["episode"] = episode
        return archive

    if _is_html_body(body):
        raise ValueError("fansubs download returned an HTML/error page")

    return _content_payload(body, _format_from_filename(filename))


def _select_zip_member(body, season, episode):
    # Pin the zip member that carries the requested episode. Listing only, no
    # extraction or decoding: the host reads the named member and runs chardet.
    # Returns None for rar (not stdlib-listable), a single member (nothing to
    # disambiguate), or when no member uniquely matches the episode, so the caller
    # falls back to host-side episode selection (which fails loudly on no match).
    if _is_non_zip_archive(body) or not zipfile.is_zipfile(io.BytesIO(body)):
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and _subtitle_extension(name)
            and "__MACOSX" not in name.replace("\\", "/").split("/")
            and not name.replace("\\", "/").rsplit("/", 1)[-1].startswith(".")
        ]
    if len(members) < 2:
        return None  # a lone member: the host's episode pick already lands here
    try:
        episode_int = int(episode)
    except (TypeError, ValueError):
        return None  # no episode to disambiguate on (movie); defer to the host
    try:
        season_int = int(season)
    except (TypeError, ValueError):
        season_int = None
    matches = [
        name for name in members if _member_has_episode(name, season_int, episode_int)
    ]
    if len(matches) != 1:
        # Zero matches: pinning a member from another episode would hard-fail the
        # host download, so defer. Several matches: cannot confidently disambiguate
        # (the fields scored here do not separate them), so defer too.
        return None
    return matches[0]


# Bare 1-3 digit episode numbers (fansubs anime members are named "Title - 08.ass",
# not SxxExx), guarded so 720/264 cannot match inside 720p/x264.
_MEMBER_NUMBER_RE = re.compile(r"(?<![a-z0-9])(\d+)(?![a-z0-9])")


def _is_ascii_alnum(ch):
    return ("a" <= ch <= "z") or ("0" <= ch <= "9")


def _iter_member_ranges(base):
    pos = 0
    length = len(base)
    while True:
        dash = base.find("-", pos)
        if dash < 0:
            break
        pos = dash + 1
        left_end = dash
        while left_end > 0 and base[left_end - 1].isspace():
            left_end -= 1
        left_start = left_end
        while left_start > 0 and base[left_start - 1].isascii() and base[left_start - 1].isdigit():
            left_start -= 1
        if left_start == left_end:
            continue
        if left_start > 0 and _is_ascii_alnum(base[left_start - 1]):
            continue
        right_start = dash + 1
        while right_start < length and base[right_start].isspace():
            right_start += 1
        right_end = right_start
        while right_end < length and base[right_end].isascii() and base[right_end].isdigit():
            right_end += 1
        if right_end == right_start:
            continue
        if right_end < length and _is_ascii_alnum(base[right_end]):
            continue
        yield base[left_start:left_end], base[right_start:right_end]


def _parse_bounded_member_int(digits):
    stripped = digits.lstrip("0") or "0"
    if len(stripped) > 3:
        return None
    return int(stripped)


def _member_has_episode(name, season, episode):
    # Match the requested episode in a member basename. Anime members usually carry
    # only a bare episode number, but tolerate SxxExx/NxNN packs that also encode the
    # season. A separator between the season and episode part is optional, and the
    # (?!\d) guard keeps "e02" from matching "e020" and "720" from matching "720p".
    base = name.rsplit("/", 1)[-1].lower()
    if season is not None:
        if re.search(rf"s0*{season}[\s._-]*e0*{episode}(?!\d)", base):
            return True
        if re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", base):
            return True
        # Contiguous whole-token "{season}{episode:02d}" form, e.g. "108" for S01E08.
        if re.search(rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])", base):
            return True
    # A member that carries an SxxExx marker for a DIFFERENT season must not be
    # matched on its bare episode number alone (S02E08 is not the S01E08 we want).
    if season is not None and _member_has_other_season_episode(base, season, episode):
        return False
    for start, end in _iter_member_ranges(base):
        start_num = _parse_bounded_member_int(start)
        end_num = _parse_bounded_member_int(end)
        if start_num is not None and end_num is not None and start_num <= episode <= end_num:
            return True
    for number in _MEMBER_NUMBER_RE.findall(base):
        parsed = _parse_bounded_member_int(number)
        if parsed is not None and parsed == episode:
            return True
    return False


_MEMBER_SXXEXX_RE = re.compile(r"s0*(\d{1,2})[\s._-]*e0*(\d{1,3})(?!\d)", re.IGNORECASE)


def _member_has_other_season_episode(base, season, episode):
    # True when the member encodes this episode under a season that is NOT the one
    # requested (so the bare-number fallback must not claim it).
    for found_season, found_episode in _MEMBER_SXXEXX_RE.findall(base):
        if int(found_episode) == episode and int(found_season) != season:
            return True
    return False


def _format_from_filename(filename):
    extension = _subtitle_extension(filename or "")
    return extension or "srt"


def _content_payload(content, subtitle_format):
    # Leave encoding unset; the host normalizes via chardet (Subtitle.normalize()).
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


def _content_type(subtitle_format):
    return {
        "srt": "application/x-subrip",
        "ass": "text/x-ssa",
        "ssa": "text/x-ssa",
        "vtt": "text/vtt",
        "sub": "text/plain",
    }.get(subtitle_format, "text/plain")


def _requested_russian_language(languages):
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        alpha3 = (language.get("alpha3") or "").lower()
        alpha2 = (language.get("alpha2") or "").lower()
        if alpha3 == SUPPORTED_ALPHA3 or alpha2 == SUPPORTED_ALPHA2:
            return {
                "alpha3": SUPPORTED_ALPHA3,
                "alpha2": SUPPORTED_ALPHA2,
                "hi": False,
                "forced": False,
            }
    return None


def derive_matches(video, media_title, subtitle_title):
    video = video or {}
    media_norm = _normalize(media_title)
    matches = []
    if video.get("kind") == "movie":
        title = _normalize(video.get("title"))
        if title and title in media_norm:
            matches.append("title")
        year = video.get("year")
        if year and str(year) in media_norm:
            matches.append("year")
    elif video.get("kind") == "episode":
        series = _normalize(video.get("series"))
        if series and series in media_norm:
            matches.append("series")
        season = video.get("season")
        if season is not None:
            for source in (subtitle_title, media_title):
                if _season_in_text(source, season) is True:
                    matches.append("season")
                    break
        if episode_explicitly_matches(subtitle_title, video.get("episode")):
            matches.append("episode")
        year = video.get("year")
        if year and str(year) in media_norm:
            matches.append("year")
    return matches


def compute_score(matches):
    if "episode" in matches and "year" in matches:
        return 100
    if "episode" in matches:
        return 95
    if "title" in matches and "year" in matches:
        return 100
    if "title" in matches or "series" in matches:
        return 90
    return 60


def _normalize(text):
    return re.sub(r"[\W_]+", " ", (_coerce_text(text) or "").lower()).strip()


RATE_LIMIT_RETRY_DELAY_SECONDS = 2.0
RATE_LIMIT_MAX_DELAY_SECONDS = 5.0


def _rate_limit_delay_seconds(headers):
    normalized = _headers_to_dict(headers)
    raw = normalized.get("retry-after")
    if raw is not None:
        try:
            seconds = float(str(raw).strip())
            if seconds >= 0:
                return min(seconds, RATE_LIMIT_MAX_DELAY_SECONDS)
        except (TypeError, ValueError):
            pass
    return RATE_LIMIT_RETRY_DELAY_SECONDS


def _sleep(config):
    delay_ms = (config or {}).get("request_delay_ms", 0) or 0
    if delay_ms > 0:
        time.sleep(min(int(delay_ms), 5000) / 1000.0)


def _headers_to_dict(headers):
    return {str(key).lower(): str(value) for key, value in dict(headers or {}).items()}


def _filename_from_headers(headers):
    disposition = (headers or {}).get("content-disposition", "")
    match = re.search(r'filename\*?=(?:[^\'";]+\'\')?"?([^";]+)"?', disposition)
    if not match:
        return ""
    return urllib.parse.unquote(match.group(1)).strip()


def _require_fansubs_url(url):
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in {"fansubs.ru", "www.fansubs.ru"} or parsed.port not in (None, 80, 443) or parsed.username or parsed.password:
        raise ValueError("fansubs URL must target fansubs.ru")
    return str(url)


class _FansubsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_url = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _require_fansubs_url(next_url)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, next_url)


class FansubsProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(_FansubsRedirectHandler())

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_HTTP_BYTES):
        url = _require_fansubs_url(url)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self._user_agent,
                "Accept-Language": "ru,en;q=0.8",
            },
        )
        with self._opener.open(request, timeout=timeout) as response:
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("fansubs response exceeded size limit")
        return data

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_HTTP_BYTES):
        url = _require_fansubs_url(url)
        encoded = urllib.parse.urlencode(
            data, encoding="cp1251", errors="replace"
        ).encode("ascii")
        request = urllib.request.Request(
            url,
            data=encoded,
            headers={
                "User-Agent": self._user_agent,
                "Accept-Language": "ru,en;q=0.8",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            headers = _headers_to_dict(response.headers)
        if len(body) > max_bytes:
            raise ValueError("fansubs response exceeded size limit")
        return body, headers

    def search(self, video, languages, config):
        config = dict(config or {})
        language = _requested_russian_language(languages)
        if language is None:
            return []
        queries = build_queries(video)
        if not queries:
            return []

        results = []
        seen_media = set()
        for query in queries:
            _sleep(config)
            body, headers = self._http_post(
                f"{BASE_URL}/search.php",
                {"query": query},
            )
            if _is_rate_limited(body):
                time.sleep(_rate_limit_delay_seconds(headers))
                body, _headers = self._http_post(
                    f"{BASE_URL}/search.php",
                    {"query": query},
                )
            fresh_media = []
            for media in parse_search_results(body):
                if media["media_id"] in seen_media:
                    continue
                seen_media.add(media["media_id"])
                fresh_media.append(media)
                if len(fresh_media) >= MAX_CANDIDATES_PER_QUERY:
                    break
            for media in fresh_media:
                _sleep(config)
                try:
                    detail_body = self._http_get(media["detail_url"])
                except urllib.error.HTTPError as error:
                    error.close()
                    continue
                except Exception:
                    continue
                details = parse_detail_page(detail_body, media["media_id"])
                for subtitle in details["subtitles"]:
                    if not self._subtitle_matches_video(subtitle, video):
                        continue
                    matches = derive_matches(video, details["title"], subtitle["title"])
                    score = compute_score(matches)
                    results.append(
                        {
                            "provider": PROVIDER_ID,
                            "id": f"fansubs-{subtitle['subtitle_id']}",
                            "language": language,
                            "release_info": _release_info(details["title"], subtitle),
                            "filename": (
                                f"fansubs.{subtitle['subtitle_id']}."
                                f"{subtitle['format']}"
                            ),
                            "matches": matches,
                            "score": score,
                            "score_without_hash": score,
                            "score_out_of": 100,
                            "hash_verifiable": False,
                            "hearing_impaired_verifiable": False,
                            "hearing_impaired": language["hi"],
                            "page_link": media["detail_url"],
                            "display": {
                                "source": "fansubs.ru",
                                "title": details["title"],
                                "subtitle": subtitle["title"],
                                "author": subtitle["author"],
                            },
                            "provider_payload": {
                                "provider": PROVIDER_ID,
                                "schema": 1,
                                "subtitle_id": subtitle["subtitle_id"],
                                "format": subtitle["format"],
                                "media_id": subtitle["media_id"],
                                "season": (video or {}).get("season"),
                                "episode": (video or {}).get("episode"),
                                "video": _video_payload(video),
                            },
                        }
                    )
            if results:
                break
        return sorted(results, key=lambda item: item.get("score", 0), reverse=True)

    def _subtitle_matches_video(self, subtitle, video):
        video = video or {}
        if video.get("kind") != "episode":
            return True
        if not episode_range_matches(subtitle["title"], video.get("episode")):
            return False
        season = video.get("season")
        if season is not None:
            for source in (subtitle.get("title"), subtitle.get("media_title")):
                if _season_in_text(source, season) is False:
                    return False
        return True

    def download(self, provider_payload, language, config):
        del language, config
        payload = provider_payload or {}
        subtitle_id = str(payload.get("subtitle_id") or "").strip()
        if not subtitle_id:
            raise ValueError("fansubs download requires subtitle_id")
        body, headers = self._http_post(
            f"{BASE_URL}/base.php",
            {"srt": subtitle_id, "x": "0", "y": "0"},
        )
        filename = _filename_from_headers(headers) or (
            f"fansubs.{subtitle_id}.{payload.get('format') or 'srt'}"
        )
        episode = payload.get("episode")
        if episode is None:
            episode = (payload.get("video") or {}).get("episode")
        season = payload.get("season")
        if season is None:
            season = (payload.get("video") or {}).get("season")
        return extract_download(
            body,
            filename=filename,
            content_type=headers.get("content-type", ""),
            episode=episode,
            season=season,
        )


def _release_info(media_title, subtitle):
    parts = [media_title, subtitle.get("title"), subtitle.get("author")]
    return " ".join(part for part in parts if part)


def _video_payload(video):
    video = video or {}
    return {
        "kind": video.get("kind"),
        "title": video.get("title"),
        "series": video.get("series"),
        "year": video.get("year"),
        "season": video.get("season"),
        "episode": video.get("episode"),
    }
