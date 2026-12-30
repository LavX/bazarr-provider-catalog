"""Whisper web-service provider for the Bazarr+ Provider Hub catalog."""

import base64
from collections import OrderedDict
import hashlib
import io
import json
import os
import subprocess
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid

PROVIDER_ID = "whisperai"
PCM_MIME_TYPE = "application/octet-stream"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024
# whisper-asr-webservice /detect-language uses only the first 30 s of audio, or
# the first 30 s of speech when its VAD filter is on, so language detection
# encodes a bounded window instead of the whole track.
DEFAULT_DETECT_SECONDS = 300
MIN_DETECT_SECONDS = 30
DETECT_SAMPLE_SECONDS = DEFAULT_DETECT_SECONDS
MAX_DETECTION_CACHE_ENTRIES = 2048
_DETECTION_CACHE = OrderedDict()
_DETECTION_CACHE_LOCK = threading.Lock()
# Languages OpenAI Whisper can transcribe. The alpha-2 keys and English
# labels are reproduced from the MIT-licensed whisper.tokenizer.LANGUAGES
# mapping in openai/whisper (whisper/tokenizer.py): Whisper emits exactly
# these codes and names.
WHISPER_LANGUAGES = {
    "en": "english",
    "zh": "chinese",
    "de": "german",
    "es": "spanish",
    "ru": "russian",
    "ko": "korean",
    "fr": "french",
    "ja": "japanese",
    "pt": "portuguese",
    "tr": "turkish",
    "pl": "polish",
    "ca": "catalan",
    "nl": "dutch",
    "ar": "arabic",
    "sv": "swedish",
    "it": "italian",
    "id": "indonesian",
    "hi": "hindi",
    "fi": "finnish",
    "vi": "vietnamese",
    "he": "hebrew",
    "uk": "ukrainian",
    "el": "greek",
    "ms": "malay",
    "cs": "czech",
    "ro": "romanian",
    "da": "danish",
    "hu": "hungarian",
    "ta": "tamil",
    "no": "norwegian",
    "th": "thai",
    "ur": "urdu",
    "hr": "croatian",
    "bg": "bulgarian",
    "lt": "lithuanian",
    "la": "latin",
    "mi": "maori",
    "ml": "malayalam",
    "cy": "welsh",
    "sk": "slovak",
    "te": "telugu",
    "fa": "persian",
    "lv": "latvian",
    "bn": "bengali",
    "sr": "serbian",
    "az": "azerbaijani",
    "sl": "slovenian",
    "kn": "kannada",
    "et": "estonian",
    "mk": "macedonian",
    "br": "breton",
    "eu": "basque",
    "is": "icelandic",
    "hy": "armenian",
    "ne": "nepali",
    "mn": "mongolian",
    "bs": "bosnian",
    "kk": "kazakh",
    "sq": "albanian",
    "sw": "swahili",
    "gl": "galician",
    "mr": "marathi",
    "pa": "punjabi",
    "si": "sinhala",
    "km": "khmer",
    "sn": "shona",
    "yo": "yoruba",
    "so": "somali",
    "af": "afrikaans",
    "oc": "occitan",
    "ka": "georgian",
    "be": "belarusian",
    "tg": "tajik",
    "sd": "sindhi",
    "gu": "gujarati",
    "am": "amharic",
    "yi": "yiddish",
    "lo": "lao",
    "uz": "uzbek",
    "fo": "faroese",
    "ht": "haitian creole",
    "ps": "pashto",
    "tk": "turkmen",
    "nn": "nynorsk",
    "mt": "maltese",
    "sa": "sanskrit",
    "lb": "luxembourgish",
    "my": "myanmar",
    "bo": "tibetan",
    "tl": "tagalog",
    "mg": "malagasy",
    "as": "assamese",
    "tt": "tatar",
    "haw": "hawaiian",
    "ln": "lingala",
    "ha": "hausa",
    "ba": "bashkir",
    "jw": "javanese",
    "su": "sundanese",
}

# ISO 639-3 (alpha-3) code for each Whisper language, from the ISO 639-3
# code tables (https://iso639-3.sil.org). Bazarr addresses subtitles by
# alpha-3 while Whisper speaks alpha-2, so we translate between the two.
WHISPER_ALPHA3 = {
    "en": "eng",
    "zh": "zho",
    "de": "deu",
    "es": "spa",
    "ru": "rus",
    "ko": "kor",
    "fr": "fra",
    "ja": "jpn",
    "pt": "por",
    "tr": "tur",
    "pl": "pol",
    "ca": "cat",
    "nl": "nld",
    "ar": "ara",
    "sv": "swe",
    "it": "ita",
    "id": "ind",
    "hi": "hin",
    "fi": "fin",
    "vi": "vie",
    "he": "heb",
    "uk": "ukr",
    "el": "ell",
    "ms": "msa",
    "cs": "ces",
    "ro": "ron",
    "da": "dan",
    "hu": "hun",
    "ta": "tam",
    "no": "nor",
    "th": "tha",
    "ur": "urd",
    "hr": "hrv",
    "bg": "bul",
    "lt": "lit",
    "la": "lat",
    "mi": "mri",
    "ml": "mal",
    "cy": "cym",
    "sk": "slk",
    "te": "tel",
    "fa": "fas",
    "lv": "lav",
    "bn": "ben",
    "sr": "srp",
    "az": "aze",
    "sl": "slv",
    "kn": "kan",
    "et": "est",
    "mk": "mkd",
    "br": "bre",
    "eu": "eus",
    "is": "isl",
    "hy": "hye",
    "ne": "nep",
    "mn": "mon",
    "bs": "bos",
    "kk": "kaz",
    "sq": "sqi",
    "sw": "swa",
    "gl": "glg",
    "mr": "mar",
    "pa": "pan",
    "si": "sin",
    "km": "khm",
    "sn": "sna",
    "yo": "yor",
    "so": "som",
    "af": "afr",
    "oc": "oci",
    "ka": "kat",
    "be": "bel",
    "tg": "tgk",
    "sd": "snd",
    "gu": "guj",
    "am": "amh",
    "yi": "yid",
    "lo": "lao",
    "uz": "uzb",
    "fo": "fao",
    "ht": "hat",
    "ps": "pus",
    "tk": "tuk",
    "nn": "nno",
    "mt": "mlt",
    "sa": "san",
    "lb": "ltz",
    "my": "mya",
    "bo": "bod",
    "tl": "tgl",
    "mg": "mlg",
    "as": "asm",
    "tt": "tat",
    "haw": "haw",
    "ln": "lin",
    "ha": "hau",
    "ba": "bak",
    "jw": "jav",
    "su": "sun",
}

ALPHA2_TO_ALPHA3 = dict(WHISPER_ALPHA3)
ALPHA3_TO_ALPHA2 = {alpha3: alpha2 for alpha2, alpha3 in WHISPER_ALPHA3.items()}
LANGUAGE_NAMES = {
    WHISPER_ALPHA3[alpha2]: name.title() for alpha2, name in WHISPER_LANGUAGES.items()
}
ALIASES = {
    "fre": "fra",
    "ger": "deu",
    "dut": "nld",
    "cze": "ces",
    "rum": "ron",
    "gre": "ell",
    "chi": "zho",
    "may": "msa",
    "per": "fas",
    "alb": "sqi",
    "baq": "eus",
    "wel": "cym",
    "ice": "isl",
    "geo": "kat",
    "mac": "mkd",
    "bur": "mya",
    "tib": "bod",
}
FFMPEG_LANGUAGE_CODES = {
    "ces": "cze",
    "deu": "ger",
    "fra": "fre",
    "nld": "dut",
    "ron": "rum",
    "zho": "chi",
}


class WhisperAIError(RuntimeError):
    """Raised when WhisperAI cannot process a request."""


def _validate_whisper_url(url, allowed_host=None, allowed_scheme=None):
    text = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(text)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("WhisperAI endpoint must be a valid http or https URL") from exc
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("WhisperAI endpoint must use http or https")
    if allowed_host is not None and host != allowed_host:
        raise ValueError("WhisperAI redirect changed host")
    if allowed_scheme == "https" and scheme != "https":
        raise ValueError("WhisperAI redirect downgraded https to http")
    return text, scheme, host


class _WhisperRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_host, allowed_scheme):
        super().__init__()
        self._allowed_host = allowed_host
        self._allowed_scheme = allowed_scheme

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_whisper_url(
                resolved,
                allowed_host=self._allowed_host,
                allowed_scheme=self._allowed_scheme,
            )
        except ValueError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class WhisperHttpClient:
    def __init__(self, config):
        config = _require_config(config)
        endpoint, scheme, host = _validate_whisper_url(config["endpoint"])
        self.base_url = endpoint.rstrip("/")
        self.response_timeout = int(config["response_timeout_seconds"])
        self._opener = urllib.request.build_opener(
            _WhisperRedirectHandler(host, scheme)
        )

    def post_multipart(self, endpoint, params, files, timeout):
        url = self.base_url + "/" + str(endpoint).lstrip("/")
        query = urllib.parse.urlencode(params or {})
        if query:
            url = f"{url}?{query}"
        body, content_type, content_length = _prepare_multipart_body({}, files)
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": content_type,
                "Content-Length": str(content_length),
                "User-Agent": "BazarrProviderHub/WhisperAI/1.0",
            },
            method="POST",
        )
        with self._opener.open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
            resp_type = response.headers.get("Content-Type", "")
        if len(data) > MAX_RESPONSE_BYTES:
            raise WhisperAIError("Whisper response exceeded size limit")
        return data, resp_type


def normalize_language(value):
    if isinstance(value, dict):
        value = (
            value.get("alpha3")
            or value.get("alpha2")
            or value.get("ietf")
            or value.get("basename")
        )
    raw = str(value or "").strip().lower().replace("_", "-")
    if not raw:
        return None
    primary = raw.split("-", 1)[0]
    if len(primary) == 2:
        return ALPHA2_TO_ALPHA3.get(primary)
    return ALIASES.get(primary, primary if primary in ALPHA3_TO_ALPHA2 else None)


def alpha3_to_alpha2(value):
    return ALPHA3_TO_ALPHA2.get(normalize_language(value))


def alpha2_to_alpha3(value):
    return normalize_language(value)


def plan_transcription(video, language, detected_language=None):
    requested = normalize_language((language or {}).get("alpha3") if isinstance(language, dict) else language)
    if requested not in ALPHA3_TO_ALPHA2:
        return None

    audio_languages = _audio_languages(video)
    if not audio_languages and detected_language:
        audio_languages = [(detected_language, detected_language)]
    if not audio_languages:
        return None

    for original, normalized in audio_languages:
        if normalized == requested:
            return {
                "task": "transcribe",
                "input_language": normalized,
                "output_language": requested,
                "audio_stream_language": original if len(audio_languages) > 1 else None,
            }

    source = audio_languages[0]
    if requested == "eng":
        return {
            "task": "translate",
            "input_language": source[1],
            "output_language": "eng",
            "audio_stream_language": source[0] if len(audio_languages) > 1 else None,
        }
    return None


def _ffmpeg_command(
    path,
    ffmpeg_path,
    audio_stream_language=None,
    timeout_seconds=120,
    max_duration_seconds=None,
):
    command = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        str(path),
    ]
    if audio_stream_language:
        stream_index = _audio_stream_index(
            path, ffmpeg_path, audio_stream_language, timeout_seconds
        )
        command.extend(["-map", f"0:{stream_index}"])
    command.extend([
        "-vn",
        "-sn",
        "-dn",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "-ac",
        "1",
        "-ar",
        "16000",
    ])
    if max_duration_seconds:
        # Cap extraction so a missing-audio-tag detection pass does not decode a
        # multi-hour file into memory; Whisper /detect-language only reads the head.
        command.extend(["-t", str(int(max_duration_seconds))])
    command.append("-")
    return command


def extract_audio(path, ffmpeg_path, audio_stream_language=None, timeout_seconds=120, max_duration_seconds=None):
    command = _ffmpeg_command(
        path,
        ffmpeg_path,
        audio_stream_language=audio_stream_language,
        timeout_seconds=timeout_seconds,
        max_duration_seconds=max_duration_seconds,
    )
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=int(timeout_seconds),
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise WhisperAIError(message or "ffmpeg failed to extract audio")
    return result.stdout


def extract_audio_to_file(
    path,
    ffmpeg_path,
    audio_stream_language=None,
    timeout_seconds=120,
    max_duration_seconds=None,
):
    command = _ffmpeg_command(
        path,
        ffmpeg_path,
        audio_stream_language=audio_stream_language,
        timeout_seconds=timeout_seconds,
        max_duration_seconds=max_duration_seconds,
    )
    # Write PCM directly to an unlinked temporary file in TMPDIR so long tracks
    # do not buffer hundreds of MiB inside the provider worker process.
    tmp_file = tempfile.TemporaryFile(prefix="whisperai-", suffix=".raw")
    try:
        result = subprocess.run(
            command,
            stdout=tmp_file,
            stderr=subprocess.PIPE,
            check=False,
            timeout=int(timeout_seconds),
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", errors="replace").strip()
            raise WhisperAIError(message or "ffmpeg failed to extract audio")
        tmp_file.seek(0)
        return tmp_file
    except BaseException:
        tmp_file.close()
        raise


class WhisperAIProvider:
    def __init__(self, audio_runner=None, http_client_factory=None, path_exists=None):
        self.audio_runner = audio_runner or extract_audio_to_file
        self.http_client_factory = http_client_factory or WhisperHttpClient
        self.path_exists = path_exists or os.path.isfile

    def search(self, video, languages, config):
        config = _require_config(config)
        video = video or {}
        if video.get("kind") not in {"movie", "episode"}:
            return []
        path = _video_path(video)
        if not path or not self.path_exists(path):
            return []
        detected = None
        if not _audio_languages(video):
            detected = self._detect_language(path, config)
            if not detected:
                return []
        results = []
        for language in languages or []:
            payload = _language_payload(language)
            plan = plan_transcription(video, payload, detected_language=detected)
            if plan is None:
                continue
            results.append(_candidate(video, path, payload, plan))
        return results

    def download(self, provider_payload, language, config):
        del language
        config = _require_config(config)
        payload = dict(provider_payload or {})
        if payload.get("provider") != PROVIDER_ID:
            raise ValueError("WhisperAI payload belongs to a different provider")
        path = payload.get("path")
        task = payload.get("task")
        input_language = normalize_language(payload.get("input_language"))
        if not path or task not in {"transcribe", "translate"} or not input_language:
            raise ValueError("WhisperAI download requires path, task, and input_language")
        audio = self.audio_runner(
            path,
            config["ffmpeg_path"],
            payload.get("audio_stream_language"),
            int(config["transcription_timeout_seconds"]),
        )
        try:
            params = {
                "task": task,
                "language": alpha3_to_alpha2(input_language) or "en",
                "output": "srt",
                "encode": "false",
            }
            if _as_bool(config.get("pass_video_name")):
                params["video_file"] = path
            body, _content_type = self.http_client_factory(config).post_multipart(
                "/asr",
                params,
                {"audio_file": ("audio.raw", audio, PCM_MIME_TYPE)},
                timeout=int(config["transcription_timeout_seconds"]),
            )
        finally:
            _close_audio(audio)
        return _download_response(body or b"")

    @staticmethod
    def _file_signature(path):
        """Return (size, mtime_ns) of a local file, or None when it cannot be stat'd."""
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return (stat.st_size, stat.st_mtime_ns)

    def _detect_language(self, path, config):
        # Read the signature before encoding so a file modified during detection
        # is stored under the old signature and re-detected on the next pass.
        signature = self._file_signature(path)
        if signature is not None:
            cached = _cache_get_detected(path, signature)
            if cached is not None:
                return cached
        audio = self.audio_runner(
            path,
            config["ffmpeg_path"],
            None,
            int(config["response_timeout_seconds"]),
            max_duration_seconds=int(config["detect_seconds"]),
        )
        if audio is None:
            return None
        try:
            params = {"encode": "false"}
            if _as_bool(config.get("pass_video_name")):
                params["video_file"] = path
            body, _content_type = self.http_client_factory(config).post_multipart(
                "/detect-language",
                params,
                {"audio_file": ("audio.raw", audio, PCM_MIME_TYPE)},
                timeout=int(config["response_timeout_seconds"]),
            )
        finally:
            _close_audio(audio)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WhisperAIError("Whisper language detection returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise WhisperAIError("Whisper language detection returned invalid JSON")
        detected = normalize_language(payload.get("language_code"))
        if detected is not None and signature is not None:
            _cache_set_detected(path, signature, detected)
        return detected


def _cache_get_detected(path, signature):
    with _DETECTION_CACHE_LOCK:
        entry = _DETECTION_CACHE.get(path)
        if entry is not None and entry[:2] == signature:
            _DETECTION_CACHE.move_to_end(path)
            return entry[2]
    return None


def _cache_set_detected(path, signature, language):
    with _DETECTION_CACHE_LOCK:
        _DETECTION_CACHE[path] = (signature[0], signature[1], language)
        _DETECTION_CACHE.move_to_end(path)
        while len(_DETECTION_CACHE) > MAX_DETECTION_CACHE_ENTRIES:
            _DETECTION_CACHE.popitem(last=False)


def _candidate(video, path, requested_language, plan):
    output_language = plan["output_language"]
    input_language = plan["input_language"]
    release_info = (
        f"{plan['task']} {_language_name(input_language)} audio -> "
        f"{_language_name(output_language)} SRT"
    )
    digest = hashlib.sha1(
        f"{path}\0{plan['task']}\0{input_language}\0{output_language}".encode("utf-8")
    ).hexdigest()[:16]
    return {
        "provider": PROVIDER_ID,
        "id": f"whisperai-{digest}",
        "language": requested_language,
        "release_info": release_info,
        "filename": _filename(video, output_language),
        "matches": _matches(video),
        "score": 80,
        "score_without_hash": 80,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": False,
        "display": {
            "source": "Whisper web service",
            "task": plan["task"],
            "input_language": input_language,
            "output_language": output_language,
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "path": path,
            "task": plan["task"],
            "input_language": input_language,
            "output_language": output_language,
            "audio_stream_language": plan.get("audio_stream_language"),
        },
    }


def _audio_languages(video):
    raw_languages = (video or {}).get("audio_languages") or []
    result = []
    for raw in raw_languages:
        if isinstance(raw, dict):
            code = (
                raw.get("alpha3")
                or raw.get("alpha2")
                or raw.get("ietf")
                or raw.get("basename")
            )
        else:
            code = raw
        normalized = normalize_language(code)
        if normalized:
            result.append((str(code), normalized))
    return result


def _language_payload(language):
    if isinstance(language, dict):
        payload = dict(language)
    else:
        payload = {"alpha3": str(language)}
    alpha3 = normalize_language(payload.get("alpha3") or payload.get("alpha2"))
    payload["alpha3"] = alpha3
    payload.setdefault("alpha2", ALPHA3_TO_ALPHA2.get(alpha3))
    payload["hi"] = False
    payload["forced"] = False
    return payload


def _require_config(config):
    config = dict(config or {})
    if not str(config.get("endpoint") or "").strip():
        raise ValueError("WhisperAI endpoint is required")
    if not str(config.get("ffmpeg_path") or "").strip():
        raise ValueError("WhisperAI ffmpeg_path is required")
    endpoint, _, _ = _validate_whisper_url(config["endpoint"])
    config["endpoint"] = endpoint.rstrip("/")
    config["ffmpeg_path"] = str(config["ffmpeg_path"]).strip()
    config["response_timeout_seconds"] = _int_config(config, "response_timeout_seconds", 30)
    config["transcription_timeout_seconds"] = _int_config(config, "transcription_timeout_seconds", 600)
    config["detect_seconds"] = _detect_seconds_config(config)
    config["pass_video_name"] = _as_bool(config.get("pass_video_name"))
    return config


def _detect_seconds_config(config):
    raw = (config or {}).get("detect_seconds")
    if isinstance(raw, bool) or raw in (None, ""):
        return DEFAULT_DETECT_SECONDS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_DETECT_SECONDS
    if value == 0:
        return DEFAULT_DETECT_SECONDS
    return max(MIN_DETECT_SECONDS, min(value, 86400))


def _int_config(config, key, default):
    try:
        value = int(config.get(key) or default)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, 86400))


def _video_path(video):
    for key in ("original_path", "path", "name"):
        value = (video or {}).get(key)
        if value:
            return str(value)
    return None


def _matches(video):
    if (video or {}).get("kind") == "episode":
        return ["series", "season", "episode"]
    return ["title", "year"]


def _filename(video, output_language):
    path = _video_path(video) or (video or {}).get("title") or "whisperai"
    stem = os.path.splitext(os.path.basename(str(path)))[0] or "whisperai"
    return f"{stem}.{output_language}.srt"


def _language_name(alpha3):
    return LANGUAGE_NAMES.get(alpha3, alpha3 or "unknown")


def _ffmpeg_language_code(alpha3):
    normalized = normalize_language(alpha3) or str(alpha3 or "")
    return FFMPEG_LANGUAGE_CODES.get(normalized, normalized)


def _audio_stream_index(path, ffmpeg_path, audio_stream_language, timeout_seconds):
    ffprobe_path = _ffprobe_path(ffmpeg_path)
    command = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index:stream_tags=language",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=int(timeout_seconds),
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise WhisperAIError(message or "ffprobe failed to inspect audio streams")
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WhisperAIError("ffprobe returned invalid audio stream JSON") from exc
    requested = normalize_language(audio_stream_language)
    streams = payload.get("streams") if isinstance(payload, dict) else None
    for stream in streams or []:
        tags = stream.get("tags") if isinstance(stream, dict) else {}
        if normalize_language((tags or {}).get("language")) == requested:
            return int(stream["index"])
    raise WhisperAIError(f"no {_language_name(requested)} audio stream found")


def _ffprobe_path(ffmpeg_path):
    directory, filename = os.path.split(str(ffmpeg_path))
    executable = "ffprobe.exe" if filename.lower().endswith(".exe") else "ffprobe"
    return os.path.join(directory, executable) if directory else executable


def _download_response(content):
    return {
        "content_b64": base64.b64encode(content).decode("ascii") if content else "",
        "content_sha256": hashlib.sha256(content).hexdigest() if content else "",
        "content_type": "application/x-subrip",
        "format": "srt",
        "encoding": "utf-8" if content else None,
        "empty": not bool(content),
    }


class _MultipartStream:
    """Rewindable chunked iterable over multipart sections and binary streams."""

    def __init__(self, parts, chunk_size=STREAM_CHUNK_BYTES):
        self._parts = parts
        self._chunk_size = chunk_size

    def __iter__(self):
        for raw, stream, start_pos, size in self._parts:
            if stream is None:
                if raw:
                    yield raw
                continue
            stream.seek(start_pos)
            remaining = size
            while remaining > 0:
                chunk = stream.read(min(self._chunk_size, remaining))
                if not chunk:
                    raise WhisperAIError("Whisper audio upload stream ended unexpectedly")
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise TypeError("multipart stream must yield bytes")
                data = bytes(chunk)
                if len(data) > remaining:
                    data = data[:remaining]
                remaining -= len(data)
                yield data


def _close_audio(audio):
    close = getattr(audio, "close", None)
    if callable(close):
        close()


def _measure_stream(content):
    try:
        start_pos = content.tell()
        content.seek(0, os.SEEK_END)
        end_pos = content.tell()
        content.seek(start_pos)
    except (AttributeError, OSError, io.UnsupportedOperation):
        raw = content.read()
        if raw is None:
            return b""
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            raise TypeError("multipart stream must yield bytes")
        return bytes(raw)
    if end_pos < start_pos:
        raise WhisperAIError("Whisper audio stream reported an invalid size")
    return start_pos, end_pos - start_pos


def _prepare_multipart_body(params, files):
    boundary = "----BazarrProviderHub" + uuid.uuid4().hex
    parts = []
    has_stream = False
    for name, value in (params or {}).items():
        section = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")
        parts.append((section, None, None, len(section)))
    for name, file_info in (files or {}).items():
        filename, content, content_type = file_info
        prefix = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type or PCM_MIME_TYPE}\r\n\r\n"
        ).encode("utf-8")
        parts.append((prefix, None, None, len(prefix)))
        if content is None:
            parts.append((b"", None, None, 0))
        elif isinstance(content, (bytes, bytearray, memoryview)):
            raw = bytes(content)
            parts.append((raw, None, None, len(raw)))
        elif hasattr(content, "read"):
            measured = _measure_stream(content)
            if isinstance(measured, bytes):
                parts.append((measured, None, None, len(measured)))
            else:
                start_pos, size = measured
                has_stream = True
                parts.append((None, content, start_pos, size))
        else:
            raise TypeError("multipart file content must be bytes or a readable binary stream")
        parts.append((b"\r\n", None, None, 2))
    trailer = f"--{boundary}--\r\n".encode("ascii")
    parts.append((trailer, None, None, len(trailer)))
    content_type = f"multipart/form-data; boundary={boundary}"
    total_length = sum(size for _raw, _stream, _start, size in parts)
    if not has_stream:
        body = b"".join(raw for raw, _stream, _start, _size in parts)
        return body, content_type, total_length
    return _MultipartStream(parts), content_type, total_length


def _multipart_body(params, files):
    body, content_type, _length = _prepare_multipart_body(params, files)
    if isinstance(body, _MultipartStream):
        body = b"".join(body)
    return body, content_type


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}
