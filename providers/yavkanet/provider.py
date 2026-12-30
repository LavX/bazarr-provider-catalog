"""Yavka.net provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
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
from http.cookiejar import Cookie, CookieJar
from http.cookies import SimpleCookie

try:
    import cloudscraper
except ImportError:  # pragma: no cover, dependency is declared in manifest
    cloudscraper = None

import ua_generator
from ua_generator.options import Options


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "yavkanet"
BASE_URL = "https://yavka.net"
HOME_URL = f"{BASE_URL}/"
HTTP_TIMEOUT_SECONDS = 15
# Transport-level retry: a single transient network blip (connection reset, DNS
# hiccup, read timeout, a 5xx/429 from the edge) should not abort the whole
# search/download. Mirrors upstream subliminal's RetryingSession/ProviderRetryMixin
# (~3 tries with exponential backoff). Only raw transport failures are retried;
# Cloudflare/Anubis handling and 4xx errors are left untouched.
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8.0
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 10000
MAX_FLARESOLVERR_TIMEOUT_MS = 30000
FLARESOLVERR_HTTP_TIMEOUT_BUFFER_SECONDS = 5
MAX_FLARESOLVERR_HTTP_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_FLARESOLVERR_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 5
_DEFAULT_URLOPEN = urllib.request.urlopen
SUPPORTED_LANGUAGES = {
    "bul": "bg",
    "eng": "en",
    "rus": "ru",
    "spa": "es",
    "ita": "it",
}
ALPHA2_TO_ALPHA3 = {value: key for key, value in SUPPORTED_LANGUAGES.items()}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
CLOUDFLARE_STATUS_CODES = {403, 429, 503}
CLOUDFLARE_BODY_MARKERS = (
    "just a moment",
    "challenge-platform",
    "_cf_chl_opt",
    "cf_chl",
    "cf-chl",
    "turnstile",
)

_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_WS_RE = re.compile(r"\s+")
_TR_OPEN_RE = re.compile(r"<tr\b[^<>]*>", re.I)
_TR_CLOSE_RE = re.compile(r"</tr>", re.I | re.ASCII)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_A_RE = re.compile(r"<a\b(?P<attrs>[^>]*)>(?P<body>.*?)</a>", re.I | re.S)
_IMDB_ITEM_RE = re.compile(
    r"<a\b(?P<attrs>[^>]*\bclass\s*=\s*['\"][^'\"]*\bimdb-subtitle-item\b[^'\"]*['\"][^>]*)>(?P<body>.*?)</a>",
    re.I | re.S,
)
_STRONG_RE = re.compile(r"<strong\b[^>]*>(?P<text>.*?)</strong>", re.I | re.S)
_FW_SPAN_RE = re.compile(
    r"<span\b(?P<attrs>[^>]*\bclass\s*=\s*['\"][^'\"]*\bfw-semibold\b[^'\"]*['\"][^>]*)>(?P<text>.*?)</span>",
    re.I | re.S,
)
_SPAN_RE = re.compile(r"<span\b(?P<attrs>[^>]*)>(?P<text>.*?)</span>", re.I | re.S)
_FORM_RE = re.compile(r"<form\b(?P<attrs>[^>]*)>(?P<body>.*?)</form>", re.I | re.S)
_INPUT_RE = re.compile(r"<input\b(?P<attrs>[^>]*)>", re.I | re.S)
_ATTR_RE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^'\"\s>]+))")
_YEAR_RE = re.compile(r"\((?P<year>\d{4})\)")
_FPS_RE = re.compile(r"^\d+(?:\.\d+)?$")
_SXXEXX_RE = re.compile(r"\bs(?P<season>\d{1,2})\s*[._ -]?e(?P<episode>\d{1,3})\b", re.I)
_SEASON_RE = re.compile(r"\b(?:season|sezon|s)\s*0*(?P<season>\d{1,2})\b", re.I)
_EPISODE_RE = re.compile(r"\b(?:episode|ep|e)\s*0*(?P<episode>\d{1,3})\b", re.I)
_META_REFRESH_RE = re.compile(
    r"""<meta\s+http-equiv=["']refresh["']\s+content=["'](?P<delay>\d+);\s*url=(?P<url>[^"']+)["']""",
    re.I,
)
_ANUBIS_CHALLENGE_OPEN_RE = re.compile(
    r"""<script\s+id=["']anubis_challenge["'][^<>]*>""",
    re.I,
)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.I | re.ASCII)


class CloudflareBlockedError(RuntimeError):
    """Raised when yavka.net presents an unresolved Cloudflare challenge."""


class _MissingCloudscraper:
    def create_scraper(self, *args, **kwargs):
        raise CloudflareBlockedError("yavkanet ai-cloudscraper dependency is not installed")


if cloudscraper is None:  # pragma: no cover, dependency is declared in provider.json
    cloudscraper = _MissingCloudscraper()


def _close_replaced_adapters(session):
    """Close an unmounted adapter once its replacement was mounted successfully."""
    mount = getattr(session, "mount", None)
    adapters = getattr(session, "adapters", None)
    if not callable(mount) or not isinstance(adapters, dict):
        return session
    if getattr(session, "_bazarr_adapter_cleanup", False) is True:
        return session

    def mount_and_close(prefix, adapter):
        previous = session.adapters.get(prefix)
        result = mount(prefix, adapter)
        if previous is not None and previous is not adapter:
            if not any(previous is mounted for mounted in session.adapters.values()):
                previous.close()
        return result

    session.mount = mount_and_close
    session._bazarr_adapter_cleanup = True
    return session


def _create_cloudscraper_session(user_agent=USER_AGENT):
    kwargs = {
        "browser": {"custom": user_agent},
        "interpreter": "native",
        "enable_cookie_persistence": False,
        "debug": False,
    }
    try:
        return _close_replaced_adapters(cloudscraper.create_scraper(**kwargs))
    except TypeError as exc:
        if "enable_cookie_persistence" not in str(exc):
            raise
        kwargs.pop("enable_cookie_persistence")
        return _close_replaced_adapters(cloudscraper.create_scraper(**kwargs))


def _first_anchor_with_class(html_text, tokens):
    source = html_text or ""
    for match in _ANCHOR_OPEN_RE.finditer(source):
        attrs = _attrs(match.group("attrs"))
        cls = (attrs.get("class") or "").lower()
        if not any(token in cls for token in tokens):
            continue
        close_match = _ANCHOR_CLOSE_RE.search(source, match.end())
        if not close_match:
            return None
        return attrs, source[match.end():close_match.start()]
    return None


def _iter_table_rows(html_text):
    pos = 0
    while True:
        opened = _TR_OPEN_RE.search(html_text, pos)
        if not opened:
            return
        closed = _TR_CLOSE_RE.search(html_text, opened.end())
        if not closed:
            return
        yield html_text[opened.end():closed.start()]
        pos = closed.end()


def parse_imdb_results(body):
    text = _decode(body)
    rows = []
    seen = set()
    for row_html in _iter_table_rows(text):
        anchor = _first_anchor_with_class(row_html, ("balon", "selector"))
        if not anchor:
            continue
        attrs, raw_title = anchor
        href = attrs.get("href") or ""
        if not href:
            continue
        page_url = _absolute_url(href).rstrip("/") + "/"
        if not _is_site_url(page_url) or page_url in seen:
            continue
        seen.add(page_url)
        title = _strip_tags(raw_title)
        notes = _strip_tags(html.unescape(attrs.get("content") or ""))
        release = notes or title
        rows.append(
            {
                "page_url": page_url,
                "title": title,
                "release": release,
                "notes": notes,
                "year": _year_from_row(row_html),
                "fps": _fps_from_row(row_html),
                "uploader": _uploader_from_row(row_html),
                "language": _language_from_row(attrs, href),
            }
        )
    for item_match in _IMDB_ITEM_RE.finditer(text):
        attrs = _attrs(item_match.group("attrs"))
        href = attrs.get("href") or ""
        if not href:
            continue
        page_url = _absolute_url(href).rstrip("/") + "/"
        if not _is_site_url(page_url) or page_url in seen:
            continue
        seen.add(page_url)
        row_html = item_match.group("body")
        strong = _STRONG_RE.search(row_html)
        title = _strip_tags(strong.group("text")) if strong else _strip_tags(row_html)
        release = _strip_tags(row_html)
        rows.append(
            {
                "page_url": page_url,
                "title": title,
                "release": release,
                "notes": release,
                "year": _year_from_row(row_html),
                "fps": _fps_from_row(row_html),
                "uploader": _current_uploader_from_row(row_html),
                "language": _language_from_row(attrs, href),
            }
        )
    return rows[-50:]


def parse_download_form(body, page_url=None):
    text = _decode(body)
    direct_url = _direct_download_url(text)
    if direct_url:
        return {"method": "GET", "action_url": direct_url, "data": {}}
    for match in _FORM_RE.finditer(text):
        attrs = _attrs(match.group("attrs"))
        action = attrs.get("action") or ""
        if _is_search_form(action, match.group("body")):
            continue
        method = (attrs.get("method") or "GET").upper()
        action_url = _absolute_url(action or page_url or HOME_URL).rstrip("/") + "/"
        data = {}
        for input_match in _INPUT_RE.finditer(match.group("body")):
            input_attrs = _attrs(input_match.group("attrs"))
            name = input_attrs.get("name")
            if name:
                data[name] = input_attrs.get("value", "")
        if not data:
            continue
        return {"method": method, "action_url": action_url, "data": data}
    raise ValueError("yavkanet detail page did not expose a download form")


def derive_matches(video, row):
    video = video or {}
    row = row or {}
    text = " ".join(_coerce_text(row.get(key)) for key in ("title", "release", "notes"))
    matches = []
    kind = video.get("kind")
    if kind == "movie":
        if _title_in_text(video.get("title"), text):
            matches.append("title")
        if _same_int(video.get("year"), row.get("year")):
            matches.append("year")
    elif kind == "episode":
        if _title_in_text(video.get("series"), text):
            matches.append("series")
        if _season_matches(video.get("season"), text):
            matches.append("season")
        if _episode_matches(video.get("episode"), text):
            matches.append("episode")
    if _release_group_matches(video.get("release_group"), text):
        matches.append("release_group")
    if _token_in_text(video.get("resolution"), text):
        matches.append("resolution")
    if _source_matches(video.get("source"), text):
        matches.append("source")
    return matches


def is_cloudflare_challenge(status_code, headers, body):
    normalized_headers = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    if normalized_headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 0
    if status not in CLOUDFLARE_STATUS_CODES:
        return False
    body_text = (body or b"").decode("utf-8", errors="ignore").lower()
    return any(marker in body_text for marker in CLOUDFLARE_BODY_MARKERS)


def http_get(url, timeout=HTTP_TIMEOUT_SECONDS, config=None, state=None, referer=None):
    return _http_request("GET", url, timeout=timeout, config=config, state=state, referer=referer)


def http_post(url, data=None, timeout=30, config=None, state=None, referer=None):
    return _http_request("POST", url, data=data or {}, timeout=timeout, config=config, state=state, referer=referer)


def extract_download(body, payload=None):
    payload = payload or {}
    filename = payload.get("filename") or ""
    # Reject broken responses up front: a 200 with an empty stream or an HTML/error
    # page would otherwise look like a successful download.
    if not body:
        raise ValueError("yavkanet download returned an empty body")
    if _looks_like_html(body):
        raise ValueError("yavkanet download returned HTML instead of a subtitle archive")
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back to
        # the host. A pack can hold several members for the same episode (different
        # release group / resolution / source); the host's episode-only pick cannot tell
        # them apart, so when we can list a zip we pin the member matching the fields the
        # result was scored on. Otherwise (rar, single member, or no clear winner) let the
        # host pick the member by episode.
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_zip_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            archive["episode"] = payload.get("episode")
        return archive
    # Direct, non-archive subtitle body.
    return _content_payload(body, _format_from_filename(filename))


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _member_is_forced(name):
    stem = os.path.splitext((name or "").replace("\\", "/").rsplit("/", 1)[-1])[0]
    return "forced" in _normalize(stem).split()


def _select_zip_member(body, payload):
    # Pin the zip member matching the scored release group / resolution / source. Listing
    # only, no extraction or decoding: the host reads the named member and runs chardet.
    # Returns None for rar/7z (not stdlib-listable), a single member (nothing to
    # disambiguate), or when no field breaks the tie, so the caller falls back to
    # host-side episode selection.
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body)):
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and _subtitle_extension(name)
            and not name.rsplit("/", 1)[-1].startswith(".")
        ]
    normal = [name for name in members if not _member_is_forced(name)]
    if members and not normal:
        raise ValueError("yavkanet archive contains only forced subtitles")
    had_forced = len(normal) < len(members)
    if not normal:
        return None
    # Narrow to the requested episode before pinning so forced-filtered archives
    # never pin a subtitle belonging to a different episode.
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    pool = normal
    if season is not None and episode is not None:
        episode_pool = [name for name in normal if _member_has_episode(name, season, episode)]
        if episode_pool:
            pool = episode_pool
        elif had_forced and any(_member_has_any_episode(name) for name in members):
            raise ValueError("yavkanet archive contains no non-forced subtitle for requested episode")
        elif not had_forced:
            # Episode requested but absent from every member: pinning a member from another
            # episode would hard-fail the host download, so defer to host episode selection.
            return None
    if len(pool) < 2:
        return pool[0] if had_forced else None
    # Break the tie with the same fields the result was scored on. Pin only a unique winner.
    video = payload.get("video") or {}
    best, best_score, tied = None, 0, False
    for name in pool:
        score = _member_match_score(name, video)
        if score > best_score:
            best, best_score, tied = name, score, False
        elif score == best_score and best is not None:
            tied = True
    if best is None or best_score == 0 or tied:
        return pool[0] if had_forced else None
    return best


def _member_has_any_episode(name):
    text = (name or "").lower()
    return bool(
        re.search(r"s\d{1,2}[\s._-]*e\d{1,3}(?!\d)", text)
        or re.search(r"(?<!\d)\d{1,2}x\d{1,3}(?!\d)", text)
    )


def _member_has_episode(name, season, episode):
    # Tolerate separated SxxExx tokens (S01.E02, S01 E02, S01-E02) as well as contiguous
    # S01E02, while keeping the (?!\d) guard so "e02" never matches "e020".
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    target = base.lower() if _member_has_any_episode(base) else (name or "").lower()
    return bool(
        re.search(rf"s0*{season}[\s._-]*e0*{episode}(?!\d)", target)
        or re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", target)
    )


def _member_match_score(name, video):
    # release_group is the strongest release signal (mirrors search _score: rg 15 vs
    # resolution/source 8 each), so weight it above resolution and source combined.
    score = 0
    if _release_group_matches(video.get("release_group"), name):
        score += 5
    if _token_in_text(video.get("resolution"), name):
        score += 2
    if _source_matches(video.get("source"), name):
        score += 2
    return score


class YavkaNetProvider:
    def __init__(self):
        self._http_state = {"user_agent": _new_user_agent()}

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, config=None, state=None, referer=None):
        return http_get(url, timeout=timeout, config=config, state=state or self._http_state, referer=referer)

    def _http_post(self, url, data, timeout=30, config=None, state=None, referer=None):
        return http_post(url, data=data, timeout=timeout, config=config, state=state or self._http_state, referer=referer)

    def search(self, video, languages, config):
        config = dict(config or {})
        requested = _requested_languages(languages)
        if not requested:
            return []
        video = video or {}
        if video.get("kind") not in ("movie", "episode"):
            return []
        imdb_id = _imdb_id(video.get("series_imdb_id") if video.get("kind") == "episode" else video.get("imdb_id"))
        if not imdb_id:
            return []
        imdb_url = f"{BASE_URL}/imdb/{imdb_id}"
        _sleep(config)
        body = self._http_get(imdb_url, config=config, state=self._http_state, referer=HOME_URL)
        results = []
        seen = set()
        for row in parse_imdb_results(body):
            if not _row_matches_video(video, row) or not _is_site_url(row.get("page_url")):
                continue
            _sleep(config)
            try:
                page_url = _site_url(row["page_url"])
                form = parse_download_form(
                    self._http_get(page_url, config=config, state=self._http_state, referer=imdb_url),
                    page_url,
                )
                _site_url(form["action_url"])
            except Exception:
                continue
            for language in requested:
                if row.get("language") and row["language"] != language["alpha3"]:
                    continue
                key = (row["page_url"], language["alpha3"], language["hi"], language["forced"])
                if key in seen:
                    continue
                seen.add(key)
                results.append(_result_from_row(video, row, form, language))
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = provider_payload or {}
        download_url = payload.get("download_url")
        form_data = payload.get("form_data") or {}
        if not download_url:
            raise ValueError("yavkanet download requires download_url")
        method = str(payload.get("method") or ("POST" if form_data else "GET")).upper()
        page_url = payload.get("page_url")
        if page_url:
            _site_url(page_url)
            page = self._http_get(page_url, config=config, state=self._http_state, referer=HOME_URL)
            form = parse_download_form(page, page_url)
            download_url, form_data, method = form["action_url"], form["data"], form["method"]
        _site_url(download_url)
        if method == "GET":
            body = self._http_get(
                download_url,
                timeout=30,
                config=config,
                state=self._http_state,
                referer=payload.get("page_url") or download_url,
            )
        else:
            body = self._http_post(
                download_url,
                form_data,
                timeout=30,
                config=config,
                state=self._http_state,
                referer=payload.get("page_url") or download_url,
            )
        return extract_download(body, payload)


def _result_from_row(video, row, form, language):
    matches = derive_matches(video, row)
    score = _score(matches)
    alpha2 = language["alpha2"]
    filename = _filename(video, row, alpha2)
    return {
        "provider": PROVIDER_ID,
        "id": f"yavkanet-{hashlib.sha1((row['page_url'] + language['alpha3']).encode('utf-8')).hexdigest()[:16]}",
        "language": dict(language),
        "release_info": row["release"],
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": bool(language.get("hi")),
        "page_link": row["page_url"],
        "display": {
            "source": "yavka.net",
            "title": row["title"],
            "release": row["release"],
            "uploader": row.get("uploader"),
            "fps": row.get("fps"),
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "method": form["method"],
            "download_url": form["action_url"],
            "form_data": form["data"],
            "filename": filename,
            "release": row["release"],
            "page_url": row["page_url"],
            "language": language["alpha3"],
            "season": _safe_int((video or {}).get("season")),
            "episode": _safe_int((video or {}).get("episode")),
            "video": _video_payload(video),
        },
    }


def _http_request(method, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, config=None, state=None, referer=None):
    url = _site_url(url)
    state = state if state is not None else {}
    config = config or {}
    scraper = _get_cloudscraper(state)
    request_kwargs = {
        "timeout": timeout,
        "headers": _request_headers(state, referer),
    }
    if method == "POST":
        request_kwargs["data"] = data or {}
    try:
        status_code, headers, final_url, body = _request_with_retry(scraper, method, url, request_kwargs)
    except Exception as exc:
        if _flaresolverr_url(config) and _is_cloudflare_exception(exc):
            return _flaresolverr_request(method, url, data=data, timeout=timeout, config=config, state=state)
        raise
    if is_anubis_challenge(final_url, status_code) or _has_anubis_challenge_body(body):
        solved = solve_anubis_challenge(scraper, final_url, url, timeout=timeout)
        if not solved:
            raise CloudflareBlockedError("yavkanet Anubis challenge could not be solved")
        status_code, headers, final_url, body = _request_with_retry(scraper, method, url, request_kwargs)
    if is_cloudflare_challenge(status_code, headers, body):
        if _flaresolverr_url(config):
            return _flaresolverr_request(method, url, data=data, timeout=timeout, config=config, state=state)
        raise CloudflareBlockedError(
            "yavkanet hit a Cloudflare challenge and no FlareSolverr URL is configured"
        )
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 0
    if status == 403 and _flaresolverr_url(config):
        return _flaresolverr_request(method, url, data=data, timeout=timeout, config=config, state=state)
    if status >= 400:
        raise urllib.error.HTTPError(url, status, f"HTTP {status}", headers, None)
    return body


def _read_bounded_body(response, limit=None):
    cap = MAX_RESPONSE_BYTES if limit is None else limit
    try:
        headers = getattr(response, "headers", {}) or {}
        raw_len = headers.get("Content-Length") or headers.get("content-length")
        if raw_len is not None and _safe_int(raw_len) is not None and int(raw_len) > cap:
            raise ValueError("yavkanet response exceeded size limit")
        if "_content_consumed" in getattr(response, "__dict__", {}) and callable(getattr(response, "iter_content", None)):
            parts = []
            size = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                size += len(chunk)
                if size > cap:
                    raise ValueError("yavkanet response exceeded size limit")
                parts.append(chunk)
            return b"".join(parts)
        body = getattr(response, "content", None)
        if body is None:
            body = str(getattr(response, "text", "")).encode("utf-8")
        if len(body) > cap:
            raise ValueError("yavkanet response exceeded size limit")
        return body
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _fetch_site_hops(scraper, method, url, request_kwargs, limit=None):
    cap = MAX_RESPONSE_BYTES if limit is None else limit
    cur_url = _site_url(url)
    cur_method = method
    hop_kwargs = dict(request_kwargs)
    hop_kwargs["allow_redirects"] = False
    if isinstance(getattr(scraper, "adapters", None), dict):
        hop_kwargs["stream"] = True
    for _hop in range(MAX_REDIRECTS + 1):
        response = scraper.post(cur_url, **hop_kwargs) if cur_method == "POST" else scraper.get(cur_url, **hop_kwargs)
        status = _safe_int(getattr(response, "status_code", 0)) or 0
        headers = getattr(response, "headers", {}) or {}
        location = headers.get("Location") or headers.get("location")
        if status in (301, 302, 303, 307, 308) and location:
            close = getattr(response, "close", None)
            if callable(close):
                close()
            cur_url = _site_url(urllib.parse.urljoin(cur_url, str(location)))
            if status in (301, 302, 303) and cur_method == "POST":
                cur_method = "GET"
                hop_kwargs.pop("data", None)
            continue
        body = _read_bounded_body(response, cap)
        return status, headers, getattr(response, "url", cur_url) or cur_url, body
    raise ValueError("yavkanet exceeded maximum redirects")


def _request_with_retry(scraper, method, url, request_kwargs):
    """Perform the raw cloudscraper call with a bounded transport retry."""
    last_result = None
    for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
        try:
            result = _fetch_site_hops(scraper, method, url, request_kwargs)
        except Exception as exc:
            if _is_cloudflare_exception(exc) or not _is_transient_transport_error(exc):
                raise
            if attempt >= HTTP_MAX_ATTEMPTS:
                raise
            _sleep_backoff(attempt)
            continue
        status, headers, _final_url, body = result
        retry_after = _transient_response_retry_after(status, headers, body)
        if retry_after is None or attempt >= HTTP_MAX_ATTEMPTS:
            return result
        last_result = result
        _sleep_backoff(attempt, retry_after)
    return last_result


def _is_transient_transport_error(exc):
    # Raw transport blips that a quick retry can recover from. Parse/value errors,
    # auth failures, and HTTP 4xx HTTPErrors are deliberately excluded.
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError)):
        return True
    # cloudscraper rides on requests/urllib3; match their transient transport
    # families by name so we do not hard-depend on those modules being importable.
    transient_names = {
        "ConnectionError",
        "ConnectTimeout",
        "ReadTimeout",
        "Timeout",
        "ConnectTimeoutError",
        "ReadTimeoutError",
        "NewConnectionError",
        "NameResolutionError",
        "ProtocolError",
        "MaxRetryError",
        "ChunkedEncodingError",
    }
    for klass in type(exc).__mro__:
        if klass.__name__ in transient_names:
            return True
    return False


def _transient_response_retry_after(status, headers, body):
    """Return a non-negative delay if the response is a retryable 5xx/429."""
    if status not in RETRY_STATUS_CODES:
        return None
    if is_cloudflare_challenge(status, headers, body):
        return None
    return _retry_after_seconds(headers)


def _retry_after_seconds(headers):
    normalized = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    raw = normalized.get("retry-after")
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw.strip()))
    except (TypeError, ValueError):
        return 0.0


def _sleep_backoff(attempt, retry_after=0.0):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    delay = min(delay, RETRY_BACKOFF_CAP_SECONDS)
    delay = max(delay, retry_after)
    delay = min(delay, RETRY_BACKOFF_CAP_SECONDS)
    # Module-level time.sleep so tests can monkeypatch provider.time.sleep.
    time.sleep(delay)


def _get_cloudscraper(state):
    scraper = state.get("cloudscraper")
    if scraper is None:
        scraper = _create_cloudscraper_session(state.get("user_agent") or USER_AGENT)
        state["cloudscraper"] = scraper
    return scraper


def is_anubis_challenge(url, status_code=0):
    return "/.within.website/" in (url or "") or (
        status_code in (307, 401, 403) and ".within.website" in (url or "")
    )


def _has_anubis_challenge_body(body):
    if isinstance(body, bytes):
        text = body.decode("utf-8", "ignore")
    else:
        text = str(body or "")
    return _extract_anubis_challenge(text) is not None


def _extract_anubis_challenge(html_text):
    meta_match = _META_REFRESH_RE.search(html_text or "")
    if meta_match and "/.within.website/" in meta_match.group("url"):
        return {
            "method": "metarefresh",
            "redirect_url": meta_match.group("url"),
            "delay": int(meta_match.group("delay")),
            "difficulty": 0,
        }
    text = html_text or ""
    match = _ANUBIS_CHALLENGE_OPEN_RE.search(text)
    if not match:
        return None
    close_match = _SCRIPT_CLOSE_RE.search(text, match.end())
    if not close_match:
        return None
    try:
        data = json.loads(text[match.end():close_match.start()].strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    challenge = data.get("challenge")
    if not isinstance(challenge, dict):
        return None
    if "randomData" not in challenge or "id" not in challenge:
        return None
    try:
        difficulty = int(challenge.get("difficulty", 4))
    except (TypeError, ValueError, OverflowError):
        return None
    if difficulty < 0:
        return None
    return {
        "id": challenge["id"],
        "randomData": challenge["randomData"],
        "difficulty": difficulty,
        "method": challenge.get("method", "fast"),
    }


ANUBIS_MAX_POW_DIFFICULTY = 24
ANUBIS_MAX_POW_ITERATIONS = 5_000_000
ANUBIS_MAX_POW_SECONDS = 15.0
ANUBIS_MAX_DELAY_SECONDS = 10.0


def _leading_zero_bits(digest_bytes):
    bits = 0
    for byte in digest_bytes:
        if byte == 0:
            bits += 8
            continue
        bits += 8 - byte.bit_length()
        break
    return bits


def _solve_pow(random_data, difficulty, deadline=None, max_iterations=ANUBIS_MAX_POW_ITERATIONS):
    try:
        target_bits = int(difficulty)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid Anubis proof-of-work difficulty") from exc
    if target_bits < 0 or target_bits > ANUBIS_MAX_POW_DIFFICULTY:
        raise ValueError(f"Anubis proof-of-work difficulty {target_bits} exceeds cap {ANUBIS_MAX_POW_DIFFICULTY}")
    if deadline is None:
        deadline = time.monotonic() + ANUBIS_MAX_POW_SECONDS
    nonce = 0
    while True:
        if nonce >= max_iterations:
            raise TimeoutError("Anubis proof-of-work iteration limit exceeded")
        if time.monotonic() >= deadline:
            raise TimeoutError("Anubis proof-of-work timed out")
        digest = hashlib.sha256(f"{random_data}{nonce}".encode("utf-8")).digest()
        if _leading_zero_bits(digest) >= target_bits:
            return nonce, digest.hex()
        nonce += 1


def _solve_preact(random_data, difficulty):
    try:
        raw_delay = float(difficulty) * 0.125
    except (TypeError, ValueError, OverflowError):
        raw_delay = 0.5
    delay = min(max(raw_delay, 0.0), ANUBIS_MAX_DELAY_SECONDS)
    return hashlib.sha256(random_data.encode("utf-8")).hexdigest(), delay


def _same_anubis_origin(base_url, target_url):
    base_parts = urllib.parse.urlsplit(str(base_url or ""))
    target_parts = urllib.parse.urlsplit(str(target_url or ""))
    return (
        target_parts.scheme.lower() in {"http", "https"}
        and bool(target_parts.hostname)
        and target_parts.username is None
        and target_parts.password is None
        and (target_parts.hostname or "").lower() == (base_parts.hostname or "").lower()
    )


def solve_anubis_challenge(session, challenge_url, original_url, timeout=HTTP_TIMEOUT_SECONDS):
    del original_url
    parsed = urllib.parse.urlparse(challenge_url)
    query = urllib.parse.parse_qs(parsed.query)
    redir = query.get("redir", [parsed.path])[0]
    base = f"{parsed.scheme}://{parsed.netloc}"
    challenge_page_url = _site_url(challenge_url if challenge_url.startswith("http") else base + challenge_url)
    started = time.monotonic()
    pow_deadline = started + min(max(float(timeout or HTTP_TIMEOUT_SECONDS), 0.1), ANUBIS_MAX_POW_SECONDS)

    _st, _hdrs, _final, page_bytes = _fetch_site_hops(
        session, "GET", challenge_page_url, {"timeout": (10, timeout)}, limit=MAX_FLARESOLVERR_BYTES
    )
    challenge = _extract_anubis_challenge(page_bytes.decode("utf-8", "ignore"))
    if not challenge:
        return None

    method = challenge["method"]
    if method == "metarefresh":
        redirect_url = challenge["redirect_url"]
        if not redirect_url.startswith("http"):
            redirect_url = urllib.parse.urljoin(base + "/", redirect_url)
        if not _same_anubis_origin(challenge_page_url, redirect_url):
            raise ValueError("Anubis metarefresh redirect left challenge origin")
        delay = min(max(float(challenge.get("delay", 1) or 0), 0.0), ANUBIS_MAX_DELAY_SECONDS)
        if delay > 0:
            time.sleep(delay)
        _fetch_site_hops(session, "GET", redirect_url, {"timeout": (10, timeout)}, limit=MAX_FLARESOLVERR_BYTES)
    else:
        if method == "preact":
            result, delay = _solve_preact(challenge["randomData"], challenge["difficulty"])
            if delay > 0:
                time.sleep(delay)
            params = {"id": challenge["id"], "result": result}
        else:
            # Anubis counts difficulty in leading zero hex digits, four bits each.
            nonce, digest = _solve_pow(challenge["randomData"], challenge["difficulty"] * 4, deadline=pow_deadline)
            params = {"id": challenge["id"], "response": digest, "nonce": str(nonce)}
        params["redir"] = redir
        params["elapsedTime"] = str(int((time.monotonic() - started) * 1000))
        solved = session.get(
            f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?{urllib.parse.urlencode(params)}",
            timeout=(10, timeout),
            allow_redirects=False,
        )
        try:
            if getattr(solved, "cookies", None):
                session.cookies.update(solved.cookies)
        finally:
            close = getattr(solved, "close", None)
            if callable(close):
                close()

    cookies = {}
    for cookie in getattr(session, "cookies", []) or []:
        if "anubis" in cookie.name.lower() or cookie.name == "PHPSESSID":
            cookies[cookie.name] = cookie.value
    return cookies or None


class _HttpSchemeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _validate_solver_endpoint(target)
        except CloudflareBlockedError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def _validate_solver_endpoint(endpoint):
    try:
        parts = urllib.parse.urlsplit(str(endpoint or ""))
        _ = parts.port
    except ValueError as exc:
        raise CloudflareBlockedError("yavkanet FlareSolverr URL is invalid") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise CloudflareBlockedError("yavkanet FlareSolverr URL must use http:// or https://")
    return str(endpoint)


def _flaresolverr_request(method, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, config=None, state=None):
    url = _site_url(url)
    endpoint = _flaresolverr_url(config)
    if not endpoint:
        raise CloudflareBlockedError(
            "yavkanet hit a Cloudflare challenge and no FlareSolverr URL is configured"
        )
    endpoint = _validate_solver_endpoint(endpoint)
    timeout_ms = _flaresolverr_timeout_ms(config)
    payload = {
        "cmd": "request.post" if method == "POST" else "request.get",
        "url": url,
        "maxTimeout": timeout_ms,
    }
    if method == "POST":
        payload["postData"] = urllib.parse.urlencode(data or {})
        payload["headers"] = {"Content-Type": "application/x-www-form-urlencoded"}
    cookies = _solver_request_cookies(state, url)
    if cookies:
        payload["cookies"] = [{"name": name, "value": value} for name, value in cookies.items()]
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        solver_timeout = min(
            MAX_FLARESOLVERR_HTTP_TIMEOUT_SECONDS,
            timeout_ms / 1000 + FLARESOLVERR_HTTP_TIMEOUT_BUFFER_SECONDS,
        )
        open_fn = (
            urllib.request.build_opener(_HttpSchemeRedirectHandler()).open
            if urllib.request.urlopen is _DEFAULT_URLOPEN
            else urllib.request.urlopen
        )
        with open_fn(request, timeout=max(timeout, solver_timeout)) as response:
            body = response.read(MAX_FLARESOLVERR_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise CloudflareBlockedError(f"yavkanet FlareSolverr request failed: {exc}") from exc
    except Exception as exc:
        raise CloudflareBlockedError(f"yavkanet FlareSolverr request failed: {exc}") from exc
    if len(body) > MAX_FLARESOLVERR_BYTES:
        raise CloudflareBlockedError("yavkanet FlareSolverr response exceeded size limit")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CloudflareBlockedError("yavkanet FlareSolverr returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise CloudflareBlockedError("yavkanet FlareSolverr returned unexpected payload")
    if parsed.get("status") not in (None, "ok"):
        message = parsed.get("message") or "FlareSolverr did not solve the challenge"
        raise CloudflareBlockedError(f"yavkanet {message}")
    solution = parsed.get("solution")
    if not isinstance(solution, dict):
        raise CloudflareBlockedError("yavkanet FlareSolverr response had no solution")
    response_text = solution.get("response")
    if response_text is None:
        raise CloudflareBlockedError("yavkanet FlareSolverr response had no page body")
    result_body = response_text if isinstance(response_text, bytes) else str(response_text).encode("utf-8")
    if len(result_body) > MAX_RESPONSE_BYTES:
        raise CloudflareBlockedError("yavkanet FlareSolverr page body exceeded size limit")
    solution_headers = solution.get("headers") if isinstance(solution.get("headers"), dict) else {}
    if is_cloudflare_challenge(solution.get("status") or 200, solution_headers, result_body):
        raise CloudflareBlockedError("yavkanet FlareSolverr response is still a Cloudflare challenge")
    _store_flaresolverr_solution(state, solution)
    return result_body


def _store_flaresolverr_solution(state, solution):
    if state is None:
        return
    user_agent = solution.get("userAgent")
    if user_agent:
        if state.get("cloudscraper") is not None and user_agent != state.get("user_agent"):
            old_scraper = state["cloudscraper"]
            replacement = _create_cloudscraper_session(user_agent)
            replacement.cookies.update(old_scraper.cookies)
            state["cloudscraper"] = replacement
            if replacement is not old_scraper and hasattr(old_scraper, "close"):
                old_scraper.close()
        state["user_agent"] = user_agent
        state["flaresolverr_user_agent"] = user_agent
    cookies = state.setdefault("flaresolverr_cookies", {})
    scoped = []
    host = urllib.parse.urlsplit(BASE_URL).hostname
    for cookie in solution.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        domain = cookie.get("domain") or host
        if name and value is not None and domain.lstrip(".").lower() == host:
            if name == "PHPSESSID":
                # Native detail responses use a host-only session cookie. Match
                # that scope so Requests replaces it before following redirects.
                domain = host
            cookies[name] = value
            expires = cookie.get("expiry", cookie.get("expires"))
            try:
                expires = int(float(expires)) if expires is not None else None
            except (TypeError, ValueError, OverflowError):
                continue
            if expires is not None and expires < 0:
                expires = None
            path = cookie.get("path") or "/"
            scoped.append(Cookie(
                version=0, name=name, value=value, port=None, port_specified=False,
                domain=domain, domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
                path=path, path_specified=True, secure=bool(cookie.get("secure")), expires=expires,
                discard=expires is None, comment=None, comment_url=None, rest={}, rfc2109=False,
            ))
    _merge_session_cookies(state.get("cloudscraper"), scoped)


def _merge_session_cookies(scraper, cookies):
    jar = getattr(scraper, "cookies", None)
    if not isinstance(jar, CookieJar):
        return
    for cookie in cookies:
        if cookie.name == "PHPSESSID":
            for previous in list(jar):
                if (previous.name == cookie.name and previous.path == cookie.path
                        and previous.domain.lstrip(".").lower() == cookie.domain.lstrip(".").lower()):
                    jar.clear(previous.domain, previous.path, previous.name)
        jar.set_cookie(cookie)


def _solver_request_cookies(state, url):
    _site_url(url)
    scraper = (state or {}).get("cloudscraper")
    jar = getattr(scraper, "cookies", None)
    if isinstance(jar, CookieJar):
        request = urllib.request.Request(url)
        jar.add_cookie_header(request)
        return {name: item.value for name, item in SimpleCookie(request.get_header("Cookie", "")).items()}
    return (state or {}).get("flaresolverr_cookies") or {}


def _site_url(url):
    try:
        parsed = urllib.parse.urlsplit(str(url or ""))
        port = parsed.port
    except ValueError as exc:
        raise ValueError("yavkanet URL must use the provider origin") from exc
    origin = urllib.parse.urlsplit(BASE_URL)
    origin_host = (origin.hostname or "").lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if origin.scheme.lower() == "https" else 80
    expected_port = origin.port or default_port
    actual_port = port or default_port
    allowed_host = host == origin_host or (origin_host == "yavka.net" and host.endswith(".yavka.net"))
    if (
        parsed.scheme.lower() != origin.scheme.lower()
        or actual_port != expected_port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not allowed_host
    ):
        raise ValueError("yavkanet URL must use the provider origin")
    return str(url)


def _is_site_url(url):
    try:
        _site_url(url)
        return True
    except ValueError:
        return False


def _request_headers(state=None, referer=None):
    state = state or {}
    headers = {
        "User-Agent": state.get("flaresolverr_user_agent") or state.get("user_agent") or USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    try:
        timeout = int((config or {}).get("flaresolverr_timeout_ms") or DEFAULT_FLARESOLVERR_TIMEOUT_MS)
    except (TypeError, ValueError):
        return DEFAULT_FLARESOLVERR_TIMEOUT_MS
    return max(5000, min(timeout, MAX_FLARESOLVERR_TIMEOUT_MS))


def _is_cloudflare_exception(exc):
    text = f"{exc.__class__.__name__} {exc}".lower()
    return "cloudflare" in text or "challenge" in text


def _attrs(fragment):
    return {
        match.group(1).lower(): html.unescape(next(group for group in match.groups()[1:] if group is not None))
        for match in _ATTR_RE.finditer(fragment or "")
    }


def _year_from_row(row_html):
    match = _YEAR_RE.search(_strip_tags(row_html))
    return int(match.group("year")) if match else None


def _fps_from_row(row_html):
    for match in _SPAN_RE.finditer(row_html):
        value = _strip_tags(match.group("text"))
        if _FPS_RE.match(value):
            try:
                return float(value)
            except ValueError:
                return None
    return None


def _uploader_from_row(row_html):
    anchor = _first_anchor_with_class(row_html, ("click",))
    return _strip_tags(anchor[1]) if anchor else ""


def _current_uploader_from_row(row_html):
    match = _FW_SPAN_RE.search(row_html)
    return _strip_tags(match.group("text")) if match else ""


def _language_from_row(attrs, href):
    value = (attrs.get("data-lang") or "").strip().lower()
    if not value:
        path = urllib.parse.urlparse(_absolute_url(href)).path.rstrip("/")
        value = path.rsplit("/", 1)[-1].lower() if "/" in path else ""
    return ALPHA2_TO_ALPHA3.get(value, value if value in SUPPORTED_LANGUAGES else "")


def _direct_download_url(text):
    for match in _A_RE.finditer(text):
        attrs = _attrs(match.group("attrs"))
        href = attrs.get("href") or ""
        if attrs.get("id") == "down" or "/download" in href:
            return _absolute_url(href)
    return ""


def _is_search_form(action, form_body):
    if "/search" in (action or "").lower():
        return True
    names = set()
    for input_match in _INPUT_RE.finditer(form_body or ""):
        name = _attrs(input_match.group("attrs")).get("name")
        if name:
            names.add(name.lower())
    return bool(names) and names <= {"sea"}


def _row_matches_video(video, row):
    matches = set(derive_matches(video, row))
    if video.get("kind") == "movie":
        if row.get("year") and video.get("year") and not _same_int(row.get("year"), video.get("year")):
            return False
        return True
    if video.get("kind") == "episode":
        if "series" not in matches:
            return False
        if video.get("episode") and "episode" not in matches:
            return False
        if video.get("season") and "season" not in matches:
            row_text = " ".join(_coerce_text(row.get(key)) for key in ("title", "release", "notes"))
            if _has_season_episode_marker(row_text):
                return False
        return True
    return False


def _score(matches):
    score = 0
    for name, value in (
        ("title", 35),
        ("series", 30),
        ("year", 10),
        ("season", 10),
        ("episode", 20),
        ("release_group", 15),
        ("resolution", 8),
        ("source", 8),
    ):
        if name in matches:
            score += value
    return max(0, min(100, score))


def _requested_languages(languages):
    rows = []
    seen = set()
    for item in languages or []:
        alpha3 = _alpha3_for_language(item)
        if alpha3 not in SUPPORTED_LANGUAGES:
            continue
        if isinstance(item, dict):
            alpha2 = item.get("alpha2") or SUPPORTED_LANGUAGES[alpha3]
            forced = bool(item.get("forced", False))
        else:
            alpha2 = SUPPORTED_LANGUAGES[alpha3]
            forced = False
        # Yavka rows are never tagged as forced or hearing impaired, so a
        # forced-only request cannot be honoured. Drop it instead of returning a
        # full subtitle mislabeled as forced, and always emit the variant we can
        # actually verify: non-forced, non-HI.
        if forced:
            continue
        if alpha3 in seen:
            continue
        seen.add(alpha3)
        rows.append({"alpha3": alpha3, "alpha2": alpha2, "hi": False, "forced": False})
    return rows


def _alpha3_for_language(language):
    if isinstance(language, dict):
        value = language.get("alpha3") or ALPHA2_TO_ALPHA3.get(language.get("alpha2"))
    else:
        value = str(language or "")
    value = (value or "").lower()
    if value in ALPHA2_TO_ALPHA3:
        return ALPHA2_TO_ALPHA3[value]
    return value


def _video_payload(video):
    video = video or {}
    return {
        "kind": video.get("kind"),
        "title": video.get("title"),
        "series": video.get("series"),
        "year": video.get("year"),
        "season": video.get("season"),
        "episode": video.get("episode"),
        "release_group": video.get("release_group"),
        "resolution": video.get("resolution"),
        "source": video.get("source"),
    }


def _filename(video, row, alpha2):
    title = _slug((video or {}).get("title") or (video or {}).get("series") or row.get("title") or "subtitle")
    if (video or {}).get("kind") == "episode":
        season = _safe_int(video.get("season")) or 1
        episode = _safe_int(video.get("episode")) or 0
        return f"yavkanet.{title}.s{season:02d}e{episode:02d}.{alpha2}.zip"
    year = row.get("year") or (video or {}).get("year") or ""
    return f"yavkanet.{title}.{year}.{alpha2}.zip"


def _imdb_id(value):
    value = _coerce_text(value)
    if not value:
        return ""
    match = re.search(r"tt\d+", value)
    if match:
        return match.group(0)
    digits = re.search(r"\d+", value)
    return f"tt{digits.group(0)}" if digits else ""


def _title_in_text(title, text):
    title_tokens = _normalize(title).split()
    text_tokens = set(_normalize(text).split())
    return bool(title_tokens and all(token in text_tokens for token in title_tokens))


def _season_matches(season, text):
    try:
        season_int = int(season)
    except (TypeError, ValueError):
        return False
    for match in _SXXEXX_RE.finditer(text or ""):
        if int(match.group("season")) == season_int:
            return True
    for match in _SEASON_RE.finditer(text or ""):
        if int(match.group("season")) == season_int:
            return True
    return False


def _episode_matches(episode, text):
    try:
        episode_int = int(episode)
    except (TypeError, ValueError):
        return False
    for match in _SXXEXX_RE.finditer(text or ""):
        if int(match.group("episode")) == episode_int:
            return True
    for match in _EPISODE_RE.finditer(text or ""):
        if int(match.group("episode")) == episode_int:
            return True
    return False


def _has_season_episode_marker(text):
    return bool(_SXXEXX_RE.search(text or ""))


def _release_group_matches(release_group, text):
    release_group = _coerce_text(release_group)
    if not release_group:
        return False
    return release_group.lower() in (text or "").lower()


def _source_matches(source, text):
    source = _normalize(source)
    normalized = _normalize(text)
    if not source:
        return False
    if source in ("web", "webdl", "web dl", "web-dl"):
        return any(token in normalized for token in ("web dl", "web-dl", "webrip", "web rip", "web"))
    if source in ("bluray", "blu ray", "bdrip", "brrip"):
        return any(token in normalized for token in ("bluray", "blu ray", "bdrip", "brrip", "bd rip"))
    return source in normalized


def _token_in_text(token, text):
    token = _coerce_text(token)
    if not token:
        return False
    return token.lower() in (text or "").lower()


def _same_int(left, right):
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return False


def _content_payload(content, fmt):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially a legacy codepage that never fails to decode) only reintroduces
    # mojibake. Leave encoding unset and let the host normalize.
    content = content or b""
    fmt = fmt or "srt"
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(fmt),
        "format": fmt,
        "empty": False,
    }


def _content_type(fmt):
    if fmt == "srt":
        return "application/x-subrip"
    if fmt == "vtt":
        return "text/vtt"
    if fmt in ("ass", "ssa"):
        return "text/x-ssa"
    return "application/octet-stream"


def _format_from_filename(filename):
    return _subtitle_extension(filename) or "srt"


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _looks_like_html(body):
    sample = (body or b"").lstrip()[:1024].lower()
    return sample.startswith(b"<!doctype html") or sample.startswith(b"<html") or b"<body" in sample


def _is_rar_archive(body):
    return bool(body) and (body.startswith(b"Rar!\x1a\x07\x00") or body.startswith(b"Rar!\x1a\x07\x01\x00"))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _sleep(config):
    try:
        delay_ms = int((config or {}).get("request_delay_ms", 0))
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms > 0:
        time.sleep(delay_ms / 1000)


def _decode(value):
    if not value:
        return ""
    if isinstance(value, str):
        return value
    return value.decode("utf-8", errors="replace")


def _strip_tags(fragment):
    text = _BR_RE.sub(" ", fragment or "")
    text = _TAG_RE.sub(" ", text)
    return _WS_RE.sub(" ", html.unescape(text)).strip()


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _normalize(value):
    text = _coerce_text(value).lower()
    text = re.sub(r"[\W_]+", " ", text, flags=re.UNICODE)
    return _WS_RE.sub(" ", text).strip()


def _slug(value):
    normalized = _normalize(value)
    return re.sub(r"[^a-z0-9]+", ".", normalized).strip(".") or "subtitle"


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _absolute_url(url):
    text = html.unescape((url or "").strip())
    return urllib.parse.urljoin(HOME_URL, text)
