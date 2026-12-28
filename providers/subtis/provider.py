"""Subtis v2 provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import io
import json
import logging
import os
import re
import socket
import struct
import zipfile
from urllib import error, parse, request

logger = logging.getLogger(__name__)

PROVIDER_ID = "subtis"
API_BASE_URL = "https://api.subt.is/v2"
API_BASE = API_BASE_URL
SITE_URL = "https://subtis.io"
CLIENT_NAME = "bazarr"
CLIENT_VERSION = "2.0.0"
USER_AGENT = f"Bazarr/Subtis/{CLIENT_VERSION}"
SRT_MEDIA_TYPE = "application/x-subrip"
MATCH_METHODS = ("oshash", "filebytes", "filename")
OSHASH_PATTERN = re.compile(r"[0-9a-f]{16}")
IMDB_ID_PATTERN = re.compile(r"tt[0-9]{7,10}")

FOUND = "found"
NONE = "none"
UNAVAILABLE = "unavailable"

_SUPPORTED_MEDIA = {"movie"}
_DEFAULT_TIMEOUT = 20
_DOWNLOAD_TIMEOUT = 30
_MAX_JSON_BYTES = 2 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
_ARCHIVE_SIGNATURES = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
_RELEASE_TOKEN_RE = re.compile(r"[a-z0-9]+")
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


class ServiceUnavailable(RuntimeError):
    """The Subtis API is unreachable or returned an unexpected response."""


def _validate_subtis_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise ValueError("Subtis URL must use an allowed HTTPS host")
    try:
        parsed = parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Subtis URL must use an allowed HTTPS host") from exc
    host = (parsed.hostname or "").lower()
    allowed_host = host == "subt.is" or host.endswith(".subt.is")
    if (
        parsed.scheme.lower() != "https"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or not allowed_host
    ):
        raise ValueError("Subtis URL must use an allowed HTTPS host")
    return raw


class _NoRedirectHandler(request.HTTPRedirectHandler):
    """Refuse all 3xx redirects so the API never steers requests elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


class SubtisHttpClient:
    def __init__(self, timeout=_DEFAULT_TIMEOUT, download_timeout=_DOWNLOAD_TIMEOUT):
        self.timeout = int(timeout)
        self.download_timeout = int(download_timeout)
        self._opener = request.build_opener(_NoRedirectHandler())

    def get(self, url, *, timeout=None, max_bytes=_MAX_JSON_BYTES, accept=None):
        safe_url = _validate_subtis_url(url)
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        req = request.Request(safe_url, headers=headers)
        effective_timeout = self.timeout if timeout is None else timeout
        try:
            with self._opener.open(req, timeout=effective_timeout) as response:
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ValueError("Subtis response exceeded size limit")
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
            raise TimeoutError("Subtis request timed out") from None
        except error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError("Subtis request timed out") from None
            raise ServiceUnavailable("Network error") from None
        except OSError:
            raise ServiceUnavailable("Network error") from None


def api_error_message(body):
    """Return the string `message` from an API JSON error object, or None."""
    try:
        parsed = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    message = parsed.get("message") if isinstance(parsed, dict) else None
    return message if isinstance(message, str) else None


def read_answer(status, body, found):
    """Classify a /v2 API response into FOUND, NONE, or UNAVAILABLE."""
    if 200 <= status < 300:
        if found is not None:
            return FOUND, found
        return UNAVAILABLE, f"Unexpected answer (HTTP {status})"
    if status in (400, 404):
        message = api_error_message(body)
        if message is not None:
            return NONE, message
    return UNAVAILABLE, f"HTTP {status}"


def download_link(torrent_id, subtitle_id, api_base=API_BASE_URL):
    """Return the canonical v2 pair download link."""
    return f"{api_base}/torrents/{torrent_id}/subtitles/{subtitle_id}/download"


def parse_match(body, api_base=API_BASE_URL):
    """Validate and parse a /v2/subtitles/match response body, or return None."""
    try:
        match = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(match, dict):
        return None
    torrent_id = match.get("torrent_id")
    subtitle_id = match.get("subtitle_id")
    releases = match.get("releases", [])
    link = match.get("subtitle_link")
    if (
        type(torrent_id) is int
        and torrent_id > 0
        and type(subtitle_id) is int
        and subtitle_id > 0
        and match.get("matched_by") in MATCH_METHODS
        and match.get("file_extension", "srt") == "srt"
        and isinstance(match.get("imdb_id", ""), str)
        and isinstance(releases, list)
        and all(isinstance(release, str) for release in releases)
        and link == download_link(torrent_id, subtitle_id, api_base)
    ):
        return match
    return None


def read_match(status, body, api_base=API_BASE_URL):
    """Classify a /v2/subtitles/match answer."""
    found = parse_match(body, api_base) if 200 <= status < 300 else None
    return read_answer(status, body, found)


def media_type(content_type):
    """Return the lowercased MIME media type without parameters."""
    return str(content_type or "").split(";", 1)[0].strip().lower()


def is_srt(body):
    """Return True when bytes start like a SubRip file rather than HTML or JSON."""
    text = (body or b"").lstrip(b"\xef\xbb\xbf").lstrip()
    return text[:1].isdigit() and b"-->" in text


def read_srt(status, content_type, body):
    """Classify a /v2 download answer serving an SRT payload."""
    served = media_type(content_type) == SRT_MEDIA_TYPE and is_srt(body)
    return read_answer(status, body, body if served else None)


def imdb_id_of(value):
    """Return a validated IMDb id such as `tt0133093`, or None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if IMDB_ID_PATTERN.fullmatch(cleaned) else None


def video_query(
    client,
    client_version,
    filename,
    filebytes=None,
    oshash=None,
    imdb_id=None,
):
    """Build query parameters for /v2/subtitles/match."""
    query = {"filename": filename} if filename else {}
    if type(filebytes) is int and filebytes > 0:
        query["filebytes"] = str(filebytes)
    if isinstance(oshash, str) and OSHASH_PATTERN.fullmatch(oshash.lower()):
        query["oshash"] = oshash.lower()
    movie_imdb = imdb_id_of(imdb_id)
    if movie_imdb is not None:
        query["imdb_id"] = movie_imdb
    query["client"] = client
    query["client_version"] = client_version
    return query


def _language_payload(language):
    payload = dict(language or {}) if isinstance(language, dict) else {"alpha3": str(language or "")}
    alpha3 = str(payload.get("alpha3") or "").strip().lower()
    alpha2 = str(payload.get("alpha2") or "").strip().lower()
    country = str(payload.get("country_alpha2") or payload.get("country") or "").strip().upper()
    if "-" in alpha3:
        base, suffix = alpha3.split("-", 1)
        alpha3 = base
        if not country and len(suffix) == 2:
            country = suffix.upper()
    if not alpha3:
        alpha3 = "spa" if alpha2 == "es" else alpha2
    if alpha3 == "es":
        alpha3 = "spa"
    normalized = {
        "alpha3": alpha3,
        "alpha2": "es" if alpha3 == "spa" else alpha2,
        "hi": bool(payload.get("hi")),
        "forced": bool(payload.get("forced")),
    }
    if country:
        normalized["country_alpha2"] = country
    return normalized


def _select_spanish_language(languages):
    """Return plain Spanish when wanted, else Spanish (MX), or None."""
    matched = []
    for item in languages or []:
        payload = _language_payload(item)
        if payload["hi"] or payload["forced"]:
            continue
        if payload["alpha3"] != "spa" and payload["alpha2"] != "es":
            continue
        country = payload.get("country_alpha2")
        if country in (None, ""):
            return {"alpha3": "spa", "alpha2": "es", "hi": False, "forced": False}
        if country == "MX":
            matched.append(
                {
                    "alpha3": "spa",
                    "alpha2": "es",
                    "country_alpha2": "MX",
                    "hi": False,
                    "forced": False,
                }
            )
    return matched[0] if matched else None


def _filename(video):
    name = (video or {}).get("name") or (video or {}).get("original_name") or (video or {}).get("original_path")
    if name:
        return os.path.basename(str(name))
    title = (video or {}).get("title")
    if not title:
        return ""
    year = (video or {}).get("year")
    return f"{title}.{year}.mkv" if year else f"{title}.mkv"


def _compute_file_hash(path):
    try:
        file_size = os.path.getsize(path)
        if file_size <= 0:
            return None
        chunk_size = min(65536, file_size)
        checksum = file_size
        with open(path, "rb") as handle:
            for offset in (0, max(file_size - chunk_size, 0)):
                handle.seek(offset)
                data = handle.read(chunk_size)
                if len(data) < chunk_size:
                    raise struct.error("file shrank while hashing")
                padding = (8 - (len(data) % 8)) % 8
                if padding:
                    data += b"\0" * padding
                for chunk in struct.iter_unpack("<Q", data):
                    checksum += chunk[0]
        return f"{checksum & 0xFFFFFFFFFFFFFFFF:016x}"
    except (OSError, ValueError, struct.error):
        return None


def _known_video_hash(video):
    hashes = (video or {}).get("hashes") or {}
    if isinstance(hashes, dict):
        for key in ("opensubtitlescom", "opensubtitles", "subtis", "bsplayer"):
            value = hashes.get(key)
            if isinstance(value, str):
                candidate = value.strip().lower()
                if OSHASH_PATTERN.fullmatch(candidate):
                    return candidate
    name = (video or {}).get("name")
    if isinstance(name, str) and name and os.path.exists(name):
        return _compute_file_hash(name)
    return None


def _size(video):
    raw = (video or {}).get("size")
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _tokens(value):
    return _RELEASE_TOKEN_RE.findall(str(value or "").lower())


def _compact(value):
    return "".join(_tokens(value))


def _release_terms(text):
    toks = _tokens(text)
    terms = set(toks)
    for idx in range(len(toks) - 1):
        terms.add(toks[idx] + toks[idx + 1])
    return terms


def _matches_any_release(value, release_term_sets, aliases=None):
    key = _compact(value)
    if not key or not release_term_sets:
        return False
    wanted = aliases.get(key, (key,)) if aliases else (key,)
    return any(any(candidate in terms for candidate in wanted) for terms in release_term_sets)


def _matches(video, match, filename):
    video = video or {}
    matches = []

    def add(field):
        if field not in matches:
            matches.append(field)

    if match.get("matched_by") == "oshash":
        add("hash")

    match_imdb = imdb_id_of(match.get("imdb_id"))
    if match_imdb and match_imdb == imdb_id_of(video.get("imdb_id")):
        add("imdb_id")

    releases = [r for r in (match.get("releases") or []) if isinstance(r, str) and r.strip()]
    release_term_sets = [_release_terms(r) for r in releases]
    filename_tokens = set(_tokens(filename))

    title_tokens = set(_tokens(video.get("title")))
    if title_tokens and (
        any(title_tokens.issubset(terms) for terms in release_term_sets)
        or title_tokens.issubset(filename_tokens)
    ):
        add("title")

    year = video.get("year")
    if year and not isinstance(year, bool):
        year_str = str(year)
        if any(year_str in terms for terms in release_term_sets) or year_str in filename_tokens:
            add("year")

    # Release-specific properties must come strictly from the returned API
    # `releases`, never from the locally submitted filename.
    if _matches_any_release(video.get("resolution"), release_term_sets):
        add("resolution")
    if _matches_any_release(video.get("source"), release_term_sets, _SOURCE_ALIASES):
        add("source")
    if _matches_any_release(video.get("video_codec"), release_term_sets, _VIDEO_CODEC_ALIASES):
        add("video_codec")
    if _matches_any_release(video.get("audio_codec"), release_term_sets):
        add("audio_codec")
    if _matches_any_release(video.get("release_group"), release_term_sets):
        add("release_group")
    return matches


def _score(matches, matched_by):
    if matched_by == "oshash":
        return 100
    base = 75 if matched_by == "filebytes" else 65
    bonus = 0
    if "imdb_id" in matches:
        bonus += 15
    if "title" in matches:
        bonus += 10
    if "year" in matches:
        bonus += 5
    for field in ("resolution", "source", "video_codec", "audio_codec", "release_group"):
        if field in matches:
            bonus += 2
    return min(100, base + bonus)


def _is_archive_body(body):
    return bool(body) and (body.startswith(_ARCHIVE_SIGNATURES) or zipfile.is_zipfile(io.BytesIO(body)))


def _is_html_body(body):
    head = (body or b"")[:1024].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<?xml", b"<!--")) or b"<body" in head or b"<head" in head


def _empty_download_payload(fmt="srt"):
    return {
        "content_b64": "",
        "content_sha256": "",
        "content_type": SRT_MEDIA_TYPE,
        "format": fmt or "srt",
        "encoding": None,
        "empty": True,
    }


def _download_response(status, content_type, body, fmt="srt"):
    if 200 <= status < 300 and _is_archive_body(body):
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
    kind, payload = read_srt(status, content_type, body)
    if kind == NONE:
        logger.debug("Subtis subtitle gone (HTTP %s): %s", status, payload)
        return _empty_download_payload(fmt)
    if kind == UNAVAILABLE:
        if 200 <= status < 300 and _is_html_body(body):
            raise ServiceUnavailable("Subtis returned an HTML error page")
        raise ServiceUnavailable(payload)
    return {
        "content_b64": base64.b64encode(payload).decode("ascii"),
        "content_sha256": hashlib.sha256(payload).hexdigest(),
        "content_type": SRT_MEDIA_TYPE,
        "format": fmt or "srt",
        "encoding": None,
        "empty": False,
    }


class SubtisProvider:
    def __init__(self, http_client=None):
        self.http_client = http_client or SubtisHttpClient()

    def search(self, video, languages, config):
        del config
        video = video or {}
        if video.get("kind") not in _SUPPORTED_MEDIA:
            return []
        language = _select_spanish_language(languages)
        if language is None:
            return []

        filename = _filename(video)
        params = video_query(
            CLIENT_NAME,
            CLIENT_VERSION,
            filename,
            _size(video),
            _known_video_hash(video),
            video.get("imdb_id"),
        )
        match_url = f"{API_BASE_URL}/subtitles/match?{parse.urlencode(params)}"
        status, _content_type, body = self.http_client.get(
            match_url,
            timeout=self.http_client.timeout,
            max_bytes=_MAX_JSON_BYTES,
            accept="application/json",
        )
        kind, match = read_match(status, body)
        if kind == NONE:
            logger.debug("Subtis no subtitle (HTTP %s): %s", status, match)
            return []
        if kind == UNAVAILABLE:
            raise ServiceUnavailable(match)

        subtitle_id = str(match["subtitle_id"])
        torrent_id = match["torrent_id"]
        matched_by = match["matched_by"]
        release_info = ", ".join(match.get("releases") or []) or None
        page_link = f"{SITE_URL}/subtitle/pair/{torrent_id}/{subtitle_id}"
        matches = _matches(video, match, filename)
        score = _score(matches, matched_by)
        score_without_hash = _score([m for m in matches if m != "hash"], "filename" if matched_by == "oshash" else matched_by)
        return [
            {
                "provider": PROVIDER_ID,
                "id": f"subtis-{subtitle_id}",
                "language": language,
                "release_info": release_info,
                "filename": f"subtis.{subtitle_id}.srt",
                "page_link": page_link,
                "matches": matches,
                "score": score,
                "score_without_hash": score_without_hash,
                "score_out_of": 100,
                "hash_verifiable": False,
                "hearing_impaired_verifiable": False,
                "hearing_impaired": False,
                "display": {
                    "source": "api.subt.is",
                    "matched_by": matched_by,
                    "torrent_id": torrent_id,
                    "subtitle_id": match["subtitle_id"],
                    "is_synced": match.get("is_synced"),
                    "release": release_info,
                },
                "provider_payload": {
                    "provider": PROVIDER_ID,
                    "schema": 1,
                    "download_url": match["subtitle_link"],
                    "torrent_id": torrent_id,
                    "subtitle_id": match["subtitle_id"],
                    "matched_by": matched_by,
                    "format": "srt",
                },
            }
        ]

    def download(self, provider_payload, language, config):
        del language, config
        payload = dict(provider_payload or {})
        if payload.get("provider") != PROVIDER_ID:
            raise ValueError("Subtis provider payload has wrong provider")
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("Subtis download_url is required")
        download_url = _validate_subtis_url(download_url)
        status, content_type, body = self.http_client.get(
            download_url,
            timeout=self.http_client.download_timeout,
            max_bytes=_MAX_DOWNLOAD_BYTES,
        )
        return _download_response(
            status,
            content_type,
            body,
            payload.get("format") or "srt",
        )
