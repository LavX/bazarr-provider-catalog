"""Subtitles4Free.net provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "subtitles4free"
BASE_URL = "https://subtitles4free.net"
HOME_URL = f"{BASE_URL}/"
HTTP_TIMEOUT_SECONDS = 15
TRANSIENT_HTTP_STATUSES = frozenset({500, 502, 503, 504})
RETRY_DELAY_SECONDS = 1
MAX_PAGES = 2
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
SUPPORTED_FORMATS = frozenset({"srt", "ass", "ssa", "sub", "vtt"})
ARCHIVE_SIGNATURES = (b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")
PASSTHROUGH_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

logger = logging.getLogger(__name__)

# Maps (alpha3, country_alpha2) to (site_code, alpha2) verified directly against
# subtitles4free.net language bars and search dropdowns. Non-language and
# bilingual buckets ("und", "ze", "sp") are omitted.
LANGUAGE_SPECS = {
    ("abk", None): ("ab", "ab"),
    ("ara", None): ("ara", "ar"),
    ("asm", None): ("as", "as"),
    ("bel", None): ("be", "be"),
    ("ben", None): ("bn", "bn"),
    ("bos", None): ("bos", "bs"),
    ("bul", None): ("bul", "bg"),
    ("cat", None): ("cat", "ca"),
    ("ces", None): ("cze", "cs"),
    ("cym", None): ("cy", "cy"),
    ("dan", None): ("dan", "da"),
    ("deu", None): ("deu", "de"),
    ("ell", None): ("grc", "el"),
    ("eng", None): ("eng", "en"),
    ("epo", None): ("esp", "eo"),
    ("est", None): ("est", "et"),
    ("eus", None): ("eu", "eu"),
    ("fas", None): ("fsi", "fa"),
    ("fin", None): ("fin", "fi"),
    ("fra", None): ("fra", "fr"),
    ("gla", None): ("gd", "gd"),
    ("gle", None): ("ga", "ga"),
    ("glg", None): ("glg", "gl"),
    ("heb", None): ("isr", "he"),
    ("hin", None): ("hin", "hi"),
    ("hrv", None): ("hrv", "hr"),
    ("hun", None): ("hun", "hu"),
    ("hye", None): ("arm", "hy"),
    ("ind", None): ("ind", "id"),
    ("isl", None): ("isl", "is"),
    ("ita", None): ("ita", "it"),
    ("jpn", None): ("jpn", "ja"),
    ("kal", None): ("kl", "kl"),
    ("kan", None): ("kn", "kn"),
    ("kat", None): ("geo", "ka"),
    ("kaz", None): ("kaz", "kk"),
    ("khm", None): ("km", "km"),
    ("kor", None): ("kor", "ko"),
    ("kur", None): ("ku", "ku"),
    ("lav", None): ("lva", "lv"),
    ("lit", None): ("lit", "lt"),
    ("ltz", None): ("ltz", "lb"),
    ("mal", None): ("ml", "ml"),
    ("mkd", None): ("mkd", "mk"),
    ("mon", None): ("mn", "mn"),
    ("msa", None): ("may", "ms"),
    ("mya", None): ("my", "my"),
    ("nld", None): ("nld", "nl"),
    ("nor", None): ("nor", "no"),
    ("oci", None): ("occ", "oc"),
    ("pol", None): ("pol", "pl"),
    ("por", None): ("por", "pt"),
    ("por", "BR"): ("bra", "pt"),
    ("ron", None): ("rum", "ro"),
    ("rus", None): ("rus", "ru"),
    ("sin", None): ("si", "si"),
    ("slk", None): ("slk", "sk"),
    ("slv", None): ("slv", "sl"),
    ("snd", None): ("sd", "sd"),
    ("som", None): ("so", "so"),
    ("spa", None): ("spa", "es"),
    ("spa", "MX"): ("ea", "es"),
    ("sqi", None): ("alb", "sq"),
    ("srp", None): ("zaf", "sr"),
    ("sun", None): ("su", "su"),
    ("swe", None): ("swe", "sv"),
    ("tam", None): ("ta", "ta"),
    ("tat", None): ("tt", "tt"),
    ("tel", None): ("te", "te"),
    ("tgl", None): ("tl", "tl"),
    ("tha", None): ("tha", "th"),
    ("tur", None): ("tur", "tr"),
    ("ukr", None): ("ukr", "uk"),
    ("urd", None): ("urd", "ur"),
    ("vie", None): ("vtn", "vi"),
    ("zho", None): ("chi", "zh"),
    ("zho", "TW"): ("zt", "zh"),
}

ALPHA2_TO_ALPHA3 = {alpha2: alpha3 for (alpha3, country), (_site_code, alpha2) in LANGUAGE_SPECS.items() if country is None}

_TABLE_OPEN_RE = re.compile(r"<table\b(?P<attrs>[^<>]*)>", re.I)
_TABLE_CLOSE_RE = re.compile(r"</table>", re.I | re.ASCII)
_TR_OPEN_RE = re.compile(r"<tr\b(?P<attrs>[^<>]*)>", re.I)
_TR_CLOSE_RE = re.compile(r"</tr>", re.I | re.ASCII)
_TD_OPEN_RE = re.compile(r"<td\b(?P<attrs>[^<>]*)>", re.I)
_TD_CLOSE_RE = re.compile(r"</td>", re.I | re.ASCII)
_OL_OPEN_RE = re.compile(r"<ol\b(?P<attrs>[^<>]*)>", re.I)
_OL_CLOSE_RE = re.compile(r"</ol>", re.I | re.ASCII)
_LI_OPEN_RE = re.compile(r"<li\b(?P<attrs>[^<>]*)>", re.I)
_LI_CLOSE_RE = re.compile(r"</li>", re.I | re.ASCII)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_LINK_TAG_RE = re.compile(r"<link\b(?P<attrs>[^<>]*)>", re.I)
_BOLD_OPEN_RE = re.compile(r"<b\b(?P<attrs>[^<>]*)>", re.I)
_BOLD_CLOSE_RE = re.compile(r"</b>", re.I | re.ASCII)
_SMALL_OPEN_RE = re.compile(r"<small\b(?P<attrs>[^<>]*)>", re.I)
_SMALL_CLOSE_RE = re.compile(r"</small>", re.I | re.ASCII)
_SPAN_OPEN_RE = re.compile(r"<span\b(?P<attrs>[^<>]*)>", re.I)
_SPAN_CLOSE_RE = re.compile(r"</span>", re.I | re.ASCII)
_ATTR_RE = re.compile(
    r"(?<![-A-Za-z0-9_:.])([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^'\"\s>]+))"
)
_HOST_CHARS_RE = re.compile(r"^[a-z0-9.-]+$")
_SUBTITLE_ID_RE = re.compile(r"-s(\d+)(?:-[0-9a-f]+)?-subtitles\.htm$", re.I | re.ASCII)
_EPISODE_CODE_RE = re.compile(r"^\s*S(\d{1,3})E(\d{1,3})\s*$", re.I | re.ASCII)
_DOWNLOAD_PATH_RE = re.compile(r"^/download/(\d+)(?:-[0-9a-f]+)?/?$", re.I | re.ASCII)
_CONTENT_DISPOSITION_FILENAME_RE = re.compile(r'filename="?([^";\r\n]+)"?', re.I)
_YEAR_PREFIX_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_WS_RE = re.compile(r"\s+")


def _parse_listing_path(url):
    path = urllib.parse.urlsplit(str(url or "")).path
    lowered = path.lower()
    if not lowered.startswith("/search-subtitles-") or not lowered.endswith(".htm"):
        return None
    parts = path[:-4].rsplit("-", 4)
    if len(parts) != 5:
        return None
    _prefix, imdb_num, lang_code, _mode, page_num = parts
    if not (imdb_num.isascii() and imdb_num.isdigit()):
        return None
    if not (lang_code.isascii() and lang_code.isalpha() and 2 <= len(lang_code) <= 4):
        return None
    if not (page_num.isascii() and page_num.isdigit()):
        return None
    stripped_num = str(int(imdb_num))
    if stripped_num == "0":
        return None
    return stripped_num, lang_code.lower(), int(page_num)


def _iter_tag_blocks(text, open_re, close_re):
    source = text or ""
    pos = 0
    while True:
        match = open_re.search(source, pos)
        if not match:
            break
        close = close_re.search(source, match.end())
        if not close:
            break
        yield _attrs(match.group("attrs")), source[match.end():close.start()]
        pos = close.end()


def _first_block_text(source, open_re, close_re, required_class=None):
    for attrs, body in _iter_tag_blocks(source, open_re, close_re):
        if required_class is not None:
            classes = (attrs.get("class") or "").lower().split()
            if required_class not in classes:
                continue
        return _strip_tags(body)
    return ""


def parse_canonical_url(body):
    text = _decode(body)
    for match in _LINK_TAG_RE.finditer(text):
        attrs = _attrs(match.group("attrs"))
        if (attrs.get("rel") or "").lower() == "canonical" and attrs.get("href"):
            return _absolute_url(attrs["href"])
    return ""


def _listing_language_from_url(url):
    parsed = _parse_listing_path(url)
    return parsed[1] if parsed else ""


def parse_next_page_url(body):
    text = _decode(body)
    for match in _ANCHOR_OPEN_RE.finditer(text):
        attrs = _attrs(match.group("attrs"))
        rels = (attrs.get("rel") or "").lower().split()
        if "next" in rels and attrs.get("href"):
            return _absolute_url(attrs["href"])
    return ""


def parse_search_results(body):
    text = _decode(body)
    results = []
    seen = set()
    for table_attrs, table_body in _iter_tag_blocks(text, _TABLE_OPEN_RE, _TABLE_CLOSE_RE):
        if "tl" not in (table_attrs.get("class") or "").lower().split():
            continue
        for _tr_attrs, row_html in _iter_tag_blocks(table_body, _TR_OPEN_RE, _TR_CLOSE_RE):
            anchor = _first_anchor(row_html)
            if not anchor:
                continue
            href = anchor[0].get("href") or ""
            parsed_url = _parse_listing_path(href)
            if not parsed_url:
                continue
            imdb_num = parsed_url[0]
            if imdb_num in seen:
                continue
            title = _first_block_text(anchor[1], _BOLD_OPEN_RE, _BOLD_CLOSE_RE)
            meta = _first_block_text(anchor[1], _SMALL_OPEN_RE, _SMALL_CLOSE_RE)
            if not title:
                continue
            year_match = _YEAR_PREFIX_RE.search(meta)
            year = int(year_match.group(1)) if year_match else None
            meta_lower = meta.lower()
            kind = "episode" if "series" in meta_lower else ("movie" if "movie" in meta_lower else "")
            seen.add(imdb_num)
            results.append({
                "imdb_num": imdb_num,
                "title": title,
                "year": year,
                "kind": kind,
                "url": _absolute_url(href),
            })
    return results


def parse_series_episodes(body):
    text = _decode(body)
    episodes = {}
    for ol_attrs, ol_body in _iter_tag_blocks(text, _OL_OPEN_RE, _OL_CLOSE_RE):
        if "eps" not in (ol_attrs.get("class") or "").lower().split():
            continue
        for _li_attrs, li_body in _iter_tag_blocks(ol_body, _LI_OPEN_RE, _LI_CLOSE_RE):
            anchor = _first_anchor(li_body)
            if not anchor:
                continue
            href = anchor[0].get("href") or ""
            parsed_url = _parse_listing_path(href)
            if not parsed_url:
                continue
            code_text = _first_block_text(anchor[1], _SPAN_OPEN_RE, _SPAN_CLOSE_RE, required_class="code")
            code_match = _EPISODE_CODE_RE.match(code_text)
            if not code_match:
                continue
            season = int(code_match.group(1))
            episode = int(code_match.group(2))
            imdb_num = parsed_url[0]
            episodes[(season, episode)] = {
                "season": season,
                "episode": episode,
                "imdb_num": imdb_num,
                "url": _absolute_url(href),
            }
    return episodes


def parse_subtitle_rows(body, expected_site_lang=None, page_url=None):
    text = _decode(body)
    if expected_site_lang:
        active_lang = _listing_language_from_url(parse_canonical_url(text)) or _listing_language_from_url(page_url)
        if active_lang and active_lang != expected_site_lang.lower():
            return []
    rows = []
    for table_attrs, table_body in _iter_tag_blocks(text, _TABLE_OPEN_RE, _TABLE_CLOSE_RE):
        if "subs" not in (table_attrs.get("class") or "").lower().split():
            continue
        for _tr_attrs, row_html in _iter_tag_blocks(table_body, _TR_OPEN_RE, _TR_CLOSE_RE):
            row = _parse_subtitle_row(row_html)
            if row is not None:
                rows.append(row)
    return rows


def _parse_subtitle_row(row_html):
    rel_cell = None
    sm_cells = []
    for td_attrs, td_body in _iter_tag_blocks(row_html, _TD_OPEN_RE, _TD_CLOSE_RE):
        classes = (td_attrs.get("class") or "").lower().split()
        if "rel" in classes and rel_cell is None:
            rel_cell = td_body
        elif "sm" in classes:
            sm_cells.append(_strip_tags(td_body))
    if rel_cell is None:
        return None
    anchor = _first_anchor(rel_cell)
    if not anchor:
        return None
    href = anchor[0].get("href") or ""
    id_match = _SUBTITLE_ID_RE.search(urllib.parse.urlsplit(href).path)
    if not id_match:
        return None
    subtitle_id = id_match.group(1)
    release = _strip_tags(anchor[1])
    format_cell = sm_cells[0] if sm_cells else ""
    added = sm_cells[1] if len(sm_cells) > 1 else ""
    fmt, hi = _parse_format_cell(format_cell)
    if fmt not in SUPPORTED_FORMATS:
        return None
    return {
        "subtitle_id": subtitle_id,
        "release": release,
        "format": fmt,
        "hi": hi,
        "added": added,
        "page_url": _absolute_url(href),
    }


def _parse_format_cell(text):
    parts = [part.strip() for part in (text or "").split(",") if part.strip()]
    fmt = parts[0].lower() if parts else "srt"
    hi = any("hearing impaired" in part.lower() for part in parts[1:])
    return fmt, hi


def parse_download_url(body):
    text = _decode(body)
    for match in _ANCHOR_OPEN_RE.finditer(text):
        attrs = _attrs(match.group("attrs"))
        href = (attrs.get("href") or "").strip()
        if not href:
            continue
        path = urllib.parse.urlsplit(href).path
        if _DOWNLOAD_PATH_RE.match(path):
            return _require_subtitles4free_url(_absolute_url(href))
    raise ValueError("subtitles4free detail page did not expose a download link")


def derive_matches(video, row, matched_imdb_id=False, matched_episode=False, matched_year=False):
    video = video or {}
    row = row or {}
    release = row.get("release") or ""
    kind = video.get("kind")
    matches = []
    if kind == "episode":
        if matched_imdb_id and (video.get("series_imdb_id") or video.get("imdb_id")):
            matches.append("series_imdb_id" if video.get("series_imdb_id") else "imdb_id")
        if _title_in_text(video.get("series"), release):
            matches.append("series")
        if matched_episode and video.get("season") is not None:
            matches.append("season")
        if matched_episode and video.get("episode") is not None:
            matches.append("episode")
    else:
        if matched_imdb_id and video.get("imdb_id"):
            matches.append("imdb_id")
        if matched_year and video.get("year") is not None:
            matches.append("year")
        if _title_in_text(video.get("title"), release):
            matches.append("title")
    if _release_group_matches(video.get("release_group"), release):
        matches.append("release_group")
    if _token_in_text(video.get("resolution"), release):
        matches.append("resolution")
    if _source_matches(video.get("source"), release):
        matches.append("source")
    return matches


def extract_download(body, payload=None, content_disposition=None):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError("subtitles4free download returned an empty response")
    if _looks_like_html(body):
        raise ValueError("subtitles4free download returned HTML instead of subtitle content")
    stream = io.BytesIO(body)
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            selected = select_subtitle_file(archive.namelist(), payload)
            with archive.open(selected) as member_file:
                sample = member_file.read(2048)
        if not sample or not sample.strip():
            raise ValueError("subtitles4free archive selected an empty subtitle member")
        if _looks_like_html(sample):
            raise ValueError("subtitles4free archive member contains HTML instead of subtitle text")
        result = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "member": selected,
        }
        if payload.get("episode") is not None:
            result["episode"] = payload["episode"]
        return result
    if body.startswith(PASSTHROUGH_ARCHIVE_SIGNATURES):
        result = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        if payload.get("episode") is not None:
            result["episode"] = payload["episode"]
        return result
    if body.startswith(ARCHIVE_SIGNATURES):
        raise ValueError("subtitles4free download returned a damaged or unsupported archive")
    cd_filename = _filename_from_content_disposition(content_disposition)
    fmt = (
        _subtitle_extension(cd_filename)
        or _subtitle_extension(payload.get("filename"))
        or (payload.get("format") if payload.get("format") in SUPPORTED_FORMATS else None)
        or "srt"
    )
    return _content_payload(body, fmt)


def _is_forced_subtitle_name(name):
    stem = os.path.splitext((name or "").replace("\\", "/").rsplit("/", 1)[-1])[0]
    return "forced" in re.split(r"[^a-z0-9]+", stem.lower())


def select_subtitle_file(names, payload=None):
    payload = payload or {}
    release = payload.get("release") or ""
    supported = [name for name in names if _is_supported_subtitle_name(name)]
    if not supported:
        raise ValueError("subtitles4free archive contains no supported subtitle files")
    candidates = [name for name in supported if not _is_forced_subtitle_name(name)]
    if not candidates:
        raise ValueError("subtitles4free archive contains only forced subtitle files")

    season = _coerce_int(payload.get("season"))
    episode = _coerce_int(payload.get("episode"))
    if season is not None and episode is not None:
        ep_matches = [name for name in candidates if _matches_season_episode(name, season, episode)]
        if ep_matches:
            candidates = ep_matches
        elif len(candidates) == 1 and not _has_any_season_episode(candidates[0]):
            return candidates[0]
        else:
            raise ValueError(
                f"subtitles4free archive contains no subtitle matching S{season:02d}E{episode:02d}"
            )

    def score(name):
        value = 0
        if _title_in_text(_release_title(release), name):
            value += 10
        if _token_in_text(payload.get("resolution"), name):
            value += 20
        if _source_matches(payload.get("source"), name):
            value += 20
        if _release_group_matches(payload.get("release_group"), name):
            value += 20
        return value

    return max(candidates, key=score)


def _has_any_season_episode(name):
    text = (name or "").lower()
    return bool(
        re.search(r"(?<![a-z0-9])s\d{1,3}e\d{1,3}(?![a-z0-9])", text)
        or re.search(r"(?<![a-z0-9])\d{1,3}x\d{1,3}(?![a-z0-9])", text)
    )


def _matches_season_episode(name, season, episode):
    text = (name or "").lower()
    for match in re.finditer(r"(?<![a-z0-9])s(\d{1,3})e(\d{1,3})(?![a-z0-9])", text):
        if int(match.group(1)) == season and int(match.group(2)) == episode:
            return True
    for match in re.finditer(r"(?<![a-z0-9])(\d{1,3})x(\d{1,3})(?![a-z0-9])", text):
        if int(match.group(1)) == season and int(match.group(2)) == episode:
            return True
    return False


def _require_subtitles4free_url(url):
    raw = str(url or "")
    if (
        not raw
        or raw != raw.strip()
        or "\\" in raw
        or any(ord(ch) < 32 for ch in raw)
    ):
        raise ValueError("subtitles4free URL must use https://subtitles4free.net")
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise ValueError("subtitles4free URL must use https://subtitles4free.net") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not _HOST_CHARS_RE.fullmatch(host)
        or not (host == "subtitles4free.net" or host.endswith(".subtitles4free.net"))
    ):
        raise ValueError("subtitles4free URL must use https://subtitles4free.net")
    return raw


class _Subtitles4FreeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within subtitles4free.net."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _require_subtitles4free_url(resolved)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class Subtitles4FreeProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(_Subtitles4FreeRedirectHandler())

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        body, _final_url, _headers = self._http_get_with_meta(url, timeout=timeout, referer=referer)
        return body

    def _http_get_with_meta(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        url = _require_subtitles4free_url(url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers)
        try:
            return self._read(request, timeout)
        except urllib.error.HTTPError as error:
            if error.code not in TRANSIENT_HTTP_STATUSES:
                raise
            error.close()
            logger.debug("subtitles4free answered HTTP %s for %s, retrying once", error.code, url)
        time.sleep(RETRY_DELAY_SECONDS)
        return self._read(urllib.request.Request(url, headers=headers), timeout)

    def _read(self, request, timeout):
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            final_url = response.geturl() if hasattr(response, "geturl") else request.full_url
            headers = dict(response.headers.items()) if hasattr(response, "headers") and response.headers else {}
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("subtitles4free response exceeded size limit")
        return body, final_url, headers

    def _search_imdb_num(self, title, kind, year, config):
        query = _coerce_text(title).strip()
        if not query:
            return "", False
        _sleep(config)
        search_url = f"{BASE_URL}/search.htm?{urllib.parse.urlencode({'q': query, 'l': 'all'})}"
        try:
            body = self._http_get(search_url, referer=HOME_URL)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 404:
                return "", False
            raise
        target_title = _normalize(query)
        target_year = _coerce_int(year)
        for entry in parse_search_results(body):
            if entry["kind"] and entry["kind"] != kind:
                continue
            if _normalize(entry["title"]) != target_title:
                continue
            if target_year is not None and entry.get("year") is not None and entry["year"] != target_year:
                continue
            matched_year = target_year is not None and entry.get("year") == target_year
            return entry["imdb_num"], matched_year
        return "", False

    def _resolve_target_imdb(self, video, config):
        kind = video.get("kind")
        if kind == "movie":
            imdb_num = _imdb_numeric_id(video.get("imdb_id"))
            if imdb_num:
                return imdb_num, True, False, False
            imdb_num, matched_year = self._search_imdb_num(
                video.get("title"),
                "movie",
                video.get("year"),
                config,
            )
            return imdb_num, False, False, matched_year

        if kind == "episode":
            season = _coerce_int(video.get("season"))
            episode = _coerce_int(video.get("episode"))
            if season is None or episode is None:
                return "", False, False, False

            series_imdb_num = _imdb_numeric_id(video.get("series_imdb_id"))
            ep_imdb_num = _imdb_numeric_id(video.get("episode_imdb_id"))
            raw_imdb_num = _imdb_numeric_id(video.get("imdb_id"))
            if not ep_imdb_num and raw_imdb_num and raw_imdb_num != series_imdb_num:
                ep_imdb_num = raw_imdb_num

            if ep_imdb_num:
                # If raw imdb_id was supplied without series_imdb_id, it might be
                # either the episode IMDb ID or the parent series IMDb ID.
                if video.get("episode_imdb_id") or series_imdb_num:
                    return ep_imdb_num, True, True, False
                _sleep(config)
                probe_url = f"{BASE_URL}/search-subtitles-x-0-{ep_imdb_num}-all-all-1.htm"
                try:
                    probe_body = self._http_get(probe_url, referer=HOME_URL)
                except urllib.error.HTTPError as error:
                    error.close()
                    if error.code == 404:
                        return "", False, False, False
                    raise
                episodes = parse_series_episodes(probe_body)
                if episodes:
                    ep_entry = episodes.get((season, episode))
                    if not ep_entry:
                        return "", False, False, False
                    return ep_entry["imdb_num"], True, True, False
                return ep_imdb_num, True, True, False

            matched_imdb = bool(series_imdb_num)
            if not series_imdb_num:
                series_imdb_num, _matched_year = self._search_imdb_num(
                    video.get("series"),
                    "episode",
                    video.get("year"),
                    config,
                )
            if not series_imdb_num:
                return "", False, False, False

            _sleep(config)
            series_url = f"{BASE_URL}/search-subtitles-x-0-{series_imdb_num}-all-all-1.htm"
            try:
                series_body = self._http_get(series_url, referer=HOME_URL)
            except urllib.error.HTTPError as error:
                error.close()
                if error.code == 404:
                    return "", False, False, False
                raise
            episodes = parse_series_episodes(series_body)
            ep_entry = episodes.get((season, episode))
            if not ep_entry:
                return "", False, False, False
            return ep_entry["imdb_num"], matched_imdb, True, False

        return "", False, False, False

    def _fetch_language_rows(self, imdb_num, site_lang, config):
        rows = []
        seen_ids = set()
        next_url = f"{BASE_URL}/search-subtitles-x-0-{imdb_num}-{site_lang}-all-1.htm"
        referer = HOME_URL
        for _page in range(MAX_PAGES):
            if not next_url:
                break
            _sleep(config)
            try:
                body, final_url, _headers = self._http_get_with_meta(next_url, referer=referer)
            except urllib.error.HTTPError as error:
                error.close()
                if error.code == 404:
                    break
                raise
            page_rows = parse_subtitle_rows(body, expected_site_lang=site_lang, page_url=final_url)
            if not page_rows:
                break
            for row in page_rows:
                if row["subtitle_id"] in seen_ids:
                    continue
                seen_ids.add(row["subtitle_id"])
                rows.append(row)
            referer = final_url
            candidate_next = parse_next_page_url(body)
            next_url = candidate_next if candidate_next and candidate_next != final_url else ""
        return rows

    def search(self, video, languages, config):
        config = dict(config or {})
        video = video or {}
        if video.get("kind") not in ("movie", "episode"):
            return []
        requested = _requested_languages(languages)
        if not requested:
            return []
        target_imdb_num, matched_imdb, matched_episode, matched_year = self._resolve_target_imdb(video, config)
        if not target_imdb_num:
            return []

        by_site_lang = {}
        for language in requested:
            by_site_lang.setdefault(language["site_code"], []).append(language)

        results = []
        seen = set()
        for site_lang, lang_requests in by_site_lang.items():
            rows = self._fetch_language_rows(target_imdb_num, site_lang, config)
            for row in rows:
                for language in lang_requests:
                    if row["hi"] != language["hi"]:
                        continue
                    key = (row["subtitle_id"], language["alpha3"], language.get("country"), language["hi"])
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append(
                        _result_from_row(
                            video,
                            row,
                            language,
                            matched_imdb_id=matched_imdb,
                            matched_episode=matched_episode,
                            matched_year=matched_year,
                        )
                    )
        return sorted(
            results,
            key=lambda item: (item["score"], item["provider_payload"].get("added") or ""),
            reverse=True,
        )

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = provider_payload or {}
        page_url = payload.get("page_url")
        if not page_url:
            raise ValueError("subtitles4free download requires page_url")
        detail_body = self._http_get(page_url, referer=HOME_URL)
        download_url = parse_download_url(detail_body)
        _sleep(config)
        body, _final_url, headers = self._http_get_with_meta(download_url, referer=page_url)
        cd = ""
        for header_name, header_value in headers.items():
            if header_name.lower() == "content-disposition":
                cd = header_value
                break
        merged = dict(payload)
        merged["download_url"] = download_url
        return extract_download(body, merged, content_disposition=cd)


def _result_from_row(video, row, language, matched_imdb_id=False, matched_episode=False, matched_year=False):
    matches = derive_matches(
        video,
        row,
        matched_imdb_id=matched_imdb_id,
        matched_episode=matched_episode,
        matched_year=matched_year,
    )
    score = _score(matches, row)
    fmt = row.get("format") or "srt"
    filename = f"subtitles4free.{row['subtitle_id']}.{language['alpha2']}.{fmt}"
    country = language.get("country")
    language_block = {
        "alpha3": language["alpha3"],
        "alpha2": language["alpha2"],
        "hi": language["hi"],
        "forced": False,
    }
    if country:
        language_block["country_alpha2"] = country
    id_suffix = f"-{country.lower()}" if country else ""
    hi_suffix = "-hi" if language["hi"] else ""
    provider_payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": row["subtitle_id"],
        "page_url": row["page_url"],
        "filename": filename,
        "format": fmt,
        "release": row["release"],
        "added": row.get("added") or "",
        "language": language["alpha3"],
        "resolution": video.get("resolution"),
        "source": video.get("source"),
        "release_group": video.get("release_group"),
    }
    if country:
        provider_payload["country_alpha2"] = country
    if video.get("kind") == "episode":
        season = _coerce_int(video.get("season"))
        episode = _coerce_int(video.get("episode"))
        if season is not None:
            provider_payload["season"] = season
        if episode is not None:
            provider_payload["episode"] = episode
    return {
        "provider": PROVIDER_ID,
        "id": f"subtitles4free-{row['subtitle_id']}-{language['alpha3']}{id_suffix}{hi_suffix}",
        "language": language_block,
        "release_info": row["release"],
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": row["hi"],
        "page_link": row["page_url"],
        "display": {
            "source": "subtitles4free.net",
            "release": row["release"],
            "format": fmt.upper(),
            "added": row.get("added") or "",
        },
        "provider_payload": provider_payload,
    }


def _score(matches, row):
    weights = {
        "imdb_id": 25,
        "series_imdb_id": 20,
        "title": 25,
        "series": 20,
        "season": 10,
        "episode": 15,
        "year": 10,
        "release_group": 15,
        "resolution": 10,
        "source": 10,
    }
    bonus = 5 if (row.get("format") or "").lower() == "srt" else 0
    return max(0, min(100, bonus + sum(weights[name] for name in matches if name in weights)))


def _requested_languages(languages):
    rows = []
    seen = set()
    for item in languages or []:
        alpha3 = _alpha3_for_language(item)
        country = _country_for_language(item)
        hi = bool(item.get("hi", False)) if isinstance(item, dict) else False
        forced = bool(item.get("forced", False)) if isinstance(item, dict) else False
        # subtitles4free.net has no forced flag, so skip forced-only requests.
        if forced:
            continue
        spec = LANGUAGE_SPECS.get((alpha3, country))
        if spec is None and country is not None:
            continue
        if spec is None:
            continue
        site_code, alpha2 = spec
        key = (alpha3, country, hi)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "alpha3": alpha3,
            "alpha2": alpha2,
            "country": country,
            "site_code": site_code,
            "hi": hi,
        })
    return rows


def _country_for_language(language):
    if not isinstance(language, dict):
        return None
    value = language.get("country_alpha2") or language.get("country")
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return None


def _alpha3_for_language(language):
    if isinstance(language, dict):
        value = language.get("alpha3") or ALPHA2_TO_ALPHA3.get(language.get("alpha2"))
    else:
        value = str(language or "")
    return (value or "").lower()


def _first_anchor(fragment):
    source = fragment or ""
    match = _ANCHOR_OPEN_RE.search(source)
    if not match:
        return None
    close = _ANCHOR_CLOSE_RE.search(source, match.end())
    if not close:
        return None
    return _attrs(match.group("attrs")), source[match.end():close.start()]


def _filename_from_content_disposition(header_value):
    match = _CONTENT_DISPOSITION_FILENAME_RE.search(header_value or "")
    return match.group(1).strip() if match else ""


def _release_title(release):
    normalized = _normalize(release)
    tokens = []
    for token in normalized.split():
        if re.fullmatch(r"\d{4}|\d+p|web|webrip|webdl|hmax|bluray|brrip|hdrip|hdtv|s\d+e\d+", token):
            break
        tokens.append(token)
    return " ".join(tokens)


def _title_in_text(title, text):
    title_tokens = _normalize(title).split()
    text_tokens = set(_normalize(text).split())
    return bool(title_tokens and all(token in text_tokens for token in title_tokens))


def _release_group_matches(release_group, text):
    group_tokens = _normalize(release_group).split()
    text_tokens = _normalize(text).split()
    if not group_tokens or not text_tokens:
        return False
    span = len(group_tokens)
    for start in range(len(text_tokens) - span + 1):
        if text_tokens[start:start + span] == group_tokens:
            return True
    return False


def _source_matches(source, text):
    source = _normalize(source)
    normalized = _normalize(text)
    if not source:
        return False
    if source in ("web", "webdl", "web dl", "web-dl"):
        return re.search(r"\bweb", normalized) is not None
    if source in ("bluray", "blu ray", "bdrip", "brrip"):
        return any(token in normalized for token in ("bluray", "blu ray", "bdrip", "brrip", "bd rip"))
    return source in normalized


def _token_in_text(token, text):
    token = _coerce_text(token)
    return bool(token and token.lower() in (text or "").lower())


def _content_payload(content, fmt, empty=False):
    content = content or b""
    fmt = fmt or "srt"
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": bool(empty),
    }


def _content_type(fmt):
    if fmt == "srt":
        return "application/x-subrip"
    if fmt == "vtt":
        return "text/vtt"
    if fmt in ("ass", "ssa"):
        return "text/x-ssa"
    return "application/octet-stream"


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _is_supported_subtitle_name(name):
    base = os.path.basename(name or "")
    return bool(base and not base.startswith(".") and _subtitle_extension(base))


def _looks_like_html(body):
    sample = (body or b"")[:1024].lstrip().lower()
    return sample.startswith(b"<!doctype html") or b"<html" in sample or b"<body" in sample


def _attrs(fragment):
    return {
        match.group(1).lower(): html.unescape(next(group for group in match.groups()[1:] if group is not None))
        for match in _ATTR_RE.finditer(fragment or "")
    }


def _absolute_url(url):
    return urllib.parse.urljoin(HOME_URL, html.unescape(url or ""))


def _imdb_numeric_id(value):
    value = _coerce_text(value)
    match = re.search(r"(?:tt)?(\d+)", value, re.I)
    if not match:
        return ""
    return match.group(1).lstrip("0")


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
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _sleep(config):
    try:
        delay_ms = int((config or {}).get("request_delay_ms", 0))
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms > 0:
        time.sleep(delay_ms / 1000)


def _decode(value):
    if not value:
        return ""
    if isinstance(value, str):
        return value
    return value.decode("utf-8", errors="replace")


def _strip_tags(fragment):
    text = _BR_RE.sub(" ", fragment or "")
    text = _TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", html.unescape(text)).strip()


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _normalize(value):
    text = _coerce_text(value).lower()
    text = re.sub(r"[\W_]+", " ", text, flags=re.UNICODE)
    return _WS_RE.sub(" ", text).strip()
