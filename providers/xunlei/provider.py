"""Xunlei Oracle Subtitle API provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "xunlei"
API_BASE_URL = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
USER_AGENT = "BazarrProviderHub/1.0"

_SUPPORTED_MEDIA = frozenset({"movie", "episode"})
_SUPPORTED_FORMATS = frozenset({"srt", "ass", "ssa", "vtt"})
_DEFAULT_TIMEOUT = 15
_DOWNLOAD_TIMEOUT = 30
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
_CID_SLICE_BYTES = 0x5000  # 20 KB
_CID_SMALL_FILE_THRESHOLD = 0xF000  # 60 KB
_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
_CID_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_VALID_HOST_RE = re.compile(r"^[a-z0-9.-]+$")
_RELEASE_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SXXEYY_RE = re.compile(r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]*e0*(?P<episode>\d{1,3})(?![a-z0-9])", re.I)
_X_EPISODE_RE = re.compile(r"(?<![a-z0-9])0*(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})(?![a-z0-9])", re.I)
_CN_EPISODE_RE = re.compile(r"\u7b2c\s*0*(?P<episode>\d{1,3})\s*[\u96c6\u8bdd\u8a71]")
_LANG_SPLIT_RE = re.compile(r"[&/,+\u3001]+")

_CONTENT_TYPES = {
    "srt": "application/x-subrip",
    "ass": "text/x-ssa",
    "ssa": "text/x-ssa",
    "vtt": "text/vtt",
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

# Language token mapping from Xunlei's `languages` array entries (after splitting
# bilingual strings such as "简体&英语" or "英语&繁体").
_XUNLEI_LANG_TOKEN_MAP = {
    "\u7b80\u4f53": "chs",
    "\u7b80\u4e2d": "chs",
    "\u7b80\u4f53\u4e2d\u6587": "chs",
    "\u4e2d\u6587": "chs",
    "chs": "chs",
    "gb": "chs",
    "sc": "chs",
    "zh-cn": "chs",
    "zh-hans": "chs",
    "simplified": "chs",
    "simplified chinese": "chs",
    "\u7e41\u4f53": "cht",
    "\u7e41\u9ad4": "cht",
    "\u7e41\u4e2d": "cht",
    "\u7e41\u4f53\u4e2d\u6587": "cht",
    "\u7e41\u9ad4\u4e2d\u6587": "cht",
    "cht": "cht",
    "big5": "cht",
    "tc": "cht",
    "zh-tw": "cht",
    "zh-hant": "cht",
    "traditional": "cht",
    "traditional chinese": "cht",
    "\u82f1\u8bed": "eng",
    "\u82f1\u6587": "eng",
    "\u82f1\u8a9e": "eng",
    "eng": "eng",
    "en": "eng",
    "english": "eng",
}

_NAME_LANG_PATTERNS = (
    ("chs", re.compile(r"(?i)(?<![a-z])(?:chs|chn|gb)(?![a-z])|\u7b80\u4f53|\u7c21\u9ad4|\u7b80\u4e2d|\u7b80\u82f1|\u4e2d\u82f1")),
    ("cht", re.compile(r"(?i)(?<![a-z])(?:cht|twn|big5)(?![a-z])|\u7e41\u4f53|\u7e41\u9ad4|\u7e41\u4e2d|\u7e41\u82f1|\u82f1\u7e41")),
    ("eng", re.compile(r"(?i)(?<![a-z])(?:eng|english)(?![a-z])|\u82f1\u8bed|\u82f1\u6587|\u4e2d\u82f1|\u7b80\u82f1|\u7e41\u82f1|\u82f1\u7e41")),
)


class ServiceUnavailable(RuntimeError):
    """The Xunlei Oracle Subtitle API is unreachable or returned an unexpected response."""


def _validate_xunlei_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Xunlei URL must use an allowed HTTPS host")
    try:
        parsed = parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Xunlei URL must use an allowed HTTPS host") from exc
    host = (parsed.hostname or "").lower()
    valid_host_syntax = (
        bool(host)
        and bool(_VALID_HOST_RE.fullmatch(host))
        and not host.startswith(".")
        and not host.endswith(".")
        and ".." not in host
    )
    allowed_host = valid_host_syntax and (
        host == "api-shoulei-ssl.xunlei.com"
        or host == "subtitle.v.geilijiasu.com"
        or host.endswith(".geilijiasu.com")
    )
    if (
        parsed.scheme.lower() != "https"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not allowed_host
    ):
        raise ValueError("Xunlei URL must use an allowed HTTPS host")
    return raw


class _XunleiRedirectGuard(request.HTTPRedirectHandler):
    """Follow redirects only within allowed Xunlei HTTPS hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _validate_xunlei_url(parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


class XunleiHttpClient:
    def __init__(self, timeout=_DEFAULT_TIMEOUT, download_timeout=_DOWNLOAD_TIMEOUT):
        self.timeout = int(timeout)
        self.download_timeout = int(download_timeout)
        self._opener = request.build_opener(_XunleiRedirectGuard())

    def get(self, url, *, timeout=None, max_bytes=_MAX_JSON_BYTES, accept=None):
        safe_url = _validate_xunlei_url(url)
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        req = request.Request(safe_url, headers=headers)
        effective_timeout = self.timeout if timeout is None else timeout
        try:
            with self._opener.open(req, timeout=effective_timeout) as response:
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("Xunlei response exceeded size limit")
                content_type = response.headers.get("Content-Type", "") if response.headers else ""
                return int(response.status), content_type, body
        except error.HTTPError as exc:
            try:
                status = int(exc.code)
                content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
                err_limit = min(max_bytes, _MAX_JSON_BYTES)
                body = exc.read(err_limit)
            finally:
                exc.close()
            return status, content_type, body
        except (socket.timeout, TimeoutError):
            raise TimeoutError("Xunlei request timed out") from None
        except error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError("Xunlei request timed out") from None
            raise ServiceUnavailable("Network error") from None
        except OSError:
            raise ServiceUnavailable("Network error") from None


def compute_xunlei_cid(path):
    """Compute Xunlei CID (uppercase SHA-1 over head/mid/tail 20KB slices, or whole file if < 60KB)."""
    if not path or not isinstance(path, str):
        return None
    try:
        file_size = os.path.getsize(path)
        if file_size <= 0:
            return None
        digest = hashlib.sha1(usedforsecurity=False)
        with open(path, "rb") as handle:
            if file_size < _CID_SMALL_FILE_THRESHOLD:
                data = handle.read(file_size)
                if len(data) != file_size:
                    return None
                digest.update(data)
            else:
                for offset in (0, file_size // 3, file_size - _CID_SLICE_BYTES):
                    handle.seek(offset)
                    chunk = handle.read(_CID_SLICE_BYTES)
                    if len(chunk) != _CID_SLICE_BYTES:
                        return None
                    digest.update(chunk)
        return digest.hexdigest().upper()
    except OSError:
        return None


def _existing_video_path(video):
    for key in ("name", "path", "original_path", "original_name"):
        value = (video or {}).get(key)
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned and os.path.isfile(cleaned):
                return cleaned
    return None


def extract_video_cid(video):
    """Return a validated 40-hex uppercase Xunlei CID from hashes or local file."""
    hashes = (video or {}).get("hashes") or {}
    if isinstance(hashes, dict):
        raw = hashes.get("xunlei")
        if isinstance(raw, str):
            cleaned = raw.strip()
            if _CID_HEX_RE.fullmatch(cleaned):
                return cleaned.upper()
    return compute_xunlei_cid(_existing_video_path(video))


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


def build_name_queries(video):
    """Build ordered `name` fallback queries for movies and episodes."""
    video = video or {}
    kind = video.get("kind")
    queries = []

    def add(value):
        cleaned = str(value or "").strip()
        if cleaned and cleaned not in queries:
            queries.append(cleaned)

    for key in ("name", "original_name", "original_path", "path"):
        raw = video.get(key)
        if isinstance(raw, str) and raw.strip():
            add(os.path.basename(raw.strip()))
            break

    if kind == "episode":
        series = _coerce_text(video.get("series")).strip()
        season = _coerce_int(video.get("season"))
        episode = _coerce_int(video.get("episode"))
        if series and season is not None and episode is not None:
            add(f"{series}.S{season:02d}E{episode:02d}")
        elif series:
            add(series)
    elif kind == "movie":
        title = _coerce_text(video.get("title")).strip()
        year = _coerce_int(video.get("year"))
        if title and year:
            add(f"{title}.{year}")
        if title:
            add(title)

    return queries[:2]


def _normalize_requested_languages(languages):
    """Return list of supported requested language dicts, skipping HI-only and forced-only."""
    requested = []
    seen = set()
    for item in languages or []:
        payload = dict(item) if isinstance(item, dict) else {"alpha3": str(item or "")}
        if payload.get("hi") or payload.get("forced"):
            continue
        alpha3 = str(payload.get("alpha3") or "").strip().lower()
        alpha2 = str(payload.get("alpha2") or "").strip().lower()
        country = str(payload.get("country_alpha2") or payload.get("country") or "").strip().upper()
        script = str(payload.get("script") or "").strip().lower()
        if "-" in alpha3:
            base, suffix = alpha3.split("-", 1)
            alpha3 = base
            if not country and len(suffix) == 2:
                country = suffix.upper()
        if alpha3 in ("chi", "zh", "cmn") or alpha2 == "zh":
            alpha3 = "zho"
        elif alpha3 == "en" or alpha2 == "en":
            alpha3 = "eng"

        if alpha3 == "eng":
            lang_key = "eng"
            out = {"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False}
        elif alpha3 == "zho":
            if country in ("TW", "HK", "MO") or script in ("hant", "traditional"):
                lang_key = "cht"
                out = {
                    "alpha3": "zho",
                    "alpha2": "zh",
                    "country_alpha2": "TW",
                    "hi": False,
                    "forced": False,
                }
            else:
                lang_key = "chs"
                out = {"alpha3": "zho", "alpha2": "zh", "hi": False, "forced": False}
                if country == "CN":
                    out["country_alpha2"] = "CN"
        else:
            continue

        dedupe_key = (lang_key, out.get("country_alpha2"))
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            requested.append((lang_key, out))
    return requested


def parse_item_languages(item):
    """Extract canonical language codes (chs, cht, eng) and bilingual flag from a Xunlei row."""
    raw_langs = item.get("languages")
    codes = []
    bilingual = False

    if isinstance(raw_langs, list):
        parts = []
        for entry in raw_langs:
            if not isinstance(entry, str):
                continue
            cleaned = entry.strip()
            if not cleaned:
                continue
            if "&" in cleaned or "/" in cleaned or "+" in cleaned:
                bilingual = True
            for piece in _LANG_SPLIT_RE.split(cleaned):
                token = piece.strip().lower()
                if token:
                    parts.append(token)
        for token in parts:
            mapped = _XUNLEI_LANG_TOKEN_MAP.get(token)
            if mapped and mapped not in codes:
                codes.append(mapped)

    if not codes:
        combined = f"{item.get('simple_name') or ''} {item.get('name') or ''}"
        for code, pattern in _NAME_LANG_PATTERNS:
            if pattern.search(combined) and code not in codes:
                codes.append(code)
        if len(codes) > 1 or "\u53cc\u8bed" in combined or "\u96d9\u8a9e" in combined:
            bilingual = True
    elif len(codes) > 1:
        bilingual = True

    return codes, bilingual


def _subtitle_format(item):
    raw_ext = str(item.get("ext") or "").strip().lower().lstrip(".")
    if raw_ext in _SUPPORTED_FORMATS:
        return raw_ext
    for field in ("url", "name"):
        text = str(item.get(field) or "").strip()
        if not text:
            continue
        path = parse.urlsplit(text).path if "://" in text else text
        _, ext = os.path.splitext(path)
        cleaned = ext.lstrip(".").lower()
        if cleaned in _SUPPORTED_FORMATS:
            return cleaned
    return None


def parse_search_response(body):
    """Parse a Xunlei Oracle JSON response body into a list of valid subtitle item dicts."""
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable("Xunlei returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ServiceUnavailable("Xunlei returned unexpected JSON shape")
    code = payload.get("code")
    if code not in (0, None):
        raise ServiceUnavailable(f"Xunlei API error code {code}")
    data = payload.get("data")
    if data is None:
        return []
    if not isinstance(data, list):
        raise ServiceUnavailable("Xunlei data field is not a list")
    items = []
    for row in data:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        try:
            safe_url = _validate_xunlei_url(url)
        except ValueError:
            continue
        fmt = _subtitle_format(row)
        if fmt is None:
            continue
        items.append({**row, "url": safe_url, "_format": fmt})
    return items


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


def _matches_release_field(value, terms, aliases=None):
    key = _compact(value)
    if not key or not terms:
        return False
    wanted = aliases.get(key, (key,)) if aliases else (key,)
    return any(candidate in terms for candidate in wanted)


def _extract_season_episode_pairs(text):
    pairs = set()
    for match in _SXXEYY_RE.finditer(text):
        pairs.add((int(match.group("season")), int(match.group("episode"))))
    for match in _X_EPISODE_RE.finditer(text):
        pairs.add((int(match.group("season")), int(match.group("episode"))))
    return pairs


def _extract_cn_episodes(text):
    return {int(match.group("episode")) for match in _CN_EPISODE_RE.finditer(text)}


def _names_other_episode(video, text):
    if video.get("kind") != "episode":
        return False
    want_season = _coerce_int(video.get("season"))
    want_episode = _coerce_int(video.get("episode"))
    if want_season is None or want_episode is None:
        return False
    pairs = _extract_season_episode_pairs(text)
    if pairs:
        return (want_season, want_episode) not in pairs
    cn_eps = _extract_cn_episodes(text)
    if cn_eps:
        return want_episode not in cn_eps
    return False


def derive_matches(video, item, matched_by):
    """Derive Bazarr match keys from Xunlei candidate metadata."""
    video = video or {}
    matches = []

    def add(field):
        if field not in matches:
            matches.append(field)

    if matched_by == "cid":
        add("hash")

    name = str(item.get("name") or "")
    simple_name = str(item.get("simple_name") or "")
    combined = f"{name} {simple_name}"
    terms = _release_terms(combined)
    kind = video.get("kind")

    if kind == "movie":
        title_tokens = set(_tokens(video.get("title")))
        if title_tokens and title_tokens.issubset(terms):
            add("title")
        year = _coerce_int(video.get("year"))
        if year is not None and str(year) in terms:
            add("year")
    elif kind == "episode":
        series_tokens = set(_tokens(video.get("series")))
        if series_tokens and series_tokens.issubset(terms):
            add("series")
        want_season = _coerce_int(video.get("season"))
        want_episode = _coerce_int(video.get("episode"))
        pairs = _extract_season_episode_pairs(combined)
        if want_season is not None and want_episode is not None:
            if (want_season, want_episode) in pairs:
                add("season")
                add("episode")
            elif want_episode in _extract_cn_episodes(combined):
                add("episode")

    if _matches_release_field(video.get("resolution"), terms):
        add("resolution")
    if _matches_release_field(video.get("source"), terms, _SOURCE_ALIASES):
        add("source")
    if _matches_release_field(video.get("video_codec"), terms, _VIDEO_CODEC_ALIASES):
        add("video_codec")
    if _matches_release_field(video.get("audio_codec"), terms):
        add("audio_codec")
    if _matches_release_field(video.get("release_group"), terms):
        add("release_group")
    return matches


def compute_score(matches, matched_by, *, bilingual=False, lang_key="chs", api_score=0):
    if matched_by == "cid":
        return 100
    base = 60
    if "title" in matches or "series" in matches:
        base += 12
    if "year" in matches:
        base += 6
    if "season" in matches:
        base += 8
    if "episode" in matches:
        base += 10
    for field in ("resolution", "source", "video_codec", "audio_codec", "release_group"):
        if field in matches:
            base += 2
    if bilingual and lang_key == "eng":
        # Prefer pure English slightly over bilingual Chinese+English when English is requested.
        base -= 3
    if isinstance(api_score, (int, float)) and not isinstance(api_score, bool) and api_score > 0:
        base += min(4, int(api_score))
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


def _download_response(status, body, fmt="srt", episode=None):
    if status == 404:
        return _empty_download_payload(fmt)
    if not 200 <= status < 300:
        raise ServiceUnavailable(f"Xunlei download failed (HTTP {status})")
    if not body or not body.strip():
        raise ServiceUnavailable("Xunlei returned an empty subtitle body")
    if _is_archive_body(body):
        payload = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        if episode is not None:
            payload["episode"] = episode
        return payload
    if _is_html_body(body) or _is_json_error_body(body):
        raise ServiceUnavailable("Xunlei returned a non-subtitle error page")
    clean_fmt = fmt if fmt in _SUPPORTED_FORMATS else "srt"
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _CONTENT_TYPES.get(clean_fmt, _CONTENT_TYPES["srt"]),
        "format": clean_fmt,
        "encoding": None,
        "empty": False,
    }


class XunleiProvider:
    def __init__(self, http_client=None):
        self.http_client = http_client or XunleiHttpClient()

    def _query_api(self, params):
        url = f"{API_BASE_URL}?{parse.urlencode(params)}"
        status, _content_type, body = self.http_client.get(
            url,
            timeout=self.http_client.timeout,
            max_bytes=_MAX_JSON_BYTES,
            accept="application/json",
        )
        if status == 404:
            return []
        if not 200 <= status < 300:
            raise ServiceUnavailable(f"Xunlei search failed (HTTP {status})")
        return parse_search_response(body)

    def _build_candidates(self, video, items, requested, matched_by):
        results = []
        seen = set()
        want_season = _coerce_int(video.get("season")) if video.get("kind") == "episode" else None
        want_episode = _coerce_int(video.get("episode")) if video.get("kind") == "episode" else None

        for item in items:
            name = str(item.get("name") or "").strip()
            simple_name = str(item.get("simple_name") or "").strip()
            combined = f"{name} {simple_name}".strip()
            if _names_other_episode(video, combined):
                continue

            item_langs, bilingual = parse_item_languages(item)
            if not item_langs:
                continue

            fmt = item["_format"]
            sub_cid = str(item.get("cid") or item.get("gcid") or "").strip()
            if not sub_cid:
                sub_cid = hashlib.sha256(item["url"].encode("utf-8")).hexdigest()[:16].upper()

            matches = derive_matches(video, item, matched_by)
            matches_without_hash = [m for m in matches if m != "hash"]
            filename = name or f"{sub_cid}.{fmt}"
            if not filename.lower().endswith(f".{fmt}"):
                filename = f"{filename}.{fmt}"

            for lang_key, lang_payload in requested:
                if lang_key not in item_langs:
                    continue
                dedupe = (sub_cid, lang_key, lang_payload.get("country_alpha2"))
                if dedupe in seen:
                    continue
                seen.add(dedupe)

                score = compute_score(
                    matches,
                    matched_by,
                    bilingual=bilingual,
                    lang_key=lang_key,
                    api_score=item.get("score") or 0,
                )
                score_without_hash = compute_score(
                    matches_without_hash,
                    "name",
                    bilingual=bilingual,
                    lang_key=lang_key,
                    api_score=item.get("score") or 0,
                )
                payload = {
                    "provider": PROVIDER_ID,
                    "schema": 1,
                    "download_url": item["url"],
                    "cid": sub_cid,
                    "format": fmt,
                    "matched_by": matched_by,
                }
                if want_season is not None:
                    payload["season"] = want_season
                if want_episode is not None:
                    payload["episode"] = want_episode

                results.append(
                    {
                        "provider": PROVIDER_ID,
                        "id": f"xunlei-{sub_cid}-{lang_key}",
                        "language": dict(lang_payload),
                        "release_info": name or simple_name or None,
                        "filename": filename,
                        "page_link": None,
                        "matches": list(matches),
                        "score": score,
                        "score_without_hash": score_without_hash,
                        "score_out_of": 100,
                        "hash_verifiable": matched_by == "cid",
                        "hearing_impaired_verifiable": False,
                        "hearing_impaired": False,
                        "display": {
                            "source": "api-shoulei-ssl.xunlei.com",
                            "matched_by": matched_by,
                            "simple_name": simple_name or None,
                            "bilingual": bilingual,
                            "format": fmt,
                            "duration": item.get("duration"),
                        },
                        "provider_payload": payload,
                    }
                )

        return sorted(results, key=lambda row: row["score"], reverse=True)

    def search(self, video, languages, config):
        del config
        video = video or {}
        if video.get("kind") not in _SUPPORTED_MEDIA:
            return []
        requested = _normalize_requested_languages(languages)
        if not requested:
            return []

        cid = extract_video_cid(video)
        if cid:
            items = self._query_api({"cid": cid})
            candidates = self._build_candidates(video, items, requested, matched_by="cid")
            if candidates:
                return candidates

        for query in build_name_queries(video):
            items = self._query_api({"name": query})
            candidates = self._build_candidates(video, items, requested, matched_by="name")
            if candidates:
                return candidates

        return []

    def download(self, provider_payload, language, config):
        del language, config
        payload = dict(provider_payload or {})
        if payload.get("provider") != PROVIDER_ID:
            raise ValueError("Xunlei provider payload has wrong provider")
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("Xunlei download_url is required")
        download_url = _validate_xunlei_url(download_url)
        status, _content_type, body = self.http_client.get(
            download_url,
            timeout=self.http_client.download_timeout,
            max_bytes=_MAX_DOWNLOAD_BYTES,
        )
        return _download_response(
            status,
            body,
            fmt=str(payload.get("format") or "srt").lower(),
            episode=_coerce_int(payload.get("episode")),
        )
