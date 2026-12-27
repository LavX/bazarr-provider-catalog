"""Subs4Series provider for the Bazarr+ Provider Hub catalog."""

import base64
import contextlib
import contextvars
import hashlib
import html
import http.client
import io
import json
import logging
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import CookieJar

try:
    import cloudscraper
except ImportError:  # pragma: no cover, dependency is declared in provider.json
    cloudscraper = None

import ua_generator
from ua_generator.options import Options


logger = logging.getLogger(__name__)


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "subs4series"
BASE_URL = "https://www.subs4series.com"
SEARCH_URL = f"{BASE_URL}/search_report.php"
ANTI_BLOCK_URLS = (
    f"{BASE_URL}/includes/anti-block-layover.php?launch=1",
    f"{BASE_URL}/includes/anti-block.php",
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BazarrProviderHub"
)
HTTP_TIMEOUT_SECONDS = 15
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 2 * 1024 * 1024
MAX_POW_DIFFICULTY = 8
MAX_POW_ITERATIONS = 2_000_000
MAX_ANUBIS_DELAY_SECONDS = 30
# One site call, an Anubis solve included, stays well inside the host's 120 s worker timeout,
# as in subs4free. Running out aborts the call with ServiceUnavailable; it is never retried.
SITE_CALL_BUDGET_SECONDS = 60
CAPTCHA_RETRY_DELAY_SECONDS = 5
# The captcha service Bazarr+ offers a trusted plugin that declares it (anti_captcha in the
# manifest): the user's own vendor and key, which never reach this worker.
HOST_CAPTCHA_CAPABILITY = "host.captcha.v1"
# Host refusals that mean there is no solver to be had: none set up in Bazarr+, or this
# plugin not allowed one. The download goes on as it would without a solver.
HOST_CAPTCHA_ABSENT_CODES = frozenset({"unavailable", "denied"})
DEFAULT_FLARESOLVERR_TIMEOUT_MS = 25000
MIN_FLARESOLVERR_TIMEOUT_MS = 5000
MAX_FLARESOLVERR_TIMEOUT_MS = 25000
CLOUDFLARE_STATUS_CODES = {403, 429, 503}
CLOUDFLARE_BODY_MARKERS = (
    "attention required! | cloudflare",
    "just a moment",
    "cf-challenge",
    "cf-error-details",
)
SUPPORTED_LANGUAGES = {
    "ell": "el",
    "eng": "en",
}
ALPHA2_TO_ALPHA3 = {value: key for key, value in SUPPORTED_LANGUAGES.items()}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
# A season listing shows 25 subtitles a page. Season packs sit among them (the site files a
# pack under episode 0, under no episode, or under whichever episode the uploader picked), so
# a search reads the listing for them, up to this many pages, the last one always included.
MAX_SEASON_LISTING_PAGES = 5

_OPTION_RE = re.compile(r"<option\b(?P<attrs>[^>]*)>(?P<title>.*?)</option>", re.I | re.S)
_ROW_RE = re.compile(
    r"<div\b(?=[^>]*\bclass=[\"'][^\"']*\bsee(?:Dark|Medium)\b)[^>]*>"
    r"(?P<body>.*?)(?=<div\b(?=[^>]*\bclass=[\"'][^\"']*\bsee(?:Dark|Medium)\b)|</body>|</html>|\Z)",
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_B_RE = re.compile(r"<b\b[^>]*>(?P<text>.*?)</b>", re.I | re.S)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.I | re.S)
_ANCHOR_RE = re.compile(r"<a\b[^>]*>", re.I | re.S)
_FORM_RE = re.compile(r"<form\b[^>]*>", re.I | re.S)
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_FORCED_SUB_RE = re.compile(r"(?:^|/)forced(?:subs?)?(?=/|$)|[._\-\s\[(]forced(?:subs?)?(?:$|[._\-\s\])])", re.I)
# These run on _normalize()d text, where punctuation is a space: "S02-Ep01" reads "s02 ep01".
# An episode number may run into a word, "S01E01The One" or "S01E0Preview", but not into a
# resolution: "S02E720p" gives no episode.
_EPISODE_END = r"(?!\d|p\b)"
_SXXEXX_RE = re.compile(rf"\bs0*(?P<season>\d{{1,2}}) ?x? ?(?:episode|ep|e) ?0*(?P<episode>\d{{1,3}}){_EPISODE_END}")
# A double episode written without a separator, "S04E0102".
_SXXEXXEXX_RE = re.compile(rf"\bs0*(?P<season>\d{{1,2}}) ?e(?P<episode>\d{{2}})(?P<second>\d{{2}}){_EPISODE_END}")
# Season and episode run together, "S0405".
_SXXXX_RE = re.compile(rf"\bs(?P<season>\d{{2}})(?P<episode>\d{{2}}){_EPISODE_END}")
# "1x02", "s1x02", and "1×02" once the multiplication sign is read as an x.
_X_EPISODE_RE = re.compile(r"\bs?0*(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})\b")
# "Season 1 Episode 01", and "Season1-Episode12" as the site's older uploads write it.
_SEASON_EPISODE_WORDS_RE = re.compile(
    r"\bseason ?0*(?P<season>\d{1,2}) (?:episode|ep) ?0*(?P<episode>\d{1,3})\b", re.I
)
# The episode before its season, on the raw lowercased name: "Showname-13-(SEASON 2)",
# "Showname 11-Season2", "Showname-7(Season 2)". The "-" or "(" is required, so a title ending
# in a number, "Showname 24 Season 1", stays a pack.
_EPISODE_SEASON_RE = re.compile(
    r"(?<![a-z0-9.])(?P<episode>\d+)\s*(?:-\s*(?:\(\s*)?|\(\s*)season\s*(?P<season>\d+)(?!\d)"
)
# A miniseries names no season: "E05", "Episode 5", "Part5", "Episodes 1-10", "1-5 episodes".
# "Season 2 10 Episodes" counts a season's episodes and names no range.
_EPISODE_ONLY_RE = re.compile(rf"\b(?:episode|ep|e|part) ?0*(?P<episode>\d{{1,3}}){_EPISODE_END}")
_EPISODE_RANGE_WORDS_RES = (
    re.compile(r"\bepisodes 0*(?P<first>\d{1,3}) 0*(?P<last>\d{1,3})\b"),
    re.compile(r"(?<!season )\b0*(?P<first>\d{1,3}) 0*(?P<last>\d{1,3}) episodes\b"),
)
# A miniseries name that says it holds every episode: "(All Episodes)", "Complete Season".
_WHOLE_SEASON_RE = re.compile(r"\b(?:all episodes|(?:complete|full) season)\b")
# The rest of a double episode, "S01E24-25", "Episode24,25" or "S04E01E02", or of an episode
# range, "S01E01-E10", "S01E01-S01E10", "1x01-1x10" or "S1x01-11". This one runs on the raw
# lowercased name. The marker before the first number must start a word or follow the season
# number, so the "e" closing "The" in "S02E01 The 1-2 Punch" is none. A last number without
# its own marker must follow a bare "-", "," or "&" and end the word, so "S01E05-720p" and
# "S01E05 - 2 Parts" stay one episode.
_NEXT_EPISODE_MARKER = r"(?:(?:s0*\d{1,2}[\s._]*)?(?:episode|ep|e)[\s._]*|\d{1,2}x)"
_EPISODE_RUN_RE = re.compile(
    r"(?:(?<![a-z])(?:episode|ep|e)|(?<=\d)(?:e|x))[\s._]*0*(?P<first>\d{1,3})"
    rf"(?:[-,&]|\s*[-,&+]\s*(?=e|s\d|\d{{1,2}}x)|(?=e)){_NEXT_EPISODE_MARKER}?0*(?P<last>\d{{1,3}})(?![a-z0-9])"
)
# One more episode of a chain, "S01E05,06,07" or "S01E05-06-07", right after the run above.
_EPISODE_CHAIN_RE = re.compile(rf"[-,&]{_NEXT_EPISODE_MARKER}?0*(?P<next>\d{{1,3}})(?![a-z0-9])")
# The most episodes one "E01-E10" range is read as covering.
MAX_EPISODE_RANGE = 50
_LISTING_PAGE_RE = re.compile(r"/season-\d+/p-(?P<page>\d+)(?=[\"'/?#])", re.I)
# A season pack's name: "S01" or "Season 1" with no episode, or a range of seasons. The ranges
# run on the raw lowercased name, since "S01-03" is a range and "Season 1 - 05" an episode:
# "S01-S03", "S01-03", "S1 - S3", "Season 1-3" and "Seasons 1 - 3".
# The last season must end there, not run into a resolution, "10bit", "2ch" or "5.1" audio.
_SEASON_RANGE_END = r"(?!\d|p\b|bit|ch\b|\.\d(?!\d))"
_SEASON_RANGE_RES = (
    re.compile(rf"(?<![a-z0-9])s0*(?P<first>\d{{1,2}})(?:-s?|\s*-\s*s)0*(?P<last>\d{{1,2}}){_SEASON_RANGE_END}"),
    re.compile(rf"(?<![a-z0-9])season ?0*(?P<first>\d{{1,2}})-0*(?P<last>\d{{1,2}}){_SEASON_RANGE_END}"),
    re.compile(
        rf"(?<![a-z0-9])seasons ?0*(?P<first>\d{{1,2}})\s*(?:-|to|&|and)\s*0*(?P<last>\d{{1,2}}){_SEASON_RANGE_END}"
    ),
)
# A lone season on _normalize()d text. A number right after it is an episode, "Season 1 - 05",
# while "S01 720p" or "S01 1080p" is still a pack.
# "S01E" with no episode number is a pack too. Audio channels, "S02 5.1", and an episode
# count, "Season 2 10 Episodes", are no episode.
_SEASON_ONLY_RE = re.compile(
    r"\b(?:s|season ?)0*(?P<season>\d{1,2})e?\b(?! (?:episode |ep |e )?\d{1,3}\b(?! \d\b| episodes\b))", re.I
)
_META_REFRESH_RE = re.compile(
    r"""<meta\s+http-equiv=["']refresh["']\s+content=["'](?P<delay>\d+);\s*url=(?P<url>[^"']+)["']""",
    re.I,
)
_ANUBIS_CHALLENGE_OPEN_RE = re.compile(
    r"""<script\s+id=["']anubis_challenge["'][^<>]*>""",
    re.I,
)
_SCRIPT_CLOSE_RE = re.compile(r"</script>", re.I | re.ASCII)


class APIThrottled(Exception):
    """subs4series kept a reCAPTCHA gate on a download and no captcha solver is configured,
    or answered a season listing with 429 Too Many Requests.

    The gate is occasional and cleared within minutes in live checks, so this is a
    short-lived block, not a broken provider. The worker maps this class name onto the host's counted
    APIThrottled: the provider sits out the current run and is retried later.
    """


class ServiceUnavailable(RuntimeError):
    """A site call ran out of its time budget, typically while solving an Anubis challenge.

    The worker maps this class name onto the host's ServiceUnavailable.
    """


class _DeadlineWatch:
    """Cut sockets at the call deadline, including TLS and trickling headers or bodies.

    A socket timeout limits inactivity. Socket duplicates retain the underlying connection
    after TLS wraps it. DNS itself cannot be interrupted; connect checks after it returns.
    """

    def __init__(self, deadline):
        self.deadline = deadline
        self.fired = False
        self._done = False
        self._cutters = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(_remaining(deadline, "request"), self.cut)
        self._timer.name = "subs4series-deadline"
        self._timer.daemon = True
        self._timer.start()

    def add(self, sock):
        # A reused connection can already be an SSLSocket, whose dup() is unsupported.
        # Temporarily view its descriptor as a raw socket without taking ownership of it.
        raw = socket.socket(sock.family, sock.type, sock.proto, fileno=sock.fileno())
        try:
            cutter = raw.dup()
        finally:
            raw.detach()
        with self._lock:
            if not self.fired:
                self._cutters.append(cutter)
                return
        cutter.close()
        raise ServiceUnavailable("subs4series Anubis stage=connect budget_exhausted")

    def cut(self):
        with self._lock:
            if self._done:
                return
            self.fired = True
            for cutter in self._cutters:
                try:
                    cutter.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def finish(self):
        self._timer.cancel()
        with self._lock:
            self._done = True
            expired = self.fired or time.monotonic() >= self.deadline
            cutters, self._cutters = self._cutters, []
        for cutter in cutters:
            cutter.close()
        self._timer.join()
        return expired

    def connect(self, address, timeout, source_address=None, socket_options=None, family=0):
        host, port = address
        limit = timeout if isinstance(timeout, (int, float)) else None
        failure = None
        for family, kind, proto, _name, target in socket.getaddrinfo(host, port, family, socket.SOCK_STREAM):
            remaining = _remaining(self.deadline, "connect")
            sock = socket.socket(family, kind, proto)
            try:
                self.add(sock)
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.settimeout(remaining if limit is None else min(limit, remaining))
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                _remaining(self.deadline, "connect")
                return sock
            except OSError as error:
                sock.close()
                failure = error
            except BaseException:
                sock.close()
                raise
        _remaining(self.deadline, "connect")
        raise failure or OSError("name resolution returned no address")


_ACTIVE_WATCH = contextvars.ContextVar("subs4series_request_watch", default=None)


class _WatchedConnection:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        watch = _ACTIVE_WATCH.get()
        if watch is not None:
            self._create_connection = watch.connect


class _WatchedHTTPConnection(_WatchedConnection, http.client.HTTPConnection):
    pass


class _WatchedHTTPSConnection(_WatchedConnection, http.client.HTTPSConnection):
    pass


class _WatchedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_WatchedHTTPConnection, req)


class _WatchedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_WatchedHTTPSConnection, req, context=self._context)


def _watch_pool(pool):
    if getattr(pool, "_subs4series_watched", False):
        return pool
    base_connection = pool.ConnectionCls

    class WatchedConnection(base_connection):
        def _new_conn(self):
            watch = _ACTIVE_WATCH.get()
            if watch is None:
                return super()._new_conn()
            # These connection attributes and pool hooks belong to the pinned urllib3.
            # Only TCP creation changes; its HTTPS connection still owns TLS and SNI.
            from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
            from urllib3.util.connection import allowed_gai_family

            try:
                return watch.connect(
                    (self._dns_host, self.port), self.timeout, self.source_address,
                    self.socket_options, allowed_gai_family(),
                )
            except socket.gaierror as error:
                raise NameResolutionError(self.host, self, error) from error
            except TimeoutError as error:
                raise ConnectTimeoutError(self, "Connection timed out") from error
            except OSError as error:
                raise NewConnectionError(self, f"Connection failed: {error}") from error

    pool.ConnectionCls = WatchedConnection
    original_get = pool._get_conn

    def get_connection(timeout=None):
        connection = original_get(timeout)
        if not isinstance(connection, WatchedConnection):
            connection.close()
            connection = pool._new_conn()
        watch = _ACTIVE_WATCH.get()
        if watch is not None and connection.sock is not None:
            watch.add(connection.sock)
        return connection

    pool._get_conn = get_connection
    pool._subs4series_watched = True
    return pool


def _watch_scraper(scraper):
    if not hasattr(scraper, "get_adapter") or getattr(scraper, "_subs4series_watched", False):
        return scraper
    original_get = scraper.get_adapter

    def get_adapter(url):
        adapter = original_get(url)
        if not getattr(adapter, "_subs4series_watched", False):
            original_connection = adapter.get_connection_with_tls_context

            def get_connection(*args, **kwargs):
                return _watch_pool(original_connection(*args, **kwargs))

            adapter.get_connection_with_tls_context = get_connection
            adapter._subs4series_watched = True
        return adapter

    # Cloudscraper can replace its cipher adapter between calls. Hook adapter selection,
    # preserving every adapter's TLS context and avoiding process-wide urllib3 changes.
    scraper.get_adapter = get_adapter
    scraper._subs4series_watched = True
    return scraper


@contextlib.contextmanager
def _site_call(deadline):
    watch = _DeadlineWatch(deadline)
    token = _ACTIVE_WATCH.set(watch)
    error = None
    try:
        yield
    except Exception as caught:
        error = caught
    finally:
        expired = watch.finish()
        _ACTIVE_WATCH.reset(token)
    if expired:
        if isinstance(error, ServiceUnavailable):
            raise error
        raise ServiceUnavailable("subs4series Anubis stage=request budget_exhausted") from error
    if error is not None:
        raise error


class CloudflareBlockedError(RuntimeError):
    """Raised when subs4series.com presents an unresolved Cloudflare block."""


def parse_suggestions(body):
    rows = []
    for match in _OPTION_RE.finditer(_decode(body)):
        tag = f"<option {match.group('attrs')}>"
        value = _attr(tag, "value")
        title = _strip_tags(match.group("title"))
        if not value or not title:
            continue
        url = _absolute_url(value)
        show_path = _show_path_from_url(url)
        if not show_path:
            continue
        rows.append({"title": title, "url": url, "show_path": show_path})
    return rows


def parse_episode_page(body):
    text = _decode(body)
    series_title = _series_title_from_page(text)
    page_year = _series_year_from_page(text)
    rows = []
    seen = set()
    for match in _ROW_RE.finditer(text):
        row = match.group("body")
        language, alpha2 = _language_from_row(row)
        if not language:
            continue
        release_info = _release_from_row(row)
        detail_url = _detail_url_from_row(row)
        if not release_info or not detail_url:
            continue
        key = (detail_url, language)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "language": language,
                "alpha2": alpha2,
                "series_title": series_title or _series_from_release(release_info),
                "year": _year_from_row(row) or page_year,
                "release_info": release_info,
                "detail_url": detail_url,
                "uploader": _uploader_from_row(row),
                "downloads": _downloads_from_row(row),
            }
        )
    return rows


def extract_download(body, payload=None):
    payload = payload or {}
    # Reject broken responses up front: the download endpoint can answer with an empty
    # stream or an HTML/error page that would otherwise look like a successful download.
    if not body or not body.strip():
        raise ValueError("subs4series empty download body")
    if _is_html_body(body):
        raise ValueError("subs4series returned an HTML/error page instead of a subtitle")
    if payload.get("season_pack"):
        return _season_pack_download(body, payload)
    if _is_archive_body(body):
        # Host-side extraction (Provider Hub v1.1+): hand the raw archive bytes back to
        # the host, which lists it, detects encoding, and picks the member. A Subs4Series
        # zip can bundle several releases for the same episode (different group/source) or
        # a season pack with one subtitle per episode; the host's episode-only pick cannot
        # always tell those apart. When we can list a zip we pin the member whose filename
        # overlaps the scored release_info (the old select_subtitle_file intent). Otherwise
        # (rar, single member, the requested episode absent, or no unique winner) let the
        # host pick the member by episode.
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
        }
        member = _select_release_member(body, payload)
        if member is not None:
            archive["member"] = member
        else:
            archive["episode"] = _safe_int(payload.get("episode"))
        return archive
    # Direct, non-archive subtitle body.
    return _content_payload(body, _format_from_filename(payload.get("filename")))


def _season_pack_download(body, payload):
    """The archive payload of a season pack from the season listing.

    A pack is told apart by its release name alone, and a name like "Showname S01 - The
    Pilot" can be one episode's subtitle, so a single subtitle file is refused. An archive is
    handed back with select_member: the host lists it, zip and rar alike, and calls
    select_archive_member, which pins the member of the episode or refuses the pack.
    """
    season, episode = _safe_int(payload.get("season")), _safe_int(payload.get("episode"))
    if not _is_archive_body(body):
        wanted = f"S{season or 0:02d}E{episode or 0:02d}"
        raise ValueError(f"subs4series season pack is a single subtitle, not a pack holding {wanted}")
    return {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
        "select_member": True,
        "season": season,
        "episode": episode,
    }


def pick_pack_member(members, payload):
    """(member, decision) for a season pack: pin a member, defer to the host, or reject.

    The member of the episode is pinned, the one closest to the release name when several
    hold it. A pack that names other episodes but not this one, or holds a single subtitle
    naming none, is rejected: handing on any of its members would deliver another episode.
    Members naming no episode at all are left to the host's own pick, unless the pack covers
    several seasons, where an episode number alone could take another season's subtitle.
    """
    payload = payload or {}
    wants_forced = bool(payload.get("forced"))
    candidates = [
        name for name in members or ()
        if _is_subtitle_member(name, allow_forced=wants_forced)
    ]
    if not candidates:
        return None, "reject"
    season, episode = _safe_int(payload.get("season")), _safe_int(payload.get("episode"))
    if season is None or episode is None:
        return None, "defer"
    seasons = pack_seasons(payload.get("release_info"))
    # A file named only "Episode 3" belongs to the pack's one season, or to a miniseries.
    seasonless = len(seasons) <= 1
    matching = [name for name in candidates if _member_matches_episode(name, season, episode, seasonless)]
    if matching:
        release_tokens = set(_tokens(payload.get("release_info")))
        return max(matching, key=lambda name: _member_release_score(name, release_tokens)), "pin"
    if len(candidates) == 1 or len(seasons) > 1:
        return None, "reject"
    if any(_member_has_episode_marker(name) or (seasonless and _member_season_episodes(name)[1]) for name in candidates):
        return None, "reject"
    return None, "defer"


def _is_subtitle_member(name, allow_forced=False):
    clean = str(name or "").replace("\\", "/")
    if not clean or clean.endswith("/") or not _subtitle_extension(clean):
        return False
    if any(seg == "__MACOSX" or seg.startswith(".") for seg in clean.split("/") if seg):
        return False
    return allow_forced or not _FORCED_SUB_RE.search(clean.rsplit(".", 1)[0])


def _zip_subtitle_members(body, allow_forced=False):
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        return [
            name
            for name in archive.namelist()
            if _is_subtitle_member(name, allow_forced=allow_forced)
        ]


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _select_release_member(body, payload):
    # Pin the zip member matching the scored release_info, reproducing the old
    # select_subtitle_file() intent: choose the filename whose tokens overlap the
    # provider's release_info. Listing only, no extraction or decoding: the host reads the
    # named member and runs chardet. Returns None for rar/7z (not stdlib-listable), a single
    # member (nothing to disambiguate), the requested episode being absent, or no unique
    # overlap winner, so the caller falls back to host-side episode selection.
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body)):
        return None
    wants_forced = bool(payload.get("forced"))
    all_subs = _zip_subtitle_members(body, allow_forced=True)
    members = [name for name in all_subs if _is_subtitle_member(name, allow_forced=wants_forced)]
    skipped_forced = len(members) < len(all_subs)
    if skipped_forced and not members:
        raise ValueError("subs4series archive contains only forced subtitles")
    if len(members) < 2 and not skipped_forced:
        return None  # a lone member: the host's episode pick already lands here
    # Narrow to the requested episode first. The host can do this too, but a season pack or
    # a multi-release zip leaves it guessing among several matches.
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    pool = members
    if season is not None and episode is not None:
        episode_pool = [name for name in members if _member_matches_episode(name, season, episode)]
        if episode_pool:
            # A lone SxxExx match is a confident unique pin: the SxxExx form encodes the
            # season, so for a pack that repeats an episode number across seasons (S01E05 vs
            # S02E05) the host's episode-only pick would be ambiguous. Pin it here.
            if len(episode_pool) == 1:
                return episode_pool[0]
            pool = episode_pool
        elif any(_member_has_episode_marker(name) for name in members):
            # Episode markers present but none matches the requested one: when forced
            # members were removed, deferring would expose the forced subtitle to the host.
            if skipped_forced:
                raise ValueError("subs4series archive has no non-forced subtitle for requested episode")
            return None
    if len(pool) == 1 and skipped_forced:
        return pool[0]
    if len(pool) < 2:
        return None  # a single candidate: host episode selection already lands here
    # Score by release_info token overlap, then pin only a unique winner with a positive
    # score. Ties or no overlap mean defer to the host.
    release_tokens = set(_tokens(payload.get("release_info") or payload.get("filename")))
    if not release_tokens:
        return None  # nothing to disambiguate on; let the host pick by episode
    best, best_score, tied = None, 0, False
    for name in pool:
        score = _member_release_score(name, release_tokens)
        if score > best_score:
            best, best_score, tied = name, score, False
        elif score == best_score and best is not None:
            tied = True
    if best is None or best_score <= 0 or tied:
        return None  # cannot confidently disambiguate; let the host pick by episode
    return best


def _member_release_score(name, release_tokens):
    # Mirror the old select_subtitle_file scoring: overlap count between the release_info
    # tokens and the member filename tokens (basename only, so directory noise never
    # inflates the score).
    name_tokens = set(_tokens(name.rsplit("/", 1)[-1]))
    return len(release_tokens.intersection(name_tokens))


def _member_matches_episode(name, season, episode, seasonless=False):
    """True when an archive member is the subtitle of that episode of that season.

    seasonless also takes a member that names the episode alone, "Showname.Episode.3.srt",
    as one of a season pack or a miniseries pack whose folder gives no other season.
    """
    # Tolerate separated SxxExx tokens (S01.E02, S01 E02, S01-E02) as well as contiguous
    # S01E02; keep (?!\d) so "e02" never matches "e020". The (?<![a-z0-9]) left boundary
    # stops the "s" of a title word (e.g. "Originals1E02") from being read as the season
    # marker -- without it a placeholder member is pinned and the host hard-fails or
    # delivers the wrong subtitle.
    # "S01 EP01" is how one season pack's members are named.
    text = _member_episode_text(name).lower()
    if re.search(rf"(?<![a-z0-9])s0*{season}[\s._-]*e(?:p[\s._-]*)?0*{episode}(?!\d)", text):
        return True
    if re.search(rf"(?<![a-z0-9]){season}x0*{episode}(?!\d)", text):
        return True
    # Every other form the release names use too: "Season1-Episode01", "S01E24-25".
    name_season, name_episodes = _member_season_episodes(name)
    if episode in name_episodes and (name_season == season or (name_season is None and seasonless)):
        return True
    # Whole-token NNN form (e.g. S07E20 written as "720"): only when the member names no
    # explicit episode already (so "Room.104.S02E01.srt" never matches S01E04 and
    # "Show.S01E01.720.WEB.srt" never matches S07E20), and never when an explicit season
    # tag disagrees with the requested season or a season-tagged folder leaves only an
    # unnumbered basename. Compare against delimited tokens of file_name only so ancestor
    # folder titles like "Room.104/" never match unnumbered basenames like "subtitle.srt",
    # and "720" never matches inside "720p".
    if name_episodes:
        return False
    folder, _, file_name = (name or "").rpartition("/")
    folder_seasons = _folder_seasons(folder)
    file_seasons = pack_seasons(file_name) | {
        int(match)
        for match in re.findall(r"\b(?:s|season ?)0*(\d{1,2})e?\b", _normalize(file_name))
    }
    if name_season is not None and not file_seasons and name_season != season:
        return False
    explicit_seasons = file_seasons or folder_seasons
    if explicit_seasons and season not in explicit_seasons:
        return False
    compact = f"{season}{episode:02d}"
    return compact in _tokens(file_name)


def _member_episode_text(name):
    """The part of a zip member's path to read its episode from.

    A folder can name the whole pack, "Showname.S01E01-E10.WEB/", while each file names its
    own episode, so the file name is read alone when it names one or when the folder names
    multiple episodes (e.g. "Show.S02E01-E10/204.srt"). A bare three-digit number, as in
    "H.264", is no reason to leave the folder out when the folder names a single episode.
    """
    name = name or ""
    folder, _, file_name = name.rpartition("/")
    if _season_episodes(file_name)[1]:
        return file_name
    if folder and len(_season_episodes(folder)[1]) > 1:
        return file_name
    return name


def _folder_seasons(folder):
    seasons = set()
    for part in (folder or "").split("/"):
        if not part:
            continue
        seasons |= pack_seasons(part)
        seasons |= {
            int(match)
            for match in re.findall(r"\b(?:s|season ?)0*(\d{1,2})e?\b", _normalize(part))
        }
    return seasons


def _member_season_episodes(name):
    """(season, episodes) of an archive member, the folder giving a season its file name leaves out."""
    name = name or ""
    folder, _, file_name = name.rpartition("/")
    season, episodes = _season_episodes(file_name)
    if not episodes:
        if not folder:
            return season, episodes
        folder_season, folder_episodes = _season_episodes(folder)
        if len(folder_episodes) > 1:
            return folder_season, ()
        if folder_season is not None or folder_episodes:
            return folder_season, folder_episodes
        seasons = _folder_seasons(folder)
        return (next(iter(seasons)) if len(seasons) == 1 else None), ()
    if season is None and folder:
        season = _season_episodes(folder)[0]
        if season is None:
            seasons = _folder_seasons(folder)
            season = next(iter(seasons)) if len(seasons) == 1 else None
    return season, episodes


def _is_compact_episode_token(token):
    if not token.isdigit():
        return False
    if len(token) == 3:
        return True
    if len(token) == 4:
        season_part = int(token[:2])
        episode_part = int(token[2:])
        return season_part >= 10 and season_part not in (19, 20) and 1 <= episode_part <= MAX_EPISODE_RANGE
    return False


def _member_has_episode_marker(name):
    text = (name or "").lower()
    if re.search(r"s\d{1,2}[\s._-]*e(?:p[\s._-]*)?\d{1,3}", text) or re.search(r"(?<!\d)\d{1,2}x\d{1,3}", text):
        return True
    if _season_episodes(name)[0] is not None:
        return True
    return any(_is_compact_episode_token(token) for token in _tokens(name))


def _safe_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def derive_matches(video, item, show_matched=False, season_pack=False):
    """The video properties this subtitle matches.

    show_matched is True when the subtitle comes from a show the search already picked by
    title and year. That show is the video's series even when its site title lacks a word
    of the requested one, such as Sonarr's "The Office (US)" against the site's
    "The Office", or when it was found through an alternative title.

    season_pack is True for a pack of the video's season from the season listing. It
    matches the season and the episode, since the download takes that episode out of it.
    """
    video = video or {}
    release = item.get("release_info")
    series_title = item.get("series_title", "")
    text = f"{series_title} {release}"
    normalized = _normalize(text)
    matches = []
    series_tokens = _tokens(video.get("series"))
    if show_matched or (series_tokens and all(token in normalized.split() for token in series_tokens)):
        matches.append("series")
    season, episodes = _season_episodes(text)
    video_season = _safe_int(video.get("season"))
    video_episode = _safe_int(video.get("episode"))
    if season_pack and video_season is not None and video_episode is not None:
        matches.extend(["season", "episode"])
    else:
        if video_season is not None and season == video_season:
            matches.append("season")
        # A double episode, "S01E24-25", is a subtitle of both.
        if video_episode is not None and video_episode in episodes:
            matches.append("episode")
    title_tokens = _tokens(video.get("title"))
    if title_tokens and all(token in normalized.split() for token in title_tokens):
        matches.append("title")
    if video.get("year") and str(video.get("year")) in normalized.split():
        matches.append("year")
    if _matches_token(video.get("source"), normalized):
        matches.append("source")
    release_group = _coerce_text(video.get("release_group"))
    if release_group and _normalize_release_group(release_group) in _normalize_release_group(release):
        matches.append("release_group")
    return matches


def compute_score(video, item, show_matched=False, season_pack=False):
    matches = set(derive_matches(video, item, show_matched=show_matched, season_pack=season_pack))
    if {"series", "season", "episode"}.issubset(matches):
        return 100
    if {"series", "episode"}.issubset(matches):
        return 95
    if "series" in matches:
        return 75
    return 40


def _check_subs4series_url(url):
    u = urllib.parse.urlparse(str(url or ""))
    if u.scheme.lower() != "https" or u.netloc.lower() not in (
        "subs4series.com", "www.subs4series.com", "subs4series.com:443", "www.subs4series.com:443"
    ):
        raise ValueError("subs4series URL must target https://www.subs4series.com")
    return str(url)


def _check_service_endpoint(url, label):
    u = urllib.parse.urlparse(str(url or ""))
    sch = u.scheme.lower()
    if sch not in {"http", "https"} or not u.hostname:
        raise ValueError(f"{label} must use http or https")
    return (sch, u.hostname.lower(), u.port or (443 if sch == "https" else 80))


class _Subs4SeriesRedirectGuard(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_origin=None):
        self._origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            if self._origin is not None:
                if _check_service_endpoint(target, "subs4series redirect") != self._origin:
                    raise ValueError("subs4series service redirect left origin")
            else:
                req_origin = _check_service_endpoint(req.full_url, "subs4series request")
                if req_origin[1] in {"subs4series.com", "www.subs4series.com"}:
                    _check_subs4series_url(target)
                elif _check_service_endpoint(target, "subs4series redirect") != req_origin:
                    raise ValueError("subs4series redirect left origin")
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def _session_request(session, method, url, validator, headers=None, data=None, timeout=HTTP_TIMEOUT_SECONDS, max_hops=5):
    current = validator(url)
    verb = method.upper()
    body_data = data
    req_headers = dict(headers) if headers is not None else None
    for _ in range(max_hops + 1):
        kwargs = {"timeout": timeout, "allow_redirects": False}
        if req_headers is not None:
            kwargs["headers"] = req_headers
        if verb == "POST":
            kwargs["data"] = body_data
        fn = getattr(session, verb.lower())
        try:
            resp = fn(current, **kwargs)
        except TypeError as exc:
            if "allow_redirects" not in str(exc):
                raise
            kwargs.pop("allow_redirects", None)
            resp = fn(current, **kwargs)
        if getattr(resp, "cookies", None) and hasattr(session, "cookies"):
            session.cookies.update(resp.cookies)
        status = getattr(resp, "status_code", 0)
        location = _normalize_headers(getattr(resp, "headers", None)).get("location")
        if status in (301, 302, 303, 307, 308) and location:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()
            current = validator(urllib.parse.urljoin(current, location))
            if verb == "POST" and status in (301, 302, 303):
                verb = "GET"
                body_data = None
                if req_headers is not None:
                    req_headers = {k: v for k, v in req_headers.items() if k.lower() != "content-type"}
            continue
        landed = str(getattr(resp, "url", current) or current)
        validator(landed)
        return resp
    raise ValueError("subs4series exceeded maximum redirects")


class Subs4SeriesProvider:
    def __init__(self):
        self._user_agent = _new_user_agent()
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
            _Subs4SeriesRedirectGuard(),
            _WatchedHTTPHandler,
            _WatchedHTTPSHandler,
        )
        self._scraper = None
        self._scraper_initialized = False
        self._flaresolverr_cookies = {}
        self._flaresolverr_user_agent = ""

    def search(self, video, languages, config):
        video = video or {}
        if video.get("kind") != "episode":
            return []
        requested = {
            _alpha3_for_language(language)
            for language in languages or []
            if not (isinstance(language, dict) and (language.get("forced") or language.get("hi")))
        }
        requested = {language for language in requested if language in SUPPORTED_LANGUAGES}
        if not requested:
            return []
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        pages = []
        without_episode = []
        for show_path, exact_title in self._find_shows(video, config or {}):
            episode_url = _episode_url(show_path, video)
            if not episode_url:
                continue
            _sleep(config)
            body = self._page_unless_missing(episode_url, config)
            if body is None:
                without_episode.append((show_path, exact_title))
                continue
            text = _decode(body)
            pages.append((episode_url, _series_year_from_page(text), parse_episode_page(text), exact_title, show_path))
        # No subtitle is filed under the episode of these shows, but a season pack can still hold
        # it. The season listing's header gives the show's year, as an episode page's does, so
        # with a video year the shows compete on it as usual. Without one there is nothing to
        # tell a same-title show apart, so a show without the episode counts only when no show
        # has it.
        # With episode pages found, a show without the episode joins only within a year of the
        # video's: a same-title show of another year would add the wrong show's packs.
        video_year = _safe_int(video.get("year"))
        found_episode = any(item["language"] in requested for page in pages for item in page[2])
        listings = {}
        if video_year is not None or not pages:
            for show_path, exact_title in without_episode:
                listing_url = _season_url(show_path, season)
                try:
                    text = self._listing_page(listing_url, BASE_URL, config) if listing_url else None
                except (APIThrottled, CloudflareBlockedError, ServiceUnavailable) as error:
                    if not found_episode:
                        raise
                    logger.warning("subs4series stopped reading season listings: %s", error)
                    break
                if text is None:
                    continue
                year = _series_year_from_page(text)
                if pages and (year is None or abs(year - video_year) > 1):
                    continue
                listings[show_path] = text
                pages.append((listing_url, year, [], exact_title, show_path))
        results = []
        seen = set()

        def add(item, page_link, season_pack=False, from_listing=False):
            if item["language"] not in requested:
                return
            key = (item["detail_url"], item["language"])
            if key in seen:
                return
            seen.add(key)
            results.append(self._result(video, item, page_link, season_pack=season_pack, from_listing=from_listing))

        selected = _select_pages(pages, video.get("year"))
        for episode_url, _year, items, _exact, _show_path in selected:
            for item in items:
                # The site can file a pack under one of its episodes. It is scored as one, but
                # downloaded as any subtitle of the episode: a name like "Showname S01 720p"
                # there is as often the episode's own subtitle.
                add(item, episode_url, season_pack=pack_holds(item["release_info"], season, episode))
        # An episode page lists only the subtitles filed under that episode. The other season
        # packs are on the season listing; the host takes the episode out of the pack.
        for _url, _year, _items, _exact, show_path in selected:
            try:
                listing_url, items = self._season_packs(show_path, season, episode, config, listings.get(show_path))
            except (APIThrottled, CloudflareBlockedError, ServiceUnavailable) as error:
                # The listing only adds packs: keep what was found rather than lose it all.
                if not results:
                    raise
                logger.warning("subs4series stopped reading season listings: %s", error)
                break
            for item in items:
                add(item, listing_url, season_pack=True, from_listing=True)
        return sorted(results, key=lambda result: result["score"], reverse=True)

    def select_archive_member(self, provider_payload, language, members, config):
        """Pick a season pack's member for the episode; the host lists the archive and calls this.

        Returns {"member", "decision"}, the decision being pin, defer or reject.
        """
        del language, config
        member, decision = pick_pack_member(members, provider_payload or {})
        return {"member": member, "decision": decision}

    def _season_packs(self, show_path, season, episode, config, first_page=None):
        """(listing_url, rows) for the season packs on a show's season listing that hold the episode.

        first_page is the listing's first page when the search already read it. A page that
        cannot be read ends the listing with the packs found so far.
        """
        listing_url = _season_url(show_path, season)
        if not listing_url:
            return listing_url, []
        if first_page is None:
            first_page = self._listing_page(listing_url, BASE_URL, config)
            if first_page is None:
                return listing_url, []
        packs = _season_pack_rows(first_page, season, episode)
        for page in _listing_pages_to_read(first_page):
            page_text = self._listing_page(f"{listing_url}/p-{page}", listing_url, config)
            if page_text is None:
                break
            packs.extend(_season_pack_rows(page_text, season, episode))
        return listing_url, packs

    def _listing_page(self, url, referer, config):
        """A season listing page's text, or None when the site has no such page or will not serve it.

        The listing only adds season packs, so a page that fails is logged and the search goes
        on with what it has. A block, a spent time budget or a 429 is raised instead; the search
        raises it on when it has found nothing, so the host backs off rather than calling again.
        """
        _sleep(config)
        try:
            return _decode(self._http_get(url, referer=referer, config=config))
        except (APIThrottled, CloudflareBlockedError, ServiceUnavailable):
            raise
        except Exception as error:
            status = _http_status(error)
            close = getattr(error, "close", None)
            if close is not None:
                close()
            if status == 429:
                raise APIThrottled(f"subs4series answered 429 Too Many Requests for {url}") from error
            if status != 404:
                logger.warning("subs4series could not read the season listing page %s: %s", url, error)
            return None

    def _page_unless_missing(self, url, config):
        # Shows that share a title ("The Office" 2005 and 2024) need not share seasons: a 404
        # means this one lacks the episode or season, and the next show path may still have it.
        try:
            return self._http_get(url, referer=BASE_URL, config=config)
        except Exception as error:
            if _http_status(error) == 404:
                close = getattr(error, "close", None)
                if close is not None:
                    close()
                return None
            raise

    def download(self, provider_payload, language, config):
        del language
        provider_payload = dict(provider_payload or {})
        config = dict(config or {})
        detail_url = provider_payload.get("detail_url")
        if not detail_url:
            raise ValueError("subs4series detail_url missing from provider payload")
        detail_url = _check_subs4series_url(detail_url)
        page_link = provider_payload.get("page_link")
        getsub_url, gate_body = self._open_getsub(detail_url, page_link, config)
        # The getSub page normally answers with the archive itself.
        if _is_archive_body(gate_body):
            return extract_download(gate_body, provider_payload)
        gate_text = _decode(gate_body)
        host_response = None
        if _has_captcha(gate_text) and not _captcha_configured(config):
            # A solver the user set up in Bazarr+ comes next to one set here. On an IP the
            # site has flagged the gate stays for hours, so it is solved at once rather than
            # waited out.
            host_response = _host_captcha_response(gate_text, getsub_url)
        if host_response is None and _has_captcha(gate_text) and not _captcha_configured(config):
            # The reCAPTCHA gate used to guard every download. Since late 2026 it shows up
            # only now and then and cleared within minutes in live checks, so without a
            # solver take a fresh getSub token once before giving up.
            time.sleep(CAPTCHA_RETRY_DELAY_SECONDS)
            getsub_url, gate_body = self._open_getsub(detail_url, page_link, config)
            if _is_archive_body(gate_body):
                return extract_download(gate_body, provider_payload)
            gate_text = _decode(gate_body)
            if _has_captcha(gate_text):
                raise APIThrottled(
                    "subs4series showed a reCAPTCHA gate for this download twice "
                    f"(page title: {_page_title(gate_text)!r}). It is usually temporary, so the "
                    "host retries later. To solve it instead, set up a captcha service in Bazarr+ "
                    "(Settings > Providers > Anti-captcha), or set captcha_solver_url (+ optional "
                    "captcha_solver_token) or captcha_response in the provider config."
                )
        site_key = _captcha_site_key(gate_text)
        captcha_required = _has_captcha(gate_text)
        form_action = _form_download_target(gate_text) or _direct_download_target(gate_text)
        post_url = _absolute_url(form_action) if form_action else getsub_url
        data = {"my_recaptcha_challenge_field": "manual_challenge"}
        if captcha_required:
            captcha_response = host_response or self._captcha_response(
                site_key, getsub_url, config, invisible=_captcha_is_invisible(gate_text))
            if not captcha_response:
                raise ValueError("subs4series captcha solver returned no response token for the reCAPTCHA gate")
            data["g-recaptcha-response"] = captcha_response
            data["recaptcha_response"] = captcha_response
        _sleep(config)
        try:
            download_body = self._http_post(post_url, data, referer=getsub_url)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if status == 403:
                raise RuntimeError("subs4series captcha expired waiting to be solved") from error
            raise
        return extract_download(download_body, provider_payload)

    def _find_shows(self, video, config):
        """(show_path, exact_title) for each show matching the video's title."""
        for title in _video_titles(video):
            query = urllib.parse.urlencode({"search": title, "searchType": "1"})
            url = f"{SEARCH_URL}?{query}"
            _sleep(config)
            suggestions = parse_suggestions(self._http_get(url, referer=BASE_URL, config=config))
            # A title differing by a trailing "(US)" or "(2005)" qualifier counts too: the
            # site and Sonarr each add one where the other may not ("Shameless (US)" here,
            # "The Office (US)" in Sonarr). With a video year, both kinds go on to compete by
            # page year in _select_pages; without one, an exact title wins outright.
            exact = list(dict.fromkeys(
                s["show_path"] for s in suggestions if _title_matches(s["title"], title, video.get("year"))
            ))
            qualified = [
                path for path in dict.fromkeys(
                    s["show_path"] for s in suggestions
                    if _title_matches_without_qualifier(s["title"], title, video.get("year"))
                )
                if path not in exact
            ]
            if exact and _safe_int(video.get("year")) is None:
                qualified = []
            shows = [(path, True) for path in exact] + [(path, False) for path in qualified]
            if shows:
                return shows
        return []

    def _result(self, video, item, episode_url, season_pack=False, from_listing=False):
        # Every item here comes from a show _find_shows matched by title and year.
        matches = derive_matches(video, item, show_matched=True, season_pack=season_pack)
        score = compute_score(video, item, show_matched=True, season_pack=season_pack)
        alpha2 = item["alpha2"]
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        filename = (
            f"subs4series.{_slug(item.get('series_title'))}."
            f"s{season or 0:02d}e{episode or 0:02d}."
            f"{_slug(item.get('release_info'))}.{alpha2}.zip"
        )
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "detail_url": item["detail_url"],
            "page_link": episode_url,
            "release_info": item["release_info"],
            "filename": filename,
            "series_title": item.get("series_title"),
            "season": season,
            "episode": episode,
            "year": item.get("year"),
            "uploader": item.get("uploader"),
        }
        if from_listing:
            payload["season_pack"] = True
        return {
            "id": hashlib.sha1(f"{item['detail_url']}|{item['language']}".encode("utf-8")).hexdigest(),
            "provider": PROVIDER_ID,
            "language": {"alpha3": item["language"], "alpha2": alpha2},
            "release_info": item["release_info"],
            "filename": filename,
            "title": item["release_info"],
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "matches": matches,
            "hash_verifiable": False,
            # Subs4Series does not mark hearing-impaired subtitles.
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": item["detail_url"],
            "download_count": item.get("downloads"),
            "provider_payload": payload,
            "display": item["release_info"],
        }

    def _open_getsub(self, detail_url, page_link, config):
        # The detail page only links to the getSub page; the reCAPTCHA gate (and the real
        # POST form) live on that getSub page, not here. Each detail page load hands out a
        # fresh getSub token.
        _sleep(config)
        detail_text = _decode(self._http_get(detail_url, referer=page_link, config=config))
        first_link = _direct_download_target(detail_text) or _form_download_target(detail_text)
        if not first_link:
            raise ValueError("subs4series download link not found on detail page")
        getsub_url = _absolute_url(first_link)
        self._apply_anti_block(detail_url, config)
        _sleep(config)
        return getsub_url, self._http_get(getsub_url, referer=detail_url, config=config)

    def _apply_anti_block(self, referer, config):
        for url in ANTI_BLOCK_URLS:
            _sleep(config)
            self._http_get(url, referer=referer, config=config)

    def _captcha_response(self, site_key, page_url, config, invisible=False):
        if config.get("captcha_response"):
            return str(config["captcha_response"])
        solver_url = _coerce_text(config.get("captcha_solver_url"))
        if not solver_url:
            return None
        _check_service_endpoint(solver_url, "subs4series captcha_solver_url")
        payload = {
            "provider": PROVIDER_ID,
            "site_key": site_key,
            "site_url": page_url,
            "url": page_url,
            "invisible": invisible,
        }
        timeout = max(1, int(config.get("captcha_solver_timeout_ms") or 30000) / 1000)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token = _coerce_text(config.get("captcha_solver_token"))
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            body = self._raw_request(solver_url, method="POST", data=json.dumps(payload).encode("utf-8"), headers=headers, timeout=timeout)
        except urllib.error.HTTPError as error:
            error.close()
            raise
        try:
            response = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("subs4series captcha solver returned invalid JSON") from error
        if not isinstance(response, dict):
            raise ValueError("subs4series captcha solver returned invalid JSON")
        for key in ("response", "token", "captcha_response", "gRecaptchaResponse", "g-recaptcha-response"):
            if response.get(key):
                return str(response[key])
        return None

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, config=None):
        url = _check_subs4series_url(url)
        deadline = time.monotonic() + SITE_CALL_BUDGET_SECONDS
        with _site_call(deadline):
            return self._get_with_budget(url, timeout, referer, config, deadline)

    def _get_with_budget(self, url, timeout, referer, config, deadline):
        headers = _browser_headers(referer, self._flaresolverr_user_agent or self._user_agent, self._flaresolverr_cookies)
        scraper = _watch_scraper(self._get_scraper())
        if scraper is not None:
            try:
                response = _session_request(scraper, "GET", url, _check_subs4series_url, headers=headers, timeout=timeout)
            except Exception as error:
                if _flaresolverr_url(config) and _is_cloudflare_exception(error):
                    return self._flaresolverr_get(url, timeout, config)
                raise
            landed_url = str(getattr(response, "url", url) or url)
            body = getattr(response, "content", None)
            if body is None:
                body = str(getattr(response, "text", "")).encode("utf-8")
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise ValueError("subs4series response exceeded size limit")
            if is_anubis_challenge(landed_url, getattr(response, "status_code", 0)) or _has_anubis_challenge_body(body):
                solved = solve_anubis_challenge(scraper, landed_url, timeout=timeout, deadline=deadline)
                if not solved:
                    raise CloudflareBlockedError("subs4series Anubis challenge could not be solved")
                response = _session_request(
                    scraper,
                    "GET",
                    url,
                    _check_subs4series_url,
                    headers=headers,
                    timeout=_request_timeout(timeout, deadline, "resource_refetch"),
                )
                body = getattr(response, "content", None)
                if body is None:
                    body = str(getattr(response, "text", "")).encode("utf-8")
                if len(body) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("subs4series response exceeded size limit")
            if _is_cloudflare_challenge(getattr(response, "status_code", 0), getattr(response, "headers", {}) or {}, body):
                if _flaresolverr_url(config):
                    return self._flaresolverr_get(url, timeout, config)
                raise CloudflareBlockedError(
                    "subs4series hit a Cloudflare block and no FlareSolverr URL is configured"
                )
            response.raise_for_status()
            return body
        try:
            return self._raw_request(url, method="GET", headers=headers, timeout=timeout)
        except urllib.error.HTTPError as error:
            try:
                body = error.read(MAX_ERROR_BYTES + 1)[:MAX_ERROR_BYTES]
                if _is_cloudflare_challenge(error.code, error.headers, body) and _flaresolverr_url(config):
                    return self._flaresolverr_get(url, timeout, config)
                raise
            finally:
                error.close()

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        url = _check_subs4series_url(url)
        headers = _browser_headers(referer, self._flaresolverr_user_agent or self._user_agent, self._flaresolverr_cookies)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        encoded = urllib.parse.urlencode(data or {}).encode("utf-8")
        scraper = self._get_scraper()
        if scraper is not None:
            response = _session_request(scraper, "POST", url, _check_subs4series_url, headers=headers, data=data, timeout=timeout)
            response.raise_for_status()
            body = response.content
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise ValueError("subs4series download exceeded size limit")
            return body
        return self._raw_request(url, method="POST", data=encoded, headers=headers, timeout=timeout)

    def _raw_request(self, url, method="GET", data=None, headers=None, timeout=HTTP_TIMEOUT_SECONDS):
        origin = _check_service_endpoint(url, "subs4series URL")
        request_headers = headers or {}
        opener = (
            urllib.request.build_opener(_Subs4SeriesRedirectGuard(expected_origin=origin))
            if any(k.lower() == "authorization" for k in request_headers)
            else self._opener
        )
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_DOWNLOAD_BYTES + 1)
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise ValueError("subs4series response exceeded size limit")
            return body

    def _flaresolverr_get(self, url, timeout, config):
        endpoint = _flaresolverr_url(config)
        if not endpoint:
            raise CloudflareBlockedError(
                "subs4series hit a Cloudflare block and no FlareSolverr URL is configured"
            )
        _check_service_endpoint(endpoint, "subs4series flaresolverr_url")
        url = _check_subs4series_url(url)
        timeout_ms = _flaresolverr_timeout_ms(config)
        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": timeout_ms,
        }
        if self._flaresolverr_cookies:
            payload["cookies"] = [
                {"name": name, "value": value}
                for name, value in self._flaresolverr_cookies.items()
            ]
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout_ms / 1000 + 2) as response:
                response_body = response.read(MAX_DOWNLOAD_BYTES + 1)
                if len(response_body) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("subs4series FlareSolverr response exceeded size limit")
        except urllib.error.HTTPError as error:
            error.close()
            raise CloudflareBlockedError(f"subs4series FlareSolverr request failed: {error}") from error
        except Exception as error:
            raise CloudflareBlockedError(f"subs4series FlareSolverr request failed: {error}") from error

        try:
            payload = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CloudflareBlockedError("subs4series FlareSolverr returned invalid JSON") from error
        if not isinstance(payload, dict):
            raise CloudflareBlockedError("subs4series FlareSolverr returned invalid JSON")
        if payload.get("status") not in (None, "ok"):
            message = payload.get("message") or "FlareSolverr did not solve the challenge"
            raise CloudflareBlockedError(f"subs4series {message}")

        solution = payload.get("solution")
        if not isinstance(solution, dict):
            solution = {}
        response_text = solution.get("response")
        if response_text is None:
            raise CloudflareBlockedError("subs4series FlareSolverr response had no page body")
        body = response_text if isinstance(response_text, bytes) else str(response_text).encode("utf-8")
        if _is_cloudflare_challenge(solution.get("status") or 200, solution.get("headers") or {}, body):
            raise CloudflareBlockedError("subs4series FlareSolverr response is still a Cloudflare block")
        self._store_flaresolverr_solution(solution)
        return body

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
                    self._scraper.cookies.set(name, value, domain=".subs4series.com")
                except Exception:
                    pass

    def _get_scraper(self):
        if not self._scraper_initialized:
            self._scraper = _create_cloudscraper(self._flaresolverr_user_agent or self._user_agent)
            self._scraper_initialized = True
        return self._scraper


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
        fallback_options = dict(options)
        fallback_options.pop("enable_cookie_persistence", None)
        return _close_replaced_adapters(cloudscraper.create_scraper(**fallback_options))


def _normalize_headers(headers):
    return {
        str(key).lower(): str(value)
        for key, value in (headers or {}).items()
    }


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
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(data, dict):
        return None
    if not isinstance(rules, dict):
        rules = {}
    challenge = data.get("challenge") or {}
    if isinstance(challenge, str):
        challenge = {
            "id": data.get("id") or challenge,
            "randomData": challenge,
        }
    if not isinstance(challenge, dict):
        return None
    if "randomData" not in challenge or "id" not in challenge:
        return None
    if not isinstance(challenge["id"], str) or not isinstance(challenge["randomData"], str):
        return None
    try:
        raw_difficulty = challenge.get("difficulty", rules.get("difficulty", 4))
        if isinstance(raw_difficulty, bool):
            return None
        difficulty = int(raw_difficulty)
    except (TypeError, ValueError, OverflowError):
        return None
    if difficulty < 0:
        return None
    return {
        "id": challenge["id"],
        "randomData": challenge["randomData"],
        "difficulty": difficulty,
        "method": challenge.get(
            "method",
            challenge.get("algorithm", rules.get("method", rules.get("algorithm", "fast"))),
        ),
    }


def _solve_pow(random_data, difficulty, deadline=None):
    if difficulty < 0 or difficulty > MAX_POW_DIFFICULTY:
        raise ServiceUnavailable("subs4series Anubis stage=proof_of_work budget_exhausted")
    prefix = "0" * difficulty
    for nonce in range(MAX_POW_ITERATIONS):
        if deadline is not None and time.monotonic() >= deadline:
            raise ServiceUnavailable("subs4series Anubis stage=proof_of_work budget_exhausted")
        digest = hashlib.sha256(f"{random_data}{nonce}".encode("utf-8")).hexdigest()
        if digest.startswith(prefix):
            return nonce, digest
    raise ServiceUnavailable("subs4series Anubis stage=proof_of_work budget_exhausted")


def _solve_preact(random_data, difficulty):
    delay = min(max(0, difficulty) * 0.125, MAX_ANUBIS_DELAY_SECONDS)
    return hashlib.sha256(random_data.encode("utf-8")).hexdigest(), delay


def _remaining(deadline, stage):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ServiceUnavailable(f"subs4series Anubis stage={stage} budget_exhausted")
    return remaining


def _request_timeout(timeout, deadline, stage):
    return min(timeout, _remaining(deadline, stage))


def _connect_read_timeout(timeout, deadline, stage):
    remaining = _remaining(deadline, stage)
    return (min(10, remaining), min(timeout, remaining))


def _budget_sleep(seconds, deadline, stage):
    # The delay comes from the challenge page; never wait past the call's budget for it.
    if seconds >= _remaining(deadline, stage):
        raise ServiceUnavailable(f"subs4series Anubis stage={stage} budget_exhausted")
    time.sleep(seconds)


def solve_anubis_challenge(session, challenge_url, timeout=HTTP_TIMEOUT_SECONDS, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + SITE_CALL_BUDGET_SECONDS
    parsed = urllib.parse.urlparse(challenge_url)
    expected_origin = _check_service_endpoint(challenge_url, "subs4series Anubis challenge")

    def _same_anubis_origin(candidate):
        if _check_service_endpoint(candidate, "subs4series Anubis redirect") != expected_origin:
            raise ValueError("subs4series Anubis redirect left challenge origin")
        return str(candidate)

    query = urllib.parse.parse_qs(parsed.query)
    redir = query.get("redir", [parsed.path])[0]
    base = f"{parsed.scheme}://{parsed.netloc}"
    challenge_page_url = challenge_url if challenge_url.startswith("http") else base + challenge_url
    started = time.monotonic()

    response = _session_request(
        session,
        "GET",
        challenge_page_url,
        _same_anubis_origin,
        timeout=_connect_read_timeout(timeout, deadline, "challenge_fetch"),
    )
    challenge = _extract_anubis_challenge(getattr(response, "text", ""))
    if not challenge:
        return None

    method = challenge["method"]
    if method == "metarefresh":
        redirect_url = _same_anubis_origin(urllib.parse.urljoin(base + "/", html.unescape(challenge["redirect_url"])))
        delay = challenge.get("delay", 1)
        if delay < 0 or delay > MAX_ANUBIS_DELAY_SECONDS:
            raise ServiceUnavailable("subs4series Anubis stage=pass_submit budget_exhausted")
        _budget_sleep(delay, deadline, "pass_submit")
        solved = _session_request(
            session,
            "GET",
            redirect_url,
            _same_anubis_origin,
            timeout=_connect_read_timeout(timeout, deadline, "pass_submit"),
        )
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)
    elif method == "preact":
        result, delay = _solve_preact(challenge["randomData"], challenge["difficulty"])
        _budget_sleep(delay, deadline, "pass_submit")
        params = {
            "id": challenge["id"],
            "result": result,
            "redir": redir,
            "elapsedTime": str(int((time.monotonic() - started) * 1000)),
        }
        solved = session.get(
            f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?{urllib.parse.urlencode(params)}",
            timeout=_connect_read_timeout(timeout, deadline, "pass_submit"),
            allow_redirects=False,
        )
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)
    else:
        nonce, digest = _solve_pow(challenge["randomData"], challenge["difficulty"], deadline=deadline)
        params = {
            "id": challenge["id"],
            "response": digest,
            "nonce": str(nonce),
            "redir": redir,
            "elapsedTime": str(int((time.monotonic() - started) * 1000)),
        }
        solved = session.get(
            f"{base}/.within.website/x/cmd/anubis/api/pass-challenge?{urllib.parse.urlencode(params)}",
            timeout=_connect_read_timeout(timeout, deadline, "pass_submit"),
            allow_redirects=False,
        )
        if getattr(solved, "cookies", None):
            session.cookies.update(solved.cookies)

    cookies = {}
    for cookie in getattr(session, "cookies", []) or []:
        if "anubis" in cookie.name.lower() or cookie.name == "PHPSESSID":
            cookies[cookie.name] = cookie.value
    return cookies or None


def _is_cloudflare_challenge(status_code, headers, body):
    normalized_headers = _normalize_headers(headers)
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


def _is_cloudflare_exception(error):
    text = f"{error.__class__.__name__} {error}".lower()
    return "cloudflare" in text or "challenge" in text


def _flaresolverr_url(config):
    return str((config or {}).get("flaresolverr_url") or "").strip()


def _flaresolverr_timeout_ms(config):
    try:
        timeout = int((config or {}).get("flaresolverr_timeout_ms") or DEFAULT_FLARESOLVERR_TIMEOUT_MS)
    except (TypeError, ValueError):
        timeout = DEFAULT_FLARESOLVERR_TIMEOUT_MS
    return max(MIN_FLARESOLVERR_TIMEOUT_MS, min(timeout, MAX_FLARESOLVERR_TIMEOUT_MS))


def _cookie_header(cookies):
    if not cookies:
        return ""
    return "; ".join(
        f"{name}={value}"
        for name, value in cookies.items()
        if name and value is not None
    )


def _browser_headers(referer=None, user_agent=None, cookies=None):
    headers = {
        "User-Agent": user_agent or USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "el,en-US;q=0.9,en;q=0.8",
    }
    cookie = _cookie_header(cookies)
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    return headers


def _video_titles(video):
    titles = []
    for key in ("series", "original_series"):
        if _coerce_text(video.get(key)):
            titles.append(str(video[key]))
    for key in ("alternative_series", "alternative_titles"):
        value = video.get(key)
        if isinstance(value, str):
            titles.append(value)
        elif isinstance(value, (list, tuple)):
            titles.extend(str(item) for item in value if _coerce_text(item))
    seen = set()
    unique = []
    for title in titles:
        normalized = _normalize(title)
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique.append(title)
    return unique


def _episode_url(show_path, video):
    try:
        season = int(video.get("season"))
        episode = int(video.get("episode"))
    except (TypeError, ValueError):
        return None
    path = (show_path or "").strip("/")
    if not path:
        return None
    if not path.startswith("tv-series/"):
        path = f"tv-series/{path}"
    return f"{BASE_URL}/{path}/season-{season}/episode-{episode}"


def _season_url(show_path, season):
    path = (show_path or "").strip("/")
    if not path or season is None:
        return None
    if not path.startswith("tv-series/"):
        path = f"tv-series/{path}"
    return f"{BASE_URL}/{path}/season-{season}"


def _listing_pages_to_read(text):
    """The p-N pages of a season listing to read after its first page.

    The site numbers the second page p-1. Past MAX_SEASON_LISTING_PAGES the last page is
    kept, since the packs filed under episode 0 sort to the end of the listing.
    """
    last = max((int(match.group("page")) for match in _LISTING_PAGE_RE.finditer(_decode(text))), default=0)
    pages = list(range(1, last + 1))
    if len(pages) >= MAX_SEASON_LISTING_PAGES:
        pages = pages[: MAX_SEASON_LISTING_PAGES - 2] + [last]
    return pages


def pack_seasons(release):
    """The seasons a season-pack release name covers, or an empty set for any other name.

    "Showname S01 1080p BluRay x264-GRP" and "Showname S01E0 - - 1080p-GRP" (the site's
    episode 0) are packs of season 1, "Showname S01-S03" of seasons 1 to 3, and
    "Showname S01E01-E10" a pack of part of season 1. A name with one or two episodes, such
    as "Showname S01E24-25", "Showname Season1-Episode12" or "Showname Season 1 - 05", is
    not a pack.
    """
    season, episodes = _season_episodes(release)
    if season is not None:
        return {season} if episodes == (0,) or len(episodes) > 2 else set()
    text = (_coerce_text(release) or "").lower()
    for pattern in _SEASON_RANGE_RES:
        seasons = pattern.search(text)
        if seasons and int(seasons.group("first")) < int(seasons.group("last")):
            return set(range(int(seasons.group("first")), int(seasons.group("last")) + 1))
    single = _SEASON_ONLY_RE.search(_normalize(release))
    return {int(single.group("season"))} if single else set()


def pack_holds(release, season, episode):
    """True when a release name is a season pack that holds that episode of that season.

    A pack of a whole season holds every episode. A range such as "S01E01-E10" holds only
    its own episodes, even when the name calls it the complete season: "S04E60-81 - Complete
    Season" numbers its files 60 to 81, so no other episode number can be taken out of it.
    """
    pack_season, episodes = _season_episodes(release)
    if season in pack_seasons(release):
        # A whole season ("S01", "S01E0"), or a range of it: "S01E01-E10", "Season 1 Episodes 13-22".
        if not episodes or episodes == (0,):
            return True
        return len(episodes) > 2 and episode in episodes
    # A miniseries pack names no season, "Episodes 1-10" or "(All Episodes)". The site files it
    # under its season, so it is read as a pack of the season searched.
    if pack_season is None and not pack_seasons(release):
        if len(episodes) > 2:
            return episode in episodes
        return not episodes and bool(_WHOLE_SEASON_RE.search(_normalize(release)))
    return False


def _season_pack_rows(text, season, episode):
    return [item for item in parse_episode_page(text) if pack_holds(item["release_info"], season, episode)]


def _pages_for_year(pages, video_year):
    """The shows whose first-air year is the video's, when the title names several.

    Subs4Series lists no IMDb/TVDB ids, so shows sharing a title are told apart by the year in
    each page's header, the same first-air year Bazarr+ sends for an episode. With no show of
    that year, those one year off are kept, for a premiere the two sources date differently.
    With one show, no video year, or no show within a year, every page is kept as before.
    """
    year = _safe_int(video_year)
    if len(pages) < 2 or year is None:
        return pages
    same_year = [page for page in pages if page[1] == year]
    if same_year:
        return same_year
    year_off = [page for page in pages if page[1] is not None and abs(page[1] - year) == 1]
    return year_off or pages


def _select_pages(pages, video_year):
    """The episode pages to take subtitles from, each (url, page_year, items, exact_title, show_path).

    exact_title is False for a show matched only by ignoring a trailing "(US)" or "(2005)"
    qualifier. Ignoring one can land on another country's show, so such a show counts only
    when its page-header year is within a year of the video's, even when it is the only one:
    Sonarr's "The Office (UK)" (2001) must not take the site's US (2005) or 2024 show.

    With a video year, exact and qualified shows compete on it: a site with both "Shameless"
    (2004, UK) and "Shameless (US)" (2011) gives a 2011 video the US show. The same year wins
    over one year off. With no show within a year, the exact titles are kept as before, and
    without a video year, an exact title wins outright.
    """
    year = _safe_int(video_year)
    exact = [page for page in pages if page[3]]
    qualified = [page for page in pages if not page[3]]
    if year is None:
        return exact or qualified
    qualified = [page for page in qualified if page[1] is not None and abs(page[1] - year) <= 1]
    dated = [page for page in exact + qualified if page[1] is not None and abs(page[1] - year) <= 1]
    if dated:
        return _pages_for_year(dated, year)
    return exact or qualified


def _split_trailing_parens(text):
    if "\n" in text:
        return None
    stripped = text.rstrip()
    if not stripped.endswith(")"):
        return None
    open_idx = stripped.rfind("(")
    if open_idx < 0:
        return None
    inner = stripped[open_idx + 1:-1]
    if "(" in inner or ")" in inner:
        return None
    return stripped[:open_idx].rstrip(), inner.strip()


def _parse_title_qualifier(text):
    parts = _split_trailing_parens(text)
    if not parts:
        return None
    title, inner = parts
    if len(inner) == 4 and inner.isascii() and inner.isdigit():
        return title, None, int(inner)
    if len(inner) == 2 and inner.isascii() and inner.isalpha():
        return title, inner.lower(), None
    return None


def _split_title_qualifier(value):
    """("Shameless", "us", None) for "Shameless (US)", ("Doctor Who", None, 2005) for "Doctor Who (2005)"."""
    text = _coerce_text(value)
    parsed = _parse_title_qualifier(text)
    if not parsed:
        return text, None, None
    title, country, year = parsed
    return title.strip(), country, year


def _title_matches_without_qualifier(candidate, title, year=None):
    candidate_title, candidate_country, candidate_year = _split_title_qualifier(candidate)
    video_title, video_country, video_year = _split_title_qualifier(title)
    candidate_norm = _normalize(candidate_title)
    if not candidate_norm or candidate_norm != _normalize(video_title):
        return False
    if candidate_country and video_country and candidate_country != video_country:
        return False
    if candidate_year is not None:
        # A site title dated "(2005)" sits beside others of that name: as in _title_matches,
        # take it only for a video of that very year, never by default.
        return candidate_year == (video_year or _safe_int(year))
    return True


def _http_status(error):
    status = getattr(error, "code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return _safe_int(status)


def _title_aliases(value):
    """The names a site title goes by: "Vis a Vis (Locked Up)" is both "Vis a Vis" and "Locked Up".

    The site puts a foreign show's English title in brackets after its original one, while
    Sonarr may send either. A "(US)" or "(2005)" qualifier is no alias; _split_title_qualifier
    handles those.
    """
    text = _coerce_text(value)
    aliases = [text]
    parts = _split_trailing_parens(text)
    if parts and _parse_title_qualifier(text) is None:
        title, alias = parts
        if title and alias:
            aliases.extend([title, alias])
    return aliases


def _title_matches(candidate, title, year=None):
    title_norm = _normalize(title)
    for alias in _title_aliases(candidate):
        candidate_norm = _normalize(alias)
        if candidate_norm == title_norm or (year and candidate_norm == f"{title_norm} {year}"):
            return True
    return False


def _series_title_from_page(text):
    header = _dates_header(text)
    match = re.search(r"<u\b[^>]*>(?P<title>.*?)</u>", header, re.I | re.S)
    if match:
        return _strip_tags(match.group("title"))
    match = re.search(r"<meta\b(?=[^>]*property=[\"']og:title[\"'])(?=[^>]*content=[\"'](?P<title>[^\"']+)[\"'])", text, re.I | re.S)
    if match:
        title = html.unescape(match.group("title"))
        title = re.sub(r"\bTV series\b.*", "", title, flags=re.I).strip()
        return title or None
    return None


def _series_year_from_page(text):
    header = _dates_header(text)
    match = re.search(r"\(((?:19|20)\d{2})\)", header)
    return int(match.group(1)) if match else None


def _dates_header(text):
    match = re.search(
        r"<td\b(?=[^>]*\bid=[\"']dates_header_br[\"'])[^>]*>(?P<body>.*?)(?=</td>)",
        text,
        re.I | re.S,
    )
    return match.group("body") if match else ""


def _language_from_row(row):
    for tag_match in _IMG_RE.finditer(row):
        src = _attr(tag_match.group(0), "src")
        match = re.search(r"/(?P<alpha2>[a-z]{2})\.gif(?:\?|$)", src or "", re.I)
        if not match:
            continue
        alpha2 = match.group("alpha2").lower()
        language = ALPHA2_TO_ALPHA3.get(alpha2)
        if language:
            return language, alpha2
    return None, None


def _release_from_row(row):
    match = _B_RE.search(row)
    return _strip_tags(match.group("text")) if match else None


def _detail_url_from_row(row):
    for tag_match in _ANCHOR_RE.finditer(row):
        href = _attr(tag_match.group(0), "href")
        if href and re.search(r"/(?:greek|english)-subtitles/", href, re.I):
            return _absolute_url(href)
    return None


def _uploader_from_row(row):
    match = re.search(r"Uploaded\s+by\s*<a\b[^>]*>\s*<b\b[^>]*>(?P<name>.*?)</b>", row, re.I | re.S)
    if match:
        return _strip_tags(match.group("name"))
    names = [_strip_tags(match.group("text")) for match in _B_RE.finditer(row)]
    return names[1] if len(names) > 1 else None


def _downloads_from_row(row):
    match = re.search(r"<b\b[^>]*>\s*(?P<count>\d+)\s*</b>\s*DLs", row, re.I)
    return int(match.group("count")) if match else None


def _year_from_row(row):
    match = re.search(r"Year:\s*((?:19|20)\d{2})", row, re.I)
    return int(match.group(1)) if match else None


def _series_from_release(release):
    cleaned = re.split(r"\bs\d{1,2}e\d{1,3}\b|\b\d{1,2}x\d{1,3}\b", release or "", maxsplit=1, flags=re.I)[0]
    return cleaned.strip(" -._") or None


def _direct_download_target(text):
    for tag_match in _ANCHOR_RE.finditer(text):
        tag = tag_match.group(0)
        if "style55ws" not in (_attr(tag, "class") or ""):
            continue
        href = _attr(tag, "href")
        if href:
            return href
    return None


def _form_download_target(text):
    for tag_match in _FORM_RE.finditer(text):
        tag = tag_match.group(0)
        method = (_attr(tag, "method") or "").lower()
        if method and method != "post":
            continue
        action = _attr(tag, "action")
        if action:
            return action
    return None


def _has_captcha(text):
    return bool(_captcha_site_key(text) or "g-recaptcha" in text or "grecaptcha" in text)


def _captcha_is_invisible(text):
    """Whether the gate's reCAPTCHA is the invisible kind, which a solver handles differently.

    The live getSub gate is a visible v2 checkbox (a plain g-recaptcha div); an invisible one
    is marked data-size="invisible" or run through grecaptcha.execute().
    """
    widget = re.search(r"<[^>]*\bg-recaptcha\b[^>]*>", text, re.I)
    if widget and re.search(r"""data-size=["']invisible["']""", widget.group(0), re.I):
        return True
    return "grecaptcha.execute" in text


def _host_captcha():
    """The host bridge when Bazarr+ grants this plugin its captcha service, otherwise None.

    The bridge exists only inside a Provider Hub worker; anywhere else there is none.
    """
    try:
        import bazarr_host as host  # type: ignore[import-not-found]
    except ImportError:
        return None
    granted = getattr(host, "granted", None)
    if not callable(granted) or not callable(getattr(host, "solve_recaptcha", None)):
        return None
    try:
        return host if HOST_CAPTCHA_CAPABILITY in tuple(granted() or ()) else None
    except Exception:
        return None


def _host_captcha_response(gate_text, page_url):
    """A response token for the gate from the captcha service Bazarr+ offers, or None without one.

    None when the host grants no service, the gate names no site key, or the host has no vendor set
    up: the caller then goes on as without a solver. Any other refusal (busy, timed out, unsolved) is
    a short-lived block and raised as APIThrottled, so the host sits the provider out and retries.
    """
    host = _host_captcha()
    site_key = _captcha_site_key(gate_text)
    if host is None or not site_key:
        return None
    host_error = getattr(host, "HostCallError", None)
    try:
        token = host.solve_recaptcha(site_key, page_url, _captcha_is_invisible(gate_text))
    except Exception as error:
        if host_error is None or not isinstance(error, host_error):
            raise
        if getattr(error, "code", None) in HOST_CAPTCHA_ABSENT_CODES:
            logger.info("subs4series: Bazarr+ offers no captcha service to solve the download gate: %s", error)
            return None
        raise APIThrottled(
            f"subs4series showed a reCAPTCHA gate and Bazarr+'s captcha service did not solve it: {error}. "
            "The host retries later."
        ) from error
    if not isinstance(token, str) or not token:
        raise APIThrottled(
            "subs4series showed a reCAPTCHA gate and Bazarr+'s captcha service returned no answer. "
            "The host retries later."
        )
    return token


def _captcha_configured(config):
    return bool(config.get("captcha_response") or _coerce_text(config.get("captcha_solver_url")))


def _page_title(text):
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    title = " ".join(html.unescape(match.group(1)).split()) if match else ""
    return title[:80] or "none"


def _captcha_site_key(text):
    for pattern in (
        r"g-recaptcha\b[^>]*\bdata-sitekey=[\"'](?P<key>[^\"']+)[\"']",
        r"grecaptcha\.execute\([\"'](?P<key>[^\"']+)[\"']",
    ):
        match = re.search(pattern, text, re.I | re.S)
        if match:
            return html.unescape(match.group("key"))
    return None


def _absolute_url(value):
    value = html.unescape((value or "").strip())
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("http://") or value.startswith("https://"):
        return value
    if value.startswith("/"):
        return f"{BASE_URL}{value}"
    return f"{BASE_URL}/{value.lstrip('/')}"


def _show_path_from_url(url):
    parsed = urllib.parse.urlparse(_absolute_url(url))
    path = parsed.path.strip("/")
    if path.startswith("tv-series/"):
        return path
    marker = "/tv-series/"
    if marker in path:
        return path.split(marker, 1)[1]
    return None


def _attr(tag, name):
    match = re.search(rf"\b{name}\s*=\s*([\"'])(?P<value>.*?)\1", tag or "", re.I | re.S)
    return html.unescape(match.group("value")) if match else None


def _strip_tags(value):
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", value or ""))).strip()


def _decode(body):
    if isinstance(body, str):
        return body
    for encoding in ("utf-8", "windows-1253", "iso-8859-7", "latin-1"):
        try:
            return (body or b"").decode(encoding)
        except UnicodeDecodeError:
            continue
    return (body or b"").decode("utf-8", errors="replace")


def _coerce_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _normalize(value):
    value = unicodedata.normalize("NFKD", _coerce_text(value)).encode("ascii", "ignore").decode("ascii")
    return _NON_ALNUM_RE.sub(" ", value.lower()).strip()


def _tokens(value):
    return _normalize(value).split()


def _slug(value):
    slug = "-".join(_tokens(value))[:90]
    return slug or "subtitle"


def _normalize_release_group(value):
    return re.sub(r"[^a-z0-9]+", "", (_coerce_text(value) or "").lower())


def _season_episodes(name):
    """(season, episodes) of a release or file name, or (None, ()) without an episode marker.

    A double episode gives both: "S01E24-25" is (1, (24, 25)), and a range every episode:
    "S01E01-E10" is (1, (1, ..., 10)). A miniseries name without a season gives (None,
    episodes): "Part5" is (None, (5,)).
    """
    text = (_coerce_text(name) or "").replace("\u00d7", "x")
    normalized = _normalize(text)
    double = _SXXEXXEXX_RE.search(normalized)
    if double and int(double.group("second")) == int(double.group("episode")) + 1:
        episode = int(double.group("episode"))
        return int(double.group("season")), (episode, episode + 1)
    for pattern in (_SXXEXX_RE, _SXXXX_RE, _X_EPISODE_RE, _SEASON_EPISODE_WORDS_RE):
        match = pattern.search(normalized)
        if match:
            season, episode = int(match.group("season")), int(match.group("episode"))
            return season, _episode_run(text, episode)
    for match in _EPISODE_SEASON_RE.finditer(text.lower()):
        ep_digits = match.group("episode").lstrip("0") or "0"
        season_digits = match.group("season").lstrip("0") or "0"
        if len(ep_digits) <= 3 and len(season_digits) <= 2:
            return int(season_digits), (int(ep_digits),)
    for pattern in _EPISODE_RANGE_WORDS_RES:
        match = pattern.search(normalized)
        if match and int(match.group("first")) < int(match.group("last")) <= int(match.group("first")) + MAX_EPISODE_RANGE:
            return None, tuple(range(int(match.group("first")), int(match.group("last")) + 1))
    match = _EPISODE_ONLY_RE.search(normalized)
    if match:
        return None, _episode_run(text, int(match.group("episode")))
    return None, ()


def _episode_run(text, episode):
    """The episodes a name gives from its first one: (episode,), or more for "E24-25"."""
    text = text.lower()
    for run in _EPISODE_RUN_RE.finditer(text):
        last = int(run.group("last"))
        if int(run.group("first")) != episode or not episode < last <= episode + MAX_EPISODE_RANGE:
            continue
        end = run.end()
        while (chained := _EPISODE_CHAIN_RE.match(text, end)) and int(chained.group("next")) == last + 1:
            last, end = last + 1, chained.end()
        return tuple(range(episode, last + 1))
    return (episode,)


def _matches_token(value, normalized_text):
    if not _coerce_text(value):
        return False
    token = _normalize(value)
    if token in normalized_text.split():
        return True
    aliases = {
        "blu ray": {"bluray", "brrip", "bdrip"},
        "bluray": {"bluray", "brrip", "bdrip"},
        "web": {"web", "webdl", "webrip"},
        "web dl": {"webdl", "web"},
        "webrip": {"webrip", "web"},
        "hdtv": {"hdtv"},
    }
    return bool(aliases.get(token, set()) & set(normalized_text.split()))


def _alpha3_for_language(language):
    if isinstance(language, str):
        return language
    if isinstance(language, dict):
        return language.get("alpha3")
    return None


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _format_from_filename(filename):
    return _subtitle_extension(filename or "") or "srt"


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


def _is_rar_archive(body):
    return bool(body) and (
        body.startswith(b"Rar!\x1a\x07\x00")
        or body.startswith(b"Rar!\x1a\x07\x01\x00")
    )


def _content_payload(content, subtitle_format="srt"):
    # Do not guess an encoding. The host runs chardet via Subtitle.normalize(); a worker
    # guess (especially a legacy codepage that never fails to decode) only reintroduces
    # mojibake. Leave encoding unset and let the host normalize.
    content = _normalize_line_endings(content or b"")
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format or "srt",
        "empty": False,
    }


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    return "application/x-subrip"


def _normalize_line_endings(content):
    return content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sleep(config):
    delay_ms = 0
    try:
        delay_ms = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay_ms = 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000)
