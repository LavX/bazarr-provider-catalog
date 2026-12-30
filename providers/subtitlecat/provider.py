"""SubtitleCat provider for the Bazarr+ Provider Hub catalog.

This module is loaded by the hub worker in an isolated process. HTTP uses the
Python standard library, with the pinned ua-generator dependency for identity.
"""

import base64 as _base64
import hashlib as _hashlib
import http.client
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "subtitlecat"
BASE_URL = "https://www.subtitlecat.com"
HTTP_TIMEOUT_SECONDS = 15
MAX_CANDIDATES_PER_QUERY = 10
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
# A body is read in pieces of up to this size, so a deadline is checked
# between them.
READ_PIECE_BYTES = 64 * 1024
# Wall clock for one whole search, every query and detail page included. It
# applies to every search, scheduled and manual ones as well as Discover.
# Discover calls a provider slow after 24 of its default 40 seconds, and
# stops waiting at 20 on an install set to the older 20 second limit. A real
# request runs a second or two past its socket timeout, because DNS, connect
# and TLS are timed separately, so the budget leaves that room. Past it the
# search starts no new request and returns what it already found.
SEARCH_BUDGET_SECONDS = 15


def build_queries(video):
    """Return the ordered list of search queries to try for the given video.

    The first entry is the precise query (title + year for movies, series +
    SxxExx for episodes). When the precise form has additional signal beyond
    the loose form, a single fallback loose query is appended.
    """
    video = video or {}
    kind = video.get("kind")
    if kind == "movie":
        title = (_coerce_text(video.get("title")) or "").strip()
        if not title:
            return []
        year = video.get("year")
        if year:
            return [f"{title} {year}", title]
        return [title]
    if kind == "episode":
        series = (_coerce_text(video.get("series")) or "").strip()
        season = video.get("season")
        episode = video.get("episode")
        if not series or season is None or episode is None:
            return []
        try:
            tag = f"S{int(season):02d}E{int(episode):02d}"
        except (TypeError, ValueError):
            return []
        return [f"{series} {tag}", series]
    return []


_ANCHOR_OPEN_RE = re.compile(rb"<a\b(?P<attrs>[^<>]*)>", re.IGNORECASE)
_HREF_DQ_ATTR_RE = re.compile(rb'\bhref="([^"]*)"', re.IGNORECASE)
_DETAIL_HREF_RE = re.compile(rb"^/?subs/(?P<id>\d+)/.+\.html$", re.IGNORECASE)
_TAG_RE = re.compile(rb"<[^<>]+>")
_WHITESPACE_RE = re.compile(rb"\s+")


def _strip_tags(text_bytes):
    return (
        _WHITESPACE_RE.sub(b" ", _TAG_RE.sub(b"", text_bytes))
        .strip()
        .decode("utf-8", errors="replace")
    )


_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)


def _normalize(text):
    if not text:
        return ""
    # NFKD decomposition strips diacritics on Latin script while leaving CJK
    # and other non-Latin codepoints intact, so they survive normalization
    # and contribute to title/series matching.
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _normalize_tokens(text):
    return [token for token in _normalize(_coerce_text(text)).split(" ") if token]


def _coerce_text(value):
    """Collapse a video-metadata value to a single hashable string.

    Subliminal occasionally serialises multi-value fields (notably
    ``audio_codec`` and ``source``) as a Python ``list`` inside the worker
    payload. Passing a list straight into ``dict.get`` or ``str.lower``
    raises ``TypeError: unhashable type: 'list'`` and crashes search.
    Strings pass through unchanged; lists/tuples are space-joined; anything
    else falls back to ``str()``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(v) for v in value if v not in (None, ""))
        return joined or None
    return str(value)


def _season_tag_in(candidate_norm, season):
    """True when ``candidate_norm`` contains a ``s<season>`` tag.

    Operates on the *spaced* normalized form (e.g. ``"breaking bad s01e02
    1080p"``). Accepts ``s1``/``s01``/``s001``; rejects ``s12`` when looking
    for season 1 (next char is a digit). Matching either ``e`` or a word
    boundary after the season number lets ``s01`` inside ``s01e02`` count
    while still excluding the ``s12``/``s10`` case.
    """
    pattern = rf"\bs0*{int(season)}(?=e|\W|$)"
    return re.search(pattern, candidate_norm) is not None


def _episode_tag_in(candidate_norm, season, episode):
    """True when ``candidate_norm`` contains ``s<season>e<episode>``.

    Operates on the spaced normalized form so that a real word boundary
    follows the episode number. This rejects spurious prefix matches: a
    request for episode 2 must not match a candidate tagged ``S01E20``.
    Padding is optional on both numbers (``s1e2`` and ``s01e02`` both
    match).
    """
    pattern = rf"\bs0*{int(season)}e0*{int(episode)}\b"
    return re.search(pattern, candidate_norm) is not None


def compute_score(video, candidate_title):
    """Heuristic score in [60, 100] for a candidate result.

    - 100: movie title + year both present in candidate.
    - 95:  episode series + SxxExx tag both present in candidate.
    - 90:  movie title present, no year.
    - 85:  episode series present, no SxxExx tag.
    - 60:  candidate looks unrelated.
    """
    candidate_norm = _normalize(candidate_title)
    candidate_tokens = set(_normalize_tokens(candidate_title))
    kind = (video or {}).get("kind")

    if kind == "movie":
        title_tokens = _normalize_tokens(video.get("title"))
        if title_tokens and all(t in candidate_tokens for t in title_tokens):
            year = video.get("year")
            if year and str(year) in candidate_tokens:
                return 100
            return 90
        return 60

    if kind == "episode":
        series_tokens = _normalize_tokens(video.get("series"))
        if series_tokens and all(t in candidate_tokens for t in series_tokens):
            try:
                season = int(video.get("season"))
                episode = int(video.get("episode"))
            except (TypeError, ValueError):
                season = episode = None
            if (
                season is not None
                and episode is not None
                and _episode_tag_in(candidate_norm, season, episode)
            ):
                return 95
            return 85
        return 60

    return 60


# Release-name match tables. Keys are the values bazarr/subliminal exposes on
# the Video object; the inner list is the set of synonymous tokens we'll look
# for inside a release title. Matching is case-insensitive on tokenized text.
_SOURCE_TOKENS = {
    "Blu-ray": ["bluray", "blueray", "brrip", "bdrip", "bd"],
    "Web": ["web", "webrip", "webdl", "web-dl"],
    "WEB-DL": ["webdl", "web-dl", "web"],
    "WEBRip": ["webrip", "web-rip", "web"],
    "HDTV": ["hdtv"],
    "DVD": ["dvd", "dvdrip"],
    "TS": ["ts", "telesync"],
    "CAM": ["cam", "camrip"],
    "HDRip": ["hdrip"],
}
_VIDEO_CODEC_TOKENS = {
    "H.264": ["h264", "x264"],
    "H.265": ["h265", "x265", "hevc"],
    "DivX": ["divx"],
    "XviD": ["xvid"],
}
_AUDIO_CODEC_TOKENS = {
    "AC3": ["ac3", "dd"],
    "EAC3": ["eac3", "ddp", "dd+"],
    "AAC": ["aac"],
    "DTS": ["dts"],
    "DTS-HD": ["dtshd", "dts-hd"],
    "FLAC": ["flac"],
    "MP3": ["mp3"],
    "TrueHD": ["truehd"],
}


def _release_tokens(text):
    if not text:
        return set()
    # Treat any non-alphanumeric run as a separator. Lowercased for matching.
    return {chunk for chunk in re.split(r"[^A-Za-z0-9]+", str(text).lower()) if chunk}


def _has_token(release_tokens, candidates):
    """Return True if any synonym in ``candidates`` is present in the release.

    Each entry may be a single token (``"bluray"``) or a multi-word value
    (``"DTS-HD"``, ``"WEB-DL"``); multi-word entries are split into
    alphanumeric chunks and require every chunk to appear in the release.
    """
    for token in candidates:
        if not token:
            continue
        chunks = [c for c in re.split(r"[^A-Za-z0-9]+", str(token).lower()) if c]
        if not chunks:
            continue
        if all(chunk in release_tokens for chunk in chunks):
            return True
    return False


def _multi_token_present(release_tokens, value):
    """Return True if every alphanumeric chunk of ``value`` is in the release.

    Used as a fallback for video metadata values that arrive as multi-word
    strings (e.g. ``"DTS-HD MA"``, ``"Blu-ray Remux"``, release groups with
    dots/dashes). The single-token form misses these; this splits ``value``
    on any non-alphanumeric run and requires every chunk to appear.
    """
    if not value:
        return False
    chunks = [c for c in re.split(r"[^A-Za-z0-9]+", str(value).lower()) if c]
    if not chunks:
        return False
    return all(chunk in release_tokens for chunk in chunks)


def derive_matches(video, candidate_title):
    """Compute the subliminal-shaped match set for a candidate.

    These keys feed into bazarr's downstream score calculation
    (``custom_libs/subliminal_patch/score.py``). Movie weights total ~180 and
    episode weights total ~360 (excluding hash). Returning more keys lifts
    the displayed score; the function only adds a key if the video metadata
    actually appears in the candidate's release name.
    """
    if not video:
        return []
    candidate_norm = _normalize(candidate_title)
    candidate_tokens = set(_normalize_tokens(candidate_title))
    candidate_release_tokens = _release_tokens(candidate_title)
    matches = []
    kind = video.get("kind")

    if kind == "movie":
        title_tokens = _normalize_tokens(video.get("title"))
        if title_tokens and all(t in candidate_tokens for t in title_tokens):
            matches.append("title")
        year = video.get("year")
        if year and str(year) in candidate_tokens:
            matches.append("year")
    elif kind == "episode":
        series_tokens = _normalize_tokens(video.get("series"))
        if series_tokens and all(t in candidate_tokens for t in series_tokens):
            matches.append("series")
        try:
            season = int(video.get("season"))
            episode = int(video.get("episode"))
        except (TypeError, ValueError):
            season = episode = None
        if season is not None and _season_tag_in(candidate_norm, season):
            matches.append("season")
        if (
            season is not None
            and episode is not None
            and _episode_tag_in(candidate_norm, season, episode)
        ):
            matches.append("episode")
        year = video.get("year")
        if year and str(year) in candidate_tokens:
            matches.append("year")
        episode_title_tokens = _normalize_tokens(video.get("episode_title"))
        if (
            episode_title_tokens
            and len(episode_title_tokens) > 1
            and all(t in candidate_tokens for t in episode_title_tokens)
        ):
            matches.append("title")

    # Release-name matches (apply to both movies and episodes). Each field
    # is coerced to a single string up front because bazarr/subliminal may
    # hand us list-valued metadata (e.g. multiple audio codecs).
    source = _coerce_text(video.get("source"))
    if source:
        token_list = _SOURCE_TOKENS.get(source)
        if token_list and _has_token(candidate_release_tokens, token_list):
            matches.append("source")
        elif token_list is None and _multi_token_present(
            candidate_release_tokens, source
        ):
            matches.append("source")

    resolution = _coerce_text(video.get("resolution"))
    if resolution and resolution.lower() in candidate_release_tokens:
        matches.append("resolution")

    video_codec = _coerce_text(video.get("video_codec"))
    if video_codec:
        token_list = _VIDEO_CODEC_TOKENS.get(video_codec)
        if token_list and _has_token(candidate_release_tokens, token_list):
            matches.append("video_codec")
        elif token_list is None and _multi_token_present(
            candidate_release_tokens, video_codec
        ):
            matches.append("video_codec")

    audio_codec = _coerce_text(video.get("audio_codec"))
    if audio_codec:
        token_list = _AUDIO_CODEC_TOKENS.get(audio_codec)
        if token_list and _has_token(candidate_release_tokens, token_list):
            matches.append("audio_codec")
        elif token_list is None and _multi_token_present(
            candidate_release_tokens, audio_codec
        ):
            matches.append("audio_codec")

    release_group = _coerce_text(video.get("release_group"))
    if release_group and _multi_token_present(
        candidate_release_tokens, release_group
    ):
        matches.append("release_group")

    streaming_service = _coerce_text(video.get("streaming_service"))
    if streaming_service and _multi_token_present(
        candidate_release_tokens, streaming_service
    ):
        matches.append("streaming_service")

    edition = _coerce_text(video.get("edition"))
    if edition and _multi_token_present(candidate_release_tokens, edition):
        matches.append("edition")

    return matches


_DOWNLOAD_ID_ATTR_RE = re.compile(
    rb'\bid="download_([a-z]{2,3}(?:-[a-z0-9]{2,4})?)"',
    re.IGNORECASE,
)
_DOWNLOAD_HREF_RE = re.compile(
    rb'^(/?subs/\d+/[^"]+-([a-z]{2,3}(?:-[a-z0-9]{2,4})?)\.srt)$',
    re.IGNORECASE,
)
_ORIG_FILENAME_RE = re.compile(
    rb"(?:^|[/>'\"\s._\-])([A-Za-z]{4,}(?:[_\s]\([A-Za-z\x80-\xff ]{2,24}\))?)-orig\.srt",
    re.IGNORECASE,
)
# Loose fallback for ``...-orig.srt`` URLs that do not embed a named-language
# token. We extract the trailing 2-3 letter language code from the path so
# the source language can still be detected, validating it against known ISO
# codes and rejecting release/HI tag collisions (``-web``, ``-hd``, ``-hi``).
_ORIG_CODE_RE = re.compile(
    # Case-sensitive on purpose: the base language code is always lowercase
    # in subtitlecat URLs, while the regional suffix may be upper/lowercase
    # (``en``, ``zh-CN``). Forcing lowercase on the base keeps the pattern
    # from greedily swallowing a filename stem like ``Foo-iw`` and treating
    # it as a single code.
    rb"(?:^|[/_.\-])([a-z]{2,3}(?:-[A-Za-z0-9]{2,4})?)-orig\.srt"
)
_TRANSLATED_FROM_RE = re.compile(
    r"\(translated\s+from\s+((?:[^()]|\([^()]*\))+)\)",
    re.IGNORECASE,
)
# Release and subtitle-flag tokens that collide with valid ISO 639-1 codes in
# ``...-<tag>-orig.srt`` filenames (for example ``-hi-orig.srt`` for hearing
# impaired, ``-sd-orig.srt`` for SD, ``-ts-orig.srt`` for telesync,
# ``-dv-orig.srt`` for Dolby Vision). Search-row ``(translated from <Language>)``
# and full named tokens (``.Hindi-orig.srt``) still identify those languages.
_ORIG_CODE_REJECT_TAGS = frozenset({"hi", "sd", "ts", "dv"})
_KNOWN_REGIONAL_SUBTAGS = frozenset(
    {
        "CN",
        "TW",
        "HK",
        "SG",
        "BR",
        "PT",
        "MX",
        "ES",
        "419",
        "US",
        "GB",
        "AU",
        "CA",
        "ME",
        "FR",
        "DE",
        "AT",
        "CH",
        "LA",
    }
)

# Subtitlecat occasionally serves download anchors with deprecated alpha2
# codes or 3-letter alpha3 ids that do not match the canonical 2-letter set
# bazarr produces from ``Language.alpha2``. Map them so requested ``he``
# matches anchors emitted as ``iw``, ``tl`` matches ``fil``, etc.
_DOWNLOAD_ID_ALIASES = {
    "iw": "he",   # deprecated Hebrew
    "in": "id",   # deprecated Indonesian
    "ji": "yi",   # deprecated Yiddish
    "fil": "tl",  # bazarr canonical for Filipino is "tl"
    # ISO 639-2/B bibliographic codes. The rest of the file uses 639-2/T,
    # but subtitlecat sometimes emits these older 3-letter aliases.
    "alb": "sq",
    "arm": "hy",
    "baq": "eu",
    "bur": "my",
    "chi": "zh",
    "cze": "cs",
    "dut": "nl",
    "fre": "fr",
    "geo": "ka",
    "ger": "de",
    "gre": "el",
    "ice": "is",
    "mac": "mk",
    "may": "ms",
    "per": "fa",
    "rum": "ro",
    "slo": "sk",
    "tib": "bo",
    "wel": "cy",
}

_LANGUAGE_NAME_TO_ALPHA2 = {
    "afrikaans": "af",
    "akan": "ak",
    "albanian": "sq",
    "amharic": "am",
    "arabic": "ar",
    "armenian": "hy",
    "azerbaijani": "az",
    "basque": "eu",
    "belarusian": "be",
    "bemba": "bem",
    "bengali": "bn",
    "bihari": "bh",
    "bosnian": "bs",
    "brazilian portuguese": "pt-BR",
    "breton": "br",
    "bulgarian": "bg",
    "burmese": "my",
    "cambodian": "km",
    "catalan": "ca",
    "cebuano": "ceb",
    "cherokee": "chr",
    "chichewa": "ny",
    "chinese": "zh",
    "chinese (simplified)": "zh-CN",
    "chinese simplified": "zh-CN",
    "simplified chinese": "zh-CN",
    "chinese (traditional)": "zh-TW",
    "chinese traditional": "zh-TW",
    "traditional chinese": "zh-TW",
    "corsican": "co",
    "croatian": "hr",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "esperanto": "eo",
    "estonian": "et",
    "ewe": "ee",
    "faroese": "fo",
    "farsi": "fa",
    "filipino": "tl",
    "finnish": "fi",
    "french": "fr",
    "frisian": "fy",
    "ga": "gaa",
    "galician": "gl",
    "georgian": "ka",
    "german": "de",
    "greek": "el",
    "guarani": "gn",
    "gujarati": "gu",
    "haitian creole": "ht",
    "hausa": "ha",
    "hawaiian": "haw",
    "hebrew": "he",
    "hindi": "hi",
    "hmong": "hmn",
    "hungarian": "hu",
    "icelandic": "is",
    "igbo": "ig",
    "indonesian": "id",
    "interlingua": "ia",
    "irish": "ga",
    "italian": "it",
    "japanese": "ja",
    "javanese": "jw",
    "kannada": "kn",
    "kazakh": "kk",
    "khmer": "km",
    "kinyarwanda": "rw",
    "kirundi": "rn",
    "kongo": "kg",
    "korean": "ko",
    "krio": "kri",
    "krio (sierra leone)": "kri",
    "kurdish": "ku",
    "kurdish (sorani)": "ckb",
    "kyrgyz": "ky",
    "lao": "lo",
    "laothian": "lo",
    "latin": "la",
    "latin american spanish": "es-419",
    "latvian": "lv",
    "lingala": "ln",
    "lithuanian": "lt",
    "lozi": "loz",
    "luganda": "lg",
    "luo": "ach",
    "luxembourgish": "lb",
    "macedonian": "mk",
    "malagasy": "mg",
    "malay": "ms",
    "malayalam": "ml",
    "maltese": "mt",
    "maori": "mi",
    "marathi": "mr",
    "mauritian creole": "mfe",
    "moldavian": "ro",
    "mongolian": "mn",
    "montenegrin": "sr-ME",
    "myanmar": "my",
    "myanmar (burmese)": "my",
    "nepali": "ne",
    "nigerian pidgin": "pcm",
    "northern sotho": "nso",
    "norwegian": "no",
    "norwegian (bokmal)": "nb",
    "norwegian (nynorsk)": "nn",
    "nynorsk": "nn",
    "occitan": "oc",
    "odia": "or",
    "oriya": "or",
    "oromo": "om",
    "pashto": "ps",
    "persian": "fa",
    "polish": "pl",
    "portuguese": "pt",
    "portuguese (brazil)": "pt-BR",
    "portuguese (portugal)": "pt-PT",
    "punjabi": "pa",
    "quechua": "qu",
    "romanian": "ro",
    "romansh": "rm",
    "runyakitara": "nyn",
    "russian": "ru",
    "samoan": "sm",
    "scots gaelic": "gd",
    "scottish gaelic": "gd",
    "serbian": "sr",
    "serbo-croatian": "sh",
    "sesotho": "st",
    "setswana": "tn",
    "seychellois creole": "crs",
    "shona": "sn",
    "sindhi": "sd",
    "sinhala": "si",
    "sinhalese": "si",
    "slovak": "sk",
    "slovenian": "sl",
    "somali": "so",
    "spanish": "es",
    "spanish (latin american)": "es-419",
    "sundanese": "su",
    "swahili": "sw",
    "swedish": "sv",
    "tagalog": "tl",
    "tajik": "tg",
    "tamil": "ta",
    "tatar": "tt",
    "telugu": "te",
    "thai": "th",
    "tigrinya": "ti",
    "tonga": "to",
    "tongan": "to",
    "tshiluba": "lua",
    "tumbuka": "tum",
    "turkish": "tr",
    "turkmen": "tk",
    "twi": "tw",
    "uighur": "ug",
    "ukrainian": "uk",
    "urdu": "ur",
    "uyghur": "ug",
    "uzbek": "uz",
    "vietnamese": "vi",
    "welsh": "cy",
    "wolof": "wo",
    "xhosa": "xh",
    "yiddish": "yi",
    "yoruba": "yo",
    "zulu": "zu",
}

_KNOWN_BASE_CODES = frozenset(
    {value.split("-", 1)[0].lower() for value in _LANGUAGE_NAME_TO_ALPHA2.values()}
    | set(_DOWNLOAD_ID_ALIASES.keys())
    | set(_DOWNLOAD_ID_ALIASES.values())
    | {"jv", "mo", "nb", "nn"}
)


def _normalize_language_name(name):
    """Fold accents and whitespace on a SubtitleCat language display name."""
    if not name:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(name))
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", folded.replace("_", " ")).strip().lower()


def _canonical_alpha2(code):
    """Map a subtitlecat language id to a canonical bazarr base alpha2.

    Handles three forms:

    - Regional tags such as ``zh-CN`` are stripped to their base (``zh``).
    - Deprecated 2-letter codes (``iw``, ``in``, ``ji``) and Filipino's
      ``fil`` alpha3 are remapped via :data:`_DOWNLOAD_ID_ALIASES`.
    - Other alpha3 codes (``fre``, ``ger``, ``dut``...) resolve through
      :data:`_ALPHA3_TO_ALPHA2`.

    Anything that doesn't match a known mapping is returned lowercased,
    unchanged, search() will then compare against the requested set as-is.
    """
    code = (code or "").lower()
    base = code.split("-", 1)[0]
    if base in _DOWNLOAD_ID_ALIASES:
        return _DOWNLOAD_ID_ALIASES[base]
    if len(base) == 3 and base in _ALPHA3_TO_ALPHA2:
        return _ALPHA3_TO_ALPHA2[base]
    return base


def _canonical_lang_tag(code, *, strict=False):
    """Canonicalize a language tag while preserving regional subtags.

    Examples: ``zh-cn`` -> ``zh-CN``, ``pt-br`` -> ``pt-BR``,
    ``iw`` -> ``he``, ``fre`` -> ``fr``, ``fil`` -> ``tl``.

    When ``strict=True``, validates that the base code is a known ISO/SubtitleCat
    language code, rejects release/HI collision tags, and requires any regional
    subtag to be in :data:`_KNOWN_REGIONAL_SUBTAGS`. Returns ``None`` on invalid
    input when strict.
    """
    raw = (code or "").strip()
    if not raw:
        return None if strict else ""
    parts = raw.split("-", 1)
    raw_base = parts[0].lower()
    region = parts[1].upper() if len(parts) > 1 and parts[1] else None
    if strict:
        if raw_base in _ORIG_CODE_REJECT_TAGS:
            return None
        if raw_base not in _KNOWN_BASE_CODES and raw_base not in _ALPHA3_TO_ALPHA2:
            return None
        if region is not None and region not in _KNOWN_REGIONAL_SUBTAGS:
            return None
    base = _canonical_alpha2(raw_base)
    if region:
        return f"{base}-{region}"
    return base


def _split_lang_tag(tag):
    """Split a canonical language tag into ``(base_lower, region_upper_or_None)``."""
    if not tag:
        return ("", None)
    parts = str(tag).split("-", 1)
    base = _canonical_alpha2(parts[0])
    region = parts[1].upper() if len(parts) > 1 and parts[1] else None
    return (base, region)


def _source_matches_anchor(source_tag, anchor_tag):
    """Return True when ``anchor_tag`` is the same language as ``source_tag``.

    Fails closed when ``source_tag`` is unknown (``None``). Preserves regional
    distinctions so ``zh-CN`` != ``zh-TW`` and ``pt-BR`` != ``pt-PT`` / ``pt``
    (on SubtitleCat, bare ``pt`` is Portuguese (Portugal)).
    """
    if not source_tag or not anchor_tag:
        return False
    src_base, src_reg = _split_lang_tag(source_tag)
    anc_base, anc_reg = _split_lang_tag(anchor_tag)
    if not src_base or src_base != anc_base:
        return False
    if src_base == "pt":
        src_eff = src_reg or "PT"
        anc_eff = anc_reg or "PT"
        return src_eff == anc_eff
    if src_reg and anc_reg:
        return src_reg == anc_reg
    return True


def _source_matches_request(source_tag, requested_specs):
    """Return True when a known search-row source language could match a request."""
    if not source_tag:
        return True
    src_base, src_reg = _split_lang_tag(source_tag)
    for req_base, req_reg in requested_specs:
        if src_base != req_base:
            continue
        if src_reg and req_reg and src_reg != req_reg:
            continue
        return True
    return False


def _resolve_source_language(detail_source, row_source):
    """Combine detail-page and search-row source language detections.

    The search row's ``(translated from <Language>)`` comes from SubtitleCat's
    own metadata; the detail page's ``-orig.srt`` filename can carry a more
    specific regional tag (such as ``zh-CN`` vs bare ``zh``).
    """
    if detail_source and not row_source:
        return detail_source
    if row_source and not detail_source:
        return row_source
    if not detail_source and not row_source:
        return None
    d_base, d_reg = _split_lang_tag(detail_source)
    r_base, r_reg = _split_lang_tag(row_source)
    if d_base == r_base:
        if d_reg and not r_reg:
            return detail_source
        return row_source
    return row_source


def _detect_source_language(html_bytes):
    """Best-effort detection of the original-language tag from the page.

    Two patterns are tried, in order:

    1. ``X.English-orig.srt`` form: extract the named language and map it
       through :data:`_LANGUAGE_NAME_TO_ALPHA2`.
    2. ``X-en-orig.srt`` / ``X-zh-CN-orig.srt`` form: validate against known
       ISO language codes (rejecting release/HI collisions like ``-web``,
       ``-hd``, ``-hi``) and canonicalize while keeping regional tags intact.

    When neither pattern hits, returns ``None`` (callers then fail closed and
    classify candidates as machine-translated).
    """
    for match in _ORIG_FILENAME_RE.finditer(html_bytes):
        candidate = _normalize_language_name(
            match.group(1).decode("utf-8", errors="replace")
        )
        named = _LANGUAGE_NAME_TO_ALPHA2.get(candidate)
        if named:
            return named
    for match in _ORIG_CODE_RE.finditer(html_bytes):
        raw = match.group(1).decode("ascii", errors="replace")
        tag = _canonical_lang_tag(raw, strict=True)
        if tag:
            return tag
    return None


def _parse_translated_from(cell_tail_bytes):
    """Extract the canonical source language from ``(translated from <Lang>)``."""
    if not cell_tail_bytes:
        return None
    text = _strip_tags(cell_tail_bytes)
    match = _TRANSLATED_FROM_RE.search(text)
    if not match:
        return None
    lang_name = _normalize_language_name(match.group(1))
    if not lang_name:
        return None
    named = _LANGUAGE_NAME_TO_ALPHA2.get(lang_name)
    if named:
        return named
    return _canonical_lang_tag(lang_name, strict=True)


def _safe_url(path):
    """Encode unsafe characters in a path so urllib can fetch it.

    Detail-page hrefs sometimes embed raw spaces, parentheses, and brackets
    that urllib refuses. We percent-encode every char except the small set
    that is safe in a URL path / query.
    """
    return urllib.parse.quote(path, safe="/-_.~()%")


def _parse_detail_download_variants(html_bytes):
    """Return ``(source_tag, {base_alpha2: [(canonical_tag, url), ...]})``."""
    if not html_bytes:
        return (None, {})
    variants = {}
    seen_per_base = {}
    for match in _ANCHOR_OPEN_RE.finditer(html_bytes):
        attrs = match.group("attrs")
        id_match = _DOWNLOAD_ID_ATTR_RE.search(attrs)
        if not id_match:
            continue
        href_match = _HREF_DQ_ATTR_RE.search(attrs)
        if not href_match:
            continue
        dl_match = _DOWNLOAD_HREF_RE.match(href_match.group(1))
        if not dl_match:
            continue
        raw_code = id_match.group(1).decode("ascii", errors="replace")
        url_suffix = dl_match.group(1).decode("utf-8", errors="replace")
        path = url_suffix.lstrip("/")
        tag = _canonical_lang_tag(raw_code)
        base, _ = _split_lang_tag(tag)
        full_url = f"{BASE_URL}/{_safe_url(path)}"
        seen = seen_per_base.setdefault(base, set())
        if tag in seen:
            continue
        seen.add(tag)
        variants.setdefault(base, []).append((tag, full_url))
    return (_detect_source_language(html_bytes), variants)


def parse_detail_languages(html_bytes):
    """Return ``(source_tag, {alpha2: absolute_download_url})``.

    Only entries with a real Download anchor are returned. Translate-only
    languages (rendered as ``<button>``) are skipped. Subtitlecat translates
    them via client-side JS, which the worker cannot replicate.
    """
    source_tag, variants = _parse_detail_download_variants(html_bytes)
    downloads = {}
    for base, entries in variants.items():
        # An exact base-language anchor wins over any regional variant for the
        # same alpha2; otherwise the first regional variant wins.
        chosen_url = entries[0][1]
        for tag, url in entries:
            if "-" not in tag:
                chosen_url = url
                break
        downloads[base] = chosen_url
    return (source_tag, downloads)


def parse_search_results(html_bytes):
    """Return a list of {detail_id, detail_url, title, source_language} dicts.

    Only the first occurrence of each detail_id is kept. The order of the
    response reflects the order in which subtitlecat presents results, which
    is its own relevance ranking. Anchors may be either relative
    (``href="subs/..."``) or absolute (``href="/subs/..."``); both are
    accepted and normalized to absolute URLs.
    """
    if not html_bytes:
        return []
    seen = set()
    results = []
    lower = html_bytes.lower()
    pos = 0
    while True:
        match = _ANCHOR_OPEN_RE.search(html_bytes, pos)
        if not match:
            break
        href_match = _HREF_DQ_ATTR_RE.search(match.group("attrs"))
        if not href_match:
            pos = match.end()
            continue
        raw_href = href_match.group(1)
        detail_match = _DETAIL_HREF_RE.match(raw_href)
        if not detail_match:
            pos = match.end()
            continue
        end = lower.find(b"</a>", match.end())
        if end < 0:
            break
        pos = end + 4
        relative_url = raw_href.decode("ascii", errors="replace")
        detail_id = detail_match.group("id").decode("ascii", errors="replace")
        title = _strip_tags(html_bytes[match.end():end])
        if not title or detail_id in seen:
            continue
        seen.add(detail_id)
        # Inspect trailing text within the same <td> cell for "(translated from <Language>)".
        td_end = lower.find(b"</td>", pos, pos + 512)
        next_anchor = lower.find(b"<a", pos, pos + 512)
        tail_end = td_end if td_end >= 0 else min(len(html_bytes), pos + 256)
        if next_anchor >= 0 and next_anchor < tail_end:
            tail_end = next_anchor
        source_language = _parse_translated_from(html_bytes[pos:tail_end])
        # Normalize to an absolute URL regardless of whether the source had a
        # leading slash on the href. Detail-page hrefs may contain unencoded
        # spaces or parentheses from raw release titles; sanitize them here.
        path = relative_url.lstrip("/")
        results.append(
            {
                "detail_id": detail_id,
                "detail_url": f"{BASE_URL}/{_safe_url(path)}",
                "title": title,
                "source_language": source_language,
            }
        )
    return results


_ALPHA3_TO_ALPHA2 = {
    "eng": "en",
    "spa": "es",
    "fra": "fr",
    "deu": "de",
    "ita": "it",
    "por": "pt",
    "pol": "pl",
    "rus": "ru",
    "tur": "tr",
    "ara": "ar",
    "hin": "hi",
    "ind": "id",
    "nld": "nl",
    "zho": "zh",
    "jpn": "ja",
    "kor": "ko",
    "ces": "cs",
    "ell": "el",
    "hun": "hu",
    "ron": "ro",
    "bul": "bg",
    "swe": "sv",
    "dan": "da",
    "nor": "no",
    "fin": "fi",
    "ukr": "uk",
    "slk": "sk",
    "hrv": "hr",
    "srp": "sr",
    "slv": "sl",
    "lit": "lt",
    "lav": "lv",
    "est": "et",
    "vie": "vi",
    "tha": "th",
    "msa": "ms",
    "fil": "tl",
    "heb": "he",
    "fas": "fa",
    "urd": "ur",
    "ben": "bn",
    "tam": "ta",
    "tel": "te",
    "mar": "mr",
    "kan": "kn",
    "mal": "ml",
    "sin": "si",
    "kat": "ka",
    "hye": "hy",
    "aze": "az",
    "kaz": "kk",
    "uzb": "uz",
}
_ALPHA2_TO_ALPHA3 = {v: k for k, v in _ALPHA3_TO_ALPHA2.items()}


def _alpha2_for(language):
    if not isinstance(language, dict):
        return None
    alpha2 = (language.get("alpha2") or "").lower()
    if alpha2:
        return alpha2
    alpha3 = (language.get("alpha3") or "").lower()
    return _ALPHA3_TO_ALPHA2.get(alpha3)


def _alpha3_for(alpha2):
    return _ALPHA2_TO_ALPHA3.get(alpha2)


def _requested_spec_for(language):
    """Return ``(base_alpha2, region_upper_or_None)`` for a requested language."""
    if not isinstance(language, dict):
        return None
    raw_alpha2 = (language.get("alpha2") or "").strip()
    raw_alpha3 = (language.get("alpha3") or "").strip()
    region = (language.get("country_alpha2") or language.get("country") or "").strip().upper() or None
    if not region and "-" in raw_alpha2:
        raw_alpha2, region = raw_alpha2.split("-", 1)
        region = region.upper() or None
    if not region and "-" in raw_alpha3:
        raw_alpha3, region = raw_alpha3.split("-", 1)
        region = region.upper() or None
    base = _alpha2_for({"alpha2": raw_alpha2, "alpha3": raw_alpha3})
    if not base:
        return None
    return (base, region)


def _select_detail_variant(entries, req_region, effective_source, include_mt):
    """Pick the best ``(tag, url)`` anchor from a base language's variants.

    When ``req_region`` is specified, returns ``None`` rather than falling back
    to a conflicting regional variant (for example, never serves ``zh-CN`` as
    ``zh-TW`` or bare ``pt`` as ``pt-BR``). Bare ``pt`` is accepted for
    ``req_region == "PT"`` because SubtitleCat uses ``download_pt`` for
    Portuguese (Portugal).
    """
    if req_region:
        for tag, url in entries:
            _, anc_reg = _split_lang_tag(tag)
            if anc_reg == req_region:
                return (tag, url)
        if req_region == "PT":
            for tag, url in entries:
                anc_base, anc_reg = _split_lang_tag(tag)
                if anc_base == "pt" and anc_reg is None:
                    return (tag, url)
        return None
    if effective_source and not include_mt:
        for tag, url in entries:
            if _source_matches_anchor(effective_source, tag):
                return (tag, url)
    for tag, url in entries:
        if "-" not in tag:
            return (tag, url)
    return entries[0]


def _sleep(config, max_seconds=None):
    raw = (config or {}).get("request_delay_ms", 0)
    try:
        delay_ms = 0 if isinstance(raw, bool) else int(raw or 0)
    except (TypeError, ValueError):
        return
    if delay_ms <= 0:
        return
    delay = min(delay_ms, 5000) / 1000.0
    if max_seconds is not None:
        delay = min(delay, max_seconds)
    if delay > 0:
        time.sleep(delay)


def _require_subtitlecat_url(url):
    cleaned = url.strip() if isinstance(url, str) else str(url or "").strip()
    parts = urllib.parse.urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ("subtitlecat.com", "www.subtitlecat.com"):
        raise ValueError("subtitlecat URL must use https://www.subtitlecat.com")
    if parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError("subtitlecat URL must not include credentials or non-standard port")
    return cleaned


def _time_left(deadline, clock, step):
    """Seconds left before ``deadline``, raising TimeoutError once none are."""
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError(f"subtitlecat {step} ran out of its time budget")
    return remaining


def _deadline_connection(base, deadline, clock):
    """An http.client connection class whose waits all end by ``deadline``.

    urllib gives each blocking socket operation the request's timeout afresh,
    so connecting, a proxy tunnel, the TLS handshake and the wait for the
    response could each take a full timeout in turn. This class cuts the
    socket's timeout to the time left before each of those steps.
    """

    class DeadlineConnection(base):
        def connect(self):
            self.timeout = _time_left(deadline, clock, "connection")
            create = self._create_connection

            def create_then_cut(address, timeout=None, source_address=None):
                sock = create(address, timeout, source_address)
                # A proxy tunnel or the TLS handshake runs on this socket next.
                try:
                    sock.settimeout(_time_left(deadline, clock, "connection"))
                except BaseException:
                    sock.close()
                    raise
                return sock

            self._create_connection = create_then_cut
            super().connect()

        def _tunnel(self):
            # Through a proxy, the CONNECT tunnel runs between connecting and
            # the TLS handshake, so the handshake gets what the tunnel left.
            super()._tunnel()
            self.sock.settimeout(_time_left(deadline, clock, "connection"))

        def getresponse(self):
            if self.sock is not None:
                self.sock.settimeout(_time_left(deadline, clock, "response"))
            return super().getresponse()

    return DeadlineConnection


class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
    """Opens a request that carries a deadline on a deadline connection."""

    def __init__(self, clock):
        super().__init__()
        self._clock = clock

    def http_open(self, req):
        deadline = getattr(req, "deadline", None)
        if deadline is None:
            return super().http_open(req)
        connection = _deadline_connection(http.client.HTTPConnection, deadline, self._clock)
        return self.do_open(connection, req)


class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
    """Opens a request that carries a deadline on a deadline connection."""

    def __init__(self, clock):
        super().__init__()
        self._clock = clock

    def https_open(self, req):
        deadline = getattr(req, "deadline", None)
        if deadline is None:
            return super().https_open(req)
        connection = _deadline_connection(http.client.HTTPSConnection, deadline, self._clock)
        return self.do_open(connection, req, context=self._context)


class _DeadlineRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only inside the time left before the request's deadline.

    urllib opens a redirect's target with the first request's timeout, so
    without this a slow redirect followed by a silent page would wait out a
    second full timeout.
    """

    def __init__(self, clock):
        super().__init__()
        self._clock = clock

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _require_subtitlecat_url(resolved)
        except ValueError:
            fp.close()
            raise
        new = super().redirect_request(req, fp, code, msg, headers, resolved)
        deadline = getattr(req, "deadline", None)
        if new is None or deadline is None:
            return new
        # urllib reads the redirect's own body after this returns, with the
        # first hop's socket timeout, so read it here against the deadline.
        # urllib's read then finds nothing left.
        try:
            _read_by_deadline(fp, deadline, self._clock)
        except BaseException:
            fp.close()
            raise
        remaining = deadline - self._clock()
        if remaining <= 0:
            fp.close()
            raise TimeoutError("subtitlecat redirect ran out of its time budget")
        new.deadline = deadline
        # urllib opens the new request with req.timeout, not new.timeout.
        req.timeout = min(req.timeout, remaining)
        return new


def _read_by_deadline(response, deadline, clock, max_bytes=MAX_RESPONSE_BYTES):
    """Read a response body, giving up once its deadline passes.

    A socket timeout bounds each read, not the whole body, so a server that
    keeps sending a few bytes at a time could hold one read() past any
    deadline. The body is read a piece at a time instead, each read allowed
    only what is left.
    """
    read1 = getattr(response, "read1", None)
    if read1 is None:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("subtitlecat response exceeded size limit")
        return data
    pieces = []
    total = 0
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError("subtitlecat response ran out of its time budget")
        _limit_read_wait(response, remaining)
        to_read = min(READ_PIECE_BYTES, max_bytes - total + 1)
        piece = read1(to_read)
        if not piece:
            return b"".join(pieces)
        total += len(piece)
        if total > max_bytes:
            raise ValueError("subtitlecat response exceeded size limit")
        pieces.append(piece)


def _limit_read_wait(response, seconds):
    """Hold the next socket read to the time left.

    http.client keeps the socket only behind the response's file, so reach it
    there. A response without one keeps its own timeout, which the request
    already sized to the deadline.
    """
    sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if sock is None or not hasattr(sock, "settimeout"):
        return
    current = sock.gettimeout()
    if current is None or seconds < current:
        sock.settimeout(seconds)


def _timed_out(error):
    """True for a read timeout, or a connect timeout that urllib wraps in URLError."""
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    return isinstance(error, TimeoutError)


def _matches_for(video):
    # Kept only for backwards compatibility in case external code imports it.
    # search() now uses derive_matches(video, candidate_title) for the per-
    # candidate set so that release-name attributes can contribute to the
    # downstream subliminal score.
    kind = (video or {}).get("kind")
    if kind == "movie":
        if video.get("year"):
            return ["title", "year"]
        return ["title"]
    if kind == "episode":
        return ["series", "season", "episode"]
    return []


class SubtitlecatProvider:
    """Provider Hub V1 plugin for subtitlecat.com.

    The hub worker instantiates the class with no arguments and calls
    ``search(video, languages, config)`` followed by ``download(payload,
    language, config)`` for each chosen result. All HTTP is funneled through
    :py:meth:`_http_get` so tests can monkeypatch it without touching urllib.
    """

    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        # The search budget reads this clock, so tests can move time by hand.
        self._monotonic = time.monotonic

        def clock():
            # Read at call time, so a test that swaps _monotonic moves it too.
            return self._monotonic()

        self._opener = urllib.request.build_opener(
            _DeadlineRedirectHandler(clock),
            _DeadlineHTTPHandler(clock),
            _DeadlineHTTPSHandler(clock),
        )

    def _next_request_timeout(self, config, deadline):
        """Wait out the configured delay, then size the next request to the budget.

        Returns None once the budget is spent, so the search stops starting
        requests and keeps what it has.
        """
        _sleep(config, deadline - self._monotonic())
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            return None
        return min(HTTP_TIMEOUT_SECONDS, remaining)

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS):
        """Fetch ``url`` within ``timeout`` seconds of wall clock.

        The timeout covers the whole request, connecting, the TLS handshake,
        redirect hops and the body included, so a search that sizes it to what
        is left of its budget cannot be held past the budget by a slow step.
        """
        safe_url = _require_subtitlecat_url(url)
        deadline = self._monotonic() + timeout
        request = urllib.request.Request(
            safe_url,
            headers={
                "User-Agent": self._user_agent,
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        # Read by the redirect handler, so a redirect hop gets only what is
        # left before the deadline.
        request.deadline = deadline
        with self._opener.open(request, timeout=timeout) as response:
            return _read_by_deadline(response, deadline, self._monotonic)

    def search(self, video, languages, config):
        config = dict(config or {})
        requested_specs = []
        requested_by_base = {}
        for lang in languages or []:
            spec = _requested_spec_for(lang)
            if spec and spec not in requested_specs:
                requested_specs.append(spec)
                requested_by_base.setdefault(spec[0], []).append(spec[1])
        if not requested_specs:
            return []

        queries = build_queries(video)
        if not queries:
            return []

        include_mt = bool(config.get("include_machine_translated", False))
        deadline = self._monotonic() + SEARCH_BUDGET_SECONDS
        results = []
        seen_ids = set()
        searched = False
        for query in queries:
            url = (
                f"{BASE_URL}/index.php?search="
                + urllib.parse.quote(query, safe="")
            )
            timeout = self._next_request_timeout(config, deadline)
            if timeout is None:
                break
            try:
                html = self._http_get(url, timeout=timeout)
            except Exception as error:
                # The first search page failing means the site failed. The
                # loose query runs only when the precise one found nothing
                # usable, so its page running out of time ends the search
                # with nothing found rather than an error.
                if searched and _timed_out(error):
                    break
                raise
            searched = True
            # Apply MAX_CANDIDATES_PER_QUERY after dedup and known foreign-source
            # filtering so foreign-source rows at the top of the page cannot
            # crowd out original-language rows further down.
            new_candidates = []
            for entry in parse_search_results(html):
                if entry["detail_id"] in seen_ids:
                    continue
                seen_ids.add(entry["detail_id"])
                row_source = entry.get("source_language")
                if not include_mt and row_source is not None:
                    if not _source_matches_request(row_source, requested_specs):
                        continue
                new_candidates.append(entry)
                if len(new_candidates) >= MAX_CANDIDATES_PER_QUERY:
                    break
            for candidate in new_candidates:
                row_source = candidate.get("source_language")
                timeout = self._next_request_timeout(config, deadline)
                if timeout is None:
                    # Out of budget: keep what the finished detail pages
                    # produced rather than run past the host's wait.
                    return results
                try:
                    detail_html = self._http_get(
                        candidate["detail_url"], timeout=timeout
                    )
                except urllib.error.HTTPError as exc:
                    exc.close()
                    continue
                except Exception:
                    # A transient HTTP/timeout error on one detail page must
                    # not poison the whole search; skip it and try the next
                    # candidate so partial results still surface.
                    continue
                detail_source, variants = _parse_detail_download_variants(detail_html)
                effective_source = _resolve_source_language(detail_source, row_source)
                for alpha2, entries in variants.items():
                    if alpha2 not in requested_by_base:
                        continue
                    alpha3 = _alpha3_for(alpha2)
                    if not alpha3:
                        continue
                    seen_urls = set()
                    for req_region in requested_by_base[alpha2]:
                        selected = _select_detail_variant(
                            entries, req_region, effective_source, include_mt
                        )
                        if selected is None:
                            continue
                        anchor_tag, srt_url = selected
                        if srt_url in seen_urls:
                            continue
                        is_mt = not _source_matches_anchor(effective_source, anchor_tag)
                        if not include_mt and is_mt:
                            continue
                        seen_urls.add(srt_url)
                        score = compute_score(video, candidate["title"])
                        language_obj = {
                            "alpha3": alpha3,
                            "alpha2": alpha2,
                            "hi": False,
                            "forced": False,
                        }
                        if req_region:
                            language_obj["country_alpha2"] = req_region
                        id_lang = f"{alpha3}-{req_region.lower()}" if req_region else alpha3
                        file_lang = f"{alpha2}-{req_region}" if req_region else alpha2
                        results.append(
                            {
                                "provider": PROVIDER_ID,
                                "id": f"subtitlecat-{candidate['detail_id']}-{id_lang}",
                                "language": language_obj,
                                "release_info": candidate["title"],
                                "filename": (
                                    f"subtitlecat.{candidate['detail_id']}.{file_lang}.srt"
                                ),
                                "matches": derive_matches(video, candidate["title"]),
                                "score": score,
                                "score_without_hash": score,
                                "score_out_of": 100,
                                "hash_verifiable": False,
                                "hearing_impaired_verifiable": False,
                                "hearing_impaired": False,
                                "ai_translated": False,
                                "machine_translated": is_mt,
                                "page_link": candidate["detail_url"],
                                "display": {
                                    "source": "subtitlecat",
                                    "title": candidate["title"],
                                    "detail_url": candidate["detail_url"],
                                    "machine_translated": is_mt,
                                },
                                "provider_payload": {
                                    "provider": PROVIDER_ID,
                                    "schema": 1,
                                    "subtitle_url": srt_url,
                                    "detail_id": candidate["detail_id"],
                                    "language": alpha3,
                                },
                            }
                        )
            # Fall back to the loose query only if the precise one produced
            # no usable results after language and machine-translation
            # filtering, not just because it returned zero search rows.
            if results:
                break
        return results

    def download(self, provider_payload, language, config):
        del language, config  # unused
        url = (provider_payload or {}).get("subtitle_url")
        if not url:
            raise ValueError("subtitlecat download requires subtitle_url")
        url = _require_subtitlecat_url(url)
        body = self._http_get(url)
        if not body:
            return {
                "content_b64": "",
                "content_sha256": "",
                "content_type": "application/x-subrip",
                "format": "srt",
                "encoding": "utf-8",
                "empty": True,
            }
        head = body[:4096].lstrip().lower()
        if head.startswith((b"<!doctype html", b"<html")) or b"<title" in head or b"<body" in head:
            raise ValueError("subtitlecat download returned an HTML page instead of a subtitle")
        result = {
            "content_b64": _base64.b64encode(body).decode("ascii"),
            "content_sha256": _hashlib.sha256(body).hexdigest(),
            "content_type": "application/x-subrip",
            "format": "srt",
            "empty": False,
        }
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            result["encoding"] = "utf-8"
        return result
