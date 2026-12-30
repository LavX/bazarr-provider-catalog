"""IndexSubtitle.cc provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import json
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROVIDER_ID = "indexsubtitle"
BASE_URL = "https://indexsubtitle.cc"
HOME_URL = f"{BASE_URL}/"
SEARCH_URL = f"{BASE_URL}/search"
INFO_URL = f"{BASE_URL}/subtitlesInfo"
HTTP_TIMEOUT_SECONDS = 15
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_TITLE_PAGES = 3
MAX_RESULTS_PER_LANGUAGE = 25
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
ARCHIVE_SIGNATURES = (b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")
PASSTHROUGH_ARCHIVE_SIGNATURES = (
    b"Rar!\x1a\x07\x00",
    b"Rar!\x1a\x07\x01\x00",
    b"7z\xbc\xaf\x27\x1c",
)

logger = logging.getLogger(__name__)

# Maps IndexSubtitle language slugs to (alpha3, alpha2, country_alpha2).
# Regional variants stay distinct: Brazilian Portuguese (BR), Latin American
# Spanish (MX), and Traditional Chinese (TW). Ambiguous labels such as
# chinese_bilingual and chinese_cantonese are intentionally omitted.
LANGUAGE_NAMES = {
    "albanian": ("sqi", "sq", None),
    "arabic": ("ara", "ar", None),
    "armenian": ("hye", "hy", None),
    "azerbaijani": ("aze", "az", None),
    "basque": ("eus", "eu", None),
    "belarusian": ("bel", "be", None),
    "bengali": ("ben", "bn", None),
    "big_5_code": ("zho", "zh", "TW"),
    "bosnian": ("bos", "bs", None),
    "brazilian_portuguese": ("por", "pt", "BR"),
    "brazillian_portuguese": ("por", "pt", "BR"),
    "bulgarian": ("bul", "bg", None),
    "burmese": ("mya", "my", None),
    "cambodian_khmer": ("khm", "km", None),
    "catalan": ("cat", "ca", None),
    "chinese": ("zho", "zh", None),
    "chinese_bg_code": ("zho", "zh", None),
    "chinese_simplified": ("zho", "zh", None),
    "chinese_traditional": ("zho", "zh", "TW"),
    "croatian": ("hrv", "hr", None),
    "czech": ("ces", "cs", None),
    "danish": ("dan", "da", None),
    "dutch": ("nld", "nl", None),
    "english": ("eng", "en", None),
    "esperanto": ("epo", "eo", None),
    "estonian": ("est", "et", None),
    "farsi": ("fas", "fa", None),
    "farsi_persian": ("fas", "fa", None),
    "filipino": ("tgl", "tl", None),
    "finnish": ("fin", "fi", None),
    "french": ("fra", "fr", None),
    "georgian": ("kat", "ka", None),
    "german": ("deu", "de", None),
    "greek": ("ell", "el", None),
    "greenlandic": ("kal", "kl", None),
    "hebrew": ("heb", "he", None),
    "hindi": ("hin", "hi", None),
    "hungarian": ("hun", "hu", None),
    "icelandic": ("isl", "is", None),
    "indonesian": ("ind", "id", None),
    "italian": ("ita", "it", None),
    "japanese": ("jpn", "ja", None),
    "kannada": ("kan", "kn", None),
    "kazakh": ("kaz", "kk", None),
    "khmer": ("khm", "km", None),
    "korean": ("kor", "ko", None),
    "kurdish": ("kur", "ku", None),
    "latvian": ("lav", "lv", None),
    "lithuanian": ("lit", "lt", None),
    "macedonian": ("mkd", "mk", None),
    "malay": ("msa", "ms", None),
    "malayalam": ("mal", "ml", None),
    "mongolian": ("mon", "mn", None),
    "nepali": ("nep", "ne", None),
    "norwegian": ("nor", "no", None),
    "pashto": ("pus", "ps", None),
    "persian": ("fas", "fa", None),
    "polish": ("pol", "pl", None),
    "portuguese": ("por", "pt", None),
    "punjabi": ("pan", "pa", None),
    "romanian": ("ron", "ro", None),
    "russian": ("rus", "ru", None),
    "serbian": ("srp", "sr", None),
    "sinhala": ("sin", "si", None),
    "slovak": ("slk", "sk", None),
    "slovenian": ("slv", "sl", None),
    "somali": ("som", "so", None),
    "spanish": ("spa", "es", None),
    "spanish_latin_america": ("spa", "es", "MX"),
    "spanish_spain": ("spa", "es", None),
    "sundanese": ("sun", "su", None),
    "swahili": ("swa", "sw", None),
    "swedish": ("swe", "sv", None),
    "tagalog": ("tgl", "tl", None),
    "tamil": ("tam", "ta", None),
    "telugu": ("tel", "te", None),
    "thai": ("tha", "th", None),
    "turkish": ("tur", "tr", None),
    "ukrainian": ("ukr", "uk", None),
    "ukranian": ("ukr", "uk", None),
    "urdu": ("urd", "ur", None),
    "vietnamese": ("vie", "vi", None),
}


def _normalize_language_key(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


NORMALIZED_LANGUAGE_NAMES = {
    _normalize_language_key(label): value
    for label, value in LANGUAGE_NAMES.items()
}
SUPPORTED_LANGUAGES = {
    alpha3: alpha2 for alpha3, alpha2, _country in LANGUAGE_NAMES.values()
}
ALPHA2_TO_ALPHA3 = {alpha2: alpha3 for alpha3, alpha2 in SUPPORTED_LANGUAGES.items()}

_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_YEAR_TAIL_RE = re.compile(r"\((?P<year>19\d{2}|20\d{2})\)$", re.ASCII)
_IMDB_URL_RE = re.compile(r"imdb\.com/title/(?P<imdb>tt\d{5,10})", re.I | re.ASCII)
_IMDB_ID_RE = re.compile(r"tt\d{5,10}", re.I | re.ASCII)
_TTL_RE = re.compile(r"\bttl\s*=\s*(?P<ttl>\d{8,14})\b", re.ASCII)
_PAGE_TITLE_RE = re.compile(r"<title>(?P<title>[^<]{1,400})</title>", re.I | re.S)
_PAGE_SEASON_RE = re.compile(r"\bseason[\s._-]{0,3}0{0,2}(?P<season>\d{1,2})\b", re.I | re.ASCII)
_PAGE_YEAR_RE = re.compile(r"\b(?P<year>19\d{2}|20\d{2})\b", re.ASCII)
_NEGATED_HI_RE = re.compile(
    r"\b(?:non|no|without|removed?)[\s._-]{0,3}(?:hi|sdh)\b|\b(?:hi|sdh)[\s._-]{0,3}removed?\b",
    re.I | re.ASCII,
)
_TITLE_HI_TOKEN_RE = re.compile(r"(?<![a-z0-9])(?:hi|sdh)(?![a-z0-9])", re.I | re.ASCII)
_COMMENT_HI_UPPER_RE = re.compile(r"(?<![A-Za-z0-9])(?:HI|SDH)(?![A-Za-z0-9])", re.ASCII)
_COMMENT_HI_PHRASE_RE = re.compile(r"\bhearing[\s._-]{1,3}impaired\b", re.I | re.ASCII)
_FORCED_TOKEN_RE = re.compile(r"(?<![a-z0-9])forced(?![a-z0-9])", re.I | re.ASCII)
_SE_RANGE_RE = re.compile(
    r"(?<![a-z0-9])s0{0,2}(?P<season>\d{1,2})[\s._-]?e0{0,2}(?P<start>\d{1,3})"
    r"(?:(?:[\s._-]{0,2}|[\s._-]to[\s._-])e0{0,2}(?P<end>\d{1,3}))?(?!\d)",
    re.I | re.ASCII,
)
_X_RANGE_RE = re.compile(
    r"(?<!\d)(?P<season>\d{1,2})x0{0,2}(?P<start>\d{1,3})"
    r"(?:-(?P<end>\d{1,3}))?(?!\d)",
    re.I | re.ASCII,
)
_SEASON_EP_RE = re.compile(
    r"\bseason[\s._-]{0,3}0{0,2}(?P<season>\d{1,2})[\s._-]{1,3}(?:episode|ep)[\s._-]{0,3}0{0,2}(?P<ep>\d{1,3})(?!\d)",
    re.I | re.ASCII,
)
_SEASON_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:s0{0,2}(?P<s1>\d{1,2})|season[\s._-]{0,3}0{0,2}(?P<s2>\d{1,2}))(?![a-z0-9])",
    re.I | re.ASCII,
)
_EP_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:e|ep|episode)[\s._-]{0,2}0{0,2}(?P<ep>\d{1,3})(?!\d)",
    re.I | re.ASCII,
)
_SUBTITLE_ID_TAIL_RE = re.compile(r"/(\d+)$", re.ASCII)
_SAFE_SUB_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\d+$", re.ASCII)
_FIRST_NON_WORD_SPACE_RE = re.compile(r"[^\w ]", re.ASCII)


def build_queries(video):
    """Build ordered search queries for IndexSubtitle's POST /search endpoint."""
    video = video or {}
    queries = []
    if video.get("kind") == "movie":
        imdb_id = _imdb_id(video.get("imdb_id"))
        if imdb_id:
            queries.append(imdb_id)
        title = _coerce_text(video.get("title")).strip()
        if title:
            queries.append(title)
            folded = _ascii_fold(title)
            if folded and folded.lower() != title.lower():
                queries.append(folded)
    elif video.get("kind") == "episode":
        series = _coerce_text(video.get("series")).strip()
        if not series or video.get("season") is None or video.get("episode") is None:
            return []
        series_imdb = _imdb_id(video.get("series_imdb_id"))
        if series_imdb:
            queries.append(series_imdb)
        queries.append(series)
        folded = _ascii_fold(series)
        if folded and folded.lower() != series.lower():
            queries.append(folded)
    return list(dict.fromkeys(q for q in queries if q))


def parse_search_results(body):
    """Parse JSON response from POST /search into normalized title entries."""
    text = _decode(body).strip()
    if not text or not text.startswith("["):
        return []
    try:
        items = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    results = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("url") or "").strip()
        raw_title = _WS_RE.sub(" ", html.unescape(str(item.get("title") or ""))).strip()
        if not raw_url or not raw_title or "/subtitles/" not in raw_url:
            continue
        abs_url = _absolute_url(raw_url)
        try:
            _require_indexsubtitle_url(abs_url)
        except ValueError:
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        title, year = _split_title_year(raw_title)
        results.append(
            {
                "title": title,
                "raw_title": raw_title,
                "year": year,
                "url": abs_url,
            }
        )
    return results


def parse_title_page(body, page_url=""):
    """Parse an IndexSubtitle title/season HTML page and its inline DataTable JSON."""
    text = _decode(body)
    page_title = ""
    title_match = _PAGE_TITLE_RE.search(text)
    if title_match:
        page_title = _WS_RE.sub(" ", html.unescape(title_match.group("title"))).strip()
    imdb_match = _IMDB_URL_RE.search(text)
    imdb_id = imdb_match.group("imdb").lower() if imdb_match else None
    ttl_match = _TTL_RE.search(text)
    ttl = ttl_match.group("ttl") if ttl_match else None
    season_match = _PAGE_SEASON_RE.search(page_title)
    page_season = int(season_match.group("season")) if season_match else None
    year_match = _PAGE_YEAR_RE.search(page_title)
    page_year = int(year_match.group("year")) if year_match else None

    raw_rows = _extract_datatable_rows(text)
    rows = []
    for entry in raw_rows:
        parsed = _parse_datatable_row(entry, page_url=page_url, ttl=ttl)
        if parsed is not None:
            rows.append(parsed)
    return {
        "page_title": page_title,
        "imdb_id": imdb_id,
        "ttl": ttl,
        "page_season": page_season,
        "page_year": page_year,
        "page_url": page_url,
        "rows": rows,
    }


def _extract_datatable_rows(text):
    """Extract the inline JSON array passed to DataTable({ data: [...] }) in O(N) time."""
    if not text:
        return []
    table_pos = text.find("$('#example').DataTable")
    if table_pos < 0:
        table_pos = text.find("DataTable(")
    if table_pos < 0:
        return []
    data_pos = text.find("data:", table_pos)
    if data_pos < 0:
        return []
    bracket_pos = text.find("[", data_pos)
    if bracket_pos < 0 or bracket_pos - data_pos > 64:
        return []
    try:
        decoder = json.JSONDecoder()
        items, _end = decoder.raw_decode(text, bracket_pos)
    except (TypeError, ValueError):
        return []
    return items if isinstance(items, list) else []


def _parse_datatable_row(entry, page_url="", ttl=None):
    if not isinstance(entry, dict):
        return None
    raw_lang = str(entry.get("language") or "").strip()
    language = NORMALIZED_LANGUAGE_NAMES.get(_normalize_language_key(raw_lang))
    if not language:
        return None
    sub_path = str(entry.get("url") or "").strip().lstrip("/")
    if not _SAFE_SUB_PATH_RE.fullmatch(sub_path):
        return None
    id_match = _SUBTITLE_ID_TAIL_RE.search(sub_path)
    if not id_match:
        return None
    subtitle_id = id_match.group(1)
    release = _WS_RE.sub(" ", html.unescape(str(entry.get("title") or ""))).strip()
    if not release:
        return None
    comment = _WS_RE.sub(" ", html.unescape(str(entry.get("comment") or ""))).strip()
    author_obj = entry.get("author")
    uploader = ""
    if isinstance(author_obj, dict):
        uploader = str(author_obj.get("name") or "").strip()
    elif isinstance(author_obj, str):
        uploader = author_obj.strip()
    return {
        "subtitle_id": subtitle_id,
        "sub_path": sub_path,
        "raw_language": raw_lang,
        "language": language[0],
        "alpha2": language[1],
        "country": language[2],
        "release": release,
        "comment": comment,
        "uploader": uploader,
        "hi": _is_hearing_impaired(release, comment),
        "forced": _is_forced_title(release),
        "page_url": page_url,
        "ttl": ttl,
    }


def parse_subtitle_info(body):
    """Parse JSON response from POST /subtitlesInfo and extract download token."""
    text = _decode(body).strip()
    if not text:
        raise ValueError("indexsubtitle subtitlesInfo returned an empty response")
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("indexsubtitle subtitlesInfo returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("indexsubtitle subtitlesInfo returned unexpected payload")
    token = str(data.get("token") or "").strip()
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", token):
        raise ValueError("indexsubtitle subtitlesInfo did not return a valid token")
    return {
        "id": str(data.get("id") or ""),
        "title": str(data.get("title") or ""),
        "comment": str(data.get("comment") or ""),
        "token": token,
    }


def build_download_url(subtitle_id, sub_path, token, ttl=None):
    """Build the verified https://indexsubtitle.cc/d/...zip download URL."""
    sid = str(subtitle_id or "").strip()
    path = str(sub_path or "").strip().lstrip("/")
    tok = str(token or "").strip()
    if not sid.isdigit():
        raise ValueError("indexsubtitle download requires a numeric subtitle_id")
    if not _SAFE_SUB_PATH_RE.fullmatch(path):
        raise ValueError("indexsubtitle download requires a valid subtitle path")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", tok):
        raise ValueError("indexsubtitle download requires a valid token")
    ttl_str = str(ttl).strip() if ttl not in (None, "") else str(int(time.time()))
    if not ttl_str.isdigit():
        ttl_str = str(int(time.time()))
    zp = _FIRST_NON_WORD_SPACE_RE.sub("", path, count=1).replace("/", "_")
    zp = zp.replace("subtitle_", "[indexsubtitle.cc]_")
    quoted_zp = urllib.parse.quote(zp, safe="[]()_.-")
    url = f"{BASE_URL}/d/{sid}/{ttl_str}/{tok}/{quoted_zp}.zip"
    return _require_indexsubtitle_url(url)


def derive_matches(video, row, page_meta=None):
    """Derive Bazarr/subliminal match keys for a candidate subtitle row."""
    video = video or {}
    row = row or {}
    page_meta = page_meta or {}
    release = row.get("release") or ""
    matches = []

    if video.get("kind") == "episode":
        video_imdb = _imdb_id(video.get("series_imdb_id"))
        page_imdb = _imdb_id(page_meta.get("imdb_id"))
        if video_imdb and page_imdb and video_imdb == page_imdb:
            matches.append("series_imdb_id")
        if _title_in_text(video.get("series"), f"{page_meta.get('page_title', '')} {release}"):
            matches.append("series")
        req_season = _safe_int(video.get("season"))
        req_episode = _safe_int(video.get("episode"))
        ep_match = _episode_match_kind(release, req_season, req_episode, page_meta.get("page_season"))
        if ep_match == "exact":
            matches.extend(["season", "episode"])
        elif ep_match == "pack":
            matches.append("season")
    else:
        video_imdb = _imdb_id(video.get("imdb_id"))
        page_imdb = _imdb_id(page_meta.get("imdb_id"))
        if video_imdb and page_imdb and video_imdb == page_imdb:
            matches.append("imdb_id")
        if _title_in_text(video.get("title"), f"{page_meta.get('page_title', '')} {release}"):
            matches.append("title")
        video_year = _safe_int(video.get("year"))
        candidate_year = _safe_int(page_meta.get("page_year")) or _year_in_text(release)
        if video_year is not None and candidate_year is not None and video_year == candidate_year:
            matches.append("year")

    if _release_group_matches(video.get("release_group"), release):
        matches.append("release_group")
    if _token_in_text(video.get("resolution"), release):
        matches.append("resolution")
    if _source_matches(video.get("source"), release):
        matches.append("source")
    if _video_codec_matches(video.get("video_codec"), release):
        matches.append("video_codec")
    return matches


def extract_download(body, payload=None):
    """Validate downloaded bytes and return host-side archive or content payload."""
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError("indexsubtitle download returned an empty body")
    if _looks_like_html(body):
        raise ValueError("indexsubtitle download returned HTML instead of a subtitle archive")
    stream = io.BytesIO(body)
    if zipfile.is_zipfile(stream):
        # Host-side extraction (Provider Hub v1.1+): list the archive with stdlib
        # zipfile to pick the matching subtitle member and reject mismatches or
        # promo-only archives, then return the raw archive bytes to the host.
        with zipfile.ZipFile(stream) as archive:
            names = [
                info.filename
                for info in archive.infolist()
                if not info.is_dir() and info.file_size > 0
            ]
        selected = select_subtitle_file(names, payload)
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "member": selected,
        }
    if body.startswith(PASSTHROUGH_ARCHIVE_SIGNATURES):
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "episode": payload.get("episode"),
        }
    if body.startswith(ARCHIVE_SIGNATURES):
        raise ValueError("indexsubtitle download returned a damaged or unsupported archive")
    subtitle_format = _subtitle_extension(payload.get("filename") or "")
    if not subtitle_format:
        raise ValueError("indexsubtitle download did not return a supported subtitle archive")
    return _content_payload(body, subtitle_format)


def select_subtitle_file(names, payload=None):
    """Select the best matching subtitle member from a ZIP namelist."""
    payload = payload or {}
    unique_names = list(dict.fromkeys(names or []))
    supported = [name for name in unique_names if _is_supported_subtitle_name(name)]
    if not supported:
        raise ValueError("indexsubtitle archive contains no supported subtitle files")

    want_forced = bool(payload.get("forced"))
    candidates = [name for name in supported if _is_forced_title(name) == want_forced]
    if not candidates:
        raise ValueError("indexsubtitle archive contains no subtitle matching forced variant")

    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if season is not None and episode is not None:
        exact = [name for name in candidates if _member_matches_episode(name, season, episode)]
        if exact:
            candidates = exact
        else:
            # Reject archives whose subtitle members clearly belong to other episodes.
            any_marked = any(_has_any_episode_marker(name) for name in candidates)
            if any_marked or len(candidates) > 1:
                raise ValueError(
                    f"indexsubtitle archive contains no subtitle matching S{season:02d}E{episode:02d}"
                )

    release = payload.get("release") or ""

    def score(index_name):
        index, name = index_name
        value = 0
        if name.lower().endswith(".srt"):
            value += 10
        if _token_in_text(payload.get("resolution"), name):
            value += 20
        if _source_matches(payload.get("source"), name):
            value += 20
        if _release_group_matches(payload.get("release_group"), name):
            value += 20
        if _title_in_text(_release_title(release), name):
            value += 10
        if _is_hearing_impaired(name, "") == bool(payload.get("hi")):
            value += 5
        return (value, -index)

    return max(enumerate(candidates), key=score)[1]


def _is_valid_hostname(host):
    if not host or host.startswith((".", "-")) or host.endswith((".", "-")) or ".." in host:
        return False
    if not all(ch.isascii() and (ch.isalnum() or ch in ".-") for ch in host):
        return False
    return all(label and not label.startswith("-") and not label.endswith("-") for label in host.split("."))


def _require_indexsubtitle_url(url):
    raw = str(url or "")
    if (
        not raw
        or raw != raw.strip()
        or "\\" in raw
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValueError("indexsubtitle URL must use https://indexsubtitle.cc")
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise ValueError("indexsubtitle URL must use https://indexsubtitle.cc") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or not _is_valid_hostname(host)
        or not (host == "indexsubtitle.cc" or host.endswith(".indexsubtitle.cc"))
    ):
        raise ValueError("indexsubtitle URL must use https://indexsubtitle.cc")
    return raw


class _IndexSubtitleRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within indexsubtitle.cc."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raw_target = str(newurl or "")
        try:
            if (
                not raw_target
                or raw_target != raw_target.strip()
                or "\\" in raw_target
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_target)
            ):
                raise ValueError("indexsubtitle redirect target contains invalid characters")
            resolved = urllib.parse.urljoin(req.full_url, raw_target)
            _require_indexsubtitle_url(resolved)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class IndexSubtitleProvider:
    def __init__(self):
        self._opener = urllib.request.build_opener(_IndexSubtitleRedirectHandler())

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, max_bytes=MAX_RESPONSE_BYTES):
        safe_url = _require_indexsubtitle_url(url)
        headers = _headers(referer=referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError("indexsubtitle response exceeded size limit")
        return body

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, referer=None, max_bytes=MAX_PAGE_BYTES):
        safe_url = _require_indexsubtitle_url(url)
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        headers = _headers(referer=referer, ajax=True)
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        request = urllib.request.Request(safe_url, data=encoded, headers=headers, method="POST")
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError("indexsubtitle POST response exceeded size limit")
        return body

    def search(self, video, languages, config):
        config = dict(config or {})
        video = dict(video or {})
        kind = video.get("kind")
        if kind not in ("movie", "episode"):
            return []
        requested = _requested_languages(languages)
        queries = build_queries(video)
        if not requested or not queries:
            return []

        results = []
        seen_pages = set()
        seen_rows = set()
        for query in queries:
            _sleep(config)
            try:
                search_body = self._http_post(SEARCH_URL, {"query": query}, referer=HOME_URL)
            except urllib.error.HTTPError as error:
                error.close()
                if error.code in (404, 429):
                    return _finalize_results(results)
                raise
            entries = _rank_search_entries(video, parse_search_results(search_body), query)
            is_imdb_query = bool(_IMDB_ID_RE.fullmatch(query or ""))
            verified_imdb_page = False
            for entry in entries[:MAX_TITLE_PAGES]:
                page_url = entry["url"]
                if page_url in seen_pages:
                    continue
                seen_pages.add(page_url)
                _sleep(config)
                try:
                    page_body = self._http_get(page_url, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES)
                except urllib.error.HTTPError as error:
                    error.close()
                    if error.code == 404:
                        continue
                    raise
                parsed_page = parse_title_page(page_body, page_url=page_url)
                if not _page_matches_video(video, parsed_page, entry):
                    continue
                if is_imdb_query and _imdb_id(parsed_page.get("imdb_id")) == query.lower():
                    verified_imdb_page = True
                for row in parsed_page["rows"]:
                    if not _row_matches_video(video, row, parsed_page):
                        continue
                    for language in requested:
                        if not _row_matches_language(row, language):
                            continue
                        key = (
                            row["subtitle_id"],
                            row["release"],
                            language["alpha3"],
                            language.get("country"),
                            language["hi"],
                        )
                        if key in seen_rows:
                            continue
                        seen_rows.add(key)
                        results.append(_result_from_row(video, row, language, parsed_page))
            if results or verified_imdb_page:
                return _finalize_results(results)
        return _finalize_results(results)

    def download(self, provider_payload, language, config):
        config = dict(config or {})
        payload = dict(provider_payload or {})
        if isinstance(language, dict):
            if "forced" in language:
                payload["forced"] = bool(language["forced"])
            if "hi" in language:
                payload["hi"] = bool(language["hi"])
        subtitle_id = str(payload.get("subtitle_id") or "").strip()
        sub_path = str(payload.get("sub_path") or "").strip().lstrip("/")
        raw_lang = str(payload.get("raw_language") or "").strip()
        page_url = payload.get("page_url") or HOME_URL
        if not subtitle_id or not sub_path or not raw_lang:
            raise ValueError("indexsubtitle download requires subtitle_id, sub_path, and raw_language")
        safe_page_url = _require_indexsubtitle_url(page_url)
        info_body = self._http_post(
            INFO_URL,
            {"id": subtitle_id, "lang": raw_lang, "url": sub_path},
            referer=safe_page_url,
        )
        info = parse_subtitle_info(info_body)
        download_url = build_download_url(
            subtitle_id=subtitle_id,
            sub_path=sub_path,
            token=info["token"],
            ttl=payload.get("ttl"),
        )
        _sleep(config)
        archive_body = self._http_get(download_url, referer=safe_page_url)
        merged = dict(payload)
        merged["download_url"] = download_url
        return extract_download(archive_body, merged)


def _result_from_row(video, row, language, page_meta):
    matches = derive_matches(video, row, page_meta)
    score = _score(video, matches)
    country = language.get("country")
    filename = f"indexsubtitle.{row['subtitle_id']}.{language['alpha2']}.zip"
    language_block = {
        "alpha3": language["alpha3"],
        "alpha2": language["alpha2"],
        "hi": bool(row["hi"]),
        "forced": False,
    }
    if country:
        language_block["country_alpha2"] = country
    id_suffix = f"-{country.lower()}" if country else ""
    hi_suffix = "-hi" if row["hi"] else ""
    release_hash = hashlib.sha1(row["release"].encode("utf-8")).hexdigest()[:8]
    provider_payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": row["subtitle_id"],
        "sub_path": row["sub_path"],
        "raw_language": row["raw_language"],
        "page_url": row["page_url"],
        "ttl": row.get("ttl"),
        "filename": filename,
        "release": row["release"],
        "language": language["alpha3"],
        "hi": bool(row["hi"]),
        "forced": False,
        "season": video.get("season") if video.get("kind") == "episode" else None,
        "episode": video.get("episode") if video.get("kind") == "episode" else None,
        "resolution": video.get("resolution"),
        "source": video.get("source"),
        "release_group": video.get("release_group"),
    }
    if country:
        provider_payload["country_alpha2"] = country
    return {
        "provider": PROVIDER_ID,
        "id": f"indexsubtitle-{row['subtitle_id']}-{release_hash}-{language['alpha3']}{id_suffix}{hi_suffix}",
        "language": language_block,
        "release_info": row["release"],
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": bool(row["hi"]),
        "page_link": row["page_url"],
        "display": {
            "source": "indexsubtitle.cc",
            "title": page_meta.get("page_title") or row["release"],
            "release": row["release"],
            "uploader": row["uploader"],
        },
        "provider_payload": provider_payload,
    }


def _score(video, matches):
    if (video or {}).get("kind") == "episode":
        weights = {
            "series_imdb_id": 20,
            "series": 20,
            "season": 15,
            "episode": 20,
            "release_group": 10,
            "source": 7,
            "resolution": 5,
            "video_codec": 3,
        }
    else:
        weights = {
            "imdb_id": 25,
            "title": 25,
            "year": 15,
            "release_group": 15,
            "source": 10,
            "resolution": 7,
            "video_codec": 3,
        }
    return max(0, min(100, sum(weights[name] for name in matches if name in weights)))


def _finalize_results(results):
    sorted_items = sorted(results, key=lambda item: (item["score"], item["release_info"]), reverse=True)
    capped = []
    counts = {}
    for item in sorted_items:
        lang = item["language"]
        lang_key = (lang["alpha3"], lang.get("country_alpha2"), bool(lang.get("hi")))
        count = counts.get(lang_key, 0)
        if count >= MAX_RESULTS_PER_LANGUAGE:
            continue
        counts[lang_key] = count + 1
        capped.append(item)
    return capped


def _rank_search_entries(video, entries, query):
    is_imdb_query = bool(_IMDB_ID_RE.fullmatch(query or ""))
    video_title = video.get("series") if video.get("kind") == "episode" else video.get("title")
    video_year = _safe_int(video.get("year"))
    ranked = []
    for entry in entries:
        entry_title = entry.get("title") or ""
        entry_year = entry.get("year")
        exact_title = _normalize(entry_title) == _normalize(video_title)
        title_hit = _title_matches(video_title, entry_title)
        if not is_imdb_query and not title_hit:
            continue
        if (
            not is_imdb_query
            and video.get("kind") == "movie"
            and video_year is not None
            and entry_year is not None
            and abs(entry_year - video_year) > 1
        ):
            continue
        rank = 0
        if is_imdb_query:
            rank += 50
        if exact_title:
            rank += 40
        elif title_hit:
            rank += 20
        if video_year is not None and entry_year == video_year:
            rank += 25
        elif video_year is not None and entry_year is not None and abs(entry_year - video_year) == 1:
            rank += 10
        ranked.append((rank, entry))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _rank, entry in ranked]


def _page_matches_video(video, parsed_page, entry):
    if not parsed_page.get("rows"):
        return False
    page_imdb = _imdb_id(parsed_page.get("imdb_id"))
    if video.get("kind") == "movie":
        video_imdb = _imdb_id(video.get("imdb_id"))
        if video_imdb and page_imdb and video_imdb != page_imdb:
            return False
        if video_imdb and page_imdb and video_imdb == page_imdb:
            return True
        video_year = _safe_int(video.get("year"))
        page_year = parsed_page.get("page_year") or entry.get("year")
        if video_year is not None and page_year is not None and abs(page_year - video_year) > 1:
            return False
        return _title_matches(video.get("title"), entry.get("title") or parsed_page.get("page_title"))
    series_imdb = _imdb_id(video.get("series_imdb_id"))
    if series_imdb and page_imdb and series_imdb != page_imdb:
        return False
    if series_imdb and page_imdb and series_imdb == page_imdb:
        return True
    return _title_matches(video.get("series"), entry.get("title") or parsed_page.get("page_title"))


def _row_matches_video(video, row, parsed_page):
    if video.get("kind") == "movie":
        return not row.get("forced")
    req_season = _safe_int(video.get("season"))
    req_episode = _safe_int(video.get("episode"))
    if req_season is None or req_episode is None:
        return False
    if row.get("forced"):
        return False
    match_kind = _episode_match_kind(
        row.get("release") or "",
        req_season,
        req_episode,
        parsed_page.get("page_season"),
    )
    return match_kind in ("exact", "pack")


def _row_matches_language(row, language):
    if row["language"] != language["alpha3"]:
        return False
    if row.get("country") != language.get("country"):
        return False
    if bool(row.get("hi")) != bool(language.get("hi")):
        return False
    if row.get("forced"):
        return False
    return True


def _requested_languages(languages):
    rows = []
    seen = set()
    for item in languages or []:
        alpha3, country = _alpha3_country_for_language(item)
        if alpha3 not in SUPPORTED_LANGUAGES:
            continue
        forced = bool(item.get("forced", False)) if isinstance(item, dict) else False
        if forced:
            # IndexSubtitle does not index forced subtitles; skip forced-only requests.
            continue
        hi = bool(item.get("hi", False)) if isinstance(item, dict) else False
        alpha2 = SUPPORTED_LANGUAGES[alpha3]
        key = (alpha3, country, hi)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "alpha3": alpha3,
                "alpha2": alpha2,
                "country": country,
                "hi": hi,
                "forced": False,
            }
        )
    return rows


def _alpha3_country_for_language(language):
    if isinstance(language, dict):
        alpha3 = (language.get("alpha3") or "").strip().lower()
        country = (language.get("country_alpha2") or language.get("country") or "").strip().upper()
        if "-" in alpha3 and not country:
            alpha3, suffix = alpha3.split("-", 1)
            country = suffix.strip().upper()
        if not alpha3:
            alpha3 = ALPHA2_TO_ALPHA3.get((language.get("alpha2") or "").strip().lower(), "")
        return alpha3, (country or None)
    value = str(language or "").strip().lower()
    country = None
    if "-" in value:
        value, suffix = value.split("-", 1)
        country = suffix.strip().upper() or None
    alpha3 = ALPHA2_TO_ALPHA3.get(value, value)
    return alpha3, country


def _is_hearing_impaired(release, comment):
    cleaned_release = _NEGATED_HI_RE.sub(" ", release or "")
    if _TITLE_HI_TOKEN_RE.search(cleaned_release):
        return True
    cleaned_comment = _NEGATED_HI_RE.sub(" ", comment or "")
    if _COMMENT_HI_PHRASE_RE.search(cleaned_comment):
        return True
    return _COMMENT_HI_UPPER_RE.search(cleaned_comment) is not None


def _is_forced_title(text):
    return _FORCED_TOKEN_RE.search(text or "") is not None


def _extract_season_episodes(text):
    """Return (explicit_seasons, explicit_pairs) parsed from a release or filename."""
    seasons = set()
    pairs = set()
    value = text or ""
    for match in _SE_RANGE_RE.finditer(value):
        season = int(match.group("season"))
        start = int(match.group("start"))
        end_raw = match.group("end")
        seasons.add(season)
        if end_raw is not None:
            end = int(end_raw)
            if start <= end and (end - start) <= 40:
                for ep in range(start, end + 1):
                    pairs.add((season, ep))
            else:
                pairs.add((season, start))
                pairs.add((season, end))
        else:
            pairs.add((season, start))
    for match in _X_RANGE_RE.finditer(value):
        season = int(match.group("season"))
        start = int(match.group("start"))
        end_raw = match.group("end")
        seasons.add(season)
        if end_raw is not None:
            end = int(end_raw)
            if start <= end and (end - start) <= 40:
                for ep in range(start, end + 1):
                    pairs.add((season, ep))
            else:
                pairs.add((season, start))
                pairs.add((season, end))
        else:
            pairs.add((season, start))
    for match in _SEASON_EP_RE.finditer(value):
        season = int(match.group("season"))
        ep = int(match.group("ep"))
        seasons.add(season)
        pairs.add((season, ep))
    for match in _SEASON_ONLY_RE.finditer(value):
        raw = match.group("s1") or match.group("s2")
        if raw is not None:
            seasons.add(int(raw))
    return seasons, pairs


def _episode_match_kind(release, req_season, req_episode, page_season=None):
    seasons, pairs = _extract_season_episodes(release)
    if pairs:
        if (req_season, req_episode) in pairs:
            return "exact"
        return "none"
    ep_matches = [int(m.group("ep")) for m in _EP_ONLY_RE.finditer(release or "")]
    if ep_matches:
        effective_season = next(iter(seasons)) if len(seasons) == 1 else page_season
        if effective_season is not None and effective_season != req_season:
            return "none"
        if req_episode in ep_matches and (effective_season == req_season or effective_season is None):
            return "exact"
        return "none"
    if seasons:
        if req_season in seasons:
            return "pack"
        return "none"
    if page_season is not None and page_season == req_season:
        lowered = (release or "").lower()
        if any(token in lowered for token in ("complete", "full", "pack", "all")):
            return "pack"
    return "none"


def _member_matches_episode(name, season, episode):
    base = os.path.basename(name or "")
    seasons, pairs = _extract_season_episodes(base)
    if pairs:
        return (season, episode) in pairs
    ep_matches = [int(m.group("ep")) for m in _EP_ONLY_RE.finditer(base)]
    if ep_matches:
        if seasons and season not in seasons:
            return False
        return episode in ep_matches
    stem = os.path.splitext(base)[0]
    pattern = rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])"
    return re.search(pattern, stem.lower()) is not None


def _has_any_episode_marker(name):
    base = os.path.basename(name or "")
    _seasons, pairs = _extract_season_episodes(base)
    if pairs:
        return True
    return _EP_ONLY_RE.search(base) is not None


def _split_title_year(raw_title):
    stripped = (raw_title or "").strip()
    match = _YEAR_TAIL_RE.search(stripped)
    if not match:
        return stripped, None
    return stripped[:match.start()].strip(), int(match.group("year"))


def _year_in_text(text):
    match = _PAGE_YEAR_RE.search(text or "")
    return int(match.group("year")) if match else None


def _title_matches(expected, candidate):
    expected_tokens = _normalize(expected).split()
    candidate_tokens = _normalize(candidate).split()
    if not expected_tokens or not candidate_tokens:
        return False
    if expected_tokens == candidate_tokens:
        return True
    if len(expected_tokens) <= len(candidate_tokens) and candidate_tokens[:len(expected_tokens)] == expected_tokens:
        return True
    return all(token in set(candidate_tokens) for token in expected_tokens)


def _title_in_text(title, text):
    title_tokens = _normalize(title).split()
    text_tokens = set(_normalize(text).split())
    return bool(title_tokens and all(token in text_tokens for token in title_tokens))


def _release_title(release):
    normalized = _normalize(release)
    tokens = []
    for token in normalized.split():
        if re.fullmatch(r"\d{4}|\d+p|s\d{1,2}e\d{1,3}|s\d{1,2}|season|web|webrip|webdl|bluray|brrip|hdrip|hdtv", token):
            break
        tokens.append(token)
    return " ".join(tokens)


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
    if source in ("web", "webdl", "web dl", "webrip", "web rip"):
        return re.search(r"\bweb", normalized) is not None
    if source in ("bluray", "blu ray", "bdrip", "brrip", "blueray"):
        return any(token in normalized for token in ("bluray", "blu ray", "blueray", "bdrip", "brrip", "bd rip"))
    return source in normalized


def _video_codec_matches(codec, text):
    codec = _normalize(codec)
    normalized = _normalize(text)
    if not codec:
        return False
    if codec in ("h 264", "h264", "x264", "avc"):
        return any(tok in normalized for tok in ("h264", "h 264", "x264", "avc"))
    if codec in ("h 265", "h265", "x265", "hevc"):
        return any(tok in normalized for tok in ("h265", "h 265", "x265", "hevc"))
    return codec in normalized


def _token_in_text(token, text):
    token = _coerce_text(token).strip()
    return bool(token and token.lower() in (text or "").lower())


def _content_payload(content, subtitle_format):
    # Leave encoding unset so the Bazarr+ host detects it via Subtitle.normalize().
    content = content or b""
    fmt = subtitle_format or "srt"
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": False,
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
    normalized = (name or "").replace("\\", "/")
    if "/__macosx/" in f"/{normalized.lower()}/":
        return False
    base = os.path.basename(normalized)
    if not base or base.startswith("."):
        return False
    return _subtitle_extension(base) is not None


def _looks_like_html(body):
    sample = (body or b"")[:1024].lstrip().lower()
    return (
        sample.startswith(b"<!doctype html")
        or sample.startswith(b"<html")
        or b"<body" in sample
        or b"<head" in sample
    )


def _headers(referer=None, ajax=False):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01" if ajax else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if ajax:
        headers["X-Requested-With"] = "XMLHttpRequest"
    if referer:
        headers["Referer"] = referer
    return headers


def _absolute_url(url):
    return urllib.parse.urljoin(HOME_URL, html.unescape(str(url or "")))


def _imdb_id(value):
    text = _coerce_text(value).strip()
    if not text:
        return ""
    match = _IMDB_ID_RE.search(text)
    if match:
        return match.group(0).lower()
    if text.isdigit() and 5 <= len(text) <= 10:
        return f"tt{text}"
    return ""


def _safe_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _safe_int(item)
            if parsed is not None:
                return parsed
        return None
    try:
        return int(value)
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


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _ascii_fold(value):
    decomposed = unicodedata.normalize("NFKD", _coerce_text(value))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _normalize(value):
    text = _ascii_fold(value).lower()
    text = _NON_ALNUM_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()
