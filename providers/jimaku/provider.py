"""Jimaku provider for the Bazarr+ Provider Hub catalog."""

import base64 as _base64
import hashlib as _hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile


PROVIDER_ID = "jimaku"
BASE_URL = "https://jimaku.cc/api"
USER_AGENT = "BazarrProviderHub"
HTTP_TIMEOUT_SECONDS = 15
MAX_HTTP_BYTES = 32 * 1024 * 1024
RATE_LIMIT_RETRIES = 3
CORRUPT_FILE_SIZE_THRESHOLD = 500
ACCEPTED_ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
UNHANDLED_ARCHIVE_EXTENSIONS = ()
SUBTITLE_EXTENSIONS = (".ass", ".srt", ".ssa", ".sub", ".vtt")
SUPPORTED_ALPHA3 = "jpn"
SUPPORTED_ALPHA2 = "ja"
AI_RE = re.compile(r"(?<![a-z])[\[\(]?whisper(?:ai)?[\]\)]?(?![a-z])", re.I)

LANGUAGE_SQUASH = {
    "jp": "jpn",
    "jap": "jpn",
    "ja": "jpn",
    "chs": "zho",
    "cht": "zho",
    "zhi": "zho",
    "cn": "zho",
    "en": "eng",
    "eng": "eng",
    "sc": "srd",
    "sdh": "jpn",
    "cc": "jpn",
}


def _coerce_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def _normalize(value):
    return re.sub(r"[^a-z0-9]+", " ", (_coerce_text(value) or "").lower()).strip()


def _tokens(value):
    return [token for token in _normalize(value).split(" ") if token]


def _contains_all_tokens(haystack, needle):
    haystack_tokens = set(_tokens(haystack))
    needle_tokens = _tokens(needle)
    return bool(needle_tokens) and all(token in haystack_tokens for token in needle_tokens)


def api_path(path, params=None):
    params = params or {}
    ordered = urllib.parse.urlencode(
        sorted(
            (key, _query_value(value))
            for key, value in params.items()
            if value is not None
        )
    )
    return f"{path}?{ordered}" if ordered else path


def _query_value(value):
    if isinstance(value, bool):
        return str(value).lower()
    return value


def _tmdb_param(video):
    video = video or {}
    kind = video.get("kind")
    tmdb_id = (
        video.get("series_tmdb_id") or video.get("tmdb_id")
        if kind == "episode"
        else video.get("tmdb_id")
    )
    if not tmdb_id:
        return None
    tmdb_value = str(tmdb_id)
    if tmdb_value.startswith(("movie:", "tv:")):
        return tmdb_value
    prefix = "movie" if kind == "movie" else "tv"
    return f"{prefix}:{tmdb_value}"


def build_entry_search_params(video, enable_name_search_fallback):
    video = video or {}
    anilist_id = video.get("anilist_id")
    if anilist_id:
        return {"anilist_id": anilist_id}

    tmdb = _tmdb_param(video)
    if tmdb:
        return {"tmdb_id": tmdb}

    kind = video.get("kind")
    if kind == "movie":
        title = (_coerce_text(video.get("title")) or "").strip().lower()
        return {"query": title} if title else None

    if kind == "episode" and enable_name_search_fallback:
        series = (_coerce_text(video.get("series")) or "").strip().lower()
        if not series:
            return None
        try:
            season = int(video.get("season") or 1)
        except (TypeError, ValueError):
            season = 1
        if season > 1:
            series = f"{series} {season}"
        return {"query": series}

    return None


def detect_subtitle_languages(filename):
    default = [SUPPORTED_ALPHA3]
    filename = filename or ""
    dot_parts = filename.split(".")
    bracket_parts = re.split(r"[\[\]\(\)]+", filename)
    candidate_group = ""
    if len(dot_parts) > 2:
        candidate_group = dot_parts[-2]
    elif len(bracket_parts) > 2:
        candidate_group = bracket_parts[-2]
    if not candidate_group:
        return default

    candidates = [item for item in re.split(r"[,\-+& ]+", candidate_group) if item]
    if any(re.search(r"\d", item) for item in candidates):
        return default
    if any(len(item) >= 5 for item in candidates):
        return default

    languages = []
    index = 0
    while index < len(candidates):
        candidate = candidates[index].lower()
        index += 1
        if candidate in {"ass", "srt", "ssa", "sub", "vtt", "zip", "rar", "7z"}:
            continue
        if len(candidate) == 4:
            candidates.append(candidate[:2])
            candidates.append(candidate[2:])
            continue
        if any(char in candidate for char in "[]()"):
            candidate = re.split(r"[\[\]\(\)]+", candidate)[0]
        alpha3 = LANGUAGE_SQUASH.get(candidate)
        if alpha3 is None and len(candidate) == 3:
            alpha3 = candidate
        if alpha3 and alpha3 not in languages:
            languages.append(alpha3)

    if not languages:
        return default
    if len(languages) > 1:
        return languages if SUPPORTED_ALPHA3 in languages else default
    return languages


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _is_archive(name):
    return (name or "").lower().endswith(ACCEPTED_ARCHIVE_EXTENSIONS)


def _is_unhandled_archive(name):
    return (name or "").lower().endswith(UNHANDLED_ARCHIVE_EXTENSIONS)


def filter_file_entries(files, enable_archives_download, enable_ai_subs, only_archives=False):
    files = [item for item in files or [] if not _is_unhandled_archive(item.get("name"))]
    archive_entries = [item for item in files if _is_archive(item.get("name"))]
    subtitle_entries = [
        item
        for item in files
        if not _is_archive(item.get("name")) and _subtitle_extension(item.get("name"))
    ]
    has_only_archives = bool(archive_entries) and not subtitle_entries
    if only_archives:
        files = archive_entries

    rows = []
    for item in files:
        filename = item.get("name") or ""
        is_archive = _is_archive(filename)
        if is_archive and not has_only_archives and not enable_archives_download:
            continue
        if not is_archive and not _subtitle_extension(filename):
            continue
        if not enable_ai_subs and AI_RE.search(filename):
            continue
        languages = detect_subtitle_languages(filename)
        if SUPPORTED_ALPHA3 not in languages:
            continue
        if len(languages) > 1:
            continue
        try:
            size = int(item.get("size", CORRUPT_FILE_SIZE_THRESHOLD))
        except (TypeError, ValueError):
            size = CORRUPT_FILE_SIZE_THRESHOLD
        if size < CORRUPT_FILE_SIZE_THRESHOLD:
            continue
        rows.append(item)
    return rows


def _require_config(config):
    api_key = str((config or {}).get("api_key") or "").strip()
    if not api_key:
        raise ValueError("jimaku api_key is required")
    return api_key


def _bool_config(config, key, default=False):
    value = (config or {}).get(key, default)
    return bool(value)


def _requested_japanese(languages):
    for language in languages or []:
        if isinstance(language, dict):
            alpha3 = str(language.get("alpha3") or "").lower()
            alpha2 = str(language.get("alpha2") or "").lower()
        else:
            alpha3 = str(language).lower()
            alpha2 = ""
        if alpha3 == SUPPORTED_ALPHA3 or alpha2 == SUPPORTED_ALPHA2:
            return {
                "alpha3": SUPPORTED_ALPHA3,
                "alpha2": SUPPORTED_ALPHA2,
                "hi": False,
                "forced": False,
            }
    return None


def _episode_offset_candidate(video):
    if (video or {}).get("kind") != "episode":
        return None
    try:
        season = int(video.get("season") or 1)
        episode = int(video.get("episode"))
        offset = int(video.get("series_anidb_season_episode_offset"))
    except (TypeError, ValueError):
        return None
    if season <= 1:
        return None
    offset = abs(offset)
    if offset and episode < offset:
        return episode + offset
    return None


_SEASON_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:s0*(?P<s1>\d{1,2})|season[\s._-]{0,3}0*(?P<s2>\d{1,2})"
    r"|(?P<s3>\d{1,2})(?:st|nd|rd|th)[\s._-]{0,3}season)(?![a-z0-9])",
    re.I,
)
_EXPLICIT_EP_RE = re.compile(
    r"(?<![a-z0-9])e(?:p(?:isode)?)?[\s._-]{0,2}0*(?P<episode>\d{1,4})(?:v\d{1,2})?(?![a-z0-9])",
    re.I,
)
_DASH_EP_RE = re.compile(
    r"(?:^|[\s_])-\s{1,3}0*(?P<episode>\d{1,4})(?:v\d{1,2})?(?=$|[\s.\[\(_-])",
    re.I,
)
_BRACKET_EP_RE = re.compile(r"[\[\(]0*(?P<episode>\d{1,4})(?:v\d{1,2})?[\]\)]", re.I)
_YEAR_RE = re.compile(r"(?<![0-9x])((?:19|20)\d{2})(?![0-9x])", re.I)
_LEADING_GROUP_RE = re.compile(r"^\[([^\[\]]{1,48})\]")
_TRAILING_GROUP_RE = re.compile(r"-([a-z0-9][a-z0-9._]{1,32})$", re.I)
_NON_GROUP_TOKENS = frozenset(
    {
        "dl",
        "rip",
        "ray",
        "bdrip",
        "brrip",
        "webrip",
        "webdl",
        "hdtv",
        "dvdrip",
        "remux",
        "x264",
        "x265",
        "h264",
        "h265",
        "avc",
        "hevc",
        "aac",
        "flac",
        "ac3",
        "dts",
        "10bit",
        "8bit",
        "10bpp",
        "ja",
        "jp",
        "jpn",
        "en",
        "eng",
        "srt",
        "ass",
        "ssa",
        "sub",
        "vtt",
        "zip",
        "rar",
        "7z",
    }
)
_RESOLUTION_MAP = (
    (re.compile(r"(?<![a-z0-9])(?:2160[pi]|3840x2160|4k|uhd)(?![a-z0-9])", re.I), "2160p"),
    (re.compile(r"(?<![a-z0-9])(?:1080[pi]|1920x1080)(?![a-z0-9])", re.I), "1080p"),
    (re.compile(r"(?<![a-z0-9])(?:720[pi]|1280x720)(?![a-z0-9])", re.I), "720p"),
    (re.compile(r"(?<![a-z0-9])576[pi](?![a-z0-9])", re.I), "576p"),
    (re.compile(r"(?<![a-z0-9])(?:480[pi]|848x480|640x480)(?![a-z0-9])", re.I), "480p"),
)
_SOURCE_MAP = (
    (
        re.compile(
            r"(?<![a-z0-9])(?:blu[\s._-]?ray|bd[\s._-]?rip|br[\s._-]?rip|bdremux|bdmv|bd)(?![a-z0-9])",
            re.I,
        ),
        "blu-ray",
    ),
    (re.compile(r"(?<![a-z0-9])web(?:[\s._-]?(?:dl|rip))?(?![a-z0-9])", re.I), "web"),
    (re.compile(r"(?<![a-z0-9])(?:hdtv|pdtv|sdtv|tvrip|dsr)(?![a-z0-9])", re.I), "hdtv"),
    (re.compile(r"(?<![a-z0-9])dvd(?:[\s._-]?(?:rip|remux))?(?![a-z0-9])", re.I), "dvd"),
    (re.compile(r"(?<![a-z0-9])tv(?![a-z0-9])", re.I), "tv"),
)
_VIDEO_CODEC_MAP = (
    (re.compile(r"(?<![a-z0-9])(?:[hx][ ._-]?265|hevc)(?![a-z0-9])", re.I), "h265"),
    (re.compile(r"(?<![a-z0-9])(?:[hx][ ._-]?264|avc)(?![a-z0-9])", re.I), "h264"),
    (re.compile(r"(?<![a-z0-9])av1(?![a-z0-9])", re.I), "av1"),
    (re.compile(r"(?<![a-z0-9])xvid(?![a-z0-9])", re.I), "xvid"),
    (re.compile(r"(?<![a-z0-9])divx(?![a-z0-9])", re.I), "divx"),
    (re.compile(r"(?<![a-z0-9])mpeg[\s._-]?2(?![a-z0-9])", re.I), "mpeg2"),
)
_STREAMING_SERVICE_MAP = (
    (re.compile(r"(?<![a-z0-9])(?:netflix|nf)(?![a-z0-9])", re.I), "netflix"),
    (re.compile(r"(?<![a-z0-9])(?:crunchyroll|cr)(?![a-z0-9])", re.I), "crunchyroll"),
    (re.compile(r"(?<![a-z0-9])(?:amazon|amzn)(?![a-z0-9])", re.I), "amazon"),
    (re.compile(r"(?<![a-z0-9])(?:disney\+?|dsnp)(?![a-z0-9])", re.I), "disney"),
    (re.compile(r"(?<![a-z0-9])hidive(?![a-z0-9])", re.I), "hidive"),
    (re.compile(r"(?<![a-z0-9])hulu(?![a-z0-9])", re.I), "hulu"),
    (re.compile(r"(?<![a-z0-9])abema(?![a-z0-9])", re.I), "abema"),
    (re.compile(r"(?<![a-z0-9])(?:bilibili|bili)(?![a-z0-9])", re.I), "bilibili"),
)


def _match_canonical(text, table):
    value = _coerce_text(text) or ""
    if not value:
        return None
    for pattern, canonical in table:
        if pattern.search(value):
            return canonical
    return None


def _strip_subtitle_suffixes(filename):
    stem = str(filename or "").strip()
    lower = stem.lower()
    for ext in (*SUBTITLE_EXTENSIONS, *ACCEPTED_ARCHIVE_EXTENSIONS):
        if lower.endswith(ext):
            stem = stem[: -len(ext)]
            break
    # Drop trailing language tag like ".jp" or ".ja" before scene-group detection.
    parts = stem.rsplit(".", 1)
    if len(parts) == 2 and parts[1].lower() in LANGUAGE_SQUASH:
        stem = parts[0]
    return stem


def _guess_release_group(filename):
    text = str(filename or "").strip()
    leading = _LEADING_GROUP_RE.match(text)
    if leading:
        candidate = leading.group(1).strip()
        if candidate and candidate.lower() not in _NON_GROUP_TOKENS:
            return candidate
    stem = _strip_subtitle_suffixes(text)
    trailing = _TRAILING_GROUP_RE.search(stem)
    if trailing:
        candidate = trailing.group(1).strip()
        if candidate.lower() not in _NON_GROUP_TOKENS and not candidate.isdigit():
            return candidate
    return None


def _guess_episode_number(filename):
    for pattern in (_SXXEYY_RE, _NXNN_RE):
        match = pattern.search(filename)
        if match:
            return _safe_int(match.group("season")), _safe_int(match.group("episode"))

    season = None
    season_match = _SEASON_ONLY_RE.search(filename)
    if season_match:
        for group_name in ("s1", "s2", "s3"):
            if season_match.group(group_name):
                season = _safe_int(season_match.group(group_name))
                break

    explicit = _EXPLICIT_EP_RE.search(filename)
    if explicit:
        return season, _safe_int(explicit.group("episode"))

    dash = _DASH_EP_RE.search(filename)
    if dash:
        ep = _safe_int(dash.group("episode"))
        if ep is not None and not (1900 <= ep <= 2099):
            return season, ep

    for bracket in _BRACKET_EP_RE.finditer(filename):
        ep = _safe_int(bracket.group("episode"))
        if ep is not None and not (1900 <= ep <= 2099):
            return season, ep

    return season, None


def _guess_filename(filename, is_movie=False):
    text = str(filename or "")
    guess = {}
    if not is_movie:
        season, episode = _guess_episode_number(text)
        if season is not None:
            guess["season"] = season
        if episode is not None:
            guess["episode"] = episode
    year_match = _YEAR_RE.search(text)
    if year_match:
        guess["year"] = int(year_match.group(1))
    source = _match_canonical(text, _SOURCE_MAP)
    if source:
        guess["source"] = source
    resolution = _match_canonical(text, _RESOLUTION_MAP)
    if resolution:
        guess["resolution"] = resolution
    video_codec = _match_canonical(text, _VIDEO_CODEC_MAP)
    if video_codec:
        guess["video_codec"] = video_codec
    streaming_service = _match_canonical(text, _STREAMING_SERVICE_MAP)
    if streaming_service:
        guess["streaming_service"] = streaming_service
    release_group = _guess_release_group(text)
    if release_group:
        guess["release_group"] = release_group
    return guess


def _matches_absolute_episode(video, guess):
    """Tell whether a filename guess matches the video by absolute episode number.

    Anime filenames often use absolute numbering, so the guessed episode is compared with
    video["absolute_episode"]. The guessed season, when present, must agree with
    video["season"] to avoid matching an absolute number that belongs to another season.
    """
    absolute_episode = _safe_int((video or {}).get("absolute_episode"))
    guessed_episode = (guess or {}).get("episode")
    if (
        not absolute_episode
        or absolute_episode <= 0
        or not isinstance(guessed_episode, int)
        or isinstance(guessed_episode, bool)
    ):
        return False

    guessed_season = (guess or {}).get("season")
    video_season = _safe_int((video or {}).get("season"))
    if guessed_season is not None and video_season is not None and guessed_season != video_season:
        return False

    return guessed_episode == absolute_episode


def _name_candidates(primary, alternatives):
    values = []
    if primary:
        values.append(primary)
    if isinstance(alternatives, str):
        values.append(alternatives)
    elif isinstance(alternatives, (list, tuple)):
        values.extend(alternatives)
    return [value for value in values if _coerce_text(value)]


def _compact_token(value):
    return re.sub(r"[^a-z0-9]+", "", (_coerce_text(value) or "").lower())


def derive_matches(video, entry, filename, episode=None):
    video = video or {}
    entry = entry or {}
    filename = filename or ""
    names = " ".join(
        str(item)
        for item in (entry.get("name"), entry.get("english_name"), entry.get("japanese_name"))
        if item
    )
    matches = []
    is_movie = video.get("kind") == "movie"
    is_episode = video.get("kind") == "episode"

    if is_movie:
        candidates = _name_candidates(video.get("title"), video.get("alternative_titles"))
        if any(_contains_all_tokens(names, c) or _contains_all_tokens(filename, c) for c in candidates):
            matches.append("title")
    elif is_episode:
        candidates = _name_candidates(video.get("series"), video.get("alternative_series"))
        if any(_contains_all_tokens(names, c) or _contains_all_tokens(filename, c) for c in candidates):
            matches.append("series")

    guess = _guess_filename(filename, is_movie=is_movie)

    if is_episode:
        video_season = _safe_int(video.get("season"))
        video_episode = _safe_int(video.get("episode"))
        guessed_season = guess.get("season")
        guessed_episode = guess.get("episode")

        if video_season is not None and guessed_season == video_season:
            matches.append("season")
        if (
            video_episode is not None
            and guessed_episode == video_episode
            and (guessed_season is None or video_season is None or guessed_season == video_season)
        ):
            matches.append("episode")

        if "episode" not in matches and _matches_absolute_episode(video, guess):
            matches.append("episode")
            # The absolute number identifies the episode, so the season is inferred when the filename names none.
            if guessed_season is None:
                matches.append("season")

        # Preserve AniDB season-offset numbering translation (e.g. S02E05 + offset 12 -> S01E17 / E17).
        if "episode" not in matches:
            effective_episode = _safe_int(episode)
            offset_episode = _episode_offset_candidate(video)
            if (
                offset_episode is not None
                and effective_episode == offset_episode
                and guessed_episode == effective_episode
                and guessed_season in (None, 1, video_season)
            ):
                matches.append("episode")
                if "season" not in matches and guessed_season in (None, 1):
                    matches.append("season")

    video_year = _safe_int(video.get("year"))
    if video_year is not None and guess.get("year") == video_year:
        matches.append("year")

    video_source = _match_canonical(video.get("source"), _SOURCE_MAP)
    if video_source and guess.get("source") == video_source:
        matches.append("source")

    video_resolution = _match_canonical(video.get("resolution"), _RESOLUTION_MAP)
    if video_resolution and guess.get("resolution") == video_resolution:
        matches.append("resolution")

    video_codec = _match_canonical(video.get("video_codec"), _VIDEO_CODEC_MAP)
    if video_codec and guess.get("video_codec") == video_codec:
        matches.append("video_codec")

    video_service = _match_canonical(video.get("streaming_service"), _STREAMING_SERVICE_MAP)
    if video_service and guess.get("streaming_service") == video_service:
        matches.append("streaming_service")

    video_group = _compact_token(video.get("release_group"))
    guessed_group = _compact_token(guess.get("release_group"))
    if video_group and (
        guessed_group == video_group
        or (not guessed_group and _contains_all_tokens(filename, video.get("release_group")))
    ):
        matches.append("release_group")

    # Prioritize .srt by repurposing the audio_codec match.
    if filename.lower().endswith(".srt"):
        matches.append("audio_codec")
    return list(dict.fromkeys(matches))


def compute_score(matches):
    weights = {
        "title": 50,
        "series": 30,
        "year": 10,
        "season": 10,
        "episode": 15,
        "source": 10,
        "release_group": 10,
        "resolution": 5,
        "video_codec": 4,
        "streaming_service": 3,
        "audio_codec": 3,
    }
    return min(sum(weights.get(match, 0) for match in set(matches or [])), 100)


class JimakuProvider:
    def search(self, video, languages, config):
        _require_config(config)
        language = _requested_japanese(languages)
        if language is None:
            return []

        enable_name_search_fallback = _bool_config(config, "enable_name_search_fallback", True)
        enable_archives_download = _bool_config(config, "enable_archives_download", False)
        enable_ai_subs = _bool_config(config, "enable_ai_subs", False)

        params = build_entry_search_params(video, enable_name_search_fallback)
        if not params:
            return []

        entry_rows = self._search_entries(params, config)
        if not entry_rows:
            return []
        entry = entry_rows[0]
        is_movie_entry = bool((entry.get("flags") or {}).get("movie"))

        files, effective_episode, only_archives = self._files_for_entry(
            entry.get("id"),
            video,
            is_movie_entry,
            config,
        )
        rows = filter_file_entries(
            files,
            enable_archives_download=enable_archives_download,
            enable_ai_subs=enable_ai_subs,
            only_archives=only_archives,
        )
        results = [
            self._result(video, entry, item, language, effective_episode)
            for item in rows
        ]
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def download(self, provider_payload, language, config):
        del language
        _require_config(config)
        payload = provider_payload or {}
        url = payload.get("url")
        if not url:
            raise ValueError("jimaku download requires url")
        url = _require_jimaku_url(url)
        body = self._http_get(url, config=config)
        return _download_payload(body, payload)

    def _search_entries(self, params, config):
        attempts = [dict(params)]
        if "query" in params:
            live_action_params = dict(params)
            live_action_params["anime"] = False
            params["anime"] = True
            attempts = [dict(params), live_action_params]
        for params_for_attempt in attempts:
            rows = self._get_json("entries/search", params_for_attempt, config=config)
            if rows:
                return rows
        return []

    def _files_for_entry(self, entry_id, video, is_movie_entry, config):
        path = f"entries/{entry_id}/files"
        if (video or {}).get("kind") != "episode" or is_movie_entry:
            return self._get_json(path, config=config), None, False

        episode = video.get("episode")
        adjusted = _episode_offset_candidate(video)
        if adjusted is not None:
            rows = self._get_json(path, {"episode": adjusted}, config=config)
            if rows:
                return rows, adjusted, False

        rows = self._get_json(path, {"episode": episode}, config=config)
        if rows:
            return rows, episode, False
        rows = self._get_json(path, config=config)
        return rows, episode, True

    def _result(self, video, entry, item, language, episode):
        filename = item.get("name") or ""
        matches = derive_matches(video, entry, filename, episode)
        score = compute_score(matches)
        return {
            "provider": PROVIDER_ID,
            "id": f"jimaku-{entry.get('id')}-{_hash_id(item.get('url') or filename)}",
            "language": language,
            "release_info": filename,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": item.get("url"),
            "display": {
                "source": "jimaku",
                "entry": entry.get("name") or entry.get("english_name"),
                "release": filename,
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "url": item.get("url"),
                "filename": filename,
                "is_archive": _is_archive(filename),
                "entry_id": entry.get("id"),
                "episode": episode,
                "video": {
                    "kind": (video or {}).get("kind"),
                    "season": (video or {}).get("season"),
                    "episode": episode,
                    "title": (video or {}).get("title"),
                    "series": (video or {}).get("series"),
                },
            },
        }

    def _get_json(self, path, params=None, config=None):
        body = self._http_get(api_path(path, params), config=config, api=True)
        try:
            data = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("jimaku API did not return JSON") from exc
        if isinstance(data, dict) and "error" in data:
            if data.get("code") == 7 or data.get("error") == "unauthorized":
                raise PermissionError("jimaku API key is unauthorized")
            raise RuntimeError(f"jimaku API returned error: {data.get('error')}")
        return data

    def _http_get(self, url, config=None, api=False, max_bytes=MAX_HTTP_BYTES):
        api_key = _require_config(config)
        full_url = urllib.parse.urljoin(f"{BASE_URL}/", url) if api else url
        full_url = _require_jimaku_url(full_url)
        headers = {
            "User-Agent": USER_AGENT,
        }
        if api or _is_jimaku_api_url(full_url):
            headers["Authorization"] = api_key
        request = urllib.request.Request(full_url, headers=headers)
        opener = urllib.request.build_opener(_JimakuRedirectHandler())
        for attempt in range(RATE_LIMIT_RETRIES):
            try:
                with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                    try:
                        data = response.read(max_bytes + 1)
                    except TypeError:
                        data = response.read()
                if len(data) > max_bytes:
                    raise ValueError("jimaku response exceeded size limit")
                return data
            except urllib.error.HTTPError as error:
                if error.code == 429 and attempt < RATE_LIMIT_RETRIES - 1:
                    delay = _rate_limit_delay(error)
                    error.close()
                    time.sleep(delay)
                    continue
                if error.code == 401:
                    error.close()
                    raise PermissionError("jimaku API key is unauthorized") from error
                raise
        raise RuntimeError("jimaku rate limit retry loop exited unexpectedly")


def _jimaku_url_parts(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or not (host == "jimaku.cc" or host.endswith(".jimaku.cc"))
    ):
        return None
    return parts


def _require_jimaku_url(url):
    if _jimaku_url_parts(url) is None:
        raise ValueError("jimaku URL must use https://jimaku.cc")
    return str(url)


def _is_jimaku_api_url(url):
    parts = _jimaku_url_parts(url)
    return bool(
        parts is not None
        and (parts.hostname or "").lower() == "jimaku.cc"
        and (parts.path == "/api" or parts.path.startswith("/api/"))
    )


class _JimakuRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within jimaku.cc and strip auth off the API host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _require_jimaku_url(resolved)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None and (
            not _is_jimaku_api_url(resolved)
            or (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
            != (urllib.parse.urlsplit(resolved).hostname or "").lower()
        ):
            for header_name in list(redirected.headers):
                if header_name.lower() == "authorization":
                    redirected.remove_header(header_name)
        return redirected


def _rate_limit_delay(error):
    value = error.headers.get("x-ratelimit-reset-after") if error.headers else None
    try:
        return min(max(float(value), 0.0), 5.0)
    except (TypeError, ValueError):
        return 5.0


def _hash_id(value):
    return _hashlib.sha1(str(value or "").encode("utf-8")).hexdigest()[:12]


def _format_from_filename(filename):
    return _subtitle_extension(filename) or "srt"


def _content_payload(content, subtitle_format, empty=False):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess only reintroduces mojibake. Leave encoding unset and let the host normalize.
    content = content or b""
    return {
        "content_b64": _base64.b64encode(content).decode("ascii"),
        "content_sha256": _hashlib.sha256(content).hexdigest(),
        "content_type": "application/x-subrip" if subtitle_format == "srt" else "text/plain",
        "format": subtitle_format,
        "empty": bool(empty),
    }


def _download_payload(body, payload):
    payload = payload or {}
    # Reject broken responses up front: the API can answer with an empty stream or an
    # HTML/error page that would otherwise look like a successful download.
    if not body or not body.strip():
        raise ValueError(f"jimaku empty download for {payload.get('filename') or payload.get('url')}")
    if _is_html_body(body):
        raise ValueError(f"jimaku returned an HTML/error page for {payload.get('filename') or payload.get('url')}")
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back to
        # the host, which lists it, detects encoding, and either reads the named member or
        # picks one by episode.
        archive = {
            "archive_b64": _base64.b64encode(body).decode("ascii"),
            "archive_sha256": _hashlib.sha256(body).hexdigest(),
        }
        member = _select_zip_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            episode = _safe_int(payload.get("episode"))
            if episode is None or episode < 0:
                episode = _safe_int((payload.get("video") or {}).get("episode"))
            archive["episode"] = episode if episode is not None and episode >= 0 else None
        return archive
    # Direct, non-archive subtitle body.
    return _content_payload(body, _format_from_filename(payload.get("filename")))


def _safe_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Left boundary (?<![a-z0-9]) stops "s01e05" matching inside a glued token like "abcs01e05".
_SXXEYY_RE = re.compile(r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]{0,4}e0*(?P<episode>\d{1,3})(?!\d)", re.I)
_NXNN_RE = re.compile(r"(?<![a-z0-9])(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})(?!\d)", re.I)


def _member_has_episode(name, season, episode):
    # Match the requested episode as a delimited token. Tolerate a separator between the
    # season and episode parts (S01E05, S01.E05, S01 E05, S01-E05), the NxNN form (1x05),
    # and a bare Exx when the season is implicit (jimaku packs are usually single-season).
    # The (?!\d) guards stop "e05" matching "e050" and "720"/"264" from matching "720p"/"x264".
    text = _normalize(name)
    if season is not None:
        carries_season = False
        for match in _SXXEYY_RE.finditer(text):
            carries_season = True
            if _safe_int(match.group("season")) == season and _safe_int(match.group("episode")) == episode:
                return True
        for match in _NXNN_RE.finditer(text):
            carries_season = True
            if _safe_int(match.group("season")) == season and _safe_int(match.group("episode")) == episode:
                return True
        # A member that carries an explicit season token (SxxEyy / NxNN) whose season
        # disagrees with the request must NOT fall through to the bare-E branch. Because
        # _normalize turns "Show.S01.E05" into "show s01 e05", a season=2 request would
        # otherwise let the bare-E branch pin the S01E05 member, and the host's exact
        # "member in namelist" check delivers that wrong-season file silently (no loud
        # failure). Only seasonless members may use the bare-E fallback below; season-
        # bearing members defer to host episode selection.
        if carries_season:
            return False
    return bool(re.search(rf"(?<![a-z\d])e0*{episode}(?!\d)", text))


def _member_carries_episode_markers(names, season):
    # True when at least one member encodes an SxxExx, NxNN, or bare-Exx token. Used to
    # decide whether a missing requested episode means "defer to host" (markers present but
    # not ours) versus "let the host pick" (no episode structure at all, e.g. a movie pack).
    for name in names:
        text = _normalize(name)
        if _SXXEYY_RE.search(text):
            return True
        if season is not None and re.search(rf"(?<!\d){season}x\d{{1,3}}(?!\d)", text):
            return True
        if re.search(r"(?<![a-z\d])e\d{1,3}(?!\d)", text):
            return True
    return False


def _select_zip_member(body, payload):
    # Pin the lone zip member that matches the requested season+episode. Listing only, no
    # extraction or decoding: the host reads the named member (an exact namelist match that
    # hard-fails on mismatch) and runs chardet. Returns None for rar/7z (not stdlib-listable),
    # a single non-forced subtitle member (nothing to disambiguate), or when no confident unique
    # match exists, so the caller falls back to host-side episode selection.
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body or b"")):
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        all_subs = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and _subtitle_extension(name)
            and "__MACOSX" not in name.replace("\\", "/").split("/")
            and not name.replace("\\", "/").rsplit("/", 1)[-1].startswith(".")
        ]
    excluded_forced = [name for name in all_subs if "forced" in _tokens(name)]
    members = [name for name in all_subs if "forced" not in _tokens(name)]
    if all_subs and not members:
        raise ValueError("jimaku archive contains only forced subtitle members")
    video = payload.get("video") or {}
    season = _safe_int(video.get("season"))
    episode = _safe_int(payload.get("episode"))
    if episode is None or episode < 0:
        episode = _safe_int(video.get("episode"))
    if episode is not None and episode < 0:
        episode = None
    if len(members) == 1:
        if excluded_forced:
            if episode is None or _member_has_episode(members[0], season, episode) or not _member_carries_episode_markers(members, season):
                return members[0]
            raise ValueError("jimaku archive carries no non-forced subtitle for requested episode")
        return None  # a lone non-forced member: the host's episode pick already lands here
    if len(members) < 2 or episode is None:
        return None
    matches = [name for name in members if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    if not matches and any(_member_has_episode(name, season, episode) for name in excluded_forced):
        raise ValueError("jimaku archive carries only a forced subtitle for requested episode")
    if not matches and _member_carries_episode_markers(members, season):
        # The pack carries episode markers but not the requested one: pinning a wrong
        # member would hard-fail the host download, so defer to episode selection.
        return None
    # Zero matches without markers, or several members claiming the same episode: cannot
    # confidently disambiguate, so let the host pick by episode.
    return None


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_rar_archive(body):
    return bool(body) and (
        body.startswith(b"Rar!\x1a\x07\x00")
        or body.startswith(b"Rar!\x1a\x07\x01\x00")
    )


def _is_html_body(body):
    if not body:
        return False
    head = body[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or head.startswith(b"<!--")
        or b"<body" in head
        or b"<head" in head
    )
