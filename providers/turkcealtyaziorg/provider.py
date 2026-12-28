"""TurkceAltyazi.org provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from html.parser import HTMLParser
from http.cookies import SimpleCookie

try:
    import cloudscraper
except ImportError:  # pragma: no cover, dependency is declared in provider.json
    cloudscraper = None

import ua_generator
from ua_generator.options import Options


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "turkcealtyaziorg"
BASE_URL = "https://turkcealtyazi.org"
DOWNLOAD_URL = f"{BASE_URL}/ind"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
HTTP_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_FLARESOLVERR_BYTES = 8 * 1024 * 1024
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 60000
MAX_FLARESOLVERR_TIMEOUT_MS = 60000
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
SUPPORTED_LANGUAGE_CODES = {"tur", "eng"}
# Delimited SxxExx token tolerating a separator between the season and episode
# parts (S01E02, S01.E02, S01 E02, S01-E02). The \b guards keep "e02" from
# matching inside "e020" and stop the season digits bleeding into a longer run.
_SXXEYY_RE = re.compile(r"\bs0*(?P<season>\d{1,2})[\s._-]*e0*(?P<episode>\d{1,3})\b", re.I)
_META_REFRESH_RE = re.compile(
    r"""<meta\s+http-equiv=["']refresh["']\s+content=["'](?P<delay>\d+);\s*url=(?P<url>[^"']+)["']""",
    re.I,
)
_ANUBIS_CHALLENGE_OPEN_RE = re.compile(
    r"""<script\s+id=["']anubis_challenge["'][^<>]*>""",
    re.I,
)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.I | re.ASCII)

CLASS_MAP = {
    "cps c1": "DVDRip",
    "cps c2": "HDRip",
    "cps c3": "TVRip",
    "rps r1": "HD",
    "rps r2": "DVDRip",
    "rps r3": "DVDScr",
    "rps r4": "R5",
    "rps r5": "CAM",
    "rps r6": "WEBRip",
    "rps r7": "BDRip",
    "rps r8": "WEB-DL",
    "rps r9": "HDRip",
    "rps r10": "HDTS",
    "rps r12": "BluRay",
    "rip1": "DVDRip",
    "rip2": "DVDScr",
    "rip3": "WEBRip",
    "rip4": "BDRip",
    "rip5": "BRRip",
    "rip6": "CAM",
    "rip7": "HD",
    "rip8": "R5",
    "rip9": "WEB-DL",
    "rip10": "HDRip",
    "rip11": "HDTS",
}
LANGUAGE_CLASSES = {
    "flagtr": "tur",
    "flagen": "eng",
    "flages": "spa",
    "flagfr": "fra",
    "flagger": "deu",
    "flagita": "ita",
}
ALPHA3_TO_ALPHA2 = {
    "tur": "tr",
    "eng": "en",
    "spa": "es",
    "fra": "fr",
    "deu": "de",
    "ita": "it",
}


class HttpResponse:
    def __init__(self, status, body, headers, url=""):
        self.status = int(status)
        self.body = body or b""
        self.headers = dict(headers or {})
        self.url = url


class _MissingCloudscraper:
    @staticmethod
    def create_scraper(**kwargs):
        raise RuntimeError("TurkceAltyazi.org ai-cloudscraper dependency is not installed")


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


def _create_cloudscraper_session(user_agent=DEFAULT_USER_AGENT):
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


class TurkceAltyaziOrgProvider:
    def __init__(self):
        self._user_agent = _new_user_agent()
        self._helper_user_agent = ""
        self._access_checked = False
        self._last_request_at = 0.0
        self._session = None

    def search(self, video, languages, config):
        video = video or {}
        imdb_id = _video_imdb_id(video)
        if not imdb_id:
            return []
        requested = _requested_languages(languages)
        if not requested:
            return []
        config = dict(config or {})
        cookies = _parse_cookies(config)
        self._ensure_access(config, cookies)
        search_url = f"{BASE_URL}/find.php?{urllib.parse.urlencode({'cat': 'sub', 'find': imdb_id})}"
        response = self._http_get(search_url, self._headers(config), cookies, timeout=HTTP_TIMEOUT_SECONDS, config=config)
        _raise_for_status(response, "TurkceAltyazi search")
        if _is_not_found(response.body):
            return []
        entries = parse_search_page(response.body, video)
        results = []
        for entry in entries:
            if entry["language"] not in requested:
                continue
            if video.get("kind") == "episode" and not _episode_entry_matches(entry, video):
                continue
            results.append(_candidate(entry, video))
        return results

    def download(self, provider_payload, language, config):
        del language
        payload = provider_payload or {}
        page_url = payload.get("page_url")
        if not page_url:
            raise ValueError("turkcealtyaziorg download requires page_url")
        page_url = _require_ta_url(page_url)
        config = dict(config or {})
        cookies = _parse_cookies(config)
        headers = self._headers(config)
        page_response = self._http_get(page_url, headers, cookies, timeout=HTTP_TIMEOUT_SECONDS, config=config)
        _raise_for_status(page_response, "TurkceAltyazi download page")
        form = parse_download_form(page_response.body)
        post_headers = dict(headers)
        post_headers["Referer"] = page_url
        archive_response = self._http_post(DOWNLOAD_URL, form, post_headers, cookies, timeout=10, config=config)
        _raise_for_status(archive_response, "TurkceAltyazi archive download")
        return _download_payload(archive_response.body, payload, page_url)

    def _ensure_access(self, config, cookies):
        if self._access_checked:
            return
        response = self._http_get(
            BASE_URL,
            self._headers(config),
            cookies,
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=False,
            config=config,
        )
        _raise_for_status(response, "TurkceAltyazi access check")
        self._access_checked = True

    def _headers(self, config):
        configured_user_agent = str((config or {}).get("user_agent") or "").strip()
        if configured_user_agent and not self._helper_user_agent and configured_user_agent != self._user_agent:
            self._user_agent = configured_user_agent
            if self._session is not None and hasattr(self._session, "close"):
                self._session.close()
            self._session = None
        user_agent = self._helper_user_agent or configured_user_agent or self._user_agent
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": BASE_URL,
            "User-Agent": user_agent,
        }

    def _get_session(self):
        if self._session is None:
            user_agent = self._helper_user_agent or self._user_agent
            self._session = _create_cloudscraper_session(user_agent)
            self._session.headers.update({"User-Agent": user_agent})
        return self._session

    def _http_get(self, url, headers, cookies, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=True, config=None):
        return self._http_request(
            "GET",
            url,
            headers,
            cookies,
            timeout=timeout,
            allow_redirects=allow_redirects,
            config=config,
        )

    def _http_post(self, url, data, headers, cookies, timeout=HTTP_TIMEOUT_SECONDS, config=None):
        return self._http_request("POST", url, headers, cookies, data=data, timeout=timeout, config=config)

    def _http_request(
        self,
        method,
        url,
        headers,
        cookies,
        data=None,
        timeout=HTTP_TIMEOUT_SECONDS,
        allow_redirects=True,
        config=None,
    ):
        self._apply_delay(config)
        response = self._send(method, url, headers, cookies, data, timeout, allow_redirects, config)
        if is_anubis_challenge(response.url, response.status) or _has_anubis_challenge_body(response.body):
            solved = solve_anubis_challenge(self._get_session(), response.url, url, timeout=timeout)
            if not solved:
                raise PermissionError("TurkceAltyazi Anubis challenge could not be solved")
            response = self._send(method, url, headers, cookies, data, timeout, allow_redirects, config)
        if _is_cloudflare_challenge(response) and _flaresolverr_url(config):
            fallback = self._fallback_to_flaresolverr(url, config, method=method, data=data)
            if isinstance(fallback, HttpResponse) and not _is_cloudflare_challenge(fallback):
                # The solver already rendered the page after the challenge, so
                # its body is the answer. A direct retry would keep failing:
                # cf_clearance is bound to the solving client's IP and TLS
                # fingerprint, which this host cannot reproduce.
                response = fallback
            else:
                solved_names = fallback if not isinstance(fallback, HttpResponse) else set()
                retry_headers = dict(headers or {})
                retry_headers["User-Agent"] = self._get_session().headers.get("User-Agent", self._user_agent)
                # Drop any per-request cookies FlareSolverr just refreshed so the
                # stale configured values cannot mask the freshly solved session
                # cookies during the retry.
                retry_cookies = {
                    name: value
                    for name, value in (cookies or {}).items()
                    if name not in solved_names
                }
                response = self._send(method, url, retry_headers, retry_cookies or None, data, timeout, allow_redirects, config)
        return response

    def _send(self, method, url, headers, cookies, data, timeout, allow_redirects, config=None):
        cur_url = _require_ta_url(url)
        cur_method = method
        cur_data = data
        session = self._get_session()
        req_headers = dict(headers or {})
        req_cookies = cookies or None
        req_proxies = _proxies_for(config)
        for _hop in range(6):
            try:
                if callable(getattr(session, "request", None)):
                    raw = session.request(
                        cur_method,
                        cur_url,
                        data=cur_data if cur_method == "POST" else None,
                        headers=req_headers,
                        cookies=req_cookies,
                        timeout=timeout,
                        allow_redirects=False,
                        stream=True,
                        proxies=req_proxies,
                    )
                elif cur_method == "POST":
                    raw = session.post(cur_url, data=cur_data, headers=req_headers, cookies=req_cookies, timeout=timeout, allow_redirects=False, proxies=req_proxies)
                else:
                    raw = session.get(cur_url, headers=req_headers, cookies=req_cookies, timeout=timeout, allow_redirects=False, proxies=req_proxies)
            except Exception as exc:
                raise RuntimeError(f"TurkceAltyazi request failed: {exc}") from exc
            resp = _session_response(raw)
            location = next((v for k, v in resp.headers.items() if str(k).lower() == "location"), None)
            if not allow_redirects or resp.status not in {301, 302, 303, 307, 308} or not location:
                return resp
            cur_url = _require_ta_url(urllib.parse.urljoin(cur_url, str(location)))
            if resp.status in {301, 302, 303}:
                cur_method = "GET"
                cur_data = None
        raise RuntimeError("TurkceAltyazi exceeded maximum redirect hops")

    def _apply_delay(self, config):
        delay_ms = _config_int((config or {}).get("request_delay_ms")) or 0
        if delay_ms <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        wait_for = delay_ms / 1000 - elapsed
        if wait_for > 0:
            time.sleep(wait_for)
        self._last_request_at = time.monotonic()

    def _fallback_to_flaresolverr(self, url, config, method="GET", data=None):
        endpoint = _flaresolverr_url(config)
        if not endpoint:
            return set()
        max_timeout = _flaresolverr_timeout_ms(config)
        payload = {"cmd": "request.get", "url": url, "maxTimeout": max_timeout}
        if method == "POST":
            payload["cmd"] = "request.post"
            payload["postData"] = urllib.parse.urlencode(data or {})
        response_data = self._post_flaresolverr(endpoint, payload, timeout=max(max_timeout / 1000 + 5, 15))
        solution = response_data.get("solution") if isinstance(response_data, dict) else None
        solution = solution if isinstance(solution, dict) else {}
        injected = self._inject_solution(solution)
        solved_body = solution.get("response")
        if isinstance(solved_body, str) and solved_body:
            return HttpResponse(
                solution.get("status") or 200,
                solved_body.encode("utf-8"),
                dict(solution.get("headers") or {}),
                str(solution.get("url") or url),
            )
        return injected

    def _post_flaresolverr(self, url, payload, timeout):
        target = str(url or "").strip()
        if not _http_endpoint_ok(target):
            raise PermissionError("TurkceAltyazi FlareSolverr URL must use http or https")
        request = urllib.request.Request(
            target,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": self._helper_user_agent or self._user_agent},
            method="POST",
        )
        try:
            with urllib.request.build_opener(_SolverHttpRedirect()).open(request, timeout=timeout) as resp:
                raw = resp.read(MAX_FLARESOLVERR_BYTES + 1)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise PermissionError(f"TurkceAltyazi FlareSolverr request failed: HTTP {code}") from exc
        except urllib.error.URLError as exc:
            raise PermissionError(f"TurkceAltyazi FlareSolverr request failed: {exc.reason}") from exc
        if len(raw) > MAX_FLARESOLVERR_BYTES:
            raise PermissionError("TurkceAltyazi FlareSolverr response exceeded size limit")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PermissionError("TurkceAltyazi FlareSolverr returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise PermissionError("TurkceAltyazi FlareSolverr returned unexpected JSON shape")
        if data.get("status") == "error":
            raise PermissionError(f"TurkceAltyazi FlareSolverr error: {data.get('message') or 'unknown error'}")
        return data

    def _inject_solution(self, solution):
        session = self._get_session()
        user_agent = solution.get("userAgent")
        if user_agent and user_agent != session.headers.get("User-Agent"):
            replacement = _create_cloudscraper_session(user_agent)
            replacement.cookies.update(session.cookies)
            self._session = replacement
            if replacement is not session and hasattr(session, "close"):
                session.close()
            session = replacement
        if user_agent:
            self._helper_user_agent = user_agent
            session.headers["User-Agent"] = user_agent
        injected = set()
        for cookie in solution.get("cookies") or []:
            if not isinstance(cookie, dict):
                continue
            name = cookie.get("name")
            value = cookie.get("value")
            if not name or value is None:
                continue
            session.cookies.set(
                name,
                value,
                domain=cookie.get("domain") or ".turkcealtyazi.org",
                path=cookie.get("path") or "/",
            )
            injected.add(name)
        return injected


def _parse_cookies(config):
    value = str((config or {}).get("cookies") or "").strip()
    if not value:
        return {}
    cookie = SimpleCookie()
    cookie.load(value)
    return {key: morsel.value for key, morsel in cookie.items()}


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
    challenge = data.get("challenge") or {}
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


ANUBIS_MAX_POW_DIFFICULTY = 8
ANUBIS_MAX_POW_ITERATIONS = 5_000_000
ANUBIS_MAX_POW_SECONDS = 15.0
ANUBIS_MAX_DELAY_SECONDS = 10.0


def _solve_pow(random_data, difficulty, deadline=None, max_iterations=ANUBIS_MAX_POW_ITERATIONS):
    try:
        target = int(difficulty)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid Anubis proof-of-work difficulty") from exc
    if target < 0 or target > ANUBIS_MAX_POW_DIFFICULTY:
        raise ValueError(f"Anubis proof-of-work difficulty {target} exceeds cap {ANUBIS_MAX_POW_DIFFICULTY}")
    if deadline is None:
        deadline = time.monotonic() + ANUBIS_MAX_POW_SECONDS
    prefix = "0" * target
    nonce = 0
    while True:
        if nonce >= max_iterations:
            raise TimeoutError("Anubis proof-of-work iteration limit exceeded")
        if time.monotonic() >= deadline:
            raise TimeoutError("Anubis proof-of-work timed out")
        digest = hashlib.sha256(f"{random_data}{nonce}".encode("utf-8")).hexdigest()
        if digest.startswith(prefix):
            return nonce, digest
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
    challenge_page_url = _require_ta_url(challenge_url if challenge_url.startswith("http") else base + challenge_url)
    started = time.monotonic()
    pow_deadline = started + min(max(float(timeout or HTTP_TIMEOUT_SECONDS), 0.1), ANUBIS_MAX_POW_SECONDS)

    response = session.get(challenge_page_url, timeout=(10, timeout), allow_redirects=False)
    try:
        challenge = _extract_anubis_challenge(getattr(response, "text", ""))
    finally:
        if hasattr(response, "close"):
            response.close()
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
        solved = session.get(redirect_url, timeout=(10, timeout), allow_redirects=False)
        try:
            if solved.cookies:
                session.cookies.update(solved.cookies)
        finally:
            if hasattr(solved, "close"):
                solved.close()
    elif method == "preact":
        result, delay = _solve_preact(challenge["randomData"], challenge["difficulty"])
        if delay > 0:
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
        if solved.cookies:
            session.cookies.update(solved.cookies)
    else:
        nonce, digest = _solve_pow(challenge["randomData"], challenge["difficulty"], deadline=pow_deadline)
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
        if solved.cookies:
            session.cookies.update(solved.cookies)

    cookies = {}
    for cookie in session.cookies:
        if "anubis" in cookie.name.lower() or cookie.name == "PHPSESSID":
            cookies[cookie.name] = cookie.value
    return cookies or None


def _http_endpoint_ok(url):
    p = urllib.parse.urlsplit(url)
    return p.scheme.lower() in ("http", "https") and bool(p.hostname)


class _SolverHttpRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        if not _http_endpoint_ok(dest):
            if fp is not None:
                fp.close()
            raise PermissionError("TurkceAltyazi FlareSolverr redirect uses disallowed scheme")
        return super().redirect_request(req, fp, code, msg, headers, dest)


def _require_ta_url(url):
    text = str(url or "").strip()
    parts = urllib.parse.urlsplit(text)
    host = parts.netloc.lower().removesuffix(":443")
    if parts.scheme.lower() != "https" or not (host == "turkcealtyazi.org" or host.endswith(".turkcealtyazi.org")) or not all(c.isalnum() or c in ".-" for c in host):
        raise ValueError("turkcealtyaziorg URL must use https://turkcealtyazi.org")
    return text


def _session_response(response):
    try:
        iter_content = getattr(response, "iter_content", None)
        if callable(iter_content):
            chunks = []
            total = 0
            for chunk in iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise ValueError("turkcealtyaziorg response exceeded size limit")
                chunks.append(chunk)
            body = b"".join(chunks)
        else:
            body = getattr(response, "content", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("turkcealtyaziorg response exceeded size limit")
        headers = dict(getattr(response, "headers", {}) or {})
        return HttpResponse(getattr(response, "status_code", 200), body, headers, getattr(response, "url", ""))
    finally:
        if hasattr(response, "close"):
            response.close()


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    configured = _config_int((config or {}).get("flaresolverr_timeout_ms")) or DEFAULT_FLARESOLVERR_TIMEOUT_MS
    return max(1000, min(configured, MAX_FLARESOLVERR_TIMEOUT_MS))


def _proxies_for(config):
    """Optional HTTP(S) proxy for every turkcealtyazi.org request.

    Egressing through a region the site does not challenge avoids Cloudflare
    blocks entirely - including archive downloads, which page-based solvers
    cannot return because the site delivers them as browser file downloads.
    """
    proxy_url = str((config or {}).get("proxy_url") or "").strip()
    if not proxy_url:
        return None
    if not _http_endpoint_ok(proxy_url):
        raise ValueError("TurkceAltyazi proxy_url must use http or https")
    return {"http": proxy_url, "https": proxy_url}


def _config_int(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _requested_languages(languages):
    return {
        str(item.get("alpha3")).lower()
        for item in languages or []
        if isinstance(item, dict) and str(item.get("alpha3")).lower() in SUPPORTED_LANGUAGE_CODES
    }


def _video_imdb_id(video):
    value = video.get("series_imdb_id") if video.get("kind") == "episode" else video.get("imdb_id")
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    if text.startswith("tt"):
        text = text[2:]
    return text if text.isdigit() else None


def _raise_for_status(response, context):
    if _is_cloudflare_challenge(response):
        raise PermissionError(
            "TurkceAltyazi is presenting a Cloudflare challenge; configure FlareSolverr URL or matching cookies and User-Agent"
        )
    if response.status >= 400:
        raise RuntimeError(f"{context} failed with HTTP {response.status}")


def _is_cloudflare_challenge(response):
    headers = {str(key).lower(): str(value).lower() for key, value in (response.headers or {}).items()}
    body = (response.body or b"").decode("utf-8", "ignore").lower()
    if headers.get("cf-mitigated") == "challenge":
        return True
    markers = ("just a moment", "challenges.cloudflare.com", "challenge-platform", "_cf_chl_opt")
    return response.status in {403, 429, 503} and any(marker in body for marker in markers)


def _is_not_found(body):
    root = _parse_html(body)
    for meta in root.descendants("meta"):
        if meta.attrs.get("name") == "description" and "404 Error" in meta.attrs.get("content", ""):
            return True
    return False


def parse_search_page(body, video):
    root = _parse_html(body)
    entries = []
    seen = set()
    kind = (video or {}).get("kind")
    for node in root.descendants("div"):
        if not _looks_like_search_entry(node):
            continue
        if any(_looks_like_search_entry(child) for child in node.children if child.tag == "div"):
            continue
        classes = set(node.classes())
        if kind == "episode":
            season = int((video or {}).get("season") or 0)
            if "altsonsez1" in classes and f"sezon_{season}" not in classes:
                continue
        elif "altsonsez1" in classes:
            continue
        entry = _parse_entry(node, video)
        if entry is None or entry["page_url"] in seen:
            continue
        seen.add(entry["page_url"])
        entries.append(entry)
    return [entry for entry in entries if entry is not None]


def _looks_like_search_entry(node):
    return (
        node.first_descendant("div", {"alisim"}) is not None
        and node.first_descendant("div", {"aldil"}) is not None
        and node.first_descendant("div", {"ripdiv"}) is not None
    )


def _parse_entry(node, video):
    raw_link = (node.first_link() or "").strip()
    language = _entry_language(node)
    if not raw_link or not language:
        return None
    page_link = urllib.parse.urljoin(BASE_URL, raw_link)
    try:
        _require_ta_url(page_link)
    except ValueError:
        return None
    season = None
    episode = None
    is_pack = False
    if (video or {}).get("kind") == "episode":
        alcd = node.first_descendant("div", {"alcd"})
        values = [item.text() for item in alcd.descendants("b")] if alcd else []
        if len(values) >= 2:
            season = _int_or_none(values[0])
            episode = _int_or_none(values[1])
            if episode is None:
                is_pack = True
                episode = _int_or_none((video or {}).get("episode"))
    ripdiv = node.first_descendant("div", {"ripdiv"})
    release_info = _release_info(ripdiv)
    uploader = _uploader(node)
    return {
        "page_url": page_link,
        "language": language,
        "release_info": release_info,
        "uploader": uploader,
        "hearing_impaired": bool(ripdiv and ripdiv.first_descendant("img", attrs={"src": "/images/isitme.png"})),
        "season": season,
        "episode": episode,
        "is_pack": is_pack,
    }


def _entry_language(node):
    aldil = node.first_descendant("div", {"aldil"})
    span = aldil.first_descendant("span") if aldil else None
    if span is None:
        return None
    for class_name in span.classes():
        if class_name in LANGUAGE_CLASSES:
            return LANGUAGE_CLASSES[class_name]
    return None


def _release_info(ripdiv):
    if ripdiv is None:
        return ""
    values = []
    for span in ripdiv.descendants("span"):
        mapped = CLASS_MAP.get(" ".join(span.classes()))
        if mapped:
            values.append(mapped)
    values.extend(item.strip() for item in ripdiv.own_text().split("/") if item.strip())
    seen = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return ",".join(seen)


def _uploader(node):
    container = node.first_descendant("div", {"alcevirmen"})
    if container is None:
        return None
    text = container.text().strip()
    if text:
        return text
    span = container.first_descendant("span")
    if span is not None:
        return CLASS_MAP.get(" ".join(span.classes()))
    return None


def _episode_entry_matches(entry, video):
    season = _int_or_none(video.get("season"))
    episode = _int_or_none(video.get("episode"))
    return entry.get("season") == season and (entry.get("is_pack") or entry.get("episode") == episode)


def _candidate(entry, video):
    matches = ["series", "season", "series_imdb_id"] if video.get("kind") == "episode" else ["imdb_id"]
    if video.get("kind") == "episode" and not entry.get("is_pack"):
        matches.append("episode")
    release_group = str(video.get("release_group") or "").lower()
    if release_group and release_group in entry["release_info"].lower():
        matches.append("release_group")
    score = min(100, 20 * len(matches))
    filename = entry["page_url"].rstrip("/").split("/")[-1] or "turkcealtyaziorg.zip"
    if not filename.lower().endswith((".zip", ".rar", ".srt")):
        filename = f"{filename}.zip"
    return {
        "provider": PROVIDER_ID,
        "id": _result_id(entry),
        "language": {
            "alpha3": entry["language"],
            "alpha2": ALPHA3_TO_ALPHA2.get(entry["language"], ""),
            "hi": bool(entry["hearing_impaired"]),
            "forced": False,
        },
        "release_info": entry["release_info"],
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": bool(entry["hearing_impaired"]),
        "page_link": entry["page_url"],
        "display": {
            "source": "turkcealtyazi.org",
            "release": entry["release_info"],
            "uploader": entry["uploader"],
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "page_url": entry["page_url"],
            "release_info": entry["release_info"],
            "filename": filename,
            "season": entry.get("season"),
            "episode": entry.get("episode"),
            "is_pack": bool(entry.get("is_pack")),
        },
    }


def _result_id(entry):
    value = entry["page_url"]
    if entry.get("season") is not None and entry.get("episode") is not None:
        value += f"-s{int(entry['season']):02d}e{int(entry['episode']):02d}"
    return value


def parse_download_form(body):
    root = _parse_html(body)
    values = {}
    for item in root.descendants("input"):
        name = item.attrs.get("name")
        if name in {"idid", "altid", "sidid"}:
            values[name] = item.attrs.get("value", "")
    missing = {"idid", "altid", "sidid"} - set(values)
    if missing:
        raise RuntimeError("TurkceAltyazi download page did not include required form fields")
    return {"idid": values["idid"], "altid": values["altid"], "sidid": values["sidid"]}


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class _Node:
    def __init__(self, tag="", attrs=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children = []
        self.data = []

    def append(self, child):
        self.children.append(child)

    def classes(self):
        return str(self.attrs.get("class") or "").split()

    def text(self):
        parts = list(self.data)
        for child in self.children:
            parts.append(child.text())
        return " ".join(" ".join(parts).split())

    def own_text(self):
        return " ".join(" ".join(self.data).split())

    def first_descendant(self, tag, classes=None, attrs=None):
        classes = set(classes or [])
        attrs = dict(attrs or {})
        for child in self.children:
            if child.tag == tag and classes.issubset(set(child.classes())) and _attrs_match(child, attrs):
                return child
            found = child.first_descendant(tag, classes, attrs)
            if found is not None:
                return found
        return None

    def descendants(self, tag):
        found = []
        for child in self.children:
            if child.tag == tag:
                found.append(child)
            found.extend(child.descendants(tag))
        return found

    def first_link(self):
        link = self.first_descendant("a")
        return link.attrs.get("href") if link is not None else None


def _attrs_match(node, attrs):
    for key, value in attrs.items():
        if node.attrs.get(key) != value:
            return False
    return True


class _TreeBuilder(HTMLParser):
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag.lower(), attrs)
        self.stack[-1].append(node)
        if tag.lower() not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag):
        wanted = tag.lower()
        if wanted in self.VOID_TAGS:
            return
        if not any(node.tag == wanted for node in self.stack[1:]):
            return
        while len(self.stack) > 1:
            node = self.stack.pop()
            if node.tag == wanted:
                return

    def handle_data(self, data):
        text = html.unescape(data).strip()
        if text:
            self.stack[-1].data.append(text)


def _parse_html(body):
    parser = _TreeBuilder()
    parser.feed((body or b"").decode("utf-8", "ignore") if isinstance(body, bytes) else str(body or ""))
    return parser.root


def _download_payload(body, payload, page_url):
    payload = payload or {}
    # Reject broken responses up front: the download endpoint can answer with an
    # empty stream or an HTML/error page that would otherwise look successful.
    if not body or not body.strip():
        raise ValueError("turkcealtyaziorg downloaded empty subtitle")
    if _is_html_body(body):
        raise ValueError("turkcealtyaziorg returned an HTML/error page instead of a subtitle")
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back
        # to the host, which lists it, picks the member, and detects encoding. The
        # worker no longer extracts or guesses an encoding. When we can cheaply list
        # a zip and a single member uniquely matches the requested season+episode we
        # pin it (a season pack repeats an episode number across seasons, which the
        # host's episode-only pick cannot disambiguate); otherwise (rar, single
        # member, or no confident winner) we defer to host-side episode selection.
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_zip_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            archive["episode"] = _int_or_none(payload.get("episode"))
        return archive
    # Direct, non-archive subtitle body.
    filename = payload.get("filename") or page_url
    return _content_payload(_normalize_line_endings(body), _format_from_filename(filename))


def _is_archive_body(body):
    raw = body or b""
    return _is_rar_archive(raw) or raw.startswith(b"7z\xbc\xaf\x27\x1c") or zipfile.is_zipfile(io.BytesIO(raw))


def _select_zip_member(body, payload):
    # Pin the zip member matching the requested season+episode. Listing only, no
    # extraction or decoding: the host reads the named member (an exact namelist
    # match that hard-fails on mismatch) and runs chardet. Returns None for rar/7z
    # (not stdlib-listable), a single member (nothing to disambiguate), or when no
    # single member uniquely matches, so the caller falls back to host-side episode
    # selection (which fails loudly on a true no-match instead of mis-picking).
    payload = payload or {}
    raw = body or b""
    if _is_rar_archive(raw) or raw.startswith(b"7z\xbc\xaf\x27\x1c") or not zipfile.is_zipfile(io.BytesIO(raw)):
        return None
    season = _int_or_none(payload.get("season"))
    episode = _int_or_none(payload.get("episode"))
    if season is None or episode is None:
        # Movies (and rows without a parsed episode) have nothing to disambiguate
        # by; defer so the host applies its own member-by-episode heuristics.
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        all_members = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and _subtitle_extension(name)
            and not name.rsplit("/", 1)[-1].startswith(".")
        ]
    if len(all_members) < 2:
        return None  # a lone member: the host's episode pick already lands here
    members = [
        name
        for name in all_members
        if "forced" not in re.split(r"[^a-z0-9]+", name.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower())
    ]
    matches = [name for name in members if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    # Zero matches (pinning would hard-fail), or several members that all carry the
    # same SxxExx marker (cannot tell them apart): defer to host episode selection.
    return None


def _member_has_episode(name, season, episode):
    # Match the season+episode as delimited tokens, tolerating a separator between
    # the season and episode parts (S01E02, S01.E02, S01 E02, S01-E02), an NxNN
    # form (1x02), and a contiguous "{season}{episode:02d}" code (e.g. 102). The
    # SxxExx/NxNN forms anchor on s/x so a digit guard suffices; the bare numeric
    # code needs a full alphanumeric boundary so "720" (S07E20) cannot match the
    # "720p" in a release name and "264" cannot match the "x264" in a codec tag.
    text = str(name or "").lower()
    if _SXXEYY_RE.search(text):
        for match in _SXXEYY_RE.finditer(text):
            if _int_or_none(match.group("season")) == season and _int_or_none(match.group("episode")) == episode:
                return True
        return False
    if re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", text):
        return True
    return bool(re.search(rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])", text))


def _is_rar_archive(body):
    return bool(body) and (body or b"").startswith(b"Rar!\x1a\x07")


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


def _subtitle_extension(name):
    lower = str(name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower.endswith(extension):
            return extension.lstrip(".")
    return None


def _format_from_filename(filename):
    return _subtitle_extension(urllib.parse.urlparse(str(filename)).path) or "srt"


def _normalize_line_endings(body):
    return body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _content_payload(body, fmt):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a
    # worker guess (especially latin-1, which never fails to decode) only
    # reintroduces mojibake. Leave encoding unset and let the host normalize.
    if not body:
        raise ValueError("turkcealtyaziorg downloaded empty subtitle")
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
