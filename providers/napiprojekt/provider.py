"""NapiProjekt provider for the Bazarr+ Provider Hub catalog."""

import base64 as _base64
import hashlib as _hashlib
import html
import json
import os
import re
import socket
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

try:
    import cloudscraper
except ImportError:  # pragma: no cover, dependency is declared in provider.json
    cloudscraper = None

import ua_generator
from ua_generator.options import Options


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "napiprojekt"
HASH_DOWNLOAD_URL = "https://napiprojekt.pl/unit_napisy/dl.php"
CATALOG_SEARCH_URL = "https://www.napiprojekt.pl/ajax/search_catalog.php"
CATALOG_BASE_URL = "https://www.napiprojekt.pl"
HTTP_TIMEOUT_SECONDS = 15
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8.0
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 25000
MAX_FLARESOLVERR_TIMEOUT_MS = 25000
MAX_FLARESOLVERR_BYTES = 8 * 1024 * 1024
ANUBIS_MAX_DIFFICULTY_BITS = 24
ANUBIS_MAX_POW_ITERATIONS = 5_000_000
ANUBIS_MAX_DELAY_SECONDS = 30.0
_HASH_RE = re.compile(r"^[0-9a-fA-F]{32,64}$")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
LANGUAGE = {
    "alpha3": "pol",
    "alpha2": "pl",
    "hi": False,
    "forced": False,
}
_MACHINE_AUTHORS = {
    "brak",
    "automat",
    "si",
    "robot",
    "maszynowe",
    "tlumaczenie maszynowe",
    "tłumaczenie maszynowe",
    "chat" + "gpt",
    "a" + "i",
}
_MT_EXACT_AUTHORS = frozenset(
    {
        "automat",
        "automatyczne",
        "bot",
        "deepl",
        "google translate",
        "maszynowe",
        "robot",
        "tlumaczenie maszynowe",
        "translator",
    }
)
_MT_AUTHOR_TOKENS = frozenset({"automat", "automatyczne", "deepl", "maszynowe", "robot"})
_AI_EXACT_AUTHORS = frozenset(
    {
        "a" + "i",
        "chat" + "gpt",
        "claude",
        "gemini",
        "gpt",
        "gpt 4",
        "gpt 4o",
        "llm",
        "openai",
        "si",
    }
)
_AI_AUTHOR_TOKENS = frozenset({"chat" + "gpt", "claude", "gemini", "llm", "openai"})
_TITLE_RE = re.compile(r"[\W_]+", re.UNICODE)
_IMDB_RE = re.compile(r"imdb\.com/title/(?P<id>tt\d+)", re.I)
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
    """Raised when NapiProjekt presents an unresolved Cloudflare challenge."""


class _MissingCloudscraper:
    def create_scraper(self, **kwargs):
        del kwargs
        raise CloudflareBlockedError("napiprojekt ai-cloudscraper dependency is not installed")


if cloudscraper is None:  # pragma: no cover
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


def _create_cloudscraper(user_agent=USER_AGENT):
    options = {
        "browser": {"custom": user_agent},
        "interpreter": "native",
        "enable_cookie_persistence": False,
        "debug": False,
    }
    try:
        return _close_replaced_adapters(cloudscraper.create_scraper(**options))
    except TypeError as error:
        if "enable_cookie_persistence" not in str(error):
            raise
        fallback_options = dict(options)
        fallback_options.pop("enable_cookie_persistence", None)
        return _close_replaced_adapters(cloudscraper.create_scraper(**fallback_options))


_NAPIPROJEKT_HASH_READ_SIZE = 10 * 1024 * 1024  # NapiProjekt hashes the first 10 MiB


def _existing_video_path(video):
    """The reachable media file, if any. Present in Bazarr's native library flow;
    absent in the file-less compat API (where the client supplies a hash instead)."""
    for key in ("name", "original_path", "original_name"):
        value = str((video or {}).get(key) or "").strip()
        if value and os.path.isfile(value):
            return value
    return None


def _compute_napiprojekt_hash(path):
    """NapiProjekt's own hash: MD5 of the first 10 MiB of the file. The worker has
    filesystem access, so when the real file is reachable we compute it here rather
    than depending on the host to have pre-populated video.hashes['napiprojekt']
    (mirrors napisy24's self-computed OpenSubtitles hash)."""
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            data = handle.read(_NAPIPROJEKT_HASH_READ_SIZE)
    except OSError:
        return None
    if not data:
        return None
    return _hashlib.md5(data).hexdigest()


def _safe_int(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _safe_int(item)
            if parsed is not None:
                return parsed
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _is_valid_hash(value):
    return isinstance(value, str) and bool(_HASH_RE.fullmatch(value))


def get_subhash(video_hash):
    if not _is_valid_hash(video_hash):
        raise ValueError("napiprojekt hash must be a 32 character hex string")
    steps = ((0xE, 2, 0), (0x3, 2, 0xD), (0x6, 5, 0x10), (0x8, 4, 0xB), (0x2, 3, 0x5))
    chars = []
    for index, multiplier, offset in steps:
        start = offset + int(video_hash[index], 16)
        value = int(video_hash[start : start + 2], 16)
        chars.append(f"{value * multiplier:x}"[-1])
    return "".join(chars)


def hash_download_url(video_hash, alpha2="pl"):
    params = {
        "v": "dreambox",
        "kolejka": "false",
        "nick": "",
        "pass": "",
        "napios": "Linux",
        "l": (alpha2 or "pl").upper(),
        "f": video_hash,
        "t": get_subhash(video_hash),
    }
    return f"{HASH_DOWNLOAD_URL}?{urllib.parse.urlencode(params)}"


def parse_catalog_search(body):
    parser = _CatalogSearchParser()
    parser.feed(_decode(body))
    return parser.entries


def select_catalog_title(video, entries):
    video = video or {}
    imdb_id = video.get("series_imdb_id") if video.get("kind") == "episode" else video.get("imdb_id")
    for entry in entries:
        if imdb_id and entry.get("imdb_id") == imdb_id:
            matches = ["series_imdb_id", "series", "year"] if video.get("kind") == "episode" else ["imdb_id", "title", "year"]
            return {**entry, "matches": matches}

    for entry in entries:
        title = entry.get("title") or ""
        matches = []
        if video.get("kind") == "episode":
            if _same_title(title, video.get("series")):
                matches.append("series")
        elif _same_title(title, video.get("title")):
            matches.append("title")
        if matches and video.get("year") and str(video.get("year")) in title:
            matches.append("year")
        if matches:
            return {**entry, "matches": matches}
    return None


def catalog_subtitles_url(slug, video):
    suffix = ""
    if (video or {}).get("kind") == "episode":
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if season is not None and episode is not None:
            suffix = f"-s{season:02d}e{episode:02d}"
    return f"{CATALOG_BASE_URL}/napisy1,7,0-dla-{slug}{suffix}"


def parse_subtitle_rows(body, matches, only_authors=False, only_real_names=False):
    parser = _SubtitleRowsParser()
    parser.feed(_decode(body))
    rows = []
    for raw in parser.rows:
        author = raw.get("author") or _extract_label(raw.get("title_attr"), "Autor") or ""
        author = _clean_text(author)
        if only_authors and (not author or _is_machine_author(author)):
            continue
        if only_real_names and not _looks_like_real_name(author):
            continue
        resolution = _extract_label(raw.get("title_attr"), "Video rozdzielczość")
        fps = _extract_label(raw.get("title_attr"), "Video FPS")
        release_info = " | ".join(
            part
            for part in (
                f"Autor: {author}" if author else "Autor:",
                resolution or "",
                fps or "",
                raw.get("size") or "",
                raw.get("added") or "",
                raw.get("length") or "",
            )
            if part
        )
        rows.append(
            {
                "hash": raw["hash"],
                "author": author,
                "resolution": resolution or "",
                "fps": fps or "",
                "size": raw.get("size") or "",
                "length": raw.get("length") or "",
                "added": raw.get("added") or "",
                "release_info": release_info,
                "matches": list(matches or []),
            }
        )
    return rows


def is_cloudflare_challenge(status_code, headers, body):
    headers = {str(key).lower(): str(value).lower() for key, value in (headers or {}).items()}
    sample = _decode(body[:4096] if isinstance(body, bytes) else body).lower()
    return (
        int(status_code or 0) in {403, 503}
        and (
            headers.get("cf-mitigated") == "challenge"
            or "just a moment" in sample
            or "/cdn-cgi/challenge-platform/" in sample
        )
    )


class NapiProjektProvider:
    def __init__(self):
        self._state = {"user_agent": _new_user_agent()}
        self._content_cache = {}

    def _http_get(self, url, config=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        return _cloudflare_request("GET", url, config=config, state=self._state, timeout=timeout, referer=referer)

    def _http_post(self, url, data, config=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        return _cloudflare_request("POST", url, data=data, config=config, state=self._state, timeout=timeout, referer=referer)

    def search(self, video, languages, config):
        if "pol" not in {_alpha3_for_language(language) for language in languages or []}:
            return []
        video = video or {}
        config = dict(config or {})
        results = []
        hash_only = bool(config.get("hash_only"))
        if hash_only or not (config.get("only_authors") or config.get("only_real_names")):
            hash_result = self._hash_search(video, config)
            if hash_result:
                results.append(hash_result)
        if hash_only:
            return _dedupe_results(results)
        try:
            results.extend(self._catalog_search(video, config))
        except CloudflareBlockedError:
            if not results:
                raise
        return _dedupe_results(results)

    def _hash_search(self, video, config):
        video_hash = ((video or {}).get("hashes") or {}).get("napiprojekt")
        if not video_hash:
            # Native (library) flow: the host doesn't pre-compute NapiProjekt's
            # 32-char hash, but the worker can read the media file, so compute it
            # here from the file itself (like napisy24's self-computed hash). The
            # compat API flow has no file, so this stays None there.
            video_hash = _compute_napiprojekt_hash(_existing_video_path(video))
        if not _is_valid_hash(video_hash):
            return None
        body = self._http_get(hash_download_url(video_hash, "pl"), config=config)
        if not body or _is_not_found(body) or _is_html_body(body):
            return None
        self._content_cache[video_hash] = body
        payload = _payload_for_hash(video_hash, "hash")
        return _candidate(
            payload,
            release_info=f"NapiProjekt hash {video_hash}",
            matches=["hash"],
            score=100,
        )

    def _catalog_search(self, video, config):
        query = video.get("series") if video.get("kind") == "episode" else video.get("title")
        if not query:
            return []
        data = {
            "queryString": str(query),
            "queryKind": "1" if video.get("kind") == "episode" else "2",
            "queryYear": str(video.get("year") or ""),
            "associate": "",
        }
        search_body = self._http_post(CATALOG_SEARCH_URL, data, config=config, referer=CATALOG_BASE_URL + "/")
        selected = select_catalog_title(video, parse_catalog_search(search_body))
        if not selected:
            return []
        page_url = catalog_subtitles_url(selected["slug"], video)
        matches = _catalog_page_matches(video, selected.get("matches"))
        rows = parse_subtitle_rows(
            self._http_get(page_url, config=config, referer=CATALOG_SEARCH_URL),
            matches,
            only_authors=bool(config.get("only_authors")),
            only_real_names=bool(config.get("only_real_names")),
        )
        candidates = []
        for row in rows:
            if not _is_valid_hash(row.get("hash")):
                continue
            payload = _payload_for_hash(row["hash"], "catalog")
            machine_translated, ai_translated = _author_translation_flags(row.get("author"))
            candidates.append(
                _candidate(
                    payload,
                    release_info=row["release_info"],
                    matches=row.get("matches"),
                    score=_score_for_matches(row.get("matches")),
                    display={
                        "source": "NapiProjekt",
                        "title": selected.get("title"),
                        "release": row["release_info"],
                        "author": row.get("author"),
                    },
                    machine_translated=machine_translated,
                    ai_translated=ai_translated,
                )
            )
        return candidates

    def download(self, provider_payload, language, config):
        del language
        payload = provider_payload or {}
        video_hash = payload.get("hash")
        if not video_hash:
            raise ValueError("napiprojekt download requires hash")
        if not _is_valid_hash(video_hash):
            raise ValueError("napiprojekt hash must be a 32 character hex string")
        body = self._content_cache.get(video_hash)
        if body is None:
            body = self._http_get(hash_download_url(video_hash, "pl"), config=config or {})
        if not body or _is_not_found(body):
            raise ValueError("napiprojekt returned no subtitle for hash")
        if _is_html_body(body):
            raise ValueError("napiprojekt returned an HTML page instead of a subtitle")
        return _content_payload(body, payload.get("format") or "txt")


class _CatalogSearchParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.entries = []
        self._entry = None
        self._link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "div" and "greyBoxCatcher" in classes:
            self._entry = {}
        if self._entry is not None and tag == "a":
            self._link = {"href": attrs.get("href") or "", "classes": classes, "text": []}

    def handle_data(self, data):
        if self._link is not None:
            self._link["text"].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._entry is not None and self._link is not None:
            href = self._link["href"]
            imdb_match = _IMDB_RE.search(href)
            if imdb_match:
                self._entry["imdb_id"] = imdb_match.group("id")
            if "movieTitleCat" in self._link["classes"]:
                self._entry["title"] = _clean_text("".join(self._link["text"]))
                self._entry["slug"] = href[len("napisy-") :] if href.startswith("napisy-") else href
            self._link = None
        if tag == "div" and self._entry is not None:
            if self._entry.get("slug"):
                self.entries.append(self._entry)
            self._entry = None


class _SubtitleRowsParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._row = None
        self._p = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr" and "title" in attrs:
            self._row = {"title_attr": attrs.get("title") or "", "paragraphs": []}
        if self._row is not None and tag == "a":
            classes = set((attrs.get("class") or "").split())
            href = attrs.get("href") or ""
            if "tableA" in classes and href.startswith("napiprojekt:"):
                self._row["hash"] = href[len("napiprojekt:") :]
        if self._row is not None and tag == "p":
            self._p = []

    def handle_data(self, data):
        if self._p is not None:
            self._p.append(data)

    def handle_endtag(self, tag):
        if tag == "p" and self._row is not None and self._p is not None:
            self._row["paragraphs"].append(_clean_text("".join(self._p)))
            self._p = None
        if tag == "tr" and self._row is not None:
            paragraphs = self._row.get("paragraphs") or []
            self._row["size"] = paragraphs[1] if len(paragraphs) > 1 else ""
            self._row["length"] = paragraphs[3] if len(paragraphs) > 3 else ""
            self._row["author"] = paragraphs[4] if len(paragraphs) > 4 else ""
            self._row["added"] = paragraphs[5] if len(paragraphs) > 5 else ""
            if self._row.get("hash"):
                self.rows.append(self._row)
            self._row = None


def _is_transient_transport_error(error):
    """True for raw transport failures worth retrying (connection reset, DNS, timeout).

    urllib.error.HTTPError carries an HTTP status, so it is not a transport
    failure and must never be retried here; 5xx/429 handling lives in the
    response-status path instead.
    """
    if isinstance(error, urllib.error.HTTPError):
        return False
    transient = (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError)
    requests_exceptions = _requests_transient_exceptions()
    return isinstance(error, transient) or isinstance(error, requests_exceptions)


def _requests_transient_exceptions():
    try:
        from requests import exceptions as requests_exceptions
    except ImportError:  # pragma: no cover, requests ships with ai-cloudscraper
        return ()
    return (requests_exceptions.ConnectionError, requests_exceptions.Timeout)


def _retry_after_seconds(response):
    headers = getattr(response, "headers", None) or {}
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _retry_delay(attempt, retry_after=None):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    if retry_after is not None:
        delay = max(delay, retry_after)
    return min(delay, RETRY_BACKOFF_CAP_SECONDS)


def _scraper_request(scraper, method, url, headers, data, timeout):
    """Perform a single scraper request, retrying only on transient transport errors.

    The retry wraps the urllib/requests call and nothing else: it does not look
    at Cloudflare/Anubis challenge bodies (which are handled by the caller) and a
    challenge response, a success, or any 4xx other than 429 returns on the first
    attempt. A transient 5xx/429 that is not a challenge is retried; if it is the
    final attempt the response is returned unchanged so existing status handling
    (raise_for_status, 429->error mapping) applies.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            if method == "POST":
                response = scraper.post(url, data=data or {}, headers=headers, timeout=timeout)
            else:
                response = scraper.get(url, headers=headers, timeout=timeout)
        except Exception as error:  # noqa: BLE001 - re-raised unless transient
            if attempt >= RETRY_ATTEMPTS or not _is_transient_transport_error(error):
                raise
            time.sleep(_retry_delay(attempt))
            continue
        status = getattr(response, "status_code", 0)
        body = getattr(response, "content", b"")
        if (
            status in RETRY_STATUS_CODES
            and attempt < RETRY_ATTEMPTS
            and not is_cloudflare_challenge(status, getattr(response, "headers", {}), body)
            and not _anubis_challenge_url(getattr(response, "url", ""), body, status)
        ):
            retry_after = _retry_after_seconds(response) if status == 429 else None
            time.sleep(_retry_delay(attempt, retry_after))
            continue
        return response
    return response


def _cloudflare_request(method, url, data=None, config=None, state=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
    config = config or {}
    state = state if isinstance(state, dict) else {}
    scraper = _get_cloudscraper(state)
    headers = {"User-Agent": state.get("user_agent") or USER_AGENT, "Accept-Language": "pl,en-US;q=0.9,en;q=0.8"}
    if referer:
        headers["Referer"] = referer
    response = _scraper_request(scraper, method, url, headers, data, timeout)
    body = response.content
    challenge_url = _anubis_challenge_url(getattr(response, "url", ""), body, getattr(response, "status_code", 0))
    if challenge_url:
        solved = solve_anubis_challenge(scraper, challenge_url, url, timeout=timeout)
        if not solved:
            raise CloudflareBlockedError("napiprojekt Anubis challenge could not be solved")
        response = _scraper_request(scraper, method, url, headers, data, timeout)
        body = response.content
    if is_cloudflare_challenge(response.status_code, response.headers, body):
        if _flaresolverr_url(config):
            return _flaresolverr_request(method, url, data=data, config=config, state=state, referer=referer)
        raise CloudflareBlockedError("napiprojekt hit a Cloudflare challenge and no FlareSolverr URL is configured")
    response.raise_for_status()
    return body


def _get_cloudscraper(state):
    state = state if isinstance(state, dict) else {}
    scraper = state.get("cloudscraper")
    if scraper is None:
        scraper = _create_cloudscraper(state.get("user_agent") or USER_AGENT)
        state["cloudscraper"] = scraper
    return scraper


def is_anubis_challenge(url, status_code=0):
    return "/.within.website/" in (url or "") or (
        status_code in (307, 401, 403) and ".within.website" in (url or "")
    )


def _body_text(body):
    if isinstance(body, bytes):
        return body.decode("utf-8", "ignore")
    return str(body or "")


def _has_anubis_challenge_body(body):
    return _extract_anubis_challenge(_body_text(body)) is not None


def _same_origin_url(target_url, reference_url):
    target = urllib.parse.urlsplit(target_url or "")
    ref = urllib.parse.urlsplit(reference_url or "")
    try:
        target_port = target.port
        ref_port = ref.port
    except ValueError:
        return False
    return (
        target.scheme.lower() in ("http", "https")
        and target.scheme.lower() == ref.scheme.lower()
        and (target.hostname or "").lower() == (ref.hostname or "").lower()
        and target_port == ref_port
        and target.username is None
        and target.password is None
    )


def _anubis_challenge_url(response_url, body, status_code):
    if is_anubis_challenge(response_url, status_code):
        return response_url
    challenge = _extract_anubis_challenge(_body_text(body))
    if not challenge:
        return ""
    origin_ref = response_url or CATALOG_BASE_URL
    redirect_url = html.unescape(str(challenge.get("redirect_url") or "").strip())
    if redirect_url:
        resolved = urllib.parse.urljoin(origin_ref, redirect_url)
        return resolved if _same_origin_url(resolved, origin_ref) else ""
    return origin_ref


def _extract_anubis_challenge(html_text):
    meta_match = _META_REFRESH_RE.search(html_text or "")
    if meta_match and "/.within.website/" in meta_match.group("url"):
        return {
            "method": "metarefresh",
            "redirect_url": meta_match.group("url"),
            "delay": min(int(meta_match.group("delay")), int(ANUBIS_MAX_DELAY_SECONDS)),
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
    if not isinstance(challenge, dict) or "randomData" not in challenge or "id" not in challenge:
        return None
    try:
        difficulty = int(challenge.get("difficulty", 4))
    except (TypeError, ValueError):
        return None
    return {
        "id": challenge["id"],
        "randomData": challenge["randomData"],
        "difficulty": difficulty,
        "method": challenge.get("method", "fast"),
    }


def _leading_zero_bits(digest):
    count = 0
    for char in str(digest or ""):
        value = int(char, 16)
        if value == 0:
            count += 4
            continue
        for bit in (3, 2, 1, 0):
            if value & (1 << bit):
                return count
            count += 1
    return count


def _solve_pow(random_data, difficulty, deadline=None, max_iterations=ANUBIS_MAX_POW_ITERATIONS):
    if isinstance(difficulty, bool):
        return None, None
    try:
        target_bits = int(difficulty)
    except (TypeError, ValueError):
        target_bits = 4
    if target_bits < 0 or target_bits > ANUBIS_MAX_DIFFICULTY_BITS:
        return None, None
    for nonce in range(max_iterations):
        digest = _hashlib.sha256(f"{random_data}{nonce}".encode("utf-8")).hexdigest()
        if _leading_zero_bits(digest) >= target_bits:
            return nonce, digest
        if deadline is not None and time.monotonic() >= deadline:
            return None, None
    return None, None


def _solve_preact(random_data, difficulty):
    delay = max(0.0, min(float(difficulty) * 0.125, ANUBIS_MAX_DELAY_SECONDS))
    return _hashlib.sha256(random_data.encode("utf-8")).hexdigest(), delay


def solve_anubis_challenge(session, challenge_url, original_url, timeout=HTTP_TIMEOUT_SECONDS):
    del original_url
    parsed = urllib.parse.urlparse(challenge_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    redir = query.get("redir", [parsed.path])[0]
    base = f"{parsed.scheme}://{parsed.netloc}"
    challenge_page_url = challenge_url if challenge_url.startswith("http") else base + challenge_url
    started = time.monotonic()

    response = session.get(challenge_page_url, timeout=(10, timeout), allow_redirects=True)
    challenge = _extract_anubis_challenge(getattr(response, "text", ""))
    if not challenge:
        return None

    method = challenge["method"]
    if method == "metarefresh":
        raw_redirect = str(challenge.get("redirect_url") or "").strip()
        if not raw_redirect:
            return None
        redirect_url = urllib.parse.urljoin(base + "/", html.unescape(raw_redirect))
        if not _same_origin_url(redirect_url, base):
            return None
        delay = max(0.0, min(float(challenge.get("delay", 1) or 0), ANUBIS_MAX_DELAY_SECONDS))
        time.sleep(delay)
        solved = session.get(redirect_url, timeout=(10, timeout), allow_redirects=True)
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)
    elif method == "preact":
        result, delay = _solve_preact(challenge["randomData"], challenge["difficulty"])
        time.sleep(delay)
        params = {
            "id": challenge["id"],
            "result": result,
            "redir": redir,
            "elapsedTime": str(int((time.monotonic() - started) * 1000)),
        }
        solved = session.get(
            f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?{urllib.parse.urlencode(params)}",
            timeout=(10, timeout),
            allow_redirects=False,
        )
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)
    else:
        # Anubis counts difficulty in leading zero hex digits, four bits each.
        nonce, digest = _solve_pow(
            challenge["randomData"], challenge["difficulty"] * 4, deadline=started + timeout
        )
        if digest is None:
            return None
        params = {
            "id": challenge["id"],
            "response": digest,
            "nonce": str(nonce),
            "redir": redir,
            "elapsedTime": str(int((time.monotonic() - started) * 1000)),
        }
        solved = session.get(
            f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?{urllib.parse.urlencode(params)}",
            timeout=(10, timeout),
            allow_redirects=False,
        )
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)

    cookies = {}
    for cookie in getattr(session, "cookies", []) or []:
        if "anubis" in cookie.name.lower() or cookie.name == "PHPSESSID":
            cookies[cookie.name] = cookie.value
    return cookies or None


def _flaresolverr_request(method, url, data=None, config=None, state=None, referer=None):
    endpoint = _flaresolverr_url(config)
    parsed_endpoint = urllib.parse.urlsplit(endpoint)
    if (
        parsed_endpoint.scheme.lower() not in ("http", "https")
        or not parsed_endpoint.hostname
        or parsed_endpoint.username is not None
        or parsed_endpoint.password is not None
    ):
        raise ValueError("napiprojekt FlareSolverr URL must use http or https")
    payload = {
        "cmd": "request.post" if method == "POST" else "request.get",
        "url": url,
        "maxTimeout": _flaresolverr_timeout_ms(config),
    }
    headers = {}
    if referer:
        headers["Referer"] = referer
    if method == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        payload["postData"] = urllib.parse.urlencode(data or {})
    if headers:
        payload["headers"] = headers
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(HTTP_TIMEOUT_SECONDS, payload["maxTimeout"] / 1000.0 + 5)) as response:
            try:
                response_body = response.read(MAX_FLARESOLVERR_BYTES + 1)
            except TypeError:
                response_body = response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise CloudflareBlockedError(f"napiprojekt FlareSolverr request failed: {exc}") from exc
    except urllib.error.URLError as exc:
        raise CloudflareBlockedError(f"napiprojekt FlareSolverr request failed: {exc}") from exc
    if len(response_body) > MAX_FLARESOLVERR_BYTES:
        raise CloudflareBlockedError("napiprojekt FlareSolverr response exceeded size limit")
    try:
        parsed = json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CloudflareBlockedError("napiprojekt FlareSolverr returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise CloudflareBlockedError("napiprojekt FlareSolverr returned invalid JSON")
    if parsed.get("status") != "ok":
        raise CloudflareBlockedError(f"napiprojekt {parsed.get('message') or 'FlareSolverr request failed'}")
    solution = parsed.get("solution")
    if not isinstance(solution, dict):
        raise CloudflareBlockedError("napiprojekt FlareSolverr response had no solution")
    body = (solution.get("response") or "").encode("utf-8")
    if not body:
        raise CloudflareBlockedError("napiprojekt FlareSolverr response had no page body")
    if is_cloudflare_challenge(403, {}, body):
        raise CloudflareBlockedError("napiprojekt FlareSolverr response is still a Cloudflare challenge")
    if isinstance(state, dict):
        user_agent = solution.get("userAgent")
        scraper = state.get("cloudscraper")
        if user_agent and user_agent != state.get("user_agent"):
            replacement = _create_cloudscraper(user_agent)
            if scraper is not None:
                replacement.cookies.update(scraper.cookies)
            state["cloudscraper"] = replacement
            if scraper is not None and replacement is not scraper and hasattr(scraper, "close"):
                scraper.close()
            scraper = replacement
        if user_agent:
            state["user_agent"] = user_agent
        for cookie in solution.get("cookies") or []:
            if not isinstance(cookie, dict):
                continue
            name = cookie.get("name")
            value = cookie.get("value")
            domain = str(cookie.get("domain") or ".napiprojekt.pl").strip()
            bare_domain = domain.lstrip(".").lower()
            if bare_domain != "napiprojekt.pl" and not bare_domain.endswith(".napiprojekt.pl"):
                continue
            if scraper is not None and name and value is not None:
                scraper.cookies.set(
                    name, value,
                    domain=domain,
                    path=cookie.get("path") or "/",
                )
    return body


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    try:
        timeout = int((config or {}).get("flaresolverr_timeout_ms") or DEFAULT_FLARESOLVERR_TIMEOUT_MS)
    except (TypeError, ValueError):
        timeout = DEFAULT_FLARESOLVERR_TIMEOUT_MS
    return min(max(timeout, 5000), MAX_FLARESOLVERR_TIMEOUT_MS)


def _candidate(
    payload,
    release_info,
    matches,
    score,
    display=None,
    *,
    machine_translated=False,
    ai_translated=False,
):
    video_hash = payload["hash"]
    return {
        "provider": PROVIDER_ID,
        "id": _stable_id(video_hash, payload.get("source")),
        "language": dict(LANGUAGE),
        "release_info": release_info,
        "filename": f"{video_hash}.txt",
        "matches": list(matches or []),
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": payload.get("source") == "hash",
        "hearing_impaired_verifiable": False,
        "hearing_impaired": False,
        "ai_translated": bool(ai_translated),
        "machine_translated": bool(machine_translated),
        "page_link": hash_download_url(video_hash, "pl"),
        "display": display or {"source": "NapiProjekt", "title": release_info, "release": release_info},
        "provider_payload": payload,
    }


def _payload_for_hash(video_hash, source):
    return {
        "provider": PROVIDER_ID,
        "schema": 1,
        "source": source,
        "hash": video_hash,
        "language": "pol",
        "format": "txt",
    }


def _content_payload(body, fmt):
    if not body:
        return {
            "content_b64": "",
            "content_sha256": "",
            "content_type": "text/plain",
            "format": fmt,
            "encoding": "cp1250",
            "empty": True,
        }
    encoding = _detect_subtitle_encoding(body)
    return {
        "content_b64": _base64.b64encode(body).decode("ascii"),
        "content_sha256": _hashlib.sha256(body).hexdigest(),
        "content_type": "text/plain",
        "format": fmt,
        "encoding": encoding,
        "empty": False,
    }


def _score_for_matches(matches):
    match_set = set(matches or [])
    if "hash" in match_set:
        return 100
    if "imdb_id" in match_set or "series_imdb_id" in match_set:
        return 95
    if {"season", "episode"}.issubset(match_set):
        return 92
    if "title" in match_set or "series" in match_set:
        return 88
    return 70


def _catalog_page_matches(video, matches):
    match_list = list(matches or [])
    if (video or {}).get("kind") != "episode":
        return match_list
    if _safe_int(video.get("season")) is None or _safe_int(video.get("episode")) is None:
        return match_list
    for item in ("season", "episode"):
        if item not in match_list:
            match_list.append(item)
    return match_list


def _detect_subtitle_encoding(body):
    body = bytes(body or b"")
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return "cp1250"
    return "utf-8"


def _dedupe_results(results):
    deduped = []
    seen = {}
    for item in results:
        video_hash = item.get("provider_payload", {}).get("hash")
        if not video_hash:
            continue
        existing = seen.get(video_hash)
        if existing is not None:
            # Preserve MT/AI provenance discovered in catalog rows when the
            # hash lookup won deduplication without author metadata.
            if item.get("machine_translated"):
                existing["machine_translated"] = True
            if item.get("ai_translated"):
                existing["ai_translated"] = True
            continue
        seen[video_hash] = item
        deduped.append(item)
    deduped.sort(key=lambda item: item["score"], reverse=True)
    return deduped


def _alpha3_for_language(language):
    if not isinstance(language, dict):
        return None
    alpha3 = (language.get("alpha3") or "").lower()
    if alpha3:
        return alpha3
    return "pol" if (language.get("alpha2") or "").lower() == "pl" else None


def _is_not_found(body):
    return bytes(body or b"")[:4] == b"NPc0"


def _is_html_body(body):
    head = bytes(body or b"")[:512].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml")) or b"<html" in head


def _extract_label(value, label):
    value = html.unescape(value or "")
    pattern = re.compile(rf"<b>\s*{re.escape(label)}\s*:\s*</b>\s*(?P<value>.*?)(?:<|\(|$)", re.I | re.S)
    match = pattern.search(value)
    return _clean_text(match.group("value")) if match else ""


def _is_machine_author(author):
    normalized = _normalize(author)
    return normalized in _MACHINE_AUTHORS


def _author_translation_flags(author):
    """Return ``(machine_translated, ai_translated)`` for a NapiProjekt author.

    Leaves ``brak`` (Polish for none/missing) and unknown human authors unflagged.
    """
    normalized = _normalize(author).replace("ł", "l")
    if not normalized or normalized == "brak":
        return False, False
    tokens = set(normalized.split())
    if (
        normalized in _AI_EXACT_AUTHORS
        or bool(tokens & _AI_AUTHOR_TOKENS)
        or "tlumaczenie ai" in normalized
        or "tlumaczenie si" in normalized
        or re.search(r"\bgpt\s*\d", normalized)
    ):
        return False, True
    if (
        normalized in _MT_EXACT_AUTHORS
        or bool(tokens & _MT_AUTHOR_TOKENS)
        or "google translate" in normalized
        or "tlumaczenie maszynowe" in normalized
    ):
        return True, False
    return False, False


def _looks_like_real_name(author):
    author = _clean_text(author)
    if re.match(r"^[^\W\d_]+(?:[-'][^\W\d_]+)?\s+[^\W\d_]+", author, re.UNICODE):
        return True
    return len(re.findall(r"[A-ZĄĆĘŁŃÓŚŹŻ]", author)) >= 2 and re.search(r"[a-ząćęłńóśźż]", author) is not None


def _same_title(left, right):
    return _normalize_title(left) == _normalize_title(right)


def _normalize_title(value):
    value = re.sub(r"\(\d{4}\)", "", str(value or ""))
    return _normalize(value)


def _normalize(value):
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _TITLE_RE.sub(" ", folded.lower()).strip()


def _clean_text(value):
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def _decode(body):
    if isinstance(body, str):
        return body
    for encoding in ("utf-8", "cp1250", "latin-1"):
        try:
            return bytes(body or b"").decode(encoding)
        except UnicodeDecodeError:
            continue
    return bytes(body or b"").decode("utf-8", errors="replace")


def _stable_id(video_hash, source):
    digest = _hashlib.sha1(f"{video_hash}:{source}".encode("utf-8")).hexdigest()[:16]
    return f"napiprojekt-{digest}"
