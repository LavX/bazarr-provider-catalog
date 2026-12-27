"""GreekSubs.pro provider for the Bazarr+ Provider Hub catalog."""

import base64
import contextlib
import contextvars
import email.message
import functools
import hashlib
import http.cookiejar
import json
import os
import re
import threading
import time
import types
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import ua_generator
from guessit import guessit
from ua_generator.options import Options

PROVIDER_ID = "greeksubspro"
BASE_URL = "https://greeksubs.pro"
LOGIN_URL = f"{BASE_URL}/login.php"
LIVE_SEARCH_URL = f"{BASE_URL}/ajax/live_search.php"
SEARCH_PAGE_URL = f"{BASE_URL}/search.php"
MOVIE_URL = BASE_URL + "/movie_details.php?id={id}"
SEASON_URL = BASE_URL + "/season_details.php?show_id={id}&season={season}"
DOWNLOAD_URL = BASE_URL + "/download.php?id={id}"
HTTP_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RESULTS = 25
MAX_SEARCH_NAMES = 3
LIVE_SEARCH_LIMIT = 10
SEARCH_PAGE_SIZE = 25
MAX_SEARCH_PAGES = 4
MAX_EPISODE_SPAN = 30
CALL_BUDGET_SECONDS = 60

GREEK_LANGUAGE = {"alpha3": "ell", "alpha2": "el", "hi": False, "forced": False}
GREEK_ALPHA3 = frozenset({"ell", "gre"})
SUBTITLE_FORMATS = ("srt", "vtt")
LOGIN_REJECTED_MARKER = b"Invalid username or password"
SUBTITLE_MISSING_MARKER = b"Subtitle not found"
# download.php serves single subtitle files; an archive in its place is not one.
ARCHIVE_SIGNATURES = (b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")

# The deadline of the current search or download. A context variable rather than an
# attribute, so that calls running at once on one provider keep their own deadlines.
_DEADLINE = contextvars.ContextVar("greeksubspro_deadline", default=None)

_WS_RE = re.compile(r"\s+")
_NON_ALNUM_ASCII_RE = re.compile(r"[^a-z0-9]+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_EPISODE_CARD_ID_RE = re.compile(r"^episode-(\d+)$")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
# A trailing "(2005)" year or "(US)" country, as Sonarr and Radarr name some titles.
_QUALIFIER_INNER_RE = re.compile(r"^(?:(?:19|20)\d{2}|[A-Za-z]{2})$")
_TRAILING_YEAR_RE = re.compile(r"\((19\d{2}|20\d{2})\)\s*$")
_SXE_RE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})", re.I)
_NXNN_RE = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2})(?![a-z0-9])", re.I)
# What may follow a first episode: "E02", "-E02", "-02" (a range), or "-1x02".
_SXE_TAIL_RE = re.compile(r"[ ._]*(?:(-)[ ._]*)?e(\d{1,3})|-(\d{1,3})(?![a-z0-9])", re.I)
_NXNN_TAIL_RE = re.compile(r"-(?:\d{1,2}x)?(\d{2})(?![a-z0-9])", re.I)
_CARD_HREF_RE = re.compile(r"^(?P<kind>movie|show)_details\.php\?id=(?P<id>\d+)$", re.I)
_LEADING_YEAR_RE = re.compile(r"^(\d{4})")


class _TitlePageParser(HTMLParser):
    """Subtitle rows of a movie_details.php or season_details.php page.

    Rows are ``div.subtitle-item[data-subtitle-id]``. On a season page each row sits in
    the ``div.episode-card#episode-<n>`` of its episode. Only ``div`` nesting is counted,
    so void or stray tags of other kinds cannot end a row or a card early.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.page_title = ""
        self.year = None
        self.rows = []
        self._div_depth = 0
        self._episode = None
        self._episode_depth = None
        self._row = None
        self._row_depth = None
        self._capture = None
        self._capture_text = []
        self._in_title = False
        self._title_text = []
        self._anchor_depth = 0
        self._year_pending = False

    def handle_starttag(self, tag, attrs):
        attrs_dict = {name: value or "" for name, value in attrs}
        classes = attrs_dict.get("class", "").split()
        if tag == "title":
            self._in_title = True
            self._title_text = []
            return
        if tag == "a":
            self._anchor_depth += 1
        if tag == "div":
            self._div_depth += 1
            card = _EPISODE_CARD_ID_RE.match(attrs_dict.get("id", ""))
            if "episode-card" in classes and card:
                self._episode = int(card.group(1))
                self._episode_depth = self._div_depth
            subtitle_id = attrs_dict.get("data-subtitle-id", "")
            if self._row is None and "subtitle-item" in classes and subtitle_id.isdigit():
                self._row = {
                    "subtitle_id": subtitle_id,
                    "episode": self._episode,
                    "language": "",
                    "release_tag": "",
                    "quality": "",
                    "original_name": "",
                    "uploader": "",
                    "downloads": 0,
                    "uploaded": "",
                }
                self._row_depth = self._div_depth
            return
        if tag == "i" and "fa-calendar-alt" in classes and self._row is None:
            self._year_pending = True
            return
        if self._row is None:
            return
        if tag == "span" and "lang-flag" in classes and not self._row["language"]:
            self._row["language"] = attrs_dict.get("data-lang", "").strip().lower()
        elif tag == "span" and "release-tag" in classes and not self._row["release_tag"]:
            self._start_capture("release_tag", "span")
        elif tag == "span" and "quality-tag" in classes and not self._row["quality"]:
            self._start_capture("quality", "span")
        elif tag == "span" and "upload-time" in classes:
            self._start_capture("uploaded", "span")
        elif tag == "p" and "original-name" in classes:
            self._start_capture("original_name", "p")
        elif tag == "a" and "user-profile-link" in classes:
            self._start_capture("uploader", "a")
        elif tag == "i" and "fa-download" in classes and self._anchor_depth == 0:
            # The meta line's "<i class=fa-download></i> 50" is the download count; the
            # action button carries the same icon inside an anchor.
            self._start_capture("downloads", "span")

    def handle_data(self, data):
        if self._in_title:
            self._title_text.append(data)
        if self._capture:
            self._capture_text.append(data)
        if self._year_pending and data.strip():
            self._year_pending = False
            match = _YEAR_RE.search(data)
            if match and self.year is None:
                self.year = int(match.group(1))

    def handle_endtag(self, tag):
        if tag == "title" and self._in_title:
            self._in_title = False
            self.page_title = _clean_text(" ".join(self._title_text))
        if self._capture and tag == self._capture[1]:
            self._finish_capture()
        if tag == "a" and self._anchor_depth:
            self._anchor_depth -= 1
        if tag != "div" or self._div_depth == 0:
            return
        if self._row is not None and self._div_depth == self._row_depth:
            self._finish_capture()
            self.rows.append(self._row)
            self._row = None
            self._row_depth = None
        if self._episode_depth is not None and self._div_depth == self._episode_depth:
            self._episode = None
            self._episode_depth = None
        self._div_depth -= 1

    def _start_capture(self, field, end_tag):
        self._finish_capture()
        self._capture = (field, end_tag)
        self._capture_text = []

    def _finish_capture(self):
        if not self._capture or self._row is None:
            self._capture = None
            return
        field = self._capture[0]
        text = _clean_text(" ".join(self._capture_text))
        self._capture = None
        if field == "downloads":
            self._row["downloads"] = _int_from_text(text)
        elif text and not self._row.get(field):
            self._row[field] = text


def parse_title_page(body):
    """``{"page_title", "year", "rows"}`` of a GreekSubs.pro movie or season page."""
    parser = _TitlePageParser()
    parser.feed(_decode(body))
    parser.close()
    return {"page_title": parser.page_title, "year": parser.year, "rows": parser.rows}


def parse_live_search(body):
    """Normalized results of ``ajax/live_search.php``; raises on a non-JSON reply."""
    try:
        data = json.loads(_decode(body))
    except ValueError as error:
        raise ValueError("GreekSubs.pro live search did not return JSON") from error
    if not isinstance(data, dict) or data.get("success") is not True:
        raise ValueError("GreekSubs.pro live search reported a failure")
    results = []
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        title_id = _positive_int(item.get("id"))
        kind = str(item.get("type") or "")
        if title_id is None or kind not in {"movie", "tv_show"}:
            continue
        date = str(item.get("date") or "")
        year_match = _YEAR_RE.match(date)
        results.append(
            {
                "id": title_id,
                "type": kind,
                "title": _clean_text(item.get("title")),
                "title_el": _clean_text(item.get("title_el")),
                "year": int(year_match.group(1)) if year_match else None,
            }
        )
    return results


class _SearchPageParser(HTMLParser):
    """Linear-time parser for ``search.php`` result cards."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self._card = None
        self._field = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = {name.lower(): value or "" for name, value in attrs}
        classes = attrs_dict.get("class", "").split()
        if tag == "a" and "card-link" in classes:
            href_match = _CARD_HREF_RE.match(attrs_dict.get("href", "").strip())
            if href_match:
                self._card = {
                    "id": int(href_match.group("id")),
                    "type": "movie" if href_match.group("kind").lower() == "movie" else "tv_show",
                    "title": "",
                    "title_el": "",
                    "year": None,
                }
                self._field = None
                self._buf = []
                return
        if self._card is None:
            return
        if self._field is not None:
            self._buf.append(" ")
            return
        if tag == "h3" and not self._card["title"]:
            self._field = "title"
            self._buf = []
        elif tag == "h4" and "title-el" in classes and not self._card["title_el"]:
            self._field = "title_el"
            self._buf = []
        elif tag == "span" and "year" in classes and self._card["year"] is None:
            self._field = "year"
            self._buf = []

    def handle_data(self, data):
        if self._field is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._card is None:
            return
        if self._field == "title" and tag == "h3":
            self._card["title"] = _clean_text("".join(self._buf))
            self._field = None
            self._buf = []
        elif self._field == "title_el" and tag == "h4":
            self._card["title_el"] = _clean_text("".join(self._buf))
            self._field = None
            self._buf = []
        elif self._field == "year" and tag == "span":
            year_match = _LEADING_YEAR_RE.match(_clean_text("".join(self._buf)))
            if year_match:
                self._card["year"] = int(year_match.group(1))
            self._field = None
            self._buf = []
        elif tag == "a":
            self.results.append(self._card)
            self._card = None
            self._field = None
            self._buf = []
        elif self._field is not None:
            self._buf.append(" ")


def parse_search_page(body):
    """Result cards of ``search.php``, in the shape parse_live_search returns."""
    parser = _SearchPageParser()
    parser.feed(_decode(body))
    return parser.results


def pick_live_search_match(results, video, names):
    """The live-search result that is this video's movie or series, or None.

    A result must be of the right kind and carry one of the video's names, in English or
    Greek. Among those, the video's year decides; a movie whose year is off by more than
    one is a different film (a remake, an older namesake) and is never taken.
    """
    video = video or {}
    wanted_type = "movie" if video.get("kind") == "movie" else "tv_show"
    wanted_names = {_normalize_name(name) for name in names if _normalize_name(name)}
    candidates = [
        item
        for item in results or []
        if item.get("type") == wanted_type
        and (
            _normalize_name(item.get("title")) in wanted_names
            or _normalize_name(item.get("title_el")) in wanted_names
        )
    ]
    if not candidates:
        return None
    year = _positive_int(video.get("year"))
    if year is not None:
        exact = [item for item in candidates if item.get("year") == year]
        if exact:
            return exact[0]
        close = [item for item in candidates if item.get("year") and abs(item["year"] - year) <= 1]
        if close:
            return close[0]
        if wanted_type == "movie":
            return None
    return candidates[0] if len(candidates) == 1 else None


class _CsrfTokenParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.token = ""

    def handle_starttag(self, tag, attrs):
        if self.token or tag != "input":
            return
        attrs_dict = {name.lower(): value or "" for name, value in attrs}
        if attrs_dict.get("name", "").lower() == "csrf_token":
            self.token = attrs_dict.get("value", "")


def parse_csrf_token(body):
    parser = _CsrfTokenParser()
    parser.feed(_decode(body))
    return parser.token


# Video metadata keys and the guessit property each is compared with.
_RELEASE_PROPERTIES = (
    ("source", "source"),
    ("resolution", "screen_size"),
    ("video_codec", "video_codec"),
    ("audio_codec", "audio_codec"),
    ("release_group", "release_group"),
    ("streaming_service", "streaming_service"),
    ("edition", "edition"),
)


def derive_matches(video, row, title_match):
    """Subliminal-shaped match keys for one subtitle row.

    ``title_match`` holds the resolved title: its year when known. The page was reached
    for this exact video, so title (or series, season and episode) always match. The
    release keys come from guessit on the row's file name, the same parser that gave
    Bazarr+ the video's own values: "AMZN" there is "Amazon Prime" here, "DDP5.1" is
    "Dolby Digital Plus". Nothing is claimed that the row does not show.
    """
    video = video or {}
    kind = video.get("kind")
    guess = _guess_release(_release_text(row), "episode" if kind == "episode" else "movie")
    matches = []
    year = _positive_int(video.get("year"))
    if kind == "movie":
        matches.append("title")
        if year is not None and year in (title_match.get("year"), guess.get("year")):
            matches.append("year")
    else:
        matches.extend(["series", "season", "episode"])
        if year is not None and title_match.get("year") == year:
            matches.append("year")
    for video_key, guess_key in _RELEASE_PROPERTIES:
        wanted = _comparable(video.get(video_key))
        if (wanted and wanted & _comparable(guess.get(guess_key))) or (
            video_key == "release_group" and _names_group(_release_text(row), wanted)
        ):
            matches.append(video_key)
    return matches


def _names_group(text, groups):
    """True when a whole word of the name is the group, as in "... shortbrehd 1080p.bluray".

    guessit finds a group at the end of a scene name; names like that one carry it
    elsewhere. Groups shorter than three letters are left to guessit.
    """
    words = set(_words(text))
    return any(len(group) >= 3 and group in words for group in groups)


def _release_text(row):
    return row.get("original_name") or " ".join(
        part for part in (row.get("release_tag"), row.get("quality")) if part
    )


_EMPTY_GUESS = types.MappingProxyType({})


@functools.lru_cache(maxsize=512)
def _guess_release(text, kind):
    """guessit's reading of a release name, read-only since it is cached; empty when unreadable."""
    if not text:
        return _EMPTY_GUESS
    try:
        return types.MappingProxyType(dict(guessit(text, {"type": kind})))
    except Exception:
        # One unreadable name costs its release keys, not the search.
        return _EMPTY_GUESS


def _comparable(value):
    """A value, or each value of a list, lowercased with punctuation dropped."""
    values = value if isinstance(value, (list, tuple, set)) else [value]
    squashed = (_NON_ALNUM_ASCII_RE.sub("", str(item).lower()) for item in values if item is not None)
    return {item for item in squashed if item}


def _words(text):
    """The lowercase ASCII words of a release name."""
    return [word for word in _NON_ALNUM_ASCII_RE.split(str(text or "").lower()) if word]


def row_covers_episode(row, season, episodes):
    """True when a season-page row holds one of the wanted episodes.

    A row counts for the episode card it sits under, unless its file name names other
    episodes only. A double episode counts for both its episodes, even under the card
    of the first: "Terra_Nova_S01E01-E02" is filed under episode 1 alone.
    """
    markers = _season_episode_markers(row.get("original_name") or "")
    named = any((season, episode) in markers for episode in episodes)
    if row.get("episode") in episodes:
        return not markers or named
    return named


def extract_download(body, payload=None, response_filename="", response_content_type=""):
    payload = payload or {}
    body = body or b""
    if not body:
        raise ValueError("GreekSubs.pro download returned an empty response")
    if (
        body.startswith(ARCHIVE_SIGNATURES)
        or body.lstrip().startswith(SUBTITLE_MISSING_MARKER)
        or _looks_like_html(body, response_content_type)
    ):
        raise ValueError("GreekSubs.pro download did not return a subtitle file")
    subtitle_format = (
        _subtitle_extension(response_filename)
        or _subtitle_extension(payload.get("filename"))
        or _format_from_content_type(response_content_type)
        or _format_from_content(body)
    )
    if not subtitle_format:
        raise ValueError("GreekSubs.pro download did not return a supported subtitle file")
    return {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


class HttpResponse:
    """Status, body and headers of one answer; header names compare case-insensitively."""

    def __init__(self, status, body, headers):
        self.status = int(status)
        self.body = body or b""
        if hasattr(headers, "items"):
            headers = headers.items()
        self.headers = list(headers or [])

    def header(self, name):
        wanted = name.lower()
        for key, value in self.headers:
            if str(key).lower() == wanted:
                return str(value or "")
        return ""


def _require_greeksubspro_url(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("GreekSubs.pro URL must use https://greeksubs.pro") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or host != "greeksubs.pro"
    ):
        raise ValueError("GreekSubs.pro URL must use https://greeksubs.pro")
    return str(url)


class _GreekSubsProRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within greeksubs.pro."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _require_greeksubspro_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ConfigurationError(ValueError):
    """The username or password setting is missing; raised before any request.

    The worker maps this class name onto the host's ConfigurationError.
    """


class AuthenticationError(PermissionError):
    """GreekSubs.pro rejected the configured username or password.

    The worker maps this class name onto the host's AuthenticationError.
    """


class APIThrottled(RuntimeError):
    """GreekSubs.pro kept answering 429 Too Many Requests after the retries.

    The worker maps this class name onto the host's counted APIThrottled: the provider
    sits out the current run and is retried later.
    """


class ServiceUnavailable(RuntimeError):
    """GreekSubs.pro failed with 5xx, could not be reached, or a call ran out of its time budget.

    The worker maps this class name onto the host's ServiceUnavailable.
    """


class GreekSubsProProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        # The PHPSESSID cookie carries the login, so both openers share one jar.
        self._cookie_jar = http.cookiejar.CookieJar()
        cookies = urllib.request.HTTPCookieProcessor(self._cookie_jar)
        self._opener = urllib.request.build_opener(cookies, _GreekSubsProRedirectHandler())
        self._no_redirect_opener = urllib.request.build_opener(cookies, _NoRedirectHandler())
        # Calls that may run at once on one provider share the login, so checking,
        # resetting and renewing it happen under one lock. Each login starts a new
        # session generation: a call refused on an older one renews the session only
        # if no other call already has.
        self._session_lock = threading.Lock()
        self._login_key = None
        self._session_generation = 0

    def search(self, video, languages, config):
        want_normal, want_hi = _requested_variants(languages)
        if not (want_normal or want_hi):
            return []
        video = video or {}
        kind = video.get("kind")
        if kind not in {"movie", "episode"}:
            return []
        season = None
        episodes = []
        if kind == "episode":
            season = _non_negative_int(video.get("season"))
            episodes = _video_episodes(video)
            if season is None or not episodes:
                return []
        config = config or {}
        _require_credentials(config)

        with self._call():
            title_match = self._resolve_title(video, config)
            if title_match is None:
                return []
            if kind == "movie":
                page_url = MOVIE_URL.format(id=title_match["id"])
            else:
                page_url = SEASON_URL.format(id=title_match["id"], season=season)
            _sleep(config)
            response = self._http_fetch(page_url, allow_redirects=False)
        # A season the site lacks (season 0 among them) redirects to the show list.
        if 300 <= response.status < 400:
            return []
        page = parse_title_page(response.body)
        if kind == "movie" and title_match.get("year") is None:
            title_match = dict(title_match, year=page["year"])

        episode = episodes[0] if episodes else None
        results = []
        seen = set()
        for row in page["rows"]:
            if row["language"] != "el" or row["subtitle_id"] in seen:
                continue
            if not want_normal and not is_hearing_impaired(row):
                continue
            if kind == "episode" and not row_covers_episode(row, season, episodes):
                continue
            seen.add(row["subtitle_id"])
            results.append(_result(video, row, page, page_url, title_match, season, episode))
        results.sort(key=lambda item: (item["score"], item["download_count"]), reverse=True)
        return results[:MAX_RESULTS]

    def download(self, provider_payload, language, config):
        del language
        payload = provider_payload or {}
        subtitle_id = str(payload.get("subtitle_id") or "").strip()
        if not subtitle_id.isdigit():
            raise ValueError("GreekSubs.pro download requires a numeric subtitle_id")
        config = config or {}
        _require_credentials(config)
        url = DOWNLOAD_URL.format(id=subtitle_id)
        referer = _same_site_url(payload.get("page_url")) or BASE_URL + "/"

        with self._call():
            generation = self._ensure_logged_in(config)
            _sleep(config)
            response = self._http_fetch(url, referer=referer, allow_redirects=False)
            if _redirects_to_login(response):
                # The site ended the session: log in again, once.
                self._ensure_logged_in(config, expired_generation=generation)
                _sleep(config)
                response = self._http_fetch(url, referer=referer, allow_redirects=False)
                if _redirects_to_login(response):
                    raise AuthenticationError("GreekSubs.pro refused the download after a fresh login")
        if 300 <= response.status < 400:
            raise ValueError("GreekSubs.pro download redirected instead of serving the subtitle")
        return extract_download(
            response.body,
            payload,
            _response_filename(response),
            response.header("content-type"),
        )

    @contextlib.contextmanager
    def _call(self):
        """One search or download: a deadline for every request in it."""
        token = _DEADLINE.set(time.monotonic() + CALL_BUDGET_SECONDS)
        try:
            yield
        finally:
            _DEADLINE.reset(token)

    def _resolve_title(self, video, config):
        kind = video.get("kind")
        tmdb_id = _positive_int(video.get("tmdb_id") if kind == "movie" else video.get("series_tmdb_id"))
        if tmdb_id is not None:
            return {"id": tmdb_id, "year": None, "via": "tmdb_id"}
        names = _search_names(video)
        lookup = dict(video, year=_video_year(video))
        saturated = []
        for name in names:
            _sleep(config)
            query = urllib.parse.urlencode({"query": name})
            body = self._http_request(
                f"{LIVE_SEARCH_URL}?{query}",
                headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            )
            results = parse_live_search(body)
            match = pick_live_search_match(results, lookup, names)
            if match:
                return {"id": match["id"], "year": match.get("year"), "via": "live_search"}
            if len(results) >= LIVE_SEARCH_LIMIT:
                saturated.append(name)
        # The live search stops at its 10 newest hits, so an older title that shares its name
        # with newer ones ("Tron", 1982) never shows there. search.php lists every hit, 25 a
        # page, newest first.
        for name in saturated:
            match = self._search_pages(name, lookup, names, config)
            if match:
                return {"id": match["id"], "year": match.get("year"), "via": "search_page"}
        return None

    def _search_pages(self, name, video, names, config):
        year = _positive_int(video.get("year"))
        for page_number in range(1, MAX_SEARCH_PAGES + 1):
            params = {"q": name}
            if page_number > 1:
                params["page"] = page_number
            _sleep(config)
            body = self._http_request(f"{SEARCH_PAGE_URL}?{urllib.parse.urlencode(params)}")
            results = parse_search_page(body)
            match = pick_live_search_match(results, video, names)
            if match:
                return match
            if len(results) < SEARCH_PAGE_SIZE:
                return None
            years = [item["year"] for item in results if item.get("year")]
            if year is not None and years and min(years) < year - 1:
                return None
        return None

    def _ensure_logged_in(self, config, expired_generation=None):
        """The generation of a live session for these credentials, logging in if needed.

        With ``expired_generation`` the site refused that session: log in again, unless
        another call already renewed it.
        """
        login_key = _login_key(config)
        with self._session_lock:
            if self._login_key == login_key and self._session_generation != expired_generation:
                return self._session_generation
            self._reset_session()
            self._log_in(config)
            self._login_key = login_key
            self._session_generation += 1
            return self._session_generation

    def _log_in(self, config):
        login_page = self._http_fetch(LOGIN_URL)
        token = parse_csrf_token(login_page.body)
        if not token:
            raise RuntimeError("GreekSubs.pro login page did not expose a CSRF token")
        form = urllib.parse.urlencode(
            {
                "csrf_token": token,
                "redirect": "index.php",
                "username": str(config.get("username")),
                "password": str(config.get("password")),
            }
        ).encode()
        response = self._http_fetch(LOGIN_URL, data=form, referer=LOGIN_URL, allow_redirects=False)
        if 300 <= response.status < 400 and not _redirects_to_login(response):
            return
        if LOGIN_REJECTED_MARKER in response.body:
            raise AuthenticationError("GreekSubs.pro login failed, check username and password")
        raise RuntimeError("GreekSubs.pro login returned an unexpected response")

    def _reset_session(self):
        self._login_key = None
        self._cookie_jar.clear()

    def _http_request(self, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None, headers=None):
        return self._http_fetch(url, data=data, timeout=timeout, referer=referer, headers=headers).body

    def _http_fetch(
        self,
        url,
        data=None,
        timeout=HTTP_TIMEOUT_SECONDS,
        referer=None,
        allow_redirects=True,
        headers=None,
    ):
        """An HttpResponse; with allow_redirects=False a 3xx comes back as one, not followed."""
        safe_url = _require_greeksubspro_url(url)
        opener = self._opener if allow_redirects else self._no_redirect_opener
        request = urllib.request.Request(safe_url, data=data, headers=self._request_headers(data, referer, headers))
        for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
            try:
                with opener.open(request, timeout=self._timeout(timeout)) as response:
                    body = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError(f"GreekSubs.pro response exceeded {MAX_RESPONSE_BYTES} bytes")
                    return HttpResponse(response.getcode(), body, response.headers.items())
            except urllib.error.HTTPError as error:
                if error.code not in RETRYABLE_STATUS and not (not allow_redirects and 300 <= error.code < 400):
                    raise
                # Every other HTTPError is consumed here, so its connection is closed here.
                error.close()
                if not allow_redirects and 300 <= error.code < 400:
                    return HttpResponse(error.code, b"", error.headers.items())
                if attempt >= HTTP_MAX_ATTEMPTS:
                    if error.code == 429:
                        raise APIThrottled("GreekSubs.pro kept answering 429 Too Many Requests") from None
                    raise ServiceUnavailable(f"GreekSubs.pro answered HTTP {error.code}") from None
                self._retry_sleep(attempt, error.headers.get("Retry-After") if error.code == 429 else None)
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt >= HTTP_MAX_ATTEMPTS:
                    reason = getattr(error, "reason", None) or error
                    raise ServiceUnavailable(f"GreekSubs.pro could not be reached: {reason}") from None
                self._retry_sleep(attempt, None)
        raise RuntimeError("unreachable GreekSubs.pro retry state")

    def _request_headers(self, data, referer, extra):
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "el-GR,el;q=0.9,en;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers["Origin"] = BASE_URL
        headers.update(extra or {})
        return headers

    @staticmethod
    def _remaining():
        deadline = _DEADLINE.get()
        return None if deadline is None else deadline - time.monotonic()

    def _timeout(self, timeout):
        remaining = self._remaining()
        if remaining is None:
            return timeout
        if remaining <= 0:
            raise ServiceUnavailable(
                f"GreekSubs.pro call ran out of its {CALL_BUDGET_SECONDS}-second budget"
            )
        return min(timeout, remaining)

    def _retry_sleep(self, attempt, retry_after):
        delay = _retry_delay(attempt, retry_after)
        remaining = self._remaining()
        if remaining is not None and delay >= remaining:
            raise ServiceUnavailable(
                f"GreekSubs.pro call ran out of its {CALL_BUDGET_SECONDS}-second budget"
            )
        time.sleep(delay)


def _result(video, row, page, page_url, title_match, season, episode):
    release = _release_info(row, page)
    filename = row.get("original_name") or f"greeksubspro.{_slug(release)}.el.srt"
    matches = derive_matches(video, row, title_match)
    score = _score(matches, row, video.get("kind"))
    hearing_impaired = is_hearing_impaired(row)
    language = dict(GREEK_LANGUAGE, hi=hearing_impaired)
    return {
        "provider": PROVIDER_ID,
        "id": f"greeksubspro-{row['subtitle_id']}",
        "language": language,
        "release_info": release,
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": hearing_impaired,
        "page_link": page_url,
        "download_count": row["downloads"],
        "display": {
            "source": "greeksubs.pro",
            "title": page.get("page_title") or "",
            "uploader": row.get("uploader") or "",
            "downloads": row["downloads"],
            "uploaded": row.get("uploaded") or "",
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": row["subtitle_id"],
            "page_url": page_url,
            "filename": filename,
            "season": season,
            "episode": episode,
        },
    }


def _release_info(row, page):
    name = row.get("original_name") or ""
    stem, extension = os.path.splitext(name)
    if extension.lstrip(".").lower() in SUBTITLE_FORMATS:
        name = stem
    if name:
        return name
    tags = " ".join(part for part in (row.get("release_tag"), row.get("quality")) if part)
    return tags or page.get("page_title") or "GreekSubs.pro subtitle"


_MATCH_WEIGHTS = {
    "title": 15,
    "series": 15,
    "year": 10,
    "season": 10,
    "episode": 15,
    "release_group": 8,
    "source": 5,
    "resolution": 5,
    "video_codec": 3,
    "audio_codec": 2,
    "streaming_service": 2,
    "edition": 2,
}
_RELEASE_KEYS = (
    "release_group",
    "source",
    "resolution",
    "video_codec",
    "audio_codec",
    "streaming_service",
    "edition",
)
_POSSIBLE_MATCHES = {
    "movie": ("title", "year", *_RELEASE_KEYS),
    "episode": ("series", "season", "episode", "year", *_RELEASE_KEYS),
}


def _score(matches, row, kind):
    """40 to 100: the share of the kind's match weight the row earns, plus up to 5 for downloads.

    Scaled by the kind's own total, so two subtitles for the right episode still differ by
    how well their release fits instead of both reaching the cap.
    """
    possible = _POSSIBLE_MATCHES.get(kind, _POSSIBLE_MATCHES["movie"])
    total = sum(_MATCH_WEIGHTS[key] for key in possible)
    earned = sum(_MATCH_WEIGHTS[key] for key in set(matches or []) if key in possible)
    popularity = min(int(row.get("downloads") or 0) // 100, 5)
    return min(100, 40 + round(55 * earned / total) + popularity)


def _requested_variants(languages):
    """(normal, hearing_impaired): which Greek variants the request asks for.

    Hearing-impaired files are told apart by ".Hi." or "SDH" in their name. A forced
    request is skipped.
    """
    want_normal = want_hi = False
    for language in languages or []:
        if not isinstance(language, dict):
            want_normal = want_normal or str(language or "").lower() in GREEK_ALPHA3
            continue
        alpha3 = str(language.get("alpha3") or "").lower()
        alpha2 = str(language.get("alpha2") or "").lower()
        if not (alpha3 in GREEK_ALPHA3 or alpha2 == "el") or language.get("forced"):
            continue
        if language.get("hi"):
            want_hi = True
        else:
            want_normal = True
    return want_normal, want_hi


def is_hearing_impaired(row):
    """True when the file name carries a standalone "hi" or "sdh" tag, not "non-sdh"."""
    tokens = _words((row or {}).get("original_name"))
    for index, token in enumerate(tokens):
        if token in {"hi", "sdh"} and (index == 0 or tokens[index - 1] != "non"):
            return True
        if token in {"nonsdh", "nonhi"}:
            return False
    return False


def _require_credentials(config):
    config = config or {}
    if not str(config.get("username") or "").strip() or not str(config.get("password") or ""):
        raise ConfigurationError("GreekSubs.pro username and password are required")


def _login_key(config):
    # Keyed on the credentials so that changed settings force a fresh login; hashed so
    # the password is not kept around in clear text.
    raw = f"{config.get('username')}\0{config.get('password')}".encode()
    return hashlib.sha256(raw).hexdigest()


def _search_names(video):
    if video.get("kind") == "movie":
        values = [video.get("title"), *(video.get("alternative_titles") or [])]
    else:
        values = [video.get("series"), *(video.get("alternative_series") or [])]
    names = []
    seen = set()
    for value in values:
        name = _strip_qualifiers(_clean_text(_coerce_text(value)))
        key = _normalize_name(name)
        if len(name) < 2 or not key or key in seen:
            continue
        seen.add(key)
        names.append(name)
        if len(names) >= MAX_SEARCH_NAMES:
            break
    return names


def _strip_qualifiers(name):
    """The name without trailing "(2005)" or "(US)" qualifiers; TMDB titles carry neither."""
    current = name
    while True:
        trimmed = current.rstrip()
        if not trimmed.endswith(")"):
            break
        open_idx = trimmed.rfind("(")
        if open_idx <= 0 or not _QUALIFIER_INNER_RE.match(trimmed[open_idx + 1 : -1]):
            break
        stripped = trimmed[:open_idx].rstrip()
        if not stripped:
            break
        current = stripped
    return current


def _normalize_name(value):
    text = _strip_qualifiers(_clean_text(_coerce_text(value)))
    decomposed = unicodedata.normalize("NFKD", text.replace("&", " and "))
    folded = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(_NON_ALNUM_RE.sub(" ", folded.lower()).split())


def _video_year(video):
    """The video's year, or the "(2005)" in its title or series name when it has none."""
    year = _positive_int(video.get("year"))
    if year is not None:
        return year
    name = _clean_text(_coerce_text(video.get("title") if video.get("kind") == "movie" else video.get("series")))
    match = _TRAILING_YEAR_RE.search(name)
    return int(match.group(1)) if match else None


def _video_episodes(video):
    """The episode numbers of the video: one, or several for a multi-episode file."""
    value = video.get("episode")
    values = value if isinstance(value, (list, tuple)) else [value]
    episodes = []
    for item in values:
        number = _non_negative_int(item)
        if number is None:
            return []
        if number not in episodes:
            episodes.append(number)
    return episodes


def _season_episode_markers(text):
    """Every (season, episode) a file name names, double episodes and ranges included.

    "S01E01", "s01e01e02", "S01E01-E03", "S01E01-03", "1x01", "1x01-1x02", "1x01-02". A bare
    "-<number>" counts only when it ends the word, so "S01E05-720p" stays one episode.
    """
    text = text or ""
    markers = set()
    for match in _SXE_RE.finditer(text):
        season = int(match.group(1))
        episodes = [int(match.group(2))]
        position = match.end()
        while True:
            tail = _SXE_TAIL_RE.match(text, position)
            if not tail:
                break
            number = int(tail.group(2) or tail.group(3))
            is_range = bool(tail.group(1) or tail.group(3))
            episodes.extend(_episode_run(episodes[-1], number, is_range))
            position = tail.end()
        markers.update((season, episode) for episode in episodes)
    for match in _NXNN_RE.finditer(text):
        season = int(match.group(1))
        episodes = [int(match.group(2))]
        tail = _NXNN_TAIL_RE.match(text, match.end())
        if tail:
            episodes.extend(_episode_run(episodes[0], int(tail.group(1)), True))
        markers.update((season, episode) for episode in episodes)
    return markers


def _episode_run(last, number, is_range):
    if is_range and last < number <= last + MAX_EPISODE_SPAN:
        return list(range(last + 1, number + 1))
    return [number]


def _redirects_to_login(response):
    if not 300 <= response.status < 400:
        return False
    location = urllib.parse.urlsplit(response.header("location"))
    return location.path.rstrip("/").endswith("login.php")


def _same_site_url(value):
    try:
        return _require_greeksubspro_url(value)
    except ValueError:
        return ""


def _response_filename(response):
    value = response.header("content-disposition")
    if not value:
        return ""
    message = email.message.Message()
    message["Content-Disposition"] = value
    filename = message.get_filename() or ""
    return os.path.basename(filename.replace("\\", "/"))


def _looks_like_html(body, content_type=""):
    if "text/html" in str(content_type or "").lower():
        return True
    sample = (body or b"").lstrip(b"\xef\xbb\xbf \t\r\n")[:512].lower()
    return sample.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _subtitle_extension(name):
    suffix = os.path.splitext(str(name or ""))[1].lstrip(".").lower()
    return suffix if suffix in SUBTITLE_FORMATS else None


def _format_from_content_type(value):
    mime = str(value or "").split(";", 1)[0].strip().lower()
    return {
        "application/x-subrip": "srt",
        "text/x-subrip": "srt",
        "text/srt": "srt",
        "text/vtt": "vtt",
    }.get(mime)


def _format_from_content(body):
    sample = (body or b"")[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if re.match(rb"(?i)^WEBVTT(?:\s|$)", sample):
        return "vtt"
    if re.search(rb"\d{1,2}:\d{2}:\d{2}[,.]\d{3}[ \t]*-->[ \t]*\d{1,2}:\d{2}:\d{2}[,.]\d{3}", sample):
        return "srt"
    return None


def _content_type(subtitle_format):
    return {"srt": "application/x-subrip", "vtt": "text/vtt"}[subtitle_format]


def _sleep(config):
    delay = int((config or {}).get("request_delay_ms") or 0)
    if delay > 0:
        time.sleep(min(delay, 5000) / 1000)


def _retry_delay(attempt, retry_after):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    try:
        if retry_after:
            delay = max(delay, float(str(retry_after).strip()))
    except ValueError:
        pass
    return min(delay, RETRY_BACKOFF_CAP_SECONDS)


def _decode(body):
    if isinstance(body, str):
        return body
    return (body or b"").decode("utf-8", "replace")


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _clean_text(value):
    return _WS_RE.sub(" ", str(value or "")).strip()


def _int_from_text(value):
    digits = re.sub(r"\D+", "", value or "")
    return int(digits) if digits else 0


def _positive_int(value):
    number = _non_negative_int(value)
    return number if number else None


def _non_negative_int(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _slug(value):
    return re.sub(r"[^A-Za-z0-9]+", ".", value or "").strip(".") or "subtitle"
