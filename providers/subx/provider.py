"""SubX provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

logger = logging.getLogger(__name__)

PROVIDER_ID = "subx"
BASE_URL = "https://subx-api.duckdns.org"
SEARCH_PATH = "/api/subtitles/search"
USER_AGENT = "BazarrProviderHub/1.0 (+https://github.com/LavX/bazarr-provider-catalog)"
HTTP_TIMEOUT_SECONDS = 10
DOWNLOAD_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_RETRIES = 3
# Capped safely so inline retries and rate-limit pacing never hang worker RPC timeouts.
_MAX_INLINE_WAIT = 5
_MAX_PACE_WAIT = 5
_MIN_REQUEST_INTERVAL = 1.0
# Per rate limit bucket ("search", "download"): last limit, remaining, reset, and request time.
_RATE_STATE = {}
_RATE_LOCK = threading.Lock()
SUPPORTED_ALPHA3 = "spa"
SUPPORTED_ALPHA2 = "es"
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
_SEVEN_ZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
SPAIN_KEYWORDS = ("espana", "iberico", "castellano", "gallego", "castilla", "europea", "europeo")
_SXXEYY_RE = re.compile(r"\bs0*(?P<season>\d{1,2})[\s._-]{0,4}e0*(?P<episode>\d{1,3})(?!\d)", re.I)
_NXNN_RE = re.compile(r"(?<!\d)(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})(?!\d)", re.I)
_FORZADO_RE = re.compile(r"\bforzados?\b", re.I)
_YEAR_PAREN_RE = re.compile(r"\(\d{4}\)")
_AKA_RE = re.compile(r"\baka\b", re.I)
_MOVIE_DASH_RE = re.compile(r"\s{1,8}-\s{1,8}")
_EPISODE_MARKER_RE = re.compile(r"(?<=\s)S\d{1,2}(?:\s{0,4}E\d|\b)", re.I)


class RateLimited(RuntimeError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def _header_ci(headers, name):
    if not headers:
        return ""
    if hasattr(headers, "get"):
        direct = headers.get(name)
        if direct is not None:
            return str(direct).strip()
    lower = name.lower()
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == lower and value is not None:
                return str(value).strip()
    return ""


def _retry_after_seconds(headers):
    """Read the Retry-After header as a non-negative integer number of seconds, or None."""
    value = _header_ci(headers, "Retry-After")
    return int(value) if value.isdigit() else None


def _retry_after_text(retry_after):
    return str(retry_after) if retry_after is not None else "not sent"


def _record_rate_limit(headers, bucket):
    """Store X-RateLimit-* headers of a response in its rate limit bucket."""
    try:
        limit = int(_header_ci(headers, "X-RateLimit-Limit"))
        remaining = int(_header_ci(headers, "X-RateLimit-Remaining"))
        reset = int(_header_ci(headers, "X-RateLimit-Reset"))
    except ValueError:
        return
    with _RATE_LOCK:
        _RATE_STATE.setdefault(bucket, {}).update(limit=limit, remaining=remaining, reset=reset)


def _pace_before_request(bucket):
    """Pause briefly before a SubX request so its rate limit bucket is not exhausted."""
    now = time.time()
    with _RATE_LOCK:
        state = dict(_RATE_STATE.get(bucket, {}))

    limit = state.get("limit")
    remaining = state.get("remaining")
    reset = state.get("reset")
    last_request = state.get("last_request", 0.0)

    wait = max(0.0, _MIN_REQUEST_INTERVAL - (now - last_request))
    if limit and remaining is not None and reset is not None and remaining < max(1, limit * 0.2):
        window_wait = min(max(0.0, reset - now), _MAX_PACE_WAIT)
        if window_wait > wait:
            logger.debug(
                "SubX %s rate limit almost used (%d/%d left), pausing %.0fs",
                bucket,
                remaining,
                limit,
                window_wait,
            )
            wait = window_wait
    if wait > 0:
        time.sleep(wait)

    with _RATE_LOCK:
        _RATE_STATE.setdefault(bucket, {})["last_request"] = time.time()


def _norm_title(text):
    """Lowercase text, drop accents and punctuation, and collapse spaces."""
    normalized = unicodedata.normalize("NFKD", str(text or ""))
    normalized = "".join(char for char in normalized if not unicodedata.combining(char)).lower()
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _title_search_item_ok(item, video, video_type, wanted_titles):
    """Verify a fuzzy title-search item matches one of the video's titles."""
    raw = str((item or {}).get("title") or "")
    if _FORZADO_RE.search(raw):
        return False

    wanted = {_norm_title(title) for title in wanted_titles or ()}
    wanted.discard("")
    if not wanted:
        return False

    if video_type == "movie":
        video_year = _int_or_none((video or {}).get("year"))
        item_year = _int_or_none((item or {}).get("year"))
        if video_year and item_year and item_year != video_year:
            return False
        base = _MOVIE_DASH_RE.split(raw, maxsplit=1)[0]
        # Check complete year-stripped titles before splitting on "aka" so titles like "AKA (2023)" match.
        names = {
            _norm_title(_YEAR_PAREN_RE.sub(" ", raw)),
            _norm_title(_YEAR_PAREN_RE.sub(" ", base)),
        }
        names.update(
            _norm_title(_YEAR_PAREN_RE.sub(" ", part))
            for part in _AKA_RE.split(base)
        )
        names.discard("")
        return bool(wanted & names)

    match = _EPISODE_MARKER_RE.search(raw)
    prefix = raw[: match.start()] if match and raw[: match.start()].strip() else raw
    name = _norm_title(_YEAR_PAREN_RE.sub(" ", prefix))
    return name in wanted


def auth_headers(api_key):
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": USER_AGENT,
    }


def _require_api_key(config):
    api_key = str((config or {}).get("api_key") or "").strip()
    if not api_key:
        raise ValueError("SubX api_key is required")
    return api_key


def _alpha3_for_language(language):
    if isinstance(language, dict):
        return language.get("alpha3") or _alpha3_from_alpha2(language.get("alpha2"))
    return str(language) if language else None


def _alpha3_from_alpha2(alpha2):
    return SUPPORTED_ALPHA3 if alpha2 == SUPPORTED_ALPHA2 else None


def _requested_spanish_languages(languages):
    requested = []
    for language in languages or []:
        if _alpha3_for_language(language) != SUPPORTED_ALPHA3:
            continue
        raw_country = (
            language.get("country_alpha2")
            if isinstance(language, dict)
            else None
        )
        country = str(raw_country).strip().upper() if raw_country else None
        requested.append(country)
    return requested


def language_payload_from_description(description):
    country = "ES" if _is_spain_spanish(description) else "MX"
    return {
        "alpha3": SUPPORTED_ALPHA3,
        "alpha2": SUPPORTED_ALPHA2,
        "country_alpha2": country,
        "hi": False,
        "forced": False,
    }


def _is_spain_spanish(description):
    normalized = _ascii_lower(description)
    return any(keyword in normalized for keyword in SPAIN_KEYWORDS)


def _ascii_lower(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    return text.encode("ascii", "ignore").decode("ascii").lower()


def _language_matches_request(language_payload, requested_countries):
    country = (language_payload.get("country_alpha2") or "").upper() or None
    return any(requested is None or requested == country for requested in requested_countries)


def _series_sanitizer(title):
    title = title or ""
    title = re.sub(r"[._]+", " ", str(title))
    return re.sub(r"\s+", " ", title).strip()


def _coerce_titles(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _collect_titles(video, episode=False, max_alts=3):
    video = video or {}
    titles = _coerce_titles(video.get("series") if episode else video.get("title"))
    titles.extend(_coerce_titles(video.get("alternative_series") if episode else video.get("alternative_titles")))
    seen = set()
    result = []
    for title in titles:
        if title in seen:
            continue
        seen.add(title)
        result.append(title)
        if len(result) >= max_alts:
            break
    return result


def build_episode_queries(video):
    video = video or {}
    season = _int_or_none(video.get("season"))
    episode = _int_or_none(video.get("episode"))
    if season is None or episode is None:
        return []
    queries = []
    seen = set()
    for title in _collect_titles(video, episode=True, max_alts=3):
        series = _series_sanitizer(title)
        if not series or series in seen:
            continue
        seen.add(series)
        queries.extend(
            [
                (f"{series} S{season:02d}E{episode:02d}", season, episode),
                (f"{series} S{season:02d}", season, None),
                (series, season, None),
            ]
        )
    return queries


def _movie_queries(video):
    return [(title, None, None) for title in _collect_titles(video, episode=False, max_alts=3)]


def _query_params(video, query, video_type, season=None, episode=None, use_imdb=True):
    video = video or {}
    params = {
        "limit": 200,
        "video_type": video_type,
    }
    imdb_id = video.get("imdb_id")
    if use_imdb and imdb_id:
        params["imdb_id"] = imdb_id
    elif query:
        params["title"] = query
    else:
        return None
    # Narrow episode searches server-side (API accepts season and episode only with video_type=episode).
    if video_type == "episode":
        season_int = _int_or_none(season)
        episode_int = _int_or_none(episode)
        if season_int is not None and season_int >= 1:
            params["season"] = season_int
        if episode_int is not None and episode_int >= 1:
            params["episode"] = episode_int
    year = _int_or_none(video.get("year"))
    if year:
        params["year"] = year
    return params


class SubXProvider:
    def search(self, video, languages, config):
        config = dict(config or {})
        _require_api_key(config)
        requested_countries = _requested_spanish_languages(languages)
        if not requested_countries:
            return []
        video = video or {}
        kind = video.get("kind")
        if kind == "episode":
            is_episode = True
            video_type = "episode"
            video_season = _int_or_none(video.get("season"))
            video_episode = _int_or_none(video.get("episode"))
            if video_season is None or video_episode is None:
                return []
        elif kind == "movie":
            is_episode = False
            video_type = "movie"
            video_season = None
            video_episode = None
        else:
            return []

        raw_titles = _collect_titles(video, episode=is_episode, max_alts=3)
        titles = []
        seen_titles = set()
        for raw_title in raw_titles:
            cleaned = _series_sanitizer(raw_title) if is_episode else raw_title
            if cleaned and cleaned not in seen_titles:
                seen_titles.add(cleaned)
                titles.append(cleaned)
        if not titles:
            return []

        def steps(title):
            if not is_episode:
                return [(title, None, None)]
            return [
                (f"{title} S{video_season:02d}E{video_episode:02d}", video_season, video_episode),
                (f"{title} S{video_season:02d}", video_season, None),
                (title, video_season, None),
            ]

        seen_params = set()

        def cascade(title, use_imdb, validate_titles):
            for query, season, episode in steps(title):
                params = _query_params(
                    video,
                    query,
                    video_type,
                    season=season,
                    episode=episode,
                    use_imdb=use_imdb,
                )
                if not params:
                    continue
                key = tuple(sorted(params.items()))
                if key in seen_params:
                    continue
                seen_params.add(key)
                data = self._request_json(SEARCH_PATH, params, config)
                raw_items = data.get("items") if isinstance(data, dict) else []
                items = raw_items if isinstance(raw_items, list) else []
                results = self._results_from_items(
                    video,
                    items,
                    requested_countries,
                    season=season,
                    episode=episode,
                    validate_titles=(validate_titles and not use_imdb),
                    video_type=video_type,
                )
                if results:
                    return sorted(results, key=lambda item: item["score"], reverse=True)
            return []

        # IMDb ID search does not depend on the title, so it runs once.
        if video.get("imdb_id"):
            found = cascade(titles[0], use_imdb=True, validate_titles=False)
            if found:
                return found

        # Title search is validated whenever the video has an IMDb ID to identify it
        # (Bazarr sets series_imdb_id on episodes, so episode title searches validate too).
        validate_titles = bool(video.get("imdb_id") or (is_episode and video.get("series_imdb_id")))
        for index, title in enumerate(titles):
            if index > 0:
                _sleep(config)
            found = cascade(title, use_imdb=False, validate_titles=validate_titles)
            if found:
                return found
        return []

    def _results_from_items(
        self,
        video,
        items,
        requested_countries,
        season=None,
        episode=None,
        validate_titles=False,
        video_type=None,
    ):
        exact = []
        season_packs = []
        resolved_type = video_type or ("episode" if (video or {}).get("kind") == "episode" else "movie")
        wanted_titles = (
            _collect_titles(video, episode=(resolved_type == "episode"), max_alts=10)
            if validate_titles
            else []
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            if validate_titles and not _title_search_item_ok(item, video, resolved_type, wanted_titles):
                continue
            item_season = _int_or_none(item.get("season"))
            item_episode = _int_or_none(item.get("episode"))
            if season is not None and item_season != season:
                continue
            if episode is not None:
                if item_episode == episode:
                    target = exact
                elif item_episode is None and item_season == season:
                    target = season_packs
                else:
                    continue
            else:
                target = exact
            is_pack = target is season_packs or (resolved_type == "episode" and item_episode is None)
            result = self._result(video, item, requested_countries, season_pack=is_pack)
            if result is not None:
                target.append(result)
        return exact or season_packs

    def _result(self, video, item, requested_countries, season_pack=False):
        item = dict(item or {})
        subtitle_id = item.get("id")
        if not subtitle_id:
            return None
        language = language_payload_from_description(item.get("description") or "")
        if not _language_matches_request(language, requested_countries):
            return None
        matches = derive_matches(video, item, season_pack=season_pack)
        score = compute_score(matches)
        release_info = _release_info(item)
        filename = f"subx.{subtitle_id}.{SUPPORTED_ALPHA2}.zip"
        download_url = item.get("download_url") or f"{BASE_URL}/api/subtitles/{urllib.parse.quote(str(subtitle_id), safe='')}/download"
        page_link = item.get("page_url") or f"{BASE_URL}/api/subtitles/{urllib.parse.quote(str(subtitle_id), safe='')}"
        item_season = _int_or_none(item.get("season"))
        item_episode = _int_or_none(item.get("episode"))
        payload_season = (
            item_season
            if item_season is not None
            else (_int_or_none(video.get("season")) if video.get("kind") == "episode" else None)
        )
        payload_episode = (
            item_episode
            if item_episode is not None
            else (_int_or_none(video.get("episode")) if season_pack else None)
        )
        return {
            "provider": PROVIDER_ID,
            "id": f"subx-{subtitle_id}-{language['country_alpha2']}",
            "language": language,
            "release_info": release_info,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": page_link,
            "display": {
                "source": "subx",
                "title": item.get("title"),
                "release": release_info,
                "uploader": item.get("uploader_name"),
                "downloads": item.get("downloads"),
                "variant": "Spain" if language.get("country_alpha2") == "ES" else "Latin America",
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "subtitle_id": subtitle_id,
                "download_url": download_url,
                "filename": filename,
                "language": language,
                "season": payload_season,
                "episode": payload_episode,
                "season_pack": bool(season_pack),
                "release_info": release_info,
            },
        }

    def download(self, provider_payload, language, config):
        del language
        payload = provider_payload or {}
        subtitle_id = payload.get("subtitle_id")
        download_url = payload.get("download_url")
        if not download_url and subtitle_id:
            download_url = f"{BASE_URL}/api/subtitles/{urllib.parse.quote(str(subtitle_id), safe='')}/download"
        if not download_url:
            raise ValueError("subx download requires download_url or subtitle_id")
        download_url = _require_subx_url(_absolute_url(download_url))
        body = self._request_bytes(download_url, dict(config or {}))
        filename = payload.get("filename") or urllib.parse.urlparse(download_url).path.rsplit("/", 1)[-1]
        return build_download_payload(body, filename, payload)

    def _request_json(self, path, params, config):
        api_key = _require_api_key(config)
        for attempt in range(MAX_RETRIES):
            try:
                return self._http_get_json(path, params, api_key, timeout=HTTP_TIMEOUT_SECONDS)
            except RateLimited as error:
                retry_after = error.retry_after
                if attempt < MAX_RETRIES - 1 and (retry_after is None or retry_after <= _MAX_INLINE_WAIT):
                    wait_time = retry_after if retry_after is not None else min(2 ** attempt, _MAX_INLINE_WAIT)
                    logger.debug("SubX rate limit hit, waiting %ds before retry %d/%d", wait_time, attempt + 1, MAX_RETRIES)
                    time.sleep(max(0, wait_time))
                    continue
                message = f"SubX rate limit exceeded (Retry-After: {_retry_after_text(retry_after)})"
                logger.warning("%s", message)
                raise RateLimited(message, retry_after=retry_after) from error
            except RuntimeError:
                if attempt == MAX_RETRIES - 1:
                    break
                time.sleep(min(2 ** attempt, _MAX_INLINE_WAIT))
        return {"items": [], "total": 0}

    def _request_bytes(self, url, config):
        api_key = _require_api_key(config)
        last_error = None
        for attempt in range(2):
            try:
                return self._http_get_bytes(url, api_key, timeout=DOWNLOAD_TIMEOUT_SECONDS)
            except RateLimited as error:
                retry_after = error.retry_after
                message = f"SubX download rate limited (HTTP 429, Retry-After: {_retry_after_text(retry_after)})"
                if attempt == 0 and retry_after is not None and retry_after <= _MAX_INLINE_WAIT:
                    logger.debug("%s, waiting %ds then retrying", message, retry_after)
                    time.sleep(max(0, retry_after))
                    continue
                logger.warning("%s", message)
                raise RateLimited(message, retry_after=retry_after) from error
            except RuntimeError as error:
                last_error = error
                if attempt == 1:
                    break
                time.sleep(1)
        if last_error:
            raise last_error
        raise RuntimeError("SubX download failed")

    def _http_get_json(self, path, params, api_key, timeout=HTTP_TIMEOUT_SECONDS):
        url = _url_with_params(_absolute_url(path), params)
        body = self._http_request(url, api_key, timeout=timeout, empty_on_not_found=True, bucket="search")
        try:
            return json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("SubX API returned invalid JSON") from exc

    def _http_get_bytes(self, path, api_key, timeout=DOWNLOAD_TIMEOUT_SECONDS):
        return self._http_request(_absolute_url(path), api_key, timeout=timeout, empty_on_not_found=False, bucket="download")

    def _http_request(self, url, api_key, timeout=HTTP_TIMEOUT_SECONDS, empty_on_not_found=False, bucket="search"):
        url = _require_subx_url(url)
        headers = auth_headers(api_key) if _is_subx_auth_url(url) else {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        request = urllib.request.Request(url, headers=headers)
        opener = urllib.request.build_opener(_SubXRedirectHandler())
        _pace_before_request(bucket)
        try:
            with opener.open(request, timeout=timeout) as response:
                _record_rate_limit(getattr(response, "headers", None), bucket)
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("SubX response exceeded size limit")
            return data
        except urllib.error.HTTPError as exc:
            resp_headers = exc.headers
            try:
                body = exc.read(MAX_ERROR_BYTES)
            finally:
                exc.close()
            _record_rate_limit(resp_headers, bucket)
            if exc.code in (400, 404) and empty_on_not_found:
                return b'{"items":[],"total":0}'
            if exc.code == 401:
                raise ValueError("SubX api_key is missing or invalid") from exc
            if exc.code == 429:
                retry_after = _retry_after_seconds(resp_headers)
                raise RateLimited(_error_message(body) or "SubX rate limit exceeded", retry_after=retry_after) from exc
            if exc.code >= 500:
                raise RuntimeError(f"SubX server error {exc.code}") from exc
            raise RuntimeError(f"SubX request failed with status {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"SubX request failed: {exc.reason}") from exc


def _subx_url_parts(url):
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
        or host != "subx-api.duckdns.org"
    ):
        return None
    return parts


def _require_subx_url(url):
    if _subx_url_parts(url) is None:
        raise ValueError("SubX URL must use https://subx-api.duckdns.org")
    return str(url)


def _is_subx_auth_url(url):
    return _subx_url_parts(url) is not None


class _SubXRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only on subx-api.duckdns.org and strip auth across hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _require_subx_url(resolved)
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None:
            orig_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
            dest_host = (urllib.parse.urlsplit(resolved).hostname or "").lower()
            if orig_host != dest_host or not _is_subx_auth_url(resolved):
                for header_name in list(redirected.headers):
                    if header_name.lower() == "authorization":
                        redirected.remove_header(header_name)
        return redirected


def derive_matches(video, item, season_pack=False):
    video = video or {}
    matches = []

    def add(match):
        if match not in matches:
            matches.append(match)

    if video.get("kind") == "episode":
        if video.get("series"):
            add("series")
            add("title")
        if _int_or_none(video.get("year")):
            add("year")
        video_imdb = video.get("imdb_id") or video.get("series_imdb_id")
        if video_imdb and item.get("imdb_id") == video_imdb:
            add("imdb_id")
        if _int_or_none(item.get("season")) == _int_or_none(video.get("season")):
            add("season")
        if season_pack or _int_or_none(item.get("episode")) == _int_or_none(video.get("episode")):
            add("episode")
        return matches

    if video.get("title"):
        add("title")
    if _int_or_none(video.get("year")) and _int_or_none(item.get("year") or video.get("year")) == _int_or_none(video.get("year")):
        add("year")
    if video.get("imdb_id") and item.get("imdb_id") == video.get("imdb_id"):
        add("imdb_id")
    return matches


def compute_score(matches):
    weights = {
        "title": 25,
        "series": 20,
        "year": 10,
        "imdb_id": 35,
        "season": 15,
        "episode": 20,
    }
    return min(100, sum(weights.get(match, 0) for match in matches))


def _release_info(item):
    title = str(item.get("title") or "").strip()
    description = str(item.get("description") or "").strip()
    if title and description:
        return f"{title} | {description}"
    return title or description or str(item.get("id") or "")


def _absolute_url(path):
    raw = str(path or "").strip()
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme:
        return _require_subx_url(raw)
    return _require_subx_url(urllib.parse.urljoin(BASE_URL, raw))


def _url_with_params(url, params):
    if not params:
        return url
    separator = "&" if urllib.parse.urlparse(url).query else "?"
    return f"{url}{separator}{urllib.parse.urlencode(params)}"


def _error_message(body):
    try:
        data = json.loads((body or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("detail") or data.get("message") or data.get("error")


def _sleep(config):
    delay = _int_or_none((config or {}).get("request_delay_ms")) or 0
    if delay > 0:
        time.sleep(min(delay, 5000) / 1000.0)


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _looks_like_html_or_json(body):
    head = (body or b"").lstrip()
    lower = head[:4096].lower()
    if lower.startswith((b"<!doctype html", b"<html")) or b"<html" in lower or b"<body" in lower:
        return True
    if head.startswith((b"{", b"[")):
        try:
            parsed = json.loads(head.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return isinstance(parsed, (dict, list))
    return False


def build_download_payload(body, filename="", payload=None):
    payload = payload or {}
    if not body:
        raise ValueError("subx downloaded empty subtitle")
    if _is_rar_archive(body) or body.startswith(_SEVEN_ZIP_MAGIC) or zipfile.is_zipfile(io.BytesIO(body)):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes
        # back to the host. SubX serves season packs (multiple episodes in one
        # zip), so when we can cheaply list a zip and find the unique member for
        # the requested season+episode, pin it; the host then reads that exact
        # member instead of guessing by episode. RAR/7z are not stdlib-listable,
        # and an ambiguous/missing match defers to host-side episode selection.
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_zip_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            episode = _int_or_none(payload.get("episode"))
            archive["episode"] = episode if episode is not None and episode >= 0 else None
        return archive
    if _looks_like_html_or_json(body):
        raise ValueError("subx download returned an error payload instead of a subtitle")
    return _content_payload(body, _format_from_filename(filename))


def _select_zip_member(body, payload):
    # List the zip (no extraction or decoding) and pin the member for the
    # requested season+episode. The host does an exact namelist match that
    # hard-fails on mismatch, so only return a name on a confident unique match;
    # otherwise return None so the caller defers to host episode selection.
    payload = payload or {}
    if not zipfile.is_zipfile(io.BytesIO(body)):
        return None
    season = _int_or_none(payload.get("season"))
    episode = _int_or_none(payload.get("episode"))
    # Require both season and episode: SubX season packs reuse episode numbers
    # across seasons, so episode alone is not a confident pin. Movies and
    # season-unaware payloads defer to host-side selection.
    if season is None or episode is None or season < 0 or episode < 0:
        return None
    allow_forced = bool((payload.get("language") or {}).get("forced"))
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = []
        for name in archive.namelist():
            norm_path = name.replace("\\", "/")
            parts = [part for part in norm_path.split("/") if part]
            base = parts[-1] if parts else ""
            if (
                norm_path.endswith("/")
                or not _subtitle_extension(name)
                or "__MACOSX" in parts
                or base.startswith(".")
            ):
                continue
            stem_tokens = re.split(r"[\W_]+", os.path.splitext(_normalize_member(base))[0])
            if not allow_forced and ("forced" in stem_tokens or any(p.lower() == "forced" for p in parts[:-1])):
                continue
            names.append(name)
    if not names:
        return None
    matches = [name for name in names if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    return None


def _member_has_episode(name, season, episode):
    # Match the episode as a delimited token in the member's basename, tolerating
    # a separator between the season and episode parts. When the season is known,
    # require it too (season packs reuse episode numbers across seasons); only
    # fall back to bare episode markers when the season is unknown.
    text = _normalize_member(os.path.basename(name))
    for regex in (_SXXEYY_RE, _NXNN_RE):
        for match in regex.finditer(text):
            if _int_or_none(match.group("episode")) != episode:
                continue
            if season is not None and _int_or_none(match.group("season")) != season:
                continue
            return True
    # Whole-token "{season}{episode:02d}" form, e.g. "101" for S01E01. Require a
    # non-alphanumeric boundary (not just non-digit) so "720" (S07E20) cannot
    # match "720p" and "264" cannot match "x264".
    if season is not None and re.search(rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])", text):
        return True
    if season is None and re.search(rf"\be0*{episode}(?!\d)", text):
        return True
    return False


def _normalize_member(name):
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return text.lower()


def _is_rar_archive(body):
    return (body or b"").startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"))


def _subtitle_extension(name):
    lower = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower.endswith(extension):
            return extension.lstrip(".")
    return None


def _format_from_filename(filename):
    extension = _subtitle_extension(filename)
    return extension or "srt"


def _content_payload(body, fmt):
    if not body:
        raise ValueError("subx downloaded empty subtitle")
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": False,
    }


def _content_type(fmt):
    if fmt in {"ass", "ssa"}:
        return "text/x-ssa"
    if fmt == "vtt":
        return "text/vtt"
    if fmt == "sub":
        return "text/plain"
    return "application/x-subrip"
