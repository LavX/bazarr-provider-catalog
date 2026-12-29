"""AnimeSub.info provider for the Bazarr+ Provider Hub catalog."""

import base64 as _base64
import hashlib as _hashlib
import io
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROVIDER_ID = "animesubinfo"
BASE_URL = "https://animesub.info"
API_BASE_URL = f"{BASE_URL}/api/v1"
SUBTITLES_API_URL = f"{API_BASE_URL}/subtitles"
HTTP_TIMEOUT_SECONDS = 15
MAX_HTTP_BYTES = 16 * 1024 * 1024
HTTP_RETRIES = 2
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8.0
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
SUPPORTED_LANGUAGES = {"pol": "pl"}
ALPHA2_TO_ALPHA3 = {value: key for key, value in SUPPORTED_LANGUAGES.items()}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
API_FORMAT_MAP = {
    "ass": "ass",
    "ssa": "ssa",
    "srt": "srt",
    "vtt": "vtt",
    "mdvd": "sub",
    "sub": "sub",
    "mpl2": "mpl",
    "tmp": "txt",
}
USER_AGENT = "BazarrProviderHub/1.0"

_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_EPISODE_RE = re.compile(r"\b(?:ep|episode)\s*0*(\d{1,4})\b", re.I)
_SEASON_RE = re.compile(r"\b(?:season|s)\s*0*(\d{1,2})\b|\b(\d{1,2})(?:nd|rd|th)\s+season\b", re.I)
_SEASON_EPISODE_FILE_RE = re.compile(r"(?<![a-z0-9])s\d{1,2}\s*e0*(\d{1,3})(?!\d)", re.I)
_EPISODE_FILE_RE = re.compile(r"\b(?:ep|episode)\s*0*(\d{1,4})\b", re.I)
_EPISODE_X_FILE_RE = re.compile(r"(?<![a-z0-9])\d{1,2}x0*(\d{1,3})(?!\d)", re.I)
_SEASON_EPISODE_TAG_RE = re.compile(
    r"(?<![a-z0-9])(?:s(?P<s>\d{1,2})[\s._-]{0,2}e(?P<e>\d{1,3})|(?P<xs>\d{1,2})x(?P<xe>\d{1,3}))(?!\d)",
    re.I,
)
_SPECIAL_EPISODE_RE = re.compile(
    r"(?<![a-z0-9])(?:ova|oad|ona|special|sp)[\s._-]{0,2}(\d{1,3})(?![a-z0-9])",
    re.I,
)


def _validate_animesub_url(url):
    parsed = urllib.parse.urlsplit(str(url or ""))
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in {"animesub.info", "www.animesub.info"}
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
    ):
        raise ValueError("animesubinfo URL must use https://animesub.info")
    return str(url)


class _AnimeSubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            dest = _validate_animesub_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, dest)


def parse_search_results(body):
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = str(body or "")
    try:
        payload = json.loads(text)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    raw_items = payload.get("data")
    if not isinstance(raw_items, list):
        return []

    rows = []
    for item in raw_items:
        row = _row_from_api_item(item)
        if row:
            rows.append(row)
    return rows


def _row_from_api_item(item):
    if not isinstance(item, dict):
        return None
    raw_id = item.get("id")
    if raw_id is None or isinstance(raw_id, bool):
        return None
    subtitle_id = str(raw_id).strip()
    if not subtitle_id:
        return None

    files = [entry for entry in (item.get("files") or []) if isinstance(entry, dict)]
    raw_download_url = item.get("download_url")
    if raw_download_url:
        try:
            download_url = _validate_animesub_url(raw_download_url)
        except ValueError:
            download_url = f"{SUBTITLES_API_URL}/{urllib.parse.quote(subtitle_id, safe='')}/download"
    else:
        download_url = f"{SUBTITLES_API_URL}/{urllib.parse.quote(subtitle_id, safe='')}/download"

    raw_page_url = item.get("url")
    try:
        page_url = _validate_animesub_url(raw_page_url) if raw_page_url else f"{BASE_URL}/"
    except ValueError:
        page_url = f"{BASE_URL}/"

    releases = _dedupe(
        [
            *[str(entry.get("release")).strip() for entry in files if str(entry.get("release") or "").strip()],
            *parse_release_groups(item.get("comment") or item.get("description") or ""),
        ]
    )
    filenames = _dedupe(
        [str(entry.get("filename")).strip() for entry in files if str(entry.get("filename") or "").strip()]
    )
    single_file = files[0] if len(files) == 1 else None
    raw_format = (single_file.get("format") if single_file else (files[0].get("format") if files else None)) or ""
    mapped_format = API_FORMAT_MAP.get(str(raw_format).strip().lower(), "")
    total_size = sum(_int_or_zero(entry.get("size")) for entry in files)

    return {
        "subtitle_id": subtitle_id,
        "anime_id": _int_or_none(item.get("anime_id")),
        "mal_id": _int_or_none(item.get("mal_id")),
        "title": str(item.get("title") or "").strip(),
        "episode": _int_or_none(item.get("episode")),
        "is_special": bool(item.get("is_special")),
        "author": str(item.get("author") or "").strip(),
        "is_ai": bool(item.get("is_ai")),
        "page_url": page_url,
        "download_url": download_url,
        "format": mapped_format,
        "size_bytes": total_size,
        "filenames": filenames,
        "release_groups": releases,
        "single_filename": str(single_file.get("filename") or "").strip() if single_file else "",
    }


def build_search_queries(video):
    video = video or {}
    kind = video.get("kind")
    queries = []
    if kind == "episode":
        titles = _dedupe(
            [
                str(value).strip()
                for value in [video.get("series"), *(video.get("alternative_series") or [])[:2]]
                if str(value or "").strip()
            ]
        )
        if not titles:
            return []
        episodes = _dedupe(
            [
                num
                for num in (
                    _positive_int(video.get("absolute_episode")),
                    _positive_int(video.get("episode")),
                )
                if num is not None
            ]
        )
        if episodes:
            for ep in episodes:
                for title in titles:
                    queries.append({"q": title, "episode": ep, "limit": 50})
        else:
            for title in titles:
                queries.append({"q": title, "limit": 50})
        if _int_or_none(video.get("season")) == 0:
            for title in titles:
                queries.append({"q": title, "limit": 50})
    elif kind == "movie":
        titles = _dedupe(
            [
                str(value).strip()
                for value in [video.get("title"), *(video.get("alternative_titles") or [])[:2]]
                if str(value or "").strip()
            ]
        )
        for title in titles:
            queries.append({"q": title, "limit": 50})
    return queries


def search_url_for(params):
    return f"{SUBTITLES_API_URL}?{urllib.parse.urlencode(params)}"


def derive_matches(video, row):
    video = video or {}
    kind = video.get("kind")
    matches = []
    texts = [row.get("title"), *(row.get("filenames") or ())]
    normalized_texts = [_normalize(value) for value in texts if value]

    if kind == "episode":
        wanted = _normalize(video.get("series"))
        alternatives = [_normalize(item) for item in video.get("alternative_series") or [] if item]
        if wanted and any(wanted in text or text in wanted for text in normalized_texts):
            matches.append("series")
        elif any(alt and any(alt in text or text in alt for text in normalized_texts) for alt in alternatives):
            matches.append("series")
        seasons, episodes = _row_seasons_and_episodes(row)
        wanted_season = _int_or_none(video.get("season"))
        if wanted_season is not None and (
            wanted_season in seasons or (wanted_season == 1 and not seasons)
        ):
            matches.append("season")
        wanted_episodes = {
            num
            for num in (_int_or_none(video.get("episode")), _int_or_none(video.get("absolute_episode")))
            if num is not None
        }
        if episodes & wanted_episodes:
            matches.append("episode")
        wanted_group = _normalize(video.get("release_group"))
        if wanted_group and any(
            wanted_group in _normalize(value)
            for value in (*(row.get("release_groups") or ()), *(row.get("filenames") or ()))
        ):
            matches.append("release_group")
    elif kind == "movie":
        wanted = _normalize(video.get("title"))
        alternatives = [_normalize(item) for item in video.get("alternative_titles") or [] if item]
        if wanted and any(wanted in text or text in wanted for text in normalized_texts):
            matches.append("title")
        elif any(alt and any(alt in text or text in alt for text in normalized_texts) for alt in alternatives):
            matches.append("title")
        year = _int_or_none(video.get("year"))
        if year is not None and any(str(year) in str(value or "") for value in texts):
            matches.append("year")
        matches.append("movie")

    if row.get("format") == "ass":
        matches.append("audio_codec")
    return _dedupe(matches)


def _parse_text_episode_info(text, is_special=False):
    if not text:
        return None, None
    season = None
    episode = None
    tag_match = _SEASON_EPISODE_TAG_RE.search(text)
    if tag_match:
        season = int(tag_match.group("s") or tag_match.group("xs"))
        episode = int(tag_match.group("e") or tag_match.group("xe"))
    if episode is None:
        match = _EPISODE_RE.search(text) or (_SPECIAL_EPISODE_RE.search(text) if is_special else None)
        if match:
            episode = int(match.group(1))
    if season is None:
        match = _SEASON_RE.search(text)
        if match:
            season = int(match.group(1) or match.group(2))
    return season, episode


def _row_seasons_and_episodes(row):
    seasons = set()
    episodes = set()
    row_episode = _int_or_none(row.get("episode"))
    if row_episode is not None:
        episodes.add(row_episode)
    is_special = bool(row.get("is_special"))
    for text in (row.get("title"), *(row.get("filenames") or ())):
        parsed_season, parsed_episode = _parse_text_episode_info(text, is_special=is_special)
        if parsed_season is not None:
            seasons.add(parsed_season)
        if row_episode is None and parsed_episode is not None:
            episodes.add(parsed_episode)
    return seasons, episodes


def parse_episode_info(row):
    seasons, episodes = _row_seasons_and_episodes(row)
    season = next(iter(seasons)) if len(seasons) == 1 else None
    row_episode = _int_or_none(row.get("episode"))
    if row_episode is not None:
        episode = row_episode
    else:
        episode = next(iter(episodes)) if len(episodes) == 1 else None
    return season, episode


def _special_row_matches(row, seasons, episodes, wanted_episodes):
    if seasons and 0 not in seasons:
        return False
    if wanted_episodes and episodes:
        return bool(episodes & wanted_episodes)
    return bool(row.get("is_special"))


def _row_matches_video_scope(video, row):
    kind = (video or {}).get("kind")
    row_episode = _int_or_none(row.get("episode"))
    if kind == "movie":
        return row.get("is_special") or row_episode in (None, 1)
    if kind != "episode":
        return False
    wanted_season = _int_or_none(video.get("season"))
    seasons, episodes = _row_seasons_and_episodes(row)
    abs_episode = _int_or_none(video.get("absolute_episode"))
    wanted_episodes = {
        num
        for num in (abs_episode, _int_or_none(video.get("episode")))
        if num is not None
    }
    if wanted_season == 0:
        return _special_row_matches(row, seasons, episodes, wanted_episodes)
    if row.get("is_special") and row_episode is None:
        return False
    if (
        wanted_season is not None
        and seasons
        and wanted_season not in seasons
        and (abs_episode is None or abs_episode not in episodes)
    ):
        return False
    if wanted_episodes and episodes:
        return bool(episodes & wanted_episodes)
    return True


class AnimeSubInfoProvider:
    def __init__(self):
        self._opener = urllib.request.build_opener(_AnimeSubRedirectHandler())

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, accept="application/json", max_bytes=MAX_HTTP_BYTES):
        url = _validate_animesub_url(url)
        request = urllib.request.Request(url, headers=_headers(accept=accept))
        return self._open_with_retry(request, timeout, max_bytes=max_bytes)

    def _open_with_retry(self, request, timeout, max_bytes=MAX_HTTP_BYTES):
        # Bounded transport retry around the raw urllib call only. Retries transient
        # failures (connection errors, timeouts, HTTP 5xx and 429) so a single network
        # blip does not abort a search or download.
        for attempt in range(1, HTTP_RETRIES + 2):
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("animesubinfo response exceeded size limit")
                return data
            except urllib.error.HTTPError as error:
                if error.code not in RETRY_STATUS_CODES or attempt > HTTP_RETRIES:
                    raise
                delay = _retry_after_delay(error) if error.code in (429, 503) else None
                error.close()
                if delay is None:
                    delay = _backoff_delay(attempt)
                time.sleep(delay)
            except (TimeoutError, socket.timeout, urllib.error.URLError):
                if attempt > HTTP_RETRIES:
                    raise
                time.sleep(_backoff_delay(attempt))
        raise RuntimeError("unreachable animesubinfo retry state")

    def search(self, video, languages, config):
        if (video or {}).get("kind") not in {"movie", "episode"}:
            return []
        if not _wants_polish(languages):
            return []
        config = dict(config or {})
        results = []
        seen = set()
        for params in build_search_queries(video):
            url = search_url_for(params)
            _sleep(config)
            try:
                body = self._http_get(url)
            except urllib.error.HTTPError as error:
                status = error.code
                error.close()
                if status == 404:
                    continue
                raise
            rows = parse_search_results(body)
            added_this_query = False
            for row in rows:
                if not _row_matches_video_scope(video, row):
                    continue
                subtitle_id = row["subtitle_id"]
                if subtitle_id in seen:
                    continue
                seen.add(subtitle_id)
                results.append(self._result(video, row))
                added_this_query = True
            if added_this_query:
                break
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, row):
        matches = derive_matches(video, row)
        score = _score(matches, row)
        release_info = _release_info(row)
        default_ext = row.get("format") or "zip"
        filename = row.get("single_filename") or f"animesubinfo.{_slug(release_info)}.{row['subtitle_id']}.pl.{default_ext}"
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": row["subtitle_id"],
            "download_url": row["download_url"],
            "filename": filename,
            "format": row.get("format") or "",
            "title": row.get("title"),
            "author": row.get("author"),
            "release_groups": row.get("release_groups", []),
        }
        season, episode = parse_episode_info(row)
        if season is not None:
            payload["season"] = season
        if episode is not None:
            payload["episode"] = episode
        elif (video or {}).get("kind") == "episode":
            _seasons, row_episodes = _row_seasons_and_episodes(row)
            req_ep = _int_or_none(video.get("episode"))
            abs_ep = _int_or_none(video.get("absolute_episode"))
            if abs_ep is not None and abs_ep in row_episodes and req_ep not in row_episodes:
                payload["episode"] = abs_ep
            elif req_ep is not None:
                payload["episode"] = req_ep
            elif abs_ep is not None:
                payload["episode"] = abs_ep
        return {
            "provider": PROVIDER_ID,
            "id": f"animesubinfo-{row['subtitle_id']}-pol",
            "language": {
                "alpha3": "pol",
                "alpha2": "pl",
                "hi": False,
                "forced": False,
            },
            "release_info": release_info,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "ai_translated": bool(row.get("is_ai")),
            "page_link": row.get("page_url") or f"{BASE_URL}/",
            "display": {
                "source": "animesubinfo",
                "title": row.get("title") or release_info,
                "release": release_info,
                "uploader": row.get("author") or None,
                "format": row.get("format") or None,
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del language, config
        payload = dict(provider_payload or {})
        download_url = payload.get("download_url")
        subtitle_id = str(payload.get("subtitle_id") or "").strip()
        if download_url and str(download_url).startswith(f"{API_BASE_URL}/"):
            url = _validate_animesub_url(download_url)
        elif subtitle_id:
            url = _validate_animesub_url(
                f"{SUBTITLES_API_URL}/{urllib.parse.quote(subtitle_id, safe='')}/download"
            )
        elif download_url:
            url = _validate_animesub_url(download_url)
        else:
            raise ValueError("animesubinfo download requires download_url or subtitle_id")
        body = self._http_get(url, accept="*/*")
        return _download_payload(body, payload)


def _download_payload(body, payload=None):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"animesubinfo empty download for subtitle {payload.get('subtitle_id')}")
    if zipfile.is_zipfile(io.BytesIO(body)):
        # Host-side extraction (Provider Hub v1.1+): list the zip cheaply with stdlib to
        # pick the member, then hand the raw archive bytes back. The host extracts the
        # member and detects encoding via Subtitle.normalize().
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            member = select_subtitle_file(archive.namelist(), payload)
        return {
            "archive_b64": _base64.b64encode(body).decode("ascii"),
            "archive_sha256": _hashlib.sha256(body).hexdigest(),
            "member": member,
        }
    if _is_rar_archive(body) or _is_7z_archive(body):
        # rar/7z cannot be listed with stdlib; let the host pick the member by episode.
        archive = {
            "archive_b64": _base64.b64encode(body).decode("ascii"),
            "archive_sha256": _hashlib.sha256(body).hexdigest(),
        }
        episode = _int_or_none(payload.get("episode"))
        if episode is not None and episode >= 0:
            archive["episode"] = episode
        return archive
    if _looks_like_html(body) or _looks_like_json_error(body):
        raise ValueError(f"animesubinfo returned an error page for subtitle {payload.get('subtitle_id')}")
    subtitle_format = (
        _subtitle_format_from_body(body)
        or API_FORMAT_MAP.get(str(payload.get("format") or "").strip().lower())
        or _format_from_filename(payload.get("filename"))
    )
    return _content_payload(_normalize_line_endings(body), subtitle_format)


def _is_usable_zip_member(name):
    if not name or name.endswith("/"):
        return False
    segments = name.replace("\\", "/").split("/")
    if "__MACOSX" in segments or segments[-1].startswith("."):
        return False
    return bool(_subtitle_extension(segments[-1])) and "forced" not in _normalize(name).split()


def select_subtitle_file(names, payload):
    candidates = [name for name in names if _is_usable_zip_member(name)]
    if not candidates:
        raise ValueError("animesubinfo archive contains no supported non-forced subtitle files")
    episode = _int_or_none((payload or {}).get("episode"))

    if episode is not None:
        explicit_matches = [name for name in candidates if episode in _explicit_episode_numbers(name)]
        explicit_nonmatches = [
            name
            for name in candidates
            if _explicit_episode_numbers(name) and episode not in _explicit_episode_numbers(name)
        ]
        generic_matches = [
            name
            for name in candidates
            if not _explicit_episode_numbers(name) and _has_standalone_episode_number(name, episode)
        ]
        if explicit_matches:
            candidates = explicit_matches
        elif explicit_nonmatches and generic_matches:
            candidates = generic_matches
        elif explicit_nonmatches:
            raise ValueError("animesubinfo archive contains no subtitle file for requested episode")

    def sort_key(name):
        episode_rank = 1
        if episode is not None and _filename_episode_matches(name, episode):
            episode_rank = 0
        return (episode_rank, _extension_rank(name), len(name), name.lower())

    return sorted(candidates, key=sort_key)[0]


def _explicit_episode_numbers(name):
    basename = os.path.basename(name or "").lower()
    numbers = []
    for pattern in (_SEASON_EPISODE_FILE_RE, _EPISODE_FILE_RE, _EPISODE_X_FILE_RE):
        for match in pattern.finditer(basename):
            try:
                numbers.append(int(match.group(1)))
            except (TypeError, ValueError):
                pass
    return numbers


def _has_standalone_episode_number(name, episode):
    basename = os.path.basename(name or "").lower()
    return re.search(rf"(?<![a-z0-9])0*{int(episode)}(?![a-z0-9])", basename) is not None


def _filename_episode_matches(name, episode):
    explicit_numbers = _explicit_episode_numbers(name)
    if explicit_numbers:
        return int(episode) in explicit_numbers
    return _has_standalone_episode_number(name, episode)


def _score(matches, row):
    score = 55
    if "title" in matches or "series" in matches:
        score += 18
    if "year" in matches:
        score += 8
    if "season" in matches:
        score += 6
    if "episode" in matches:
        score += 14
    if "release_group" in matches:
        score += 5
    if "audio_codec" in matches:
        score += 4
    if row.get("is_ai"):
        score = max(40, score - 5)
    return min(score, 100)


def _release_info(row):
    if row.get("single_filename"):
        return row["single_filename"]
    parts = [row.get("title")]
    if row.get("episode") is not None:
        parts.append(f"ep{int(row['episode']):02d}")
    if row.get("release_groups"):
        parts.append(", ".join(row["release_groups"][:3]))
    elif row.get("author"):
        parts.append(row["author"])
    return " - ".join(str(part).strip() for part in parts if str(part or "").strip()) or f"AnimeSub.info {row['subtitle_id']}"


def _headers(accept="application/json"):
    return {
        "User-Agent": os.environ.get("SZ_USER_AGENT") or USER_AGENT,
        "Accept": accept,
        "Accept-Language": "pl,en-US;q=0.7,en;q=0.3",
    }


def _wants_polish(languages):
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        if language.get("forced"):
            continue
        alpha3 = (language.get("alpha3") or "").lower()
        alpha2 = (language.get("alpha2") or "").lower()
        if alpha3 == "pol" or ALPHA2_TO_ALPHA3.get(alpha2) == "pol":
            return True
    return False


def parse_release_groups(description):
    if not description:
        return []
    match = re.search(r"\bSynchro(?:\s+do)?", str(description), re.I)
    if not match:
        return []
    rest = str(description)[match.end():].lstrip()
    if rest.startswith(":"):
        rest = rest[1:].lstrip()
    line = rest.split("\n", 1)[0].strip()
    if not line:
        return []
    groups = list(re.findall(r"\[([^\]]+)\]", line))
    cleaned = re.sub(r"\([^)]+\)", "", re.sub(r"\[([^\]]+)\]", r"\1", line))
    groups.extend(part.strip() for part in cleaned.split(",") if part.strip())
    return _dedupe([group.strip() for group in groups if group.strip()])


def _sleep(config):
    delay_ms = _int_or_zero((config or {}).get("request_delay_ms", 0))
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


def _backoff_delay(attempt):
    return min(RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1)), RETRY_BACKOFF_CAP_SECONDS)


def _retry_after_delay(error):
    try:
        header = error.headers.get("Retry-After")
    except AttributeError:
        header = None
    if not header:
        return None
    value = str(header).strip()
    if not value.isdigit():
        return None
    return min(float(value), RETRY_BACKOFF_CAP_SECONDS)


def _dedupe(values):
    seen = set()
    output = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        output.append(value)
    return output


def _int_or_none(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _positive_int(value):
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed > 0 else None


def _int_or_zero(value):
    parsed = _int_or_none(value)
    return parsed if parsed is not None and parsed >= 0 else 0


def _normalize(value):
    if value is None:
        return ""
    return _NON_ALNUM_RE.sub(" ", str(value).lower()).strip()


def _slug(value):
    return re.sub(r"\s+", "-", _normalize(value)).strip("-") or "subtitle"


def _format_from_filename(filename):
    return _subtitle_extension(filename or "") or "srt"


def _subtitle_format_from_body(body):
    normalized = _normalize_line_endings(body or b"").lstrip(b"\xef\xbb\xbf")
    sample = normalized[:4096].lstrip().lower()
    if not sample or sample.startswith(b"<!doctype") or sample.startswith(b"<html") or b"<html" in sample[:200]:
        return None
    if sample.startswith(b"webvtt"):
        return "vtt"
    if b"[v4 styles]" in sample:
        return "ssa"
    if b"[script info]" in sample or b"[events]" in sample or b"dialogue:" in sample:
        return "ass"
    if re.search(
        rb"(?m)^[ \t]*\d+[ \t]*\r?\n[ \t]*\d{2}:\d{2}:\d{2}[,.]\d{3}[ \t]+-->[ \t]+\d{2}:\d{2}:\d{2}",
        normalized,
    ):
        return "srt"
    return None


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _extension_rank(name):
    suffix = "." + (name or "").rsplit(".", 1)[-1].lower()
    return {".srt": 0, ".ass": 1, ".ssa": 2, ".vtt": 3, ".sub": 4}.get(suffix, 9)


_CONTENT_TYPES = {
    "ass": "text/x-ssa",
    "ssa": "text/x-ssa",
    "vtt": "text/vtt",
    "sub": "text/plain",
    "mpl": "text/plain",
    "txt": "text/plain",
}


def _content_payload(body, subtitle_format):
    # Leave encoding unset; the host runs chardet via Subtitle.normalize().
    fmt = subtitle_format or "srt"
    return {
        "content_b64": _base64.b64encode(body).decode("ascii"),
        "content_sha256": _hashlib.sha256(body).hexdigest(),
        "content_type": _CONTENT_TYPES.get(fmt, "application/x-subrip"),
        "format": fmt,
        "empty": False,
    }


def _is_rar_archive(body):
    return bool(body) and body.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _looks_like_html(body):
    head = (body or b"")[:1024].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html")) or b"<html" in head[:200]


def _looks_like_json_error(body):
    sample = (body or b"").lstrip()
    if not sample.startswith(b"{"):
        return False
    try:
        data = json.loads(sample.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(data, dict) and ("message" in data or "error" in data)


def _normalize_line_endings(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")
