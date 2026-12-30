"""SubHD provider for the Bazarr+ Provider Hub catalog."""

import base64 as _base64
import hashlib as _hashlib
import html
import http.client
import io
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import CookieJar

import ua_generator
from ua_generator.options import Options

logger = logging.getLogger(__name__)

PROVIDER_ID = "subhd"
BASE_URL = "https://subhd.tv"
API_DOWN_URL = f"{BASE_URL}/api/sub/down"
API_PREPARE_DOWNLOAD_URL = f"{BASE_URL}/api/sub/prepare-download"
HTTP_TIMEOUT_SECONDS = 15
MAX_CANDIDATES_PER_QUERY = 12
MAX_MERGED_TITLE_SEARCHES = 2
MAX_FALLBACK_TITLE_SEARCHES = 5
MAX_GET_BYTES = 16 * 1024 * 1024
MAX_POST_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
DEFAULT_SOLVER_TIMEOUT_MS = 30000
MIN_SOLVER_TIMEOUT_MS = 5000
MAX_SOLVER_TIMEOUT_MS = 60000
SOLVER_GRACE_SECONDS = 10
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
_SUBTITLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TURNSTILE_CONFIG_RE = re.compile(r"\bturnstileConfig\s*=\s*(?=\{)")
_FORCED_MEMBER_RE = re.compile(r"(?:^|[.\s_\-\[(])forced(?:$|[.\s_\-\])])", re.IGNORECASE)


class ServiceUnavailable(RuntimeError):
    """Raised when SubHD gates downloads behind a Turnstile challenge."""


class DownloadLimitExceeded(RuntimeError):
    """Raised when SubHD gives no more files today. The host backs off on this class name."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The solver's address is the user's own, so nothing it answers may send the request elsewhere."""

    def redirect_request(self, *_args):
        return None


def _validate_http_url(url):
    parsed = urllib.parse.urlsplit(str(url or ""))
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(f"subhd refused invalid URL: {url}")
    return parsed


def _require_same_origin(url, base_url):
    parsed = _validate_http_url(url)
    expected = urllib.parse.urlsplit(base_url)
    if parsed.scheme.lower() != expected.scheme.lower() or parsed.netloc != expected.netloc:
        raise ValueError(f"subhd URL origin mismatch: {url}")
    return url


class _SubHDRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            new_parts = _validate_http_url(resolved)
        except Exception:
            if fp is not None:
                fp.close()
            raise
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None:
            old_parts = urllib.parse.urlsplit(req.full_url)
            if (old_parts.scheme.lower(), old_parts.netloc) != (new_parts.scheme.lower(), new_parts.netloc):
                for hdr in ("Cookie", "Authorization", "Proxy-Authorization"):
                    redirected.remove_header(hdr)
        return redirected


def _coerce_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def _resolve_base_url(config=None):
    raw = str((config or {}).get("base_url") or "").strip().rstrip("/")
    if not raw:
        return BASE_URL
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("subhd base_url must be an http or https origin URL")
    return raw


def _alternative_names(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        return [text] if text else []
    if isinstance(raw, (list, tuple)):
        names = []
        for item in raw:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                names.append(text)
        return names
    return []


def _unique_names(primary, alternatives):
    names = []
    seen = set()
    for candidate in [primary] + list(alternatives):
        text = (candidate or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key not in seen:
            seen.add(key)
            names.append(text)
    return names


def _is_non_latin_text(text):
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", text or "")
        if not unicodedata.combining(ch)
    )
    return any(ch.isalpha() and not ch.isascii() for ch in folded)


def _prioritized_names(primary, alternatives):
    deduped = {}
    for raw in [primary] + list(alternatives):
        text = (raw or "").strip()
        if not text:
            continue
        key = _NON_ALNUM_RE.sub("", _normalize(text)) or text.casefold()
        deduped.setdefault(key, text)
    ordered = list(deduped.values())
    if len(ordered) <= 2:
        return ordered
    lead_non_latin = _is_non_latin_text(ordered[0])
    return [ordered[0]] + sorted(ordered[1:], key=lambda name: _is_non_latin_text(name) == lead_non_latin)


def _title_query_groups(video):
    video = video or {}
    kind = video.get("kind")
    if kind == "episode":
        names = _prioritized_names(
            _coerce_text(video.get("series")) or "",
            _alternative_names(video.get("alternative_series")),
        )
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if not names or season is None or episode is None:
            return []
        tag = f"S{season:02d}E{episode:02d}"
        return [(name, [f"{name} {tag}", name]) for name in names]
    if kind == "movie":
        names = _prioritized_names(
            _coerce_text(video.get("title")) or "",
            _alternative_names(video.get("alternative_titles")),
        )
        if not names:
            return []
        year = video.get("year")
        return [(name, [f"{name} {year}", name] if year else [name]) for name in names]
    return []


def build_queries(video):
    video = video or {}
    kind = video.get("kind")
    queries = []
    seen = set()

    def _add(query):
        key = query.casefold()
        if key not in seen:
            seen.add(key)
            queries.append(query)

    if kind == "episode":
        names = _unique_names(
            _coerce_text(video.get("series")) or "",
            _alternative_names(video.get("alternative_series")),
        )
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if not names or season is None or episode is None:
            return []
        tag = f"S{season:02d}E{episode:02d}"
        for name in names:
            _add(f"{name} {tag}")
            _add(name)
        return queries
    if kind == "movie":
        names = _unique_names(
            _coerce_text(video.get("title")) or "",
            _alternative_names(video.get("alternative_titles")),
        )
        if not names:
            return []
        year = video.get("year")
        for name in names:
            if year:
                _add(f"{name} {year}")
            _add(name)
        return queries
    return []


_TAG_RE = re.compile(rb"<[^>]+>")
_WS_BYTES_RE = re.compile(rb"\s+")
_WS_RE = re.compile(r"\s+")
_CARD_SPLIT_RE = re.compile(rb'<div class="bg-white shadow-sm rounded-3 mb-4">')
_MEDIA_LINK_RE = re.compile(rb"href=['\"](?P<href>/d/(?P<id>\d+))['\"]", re.I)
_SUB_LINK_RE = re.compile(
    rb"<a\b(?P<attrs>[^>]*href=['\"](?P<href>/a/(?P<id>[A-Za-z0-9]+))['\"][^>]*)>"
    rb"(?P<body>.*?)</a>",
    re.I | re.S,
)
_LANG_LABEL_RE = re.compile(rb'<span class="p-1 fw-bold">(?P<label>.*?)</span>', re.I | re.S)
_FORMAT_RE = re.compile(rb'<span class="p-1 text-secondary">(?P<format>.*?)</span>', re.I | re.S)
_SPAN_TEXT_RE = re.compile(rb"<span\b[^>]*>(?P<text>.*?)</span>", re.I | re.S)
_KNOWN_FORMATS = frozenset({"SUP", "SRT", "ASS", "SSA", "VTT", "SUB"})
_SUP_FILENAME_RE = re.compile(r"\.sup(?:\.|$|\s)", re.IGNORECASE)
_DOWNLOAD_COUNT_RE = re.compile(
    rb'bi bi-download.*?</svg>\s*<span class="align-text-top me-3">(?P<count>\d+)</span>',
    re.I | re.S,
)
_RELEASE_RE = re.compile(rb'<div class="f16 fw-bold mb-2[^"]*">(?P<release>.*?)</div>', re.I | re.S)
# Detail pages carry <button class="... down subtitle-prepare-download" data-sid=...>;
# the one-time /down/ page carries <button class="... down download-submit" sid=...>.
_DOWN_BUTTON_RE = re.compile(
    rb'<(?:a|button)\b[^>]*\bclass="[^"]*\bdown\b[^"]*"[^>]*?\s(?:data-)?sid="(?P<sid>[A-Za-z0-9]+)"',
    re.I,
)
_FILE_RE = re.compile(rb'data-filename="(?P<filename>[^"]+)"', re.I)
_TITLE_EN_LABEL_RE = re.compile(rb"<b>Title</b>\s*(?::|\xef\xbc\x9a)", re.I)
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)


def _decode(data):
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def _strip_tags(data):
    stripped = _TAG_RE.sub(b"", data or b"")
    stripped = _WS_BYTES_RE.sub(b" ", stripped).strip()
    return html.unescape(_decode(stripped))


def _clean_text(value):
    return _WS_RE.sub(" ", html.unescape(_decode(value))).strip()


def _absolute_url(path, base_url=BASE_URL):
    if not path:
        return None
    value = _decode(path)
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return urllib.parse.urljoin(base_url, value)


_LABEL_TO_ALPHA3 = {
    "\u7b80\u4f53": "zho",
    "\u7e41\u4f53": "zho",
    "\u82f1\u8bed": "eng",
    "\u6cd5\u8bed": "fra",
    "\u897f\u73ed\u7259\u8bed": "spa",
    "\u65e5\u8bed": "jpn",
    "\u97e9\u8bed": "kor",
    "\u5fb7\u8bed": "deu",
    "\u963f\u62c9\u4f2f\u8bed": "ara",
    "\u8461\u8404\u7259\u8bed": "por",
    "\u610f\u5927\u5229\u8bed": "ita",
    "\u8377\u5170\u8bed": "nld",
    "\u4fc4\u8bed": "rus",
    "\u571f\u8033\u5176\u8bed": "tur",
    "\u6ce2\u5170\u8bed": "pol",
    "\u745e\u5178\u8bed": "swe",
}
_CHINESE_BILINGUAL_LABELS = {
    "\u53cc\u8bed",
    "\u4e2d\u82f1",
    "\u4e2d\u82f1\u53cc\u8bed",
    "\u7b80\u82f1",
    "\u7e41\u82f1",
}
_ALPHA3_TO_ALPHA2 = {
    "zho": "zh",
    "eng": "en",
    "fra": "fr",
    "spa": "es",
    "jpn": "ja",
    "kor": "ko",
    "deu": "de",
    "ara": "ar",
    "por": "pt",
    "ita": "it",
    "nld": "nl",
    "rus": "ru",
    "tur": "tr",
    "pol": "pl",
    "swe": "sv",
}
_ALPHA2_TO_ALPHA3 = {value: key for key, value in _ALPHA3_TO_ALPHA2.items()}


def _languages_from_block(block):
    labels = [_strip_tags(match.group("label")) for match in _LANG_LABEL_RE.finditer(block or b"")]
    if any(label in _CHINESE_BILINGUAL_LABELS for label in labels):
        return ["zho"]
    result = []
    for label in labels:
        alpha3 = _LABEL_TO_ALPHA3.get(label)
        if alpha3 and alpha3 not in result:
            result.append(alpha3)
    return result


def _chinese_variants_from_block(block):
    labels = [_strip_tags(match.group("label")) for match in _LANG_LABEL_RE.finditer(block or b"")]
    variants = set()
    if any("\u7b80" in label or "\u7c21" in label for label in labels):
        variants.add("CN")
    if any("\u7e41" in label for label in labels):
        variants.add("TW")
    return variants


def _format_tags_from_block(block):
    tags = set()
    for match in _FORMAT_RE.finditer(block or b""):
        text = _strip_tags(match.group("format")).upper()
        for token in re.split(r"[/,\s]+", text):
            if token in _KNOWN_FORMATS:
                tags.add(token)
    for match in _SPAN_TEXT_RE.finditer(block or b""):
        text = _strip_tags(match.group("text")).upper()
        if text in _KNOWN_FORMATS:
            tags.add(text)
    return tags


def _is_sup_only(block, release_info=""):
    format_tags = _format_tags_from_block(block)
    if "SUP" in format_tags and not (format_tags - {"SUP"}):
        return True
    lowered = (release_info or "").lower()
    if _SUP_FILENAME_RE.search(lowered) and not any(ext in lowered for ext in SUBTITLE_EXTENSIONS):
        return True
    return False


def _format_from_block(block):
    for match in _FORMAT_RE.finditer(block or b""):
        text = _strip_tags(match.group("format")).lower()
        for token in re.split(r"[/,\s]+", text):
            if token in {"srt", "ass", "ssa", "vtt", "sub"}:
                return token
    return "srt"


def _download_count(block):
    match = _DOWNLOAD_COUNT_RE.search(block or b"")
    return int(match.group("count")) if match else 0


def parse_search_results(html_bytes, base_url=BASE_URL):
    if not html_bytes:
        return []
    rows = []
    seen = set()
    for block in _CARD_SPLIT_RE.split(html_bytes)[1:]:
        media_match = _MEDIA_LINK_RE.search(block)
        sub_links = list(_SUB_LINK_RE.finditer(block))
        if not media_match or len(sub_links) < 2:
            continue
        title_link = sub_links[0]
        release_link = sub_links[1]
        subtitle_id = _decode(release_link.group("id"))
        if subtitle_id in seen:
            continue
        release_info = _strip_tags(release_link.group("body"))
        if _is_sup_only(block, release_info):
            continue
        seen.add(subtitle_id)
        rows.append(
            {
                "subtitle_id": subtitle_id,
                "media_id": _decode(media_match.group("id")),
                "media_title": _strip_tags(title_link.group("body")),
                "release_info": release_info,
                "languages": _languages_from_block(block),
                "chinese_variants": sorted(_chinese_variants_from_block(block)),
                "format": _format_from_block(block),
                "download_count": _download_count(block),
                "detail_url": _absolute_url(release_link.group("href"), base_url=base_url),
            }
        )
    return rows


def _extract_en_title(html_bytes):
    match = _TITLE_EN_LABEL_RE.search(html_bytes)
    if not match:
        return ""
    end = html_bytes.lower().find(b"<br>", match.end())
    if end < 0:
        return ""
    return _strip_tags(html_bytes[match.end():end])


def parse_detail_page(html_bytes, detail_url):
    if not html_bytes:
        return {}
    button_match = _DOWN_BUTTON_RE.search(html_bytes)
    release_match = _RELEASE_RE.search(html_bytes)
    files = [_decode(match.group("filename")) for match in _FILE_RE.finditer(html_bytes)]
    return {
        "subtitle_id": _decode(button_match.group("sid")) if button_match else None,
        "media_title": _extract_en_title(html_bytes),
        "release_info": _strip_tags(release_match.group("release")) if release_match else "",
        "languages": _languages_from_block(html_bytes),
        "chinese_variants": sorted(_chinese_variants_from_block(html_bytes)),
        "format": _format_from_block(html_bytes),
        "download_count": _download_count(html_bytes),
        "files": files,
        "detail_url": detail_url,
    }


def parse_prepare_download_response(body, base_url=BASE_URL):
    data = _parse_json_response(body, "prepare-download")
    url = data.get("url")
    if data.get("success") is not True or not isinstance(url, str) or "/down/" not in url:
        raise ValueError(f"subhd prepare-download failed: {data.get('msg') or 'no temp page URL'}")
    expected = urllib.parse.urlsplit(base_url)
    absolute_url = _absolute_url(url, base_url=base_url)
    parsed = urllib.parse.urlsplit(absolute_url)
    if (
        parsed.scheme != expected.scheme
        or parsed.scheme not in ("http", "https")
        or parsed.netloc != expected.netloc
        or parsed.username
        or parsed.password
        or not re.fullmatch(r"/down/[A-Za-z0-9_-]+", parsed.path)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("subhd prepare-download returned an invalid temp page URL")
    return absolute_url


def parse_temp_page_sid(html_bytes, temp_url):
    match = _DOWN_BUTTON_RE.search(html_bytes or b"")
    if match:
        return _decode(match.group("sid"))
    return urllib.parse.urlparse(temp_url).path.rstrip("/").rsplit("/", 1)[-1]


def parse_turnstile_sitekey(html_bytes):
    """The sitekey of the Turnstile check the temp page asks for, or None when it asks for none."""
    page = _decode(html_bytes or b"")
    match = _TURNSTILE_CONFIG_RE.search(page)
    if not match:
        return None
    try:
        config, _end = json.JSONDecoder().raw_decode(page, match.end())
    except json.JSONDecodeError:
        return None
    sitekey = config.get("siteKey")
    return sitekey if config.get("required") is True and isinstance(sitekey, str) and sitekey else None


def _raise_if_gated(body):
    """Raise when SubHD refuses the caller and not the subtitle. Any other answer is left to the parsers."""
    try:
        data = json.loads(_decode(body))
    except (json.JSONDecodeError, TypeError, ValueError):
        return
    if not isinstance(data, dict):
        return
    if data.get("dailyLimitReached") is True:
        raise DownloadLimitExceeded(f"subhd daily download limit reached: {data.get('msg') or 'try again tomorrow'}")
    if data.get("turnstileRequired") is True:
        raise ServiceUnavailable(
            f"subhd download blocked by Turnstile challenge: {data.get('msg') or 'verification required'}"
        )


def _solver_failure(reason):
    return ServiceUnavailable(
        f"subhd download blocked by Turnstile challenge: {reason}. "
        "It needs a solver with the turnstile.solve command, such as the Cloudflare Bypass plugin."
    )


def parse_download_response(body):
    _raise_if_gated(body)
    data = _parse_json_response(body, "download")
    # pass=false is a refusal (rate limit or spent temp page) with a plain-text msg.
    # The temp page is single-use, so retrying the same sid cannot succeed.
    if data.get("success") is not True or data.get("pass") is False:
        raise ValueError(f"subhd download refused: {data.get('msg') or 'unknown error'}")
    url = data.get("url")
    if not isinstance(url, str) or not url:
        raise ValueError("subhd download API returned no file URL")
    _validate_http_url(url)
    return url


def _parse_json_response(body, api_name):
    try:
        data = json.loads(_decode(body))
    except json.JSONDecodeError as exc:
        raise ValueError(f"subhd {api_name} API returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError(f"subhd {api_name} API returned invalid JSON")
    return data


def _normalize(text):
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", _coerce_text(text) or "")
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _tokens(text):
    return [token for token in _normalize(text).split(" ") if token]


def _episode_tag_in(text, season, episode):
    normalized = _normalize(text)
    return re.search(rf"\bs0*{int(season)}e0*{int(episode)}\b", normalized) is not None


def _title_matches_candidate(titles, candidate_title, candidate_tokens):
    compact_candidate = _NON_ALNUM_RE.sub("", _normalize(candidate_title))
    for title in titles:
        tokens = _tokens(title)
        if tokens and all(token in candidate_tokens for token in tokens):
            return True
        if _is_non_latin_text(title):
            compact_title = _NON_ALNUM_RE.sub("", _normalize(title))
            if len(compact_title) >= 2 and compact_title in compact_candidate:
                return True
    return False


def derive_matches(video, candidate_title):
    if not video:
        return []
    candidate_tokens = set(_tokens(candidate_title))
    matches = []
    kind = video.get("kind")
    if kind == "movie":
        title_candidates = _unique_names(
            _coerce_text(video.get("title")) or "",
            _alternative_names(video.get("alternative_titles")),
        )
        if _title_matches_candidate(title_candidates, candidate_title, candidate_tokens):
            matches.append("title")
        year = video.get("year")
        if year and str(year) in candidate_tokens:
            matches.append("year")
    elif kind == "episode":
        series_candidates = _unique_names(
            _coerce_text(video.get("series")) or "",
            _alternative_names(video.get("alternative_series")),
        )
        if _title_matches_candidate(series_candidates, candidate_title, candidate_tokens):
            matches.append("series")
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if season is not None and f"s{season:02d}" in _normalize(candidate_title):
            matches.append("season")
        if season is not None and episode is not None and _episode_tag_in(candidate_title, season, episode):
            matches.append("episode")
    release_tokens = {token for token in re.split(r"[^A-Za-z0-9]+", candidate_title.lower()) if token}
    for key in ("source", "resolution", "video_codec", "audio_codec", "release_group"):
        value = _coerce_text(video.get(key))
        parts = [part for part in re.split(r"[^A-Za-z0-9]+", str(value or "").lower()) if part]
        if parts and all(part in release_tokens for part in parts):
            matches.append(key)
    return matches


def _score_from_matches(video, matches):
    kind = (video or {}).get("kind")
    if kind == "movie":
        if "title" in matches and "year" in matches:
            return 100
        if "title" in matches:
            return 90
        return 60
    if kind == "episode":
        if "series" in matches and "episode" in matches:
            return 95
        if "series" in matches:
            return 85
        return 60
    return 60


def compute_score(video, candidate_title):
    return _score_from_matches(video, derive_matches(video, candidate_title))


def _alpha3_for_language(language):
    if not isinstance(language, dict):
        return None
    alpha3 = (language.get("alpha3") or "").lower()
    if alpha3:
        return alpha3
    alpha2 = (language.get("alpha2") or "").lower()
    return _ALPHA2_TO_ALPHA3.get(alpha2)


def _language_spec(language):
    if isinstance(language, str):
        raw = language.strip().replace("_", "-")
        parts = raw.split("-") if raw else []
        alpha3 = _alpha3_for_language({"alpha3": parts[0]} if parts else {})
        country = parts[1].upper() if len(parts) > 1 and len(parts[1]) == 2 else None
        script = parts[1].title() if len(parts) > 1 and len(parts[1]) == 4 else None
        if alpha3 == "zho" and not country:
            if script == "Hant":
                country = "TW"
            elif script == "Hans":
                country = "CN"
        return alpha3, country
    if not isinstance(language, dict):
        return None, None
    alpha3 = _alpha3_for_language(language)
    country = language.get("country_alpha2") or language.get("country") or language.get("region")
    country = str(country).strip().upper() if country else None
    script = str(language.get("script") or "").strip().title() or None
    if alpha3 == "zho" and not country:
        if script == "Hant":
            country = "TW"
        elif script == "Hans":
            country = "CN"
    return alpha3, country


def _requested_languages(languages):
    requested = []
    seen = set()
    for lang in languages or []:
        alpha3, country = _language_spec(lang)
        if not alpha3:
            continue
        key = (alpha3, country)
        if key not in seen:
            seen.add(key)
            requested.append(key)
    return requested


def _variant_matches_request(entry, alpha3, country):
    if alpha3 != "zho" or not country:
        return True
    variants = set(entry.get("chinese_variants") or [])
    if not variants:
        return True
    if country in ("TW", "HK"):
        return "TW" in variants
    if country == "CN":
        return "CN" in variants
    return True


def _alpha2_for_alpha3(alpha3):
    return _ALPHA3_TO_ALPHA2.get(alpha3)


def _sleep(config):
    delay_ms = _safe_int((config or {}).get("request_delay_ms", 0))
    if delay_ms and delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


class SubHDProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
            _SubHDRedirectHandler(),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        _validate_http_url(url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_GET_BYTES + 1)
        if len(body) > MAX_GET_BYTES:
            raise ValueError(f"subhd response exceeded {MAX_GET_BYTES} bytes")
        return body

    def _http_post_json(self, url, payload, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        _validate_http_url(url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
        }
        if referer:
            headers["Referer"] = referer
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                body = response.read(MAX_POST_BYTES + 1)
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                if exc.code in (403, 429):
                    err_body = exc.read(MAX_ERROR_BYTES)
            except Exception:
                err_body = b""
            finally:
                exc.close()
            _raise_if_gated(err_body)
            raise
        if len(body) > MAX_POST_BYTES:
            raise ValueError(f"subhd API response exceeded {MAX_POST_BYTES} bytes")
        return body

    def search(self, video, languages, config):
        config = dict(config or {})
        base_url = _resolve_base_url(config)
        requested = _requested_languages(languages)
        if not requested:
            return []
        requested_alpha3 = {alpha3 for alpha3, _country in requested}
        results_by_key = {}
        detail_cache = {}
        primary_matched = False
        title_searches = 0
        stop_on_error = False
        for index, (title_name, queries) in enumerate(_title_query_groups(video)):
            if index > 0:
                if stop_on_error:
                    break
                if primary_matched and title_searches >= MAX_MERGED_TITLE_SEARCHES:
                    break
                if title_searches >= MAX_FALLBACK_TITLE_SEARCHES:
                    break
            title_had_hits, stop_on_error = self._search_title_group(
                video=video,
                title_name=title_name,
                queries=queries,
                base_url=base_url,
                requested=requested,
                requested_alpha3=requested_alpha3,
                config=config,
                detail_cache=detail_cache,
                results_by_key=results_by_key,
            )
            title_searches += 1
            if stop_on_error:
                break
            if index == 0:
                primary_matched = title_had_hits
            elif primary_matched or title_had_hits:
                break
        return sorted(results_by_key.values(), key=lambda item: item["score"], reverse=True)

    def _search_title_group(
        self,
        video,
        title_name,
        queries,
        base_url,
        requested,
        requested_alpha3,
        config,
        detail_cache,
        results_by_key,
    ):
        title_had_hits = False
        stop_on_error = False
        for query in queries:
            url = f"{base_url}/search/{urllib.parse.quote(query, safe='')}"
            _sleep(config)
            try:
                rows = parse_search_results(self._http_get(url), base_url=base_url)
            except Exception as error:
                if results_by_key:
                    if isinstance(error, urllib.error.HTTPError):
                        error.close()
                    logger.warning(
                        "SubHD complementary search for %r failed (%s); keeping primary hits",
                        title_name,
                        error,
                    )
                    return title_had_hits, True
                raise
            for row in rows[:MAX_CANDIDATES_PER_QUERY]:
                if row["languages"] and not any(lang in requested_alpha3 for lang in row["languages"]):
                    continue
                if not any(
                    alpha3 in row["languages"] and _variant_matches_request(row, alpha3, country)
                    for alpha3, country in requested
                ) and row["languages"]:
                    continue
                detail_key = row["subtitle_id"] or row["detail_url"]
                if detail_key in detail_cache:
                    detail = detail_cache[detail_key]
                else:
                    _sleep(config)
                    try:
                        detail = parse_detail_page(
                            self._http_get(row["detail_url"], referer=url),
                            row["detail_url"],
                        )
                    except urllib.error.HTTPError as error:
                        if error.code == 429:
                            if results_by_key:
                                error.close()
                                logger.warning(
                                    "SubHD detail fetch rate-limited (%s); keeping collected hits",
                                    error.code,
                                )
                                stop_on_error = True
                                break
                            raise
                        error.close()
                        continue
                    except Exception:
                        continue
                    detail_cache[detail_key] = detail
                merged = dict(row)
                card_title = row.get("media_title")
                merged.update({key: value for key, value in detail.items() if value})
                if card_title and card_title != merged.get("media_title"):
                    merged["search_media_title"] = card_title
                usable = [
                    (alpha3, country)
                    for alpha3, country in requested
                    if alpha3 in merged.get("languages", [])
                    and _variant_matches_request(merged, alpha3, country)
                ]
                if not usable:
                    continue
                title_had_hits = True
                for alpha3, country in usable:
                    key = (merged["subtitle_id"] or merged["detail_url"], alpha3, country)
                    candidate = self._result(video, merged, alpha3, country_alpha2=country)
                    _merge_subhd_result(results_by_key, key, candidate, video)
            if title_had_hits or stop_on_error:
                break
        return title_had_hits, stop_on_error

    def _result(self, video, entry, alpha3, country_alpha2=None):
        alpha2 = _alpha2_for_alpha3(alpha3)
        title_parts = [entry.get("search_media_title", ""), entry.get("media_title", ""), entry.get("release_info", "")]
        candidate_title = " ".join(part for part in title_parts if part)
        matches = derive_matches(video, candidate_title)
        score = _score_from_matches(video, matches)
        subtitle_id = entry["subtitle_id"]
        fmt = entry.get("format") or "srt"
        language = {
            "alpha3": alpha3,
            "alpha2": alpha2,
            "hi": False,
            "forced": False,
        }
        if country_alpha2:
            language["country_alpha2"] = country_alpha2
        result_id = f"subhd-{subtitle_id}-{alpha3}-{country_alpha2}" if country_alpha2 else f"subhd-{subtitle_id}-{alpha3}"
        provider_payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": subtitle_id,
            "detail_url": entry["detail_url"],
            "language": alpha3,
            "format": fmt,
            "release_info": entry.get("release_info"),
            "season": _safe_int((video or {}).get("season")),
            "episode": _safe_int((video or {}).get("episode")),
        }
        if country_alpha2:
            provider_payload["country_alpha2"] = country_alpha2
        return {
            "provider": PROVIDER_ID,
            "id": result_id,
            "language": language,
            "release_info": entry.get("release_info") or entry.get("media_title"),
            "filename": f"subhd.{subtitle_id}.{alpha2}.{fmt}",
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": entry["detail_url"],
            "display": {
                "source": "subhd",
                "title": entry.get("media_title"),
                "release": entry.get("release_info"),
                "detail_url": entry["detail_url"],
                "downloads": entry.get("download_count", 0),
            },
            "provider_payload": provider_payload,
        }

    @staticmethod
    def _solve_turnstile(page_url, sitekey, config):
        endpoint = str((config or {}).get("flaresolverr_url") or "").strip()
        if not endpoint:
            raise _solver_failure("no solver is set up")
        _validate_http_url(endpoint)
        timeout_ms = _safe_int((config or {}).get("flaresolverr_timeout_ms")) or DEFAULT_SOLVER_TIMEOUT_MS
        timeout_ms = min(max(timeout_ms, MIN_SOLVER_TIMEOUT_MS), MAX_SOLVER_TIMEOUT_MS)
        payload = {
            "cmd": "turnstile.solve",
            "url": page_url,
            "sitekey": sitekey,
            "action": "download",
            "maxTimeout": timeout_ms,
        }
        request = urllib.request.Request(
            endpoint, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
        )
        failed = None
        try:
            with urllib.request.build_opener(_NoRedirect()).open(
                request, timeout=timeout_ms / 1000 + SOLVER_GRACE_SECONDS
            ) as response:
                body = response.read(MAX_POST_BYTES)
        except urllib.error.HTTPError as exc:
            with exc:
                body = exc.read(MAX_ERROR_BYTES)
            failed = f"the solver failed with HTTP {exc.code}"
        except (OSError, http.client.HTTPException) as exc:
            raise _solver_failure(f"the solver could not be reached ({type(exc).__name__})") from exc
        try:
            answer = json.loads(_decode(body))
        except json.JSONDecodeError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        solution = answer.get("solution")
        token = solution.get("turnstile_token") if isinstance(solution, dict) else None
        if not failed and answer.get("status") == "ok" and isinstance(token, str) and token:
            return token
        reason = failed or "the solver returned no token"
        raise _solver_failure(f"{reason}: {answer['message']}" if answer.get("message") else reason)

    def download(self, provider_payload, language, config):
        base_url = _resolve_base_url(config)
        payload = provider_payload or {}
        subtitle_id = payload.get("subtitle_id")
        detail_url = payload.get("detail_url")
        if not subtitle_id or not detail_url:
            raise ValueError("subhd download requires subtitle_id and detail_url")
        if not isinstance(subtitle_id, str) or not _SUBTITLE_ID_RE.fullmatch(subtitle_id):
            raise ValueError("subhd download received an invalid subtitle_id")
        _require_same_origin(detail_url, base_url)
        prepare_url = f"{base_url}/api/sub/prepare-download"
        down_url = f"{base_url}/api/sub/down"
        # /down/{sid} answers 403 unless prepare-download issued it first, and the
        # issued temp page must be fetched once before /api/sub/down accepts its sid.
        self._http_get(detail_url)
        temp_url = parse_prepare_download_response(
            self._http_post_json(prepare_url, {"sid": subtitle_id}, referer=detail_url),
            base_url=base_url,
        )
        temp_page = self._http_get(temp_url, referer=detail_url)
        down_payload = {"sid": parse_temp_page_sid(temp_page, temp_url)}
        sitekey = parse_turnstile_sitekey(temp_page)
        if sitekey:
            down_payload["turnstileToken"] = self._solve_turnstile(temp_url, sitekey, config)
            down_payload["timeZone"] = "UTC"
        try:
            down_body = self._http_post_json(down_url, down_payload, referer=temp_url)
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                if exc.code in (403, 429):
                    err_body = exc.read(MAX_ERROR_BYTES)
            except Exception:
                err_body = b""
            finally:
                exc.close()
            _raise_if_gated(err_body)
            raise
        final_url = parse_download_response(down_body)
        body = self._http_get(final_url, referer=temp_url)
        if _is_archive_body(body):
            # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back
            # to the host, which extracts the member and detects encoding. subhd serves
            # zip archives, so list it cheaply with stdlib zipfile to keep our member
            # selection; for the rare rar/7z body let the host pick by episode.
            result = {
                "archive_b64": _base64.b64encode(body).decode("ascii"),
                "archive_sha256": _hashlib.sha256(body).hexdigest(),
            }
            if zipfile.is_zipfile(io.BytesIO(body)):
                effective_language = language or {
                    "alpha3": payload.get("language"),
                    "country_alpha2": payload.get("country_alpha2"),
                }
                result["member"] = _select_archive_member(
                    body,
                    language=effective_language,
                    episode=payload.get("episode"),
                    season=payload.get("season"),
                )
            else:
                season = _safe_int(payload.get("season"))
                episode = _safe_int(payload.get("episode"))
                if season is not None:
                    result["season"] = season
                if episode is not None:
                    result["episode"] = episode
            return result
        if body and (
            body.startswith(b"PG")
            or urllib.parse.urlparse(final_url).path.lower().endswith(".sup")
        ):
            raise ValueError("subhd downloaded unsupported SUP/PGS subtitle")
        fmt = _format_from_url(final_url, payload.get("format"))
        return _content_payload(body, fmt)


def _merge_subhd_result(results_by_key, key, candidate, video):
    prev = results_by_key.get(key)
    if prev is None:
        results_by_key[key] = candidate
        return
    cand_key = (candidate["score"], len(candidate["matches"]), (candidate.get("display") or {}).get("downloads", 0))
    prev_key = (prev["score"], len(prev["matches"]), (prev.get("display") or {}).get("downloads", 0))
    best = candidate if cand_key > prev_key else prev
    matches = list(dict.fromkeys([*best["matches"], *prev["matches"], *candidate["matches"]]))
    score = max(prev["score"], candidate["score"], _score_from_matches(video, matches))
    results_by_key[key] = {**best, "matches": matches, "score": score, "score_without_hash": score}


def _format_from_url(url, fallback=None):
    suffix = urllib.parse.urlparse(url or "").path.rsplit(".", 1)[-1].lower()
    if suffix in {"srt", "ass", "ssa", "vtt", "sub"}:
        return suffix
    return (fallback or "srt").lower()


def _is_archive_body(body):
    if not body:
        return False
    return (
        zipfile.is_zipfile(io.BytesIO(body))
        or body.startswith(b"Rar!")
        or body.startswith(b"7z\xbc\xaf\x27\x1c")
    )


def _has_keyword(name, keywords):
    for kw in keywords:
        if kw.isascii() and kw.isalnum():
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", name):
                return True
        elif kw in name:
            return True
    return False


def _safe_int(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _safe_int(item)
            if parsed is not None:
                return parsed
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


_SUBHD_MULTI_SEASON_RE = re.compile(
    r"(?<![a-z0-9])(?:season[\s._-]{0,4}|s)0*\d{1,2}\s{0,4}[-~+]\s{0,4}(?:(?:season[\s._-]{0,4}|s)0*)?\d{1,2}(?![a-z0-9])",
    re.IGNORECASE,
)


_SUBHD_SXE_RE = re.compile(
    r"(?:(?<![a-z0-9])s|(?<=[a-z])(?-i:S))0*(\d{1,2})[\s._-]*e(\d{1,3})(?!\d)",
    re.IGNORECASE,
)


def _explicit_member_season(name):
    """Return an explicit season number from a filename or enclosing directory, or None."""
    parts = [part for part in (name or "").replace("\\", "/").split("/") if part]
    for segment in reversed(parts):
        if _SUBHD_MULTI_SEASON_RE.search(segment):
            continue
        sxe = _SUBHD_SXE_RE.search(segment)
        if sxe:
            return int(sxe.group(1))
        season_match = re.search(
            r"(?<![a-z0-9])(?:season[\s._-]{0,4}|s)0*(\d{1,2})(?![a-z0-9])",
            segment,
            re.IGNORECASE,
        )
        if season_match:
            return int(season_match.group(1))
    return None


def _score_archive_member(name, alpha3=None, country=None, target_episode=None, target_season=None):
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    lower_name = name.lower()
    score = 0

    if target_episode is not None:
        sxe_matches = list(_SUBHD_SXE_RE.finditer(basename))
        explicit_season = _explicit_member_season(name)
        if sxe_matches:
            if any(
                int(match.group(2)) == target_episode
                and (target_season is None or int(match.group(1)) == target_season)
                for match in sxe_matches
            ):
                score += 50
            else:
                score -= 100
        elif target_season is not None and explicit_season is not None and explicit_season != target_season:
            score -= 100
        else:
            ep_only_patterns = (
                rf"(?<![a-z0-9])ep?0*{target_episode}(?!\d)",
                rf"\u7b2c0*{target_episode}[\u96c6\u8bdd\u8a71\u671f]",
                rf"\[0*{target_episode}(?:v\d+)?\]",
            )
            if any(re.search(pat, basename, re.IGNORECASE) for pat in ep_only_patterns):
                score += 50
            else:
                other_ep = re.search(r"(?<![a-z0-9])ep?(\d{1,3})(?!\d)", basename, re.IGNORECASE)
                other_cn = re.search(r"\u7b2c(\d{1,3})[\u96c6\u8bdd\u8a71\u671f]", basename)
                if other_ep and int(other_ep.group(1)) != target_episode:
                    score -= 100
                elif other_cn and int(other_cn.group(1)) != target_episode:
                    score -= 100

    chs_keywords = ["\u7b80", "\u7c21", "chs", "chn", "gb", "gbk", "gb2312", "gb18030", "sc", "zh-cn", "zh-hans", "hans"]
    cht_keywords = ["\u7e41", "cht", "twn", "big5", "tc", "zh-tw", "zh-hk", "zh-hant", "hant"]
    if alpha3 == "zho" and (country == "CN" or not country):
        if _has_keyword(lower_name, chs_keywords):
            score += 15
        if _has_keyword(lower_name, ["\u4e2d\u82f1", "\u7b80\u82f1", "\u53cc\u8bed", "\u96d9\u8a9e"]):
            score += 10
        if _has_keyword(lower_name, cht_keywords) and not _has_keyword(lower_name, chs_keywords):
            score -= 10
    elif alpha3 == "zho" and country in ("TW", "HK"):
        if _has_keyword(lower_name, cht_keywords):
            score += 15
        if _has_keyword(lower_name, ["\u7e41\u82f1", "\u53cc\u8bed", "\u96d9\u8a9e"]):
            score += 10
        if _has_keyword(lower_name, chs_keywords) and not _has_keyword(lower_name, cht_keywords):
            score -= 10
    elif alpha3 == "eng":
        if _has_keyword(lower_name, ["eng", "en", "english", "\u82f1\u6587", "\u82f1\u8bed"]):
            score += 15
        if _has_keyword(lower_name, ["\u53cc\u8bed", "\u96d9\u8a9e", "\u4e2d\u82f1", "\u7b80\u82f1", "\u7e41\u82f1"]):
            score += 10

    return score


def _select_archive_member(body, language=None, episode=None, season=None):
    requested_forced = isinstance(language, dict) and bool(language.get("forced"))
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        entries = archive.namelist()
        idx_stems = {
            entry.replace("\\", "/").rsplit(".", 1)[0].casefold()
            for entry in entries
            if not entry.replace("\\", "/").endswith("/")
            and entry.lower().endswith(".idx")
        }
        names = []
        for name in entries:
            norm = name.replace("\\", "/")
            parts = [part for part in norm.split("/") if part]
            if (
                norm.endswith("/")
                or not parts
                or any(part == "__MACOSX" or part.startswith(".") for part in parts)
                or not norm.lower().endswith(SUBTITLE_EXTENSIONS)
            ):
                continue
            if norm.lower().endswith(".sub") and norm.rsplit(".", 1)[0].casefold() in idx_stems:
                continue
            if not requested_forced and _FORCED_MEMBER_RE.search(parts[-1]):
                continue
            names.append(name)
    if not names:
        raise ValueError("subhd archive contained no subtitle files")
    alpha3, country = _language_spec(language)
    target_episode = _safe_int(episode)
    target_season = _safe_int(season)
    scored = [
        (
            _score_archive_member(
                name,
                alpha3=alpha3,
                country=country,
                target_episode=target_episode,
                target_season=target_season,
            ),
            name,
        )
        for name in names
    ]
    scored.sort(key=lambda item: (-item[0], not item[1].lower().endswith(".srt"), len(item[1]), item[1].lower()))
    best_score, best_name = scored[0]
    if target_episode is not None and best_score <= -50:
        raise ValueError("subhd archive contained no subtitle matching requested episode")
    return best_name


def _content_payload(body, fmt):
    if not body:
        raise ValueError("subhd downloaded empty subtitle")
    if _is_html_body(body):
        raise ValueError("subhd returned an HTML/error page instead of a subtitle")
    return {
        "content_b64": _base64.b64encode(body).decode("ascii"),
        "content_sha256": _hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": False,
    }


def _is_html_body(body):
    head = body[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or b"<body" in head
        or b"<head" in head
    )


def _content_type(fmt):
    if fmt in {"ass", "ssa"}:
        return "text/x-ssa"
    if fmt == "vtt":
        return "text/vtt"
    if fmt == "sub":
        return "text/plain"
    return "application/x-subrip"
