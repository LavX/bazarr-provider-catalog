"""LegendasDivx provider for the Bazarr+ Provider Hub catalog.

legendasdivx.pt sits behind Cloudflare and behind a phpBB login, so the plugin
drives it through ai-cloudscraper (the catalog's anti-bot HTTP convention) with
an optional FlareSolverr fallback, and it keeps one scraper for the worker's
lifetime because the PHP session cookie set at login is what makes search and
download work at all.

Two things this file deliberately does NOT do:

* It never decompresses a response body. cloudscraper advertises brotli and gzip
  and the HTTP stack has already decoded the body by the time `content` is read.
  Decompressing again is the exact bug that was removed from the built-in
  provider's session, and it is the most likely way to break this plugin.
* It never extracts an archive. A zip or rar comes back to the host as raw bytes
  (Provider Hub v1.1+), and the host lists the members and calls
  `select_archive_member` so this worker can still pick the right episode
  without an extraction library and without shelling out.
"""

import base64
import hashlib
import html
import io
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import Cookie, CookieJar

try:
    import cloudscraper
except ImportError:  # pragma: no cover, dependency is declared in provider.json
    cloudscraper = None

import ua_generator
from ua_generator.options import Options


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "legendasdivx"
BASE_URL = "https://www.legendasdivx.pt"
LOGIN_URL = f"{BASE_URL}/forum/ucp.php?mode=login"
SEARCH_URL = f"{BASE_URL}/modules.php"
HTTP_TIMEOUT_SECONDS = 30
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_HELPER_BYTES = 8 * 1024 * 1024
# The site's real ceiling is 150 searches a day; stop short of it so a search
# never trips the block that follows.
SAFE_SEARCH_LIMIT = 145
MAX_PAGES = 6
RESULTS_PER_PAGE = 10
# Widest hyphenated episode range a member name may expand into, so a malformed
# name cannot turn into a set of hundreds of episodes.
MAX_EPISODE_RANGE = 100
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".smi", ".mpl")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BazarrProviderHub"
)
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 25000
DEFAULT_CAPTCHA_SOLVER_TIMEOUT_MS = 30000
CLOUDFLARE_STATUS_CODES = {403, 429, 503}
# Challenge-specific markers only: Cloudflare's generic error template (an
# ordinary 403 access-denied or 503 outage page) contains cf-error-details
# too, and misreading those as challenges swallows the site's real errors
# behind a pointless solve.
# "Attention Required! | Cloudflare" is deliberately absent: that is the WAF
# block page (error 1020 and friends), which no solver clears; treating it as
# a challenge turns an IP block into a misleading FlareSolverr error.
CLOUDFLARE_BODY_MARKERS = (
    "just a moment",
    "cf-challenge",
    "cf_chl_opt",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
)
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}

# phpBB names its cookies after the board prefix. u == 1 is the anonymous user,
# which is what a rejected login leaves behind, so a 200 response on its own
# proves nothing about being logged in.
COOKIE_DOMAIN = ".legendasdivx.pt"
# The user and session cookies are matched by shape rather than by the board
# prefix: the prefix is site configuration, and a change to it must not silently
# turn "logged in" into "no user cookie found, so accept anything".
_PHPBB_USER_COOKIE_RE = re.compile(r"^phpbb3?_.+_u$", re.I)
_PHPBB_SESSION_COOKIE_RE = re.compile(r"^(?:phpsessid|phpbb3?_.+_sid)$", re.I)
# Cookies that are the login session. Everything else in the jar, the
# Cloudflare clearance above all, survives a re-login: it is expensive to get
# back and has nothing to do with whether the credentials are still good.
SESSION_COOKIE_PREFIXES = ("phpbb3_", "phpsessid")
ANONYMOUS_USER_ID = "1"
# Punctuation the site puts between a bold title and the rest of the header. The
# long dashes go in by codepoint so this source file stays pure ASCII.
TITLE_TRIM_CHARS = " -:" + chr(0x2013) + chr(0x2014)

LANGUAGES = {
    "por": {"alpha2": "pt", "country_alpha2": None, "filter_id": "28"},
    "por-BR": {"alpha2": "pt", "country_alpha2": "BR", "filter_id": "29"},
}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# Block-level markup the site uses to break a description into lines. The line
# structure matters: extract_release_info scores the description line by line,
# so collapsing it to one line would make this plugin and the built-in disagree.
_LINE_BREAK_RE = re.compile(r"<\s*br\s*/?>|</\s*(?:p|div|li|tr)\s*>", re.I)
_LINE_WS_RE = re.compile(r"[^\S\n]+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_INPUT_RE = re.compile(r"<input\b(?P<attrs>[^>]*)>", re.I | re.S)
_ATTR_RE = re.compile(
    r"""(?<![A-Za-z0-9_.:-])([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)
_SUB_BOX_SPLIT_RE = re.compile(r"<div\b[^>]*class=['\"][^'\"]*\bsub_box\b[^'\"]*['\"][^>]*>", re.I)
_HITS_RE = re.compile(r"<th[^>]*>\s*Hits:\s*</th>\s*<td[^>]*>(?P<value>.*?)</td>", re.I | re.S)
_FPS_RE = re.compile(r"<th[^>]*>\s*Frame\s*Rate:\s*</th>\s*<td[^>]*>(?P<value>.*?)</td>", re.I | re.S)
_LANG_CELL_RE = re.compile(r"<th[^>]*>\s*Idioma:\s*</th>\s*<td[^>]*>(?P<value>.*?)</td>", re.I | re.S)
_DESC_RE = re.compile(
    r"<td\b[^>]*class=['\"][^'\"]*\btd_desc\b[^'\"]*['\"][^>]*>(?P<value>.*?)</td>",
    re.I | re.S,
)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_CLASS_ATTR_RE = re.compile(r"""\bclass\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_HREF_ATTR_RE = re.compile(r"""\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_SUB_DOWNLOAD_TOKEN_RE = re.compile(r"\bsub_download\b", re.I)
_HEADER_RE = re.compile(
    r"<div\b[^>]*class=['\"][^'\"]*\bsub_header\b[^'\"]*['\"][^>]*>(?P<body>.*?)</div>",
    re.I | re.S,
)
_BOLD_RE = re.compile(r"<b\b[^>]*>(?P<body>.*?)</b>", re.I | re.S)
_ANCHOR_TEXT_RE = re.compile(r"<a\b[^>]*>(?P<body>.*?)</a>", re.I | re.S)
_YEAR_RE = re.compile(r"\((?P<year>\d{4})\)")
_SEARCH_COUNT_RE = re.compile(r"<!--\s*pesquisas:\s*(?P<count>\d+)\s*-->", re.I)
_PAGER_PAREN_RE = re.compile(r"\(([^()]+)\)")
_SXXEYY_RE = re.compile(r"\bs0*(?P<season>\d{1,2})\s*e0*(?P<episode>\d{1,3})\b", re.I)
# "S01E01" has no word boundary after the season number, so the season token
# ends at "not another digit" instead.
_SEASON_ONLY_RE = re.compile(r"\bs0*(?P<season>\d{1,2})(?!\d)", re.I)
_RECAPTCHA_KEY_RES = (
    re.compile(r"g-recaptcha\b[^>]*\bdata-sitekey=[\"'](?P<key>[^\"']+)[\"']", re.I),
    re.compile(r"data-sitekey=[\"'](?P<key>[^\"']+)[\"'][^>]*\bg-recaptcha\b", re.I),
    re.compile(r"grecaptcha\.execute\([\"'](?P<key>[^\"']+)[\"']", re.I),
)
_HCAPTCHA_KEY_RES = (
    re.compile(r"h-captcha\b[^>]*\bdata-sitekey=[\"'](?P<key>[^\"']+)[\"']", re.I),
    re.compile(r"data-sitekey=[\"'](?P<key>[^\"']+)[\"'][^>]*\bh-captcha\b", re.I),
    re.compile(r"hcaptcha\.execute\([\"'](?P<key>[^\"']+)[\"']", re.I),
)
# The site's IP-block notice, not the bare word: "bloqueado" is ordinary
# Portuguese and turns up in uploader descriptions, where it must not abort a
# whole search as an account-level block.
_IP_BLOCK_RE = re.compile(
    r"\bips?\b.{0,40}?\bbloquead[oa]s?\b|\bbloquead[oa]s?\b.{0,40}?\bips?\b", re.I
)
_CONTENT_DISPOSITION_RE = re.compile(
    r"filename\*?=(?:utf-8\'\')?[\"\']?(?P<name>[^\"\';]+)", re.I
)
_MICRODVD_RE = re.compile(rb"^\{\d+\}\{\d+\}")
_RAR4_MAGIC = b"Rar!\x1a\x07\x00"
_RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
_SEVEN_ZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
_FORCED_TAG_RE = re.compile(r"(?:^|[._\-\s\[(])forced(?:subs?)?(?:$|[._\-\s\])])", re.I)

# Release tags that are pure digits once the name is split on punctuation. They
# have to go before a bare number in an archive member can be read as an episode,
# or "Show.1080p.H.264.srt" would look like it names episode 264.
_RELEASE_NOISE_RE = re.compile(
    r"\b\d{3,4}[ip]\b"
    r"|\b[xh]\.?\s?26[45]\b"
    r"|\bhevc\b|\bavc\b|\bxvid\b|\bdivx\b|\bvp9\b|\bav1\b"
    r"|\b(?:e?ac3|ddp?|dts(?:\W?hd)?(?:\W?ma)?|aac|flac|truehd|opus)\W?\d(?:\W?\d)?\b"
    r"|\b\d{1,2}\W?bit\b"
    r"|\b(?:19|20)\d{2}\b"
    r"|\bmp3\b|\bmp4\b|\bx?\d{2,4}kbps\b"
    r"|\bh\W?26[45]\b"
    # A numbered part, disc or volume is not an episode. Without this a member
    # called "Show.Part.2.srt" claims episode two and is rejected for every other
    # episode, where the built-in reads it as stating nothing at all.
    r"|\b(?:parte?|cd|disc[oa]?|dvd|vol(?:ume)?)\W?\d{1,2}\b",
    re.I,
)
# What may follow an episode number: end of token, or the "E" of the next episode.
# Anything else alphanumeric means the digits were part of something else, which
# is what stops "S01E01.1080p" from reading as a second episode 108.
_EPISODE_END = r"(?![0-9])(?![a-df-z])(?!e(?![0-9]))"
_EXPLICIT_EPISODE_RE = re.compile(
    r"\bs0*(?P<season>\d{1,2})\s*(?:[._\-]\s*)?e0*(?P<episode>\d{1,3})" + _EPISODE_END
    # A continuation is another E token, or a bare number behind a real separator
    # so the compact "S01E01-03" range is covered too.
    + r"(?P<extra>(?:\s*[-_.]\s*e?0*\d{1,3}" + _EPISODE_END
    + r"|\s*e0*\d{1,3}" + _EPISODE_END + r")*)",
    re.I,
)
_EXPLICIT_XFORM_RE = re.compile(r"\b(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})\b", re.I)
_EXPLICIT_EPISODE_ONLY_RE = re.compile(
    r"\b(?:e|ep|episode|epis\w?dio)\.?\s*0*(?P<episode>\d{1,3})\b", re.I
)
_EXTRA_EPISODE_RE = re.compile(
    r"(?:(?P<sep>[-_.])\s*)?(?:e0*|(?<!\d)0*)(?P<episode>\d{1,3})" + _EPISODE_END, re.I
)
_SEASON_WORD_RE = re.compile(r"\b(?:s|season|temporada)\.?\s*0*(?P<season>\d{1,2})\b", re.I)
_BARE_NUMBER_RE = re.compile(r"(?<![0-9a-zA-Z])(?P<number>\d{1,4})(?![0-9a-zA-Z])")


class AuthenticationError(PermissionError):
    """Credentials were rejected, or the session is not an authenticated one."""


class CloudflareBlockedError(RuntimeError):
    """Cloudflare answered with a challenge that could not be cleared."""


class SearchLimitReached(RuntimeError):
    """The site's daily search counter is at the safe cap."""


class DownloadLimitExceeded(RuntimeError):
    """The account's daily download quota is spent."""


class IPAddressBlocked(RuntimeError):
    """The site says this IP is blocked."""


class HttpResponse:
    def __init__(self, status, body, headers=None, url=""):
        self.status = int(status)
        self.body = body or b""
        self.headers = dict(headers or {})
        self.url = url or ""


class LegendasDivxProvider:
    def __init__(self):
        self._user_agent = _new_user_agent()
        self._authenticated = False
        self._scraper = None
        self._scraper_initialized = False
        self._cookie_jar = None
        self._flaresolverr_cookies = {}
        self._flaresolverr_user_agent = ""

    # ----------------------------------------------------------------- hub API

    def search(self, video, languages, config):
        video = dict(video or {})
        if video.get("kind") not in {"movie", "episode"}:
            return []
        requested = _requested_languages(languages)
        if not requested:
            return []
        config = dict(config or {})
        self._ensure_authenticated(config)

        results = []
        seen = set()
        skip_wrong_fps = bool(config.get("skip_wrong_fps", False))
        for language_code in requested:
            language_hits = 0
            for search_url in build_search_urls(video, language_code):
                if not search_url:
                    continue
                response = self._get_search_response(search_url, config)
                _assert_search_available(response)
                rows = parse_search_results(response.body)
                rows.extend(self._load_more_pages(search_url, response.body, config))
                for item in rows:
                    if item["language"] != language_code:
                        continue
                    if skip_wrong_fps and _fps_mismatch(video.get("fps"), item.get("frame_rate")):
                        continue
                    key = (item["lid"], item["language"])
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append(_candidate(video, item))
                    language_hits += 1
                if language_hits:
                    break
        return sorted(results, key=lambda row: (-row["score"], -_safe_int(row["display"].get("hits"), 0)))

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        page_link = payload.get("page_link")
        if not page_link:
            raise ValueError("legendasdivx download requires page_link")
        page_link = _validate_site_url(page_link)
        config = dict(config or {})
        self._ensure_authenticated(config)
        _sleep(config)
        response = self._download_get(page_link, config)
        if response.status in REDIRECT_STATUS_CODES:
            # Redirected to the login page: the PHP session expired under a reused
            # worker. Drop it, log in again, and retry once.
            self._reset_session()
            self._ensure_authenticated(config)
            _sleep(config)
            response = self._download_get(page_link, config)
        if response.status in REDIRECT_STATUS_CODES:
            raise AuthenticationError(
                "LegendasDivx download redirected to the login page, the session is not authenticated"
            )
        _raise_for_status(response, "LegendasDivx download")
        _assert_download_allowed(response)
        return _download_payload(response.body, payload, response.headers, response.url)

    def select_archive_member(self, provider_payload, language, members, config):
        """Pick the archive member for the wanted episode.

        The host lists the archive (zip and rar alike) and calls this back, which
        is the only way a stdlib-only worker can resolve a season pack inside a
        rar. Tri-state: pin a member, defer to the host's own episode pick, or
        reject. Rejecting is what "no subtitle" looks like; handing back an
        arbitrary member is how a subtitle for the wrong episode gets written to
        the library and marks the episode done with no error anywhere.
        """
        del language, config
        member, decision = pick_archive_member(members, provider_payload or {})
        return {"member": member, "decision": decision}

    # ------------------------------------------------------------ orchestration

    def _download_get(self, page_link, config):
        return self._http_get(
            page_link, config=config, referer=f"{BASE_URL}/index.php", allow_redirects=False
        )

    def _get_search_response(self, search_url, config):
        _sleep(config)
        response = self._http_get(
            search_url, config=config, referer=f"{BASE_URL}/index.php", allow_redirects=False
        )
        if response.status in REDIRECT_STATUS_CODES:
            self._reset_session()
            self._ensure_authenticated(config)
            _sleep(config)
            response = self._http_get(
                search_url, config=config, referer=f"{BASE_URL}/index.php", allow_redirects=False
            )
            if response.status in REDIRECT_STATUS_CODES:
                # Still at the login page after logging in again. _raise_for_status
                # accepts a 302, so without this the redirect body parses as an
                # empty result page and the search silently returns nothing.
                raise AuthenticationError(
                    "LegendasDivx search redirected to the login page, the session is not authenticated"
                )
        _raise_for_status(response, "LegendasDivx search")
        return response

    def _load_more_pages(self, search_url, first_body, config):
        total = _page_count(first_body)
        if total <= 1:
            return []
        rows = []
        for page in range(2, total + 1):
            _sleep(config)
            response = self._http_get(
                f"{search_url}&page={page}", config=config, referer=search_url, allow_redirects=False
            )
            if response.status in REDIRECT_STATUS_CODES:
                self._reset_session()
                self._ensure_authenticated(config)
                _sleep(config)
                response = self._http_get(
                    f"{search_url}&page={page}", config=config, referer=search_url, allow_redirects=False
                )
                if response.status in REDIRECT_STATUS_CODES:
                    raise AuthenticationError(
                        "LegendasDivx search page redirected to the login page, the session is "
                        "not authenticated"
                    )
            _raise_for_status(response, "LegendasDivx search page")
            _assert_search_available(response)
            rows.extend(parse_search_results(response.body))
        return rows

    # ------------------------------------------------------------------- login

    def _ensure_authenticated(self, config):
        if self._authenticated:
            return
        username = str(config.get("username") or "").strip()
        password = str(config.get("password") or "")
        if not username or not password:
            raise AuthenticationError("LegendasDivx username and password are required")

        response = self._http_get(LOGIN_URL, config=config, referer=f"{BASE_URL}/index.php")
        _raise_for_status(response, "LegendasDivx login page")
        login_text = _decode_html(response.body)
        data = parse_login_inputs(login_text)
        data.update({"username": username, "password": password})
        data.setdefault("login", "Login")

        kind, site_key = _captcha_challenge(login_text)
        if kind:
            token = self._captcha_response(site_key, LOGIN_URL, config)
            if not token:
                raise AuthenticationError(
                    "LegendasDivx asked for a captcha on the login form. Set captcha_solver_url "
                    "(plus captcha_solver_token if the solver needs one) or captcha_response in the "
                    "provider settings."
                )
            # The field name is the captcha's, not a guess: an hCaptcha token
            # submitted as g-recaptcha-response is simply discarded by the form.
            if kind == "hcaptcha":
                data["h-captcha-response"] = token
            else:
                data["g-recaptcha-response"] = token
                data["recaptcha_response"] = token

        _sleep(config)
        response = self._http_post(
            LOGIN_URL, data, config=config, referer=LOGIN_URL, allow_redirects=False
        )
        if response.status >= 400:
            _raise_for_status(response, "LegendasDivx login")

        # The login POST answers 200 whether or not the credentials were accepted,
        # so the session cookies are what decides. phpBB leaves the anonymous user
        # id behind on a rejected login, and no session id at all when the board
        # refused to start a session.
        cookies = self.session_cookies()
        user_id = _phpbb_user_id(cookies)
        session_id = _phpbb_session_id(cookies)
        # A session id on its own proves nothing: phpBB hands one to anonymous
        # visitors too. Only a cookie naming a real user id says we are logged in.
        if not user_id or user_id == ANONYMOUS_USER_ID or not session_id:
            raise AuthenticationError(
                "LegendasDivx did not return an authenticated session, check your credentials"
            )
        self._authenticated = True

    def _reset_session(self):
        """Forget the login so the next call logs in again.

        The scraper itself is kept. Its Cloudflare clearance is unrelated to
        whether the phpBB session expired, and re-solving the challenge for every
        expired login would be a needless round of work against the site.
        """
        self._authenticated = False
        self._flaresolverr_cookies = {}
        for jar in (getattr(self._scraper, "cookies", None), self._cookie_jar):
            if jar is None:
                continue
            try:
                stale = [cookie for cookie in jar if _is_session_cookie(cookie.name)]
                for cookie in stale:
                    jar.clear(cookie.domain, cookie.path, cookie.name)
            except Exception:  # pragma: no cover, defensive against jar shapes
                continue

    def session_cookies(self):
        """Every cookie the current session holds, name to value."""
        # The FlareSolverr cache seeds the map and the live jars override it:
        # a solve is also installed into the live jar, so anything only the
        # cache still holds is a leftover (an anonymous login page solved
        # before the real login POST succeeded) and must not veto the jar's
        # authenticated values.
        cookies = dict(self._flaresolverr_cookies)
        scraper = self._scraper
        if scraper is not None:
            try:
                cookies.update({cookie.name: cookie.value for cookie in scraper.cookies})
            except Exception:  # pragma: no cover, defensive against jar shapes
                pass
        if self._cookie_jar is not None:
            for cookie in self._cookie_jar:
                cookies[cookie.name] = cookie.value
        return cookies

    def _captcha_response(self, site_key, page_url, config):
        if config.get("captcha_response"):
            return str(config["captcha_response"])
        solver_url = str(config.get("captcha_solver_url") or "").strip()
        if not solver_url:
            return None
        origin = _validate_service_url(solver_url, "legendasdivx captcha_solver_url")
        payload = {"site_key": site_key or "", "site_url": page_url, "provider": PROVIDER_ID}
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        token = str(config.get("captcha_solver_token") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        timeout = max(
            1, _safe_int(config.get("captcha_solver_timeout_ms"), DEFAULT_CAPTCHA_SOLVER_TIMEOUT_MS) / 1000
        )
        request = urllib.request.Request(
            solver_url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        opener = urllib.request.build_opener(_SameOriginRedirect(origin))
        try:
            with opener.open(request, timeout=timeout) as response:
                body = _read_bounded(response, MAX_HELPER_BYTES, "legendasdivx captcha solver")
        except urllib.error.HTTPError as error:
            error.close()
            raise
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("legendasdivx captcha solver returned invalid JSON") from error
        if not isinstance(parsed, dict):
            raise ValueError("legendasdivx captcha solver returned invalid JSON")
        return next(
            (
                str(parsed[k])
                for k in ("response", "token", "captcha_response", "gRecaptchaResponse", "g-recaptcha-response")
                if parsed.get(k)
            ),
            None,
        )

    # -------------------------------------------------------------------- HTTP

    def _http_get(self, url, config=None, referer=None, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=True):
        return self._request("GET", url, None, config, referer, timeout, allow_redirects)

    def _http_post(
        self, url, data, config=None, referer=None, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=True
    ):
        return self._request("POST", url, data or {}, config, referer, timeout, allow_redirects)

    def _request(self, method, url, data, config, referer, timeout, allow_redirects):
        url = _validate_site_url(url)
        headers = _browser_headers(referer, self._flaresolverr_user_agent or self._user_agent)
        scraper = self._get_scraper()
        if scraper is not None:
            if data is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            current_url = url
            current_method = method
            current_data = data
            for hop in range(6):
                try:
                    response = scraper.request(
                        current_method, current_url, data=current_data, headers=headers,
                        timeout=timeout, allow_redirects=False,
                    )
                except Exception as error:
                    if _flaresolverr_url(config) and _is_cloudflare_exception(error):
                        return self._flaresolverr_request(method, url, data, config)
                    raise
                resp_headers = _response_headers(getattr(response, "headers", None))
                status_code = getattr(response, "status_code", 0)
                if allow_redirects and status_code in REDIRECT_STATUS_CODES and hop < 5:
                    location = next(
                        (v for k, v in resp_headers.items() if k.lower() == "location"), ""
                    )
                    if location:
                        current_url = _validate_site_url(urllib.parse.urljoin(current_url, location))
                        if status_code in {301, 302, 303}:
                            current_method = "GET"
                            current_data = None
                        continue
                # response.content is already decoded: urllib3 unwraps gzip, deflate and
                # brotli before requests hands it over. Decompressing it here on the
                # strength of the Content-Encoding header is a double decode, and that
                # is precisely the failure that was removed from the built-in provider.
                body = getattr(response, "content", None)
                if body is None:
                    body = str(getattr(response, "text", "")).encode("utf-8")
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("legendasdivx response exceeded size limit")
                result = HttpResponse(
                    status_code,
                    body,
                    resp_headers,
                    str(getattr(response, "url", current_url) or current_url),
                )
                if _is_cloudflare_challenge(result.status, result.headers, result.body):
                    if _flaresolverr_url(config):
                        return self._flaresolverr_request(method, url, data, config)
                    raise CloudflareBlockedError(
                        "LegendasDivx hit a Cloudflare block and no FlareSolverr URL is configured"
                    )
                return result
        return self._raw_request(method, url, data, headers, timeout, allow_redirects, config)

    def _raw_request(self, method, url, data, headers, timeout, allow_redirects, config):
        """stdlib fallback for an environment without ai-cloudscraper installed.

        It keeps a cookie jar so the login session still survives across calls; it
        cannot clear a Cloudflare challenge, which is what FlareSolverr is for.
        """
        url = _validate_site_url(url)
        body = urllib.parse.urlencode(data or {}).encode("utf-8") if data is not None else None
        request_headers = dict(headers)
        if body is not None:
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
        opener = self._get_opener(allow_redirects)
        try:
            with opener.open(request, timeout=timeout) as response:
                result = HttpResponse(
                    response.status,
                    _read_bounded(response, MAX_DOWNLOAD_BYTES, "legendasdivx"),
                    _response_headers(response.headers),
                    response.url,
                )
        except urllib.error.HTTPError as error:
            try:
                err_body = error.read(MAX_HELPER_BYTES + 1)[:MAX_HELPER_BYTES]
                result = HttpResponse(error.code, err_body, _response_headers(error.headers), url)
            finally:
                error.close()
        if _is_cloudflare_challenge(result.status, result.headers, result.body):
            if _flaresolverr_url(config):
                return self._flaresolverr_request(method, url, data, config)
            raise CloudflareBlockedError(
                "LegendasDivx hit a Cloudflare block and no FlareSolverr URL is configured"
            )
        return result

    def _get_opener(self, allow_redirects):
        if self._cookie_jar is None:
            self._cookie_jar = CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self._cookie_jar)]
        handlers.append(_SiteRedirect() if allow_redirects else _NoRedirect())
        return urllib.request.build_opener(*handlers)

    def _flaresolverr_request(self, method, url, data, config):
        """Replay the challenged request through FlareSolverr, method and body intact.

        Replaying a POST as a GET would throw the form away. On the login form
        that means the credentials never reach the site, the solved page is read
        as the login response, and no authenticated cookies exist, so configuring
        FlareSolverr could never recover from a challenge on the login submission.
        FlareSolverr posts a urlencoded body, which is what this site's forms are.
        """
        endpoint = _flaresolverr_url(config)
        if not endpoint:
            raise CloudflareBlockedError(
                "LegendasDivx hit a Cloudflare block and no FlareSolverr URL is configured"
            )
        origin = _validate_service_url(endpoint, "legendasdivx flaresolverr_url")
        url = _validate_site_url(url)
        timeout_ms = _flaresolverr_timeout_ms(config)
        payload = {"cmd": "request.get", "url": url, "maxTimeout": timeout_ms}
        if str(method).upper() == "POST":
            payload["cmd"] = "request.post"
            payload["postData"] = urllib.parse.urlencode(data or {})
        cookies = self.session_cookies()
        if cookies:
            payload["cookies"] = [{"name": name, "value": value} for name, value in cookies.items()]
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(_SameOriginRedirect(origin))
        try:
            with opener.open(request, timeout=timeout_ms / 1000 + 2) as response:
                raw = _read_bounded(response, MAX_DOWNLOAD_BYTES, "legendasdivx FlareSolverr")
        except urllib.error.HTTPError as error:
            error.close()
            raise CloudflareBlockedError(f"LegendasDivx FlareSolverr request failed: {error}") from error
        except Exception as error:
            raise CloudflareBlockedError(f"LegendasDivx FlareSolverr request failed: {error}") from error
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CloudflareBlockedError("LegendasDivx FlareSolverr returned invalid JSON") from error
        if not isinstance(parsed, dict):
            raise CloudflareBlockedError("LegendasDivx FlareSolverr returned invalid JSON")
        if parsed.get("status") not in (None, "ok"):
            raise CloudflareBlockedError(
                f"LegendasDivx {parsed.get('message') or 'FlareSolverr did not solve the challenge'}"
            )
        solution = parsed.get("solution")
        if not isinstance(solution, dict):
            solution = {}
        text = solution.get("response")
        if text is None:
            raise CloudflareBlockedError("LegendasDivx FlareSolverr response had no page body")
        body = text if isinstance(text, bytes) else str(text).encode("utf-8")
        status = _safe_int(solution.get("status"), 200)
        if _is_cloudflare_challenge(status, solution.get("headers") or {}, body):
            raise CloudflareBlockedError("LegendasDivx FlareSolverr response is still a Cloudflare block")
        self._store_flaresolverr_solution(solution)
        solved_url = str(solution.get("url") or url)
        if _is_login_url(solved_url) and not _is_login_url(url):
            # FlareSolverr's browser follows redirects, so an expired session comes
            # back as a 200 on the login page and the 3xx the callers key
            # reauthentication off is gone. Without this a search parses the login
            # page as zero results and a download fails as HTML.
            return HttpResponse(302, body, solution.get("headers") or {}, solved_url)
        return HttpResponse(status, body, solution.get("headers") or {}, solved_url)

    def _store_flaresolverr_solution(self, solution):
        user_agent = solution.get("userAgent")
        if user_agent:
            if self._scraper is not None and user_agent != self._user_agent:
                old_scraper = self._scraper
                replacement = _create_cloudscraper(user_agent)
                if replacement is not None:
                    replacement.cookies.update(old_scraper.cookies)
                self._scraper = replacement
                if replacement is not old_scraper and hasattr(old_scraper, "close"):
                    old_scraper.close()
            self._user_agent = user_agent
            self._flaresolverr_user_agent = user_agent
        for cookie in solution.get("cookies") or []:
            name = cookie.get("name")
            value = cookie.get("value")
            if not name or value is None:
                continue
            self._flaresolverr_cookies[name] = value
            if self._scraper is not None:
                try:
                    self._scraper.cookies.set(name, value, domain=COOKIE_DOMAIN)
                except Exception:  # pragma: no cover, defensive against jar shapes
                    pass
            else:
                # The stdlib fallback sends cookies from its jar and nowhere else,
                # so a login solved through FlareSolverr has to land there or the
                # next unchallenged request goes out anonymous.
                if self._cookie_jar is None:
                    self._cookie_jar = CookieJar()
                self._cookie_jar.set_cookie(_jar_cookie(name, value))

    def _get_scraper(self):
        if not self._scraper_initialized:
            self._scraper = _create_cloudscraper(self._flaresolverr_user_agent or self._user_agent)
            self._scraper_initialized = True
        return self._scraper


def _validate_site_url(url):
    p = urllib.parse.urlsplit(str(url or ""))
    if p.scheme.lower() != "https" or p.netloc.lower() not in {
        "legendasdivx.pt", "www.legendasdivx.pt", "legendasdivx.pt:443", "www.legendasdivx.pt:443"
    }:
        raise ValueError("legendasdivx URL must use https://www.legendasdivx.pt")
    return str(url)


def _validate_service_url(url, label):
    p = urllib.parse.urlsplit(str(url or ""))
    sch = p.scheme.lower()
    if sch not in ("http", "https") or not p.hostname:
        raise ValueError(f"{label} must use http or https")
    return (sch, p.hostname.lower(), p.port or (443 if sch == "https" else 80))


def _read_bounded(stream, limit, label):
    chunk = stream.read(limit + 1)
    if len(chunk) > limit:
        raise ValueError(f"{label} response exceeded size limit")
    return chunk


class _SiteRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _validate_site_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin):
        self._origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            origin = _validate_service_url(resolved, "legendasdivx redirect")
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        if origin != self._origin:
            if fp is not None:
                fp.close()
            raise ValueError("legendasdivx service redirect crossed origin")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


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
    if cloudscraper is None:
        return None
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
        fallback = dict(options)
        fallback.pop("enable_cookie_persistence", None)
        return _close_replaced_adapters(cloudscraper.create_scraper(**fallback))


def _is_session_cookie(name):
    lowered = str(name or "").lower()
    return any(lowered.startswith(prefix) for prefix in SESSION_COOKIE_PREFIXES)


def _browser_headers(referer=None, user_agent=""):
    headers = {
        "User-Agent": user_agent or USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "pt-PT,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Origin": BASE_URL,
    }
    if referer:
        headers["Referer"] = referer
    return headers


# ----------------------------------------------------------------- URL building


def build_search_urls(video, language_code):
    if language_code not in LANGUAGES:
        return []
    kind = (video or {}).get("kind")
    if kind == "movie":
        return [url for url in [_build_movie_search_url(video, language_code)] if url]
    if kind == "episode":
        return _build_episode_search_urls(video, language_code)
    return []


def _build_movie_search_url(video, language_code):
    query = str((video or {}).get("imdb_id") or (video or {}).get("title") or "").strip()
    if not query:
        return ""
    params = [
        ("name", "Downloads"),
        ("file", "jz"),
        ("d_op", "search"),
        ("op", "_jz00"),
        ("query", query),
        ("form_cat", LANGUAGES[language_code]["filter_id"]),
        ("temporada", ""),
        ("episodio", ""),
        ("imdb", ""),
    ]
    return f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"


def _build_episode_search_urls(video, language_code):
    season = _safe_int((video or {}).get("season"), None)
    episode = _safe_int((video or {}).get("episode"), None)
    if season is None or episode is None:
        return []
    series_imdb_id = str((video or {}).get("series_imdb_id") or "").strip()
    if series_imdb_id:
        # The backend filters by series id here, which is why the episode branch
        # of derive_matches can claim series/season/episode without re-proving it.
        params = [
            ("name", "Downloads"),
            ("file", "jz"),
            ("d_op", "jz_00"),
            ("op", ""),
            ("query", ""),
            ("faz", "pesquisa_episodio"),
            ("idioma", LANGUAGES[language_code]["filter_id"]),
            ("temporada", str(season)),
            ("episodio", str(episode)),
            ("imdb", series_imdb_id.removeprefix("tt")),
        ]
        return [f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"]

    series = str((video or {}).get("series") or "").strip()
    if not series:
        return []
    # Precise first, then the season-pack shape the built-in falls back to.
    queries = [f'"{series}" S{season:02d}E{episode:02d}', f'"{series}" S{season:02d}']
    urls = []
    for query in queries:
        params = [
            ("name", "Downloads"),
            ("file", "jz"),
            ("d_op", "search"),
            ("op", "_jz00"),
            ("query", query.lower()),
            ("form_cat", LANGUAGES[language_code]["filter_id"]),
            ("temporada", str(season)),
            ("episodio", str(episode)),
            ("imdb", ""),
        ]
        urls.append(f"{SEARCH_URL}?{urllib.parse.urlencode(params)}")
    return urls


# --------------------------------------------------------------------- parsing


def parse_login_inputs(body):
    values = {}
    for match in _INPUT_RE.finditer(_decode_html(body)):
        attrs = _attrs(match.group("attrs"))
        name = attrs.get("name")
        if name:
            values[name] = attrs.get("value", "")
    return values


def parse_search_results(body):
    text = _decode_html(body)
    rows = []
    for chunk in _SUB_BOX_SPLIT_RE.split(text)[1:]:
        item = _parse_sub_box(chunk)
        if item:
            rows.append(item)
    return rows


def _parse_sub_box(chunk):
    language = _language_from_chunk(chunk)
    if not language:
        return None
    page_link = _download_link(chunk)
    if not page_link:
        return None
    # The description cell is optional. Dropping the row when it is missing loses
    # a perfectly usable upload whose title and year the header already states,
    # and makes extract_release_info's empty-description fallback unreachable.
    description = _match_multiline_text(_DESC_RE, chunk)
    title, year, uploader = _parse_sub_header(chunk)
    return {
        "lid": _subtitle_id_from_url(page_link),
        "page_link": page_link,
        "language": language,
        "description": description,
        "title": title,
        "year": year,
        "hits": _safe_int(_match_text(_HITS_RE, chunk), 0),
        "frame_rate": _match_text(_FPS_RE, chunk),
        "uploader": uploader,
        "release_info": extract_release_info(title, year, description),
    }


def _parse_sub_header(chunk):
    """Title, year and uploader from the result header.

    The header states them; the description is free text an uploader typed. The
    built-in reads them here for exactly that reason, and inferring the title
    from the description instead is how an unrelated result claims a title match.
    """
    header = _HEADER_RE.search(chunk or "")
    if not header:
        return "", None, "anonymous"
    body = header.group("body")
    bold = _BOLD_RE.search(body)
    title = _strip_tags(bold.group("body")) if bold else ""
    year_match = _YEAR_RE.search(_strip_tags(body))
    year = _safe_int(year_match.group("year"), None) if year_match else None
    if title:
        # "The Matrix (1999)" inside the bold element: the year is not part of
        # the title, whichever side of the tag the site puts it on.
        title = _YEAR_RE.sub("", title).strip(TITLE_TRIM_CHARS).strip()
    anchor = _ANCHOR_TEXT_RE.search(body)
    uploader = (_strip_tags(anchor.group("body")) if anchor else "") or "anonymous"
    return title, year, uploader


# ------------------------------------------------------- release-name extraction
#
# clean_release_line and extract_release_info below are lifted verbatim from the
# built-in provider (custom_libs/subliminal_patch/providers/legendasdivx.py),
# whose author verified them against the live site. They are pure `re` and touch
# nothing outside this module, so copying them character for character is what
# makes the parity assertions in tests/test_legendasdivx.py meaningful: both
# implementations must produce the same release name for the same description.


def clean_release_line(text):
    # Separate glued keywords like versãoThe or releaseThe
    text = re.sub(r"(vers[aã]o|release|filme)([A-Z0-9])", r"\1 \2", text, flags=re.I)
    # Strip common Portuguese subtitle upload prefixes
    prefix_pattern = (
        r"^(legendas?\s*(anteriormente\s*)?(enviadas?\s*(por|pelo|do)?\s*[\w\d_]+\s*)?"
        r"|sincronizadas?|ressincronizadas?|sinc|sync|traduzidas?|ripadas?\s*(por\s*mim)?|ajustad[ao]s?|ajustei\s*(a\s*)?sincronia)?"
        r"\s*(do\s*dvd\.?|de\s*raiz\s*)?(para\s*(a|o|as|os)?\s*)?(vers[aã]o|release[s]?|filme|nomes?)?\s*[:\-–]?\s*"
    )
    return re.sub(prefix_pattern, "", text, flags=re.I).strip().strip("*").strip("`").strip()


def extract_release_info(title, year, desc):
    default_name = f"{title} ({year})" if year and title else (title or "")
    if not desc or desc.strip().lower() in (
        "não há descrição disponível",
        "nao ha descricao disponivel",
        "n/a",
        "none",
        "",
    ):
        return default_name

    lines = [line.strip().strip("*").strip("`") for line in desc.splitlines() if line.strip()]
    candidates = []
    release_re = re.compile(
        r"(2160p|1080p|720p|480p|4k|bluray|blu-ray|bdrip|brrip|web-dl|webdl|web-rip|webrip|web|dvdrip|dvd|hdtv|x264|x265|hevc|h\.264|h\.265|xvid|divx|remastered|proper|internal|repack)",
        re.I,
    )
    conversational_re = re.compile(
        r"^(legenda[s]?|ripada[s]?|enviada[s]?|postada[s]?|corrigido[s]?|feita[s]?|fiz\s|peguei\s|são\s|sao\s|não\s|nao\s|avisem|cumps|enjoy|obrigado|duração|duracao)",
        re.I,
    )

    release_token_re = re.compile(r"[\w.-]+")
    release_quality_re = re.compile(
        r"2160p|1080p|720p|480p|4k|bluray|blu-ray|bdrip|brrip|web-dl|webdl|dvdrip|dvd|x264|x265|hevc|xvid|divx",
        re.I,
    )

    for line in lines:
        cleaned = clean_release_line(line)
        if not cleaned:
            continue
        if release_re.search(cleaned):
            matched_token = None
            for token_match in release_token_re.finditer(cleaned):
                token = token_match.group(0)
                if len(token) > 1 and release_quality_re.search(token, 1):
                    matched_token = token
                    break
            if matched_token and len(matched_token) > 10:
                candidates.append(matched_token.strip("."))
            elif not conversational_re.search(cleaned) and len(cleaned) > 5:
                candidates.append(cleaned)
        elif title and title.lower() in cleaned.lower() and len(cleaned) > len(title) and not conversational_re.search(cleaned):
            candidates.append(cleaned)

    if candidates:
        def candidate_quality(cand):
            score = len(cand)
            if title and title.lower() in cand.lower():
                score += 100
            if "." in cand or "-" in cand:
                score += 50
            return score

        best = max(candidates, key=candidate_quality)
        return best

    return default_name


# ------------------------------------------------------------------ candidates


def _candidate(video, item):
    language = _language_payload(item["language"])
    matches = derive_matches(video, item)
    score = _score_from_matches(matches, item)
    release_info = item.get("release_info") or item["description"]
    suffix = "pt-br" if item["language"] == "por-BR" else language["alpha2"]
    filename = f"legendasdivx.{_slug(release_info)}.{suffix}.zip"
    payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "lid": item["lid"],
        "page_link": item["page_link"],
        "filename": filename,
        "language": item["language"],
        "release_info": release_info,
        "frame_rate": item.get("frame_rate"),
    }
    if (video or {}).get("kind") == "episode":
        # download() forwards these so select_archive_member can resolve a season
        # pack, and so the host's own picker has an episode to fall back on.
        payload["season"] = _safe_int(video.get("season"), None)
        payload["episode"] = _safe_int(video.get("episode"), None)
        payload["absolute_episode"] = _safe_int(video.get("absolute_episode"), None)
    return {
        "provider": PROVIDER_ID,
        "id": f"legendasdivx-{item['lid']}-{item['language']}",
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
        "page_link": item["page_link"],
        "display": {
            "source": "legendasdivx.pt",
            "release": release_info,
            "title": item.get("title") or "",
            "year": item.get("year"),
            "uploader": item.get("uploader") or "anonymous",
            "hits": item.get("hits", 0),
            "frame_rate": item.get("frame_rate"),
        },
        "provider_payload": payload,
    }


def derive_matches(video, item):
    video = video or {}
    description = item.get("description") or ""
    release_info = item.get("release_info") or ""
    header_title = item.get("title") or ""
    desc_tokens = set(_tokens(description))
    release_tokens = _release_tokens(description) | _release_tokens(release_info)
    matches = []

    if video.get("kind") == "movie":
        titles = [t for t in [video.get("title")] + list(video.get("alternative_titles") or []) if t]
        if any(_normalize(title) == _normalize(header_title) for title in titles) or any(
            _all_tokens_present(title, desc_tokens) for title in titles
        ):
            matches.append("title")
        if video.get("year") and (
            _safe_int(item.get("year"), None) == _safe_int(video.get("year"), None)
            or str(video.get("year")) in desc_tokens
        ):
            matches.append("year")
        # The movie search sends imdb='' , so nothing on the backend guarantees
        # this result is the right film. Claim the id only when the page carries
        # it: score.py expands a movie imdb_id match into title plus year, which
        # is most of the way to the default minimum score on its own.
        imdb_id = str(video.get("imdb_id") or "").lower()
        if imdb_id and imdb_id in description.lower():
            matches.append("imdb_id")
    elif video.get("kind") == "episode":
        if video.get("series_imdb_id"):
            # The search URL filtered on this series id, so the backend already
            # guaranteed the series, season and episode of every row it returned.
            matches.extend(["series", "series_imdb_id", "season", "episode"])
        else:
            names = [n for n in [video.get("series")] + list(video.get("alternative_series") or []) if n]
            if any(_normalize(name) == _normalize(header_title) for name in names) or any(
                _all_tokens_present(name, desc_tokens) for name in names
            ):
                matches.append("series")
            if _season_in_description(description, video.get("season")):
                matches.append("season")
            if _episode_in_description(description, video.get("season"), video.get("episode")):
                matches.append("episode")
        if video.get("year") and str(video.get("year")) in desc_tokens:
            matches.append("year")

    for key in ("source", "resolution", "video_codec", "audio_codec", "release_group"):
        value = video.get(key)
        if value and _contains_release_value(release_tokens, value):
            matches.append(key)
    if item.get("frame_rate") and video.get("fps") and not _fps_mismatch(video.get("fps"), item.get("frame_rate")):
        matches.append("fps")
    return _unique(matches)


def _score_from_matches(matches, item):
    score = 30
    weights = {
        "title": 20,
        "series": 20,
        "series_imdb_id": 20,
        "imdb_id": 20,
        "season": 10,
        "episode": 15,
        "year": 10,
        "release_group": 8,
        "source": 4,
        "resolution": 4,
        "video_codec": 3,
        "audio_codec": 3,
        "fps": 4,
    }
    for match in matches:
        score += weights.get(match, 0)
    hits = _safe_int(item.get("hits"), 0)
    if hits >= 100:
        score += 3
    elif hits >= 10:
        score += 1
    return min(score, 100)


# -------------------------------------------------------------------- download


def _download_payload(body, payload, headers=None, url=""):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError("legendasdivx download returned an empty body")
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+). The worker declares no archive
        # library and never shells out; the host lists the members and calls
        # select_archive_member so a season pack still resolves to the right episode.
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "select_member": True,
            "season": payload.get("season"),
            "episode": payload.get("episode"),
        }
    if _looks_like_html(body):
        raise ValueError("legendasdivx download returned an HTML page instead of a subtitle")
    return _content_payload(
        _normalize_line_endings(body), _direct_subtitle_format(body, headers, url, payload)
    )


def pick_archive_member(members, payload):
    """Resolve the archive member for the wanted episode.

    Returns (member, decision) where decision is pin, defer or reject.

    * No episode context (a movie, or a payload with nothing to match on): defer,
      because the host's own picker handles that case and this has nothing to add.
    * Episode context with a matching member: pin the best-scoring one.
    * Episode context with no matching member: reject. The built-in used to return
      an arbitrary member here, which silently wrote a subtitle for a different
      episode into the library and marked the episode done.
    """
    payload = payload or {}
    wants_forced = bool(payload.get("forced"))
    candidates = []
    for name in (members or []):
        norm = str(name or "").replace("\\", "/")
        parts = [part for part in norm.split("/") if part]
        if (
            not norm
            or norm.endswith("/")
            or not _subtitle_extension(norm)
            or any(part == "__MACOSX" or part.startswith(".") for part in parts)
        ):
            continue
        if not wants_forced and _is_forced_member(parts):
            continue
        candidates.append(name)
    if not candidates:
        return None, "reject"

    season = _safe_int(payload.get("season"), None)
    episode = _safe_int(payload.get("episode"), None)
    absolute = _safe_int(payload.get("absolute_episode"), None)
    if episode is None:
        return None, "defer"

    matching = [name for name in candidates if member_matches_episode(name, season, episode, absolute)]
    if not matching:
        return None, "reject"
    if len(matching) == 1:
        return matching[0], "pin"

    release_tokens = _release_tokens(payload.get("release_info"))

    def rank(name):
        score = 0
        if season is not None and re.search(
            # The same explicit spellings _EXPLICIT_EPISODE_RE and
            # _EXPLICIT_XFORM_RE accept: dotted, hyphenated, underscored and
            # 1x02 forms all earn the bonus, or release-token overlap can make
            # a generic member outrank an explicitly numbered one.
            rf"\b(?:s0*{season}\s*[._\- ]?\s*e0*{episode}|{season}x0*{episode})" + _EPISODE_END,
            _member_text(name),
            re.I,
        ):
            score += 120
        score += 4 * len(release_tokens & _release_tokens(name))
        return score

    # Sorted for the tie-break so "the best member" means something stable
    # whatever order the host listed the archive in.
    return max(sorted(matching), key=rank), "pin"


def member_matches_episode(name, season, episode, absolute=None):
    """False when an archive member's name contradicts the wanted episode.

    Matched against the member's full path inside the archive, not its basename:
    some packs put the episode in the directory and call every file the same
    thing, and matching the basename alone accepts every one of them.

    A name that states nothing about season or episode is not a contradiction,
    the same rule the built-in applies through guessit.
    """
    if episode is None:
        return True
    readings = _episode_readings(_member_text(name))
    if not readings:
        # The name says nothing about numbering, which is not a contradiction.
        return True
    for reading_season, reading_episodes, reading_absolutes in readings:
        if reading_season is not None and season is not None and reading_season != season:
            # An explicit season is a claim about season-relative numbering, so
            # Show.S01E14 is not the subtitle for S02E01 just because that
            # episode's absolute number happens to be 14.
            continue
        if episode in reading_episodes:
            return True
        if absolute is not None and absolute in reading_absolutes:
            return True
    return False


def _episode_readings(text):
    """Every (season, episodes) a normalised member name could be claiming.

    Each reading is (season, season-relative episodes, absolute numbers). A list,
    not one merged reading, because a bare number is genuinely ambiguous and the
    readings must not cross-contaminate: packs from this site name members
    "103 - Pilot.srt" (season one, episode three) while anime packs name them
    "One Piece - 310" (an absolute number). Merging those would let the season
    from one reading veto the episode from the other, which rejects every anime
    download. An empty list means the name states nothing at all.
    """
    readings = []

    for match in _EXPLICIT_EPISODE_RE.finditer(text):
        first = int(match.group("episode"))
        episodes = {first}
        previous = first
        for extra in _EXTRA_EPISODE_RE.finditer(match.group("extra") or ""):
            number = int(extra.group("episode"))
            if extra.group("sep") == "-" and previous < number <= previous + MAX_EPISODE_RANGE:
                # A hyphen is a range, so S01E01-03 covers episode two as well.
                # E-glued numbers are a list: S01E01E03 does not.
                episodes.update(range(previous, number + 1))
            else:
                episodes.add(number)
            previous = number
        readings.append((int(match.group("season")), episodes, set()))
    for match in _EXPLICIT_XFORM_RE.finditer(text):
        readings.append((int(match.group("season")), {int(match.group("episode"))}, set()))
    if readings:
        directory_seasons = _season_tokens(text.rsplit("/", 1)[0]) if "/" in text else set()
        if directory_seasons:
            consistent = [reading for reading in readings if reading[0] in directory_seasons]
            if not consistent:
                # The folder and the file name disagree about the season. One of
                # them is wrong and nothing in the name says which, so this member
                # answers for neither: a reading that can never match.
                return [(None, set(), set())]
            readings = consistent
        return readings

    season_match = _SEASON_WORD_RE.search(text)
    season_word = int(season_match.group("season")) if season_match else None
    for match in _EXPLICIT_EPISODE_ONLY_RE.finditer(text):
        readings.append((season_word, {int(match.group("episode"))}, set()))
    if readings:
        return readings

    # No explicit spelling. Strip the release tags that are pure digits once the
    # name is split on punctuation, and the season token itself: its number is a
    # season, not an episode, so leaving it in would let "Season 1/02.srt" pass for
    # episode one.
    bare = _RELEASE_NOISE_RE.sub(" ", _SEASON_WORD_RE.sub(" ", text))
    basename_start = bare.rfind("/") + 1
    for match in _BARE_NUMBER_RE.finditer(bare):
        number = int(match.group("number"))
        if number <= 0:
            continue
        # The compact season-plus-episode reading applies only to the number the
        # file name opens with, which is the shape this site's packs use:
        # "105 - Pilot.srt" is season one episode five. A number further along is
        # an absolute one ("[Group] Anime - 105 [720p].srt"), and reading that
        # compactly as well would let it answer for season one episode five too.
        compact = []
        if not bare[basename_start:match.start()].strip():
            for divisor in (100, 1000):
                if number >= divisor:
                    head, tail = divmod(number, divisor)
                    # A compact season must not contradict the season the path
                    # already states: "Season 2/105 - Pilot.srt" is not S01E05,
                    # the same folder-conflict rule the explicit spellings get.
                    if tail and (season_word is None or head == season_word):
                        compact.append((head, {tail}, set()))
        if compact:
            # It reads as season plus episode, so on its own the number can only
            # still be an absolute one. Letting it stand for a season-relative
            # episode as well would make "105 - Pilot.srt" answer a request for
            # episode 105 on top of the episode five it actually is.
            readings.append((season_word, set(), {number}))
            readings.extend(compact)
        else:
            # Under whatever season the path already stated: "Season 1/02.srt" is
            # season one episode two, and dropping that season would let it answer
            # a request for season two.
            readings.append((season_word, {number}, {number}))
    return readings


def _season_tokens(text):
    return {int(match.group("season")) for match in _SEASON_WORD_RE.finditer(text or "")}


# ---------------------------------------------------------------------- guards


def _assert_search_available(response):
    text = _decode_html(response.body)
    count = _search_count(text)
    if count is not None and count >= SAFE_SEARCH_LIMIT:
        raise SearchLimitReached("LegendasDivx: the daily search limit for this account has been reached")
    if _is_ip_blocked(text):
        raise IPAddressBlocked("LegendasDivx says this IP address is blocked")


def _assert_download_allowed(response):
    text = _normalize(_decode_html(response.body[:4096]))
    if "limite de downloads" in text and "atingido" in text:
        raise DownloadLimitExceeded("LegendasDivx daily download limit reached")


def _raise_for_status(response, context):
    if response.status < 400:
        return
    text = _decode_html(response.body)
    if _is_ip_blocked(text):
        raise IPAddressBlocked(f"{context}: LegendasDivx says this IP address is blocked")
    if response.status in {401, 403} and not _is_cloudflare_challenge(
        response.status, response.headers, response.body
    ):
        raise AuthenticationError(f"{context}: HTTP {response.status}")
    raise RuntimeError(f"{context}: HTTP {response.status}")


def _is_ip_blocked(text):
    return bool(_IP_BLOCK_RE.search(_normalize(text)))


def _is_cloudflare_challenge(status, headers, body):
    """True only for an actual challenge, not for anything Cloudflare proxied.

    A "Server: cloudflare" header says the response came through the proxy, not
    that it is a challenge: the site's own 403, 429 and 503 carry it too. Treating
    those as challenges swallows the authentication, quota, IP-block and outage
    errors before anything can classify them, and sends a pointless solve request
    when FlareSolverr is configured. The challenge announces itself either with
    cf-mitigated: challenge or in the body.
    """
    normalized = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    if normalized.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    if _safe_int(status, 0) not in CLOUDFLARE_STATUS_CODES:
        return False
    text = body.decode("utf-8", "ignore").lower() if isinstance(body, bytes) else str(body or "").lower()
    return any(marker in text for marker in CLOUDFLARE_BODY_MARKERS)


def _is_cloudflare_exception(error):
    name = type(error).__name__.lower()
    if "cloudflare" in name or "captcha" in name:
        return True
    return "cloudflare" in str(error).lower()


def _captcha_challenge(text):
    """(kind, site_key) for the captcha guarding a page, or (None, None).

    The kind decides the field the token is submitted under, so detecting a
    captcha without knowing which one it is would submit a valid token under a
    name the form ignores.
    """
    for kind, patterns in (("hcaptcha", _HCAPTCHA_KEY_RES), ("recaptcha", _RECAPTCHA_KEY_RES)):
        for pattern in patterns:
            match = pattern.search(text or "")
            if match:
                return kind, match.group("key")
    lowered = (text or "").lower()
    if "h-captcha" in lowered or "hcaptcha" in lowered:
        return "hcaptcha", None
    if "g-recaptcha" in lowered or "grecaptcha" in lowered:
        return "recaptcha", None
    return None, None


def _phpbb_user_id(cookies):
    for name, value in (cookies or {}).items():
        if _PHPBB_USER_COOKIE_RE.match(str(name)):
            return str(value)
    return None


def _phpbb_session_id(cookies):
    for name, value in (cookies or {}).items():
        if value and _PHPBB_SESSION_COOKIE_RE.match(str(name)):
            return str(value)
    return None


def _is_login_url(url):
    lowered = str(url or "").lower()
    return "ucp.php" in lowered and "mode=login" in lowered


def _jar_cookie(name, value, domain=COOKIE_DOMAIN):
    return Cookie(
        version=0,
        name=str(name),
        value=str(value),
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    value = _safe_int((config or {}).get("flaresolverr_timeout_ms"), DEFAULT_FLARESOLVERR_TIMEOUT_MS)
    return max(5000, min(30000, value))


# --------------------------------------------------------------------- helpers


def _page_count(body):
    for match in _PAGER_PAREN_RE.finditer(_decode_html(body)):
        inner = match.group(1)
        if not inner.lower().endswith("encontradas"):
            continue
        prefix = inner[: -len("encontradas")]
        if not prefix or not prefix[-1].isspace():
            continue
        digits_part = prefix.rstrip()
        if not digits_part or not all(ch.isdigit() or ch == "." or ch.isspace() for ch in digits_part):
            continue
        count = _safe_int(re.sub(r"[^\d]", "", digits_part), 0)
        if count <= 0:
            return 1
        # Ceiling, not floor plus one: an exact multiple of the page size would
        # otherwise cost one request for a page that does not exist, against a site
        # with a strict daily search limit.
        return min(MAX_PAGES, -(-count // RESULTS_PER_PAGE))
    return 1


def _search_count(text):
    match = _SEARCH_COUNT_RE.search(text or "")
    if not match:
        return None
    return _safe_int(match.group("count"), None)


def _language_from_chunk(chunk):
    cell = _LANG_CELL_RE.search(chunk or "")
    scope = _normalize(cell.group("value") if cell else chunk)
    if "brazil" in scope or "brasil" in scope:
        return "por-BR"
    if "portugal" in scope or "portuguese" in scope or "portugues" in scope:
        return "por"
    return None


def _download_link(chunk):
    href = ""
    for match in _ANCHOR_OPEN_RE.finditer(chunk or ""):
        attrs = match.group("attrs")
        class_match = _CLASS_ATTR_RE.search(attrs)
        if not class_match:
            continue
        class_val = class_match.group("dq") if class_match.group("dq") is not None else class_match.group("sq")
        if not _SUB_DOWNLOAD_TOKEN_RE.search(class_val or ""):
            continue
        href_match = _HREF_ATTR_RE.search(attrs)
        if not href_match:
            continue
        candidate = href_match.group("dq") if href_match.group("dq") is not None else href_match.group("sq")
        if candidate:
            href = html.unescape(candidate)
            break
    if not href:
        return ""
    # The site emits the download anchor as a bare query string on some pages.
    if href.startswith("?"):
        href = f"/modules.php{href}"
    joined = urllib.parse.urljoin(BASE_URL + "/", href)
    try:
        return _validate_site_url(joined)
    except ValueError:
        return ""


def _subtitle_id_from_url(url):
    parsed = urllib.parse.urlparse(url or "")
    query = urllib.parse.parse_qs(parsed.query)
    for key in ("lid", "id", "subid"):
        values = query.get(key)
        if values and values[0]:
            return values[0]
    basename = os.path.basename(parsed.path)
    return basename or hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:12]


def _match_text(pattern, chunk):
    match = pattern.search(chunk or "")
    if not match:
        return ""
    return _strip_tags(match.group("value"))


def _match_multiline_text(pattern, chunk):
    match = pattern.search(chunk or "")
    if not match:
        return ""
    return _strip_tags_multiline(match.group("value"))


def _attrs(raw):
    attrs = {}
    for match in _ATTR_RE.finditer(raw or ""):
        value = match.group(2) if match.group(2) is not None else match.group(3)
        attrs[match.group(1).lower()] = html.unescape(value)
    return attrs


def _strip_tags(value):
    text = _TAG_RE.sub(" ", value or "")
    return _WS_RE.sub(" ", html.unescape(text)).strip()


def _strip_tags_multiline(value):
    """Tag-free text with the line structure intact, like BeautifulSoup get_text()."""
    text = _TAG_RE.sub(" ", _LINE_BREAK_RE.sub("\n", value or ""))
    lines = [_LINE_WS_RE.sub(" ", line).strip() for line in html.unescape(text).splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _decode_html(body):
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    for encoding in ("utf-8", "iso-8859-15", "latin-1"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def _response_headers(headers):
    if headers is None:
        return {}
    try:
        return {str(key): str(value) for key, value in headers.items()}
    except Exception:  # pragma: no cover, defensive against header shapes
        return {}


def _requested_languages(languages):
    requested = []
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        if language.get("forced") or language.get("hi"):
            continue
        alpha3 = str(language.get("alpha3") or "").strip().lower()
        country = str(language.get("country_alpha2") or language.get("country") or "").upper()
        if alpha3 == "pob" or alpha3 == "por-br" or (alpha3 == "por" and country == "BR"):
            code = "por-BR"
        elif alpha3 == "por":
            code = "por"
        else:
            continue
        if code not in requested:
            requested.append(code)
    return requested


def _language_payload(code):
    # Brazilian Portuguese is alpha3 "por" plus country_alpha2 "BR". There is no
    # "por-BR" alpha3; inventing one breaks the host's Language construction.
    data = LANGUAGES[code]
    payload = {"alpha3": "por", "alpha2": data["alpha2"], "hi": False, "forced": False}
    if data["country_alpha2"]:
        payload["country_alpha2"] = data["country_alpha2"]
    return payload


def _fps_mismatch(video_fps, subtitle_fps):
    try:
        video_value = float(video_fps)
        subtitle_value = float(subtitle_fps)
    except (TypeError, ValueError):
        return False
    if subtitle_value <= 0:
        return False
    return abs(video_value - subtitle_value) > 0.02


def _sleep(config):
    delay_ms = _safe_int((config or {}).get("request_delay_ms"), 0)
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


def _is_forced_member(parts):
    if any(part.lower() in {"forced", "forcedsubs"} for part in parts[:-1]):
        return True
    stem = os.path.splitext(parts[-1])[0].lower()
    if stem in {"forced", "forcedsubs"}:
        return True
    return bool(_FORCED_TAG_RE.search(stem[1:])) if stem else False


def _is_archive_body(body):
    return (
        _is_rar_archive(body)
        or (bool(body) and body.startswith(_SEVEN_ZIP_MAGIC))
        or zipfile.is_zipfile(io.BytesIO(body or b""))
    )


def _is_rar_archive(body):
    return bool(body) and (body.startswith(_RAR4_MAGIC) or body.startswith(_RAR5_MAGIC))


def _looks_like_html(body):
    head = _normalize(_decode_html((body or b"")[:2048]))
    return "doctype html" in head or "html" in head.split()[:6]


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _direct_subtitle_format(body, headers, url, payload):
    """The real format of a non-archive download.

    Every candidate carries a synthetic ".zip" filename built during search, so
    trusting it would label an ASS or VTT download as SubRip and hand the host
    bytes that do not match the extension it writes.
    """
    for candidate in (_content_disposition_filename(headers), urllib.parse.urlparse(str(url or "")).path):
        extension = _subtitle_extension(candidate)
        if extension:
            return extension
    return _sniff_subtitle_format(body) or _subtitle_extension(payload.get("filename")) or "srt"


def _content_disposition_filename(headers):
    for key, value in (headers or {}).items():
        if str(key).lower() != "content-disposition":
            continue
        match = _CONTENT_DISPOSITION_RE.search(str(value))
        if match:
            return urllib.parse.unquote(match.group("name").strip())
    return ""


def _sniff_subtitle_format(body):
    head = (body or b"")[:512].lstrip()
    lowered = head.lower()
    if lowered.startswith(b"webvtt"):
        return "vtt"
    if b"[script info]" in lowered or b"dialogue:" in lowered:
        return "ass"
    if _MICRODVD_RE.match(head):
        return "sub"
    return None


def _content_payload(body, subtitle_format):
    # No encoding key. The host runs chardet through Subtitle.normalize(); a worker
    # guess, latin-1 above all, never fails to decode and only produces mojibake.
    subtitle_format = subtitle_format or "srt"
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    if subtitle_format in {"sub", "smi", "mpl"}:
        return "text/plain"
    return "application/x-subrip"


def _normalize_line_endings(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _season_in_description(description, season):
    wanted = _safe_int(season, None)
    if wanted is None:
        return False
    return any(int(m.group("season")) == wanted for m in _SEASON_ONLY_RE.finditer(description or ""))


def _episode_in_description(description, season, episode):
    wanted_season = _safe_int(season, None)
    wanted_episode = _safe_int(episode, None)
    if wanted_season is None or wanted_episode is None:
        return False
    for match in _SXXEYY_RE.finditer(description or ""):
        if int(match.group("season")) == wanted_season and int(match.group("episode")) == wanted_episode:
            return True
    return False


def _contains_release_value(release_tokens, value):
    wanted = _release_tokens(value)
    return bool(wanted) and wanted.issubset(release_tokens)


def _all_tokens_present(value, candidate_tokens):
    tokens = _tokens(value)
    return bool(tokens) and all(token in candidate_tokens for token in tokens)


def _tokens(value):
    return [token for token in _normalize(value).split() if token]


def _release_tokens(value):
    if isinstance(value, (list, tuple, set)):
        value = " ".join(str(item) for item in value)
    return {token for token in re.split(r"[^A-Za-z0-9]+", str(value or "").lower()) if token}


def _member_text(value):
    """A member path lowercased, with its separators left alone.

    Collapsing "-" and "." into spaces would make the compact range in
    "Show.S01E01-03.srt" indistinguishable from the stray number in
    "Show.S01E01.2160p.srt".
    """
    return _WS_RE.sub(" ", str(value or "").replace("\\", "/").lower()).strip()


def _normalize(value):
    text = str(value or "")
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _slug(value):
    slug = "-".join(_tokens(value))[:80].strip("-")
    return slug or "subtitle"


def _safe_int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _unique(values):
    seen = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result
