"""Embedded subtitle extractor for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import unicodedata

PROVIDER_ID = "embeddedsubtitles"
DEFAULT_CODECS = ("ass", "subrip", "webvtt", "mov_text")
SUPPORTED_CODECS = set(DEFAULT_CODECS)
CONTENT_TYPES = {
    "ass": "text/x-ssa",
    "srt": "application/x-subrip",
    "ssa": "text/x-ssa",
    "vtt": "text/vtt",
}
LANGUAGE_DATA = [
    ("en", "eng"),
    ("zh", "zho"),
    ("de", "deu"),
    ("es", "spa"),
    ("ru", "rus"),
    ("ko", "kor"),
    ("fr", "fra"),
    ("ja", "jpn"),
    ("pt", "por"),
    ("tr", "tur"),
    ("pl", "pol"),
    ("ca", "cat"),
    ("nl", "nld"),
    ("ar", "ara"),
    ("sv", "swe"),
    ("it", "ita"),
    ("id", "ind"),
    ("hi", "hin"),
    ("fi", "fin"),
    ("vi", "vie"),
    ("he", "heb"),
    ("uk", "ukr"),
    ("el", "ell"),
    ("ms", "msa"),
    ("cs", "ces"),
    ("ro", "ron"),
    ("da", "dan"),
    ("hu", "hun"),
    ("ta", "tam"),
    ("no", "nor"),
    ("th", "tha"),
    ("ur", "urd"),
    ("hr", "hrv"),
    ("bg", "bul"),
    ("lt", "lit"),
    ("la", "lat"),
    ("mi", "mri"),
    ("ml", "mal"),
    ("cy", "cym"),
    ("sk", "slk"),
    ("te", "tel"),
    ("fa", "fas"),
    ("lv", "lav"),
    ("bn", "ben"),
    ("sr", "srp"),
    ("az", "aze"),
    ("sl", "slv"),
    ("kn", "kan"),
    ("et", "est"),
    ("mk", "mkd"),
    ("br", "bre"),
    ("eu", "eus"),
    ("is", "isl"),
    ("hy", "hye"),
    ("ne", "nep"),
    ("mn", "mon"),
    ("bs", "bos"),
    ("kk", "kaz"),
    ("sq", "sqi"),
    ("sw", "swa"),
    ("gl", "glg"),
    ("mr", "mar"),
    ("pa", "pan"),
    ("si", "sin"),
    ("km", "khm"),
    ("sn", "sna"),
    ("yo", "yor"),
    ("so", "som"),
    ("af", "afr"),
    ("oc", "oci"),
    ("ka", "kat"),
    ("be", "bel"),
    ("tg", "tgk"),
    ("sd", "snd"),
    ("gu", "guj"),
    ("am", "amh"),
    ("yi", "yid"),
    ("lo", "lao"),
    ("uz", "uzb"),
    ("fo", "fao"),
    ("ht", "hat"),
    ("ps", "pus"),
    ("tk", "tuk"),
    ("nn", "nno"),
    ("mt", "mlt"),
    ("sa", "san"),
    ("lb", "ltz"),
    ("my", "mya"),
    ("bo", "bod"),
    ("tl", "tgl"),
    ("mg", "mlg"),
    ("as", "asm"),
    ("tt", "tat"),
    ("haw", "haw"),
    ("ln", "lin"),
    ("ha", "hau"),
    ("ba", "bak"),
    ("jw", "jav"),
    ("su", "sun"),
]
ALPHA2_TO_ALPHA3 = {alpha2: alpha3 for alpha2, alpha3 in LANGUAGE_DATA}
ALPHA3_TO_ALPHA2 = {alpha3: alpha2 for alpha2, alpha3 in LANGUAGE_DATA}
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
# Region-bearing language tags the upstream Bazarr provider models as distinct
# languages (Language("por", "BR"), Language("spa", "MX"), Language("zho", "TW"),
# Language("zho", "HK")). The region is preserved as country_alpha2 instead of
# being stripped; unsupported regional subtags (such as en-US or pt-PT) keep
# their base language without a country.
COUNTRY_SUBTAGS = {
    "por": (
        ("BR", ("br",)),
    ),
    "spa": (
        ("MX", ("mx", "419", "ar")),
    ),
    "zho": (
        # Check Cantonese markers before Traditional so tags like zh-Hant-HK
        # resolve to Hong Kong Cantonese rather than Taiwan Traditional.
        ("HK", ("hk", "mo", "yue")),
        ("TW", ("tw", "hant")),
    ),
}
# Track titles are the only regional signal for Matroska tracks remuxed with a
# legacy `language` element: mkvmerge maps `pt-BR` to `por`, so the title keeps
# the region the tag lost. A marker is a whole word, unless it ends with `*`,
# which marks a word-start stem. The por and spa markers start from the upstream
# provider (its vendored fese 0.3.0), which matched loose substrings; the stems
# keep its coverage of `Latinoamérica` or `Argentinian` while the whole-word
# `pob` keeps `Pobre` from matching. The zho markers check Cantonese (`HK`)
# before Traditional (`TW`), matching Hong Kong, Cantonese, and 粵/粤 markers
# alongside the Traditional Chinese custom language markers (`.zht`, `.cht`,
# `.tc`, `.big5`, `.traditional`, `繁體中文`). Both sets extend to translated
# region names (`Brésil`, `Lateinamerika`, `Taiwanese`) and the CJK spellings
# of Traditional (`繁體`, `正體`). A `繁` marker never counts when it directly
# follows a Simplified character: `简繁` and `簡繁` are mixed-script labels.
TITLE_REGION_MARKERS = {
    "por": (
        (
            "BR",
            ("pt-br", "por-br", "ptbr", "pob", "pb", "brazil*", "brasil*", "bresil*"),
        ),
    ),
    "spa": (
        (
            "MX",
            (
                "es-mx",
                "es-la",
                "es-419",
                "spa-mx",
                "spa-la",
                "spl",
                "mx",
                "lat",
                "latam",
                "latein*",
                "mexic*",
                "latin*",
                "argent*",
            ),
        ),
    ),
    "zho": (
        (
            "HK",
            (
                "zh-hk",
                "zh-mo",
                "yue",
                "hong kong",
                "hongkong",
                "cantonese",
                "粵",
                "粤",
            ),
        ),
        (
            "TW",
            (
                "zh-tw",
                "zh-hant",
                "zhhant",
                "zht",
                "hant",
                "big5",
                "cht",
                "tc",
                "tradi*",
                "taiwan*",
                "繁體",
                "繁体",
                "繁中",
                "正體",
                "正体",
            ),
        ),
    ),
}
FORCED_TITLE_RE = re.compile(r"\bforced\b", re.I)
HI_TITLE_RE = re.compile(r"\b(?:sdh|hi|hearing[ -]?impaired|cc)\b", re.I)

logger = logging.getLogger(__name__)


class EmbeddedSubtitleError(RuntimeError):
    """Raised when local subtitle probing or extraction fails."""


def parse_probe_streams(payload, config, mediainfo_languages=None):
    config = dict(config or {})
    allowed_codecs = _included_codecs(config)
    mediainfo_languages = dict(mediainfo_languages or {})
    streams = []
    for stream in (payload or {}).get("streams") or []:
        codec = str(stream.get("codec_name") or "").strip().lower()
        if codec not in allowed_codecs:
            continue
        index = _int_or_none(stream.get("index"))
        if index is None:
            continue
        mediainfo_lang = mediainfo_languages.get(index)
        language, display_language, language_fallback = _language_from_stream(
            stream, config, mediainfo_lang=mediainfo_lang
        )
        if language is None:
            continue
        disposition = stream.get("disposition") or {}
        title = ((stream.get("tags") or {}).get("title") or "").strip()
        forced = _as_bool(disposition.get("forced")) or _title_is_forced(title)
        hi = _as_bool(disposition.get("hearing_impaired")) or _title_is_hi(title)
        language = dict(language)
        language["forced"] = forced
        language["hi"] = hi
        fmt = _provider_format_for_codec(codec)
        streams.append(
            {
                "index": index,
                "codec": codec,
                "format": fmt,
                "language": language,
                "language_fallback": language_fallback,
                "display_language": display_language,
                "title": title,
                "default": _as_bool(disposition.get("default")),
            }
        )
    return streams


def probe_mediainfo_languages(path, config):
    """Map stream order (matching ffprobe stream index) to mediainfo BCP-47 languages.

    Returns an empty mapping on any process or JSON error so callers fall back
    to ffprobe language tags cleanly.
    """
    config = dict(config or {})
    mediainfo = str(config.get("mediainfo_path") or "mediainfo")
    timeout = _timeout(config)
    command = [mediainfo, "--Output=JSON", str(path)]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("mediainfo failed to analyze %s: %s", path, exc)
        return {}
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        logger.warning("mediainfo exited with %s for %s: %s", result.returncode, path, message)
        return {}
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("mediainfo returned invalid JSON for %s: %s", path, exc)
        return {}
    tracks = (payload.get("media") or {}).get("track") or []
    languages = {}
    for track in tracks:
        if not isinstance(track, dict) or track.get("@type") != "Text":
            continue
        stream_order = _int_or_none(track.get("StreamOrder"))
        language = str(track.get("Language") or "").strip()
        if stream_order is None or not language:
            continue
        languages[stream_order] = language
    return languages


def probe_media(path, config):
    config = dict(config or {})
    ffprobe = str(config.get("ffprobe_path") or "ffprobe")
    timeout = _timeout(config)
    command = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "s",
        "-show_entries",
        "stream=index,codec_name:stream_tags=language,language_ietf,title:stream_disposition=default,forced,hearing_impaired",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise EmbeddedSubtitleError("ffprobe timed out") from exc
    except OSError as exc:
        raise EmbeddedSubtitleError(f"ffprobe could not start: {ffprobe}") from exc
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise EmbeddedSubtitleError(message or "ffprobe failed")
    try:
        return json.loads(result.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise EmbeddedSubtitleError("ffprobe returned invalid JSON") from exc


def extract_subtitle_stream(path, stream_index, fmt, config):
    config = dict(config or {})
    ffmpeg = str(config.get("ffmpeg_path") or "ffmpeg")
    timeout = _timeout(config, default=600)
    fmt = fmt if fmt in CONTENT_TYPES else "srt"
    codec = "ass" if fmt == "ass" else "webvtt" if fmt == "vtt" else "srt"
    muxer = _ffmpeg_muxer_for_format(fmt)
    command = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-i",
        str(path),
        "-map",
        f"0:{int(stream_index)}",
        "-c:s",
        codec,
        "-f",
        muxer,
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise EmbeddedSubtitleError("ffmpeg timed out") from exc
    except OSError as exc:
        raise EmbeddedSubtitleError(f"ffmpeg could not start: {ffmpeg}") from exc
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise EmbeddedSubtitleError(message or "ffmpeg failed")
    return result.stdout


class EmbeddedSubtitlesProvider:
    def __init__(self, probe_runner=None, extract_runner=None, path_exists=None, mediainfo_runner=None):
        self.probe_runner = probe_runner or probe_media
        self.extract_runner = extract_runner or extract_subtitle_stream
        self.path_exists = path_exists or os.path.isfile
        self.mediainfo_runner = mediainfo_runner or probe_mediainfo_languages

    def search(self, video, languages, config):
        video = video or {}
        if video.get("kind") not in {"movie", "episode"}:
            return []
        path = _video_path(video)
        if not path or not self.path_exists(path):
            return []
        requested = [_language_payload(language) for language in languages or []]
        if not requested:
            return []
        config = dict(config or {})
        try:
            probe_payload = self.probe_runner(path, config)
        except EmbeddedSubtitleError:
            return []
        mediainfo_languages = (
            self.mediainfo_runner(path, config) if _as_bool(config.get("use_mediainfo")) else None
        )
        streams = parse_probe_streams(probe_payload, config, mediainfo_languages=mediainfo_languages)
        streams = _suppress_duplicate_fallbacks(streams)
        if _as_bool(config.get("hi_fallback")):
            _apply_hi_fallback(streams, requested)
        results = []
        for stream in streams:
            if not _language_requested(stream["language"], requested):
                continue
            results.append(_candidate(video, path, stream))
        return results

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        if payload.get("provider") != PROVIDER_ID:
            raise ValueError("EmbeddedSubtitles payload belongs to a different provider")
        path = payload.get("path")
        stream_index = _int_or_none(payload.get("stream_index"))
        if not path or stream_index is None:
            raise ValueError("EmbeddedSubtitles download requires path and stream_index")
        fmt = payload.get("format") or "srt"
        content = self.extract_runner(path, stream_index, fmt, config or {})
        return _download_response(content or b"", fmt)


def _included_codecs(config):
    raw = (config or {}).get("included_codecs")
    if raw is None or raw == "":
        return set(DEFAULT_CODECS)
    if isinstance(raw, str):
        parts = re.split(r"[\s,]+", raw)
    else:
        parts = list(raw or [])
    codecs = {str(part).strip().lower() for part in parts if str(part).strip()}
    return codecs & SUPPORTED_CODECS if codecs else set(DEFAULT_CODECS)


def _language_from_stream(stream, config, mediainfo_lang=None):
    tags = stream.get("tags") or {}
    raw = str(tags.get("language") or "").strip()
    raw_ietf = str(tags.get("language_ietf") or "").strip()
    raw_mediainfo = str(mediainfo_lang or "").strip()
    language = _language_from_tag(raw)
    ietf_language = _language_from_tag(raw_ietf) if raw_ietf else None
    mediainfo_language = _language_from_tag(raw_mediainfo) if raw_mediainfo else None
    if language is not None:
        explicit_subtag = "-" in raw.replace("_", "-")
        # Apply optional mediainfo refinement first when it matches the same base
        # language. Unsupported regions/scripts (such as en-US) collapse cleanly
        # to the base language, while Chinese script tags (zh-Hans, zh-Hant) map
        # to Bazarr's modeled variants (zho, zho-TW, zho-HK) without scripts.
        if mediainfo_language is not None and mediainfo_language["alpha3"] == language["alpha3"]:
            mi_country = _country(mediainfo_language)
            if mi_country:
                language["country_alpha2"] = mi_country
            elif "-" in raw_mediainfo.replace("_", "-"):
                logger.debug(
                    "mediainfo language %r has no offered region/script for %r, keeping base language",
                    raw_mediainfo,
                    language["alpha3"],
                )
            if ("-" in raw_mediainfo.replace("_", "-")) or bool(mi_country):
                explicit_subtag = True
        if ietf_language is not None and ietf_language["alpha3"] == language["alpha3"]:
            ietf_country = _country(ietf_language)
            if ietf_country:
                language["country_alpha2"] = ietf_country
            if ("-" in raw_ietf.replace("_", "-")) or bool(ietf_country):
                explicit_subtag = True
        # Only a bare language tag may be refined from the title. A tag that
        # carries a subtag (on language, language_ietf, or mediainfo) is an
        # explicit statement and wins, whether the subtag maps to a modeled
        # region (pt-BR, zh-HK, zh-Hant) or an unmodeled one (en-US, pt-PT,
        # zh-Hans).
        if not explicit_subtag and not _country(language):
            region = _region_from_title(language["alpha3"], tags.get("title"))
            if region:
                language["country_alpha2"] = region
        return language, language["alpha3"], False
    if ietf_language is not None:
        bare_tag = ("-" not in raw_ietf.replace("_", "-")) and not _country(ietf_language)
        if bare_tag:
            region = _region_from_title(ietf_language["alpha3"], tags.get("title"))
            if region:
                ietf_language["country_alpha2"] = region
        return ietf_language, ietf_language["alpha3"], False
    if _as_bool((config or {}).get("unknown_as_fallback")):
        fallback = _language_from_tag((config or {}).get("fallback_lang") or "eng")
        if fallback is not None:
            return fallback, f"{raw or 'und'} -> {fallback['alpha3']}", True
    return None, raw, False


def _language_from_tag(tag):
    value = str(tag or "").strip().lower().replace("_", "-")
    if not value or value in {"und", "unknown"}:
        return None
    parts = [part for part in value.split("-") if part]
    if not parts:
        return None
    primary = parts[0]
    subtags = parts[1:]
    if primary == "yue":
        return {
            "alpha3": "zho",
            "alpha2": "zh",
            "country_alpha2": "HK",
            "hi": False,
            "forced": False,
        }
    alpha3 = ALIASES.get(primary, primary)
    if len(alpha3) == 2:
        alpha3 = ALPHA2_TO_ALPHA3.get(alpha3)
    if not alpha3:
        return None
    alpha3 = ALIASES.get(alpha3, alpha3)
    if len(alpha3) != 3:
        return None
    language = {
        "alpha3": alpha3,
        "alpha2": ALPHA3_TO_ALPHA2.get(alpha3),
        "hi": False,
        "forced": False,
    }
    country = _country_from_subtags(alpha3, subtags)
    if country:
        language["country_alpha2"] = country
    return language


def _country_from_subtags(alpha3, subtags):
    if not subtags:
        return None
    subtag_set = set(subtags)
    for country, markers in COUNTRY_SUBTAGS.get(alpha3, ()):
        if any(marker in subtag_set for marker in markers):
            return country
    return None


def _region_from_title(alpha3, title):
    """Return the modeled country for a base-language track whose title marks it.

    A marker is a whole word; a trailing `*` marks a word-start stem, so
    `brazil*` matches `Brazilian` and `latin*` matches `Latinoamérica`. Words
    are bounded by the title edge or a character outside [a-z0-9] after accents
    fold and underscores become hyphens, so `Pobre` never matches `pob`,
    `Platino` never matches `latin*`, `México` matches `mexic*`, and CJK
    characters bound `繁體` inside `繁體中文`. A `繁` marker directly after a
    Simplified character never matches: `简繁` and `簡繁` are mixed-script
    labels, not Traditional ones.
    """
    entries = TITLE_REGION_MARKERS.get(alpha3)
    if not entries:
        return None
    folded = unicodedata.normalize("NFKD", str(title or ""))
    value = "".join(char for char in folded if not unicodedata.combining(char)).lower()
    value = value.replace("_", "-")
    for country, markers in entries:
        for marker in markers:
            # `简繁中文` is a mixed-script label: its `繁` follows a Simplified
            # character, so it must not classify the track as Traditional.
            mixed_script = "(?<![简簡])" if marker.startswith("繁") else ""
            if marker.endswith("*"):
                pattern = rf"(?:^|[^a-z0-9]){mixed_script}{re.escape(marker[:-1])}[a-z]*(?:$|[^a-z0-9])"
            else:
                pattern = rf"(?:^|[^a-z0-9]){mixed_script}{re.escape(marker)}(?:$|[^a-z0-9])"
            if re.search(pattern, value):
                return country
    return None


def _language_payload(language):
    if isinstance(language, dict):
        payload = dict(language)
    else:
        payload = {"alpha3": str(language)}
    alpha3 = str(payload.get("alpha3") or "").lower()
    if not alpha3 and payload.get("alpha2"):
        alpha3 = ALPHA2_TO_ALPHA3.get(str(payload["alpha2"]).lower())
    alpha3 = ALIASES.get(alpha3, alpha3)
    payload["alpha3"] = alpha3
    payload.setdefault("alpha2", ALPHA3_TO_ALPHA2.get(alpha3))
    payload["hi"] = _as_bool(payload.get("hi"))
    payload["forced"] = _as_bool(payload.get("forced"))
    country = _country(payload)
    if country:
        payload["country_alpha2"] = country
    return payload


def _country(language):
    if not isinstance(language, dict):
        return None
    value = language.get("country_alpha2") or language.get("country") or language.get("region")
    return str(value).upper() if value else None


def _apply_hi_fallback(streams, requested):
    """Flip HI-only tracks to normal so a non-HI request can be satisfied.

    Mirrors the upstream Bazarr provider: for each requested non-HI language,
    if every matching stream (same alpha3, country and forced flag) is hearing
    impaired, drop their HI flag so the request still resolves to a candidate.
    """
    for language in requested or []:
        payload = _language_payload(language)
        if payload.get("hi"):
            continue
        group = [
            stream
            for stream in streams
            if stream["language"].get("alpha3") == payload.get("alpha3")
            and _country(stream["language"]) == _country(payload)
            and bool(stream["language"].get("forced")) == bool(payload.get("forced"))
        ]
        if group and all(stream["language"].get("hi") for stream in group):
            for stream in group:
                stream["language"]["hi"] = False


def _suppress_duplicate_fallbacks(streams):
    explicit_keys = {
        _language_key(stream["language"])
        for stream in streams
        if not stream.get("language_fallback")
    }
    return [
        stream
        for stream in streams
        if not stream.get("language_fallback")
        or _language_key(stream["language"]) not in explicit_keys
    ]


def _language_requested(stream_language, requested):
    stream_key = _language_key(stream_language)
    return any(_language_key(language) == stream_key for language in requested)


def _language_key(language):
    payload = _language_payload(language)
    return (
        payload.get("alpha3"),
        _country(payload),
        bool(payload.get("hi")),
        bool(payload.get("forced")),
    )


def _title_is_forced(title):
    return bool(FORCED_TITLE_RE.search(title or ""))


def _title_is_hi(title):
    return bool(HI_TITLE_RE.search(title or ""))


def _ffmpeg_muxer_for_format(fmt):
    return "webvtt" if fmt == "vtt" else fmt


def _provider_format_for_codec(codec):
    if codec == "ass":
        return "ass"
    if codec == "webvtt":
        return "vtt"
    return "srt"


def _video_path(video):
    for key in ("original_path", "path", "name"):
        value = (video or {}).get(key)
        if value:
            return str(value)
    return None


def _matches(video):
    if (video or {}).get("kind") == "episode":
        return ["series", "season", "episode", "hash"]
    return ["title", "hash"]


def _candidate(video, path, stream):
    filename = _filename(video, stream)
    release_info = stream.get("title") or filename
    stream_id = hashlib.sha1(f"{path}\0{stream['index']}".encode("utf-8")).hexdigest()[:16]
    language = dict(stream["language"])
    return {
        "provider": PROVIDER_ID,
        "id": f"embeddedsubtitles-{stream_id}",
        "language": language,
        "release_info": release_info,
        "filename": filename,
        "matches": _matches(video),
        "score": 100,
        "score_without_hash": 80,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": bool(language.get("hi")),
        "display": {
            "source": "embedded",
            "codec": stream["codec"],
            "stream": stream["index"],
            # Cosmetic track-language label only. Must NOT be keyed "language":
            # the host splats display keys onto the Subtitle via setattr, and a
            # string under "language" overwrites the babelfish Language object.
            "track_language": stream.get("display_language") or language.get("alpha3"),
            "default": stream.get("default", False),
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "path": path,
            "stream_index": stream["index"],
            "codec": stream["codec"],
            "format": stream["format"],
        },
    }


def _filename(video, stream):
    base = os.path.basename(_video_path(video) or "embedded")
    stem = os.path.splitext(base)[0] or "embedded"
    language = stream["language"]["alpha3"]
    flags = []
    if stream["language"].get("forced"):
        flags.append("forced")
    if stream["language"].get("hi"):
        flags.append("hi")
    suffix = ".".join([language] + flags + [stream["format"]])
    return f"{stem}.{suffix}"


def _download_response(content, fmt):
    fmt = fmt if fmt in CONTENT_TYPES else "srt"
    return {
        "content_b64": base64.b64encode(content).decode("ascii") if content else "",
        "content_sha256": hashlib.sha256(content).hexdigest() if content else "",
        "content_type": CONTENT_TYPES.get(fmt, "application/x-subrip"),
        "format": fmt,
        "encoding": "utf-8" if content else None,
        "empty": not bool(content),
    }


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _timeout(config, default=30):
    try:
        value = int((config or {}).get("timeout_seconds") or default)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, 3600))
