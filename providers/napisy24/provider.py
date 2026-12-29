"""Napisy24 provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import os
import re
import stat
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

PROVIDER_ID = "napisy24"
API_URL = "https://napisy24.pl/run/CheckSubAgent.php"
DEFAULT_USERNAME = "subliminal"
DEFAULT_PASSWORD = "lanimilbus"
USER_AGENT = "BazarrProviderHub/1.0"
HTTP_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 5000
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".txt")
LANGUAGE = {"alpha3": "pol", "alpha2": "pl", "hi": False, "forced": False}
_NON_ALNUM_RE = re.compile(r"[\W_]+")
_FORCED_SUB_RE = re.compile(r"(?:^|/)forced(?:subs?)?(?=/|$)|[._\-\s\[(]forced(?:subs?)?(?:$|[._\-\s\])])", re.I)
_ALLOWED_NETLOCS = ("napisy24.pl", "www.napisy24.pl", "napisy24.pl:443", "www.napisy24.pl:443")
_OPENSUBTITLES_HASH_READ_SIZE = 64 * 1024


class HttpResponse:
    def __init__(self, status, body, headers):
        self.status = int(status)
        self.body = body or b""
        self.headers = dict(headers or {})


class _Napisy24RedirectGuard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        u = urllib.parse.urlsplit(target)
        if u.scheme.lower() != "https" or u.netloc.lower() not in _ALLOWED_NETLOCS:
            if fp is not None:
                fp.close()
            raise ValueError("napisy24 redirect left https://napisy24.pl")
        return super().redirect_request(req, fp, code, msg, headers, target)


class Napisy24Provider:
    def __init__(self):
        self._opener = urllib.request.build_opener(_Napisy24RedirectGuard())
    def search(self, video, languages, config):
        video = dict(video or {})
        if not _language_requested(languages):
            return []
        lookup = _lookup_inputs(video)
        if lookup is None:
            return []
        username, password = _credentials(config)
        data = _lookup_request_data(lookup, username, password)
        _sleep(config)
        response = self._http_post(
            API_URL,
            data,
            headers={
                "User-Agent": str((config or {}).get("user_agent") or USER_AGENT),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        _raise_for_status(response, "Napisy24 lookup")
        parsed = parse_response(response.body)
        if parsed["status"] == "login error":
            raise PermissionError("Napisy24 Login failed")
        if parsed["status"] in {"OK-0", "OK-1", "OK-3"}:
            return []
        if parsed["status"] != "OK-2":
            return []
        return [_candidate(video, lookup, parsed)]

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        archive_b64 = payload.get("archive_b64")
        if archive_b64:
            try:
                archive_body = base64.b64decode(archive_b64)
            except Exception as error:
                raise ValueError("napisy24 archive_b64 is invalid") from error
        else:
            lookup = _lookup_from_payload(payload)
            username, password = _credentials(config)
            response = self._http_post(
                API_URL,
                _lookup_request_data(lookup, username, password),
                headers={
                    "User-Agent": str((config or {}).get("user_agent") or USER_AGENT),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=HTTP_TIMEOUT_SECONDS,
            )
            _raise_for_status(response, "Napisy24 download lookup")
            parsed = parse_response(response.body)
            if parsed["status"] == "login error":
                raise PermissionError("Napisy24 Login failed")
            if parsed["status"] != "OK-2" or not parsed["archive"]:
                raise ValueError("napisy24 download lookup did not return an archive")
            archive_body = parsed["archive"]
        return extract_download(archive_body, payload.get("filename") or "")

    def _http_post(self, url, data, headers=None, timeout=HTTP_TIMEOUT_SECONDS):
        u = urllib.parse.urlsplit(str(url or ""))
        if u.scheme.lower() != "https" or u.netloc.lower() not in _ALLOWED_NETLOCS:
            raise ValueError("napisy24 URL must target https://napisy24.pl")
        body = urllib.parse.urlencode(data or {}).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=dict(headers or {}), method="POST")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("napisy24 response exceeded size limit")
                return HttpResponse(response.status, raw, dict(response.headers.items()))
        except urllib.error.HTTPError as error:
            try:
                err_raw = error.read(1024 * 1024)
                return HttpResponse(error.code, err_raw, dict(error.headers.items()))
            finally:
                error.close()


def parse_response(body):
    metadata, archive = _split_response(body)
    metadata_text = metadata.decode("utf-8", errors="replace")
    if metadata_text.startswith("login error"):
        return {"status": "login error", "metadata": {}, "archive": b""}
    status = metadata_text[:4] if metadata_text.startswith("OK-") else metadata_text.split("|", 1)[0]
    fields = {}
    for part in metadata_text.split("|")[1:]:
        if ":" not in part:
            continue
        key, value = part.split(":", 1)
        fields[key] = value
    return {"status": status, "metadata": fields, "archive": archive}


def extract_download(archive_body, filename=""):
    if not archive_body:
        return _content_payload(b"", _format_from_filename(filename), empty=True)
    if archive_body.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")):
        return {
            "archive_b64": base64.b64encode(archive_body).decode("ascii"),
            "archive_sha256": hashlib.sha256(archive_body).hexdigest(),
        }
    stream = io.BytesIO(archive_body)
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise ValueError("napisy24 archive contains too many members")
            total_uncompressed = 0
            for info in infos:
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError("napisy24 archive contains a symbolic link")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise ValueError("napisy24 archive member exceeds size limit")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ARCHIVE_TOTAL_BYTES:
                    raise ValueError("napisy24 archive exceeds uncompressed size limit")
                norm_path = info.filename.replace("\\", "/")
                if norm_path.startswith("/") or ".." in norm_path.split("/") or "\x00" in norm_path or (len(norm_path) >= 2 and norm_path[0].isalpha() and norm_path[1] == ":"):
                    raise ValueError("napisy24 archive contains unsafe member path")
            selected = _first_subtitle_file(archive.namelist())
            try:
                with archive.open(selected, "r") as handle:
                    extracted = handle.read(MAX_MEMBER_BYTES + 1)
            except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
                raise ValueError("napisy24 archive member could not be extracted") from exc
            if len(extracted) > MAX_MEMBER_BYTES:
                raise ValueError("napisy24 archive member exceeds size limit")
            return _content_payload(extracted, _subtitle_extension(selected) or "srt")
    return _content_payload(archive_body, _format_from_filename(filename))


def _candidate(video, lookup, parsed):
    metadata = parsed["metadata"]
    napis_id = metadata.get("napisId") or lookup["hash"]
    imdb_id = _imdb_id(metadata.get("imdb"))
    matches = ["hash"]
    if imdb_id and _normalize_imdb(video.get("imdb_id")) == imdb_id:
        matches.append("imdb_id")
    filename = f"napisy24.{napis_id}.zip"
    score = 70 + (20 if "hash" in matches else 0) + (10 if "imdb_id" in matches else 0)
    return {
        "provider": PROVIDER_ID,
        "id": f"napisy24-{napis_id}",
        "language": dict(LANGUAGE),
        "release_info": "",
        "filename": filename,
        "matches": matches,
        "score": min(score, 100),
        "score_without_hash": 10 if "imdb_id" in matches else 0,
        "score_out_of": 100,
        "hash_verifiable": True,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": False,
        "page_link": "https://napisy24.pl/",
        "display": {
            "source": "napisy24.pl",
            "napis_id": napis_id,
            "imdb_id": imdb_id,
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "napis_id": napis_id,
            "hash": lookup["hash"],
            "size": str(lookup["size"]),
            "name": os.path.basename(lookup["name"]),
            "imdb_id": imdb_id,
            "filename": filename,
            "language": "pol",
        },
    }


def _split_response(body):
    if not body:
        return b"", b""
    if b"||" not in body:
        return body, b""
    return body.split(b"||", 1)


def _lookup_inputs(video):
    hashes = video.get("hashes") or {}
    file_hash = str(
        hashes.get("napisy24")
        or hashes.get("opensubtitles")
        or hashes.get("opensubtitlescom")
        or ""
    ).strip()
    path = _existing_video_path(video)
    computed_size = None
    if not file_hash:
        computed = _compute_opensubtitles_hash(path)
        if not computed:
            return None
        file_hash, computed_size = computed
    size = video.get("size")
    if size in (None, "") and computed_size is not None:
        size = computed_size
    if size in (None, "") and path:
        size = os.path.getsize(path)
    name = video.get("name")
    if not name and path:
        name = path
    if size in (None, "") or not name:
        return None
    return {"hash": file_hash, "size": size, "name": str(name)}


def _lookup_from_payload(payload):
    file_hash = str((payload or {}).get("hash") or "").strip()
    size = (payload or {}).get("size")
    name = str((payload or {}).get("name") or (payload or {}).get("filename") or "").strip()
    if not file_hash or size in (None, "") or not name:
        raise ValueError("napisy24 download requires hash, size, and name")
    return {"hash": file_hash, "size": size, "name": name}


def _lookup_request_data(lookup, username, password):
    return {
        "postAction": "CheckSub",
        "ua": username,
        "ap": password,
        "fs": str(lookup["size"]),
        "fh": lookup["hash"],
        "fn": os.path.basename(lookup["name"]),
        "n24pref": "1",
    }


def _existing_video_path(video):
    for key in ("name", "original_path", "original_name"):
        value = str((video or {}).get(key) or "").strip()
        if value and os.path.isfile(value):
            return value
    return None


def _compute_opensubtitles_hash(path):
    if not path:
        return None
    size = os.path.getsize(path)
    read_size = _OPENSUBTITLES_HASH_READ_SIZE
    if size < read_size * 2:
        return None
    total = size
    with open(path, "rb") as handle:
        for offset in (0, size - read_size):
            handle.seek(offset)
            chunk = handle.read(read_size)
            usable = len(chunk) - (len(chunk) % 8)
            if usable:
                total += sum(struct.unpack(f"<{usable // 8}Q", chunk[:usable]))
    return f"{total & 0xFFFFFFFFFFFFFFFF:016x}", size


def _credentials(config):
    username = str((config or {}).get("username") or "").strip()
    password = str((config or {}).get("password") or "")
    if username and password:
        return username, password
    return DEFAULT_USERNAME, DEFAULT_PASSWORD


def _language_requested(languages):
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        if language.get("hi") or language.get("forced"):
            continue
        if str(language.get("alpha3") or "").lower() == "pol":
            return True
        if str(language.get("alpha2") or "").lower() == "pl":
            return True
    return False


def _imdb_id(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("tt"):
        digits = text[2:]
    else:
        digits = text
    if not digits.isdigit():
        return ""
    return f"tt{digits.zfill(7)}"


def _normalize_imdb(value):
    text = str(value or "").strip()
    if text.startswith("tt") and text[2:].isdigit():
        return f"tt{text[2:].zfill(7)}"
    return _imdb_id(text)


def _raise_for_status(response, context):
    if response.status >= 400:
        raise RuntimeError(f"{context}: HTTP {response.status}")


def _first_subtitle_file(names):
    priority = {"srt": 0, "ass": 1, "ssa": 2, "vtt": 3, "sub": 4, "txt": 5}
    usable = []
    for raw in names or []:
        path = str(raw or "").replace("\\", "/")
        if not path or path.endswith("/") or not _subtitle_extension(path):
            continue
        segs = [s for s in path.split("/") if s]
        if any(s == "__MACOSX" or s.startswith(".") for s in segs):
            continue
        if _FORCED_SUB_RE.search(path.rsplit(".", 1)[0]):
            continue
        usable.append(raw)
    if usable:
        return min(usable, key=lambda n: (priority.get(_subtitle_extension(n), 99), n.lower()))
    raise ValueError("napisy24 archive contains no subtitle files")


def _content_payload(content, subtitle_format, empty=False):
    if empty:
        return {
            "content_b64": "",
            "content_sha256": "",
            "content_type": _content_type(subtitle_format),
            "format": subtitle_format,
            "encoding": "utf-8",
            "empty": True,
        }
    content = _normalize_line_endings(content or b"")
    encoding = "utf-8"
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        # Napisy24 only serves Polish subtitles; legacy archives are Windows-1250.
        # Prefer cp1250 so downstream consumers honoring the encoding avoid mojibake,
        # falling back to latin-1 only for byte sequences cp1250 cannot decode.
        try:
            content.decode("cp1250")
        except UnicodeDecodeError:
            encoding = "latin-1"
        else:
            encoding = "cp1250"
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "encoding": encoding,
        "empty": False,
    }


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    if subtitle_format == "sub":
        return "text/plain"
    return "application/x-subrip"


def _format_from_filename(filename):
    return _subtitle_extension(filename or "") or "srt"


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _normalize_line_endings(content):
    return (content or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sleep(config):
    try:
        delay_ms = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


def _slug(value):
    text = html.unescape(str(value or ""))
    folded = _NON_ALNUM_RE.sub(" ", text.lower()).strip()
    return "-".join(token for token in folded.split() if token) or "subtitle"
