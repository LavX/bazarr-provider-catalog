"""GreekSubs.net provider for the Bazarr+ Provider Hub catalog."""

import base64
import codecs
import email.message
import hashlib
import html
import http.cookiejar
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "greeksubs"
BASE_URL = "https://greeksubs.net"
HTTP_TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RESULTS = 25
# Title pages found by title search fetched per search.
MAX_TITLE_PAGES = 2

GREEK_LANGUAGE = {
    "alpha3": "ell",
    "alpha2": "el",
    "hi": False,
    "forced": False,
}
LANGUAGE_BY_ALPHA2 = {"el": "ell", "gr": "ell"}
SUBTITLE_FORMATS = {"srt", "ass", "ssa", "sub", "vtt"}
ZIP_SIGNATURE = b"PK\x03\x04"
RAR_SIGNATURE = b"Rar!\x1a\x07"
SEVEN_ZIP_SIGNATURE = b"7z\xbc\xaf\x27\x1c"
# The kind badge on a search result card.
CARD_KINDS = {"ταινια": "movie", "σειρα": "series"}

_WS_RE = re.compile(r"\s+")
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_DOWNLOAD_ID_RE = re.compile(r"downloadMe\(['\"]([^'\"]+)['\"]\)")
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_HREF_ATTR_RE = re.compile(r"""\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_SEASON_EPISODE_RE = re.compile(r"\bseason\s+(\d+)\s+episode\s+(\d+)\b", re.I)
_GREEK_SUBS_SUFFIX_RE = re.compile(r"\|\s*greek\s+subs$", re.I)
_IMDB_RE = re.compile(r"/view/(tt\d+)", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
# A greekmtdb title page, not one of its episodes (greekmtdb:episode:<id>) or season packs.
_GREEKMTDB_TITLE_RE = re.compile(r"/view/greekmtdb:(\d+)(?![\d:])")
_IMDB_TITLE_RE = re.compile(r"/view/(tt\d+)(?!\d)")
_YEAR_RE = re.compile(r"(?:19|20)\d\d")
# What a trailing "(...)" may hold, matched whole by _strip_paren_suffix, which finds the
# parentheses without a regex so no pattern scans the title from every position.
# The season span the site appends: "Love Legend (S01)", "Abbott Elementary (έως S06E07)",
# "Black Mirror (S01 - S07)". After the digits, a non-digit must come first, so the two
# parts never compete for the same characters.
_SEASON_SPAN_RE = re.compile(r"\s*(?:έως\s+)?s\d+(?:[^()\d][^()]*)?", re.I)
_PAREN_YEAR_RE = re.compile(r"\s*(?:19|20)\d\d\s*")
# What Sonarr and Radarr append to tell namesakes apart: "Doctor Who (2005)", "Shameless (US)".
_NAMESAKE_RE = re.compile(r"\s*(?:(?:19|20)\d\d|[A-Za-z]{2})\s*")


class _SubtitlePageParser(HTMLParser):
    def __init__(self, page_url):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.sec_code = ""
        self.title = ""
        self.rows = []
        self._in_title = False
        self._title_text = []
        self._in_table = False
        self._table_depth = 0
        self._in_row = False
        self._in_cell = False
        self._cell_text = []
        self._cells = []
        self._row = {}
        self._in_user = False
        self._user_text = []
        self._in_date = False
        self._date_text = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if tag == "title":
            self._in_title = True
            self._title_text = []
            return
        if tag == "input" and attrs_dict.get("id") == "secCode":
            self.sec_code = attrs_dict.get("value", "")
        if tag == "table" and attrs_dict.get("id") == "elSub":
            self._in_table = True
            self._table_depth = 1
            return
        if self._in_table and tag == "table":
            self._table_depth += 1
        if self._in_table and tag == "tr":
            self._in_row = True
            self._cells = []
            self._row = {"page_url": self.page_url}
        if self._in_row and tag == "td":
            self._in_cell = True
            self._cell_text = []
        if self._in_row and tag == "img":
            alpha2 = (attrs_dict.get("alt") or "").lower()
            alpha3 = LANGUAGE_BY_ALPHA2.get(alpha2)
            if alpha3:
                self._row["language"] = alpha3
        if self._in_row and tag == "button":
            onclick = attrs_dict.get("onclick") or ""
            match = _DOWNLOAD_ID_RE.search(onclick)
            if match:
                self._row["subtitle_id"] = match.group(1)
        if self._in_row and tag == "div" and "userNameBox" in (attrs_dict.get("class") or "").split():
            self._in_user = True
            self._user_text = []
        if self._in_row and tag == "div" and "dateBox" in (attrs_dict.get("class") or "").split():
            self._in_date = True
            self._date_text = []

    def handle_data(self, data):
        if self._in_title:
            self._title_text.append(data)
        if self._in_cell:
            self._cell_text.append(data)
        if self._in_user:
            self._user_text.append(data)
        if self._in_date:
            self._date_text.append(data)

    def handle_endtag(self, tag):
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = _clean_page_title(_clean_text(" ".join(self._title_text)))
        if tag == "td" and self._in_cell:
            self._in_cell = False
            self._cells.append(_clean_text(" ".join(self._cell_text)))
        if tag == "div" and self._in_user:
            self._in_user = False
            user = _clean_text(" ".join(self._user_text))
            if user:
                self._row["uploader"] = user
        if tag == "div" and self._in_date:
            self._in_date = False
            uploaded = _clean_text(" ".join(self._date_text))
            if uploaded:
                self._row["uploaded"] = uploaded
        if tag == "tr" and self._in_row:
            self._in_row = False
            row = self._finalize_row()
            if row:
                self.rows.append(row)
        if self._in_table and tag == "table":
            self._table_depth -= 1
            if self._table_depth <= 0:
                self._in_table = False
                self._table_depth = 0

    def _finalize_row(self):
        if "subtitle_id" not in self._row or "language" not in self._row:
            return None
        cells = [cell for cell in self._cells if cell]
        release_index = _release_cell_index(cells)
        if release_index is None:
            return None
        downloads = _int_from_text(cells[release_index - 1])
        release = cells[release_index]
        if not release:
            return None
        return dict(self._row, release=release, downloads=downloads)


class _SearchResultParser(HTMLParser):
    """The result cards of /search/<query>/all: link, title, year and kind of each."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cards = []
        self._card = None
        self._depth = 0
        self._field = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        if self._card is None:
            classes = (attrs_dict.get("class") or "").split()
            if tag == "a" and "group" in classes and attrs_dict.get("href"):
                self._card = {"url": html.unescape(attrs_dict["href"]), "title": "", "year": None, "kind": ""}
                self._depth = 1
            return
        if tag == "a":
            self._depth += 1
        if tag in ("h3", "span"):
            self._field = tag
            self._text = []

    def handle_data(self, data):
        if self._card is not None and self._field:
            self._text.append(data)

    def handle_endtag(self, tag):
        if self._card is None:
            return
        if tag == self._field:
            text = _clean_text(" ".join(self._text))
            self._field = None
            if tag == "h3" and not self._card["title"]:
                self._card["title"] = text
            elif tag == "span":
                kind = CARD_KINDS.get(_fold(text))
                if kind:
                    self._card["kind"] = kind
                elif self._card["year"] is None and _YEAR_RE.fullmatch(text):
                    self._card["year"] = int(text)
        if tag == "a":
            self._depth -= 1
            if self._depth <= 0:
                self.cards.append(self._card)
                self._card = None


class _InputParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inputs = {}

    def handle_starttag(self, tag, attrs):
        if tag != "input":
            return
        attrs_dict = dict(attrs)
        name = attrs_dict.get("name")
        if name:
            self.inputs[name] = attrs_dict.get("value", "")


def parse_subtitle_page(body, page_url):
    parser = _SubtitlePageParser(page_url)
    parser.feed(_decode(body))
    return {
        "sec_code": parser.sec_code,
        "title": parser.title,
        "rows": parser.rows,
    }


def parse_episode_links(body):
    episodes = {}
    text = _decode(body)
    pos = 0
    while True:
        match = _ANCHOR_OPEN_RE.search(text, pos)
        if not match:
            break
        href_match = _HREF_ATTR_RE.search(match.group("attrs"))
        if not href_match:
            pos = match.end()
            continue
        raw_href = href_match.group("dq") if href_match.group("dq") is not None else href_match.group("sq")
        if not raw_href:
            pos = match.end()
            continue
        close_match = _ANCHOR_CLOSE_RE.search(text, match.end())
        if not close_match:
            break
        pos = close_match.end()
        label = _strip_tags(text[match.end():close_match.start()])
        season_episode = _SEASON_EPISODE_RE.search(label)
        if not season_episode:
            continue
        href = html.unescape(raw_href)
        imdb_match = _IMDB_RE.search(href)
        url = _ascii_url(urllib.parse.urljoin(BASE_URL + "/", href))
        try:
            url = _require_greeksubs_url(url)
        except ValueError:
            continue
        episodes[(int(season_episode.group(1)), int(season_episode.group(2)))] = {
            "url": url,
            "episode_imdb_id": imdb_match.group(1) if imdb_match else "",
        }
    return episodes


def parse_search_results(body, include_imdb_pages=False):
    """The title pages among GreekSubs.net search results: url, title, year and kind.

    GreekSubs.net files much of what it carries under its own catalogue, at
    /view/greekmtdb:<id>, with no IMDb id anywhere on the page. The site search is the
    only way to reach such a page from a title. A title's IMDb page is left out unless
    include_imdb_pages is set: a video with an IMDb id reaches that page directly.
    Episodes and season packs are always left out; an episode is reached through its
    series page.
    """
    parser = _SearchResultParser()
    parser.feed(_decode(body))
    results = []
    seen = set()
    for card in parser.cards:
        path = urllib.parse.urlsplit(card["url"]).path
        match = _GREEKMTDB_TITLE_RE.search(path)
        page_id = f"greekmtdb:{match.group(1)}" if match else ""
        if not match and include_imdb_pages:
            match = _IMDB_TITLE_RE.search(path)
            page_id = match.group(1) if match else ""
        if not page_id or page_id in seen:
            continue
        seen.add(page_id)
        results.append(
            {
                "url": f"{BASE_URL}/en/view/{page_id}",
                "title": card["title"],
                "year": card["year"],
                "kind": card["kind"],
            }
        )
    return results


def extract_download_form(body):
    parser = _InputParser()
    parser.feed(_decode(body))
    required = ("langcode", "uid", "output", "dll")
    if not all(parser.inputs.get(key) for key in required):
        raise ValueError("greeksubs download gate did not expose required form fields")
    return {key: parser.inputs[key] for key in required}


class HttpResponse:
    def __init__(self, status, body, headers):
        self.status = int(status)
        self.body = body or b""
        self.headers = dict(headers or {})


def _require_greeksubs_url(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("greeksubs URL must use https://greeksubs.net") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or host != "greeksubs.net"
    ):
        raise ValueError("greeksubs URL must use https://greeksubs.net")
    return str(url)


class _GreekSubsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within greeksubs.net."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _require_greeksubs_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GreekSubsProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        # GreekSubs.net ties each page's secCode to the PHPSESSID cookie, so both openers share one jar.
        cookie_jar = http.cookiejar.CookieJar()
        cookies = urllib.request.HTTPCookieProcessor(cookie_jar)
        self._opener = urllib.request.build_opener(cookies, _GreekSubsRedirectHandler())
        self._no_redirect_opener = urllib.request.build_opener(cookies, _NoRedirectHandler())

    def _view_page(self, url, referer=None):
        # GreekSubs answers 404 for a title or episode it does not carry. That is an empty
        # result, not a failed search: the SDK counts a valid empty response as a success.
        # Every other error still raises.
        try:
            return self._http_request(url, referer=referer)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                error.close()
                return None
            raise

    def _http_request(self, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        return self._http_fetch(url, data=data, timeout=timeout, referer=referer).body

    def _http_fetch(
        self, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None, allow_redirects=True
    ):
        """An HttpResponse; with allow_redirects=False a 3xx comes back as one, not followed."""
        safe_url = _require_greeksubs_url(_ascii_url(url))
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = _ascii_url(referer)
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(safe_url, data=data, headers=headers)
        opener = self._opener if allow_redirects else self._no_redirect_opener
        for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
            try:
                with opener.open(request, timeout=timeout) as response:
                    data = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise ValueError(f"greeksubs response exceeded {MAX_RESPONSE_BYTES} bytes")
                    return HttpResponse(
                        response.getcode(), data, response.headers.items()
                    )
            except urllib.error.HTTPError as error:
                if not allow_redirects and 300 <= error.code < 400:
                    status = error.code
                    response_headers = error.headers.items()
                    error.close()
                    return HttpResponse(status, b"", response_headers)
                if error.code not in RETRYABLE_STATUS or attempt >= HTTP_MAX_ATTEMPTS:
                    raise
                retry_after = error.headers.get("Retry-After") if error.code == 429 else None
                error.close()
                _retry_sleep(attempt, retry_after)
            except (urllib.error.URLError, TimeoutError):
                if attempt >= HTTP_MAX_ATTEMPTS:
                    raise
                _retry_sleep(attempt, None)
        raise RuntimeError("unreachable greeksubs retry state")

    def search(self, video, languages, config):
        want_normal, want_hi = _requested_variants(languages)
        if not (want_normal or want_hi):
            return []
        video = video or {}
        kind = video.get("kind")
        if kind not in {"movie", "episode"}:
            return []
        imdb_id = _video_imdb_id(video)
        if not imdb_id and not _video_names(video, "movie" if kind == "movie" else "series"):
            return []
        config = config or {}
        if kind == "movie":
            pages = self._movie_pages(video, imdb_id, config)
        else:
            pages = self._episode_pages(video, imdb_id, config)
        results = []
        seen = set()
        for page_url, page_body, page_matches in pages:
            page = parse_subtitle_page(page_body, page_url)
            if not page["sec_code"]:
                continue
            for row in page["rows"]:
                if row["language"] != "ell":
                    continue
                if not want_normal and not is_hearing_impaired(row["release"]):
                    continue
                key = row["subtitle_id"]
                if key in seen:
                    continue
                seen.add(key)
                results.append(_result(video, page, row, page_matches))
                if len(results) >= MAX_RESULTS:
                    break
            if len(results) >= MAX_RESULTS:
                break
        return sorted(results, key=lambda item: item.get("score", 0), reverse=True)

    def _movie_pages(self, video, imdb_id, config):
        """[(url, body, page matches)] of the movie's IMDb page and its pages found by title.

        A movie can have both: Mamma Roma's IMDb page lists two subtitles and its greekmtdb
        page a third, uploaded later. Crossplot has only a greekmtdb page. Without an IMDb
        id, the title search also yields the movie's IMDb page.
        """
        pages = []
        if imdb_id:
            start_url = f"{BASE_URL}/en/view/{imdb_id}"
            _sleep(config)
            body = self._view_page(start_url)
            if body is not None:
                # The page is the one for the video's IMDb id.
                pages.append((start_url, body, ["imdb_id"]))
        try:
            for page_url, page_matches in self._title_page_urls(video, "movie", not imdb_id, config):
                _sleep(config)
                body = self._view_page(page_url)
                if body is not None:
                    pages.append((page_url, body, page_matches))
        except (urllib.error.URLError, TimeoutError) as error:
            # The title lookup only adds to the IMDb page: its failure keeps what that found.
            if not pages:
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
        return pages

    def _episode_pages(self, video, start_imdb_id, config):
        """[(url, body, page matches)] of the episode's page, by IMDb id or else by title.

        Episodes a series' IMDb page lists under greekmtdb ids (Abbott Elementary's sixth
        season) are reached through that page. A series filed only under greekmtdb (Love
        Legend), or a video with no IMDb id, is found by title, and the episode through its
        series page.
        """
        fallback = []
        start_body = None
        if start_imdb_id:
            series_imdb_id = _normalize_imdb_id(video.get("series_imdb_id"))
            episode_imdb_id = _normalize_imdb_id(video.get("imdb_id"))
            start_url = f"{BASE_URL}/en/view/{start_imdb_id}"
            _sleep(config)
            start_body = self._view_page(start_url)
            if start_body is not None:
                series_matches = ["series_imdb_id"] if series_imdb_id else []
                link = _episode_link(start_body, video)
                if link:
                    page_url = link["url"]
                    # The site labels the link with the episode's season and number.
                    page_matches = series_matches + ["season", "episode"]
                    if episode_imdb_id and link["episode_imdb_id"] == episode_imdb_id:
                        page_matches.append("imdb_id")
                elif episode_imdb_id and episode_imdb_id != start_imdb_id:
                    page_url = f"{BASE_URL}/en/view/{episode_imdb_id}"
                    page_matches = series_matches + ["season", "episode", "imdb_id"]
                else:
                    # A series page that links no page for the episode is parsed itself, as
                    # before, unless a title search finds the episode. Without a series IMDb
                    # id the start page is the episode's own.
                    page_url = ""
                    own = series_matches or ["season", "episode", "imdb_id"]
                    fallback = [(start_url, start_body, own)]
                if page_url:
                    _sleep(config)
                    body = self._view_page(page_url, referer=start_url)
                    if body is not None:
                        return [(page_url, body, page_matches)]
        try:
            for series_url, series_matches in self._title_page_urls(
                video, "series", not start_imdb_id, config
            ):
                _sleep(config)
                series_body = self._view_page(series_url)
                if series_body is None:
                    continue
                link = _episode_link(series_body, video)
                if not link:
                    continue
                _sleep(config)
                body = self._view_page(link["url"], referer=series_url)
                if body is not None:
                    return [(link["url"], body, series_matches + ["season", "episode"])]
        except (urllib.error.URLError, TimeoutError) as error:
            # The title lookup only adds to the IMDb series page: once that page answered,
            # its failure keeps what the page gave, even when the episode's page was missing.
            if start_body is None:
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
        return fallback

    def _title_page_urls(self, video, kind, include_imdb_pages, config):
        """[(url, page matches)] of the title pages whose title, kind and year match the video's.

        The year may be one off, as release and festival dates can be; only an equal year
        counts as a year match.
        """
        names = _video_names(video, kind)
        if not names:
            return []
        query = _search_query(names[0])
        if not query:
            return []
        _sleep(config)
        body = self._view_page(f"{BASE_URL}/search/{query}/all")
        if body is None:
            return []
        wanted = {_title_key(name) for name in names}
        wanted.discard("")
        year = _int_or_none(video.get("year"))
        pages = []
        for card in parse_search_results(body, include_imdb_pages):
            if card["kind"] and card["kind"] != kind:
                continue
            if _title_key(_strip_title_suffix(card["title"])) not in wanted:
                continue
            if year and card["year"] and abs(card["year"] - year) > 1:
                continue
            pages.append((card["url"], ["year"] if year and card["year"] == year else []))
            if len(pages) >= MAX_TITLE_PAGES:
                break
        return pages

    def download(self, provider_payload, language, config):
        del language, config
        payload = provider_payload or {}
        download_url = payload.get("download_url")
        if not download_url:
            raise ValueError("greeksubs download requires download_url")
        download_url = _require_greeksubs_url(download_url)
        page_url = payload.get("page_url") or BASE_URL + "/"
        fetched = self._fetch_subtitle(download_url, page_url)
        if fetched is None:
            # The secCode is single-use and bound to the session that loaded the page: one from a
            # cached search result, an earlier download, or another worker is refused with a 302.
            download_url = self._refresh_download_url(payload, page_url, download_url)
            fetched = self._fetch_subtitle(download_url, page_url)
            if fetched is None:
                raise ValueError("greeksubs refused the download even after a token refresh")
        subtitle_body, served_name = fetched
        if subtitle_body.startswith((ZIP_SIGNATURE, RAR_SIGNATURE, SEVEN_ZIP_SIGNATURE)):
            # Host-side extraction: the host lists the archive, picks the member by
            # episode, and detects its encoding. GreekSubs.net serves its season packs this
            # way, and an uploader can attach an archive where a single file is expected.
            return {
                "archive_b64": base64.b64encode(subtitle_body).decode("ascii"),
                "archive_sha256": hashlib.sha256(subtitle_body).hexdigest(),
                "episode": payload.get("episode"),
            }
        normalized = _normalize_line_endings(_utf8_from_wide_unicode(subtitle_body))
        if not normalized:
            raise ValueError("greeksubs download returned an empty subtitle")
        subtitle_format = _subtitle_format(served_name or payload.get("filename") or "")
        return _content_payload(normalized, subtitle_format)

    def _fetch_subtitle(self, download_url, page_url):
        """(bytes, served filename), or None when GreekSubs.net refuses the token.

        GreekSubs.net now serves the file straight from the GET; the older gate page, whose hidden
        form had to be POSTed back, is kept on purpose in case it returns.
        """
        response = self._http_fetch(download_url, referer=page_url, allow_redirects=False)
        if 300 <= response.status < 400:
            return None
        if not _looks_like_html(response):
            return response.body, _response_filename(response)
        try:
            form = extract_download_form(response.body)
        except ValueError:
            return None
        post_body = urllib.parse.urlencode(form).encode("ascii")
        posted = self._http_fetch(download_url, data=post_body, referer=download_url, allow_redirects=False)
        # A refused POST is a redirect, like a refused GET, or an HTML page; either way it is
        # not the subtitle, and the caller refreshes the token instead.
        if 300 <= posted.status < 400 or _looks_like_html(posted):
            return None
        return posted.body, form.get("output") or _response_filename(posted)

    def _refresh_download_url(self, payload, page_url, stale_download_url):
        subtitle_id = str(payload.get("subtitle_id") or "").strip()
        if not subtitle_id:
            raise ValueError("greeksubs expired download requires a subtitle id for refresh")

        parsed_page = urllib.parse.urlsplit(str(page_url))
        base = urllib.parse.urlsplit(BASE_URL)
        if (
            parsed_page.scheme != base.scheme
            or parsed_page.netloc != base.netloc
            or not parsed_page.path.startswith("/en/view/")
        ):
            raise ValueError("greeksubs expired download requires its GreekSubs.net detail page")

        expected_prefix = f"{BASE_URL}/dll/{urllib.parse.quote(subtitle_id, safe='')}/0/"
        if not str(stale_download_url).startswith(expected_prefix):
            raise ValueError("greeksubs download URL does not match the subtitle id")

        detail_body = self._http_request(page_url)
        page = parse_subtitle_page(detail_body, page_url)
        if not page.get("sec_code") or not any(
            row.get("subtitle_id") == subtitle_id for row in page.get("rows", [])
        ):
            raise ValueError("greeksubs subtitle id was not found on its detail page")

        return f"{expected_prefix}{urllib.parse.quote(page['sec_code'], safe='')}"


def _result(video, page, row, page_matches=()):
    release = row["release"]
    hearing_impaired = is_hearing_impaired(release)
    language = dict(GREEK_LANGUAGE, hi=hearing_impaired)
    filename = f"greeksubs.{_slug(release)}.{language['alpha2']}.srt"
    download_url = f"{BASE_URL}/dll/{row['subtitle_id']}/0/{page['sec_code']}"
    matches = _derive_matches(video, page.get("title") or "", release, page_matches)
    payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "download_url": download_url,
        "page_url": row["page_url"],
        "subtitle_id": row["subtitle_id"],
        "filename": filename,
    }
    if video.get("kind") == "episode":
        # The host picks the episode's member when the download is an archive.
        payload["season"] = _int_or_none(video.get("season"))
        payload["episode"] = _int_or_none(video.get("episode"))
    return {
        "provider": PROVIDER_ID,
        "id": f"greeksubs-{row['subtitle_id']}",
        "language": dict(language),
        "release_info": release,
        "filename": filename,
        "matches": matches,
        "score": _score(matches, row),
        "score_without_hash": _score(matches, row),
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": hearing_impaired,
        "page_link": row["page_url"],
        "download_count": row["downloads"],
        "display": {
            "source": "greeksubs.net",
            "title": page.get("title") or "",
            "uploader": row.get("uploader") or "",
            "downloads": row["downloads"],
            "uploaded": row.get("uploaded") or "",
        },
        "provider_payload": payload,
    }


def _requested_variants(languages):
    """(normal, hearing_impaired): which Greek variants the request asks for.

    GreekSubs.net does not flag hearing-impaired files; they are told apart by an "HI" or
    "SDH" tag in the release name. It has no forced subtitles, so a forced request is
    skipped rather than answered with full ones.
    """
    want_normal = want_hi = False
    for language in languages or []:
        alpha3 = _alpha3_for(language)
        alpha2 = _alpha2_for(language)
        if not (alpha3 == "ell" or alpha2 in {"el", "gr"}):
            continue
        if isinstance(language, dict) and language.get("forced"):
            continue
        if isinstance(language, dict) and language.get("hi"):
            want_hi = True
        else:
            want_normal = True
    return want_normal, want_hi


def is_hearing_impaired(release):
    """True when the release name carries a standalone "HI" or "SDH" tag, not "non-SDH"."""
    tokens = _tokens(release)
    for index, token in enumerate(tokens):
        if token in {"hi", "sdh"} and (index == 0 or tokens[index - 1] != "non"):
            return True
        if token in {"nonsdh", "nonhi"}:
            return False
    return False


def _video_imdb_id(video):
    if video.get("kind") == "episode":
        return _normalize_imdb_id(video.get("series_imdb_id") or video.get("imdb_id"))
    return _normalize_imdb_id(video.get("imdb_id"))


def _normalize_imdb_id(value):
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text.startswith("tt") and text[2:].isdigit():
        return text
    if text.isdigit():
        return f"tt{text}"
    return ""


def _ascii_url(url):
    """url with its non-ASCII characters percent-encoded as UTF-8, as a browser sends it.

    GreekSubs.net slugs carry episode titles, "un-mal-día" or a garbled "Ã‰pisode-1.1", and
    urllib refuses a request line or header that is not ASCII. Encoding is idempotent: "%"
    and the reserved characters are kept as they are.
    """
    return urllib.parse.quote(str(url), safe=":/?#[]@!$&'()*+,;=%~")


def _video_names(video, kind):
    """The video's title (movie) or series name (episode) first, then its alternatives.

    A name's namesake suffix, "Doctor Who (2005)" or "Shameless (US)", is dropped: the
    site search finds nothing for it, and its cards do not carry it. The name as given
    follows its shortened form.
    """
    if kind == "movie":
        primary, alternatives = video.get("title"), video.get("alternative_titles")
    else:
        primary, alternatives = video.get("series"), video.get("alternative_series")
    names = []
    for name in [primary, *(alternatives if isinstance(alternatives, (list, tuple)) else [])]:
        name = _clean_text(name)
        for variant in (_strip_paren_suffix(name, _NAMESAKE_RE), name):
            if variant and variant not in names:
                names.append(variant)
    return names


def _search_query(title):
    """title as a /search/<query>/all path segment, spelled the way the site redirects to.

    The site answers 404 for an encoded "/", so it becomes a space; spaces become "+".
    """
    text = _clean_text(str(title or "").replace("/", " "))
    return urllib.parse.quote_plus(text, safe=":&")


def _fold(value):
    """value lowercased with its accents dropped: "ΤΑΙΝΙΑ" and "Ταινία" both "ταινια"."""
    decomposed = unicodedata.normalize("NFKD", html.unescape(str(value or "")))
    return "".join(char for char in decomposed if not unicodedata.combining(char)).lower().strip()


def _title_key(value):
    """A title compared by its words alone: case, accents, punctuation and "&" ignored."""
    folded = _fold(value).replace("&", " and ").replace("'", "").replace("\u2019", "")
    return " ".join(_tokens(folded))


def _strip_title_suffix(value):
    """A card title without the season span or year the site appends to it."""
    value = _clean_text(value)
    for inside in (_SEASON_SPAN_RE, _PAREN_YEAR_RE):
        value = _strip_paren_suffix(value, inside)
    return value


def _strip_paren_suffix(value, inside):
    """value without a trailing "(...)" whose content inside matches whole, else unchanged."""
    stripped = value.rstrip()
    if not stripped.endswith(")"):
        return value
    start = stripped.rfind("(")
    if start < 0 or not inside.fullmatch(stripped[start + 1:-1]):
        return value
    return stripped[:start].rstrip()


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _episode_link(body, video):
    """The series page's link to the video's episode ({url, episode_imdb_id}), or None."""
    try:
        season = int(video.get("season"))
        episode = int(video.get("episode"))
    except (TypeError, ValueError):
        return None
    return parse_episode_links(body).get((season, episode))


def _derive_matches(video, page_title, release, page_matches=()):
    """The match keys of a row: from its page, and from its page title and release name.

    Release quality (source, resolution, codecs, release group) is left to the host, which
    matches the release name with guessit. page_matches are what the way to the page proves. The page of the video's IMDb id
    gives imdb_id (series_imdb_id for an episode's series), which Bazarr+ scores as the
    title, or series, and year; an episode link, labelled with its season and number, gives
    season and episode; a title search card whose year equals the video's gives year.
    """
    haystack = f"{page_title} {release}"
    tokens = set(_tokens(haystack))
    page_matches = set(page_matches or ())
    # Every page comes from the video's IMDb id, or from a title search card whose title
    # and year matched the video's, so it is the video's movie or series even when its
    # title is not the one Bazarr+ sends: the site titles "Vis a vis" (Sonarr's "Locked
    # Up") in French, "Derrière les barreaux", and its releases "Vis.a.vis".
    matches = []
    year = video.get("year")
    year_matches = "year" in page_matches or bool(year and str(year) in tokens)
    if video.get("kind") == "movie":
        matches.append("title")
        if year_matches:
            matches.append("year")
        if "imdb_id" in page_matches:
            matches.append("imdb_id")
    elif video.get("kind") == "episode":
        matches.append("series")
        season_episode = _season_episode_markers(haystack)
        try:
            expected = (int(video.get("season")), int(video.get("episode")))
        except (TypeError, ValueError):
            expected = None
        if {"season", "episode"} <= page_matches or (expected and expected in season_episode):
            matches.extend(["season", "episode"])
        elif expected and any(item[0] == expected[0] for item in season_episode):
            matches.append("season")
        if year_matches:
            matches.append("year")
        for key in ("series_imdb_id", "imdb_id"):
            if key in page_matches:
                matches.append(key)
    return matches


def _season_episode_markers(text):
    markers = []
    lowered = text.lower()
    for match in re.finditer(r"(?<!\d)s0*(\d{1,2})[ ._-]*e0*(\d{1,3})(?!\d)", lowered):
        markers.append((int(match.group(1)), int(match.group(2))))
    for match in re.finditer(r"(?<!\d)0*(\d{1,2})x0*(\d{1,3})(?!\d)", lowered):
        markers.append((int(match.group(1)), int(match.group(2))))
    for match in _SEASON_EPISODE_RE.finditer(lowered):
        markers.append((int(match.group(1)), int(match.group(2))))
    return markers


def _score(matches, row):
    score = 60 + min(int(row.get("downloads") or 0) // 1000, 10)
    weights = {
        "title": 15,
        "year": 15,
        "series": 15,
        "season": 10,
        "episode": 15,
    }
    return min(100, score + sum(weights.get(match, 0) for match in matches))


def _content_payload(content, subtitle_format):
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


def _subtitle_format(filename):
    suffix = os.path.splitext(filename)[1].lstrip(".").lower()
    return suffix if suffix in SUBTITLE_FORMATS else "srt"


def _content_type(subtitle_format):
    return {
        "srt": "application/x-subrip",
        "ass": "text/x-ssa",
        "ssa": "text/x-ssa",
        "sub": "text/plain",
        "vtt": "text/vtt",
    }.get(subtitle_format, "text/plain")


def _looks_like_html(response):
    content_type = _header_value(response.headers, "content-type").lower()
    sample = (response.body or b"").lstrip()[:2048].decode("utf-8", errors="ignore").lower()
    return "text/html" in content_type or sample.startswith("<!doctype html") or sample.startswith("<html")


def _response_filename(response):
    value = _header_value(response.headers, "content-disposition")
    if not value:
        return ""
    message = email.message.Message()
    message["Content-Disposition"] = value
    filename = message.get_filename() or ""
    return os.path.basename(filename.replace("\\", "/"))


def _header_value(headers, name):
    wanted = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == wanted:
            return str(value or "")
    return ""


# UTF-32 first: its little-endian BOM starts with the UTF-16 one.
_WIDE_UNICODE_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _utf8_from_wide_unicode(content):
    """UTF-8 bytes for a subtitle served as UTF-16 or UTF-32 with a BOM, else the bytes as given.

    Some GreekSubs.net uploads are UTF-16 ("Gladiator (2000) EXTENDED"). Line endings
    normalized on the raw bytes turned each "\\r\\x00\\n\\x00" into two line breaks.
    """
    for bom, codec in _WIDE_UNICODE_BOMS:
        if content.startswith(bom):
            try:
                return content.decode(codec).encode("utf-8")
            except UnicodeDecodeError:
                return content
    return content


def _normalize_line_endings(content):
    return (content or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _sleep(config):
    delay = int((config or {}).get("request_delay_ms") or 0)
    if delay > 0:
        time.sleep(delay / 1000)


def _retry_sleep(attempt, retry_after):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    after = _retry_after_seconds(retry_after)
    if after is not None:
        delay = max(delay, after)
    time.sleep(min(delay, RETRY_BACKOFF_CAP_SECONDS))


def _retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _decode(body):
    if isinstance(body, str):
        return body
    return (body or b"").decode("utf-8", "ignore")


def _clean_page_title(value):
    value = re.sub(r"^subtitle\s+for\s+", "", value or "", flags=re.I).rstrip()
    suffix_match = _GREEK_SUBS_SUFFIX_RE.search(value)
    if suffix_match:
        value = value[:suffix_match.start()]
    return _clean_text(value)


def _strip_tags(value):
    return _clean_text(_TAG_RE.sub(" ", html.unescape(value or "")))


def _clean_text(value):
    return _WS_RE.sub(" ", html.unescape(str(value or ""))).strip()


def _int_from_text(value):
    digits = re.sub(r"\D+", "", value or "")
    return int(digits) if digits else 0


def _release_cell_index(cells):
    start = 1
    for index, cell in enumerate(cells):
        if cell.lower() == "download":
            start = index + 1
            break
    for index in range(start, len(cells) - 1):
        if re.fullmatch(r"[\d,\s]+", cells[index] or ""):
            return index + 1
    return None


def _tokens(value):
    return [token for token in _NON_WORD_RE.sub(" ", str(value or "").lower()).split() if token]


def _slug(value):
    slug = re.sub(r"[^A-Za-z0-9]+", ".", value or "").strip(".")
    return slug or "subtitle"


def _alpha3_for(language):
    if isinstance(language, dict):
        return str(language.get("alpha3") or "").lower()
    return str(language or "").lower()


def _alpha2_for(language):
    if isinstance(language, dict):
        return str(language.get("alpha2") or "").lower()
    return ""
