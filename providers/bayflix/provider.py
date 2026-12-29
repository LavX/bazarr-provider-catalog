"""Bayflix provider for the Bazarr+ Provider Hub catalog.

Bayflix is a Bulgarian subtitle service exposing a JSON search endpoint and
archive downloads (ZIP, RAR, or 7z) at ``https://bayflix.sb``. No account or
API key is required.
"""

import base64
import hashlib
import io
import json
import math
import os
import re
import stat
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
import zlib

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "bayflix"
BASE_URL = "https://bayflix.sb"
ALLOWED_HOST = "bayflix.sb"
SEARCH_URL = BASE_URL + "/api/subtitles/search"
DOWNLOAD_URL = BASE_URL + "/api/subtitles/download/{file_id}"
HTTP_TIMEOUT_SECONDS = 20
DOWNLOAD_TIMEOUT_SECONDS = 30
# Search responses are small JSON arrays; downloads are archives capped at
# 32 MiB by the host, so larger bodies could never be accepted.
MAX_SEARCH_BYTES = 4 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
# Mirror the host's archive limits so oversized or unsafe ZIPs fail early.
MAX_ARCHIVE_MEMBERS = 5000
MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 64 * 1024 * 1024
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
LANGUAGE_ALPHA3 = "bul"
LANGUAGE_ALPHA2 = "bg"
# Bayflix serves Bulgarian subtitles only and exposes no hearing-impaired or
# forced flags, so the result language is fixed.
LANGUAGE = {
    "alpha3": LANGUAGE_ALPHA3,
    "alpha2": LANGUAGE_ALPHA2,
    "hi": False,
    "forced": False,
}

_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EPISODE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[Ee](\d{1,3})(?![A-Za-z0-9])")
_EPISODE_ALT_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})x(\d{1,3})(?![A-Za-z0-9])")
_FPS_RE = re.compile(r"FPS:\s*(\d+(?:\.\d+)?)", re.I)
_CDS_RE = re.compile(r"CDs?:\s*(\d+)", re.I)
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_TRAILING_DIGITS_RE = re.compile(r"^(.*[a-z])\d{1,2}$")
_RESOLUTION_TOKEN_RE = re.compile(r"\d{3,4}[pi]")
_LANGUAGE_ANNOTATION_BRACKET_RE = re.compile(
    rf"\[(?:{LANGUAGE_ALPHA2}|{LANGUAGE_ALPHA3})\]$", re.IGNORECASE
)
_LANGUAGE_ANNOTATION_HYPHEN_RE = re.compile(
    rf"-(?:{LANGUAGE_ALPHA2}|{LANGUAGE_ALPHA3})$", re.IGNORECASE
)

_MOVIE_MEDIA_TYPES = frozenset({"movie", "film"})
_TV_MEDIA_TYPES = frozenset({"tv", "series", "episode", "show"})

_SOURCE_TOKENS = {
    "Blu-ray": ["bluray", "blueray", "brrip", "bdrip", "bd"],
    "Web": ["web", "webrip", "webdl", "web-dl", "web-dlrip"],
    "WEB-DL": ["webdl", "web-dl", "web"],
    "WEBRip": ["webrip", "web-rip", "web"],
    "HDTV": ["hdtv"],
    "DVD": ["dvd", "dvdrip"],
    "TS": ["ts", "telesync"],
    "CAM": ["cam", "camrip"],
    "HDRip": ["hdrip"],
}
_VIDEO_CODEC_TOKENS = {
    "H.264": ["h264", "x264", "avc"],
    "H.265": ["h265", "x265", "hevc"],
    "DivX": ["divx"],
    "XviD": ["xvid"],
    "AV1": ["av1"],
    "VP9": ["vp9"],
}
_AUDIO_CODEC_TOKENS = {
    "AAC": ["aac"],
    "DTS": ["dts", "dts-x", "dts-es"],
    "DTS-HD": ["dtshd", "dts-hd"],
    "FLAC": ["flac"],
    "MP3": ["mp3"],
    "TrueHD": ["truehd"],
}
_AC3_TOKENS = ["ac3", "dd", "dd-ex", "dolby digital"]
_EAC3_TOKENS = ["eac3", "ddp", "dolby digital plus"]
_DOLBY_DIGITAL_PLUS_TOKENS = {"dolby", "digital", "plus"}
_STREAMING_SERVICE_TOKENS = {
    "HBO Max": ["hmax", "hbo"],
    "Amazon Prime": ["amzn", "amazon", "prime"],
    "Netflix": ["nf", "netflix"],
    "Disney+": ["dsnp", "disney"],
    "Apple TV+": ["atvp", "apple tv"],
    "Hulu": ["hulu"],
    "Peacock": ["pcok", "peacock"],
    "Paramount+": ["pmtp", "paramount"],
    "Crunchyroll": ["crch", "crunchyroll"],
    "HIDIVE": ["hidive"],
}
_ATTRIBUTE_KEYS = (
    "source",
    "resolution",
    "video_codec",
    "audio_codec",
    "release_group",
    "streaming_service",
    "edition",
)
_IDENTITY_ATTRIBUTE_KEYS = ("source", "streaming_service", "release_group")
_AMBIGUOUS_SOURCE_TOKENS = frozenset({"bd", "web", "ts", "cam", "dvd"})
_BODY_MODIFIER_TOKENS = frozenset(
    {
        "atmos",
        "remux",
        "hybrid",
        "proper",
        "repack",
        "extended",
        "remastered",
        "unrated",
        "dual",
        "audio",
        "internal",
        "limited",
        "hdr",
        "hdr10",
        "10bit",
        "dv",
        "dovi",
        "sdr",
        "uhd",
        "ma",
    }
)


def _coerce_text(value):
    """Collapse a video-metadata value to a single string."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def _normalize(text):
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _normalize_tokens(text):
    return [token for token in _normalize(_coerce_text(text)).split(" ") if token]


def _release_tokens(text):
    if not text:
        return set()
    return {chunk for chunk in re.split(r"[^A-Za-z0-9]+", str(text).lower()) if chunk}


def _has_token(release_tokens, candidates):
    for token in candidates:
        if not token:
            continue
        chunks = [chunk for chunk in re.split(r"[^A-Za-z0-9]+", str(token).lower()) if chunk]
        if chunks and all(chunk in release_tokens for chunk in chunks):
            return True
    return False


def _multi_token_present(release_tokens, value):
    if not value:
        return False
    chunks = [chunk for chunk in re.split(r"[^A-Za-z0-9]+", str(value).lower()) if chunk]
    return bool(chunks) and all(chunk in release_tokens for chunk in chunks)


def _tag_synonym_chunks(*tables):
    for table in tables:
        synonyms = list(table)
        if isinstance(table, dict):
            synonyms.extend(token for tokens in table.values() for token in tokens)
        for synonym in synonyms:
            yield _normalize_tokens(synonym)


_COMPOUND_TAG_BOUNDARIES = {
    pair
    for chunks in _tag_synonym_chunks(
        _SOURCE_TOKENS,
        _VIDEO_CODEC_TOKENS,
        _AUDIO_CODEC_TOKENS,
        _STREAMING_SERVICE_TOKENS,
        _AC3_TOKENS,
        _EAC3_TOKENS,
    )
    for pair in zip(chunks, chunks[1:])
}
_BODY_TAG_TOKENS = (
    {
        chunk
        for chunks in _tag_synonym_chunks(
            _VIDEO_CODEC_TOKENS,
            _AUDIO_CODEC_TOKENS,
            _STREAMING_SERVICE_TOKENS,
            _AC3_TOKENS,
            _EAC3_TOKENS,
        )
        for chunk in chunks
    }
    | {
        chunk
        for chunks in _tag_synonym_chunks(_SOURCE_TOKENS)
        for chunk in chunks
        if chunk not in _AMBIGUOUS_SOURCE_TOKENS
    }
    | set(_DOLBY_DIGITAL_PLUS_TOKENS)
    | _BODY_MODIFIER_TOKENS
)
_RELEASE_TAG_TOKENS = _BODY_TAG_TOKENS | {
    chunk
    for chunks in _tag_synonym_chunks(_SOURCE_TOKENS)
    for chunk in chunks
}


def _valid_file_id(value):
    """True when value is a safe Bayflix subtitle id for URL construction."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or stripped in (".", "..") or ".." in stripped:
        return False
    return _FILE_ID_RE.fullmatch(stripped) is not None


def _normalize_download_url(raw_url):
    """Resolve and validate a download URL, restricting it to https://bayflix.sb."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    resolved = urllib.parse.urljoin(BASE_URL + "/", cleaned)
    parsed = urllib.parse.urlsplit(resolved)
    if parsed.scheme != "https":
        return None
    if parsed.hostname != ALLOWED_HOST:
        return None
    if parsed.port not in (None, 443):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    path_parts = [part for part in parsed.path.split("/") if part]
    if not path_parts or any(part in (".", "..") for part in path_parts):
        return None
    return urllib.parse.urlunsplit((parsed.scheme, ALLOWED_HOST, parsed.path, parsed.query, ""))


def _extract_fps(description):
    """Parse an FPS float from a Bayflix item description."""
    match = _FPS_RE.search(str(description or ""))
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _extract_cds(description):
    """Parse a disc count integer from a Bayflix item description."""
    match = _CDS_RE.search(str(description or ""))
    if not match:
        return None
    try:
        value = int(match.group(1))
    except ValueError:
        return None
    return value if value > 0 else None


def _extract_year(item):
    """Parse a 4-digit release year from ``item['release_date']``."""
    raw = (item or {}).get("release_date")
    if not isinstance(raw, str):
        return None
    prefix = raw.strip()[:4]
    if len(prefix) == 4 and prefix.isdigit() and prefix[0] != "0":
        return int(prefix)
    return None


def _episode_tuple(text):
    """Extract ``(season, episode)`` from SxxExx or NxNN tokens."""
    if not text:
        return None
    text_str = str(text)
    match = _EPISODE_TOKEN_RE.search(text_str)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _EPISODE_ALT_RE.search(text_str)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None


def _wanted_episode(video):
    """Return ``(season, episode)`` ints for an episode video, else None."""
    if (video or {}).get("kind") != "episode":
        return None
    season = video.get("season")
    episode = video.get("episode")
    if isinstance(season, bool) or isinstance(episode, bool):
        return None
    if season is None or episode is None:
        return None
    try:
        return int(season), int(episode)
    except (TypeError, ValueError):
        return None


def _search_title(video):
    """Return the title query string sent to Bayflix's search API."""
    video = video or {}
    kind = video.get("kind")
    if kind == "episode":
        if _wanted_episode(video) is None:
            return None
        series = (_coerce_text(video.get("series")) or "").strip()
        return series or None
    if kind == "movie":
        title = (_coerce_text(video.get("title")) or "").strip()
        return title or None
    return None


def _release_names(item):
    """Return non-empty release name strings from an item."""
    releases = (item or {}).get("release_name")
    if isinstance(releases, str):
        stripped = releases.strip()
        return [stripped] if stripped else []
    if isinstance(releases, list):
        return [name.strip() for name in releases if isinstance(name, str) and name.strip()]
    return []


def _description_release_lines(item):
    """Return non-empty description lines excluding FPS/CD metadata lines."""
    description = (item or {}).get("description")
    if not isinstance(description, str) or not description.strip():
        return []
    lines = []
    for raw_line in description.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _FPS_RE.search(line) or _CDS_RE.search(line):
            continue
        lines.append(line)
    return lines


def _requested_language(languages):
    """Return the fixed Bulgarian language dict when plain Bulgarian is requested."""
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        if language.get("hi") or language.get("forced"):
            continue
        alpha3 = (language.get("alpha3") or "").lower()
        alpha2 = (language.get("alpha2") or "").lower()
        if alpha3 == LANGUAGE_ALPHA3 or alpha2 == LANGUAGE_ALPHA2:
            return dict(LANGUAGE)
    return None


def _parse_search_results(body):
    """Parse a Bayflix JSON search response into a list of valid item dicts."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, ValueError) as error:
        raise ValueError("Bayflix returned an unreadable search response") from error
    if payload is None:
        return []
    if not isinstance(payload, list):
        raise ValueError("Bayflix search response is not a JSON list")
    return [item for item in payload if isinstance(item, dict) and _valid_file_id(item.get("_id"))]


def _matches_movie(item, video):
    """True when a search item is compatible with a movie request."""
    if (video or {}).get("kind") != "movie":
        return True
    media_type = (_coerce_text(item.get("media_type")) or "").strip().lower()
    if media_type in _TV_MEDIA_TYPES:
        return False
    video_year = video.get("year")
    if not video_year or isinstance(video_year, bool):
        return True
    release_year = _extract_year(item)
    if release_year is None:
        return True
    try:
        return abs(release_year - int(video_year)) <= 1
    except (TypeError, ValueError):
        return True


def _matches_episode(item, video):
    """True when a search item covers the requested season and episode."""
    if (video or {}).get("kind") != "episode":
        return True
    media_type = (_coerce_text(item.get("media_type")) or "").strip().lower()
    if media_type in _MOVIE_MEDIA_TYPES:
        return False
    wanted = _wanted_episode(video)
    if wanted is None:
        return False
    for release in _release_names(item):
        if _episode_tuple(release) == wanted:
            return True
    for line in str(item.get("description") or "").splitlines():
        if _episode_tuple(line) == wanted:
            return True
    return False


def _titles_match(video_text, item):
    """True when the item's title matches the video's title on normalized tokens."""
    video_tokens = set(_normalize_tokens(video_text))
    if not video_tokens:
        return False
    candidate_tokens = set(_normalize_tokens((item or {}).get("title")))
    return bool(candidate_tokens) and candidate_tokens == video_tokens


def _audio_tokens(release):
    text = re.sub(r"(?<![A-Za-z0-9])dd\+", "ddp", str(release or ""), flags=re.IGNORECASE)
    tokens = _release_tokens(text)
    stripped = set()
    for token in tokens:
        match = _TRAILING_DIGITS_RE.match(token)
        if match:
            stripped.add(match.group(1))
    return tokens | stripped


def _audio_codec_matches(audio_codec, release):
    tokens = _audio_tokens(release)
    if audio_codec == "EAC3":
        return _has_token(tokens, _EAC3_TOKENS)
    if audio_codec == "AC3":
        if _DOLBY_DIGITAL_PLUS_TOKENS <= tokens:
            return False
        return _has_token(tokens, _AC3_TOKENS)
    token_list = _AUDIO_CODEC_TOKENS.get(audio_codec)
    if token_list:
        return _has_token(tokens, token_list)
    return _multi_token_present(tokens, audio_codec)


def _is_year_chunk(chunk):
    return len(chunk) == 4 and chunk.isdigit() and chunk[0] != "0"


def _is_body_chunk(chunk, dot_or_space=False):
    if chunk in _BODY_TAG_TOKENS or (dot_or_space and chunk in _AMBIGUOUS_SOURCE_TOKENS):
        return True
    stripped = _TRAILING_DIGITS_RE.match(chunk)
    if stripped and stripped.group(1) in _BODY_TAG_TOKENS:
        return True
    return _RESOLUTION_TOKEN_RE.fullmatch(chunk) is not None


def _chunks_body_signal(chunks, dot_or_space=False):
    for chunk in chunks:
        if _is_body_chunk(chunk, dot_or_space):
            return "tags"
    non_year = [chunk for chunk in chunks if not _is_year_chunk(chunk)]
    if non_year and all(chunk in _AMBIGUOUS_SOURCE_TOKENS for chunk in non_year):
        return None
    if any(_is_year_chunk(chunk) for chunk in chunks):
        return "year"
    return None


def _segment_body_signal(segment, dot_or_space=False):
    return _chunks_body_signal(_normalize_tokens(segment), dot_or_space)


def _is_group_tail_chunk(chunk):
    return (
        chunk in _BODY_MODIFIER_TOKENS
        or chunk.isdigit()
        or re.fullmatch(r"cd\d+", chunk) is not None
        or chunk in (LANGUAGE_ALPHA2, LANGUAGE_ALPHA3)
        or chunk in ("hi", "sdh")
    )


def _segment_is_annotated_group(segment, dot_or_space=False):
    chunks = _normalize_tokens(segment)
    index = 0
    while index < len(chunks) and not _is_body_chunk(chunks[index], dot_or_space):
        index += 1
    if index == 0 or index == len(chunks):
        return False
    return all(_is_group_tail_chunk(chunk) for chunk in chunks[index:])


def _tokens_without_title(chunks, title_chunks):
    if not title_chunks:
        return chunks
    for start in range(len(chunks) - len(title_chunks) + 1):
        if chunks[start : start + len(title_chunks)] == title_chunks:
            return chunks[:start] + chunks[start + len(title_chunks) :]
    title_tokens = set(title_chunks)
    index = 0
    while index < len(chunks) and chunks[index] in title_tokens:
        index += 1
    return chunks[index:]


def _is_short_digit_run(segment):
    chunks = _normalize_tokens(segment)
    return bool(chunks) and all(len(chunk) <= 2 and chunk.isdigit() for chunk in chunks)


def _is_channel_fragment(parts, index):
    if not _is_short_digit_run(parts[index]):
        return False
    for position in range(index - 1, max(index - 5, -1), -1):
        previous = _normalize_tokens(parts[position])
        if previous and all(len(chunk) <= 2 and chunk.isdigit() for chunk in previous):
            continue
        return any(
            chunk in _BODY_TAG_TOKENS
            or _RESOLUTION_TOKEN_RE.fullmatch(chunk)
            or (
                (stripped := _TRAILING_DIGITS_RE.match(chunk)) is not None
                and stripped.group(1) in _BODY_TAG_TOKENS
            )
            for chunk in previous
        )
    return False


def _release_components(release):
    return [part for part in str(release or "").replace("\\", "/").split("/") if part]


def _strip_subtitle_extension(text):
    lowered = str(text or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return str(text)[: len(text) - len(extension)]
    return str(text)


def _component_stem(component):
    stem = _strip_subtitle_extension(component)
    stem = _LANGUAGE_ANNOTATION_BRACKET_RE.sub("", stem)
    segments = stem.split(".")
    if len(segments) > 1 and _normalize_tokens(segments[-1]) in (
        [LANGUAGE_ALPHA2],
        [LANGUAGE_ALPHA3],
    ):
        stem = ".".join(segments[:-1])
    return _LANGUAGE_ANNOTATION_HYPHEN_RE.sub("", stem).strip(" ._-")


def _title_pairs(title):
    chunks = _normalize_tokens(title)
    return set(zip(chunks, chunks[1:]))


def _trailing_annotation_start(parts):
    start = len(parts)
    while start > 0:
        chunks = _normalize_tokens(parts[start - 1])
        if not chunks or not all(
            _is_group_tail_chunk(chunk) and not chunk.isdigit() for chunk in chunks
        ):
            break
        start -= 1
    return start


def _trailing_group_parts(parts, title_pairs, title_chunks, dot_or_space=False):
    start = len(parts)
    stopped_by_tags = False
    annotation_start = _trailing_annotation_start(parts)
    while start > 1:
        candidate = start - 1
        before = _normalize_tokens(parts[candidate - 1])
        opening = _normalize_tokens(parts[candidate])
        if not opening:
            break
        if before:
            pair = (before[-1], opening[0])
            if pair in _COMPOUND_TAG_BOUNDARIES:
                stopped_by_tags = True
                break
            if pair in title_pairs:
                break
        if candidate >= annotation_start:
            start = candidate
            continue
        if dot_or_space and _is_channel_fragment(parts, candidate):
            stopped_by_tags = True
            break
        signal = _segment_body_signal(parts[candidate], dot_or_space)
        if signal is not None:
            if signal == "tags" and _segment_is_annotated_group(
                parts[candidate], dot_or_space
            ):
                start = candidate
                continue
            if signal == "tags":
                stopped_by_tags = True
            break
        start = candidate
    if start == 1 and not stopped_by_tags:
        stopped_by_tags = (
            _chunks_body_signal(
                _tokens_without_title(_normalize_tokens(parts[0]), title_chunks),
                dot_or_space,
            )
            == "tags"
        )
    return parts[start:], stopped_by_tags


def _release_body_and_group(component, title):
    stem = _component_stem(component)
    title_chunks = _normalize_tokens(title)
    title_pairs = _title_pairs(title)
    parts = stem.split("-")
    group, _ = _trailing_group_parts(parts, title_pairs, title_chunks)
    if group and not all(
        _is_group_tail_chunk(chunk)
        for part in group
        for chunk in _normalize_tokens(part)
    ):
        return "-".join(parts[: len(parts) - len(group)]), group, "-"
    for separator in (".", " "):
        parts = stem.split(separator)
        group, stopped_by_tags = _trailing_group_parts(
            parts, title_pairs, title_chunks, dot_or_space=True
        )
        if not group or not stopped_by_tags:
            continue
        if separator == "." and any(
            " " in part for part in parts[len(parts) - len(group) - 1 :]
        ):
            continue
        return (
            separator.join(parts[: len(parts) - len(group)]),
            group,
            separator,
        )
    return stem, [], ""


def _release_group_matches(component, requested_group, title):
    requested = _normalize_tokens(requested_group)
    if not requested:
        return False
    _, segments, separator = _release_body_and_group(component, title)
    if not segments:
        return False
    flat = [chunk for segment in segments for chunk in _normalize_tokens(segment)]
    if flat[: len(requested)] != requested:
        return False
    index = len(requested)
    for segment in segments:
        chunks = _normalize_tokens(segment)
        if index == 0:
            if separator == "-" and not all(_is_group_tail_chunk(chunk) for chunk in chunks):
                return False
            continue
        if index >= len(chunks):
            index -= len(chunks)
            continue
        index = 0
    return index == 0


def _source_tokens(release, title):
    title_chunks = _normalize_tokens(title)
    body, _, _ = _release_body_and_group(release, title)
    return set(_tokens_without_title(_normalize_tokens(body), title_chunks))


def _component_carries_release_tags(component, title):
    _, group, _ = _release_body_and_group(component, title)
    if group:
        return True
    return any(
        chunk in _RELEASE_TAG_TOKENS
        or _RESOLUTION_TOKEN_RE.fullmatch(chunk)
        or (
            (stripped := _TRAILING_DIGITS_RE.match(chunk)) is not None
            and stripped.group(1) in _RELEASE_TAG_TOKENS
        )
        for chunk in _source_tokens(component, title)
    )


def _component_attribute_matches(video, component, title):
    matched = set()
    tokens = _release_tokens(component)
    source = _coerce_text(video.get("source"))
    if source:
        source_tokens = _source_tokens(component, title)
        token_list = _SOURCE_TOKENS.get(source)
        if (token_list and _has_token(source_tokens, token_list)) or (
            token_list is None and _multi_token_present(source_tokens, source)
        ):
            matched.add("source")
    resolution = _coerce_text(video.get("resolution"))
    if resolution and str(resolution).lower() in tokens:
        matched.add("resolution")
    video_codec = _coerce_text(video.get("video_codec"))
    if video_codec:
        token_list = _VIDEO_CODEC_TOKENS.get(video_codec)
        if (token_list and _has_token(tokens, token_list)) or (
            token_list is None and _multi_token_present(tokens, video_codec)
        ):
            matched.add("video_codec")
    audio_codec = _coerce_text(video.get("audio_codec"))
    if audio_codec and _audio_codec_matches(audio_codec, component):
        matched.add("audio_codec")
    release_group = _coerce_text(video.get("release_group"))
    if release_group and _release_group_matches(component, release_group, title):
        matched.add("release_group")
    streaming_service = _coerce_text(video.get("streaming_service"))
    if streaming_service:
        token_list = _STREAMING_SERVICE_TOKENS.get(streaming_service)
        if (token_list and _has_token(tokens, token_list)) or (
            token_list is None and _multi_token_present(tokens, streaming_service)
        ):
            matched.add("streaming_service")
    edition = _coerce_text(video.get("edition"))
    if edition and _multi_token_present(tokens, edition):
        matched.add("edition")
    return matched


def _release_attribute_matches(video, item, releases):
    matched = set()
    title = (item or {}).get("title") or ""
    for release in releases:
        components = _release_components(release)
        for component in reversed(components):
            component_matches = _component_attribute_matches(video, component, title)
            if component_matches or _component_carries_release_tags(component, title):
                matched.update(component_matches)
                break
    return [key for key in _ATTRIBUTE_KEYS if key in matched]


def _derive_matches(video, item):
    """Compute the subliminal-shaped match list for one Bayflix item."""
    video = video or {}
    item = item or {}
    matches = []
    kind = video.get("kind")
    releases = _release_names(item)
    candidate_releases = releases or _description_release_lines(item)
    release_year = _extract_year(item)

    if kind == "movie":
        if _titles_match(video.get("title"), item):
            matches.append("title")
        year = video.get("year")
        if year and not isinstance(year, bool):
            try:
                wanted_year = int(year)
            except (TypeError, ValueError):
                wanted_year = None
            if wanted_year is not None and (
                release_year == wanted_year
                or any(str(wanted_year) in _release_tokens(rel) for rel in candidate_releases)
            ):
                matches.append("year")
    elif kind == "episode":
        if _titles_match(video.get("series"), item):
            matches.append("series")
        wanted = _wanted_episode(video)
        if wanted is not None:
            season, episode = wanted
            ep_texts = list(releases) + str(item.get("description") or "").splitlines()
            for text in ep_texts:
                tag = _episode_tuple(text)
                if tag is not None and tag[0] == season:
                    matches.append("season")
                    break
            for text in ep_texts:
                if _episode_tuple(text) == (season, episode):
                    matches.append("episode")
                    break
        year = video.get("year")
        if year and not isinstance(year, bool):
            try:
                wanted_year = int(year)
            except (TypeError, ValueError):
                wanted_year = None
            if wanted_year is not None and (
                release_year == wanted_year
                or any(str(wanted_year) in _release_tokens(rel) for rel in candidate_releases)
            ):
                matches.append("year")

    matches.extend(_release_attribute_matches(video, item, candidate_releases))
    return list(dict.fromkeys(matches))


def _compute_score(video, matches):
    """Heuristic score in [60, 100] derived from the match list."""
    kind = (video or {}).get("kind")
    if kind == "movie":
        if "title" in matches and "year" in matches:
            return 100
        if "title" in matches:
            return 90
        return 60
    if kind == "episode":
        if "episode" in matches:
            return 95
        if "season" in matches:
            return 90
        if "series" in matches:
            return 85
        return 60
    return 60


def _result_filename(item):
    """Return a clean display filename for a Bayflix search candidate."""
    releases = _release_names(item)
    if releases:
        name = releases[0].strip()
        if name.lower().endswith(SUBTITLE_EXTENSIONS):
            return name
        return f"{name}.srt"
    file_id = str((item or {}).get("_id") or "subtitle").strip()
    return f"bayflix.{file_id}.{LANGUAGE_ALPHA2}.srt"


def _member_basename(name):
    return str(name).replace("\\", "/").rsplit("/", 1)[-1]


def _is_subtitle_member(name):
    normalized = str(name or "").replace("\\", "/")
    if not normalized or normalized.endswith("/"):
        return False
    parts = [part for part in normalized.split("/") if part]
    if not parts or any(part == "__MACOSX" for part in parts):
        return False
    base = parts[-1]
    if base.startswith("."):
        return False
    return os.path.splitext(base)[1].lower() in SUBTITLE_EXTENSIONS


_FORCED_MEMBER_TOKENS = frozenset({"forced", "forcedsub", "forcedsubs"})
_ASS_SECTION_HEADERS = (b"[script info]", b"[v4 styles]", b"[v4+ styles]")
_MULTIPART_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?P<kind>cd|disc|disk|part)[\s._-]{0,3}(?P<num>\d{1,2})(?![a-z0-9])",
    re.I,
)
_EPISODE_KEYWORD_RE = re.compile(
    r"(?<![a-z0-9])(?:episode|ep|e)[\s._-]{0,2}(\d{1,3})(?![a-z0-9])",
    re.I,
)
_SEASON_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:season[\s._-]{0,2}|s)(\d{1,2})(?![a-z0-9])",
    re.I,
)


def _is_forced_member(name):
    parts = [part for part in str(name or "").replace("\\", "/").split("/") if part]
    if not parts:
        return False
    segments = [*parts[:-1], os.path.splitext(parts[-1])[0]]
    return any(
        token in _FORCED_MEMBER_TOKENS
        for segment in segments
        for token in _NON_ALNUM_RE.split(segment.lower())
    )


def _partition_forced_members(names):
    eligible = []
    excluded = []
    for name in names:
        if _is_forced_member(name):
            excluded.append(name)
        else:
            eligible.append(name)
    return eligible, excluded


def _standalone_episode_number(name):
    match = _EPISODE_KEYWORD_RE.search(_member_basename(name))
    return int(match.group(1)) if match else None


def _explicit_season(name):
    tup = _episode_tuple(_member_basename(name))
    if tup is not None:
        return tup[0]
    normalized = str(name or "").replace("\\", "/")
    match = _SEASON_ONLY_RE.search(normalized)
    return int(match.group(1)) if match else None


def _matches_sxe(name, season, episode):
    tup = _episode_tuple(_member_basename(name))
    if tup is None:
        return False
    if season is not None:
        return tup == (season, episode)
    return tup[1] == episode


def _matches_standalone_episode(name, season, episode):
    if _episode_tuple(_member_basename(name)) is not None:
        return False
    member_season = _explicit_season(name)
    if season is not None and member_season is not None and member_season != season:
        return False
    return _standalone_episode_number(name) == episode


def _member_has_episode_or_conflicting_season(name, season):
    if _episode_tuple(_member_basename(name)) is not None:
        return True
    if _standalone_episode_number(name) is not None:
        return True
    member_season = _explicit_season(name)
    return season is not None and member_season is not None and member_season != season


def _select_episode_archive_member(eligible, excluded, payload):
    season = _non_negative_int(payload.get("season"))
    episode = _non_negative_int(payload.get("episode"))
    if episode is not None:
        matched = [name for name in eligible if _matches_sxe(name, season, episode)]
        if matched:
            return {"member": _select_release_member(matched, payload), "decision": "pin"}
        alt_matched = [name for name in eligible if _matches_standalone_episode(name, season, episode)]
        if alt_matched:
            return {"member": _select_release_member(alt_matched, payload), "decision": "pin"}
        if any(
            _matches_sxe(name, season, episode) or _matches_standalone_episode(name, season, episode)
            for name in excluded
        ):
            return {"member": None, "decision": "reject"}
        if any(_member_has_episode_or_conflicting_season(name, season) for name in eligible):
            return {"member": None, "decision": "reject"}
    if len(eligible) == 1:
        return {"member": eligible[0], "decision": "pin"}
    if excluded:
        return {"member": None, "decision": "reject"}
    return {"member": None, "decision": "defer"}


def _multipart_signature(name):
    parts = [part for part in str(name or "").replace("\\", "/").split("/") if part]
    if not parts:
        return None
    path_without_ext = "/".join([*parts[:-1], os.path.splitext(parts[-1])[0]])
    matches = [
        (match.group("kind").lower().replace("disk", "disc"), int(match.group("num")))
        for match in _MULTIPART_TOKEN_RE.finditer(path_without_ext)
        if int(match.group("num")) > 0
    ]
    if not matches:
        return None
    kind, num = matches[-1]
    key = _normalize(_MULTIPART_TOKEN_RE.sub(" ", path_without_ext))
    return (kind, key), num


def _multipart_movie_members(names):
    groups = {}
    for name in names:
        sig = _multipart_signature(name)
        if sig is None:
            continue
        group_key, part_num = sig
        groups.setdefault(group_key, []).append((name, part_num))
    multipart = set()
    for entries in groups.values():
        if len({part_num for _name, part_num in entries}) >= 2:
            multipart.update(name for name, _part_num in entries)
    return multipart


def _select_movie_zip_member(eligible, payload, url):
    multipart = _multipart_movie_members(eligible)
    single_members = [name for name in eligible if name not in multipart]
    if not single_members:
        raise ValueError(f"Bayflix download {url} carries a multipart movie subtitle archive")
    return _select_release_member(single_members, payload)


def _is_safe_archive_member_name(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or ".." in normalized.split("/"):
        return False
    return not (len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":")


def _repack_zip_members(bundle, member_names, url):
    """Build an in-memory ZIP containing only the selected safe members."""
    for info in bundle.infolist():
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f"Bayflix download {url} carries a symbolic link member")

    output = io.BytesIO()
    total_bytes = 0
    seen = set()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as filtered:
        for name in member_names:
            if name in seen:
                continue
            seen.add(name)
            if not _is_safe_archive_member_name(name):
                raise ValueError(f"Bayflix download {url} carries an unsafe archive member path")
            info = bundle.getinfo(name)
            if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                raise ValueError(f"Bayflix download {url} member exceeds size limit")
            if total_bytes + info.file_size > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError(f"Bayflix download {url} decompresses past size limit")
            read_limit = min(MAX_ARCHIVE_MEMBER_BYTES, MAX_ARCHIVE_TOTAL_BYTES - total_bytes)
            try:
                with bundle.open(info, "r") as handle:
                    data = handle.read(read_limit + 1)
            except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
                raise ValueError(
                    f"Bayflix download {url} carries an unreadable archive member"
                ) from exc
            if len(data) > MAX_ARCHIVE_MEMBER_BYTES:
                raise ValueError(f"Bayflix download {url} member exceeds size limit")
            total_bytes += len(data)
            if total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError(f"Bayflix download {url} decompresses past size limit")
            filtered.writestr(name, data)

    repacked = output.getvalue()
    if len(repacked) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"Bayflix download {url} repacked archive exceeds size limit")
    return repacked


def _select_release_member(names, payload):
    """Pick the archive member whose release attributes best match the video."""
    payload = payload or {}
    video = payload.get("video") or {}
    if not video or len(names) < 2:
        return names[0]
    item = {"title": payload.get("title")}
    best_name = names[0]
    best_rank = (-1, -1)
    for name in names:
        matched = _release_attribute_matches(video, item, [name])
        rank = (
            len([key for key in matched if key in _IDENTITY_ATTRIBUTE_KEYS]),
            len(matched),
        )
        if rank > best_rank:
            best_name = name
            best_rank = rank
    return best_name


def _is_rar_archive(body):
    return bool(body) and (
        body.startswith(b"Rar!\x1a\x07\x00") or body.startswith(b"Rar!\x1a\x07\x01\x00")
    )


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _looks_like_html_or_json(body):
    head = (body or b"")[:1024].lstrip().removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if not head:
        return True
    if head.startswith(_ASS_SECTION_HEADERS):
        return False
    if head.startswith((b"<!doctype", b"<html", b"<?xml", b"<!--", b"{", b"[")):
        return True
    return b"<body" in head or b"<head" in head


def _detect_direct_subtitle_format(body):
    """Return subtitle format if raw bytes are a direct text subtitle, else None."""
    if not body or b"\x00" in body[:1024]:
        return None
    sample = body[:4096]
    stripped = sample.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip()
    stripped_lower = stripped.lower()
    if stripped_lower.startswith(_ASS_SECTION_HEADERS):
        return "ass"
    if _looks_like_html_or_json(body):
        return None
    if stripped.startswith(b"WEBVTT"):
        return "vtt"
    if any(header in stripped_lower for header in _ASS_SECTION_HEADERS):
        return "ass"
    if b"-->" in sample:
        return "srt"
    return None


def _sleep(config):
    delay = (config or {}).get("request_delay_ms")
    if not delay:
        return
    time.sleep(min(max(float(delay), 0.0), 5000.0) / 1000.0)


def _video_attributes(video):
    attributes = {key: _coerce_text((video or {}).get(key)) for key in _ATTRIBUTE_KEYS}
    return {key: value for key, value in attributes.items() if value}


def _non_negative_int(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


class _BayflixRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _normalize_download_url(urllib.parse.urljoin(req.full_url, newurl))
        if not target:
            if fp is not None:
                fp.close()
            raise ValueError("Bayflix redirect target must point to https://bayflix.sb")
        return super().redirect_request(req, fp, code, msg, headers, target)


class BayflixProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(_BayflixRedirectHandler())

    def search(self, video, languages, config):
        video = video or {}
        if _requested_language(languages) is None:
            return []
        title = _search_title(video)
        if not title:
            return []

        url = SEARCH_URL + "?" + urllib.parse.urlencode({"title": title})
        _sleep(config)
        body = self._http_get(url, timeout=HTTP_TIMEOUT_SECONDS)
        items = _parse_search_results(body)

        results = []
        seen_ids = set()
        for item in items:
            if not _matches_movie(item, video):
                continue
            if not _matches_episode(item, video):
                continue
            file_id = str(item.get("_id")).strip()
            if file_id in seen_ids:
                continue
            seen_ids.add(file_id)

            download_url = _normalize_download_url(item.get("subtitle_link")) or DOWNLOAD_URL.format(
                file_id=urllib.parse.quote(file_id, safe="")
            )
            releases = _release_names(item)
            desc_lines = _description_release_lines(item)
            item_title = str(item.get("title") or "").strip()
            release_info = "\n".join(releases or desc_lines) or item_title or file_id
            matches = _derive_matches(video, item)
            score = _compute_score(video, matches)
            fps = _extract_fps(item.get("description"))
            num_cds = _extract_cds(item.get("description"))

            payload = {
                "provider": PROVIDER_ID,
                "schema": 1,
                "file_id": file_id,
                "download_url": download_url,
                "kind": video.get("kind"),
                "title": item_title,
            }
            if video.get("kind") == "episode":
                payload["season"] = video.get("season")
                payload["episode"] = video.get("episode")
            attributes = _video_attributes(video)
            if attributes:
                payload["video"] = attributes

            display = {
                "source": PROVIDER_ID,
                "title": item_title,
                "download_url": download_url,
            }
            if fps is not None:
                display["fps"] = fps
            if num_cds is not None:
                display["num_cds"] = num_cds

            results.append(
                {
                    "provider": PROVIDER_ID,
                    "id": f"{PROVIDER_ID}-{file_id}",
                    "language": dict(LANGUAGE),
                    "release_info": release_info,
                    "filename": _result_filename(item),
                    "matches": matches,
                    "score": score,
                    "score_without_hash": score,
                    "score_out_of": 100,
                    "hash_verifiable": False,
                    "hearing_impaired_verifiable": False,
                    "hearing_impaired": False,
                    "page_link": download_url,
                    "display": display,
                    "provider_payload": payload,
                }
            )
        return results

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("Bayflix download payload belongs to another provider")

        raw_download_url = payload.get("download_url")
        if raw_download_url is not None:
            url = _normalize_download_url(raw_download_url)
            if not url:
                raise ValueError("Bayflix download_url must point to https://bayflix.sb")
        else:
            file_id = payload.get("file_id")
            if not _valid_file_id(file_id):
                raise ValueError("Bayflix download requires a valid file_id or download_url")
            url = DOWNLOAD_URL.format(file_id=urllib.parse.quote(str(file_id).strip(), safe=""))

        _sleep(config)
        body = self._http_get(
            url, timeout=DOWNLOAD_TIMEOUT_SECONDS, max_bytes=MAX_DOWNLOAD_BYTES
        )
        if not body:
            raise ValueError(f"Bayflix download {url} returned an empty body")

        if zipfile.is_zipfile(io.BytesIO(body)):
            return self._build_zip_archive_payload(body, url, payload)

        if _is_rar_archive(body) or _is_7z_archive(body):
            archive = {
                "archive_b64": base64.b64encode(body).decode("ascii"),
                "archive_sha256": hashlib.sha256(body).hexdigest(),
                "select_member": True,
            }
            if payload.get("kind") == "episode":
                season = _non_negative_int(payload.get("season"))
                episode = _non_negative_int(payload.get("episode"))
                if season is not None:
                    archive["season"] = season
                if episode is not None:
                    archive["episode"] = episode
            return archive

        subtitle_format = _detect_direct_subtitle_format(body)
        if subtitle_format is not None:
            normalized = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            return {
                "content_b64": base64.b64encode(normalized).decode("ascii"),
                "content_sha256": hashlib.sha256(normalized).hexdigest(),
                "content_type": "application/x-subrip" if subtitle_format == "srt" else "text/plain",
                "format": subtitle_format,
                "empty": False,
            }

        raise ValueError(f"Bayflix download {url} is not a supported archive or subtitle")

    def select_archive_member(self, provider_payload, language, members, config):
        """Select a non-forced member for host-listed RAR and 7z archives."""
        del language, config
        payload = dict(provider_payload or {})
        names = [
            name
            for name in (members or [])
            if isinstance(name, str) and _is_subtitle_member(name)
        ]
        eligible, excluded = _partition_forced_members(names)
        if not eligible:
            return {"member": None, "decision": "reject"}
        if payload.get("kind") == "episode":
            return _select_episode_archive_member(eligible, excluded, payload)
        try:
            member = _select_movie_zip_member(eligible, payload, payload.get("download_url") or "")
        except ValueError:
            return {"member": None, "decision": "reject"}
        return {"member": member, "decision": "pin"}

    def _build_zip_archive_payload(self, body, url, payload):
        with zipfile.ZipFile(io.BytesIO(body)) as bundle:
            member_names = bundle.namelist()
            if len(member_names) > MAX_ARCHIVE_MEMBERS:
                raise ValueError(f"Bayflix download {url} carries too many members")
            names = [name for name in member_names if _is_subtitle_member(name)]
            if not names:
                raise ValueError(f"Bayflix download {url} carries no subtitle member")

            eligible, excluded = _partition_forced_members(names)
            if not eligible:
                raise ValueError(f"Bayflix download {url} carries no non-forced subtitle member")

            archive_body = body
            member = None
            season = None
            episode = None
            if payload.get("kind") == "episode":
                season = _non_negative_int(payload.get("season"))
                episode = _non_negative_int(payload.get("episode"))
                wanted = (season, episode) if season is not None and episode is not None else None
                if wanted is not None:
                    matched = [
                        name
                        for name in eligible
                        if _episode_tuple(_member_basename(name)) == wanted
                    ]
                    if matched:
                        member = _select_release_member(matched, payload)
                    elif any(
                        _episode_tuple(_member_basename(name)) == wanted for name in excluded
                    ):
                        raise ValueError(
                            f"Bayflix download {url} carries no non-forced subtitle member "
                            f"for S{season:02d}E{episode:02d}"
                        )
                if member is None and excluded:
                    archive_body = _repack_zip_members(bundle, eligible, url)
            else:
                member = _select_movie_zip_member(eligible, payload, url)

        archive = {
            "archive_b64": base64.b64encode(archive_body).decode("ascii"),
            "archive_sha256": hashlib.sha256(archive_body).hexdigest(),
        }
        if member is not None:
            archive["member"] = member
        else:
            if season is not None:
                archive["season"] = season
            if episode is not None:
                archive["episode"] = episode
        return archive

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, max_bytes=MAX_SEARCH_BYTES):
        safe_url = _normalize_download_url(url)
        if not safe_url:
            raise ValueError("Bayflix request URL must point to https://bayflix.sb")
        request = urllib.request.Request(
            safe_url,
            headers={
                "User-Agent": self._user_agent,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": BASE_URL + "/",
            },
        )
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError(f"Bayflix response from {safe_url} exceeds {max_bytes} bytes")
        return body
