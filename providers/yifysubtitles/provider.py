"""YIFYSubtitles provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "yifysubtitles"
BASE_URL = "https://yifysubtitles.ch"
HOME_URL = f"{BASE_URL}/"
HTTP_TIMEOUT_SECONDS = 15
# The site intermittently answers a page that exists with a 5xx and serves it
# normally a moment later. One retry keeps that from failing the whole search.
TRANSIENT_HTTP_STATUSES = frozenset({500, 502, 503, 504})
RETRY_DELAY_SECONDS = 1
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
ARCHIVE_SIGNATURES = (b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")
PASSTHROUGH_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

logger = logging.getLogger(__name__)

# Maps the YIFY language label to (alpha3, alpha2, country_alpha2). The country
# marker keeps the variants Bazarr requests separately distinct from the plain
# language: Brazilian Portuguese (BR), Latin American Spanish (MX) and
# Traditional Chinese (TW). Labels are compared without case or punctuation, so
# "Spanish (Spain)" also covers "spanish_spain". Labels naming two languages
# ("English/ German", "Chinese Bilingual"), and those with no unambiguous Bazarr
# language ("gaelician", "Manipuri", "Chinese (Cantonese)"), are left out.
LANGUAGE_NAMES = {
    "Abkhazian": ("abk", "ab", None),
    "Albanian": ("sqi", "sq", None),
    "Arabic": ("ara", "ar", None),
    "Armenian": ("hye", "hy", None),
    "Azerbaijani": ("aze", "az", None),
    "Basque": ("eus", "eu", None),
    "Belarusian": ("bel", "be", None),
    "Bengali": ("ben", "bn", None),
    "Big 5 code": ("zho", "zh", "TW"),
    "Bosnian": ("bos", "bs", None),
    "Brazilian Portuguese": ("por", "pt", "BR"),
    "Brazillian Portuguese": ("por", "pt", "BR"),
    "Bulgarian": ("bul", "bg", None),
    "Burmese": ("mya", "my", None),
    "Cambodian/Khmer": ("khm", "km", None),
    "Catalan": ("cat", "ca", None),
    "Chinese": ("zho", "zh", None),
    "Chinese (Simplified)": ("zho", "zh", None),
    "Chinese (Traditional)": ("zho", "zh", "TW"),
    "Chinese BG code": ("zho", "zh", None),
    "Croatian": ("hrv", "hr", None),
    "Czech": ("ces", "cs", None),
    "Danish": ("dan", "da", None),
    "Dutch": ("nld", "nl", None),
    "English": ("eng", "en", None),
    "Esperanto": ("epo", "eo", None),
    "Estonian": ("est", "et", None),
    "Farsi/Persian": ("fas", "fa", None),
    "Filipino": ("tgl", "tl", None),
    "Finnish": ("fin", "fi", None),
    "French": ("fra", "fr", None),
    "French (Canada)": ("fra", "fr", None),
    "French (France)": ("fra", "fr", None),
    "Georgian": ("kat", "ka", None),
    "German": ("deu", "de", None),
    "Greek": ("ell", "el", None),
    "Greenlandic": ("kal", "kl", None),
    "Hebrew": ("heb", "he", None),
    "Hindi": ("hin", "hi", None),
    "Hungarian": ("hun", "hu", None),
    "Icelandic": ("isl", "is", None),
    "Indonesian": ("ind", "id", None),
    "Italian": ("ita", "it", None),
    "Japanese": ("jpn", "ja", None),
    "Kannada": ("kan", "kn", None),
    "Kazakh": ("kaz", "kk", None),
    "Khmer": ("khm", "km", None),
    "Korean": ("kor", "ko", None),
    "Kurdish": ("kur", "ku", None),
    "Latvian": ("lav", "lv", None),
    "Lithuanian": ("lit", "lt", None),
    "Macedonian": ("mkd", "mk", None),
    "Malay": ("msa", "ms", None),
    "Malayalam": ("mal", "ml", None),
    "Mongolian": ("mon", "mn", None),
    "Nepali": ("nep", "ne", None),
    "Norwegian": ("nor", "no", None),
    "Pashto": ("pus", "ps", None),
    "Polish": ("pol", "pl", None),
    "Portuguese": ("por", "pt", None),
    "Punjabi": ("pan", "pa", None),
    "Romanian": ("ron", "ro", None),
    "Russian": ("rus", "ru", None),
    "Serbian": ("srp", "sr", None),
    "Sinhala": ("sin", "si", None),
    "Slovak": ("slk", "sk", None),
    "Slovenian": ("slv", "sl", None),
    "Somali": ("som", "so", None),
    "Spanish": ("spa", "es", None),
    "Spanish (Latin America)": ("spa", "es", "MX"),
    "Spanish (Spain)": ("spa", "es", None),
    "Sundanese": ("sun", "su", None),
    "Swahili": ("swa", "sw", None),
    "Swedish": ("swe", "sv", None),
    "Tagalog": ("tgl", "tl", None),
    "Tamil": ("tam", "ta", None),
    "Telugu": ("tel", "te", None),
    "Thai": ("tha", "th", None),
    "Turkish": ("tur", "tr", None),
    "Ukrainian": ("ukr", "uk", None),
    "Urdu": ("urd", "ur", None),
    "Vietnamese": ("vie", "vi", None),
}


def _normalize_language_name(name):
    """Reduce a language label to lowercase ASCII letters for comparison."""
    return re.sub(r"[^a-z]", "", (name or "").lower())


NORMALIZED_LANGUAGE_NAMES = {
    _normalize_language_name(label): value
    for label, value in LANGUAGE_NAMES.items()
}
SUPPORTED_LANGUAGES = {alpha3: alpha2 for alpha3, alpha2, _country in LANGUAGE_NAMES.values()}
ALPHA2_TO_ALPHA3 = {alpha2: alpha3 for alpha3, alpha2 in SUPPORTED_LANGUAGES.items()}

_TR_RE = re.compile(r"<tr\b(?P<attrs>[^>]*)>(?P<body>.*?)</tr>", re.I | re.S)
_TD_RE = re.compile(r"<td\b(?P<attrs>[^>]*)>(?P<body>.*?)</td>", re.I | re.S)
_ATTR_RE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^'\"\s>]+))")
_SPAN_OPEN_RE = re.compile(r"<span\b(?P<attrs>[^<>]*)>", re.I)
_SPAN_CLOSE_RE = re.compile(r"</span>", re.I | re.ASCII)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_SUBTITLES_PATH_RE = re.compile(r"/subtitles/", re.I | re.ASCII)
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_WS_RE = re.compile(r"\s+")


def _first_sub_lang_text(row_html):
    source = row_html or ""
    for match in _SPAN_OPEN_RE.finditer(source):
        attrs = _attrs(match.group("attrs"))
        if "sub-lang" not in (attrs.get("class") or "").lower():
            continue
        close_match = _SPAN_CLOSE_RE.search(source, match.end())
        if not close_match:
            return None
        return source[match.end():close_match.start()]
    return None


def _first_subtitle_link(row_html):
    source = row_html or ""
    for match in _ANCHOR_OPEN_RE.finditer(source):
        attrs = _attrs(match.group("attrs"))
        href = attrs.get("href") or ""
        path_match = _SUBTITLES_PATH_RE.search(href)
        if not path_match or path_match.end() >= len(href):
            continue
        close_match = _ANCHOR_CLOSE_RE.search(source, match.end())
        if not close_match:
            return None
        return attrs, source[match.end():close_match.start()]
    return None


def _parse_movie_row(match):
    row_attrs = _attrs(match.group("attrs"))
    row_html = match.group("body")
    subtitle_id = row_attrs.get("data-id") or ""
    link_entry = _first_subtitle_link(row_html)
    lang_text = _first_sub_lang_text(row_html)
    if not link_entry or lang_text is None:
        return None
    language_name = _strip_tags(lang_text)
    language = NORMALIZED_LANGUAGE_NAMES.get(_normalize_language_name(language_name))
    if not language:
        logger.debug("Skipping YIFY subtitle with unsupported language %r", language_name)
        return None
    link_attrs, link_body = link_entry
    # The site links rows labelled "farsi_persian" or "brazilian_portuguese" with
    # that underscore in the URL, which answers 404. The page is at the hyphen form.
    page_url = _absolute_url(link_attrs.get("href")).replace("_", "-")
    if not subtitle_id:
        id_match = re.search(r"-(\d+)$", page_url)
        subtitle_id = id_match.group(1) if id_match else hashlib.sha1(page_url.encode("utf-8")).hexdigest()[:12]
    release = _release_text(link_body)
    return {
        "subtitle_id": subtitle_id,
        "language": language[0],
        "alpha2": language[1],
        "country": language[2],
        "release": release,
        "page_url": page_url,
        "rating": _rating(row_html),
        "hi": "hi-subtitle" in row_html,
        "uploader": _uploader(row_html),
    }


def parse_movie_page(body):
    text = _decode(body)
    rows = []
    for match in _TR_RE.finditer(text):
        try:
            row = _parse_movie_row(match)
        except Exception:
            logger.debug("Failed to parse YIFY subtitle row", exc_info=True)
            continue
        if row is not None:
            rows.append(row)
    return rows


def parse_download_url(body):
    text = _decode(body)
    attrs = None
    for match in _ANCHOR_OPEN_RE.finditer(text):
        candidate = _attrs(match.group("attrs"))
        if "download-subtitle" in (candidate.get("class") or "").lower():
            attrs = candidate
            break
    if attrs is None:
        raise ValueError("yifysubtitles detail page did not expose a download link")
    href = attrs.get("href")
    if not href:
        raise ValueError("yifysubtitles download link has no href")
    return _absolute_url(href)


def derive_matches(video, row):
    video = video or {}
    row = row or {}
    release = row.get("release") or ""
    matches = []
    if video.get("imdb_id"):
        matches.append("imdb_id")
    if _title_in_text(video.get("title"), release):
        matches.append("title")
    if _release_group_matches(video.get("release_group"), release):
        matches.append("release_group")
    if _token_in_text(video.get("resolution"), release):
        matches.append("resolution")
    if _source_matches(video.get("source"), release):
        matches.append("source")
    return matches


def extract_download(body, payload=None):
    payload = payload or {}
    filename = payload.get("filename") or ""
    if not body:
        return _content_payload(b"", _format_from_filename(filename), empty=True)
    stream = io.BytesIO(body)
    if zipfile.is_zipfile(stream):
        # Host-side extraction (Provider Hub v1.1+): list the archive cheaply with
        # stdlib zipfile to pick the member, then hand the raw archive bytes back to
        # the host, which extracts that member and detects encoding itself.
        with zipfile.ZipFile(stream) as archive:
            selected = select_subtitle_file(archive.namelist(), payload)
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "member": selected,
        }
    if body.startswith(PASSTHROUGH_ARCHIVE_SIGNATURES):
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
    if _looks_like_html(body):
        raise ValueError("yifysubtitles download returned HTML instead of a ZIP archive")
    if body.startswith(ARCHIVE_SIGNATURES):
        raise ValueError("yifysubtitles download returned a damaged or unsupported archive")
    return _content_payload(body, _format_from_filename(filename))


def _is_forced_subtitle_name(name):
    stem = os.path.splitext((name or "").replace("\\", "/").rsplit("/", 1)[-1])[0]
    return "forced" in re.split(r"[^a-z0-9]+", stem.lower())


def select_subtitle_file(names, payload=None):
    payload = payload or {}
    release = payload.get("release") or ""
    supported = [name for name in names if _is_supported_subtitle_name(name)]
    if not supported:
        raise ValueError("yifysubtitles archive contains no supported subtitle files")
    candidates = [name for name in supported if not _is_forced_subtitle_name(name)]
    if not candidates:
        raise ValueError("yifysubtitles archive contains only forced subtitle files")

    def score(name):
        value = 0
        text = name
        if _title_in_text(_release_title(release), name):
            value += 10
        if _token_in_text(payload.get("resolution"), text):
            value += 20
        if _source_matches(payload.get("source"), text):
            value += 20
        if _release_group_matches(payload.get("release_group"), text):
            value += 20
        return value

    return max(candidates, key=score)


def _require_yifysubtitles_url(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("yifysubtitles URL must use https://yifysubtitles.ch") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or not (host == "yifysubtitles.ch" or host.endswith(".yifysubtitles.ch"))
    ):
        raise ValueError("yifysubtitles URL must use https://yifysubtitles.ch")
    return str(url)


class _YifySubtitlesRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within yifysubtitles.ch."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _require_yifysubtitles_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class YifySubtitlesProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(_YifySubtitlesRedirectHandler())

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        url = _require_yifysubtitles_url(url)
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
            logger.debug("YIFY answered HTTP %s for %s, retrying once", error.code, url)
        time.sleep(RETRY_DELAY_SECONDS)
        return self._read(urllib.request.Request(url, headers=headers), timeout)

    def _read(self, request, timeout):
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("yifysubtitles response exceeded size limit")
        return body

    def search(self, video, languages, config):
        config = dict(config or {})
        video = video or {}
        if video.get("kind") != "movie" or not video.get("imdb_id"):
            return []
        requested = _requested_languages(languages)
        imdb_id = _imdb_id(video.get("imdb_id"))
        if not requested or not imdb_id:
            return []
        _sleep(config)
        movie_url = f"{BASE_URL}/movie-imdb/{imdb_id}"
        try:
            rows = parse_movie_page(self._http_get(movie_url, referer=HOME_URL))
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 404:
                return []
            raise
        results = []
        seen = set()
        for row in rows:
            for language in requested:
                if row["language"] != language["alpha3"] or row["hi"] != language["hi"]:
                    continue
                if row.get("country") != language.get("country"):
                    continue
                key = (row["subtitle_id"], language["alpha3"], language.get("country"), language["hi"])
                if key in seen:
                    continue
                seen.add(key)
                results.append(_result_from_row(video, row, language))
        return sorted(results, key=lambda item: (item["score"], item["provider_payload"]["rating"]), reverse=True)

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = provider_payload or {}
        page_url = payload.get("page_url")
        if not page_url:
            raise ValueError("yifysubtitles download requires page_url")
        detail = self._http_get(page_url, referer=HOME_URL)
        download_url = parse_download_url(detail)
        _sleep(config)
        body = self._http_get(download_url, referer=page_url)
        merged = dict(payload)
        merged["download_url"] = download_url
        return extract_download(body, merged)


def _result_from_row(video, row, language):
    matches = derive_matches(video, row)
    score = _score(matches, row)
    filename = f"yifysubtitles.{row['subtitle_id']}.{language['alpha2']}.zip"
    country = language.get("country")
    language_block = {
        "alpha3": language["alpha3"],
        "alpha2": language["alpha2"],
        "hi": language["hi"],
        "forced": language.get("forced", False),
    }
    if country:
        language_block["country_alpha2"] = country
    id_suffix = f"-{country.lower()}" if country else ""
    provider_payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": row["subtitle_id"],
        "page_url": row["page_url"],
        "filename": filename,
        "release": row["release"],
        "rating": row["rating"],
        "language": language["alpha3"],
        "resolution": video.get("resolution"),
        "source": video.get("source"),
        "release_group": video.get("release_group"),
    }
    if country:
        provider_payload["country_alpha2"] = country
    return {
        "provider": PROVIDER_ID,
        "id": f"yifysubtitles-{row['subtitle_id']}-{language['alpha3']}{id_suffix}",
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
            "source": "yifysubtitles.ch",
            "release": row["release"],
            "uploader": row["uploader"],
            "rating": row["rating"],
        },
        "provider_payload": provider_payload,
    }


def _score(matches, row):
    score = int(row.get("rating") or 0)
    weights = {
        "imdb_id": 25,
        "title": 25,
        "release_group": 15,
        "resolution": 10,
        "source": 10,
    }
    return max(0, min(100, score + sum(weights[name] for name in matches if name in weights)))


def _requested_languages(languages):
    rows = []
    seen = set()
    for item in languages or []:
        alpha3 = _alpha3_for_language(item)
        if alpha3 not in SUPPORTED_LANGUAGES:
            continue
        alpha2 = SUPPORTED_LANGUAGES[alpha3]
        country = _country_for_language(item)
        hi = bool(item.get("hi", False)) if isinstance(item, dict) else False
        forced = bool(item.get("forced", False)) if isinstance(item, dict) else False
        if forced:
            continue
        key = (alpha3, country, hi, forced)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"alpha3": alpha3, "alpha2": alpha2, "country": country, "hi": hi, "forced": forced})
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


def _release_text(fragment):
    """Return the row's release names, one per line.

    A row lists every release it fits, separated by <br>. The host matches each
    line of release_info on its own, so joining them into one line would lose
    some of those matches.
    """
    lines = [_strip_tags(part) for part in _BR_RE.split(fragment or "")]
    lines[0] = re.sub(r"^subtitle(?:\s+|$)", "", lines[0], flags=re.I)
    return "\n".join(dict.fromkeys(line for line in lines if line))


def _rating(row_html):
    text = _strip_tags(row_html)
    match = re.search(r"(?<![\d-])(-?\d{1,3})(?!\d)", text)
    return int(match.group(1)) if match else 0


def _uploader(row_html):
    for td_match in _TD_RE.finditer(row_html):
        attrs = _attrs(td_match.group("attrs"))
        if "uploader-cell" in attrs.get("class", ""):
            return _strip_tags(td_match.group("body"))
    return ""


def _release_title(release):
    normalized = _normalize(release)
    tokens = []
    for token in normalized.split():
        if re.fullmatch(r"\d{4}|\d+p|web|webrip|webdl|hmax|bluray|brrip|hdrip", token):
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
    # Match the release group only on token boundaries so a short group such as
    # "CM" does not match a different group like "CMRG" via raw substring.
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
        # At the start of a word only: "Cobweb" is a title, not a source.
        return re.search(r"\bweb", normalized) is not None
    if source in ("bluray", "blu ray", "bdrip", "brrip"):
        return any(token in normalized for token in ("bluray", "blu ray", "bdrip", "brrip", "bd rip"))
    return source in normalized


def _token_in_text(token, text):
    token = _coerce_text(token)
    return bool(token and token.lower() in (text or "").lower())


def _content_payload(content, fmt, empty=False):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially a legacy codepage that never fails to decode) only reintroduces
    # mojibake. Leave encoding unset and let the host normalize.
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


def _format_from_filename(filename):
    return _subtitle_extension(filename) or "srt"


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
    sample = (body or b"").lstrip()[:1024].lower()
    return sample.startswith(b"<!doctype html") or b"<html" in sample or b"<body" in sample


def _attrs(fragment):
    return {
        match.group(1).lower(): html.unescape(next(group for group in match.groups()[1:] if group is not None))
        for match in _ATTR_RE.finditer(fragment or "")
    }


def _absolute_url(url):
    return urllib.parse.urljoin(HOME_URL, html.unescape(url or ""))


def _imdb_id(value):
    value = _coerce_text(value)
    match = re.search(r"tt\d+", value)
    if match:
        return match.group(0)
    digits = re.search(r"\d+", value)
    return f"tt{digits.group(0)}" if digits else ""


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
