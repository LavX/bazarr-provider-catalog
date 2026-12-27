"""SubtitulamosTV provider for the Bazarr+ Provider Hub catalog."""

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
from functools import partial
from html.parser import HTMLParser

import ua_generator
from ua_generator.options import Options

PROVIDER_ID = "subtitulamostv"
BASE_URL = "https://www.subtitulamos.tv"
SEARCH_URL = f"{BASE_URL}/search/query"
HTTP_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
_ARCHIVE_MAGICS = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")
CONTENT_TYPES = {
    "srt": "application/x-subrip",
    "vtt": "text/vtt",
    "ass": "text/x-ssa",
    "ssa": "text/x-ssa",
}
SUBTITLE_EXTENSIONS = {"srt", "vtt", "ass", "ssa", "sub"}
LATIN_AMERICAN_SPANISH_COUNTRIES = {
    "AR",
    "BO",
    "CL",
    "CO",
    "CR",
    "DO",
    "EC",
    "GT",
    "HN",
    "MX",
    "NI",
    "PA",
    "PE",
    "PR",
    "PY",
    "SV",
    "US",
    "UY",
    "VE",
}


SITE_LANGUAGE_PAYLOADS = {
    "Español": {"alpha3": "spa", "alpha2": "es"},
    "Español (España)": {"alpha3": "spa", "alpha2": "es"},
    "Español (Latinoamérica)": {
        "alpha3": "spa",
        "alpha2": "es",
        "country_alpha2": "MX",
        "ietf": "es-MX",
    },
    "Català": {"alpha3": "cat", "alpha2": "ca"},
    "English": {"alpha3": "eng", "alpha2": "en"},
    "Galego": {"alpha3": "glg", "alpha2": "gl"},
    "Portuguese": {"alpha3": "por", "alpha2": "pt"},
    "English (US)": {
        "alpha3": "eng",
        "alpha2": "en",
        "country_alpha2": "US",
        "ietf": "en-US",
    },
    "English (UK)": {
        "alpha3": "eng",
        "alpha2": "en",
        "country_alpha2": "GB",
        "ietf": "en-GB",
    },
    "Brazilian": {
        "alpha3": "por",
        "alpha2": "pt",
        "country_alpha2": "BR",
        "ietf": "pt-BR",
    },
}


def _attrs_dict(attrs):
    return {name: value or "" for name, value in attrs}


def _class_tokens(value):
    return set((value or "").split())


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value if item not in (None, ""))
    return str(value)


def _clean_text(value):
    return re.sub(r"\s+", " ", html.unescape(_coerce_text(value))).strip()


_TRAILING_YEAR_RE = re.compile(r" \(\d{4}\)$")


def normalize_search_title(title):
    return _TRAILING_YEAR_RE.sub("", _clean_text(title)).lower()


def build_queries(video):
    video = video or {}
    if video.get("kind") != "episode":
        return []

    series = _clean_text(video.get("series"))
    if not series or video.get("season") is None or video.get("episode") is None:
        return []

    year = video.get("year")
    if year:
        return [f"{series} ({year})", series]
    return [series]


def build_search_url(query):
    return f"{SEARCH_URL}?{urllib.parse.urlencode({'q': query})}"


def parse_search_results(body):
    try:
        payload = json.loads((body or b"").decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []

    results = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        show_id = _clean_text(item.get("show_id"))
        show_name = _clean_text(item.get("show_name"))
        if show_id and show_name:
            results.append({"show_id": show_id, "show_name": show_name})
    return results


def filter_exact_show_results(results, search_title):
    expected = normalize_search_title(search_title)
    return [
        result
        for result in results
        if normalize_search_title(result.get("show_name")) == expected
    ]


def _alpha3(language):
    if isinstance(language, dict):
        return language.get("alpha3")
    return getattr(language, "alpha3", None)


def _alpha2(language):
    if isinstance(language, dict):
        return language.get("alpha2")
    return getattr(language, "alpha2", None)


def _country_alpha2(language):
    if isinstance(language, dict):
        return language.get("country_alpha2") or language.get("country")
    country = getattr(language, "country", None)
    return getattr(country, "alpha2", None)


def _language_key(language):
    alpha3 = _alpha3(language)
    country = (_country_alpha2(language) or "").upper() or None
    if alpha3 == "spa" and country in LATIN_AMERICAN_SPANISH_COUNTRIES:
        return "Español (Latinoamérica)"
    if alpha3 == "spa":
        return "Español"
    if alpha3 == "eng" and country == "US":
        return "English (US)"
    if alpha3 == "eng" and country == "GB":
        return "English (UK)"
    if alpha3 == "eng":
        return "English"
    if alpha3 == "por" and country == "BR":
        return "Brazilian"
    if alpha3 == "por":
        return "Portuguese"
    if alpha3 == "cat":
        return "Català"
    if alpha3 == "glg":
        return "Galego"
    return None


def _is_forced_language(language):
    if isinstance(language, dict):
        return bool(language.get("forced"))
    return bool(getattr(language, "forced", False))


def _sanitized_language_payload(language):
    payload = dict(language) if isinstance(language, dict) else _language_payload(language)
    payload["hi"] = False
    payload["forced"] = False
    return payload


def _supported_requested_languages(languages):
    supported = []
    seen = set()
    for language in languages or []:
        if _is_forced_language(language):
            continue
        key = _language_key(language)
        if not key:
            continue
        cleaned = _sanitized_language_payload(language)
        dedup_key = (key, cleaned.get("alpha3"), cleaned.get("country_alpha2"))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        supported.append(cleaned)
    return supported


def _language_payload(language):
    payload = {
        "alpha3": _alpha3(language),
        "alpha2": _alpha2(language),
    }
    country = _country_alpha2(language)
    if country:
        payload["country_alpha2"] = country
    return {key: value for key, value in payload.items() if value}


def site_language_to_payload(label, requested_languages=None):
    base = SITE_LANGUAGE_PAYLOADS.get(_clean_text(label))
    if not base:
        return None
    if requested_languages:
        site_key = _clean_text(label)
        accepted_keys = {site_key}
        if site_key == "Español (España)":
            accepted_keys.add("Español")
        for requested in requested_languages:
            if _is_forced_language(requested):
                continue
            if _language_key(requested) in accepted_keys:
                return _sanitized_language_payload(requested)
        return None
    return {**base, "hi": False, "forced": False}


class ChoiceParser(HTMLParser):
    def __init__(self, container_id):
        super().__init__()
        self.container_id = container_id
        self.container_tag = None
        self.container_depth = 0
        self.current = None
        self.choices = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = _attrs_dict(attrs)
        if self.container_depth:
            if tag == self.container_tag:
                self.container_depth += 1
            if tag == "a":
                self.current = {
                    "href": attrs.get("href", ""),
                    "selected": "selected" in _class_tokens(attrs.get("class")),
                    "text": [],
                }
            return

        if attrs.get("id") == self.container_id:
            self.container_tag = tag
            self.container_depth = 1

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"].append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.current is not None and tag == "a":
            text = _clean_text(" ".join(self.current["text"]))
            match = re.search(r"\d+", text)
            if match:
                self.choices.append(
                    {
                        "href": self.current["href"],
                        "selected": self.current["selected"],
                        "text": text,
                        "number": int(match.group(0)),
                    }
                )
            self.current = None

        if self.container_depth and tag == self.container_tag:
            self.container_depth -= 1
            if self.container_depth == 0:
                self.container_tag = None


def parse_choice_links(body, container_id):
    parser = ChoiceParser(container_id)
    parser.feed((body or b"").decode("utf-8", errors="replace"))
    return parser.choices


class EpisodeTitleParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_episode_name = False
        self.in_heading = False
        self.container_tag = None
        self.depth = 0
        self.title_parts = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = _attrs_dict(attrs)
        if attrs.get("id") == "episode-name":
            self.in_episode_name = True
            self.container_tag = tag
            self.depth = 1
            return
        if self.in_episode_name:
            if tag == self.container_tag:
                self.depth += 1
            if tag == "h3":
                self.in_heading = True

    def handle_data(self, data):
        if self.in_heading:
            self.title_parts.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.in_heading and tag == "h3":
            self.in_heading = False
        if self.in_episode_name and tag == self.container_tag:
            self.depth -= 1
            if self.depth <= 0:
                self.in_episode_name = False
                self.container_tag = None


class VersionParser(HTMLParser):
    def __init__(self, requested_languages, page_url):
        super().__init__()
        self.requested_languages = requested_languages
        self.page_url = page_url
        self.container_tag = None
        self.depth = 0
        self.current = None
        self.capture = None
        self.language_capture = False
        self.language_parts = []
        self.current_language = ""
        self.anchor_href = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = _attrs_dict(attrs)
        classes = _class_tokens(attrs.get("class"))
        if self.depth:
            if tag == self.container_tag:
                self.depth += 1
            if tag == "a" and attrs.get("href"):
                self.anchor_href = attrs["href"]
            if "language-name" in classes:
                self.capture = "language"
            elif "text" in classes and "spaced" in classes:
                self.capture = "release_info"
            elif "download-button" in classes:
                self.current["unavailable"] = self.current["unavailable"] or "unavailable" in classes
                self.current["download_url"] = self.anchor_href or attrs.get("href", "")
            return

        if "language-name" in classes:
            self.language_capture = True
            self.language_parts = []
            return

        if "version-container" in classes:
            self.container_tag = tag
            self.depth = 1
            self.current = {
                "language": [self.current_language],
                "release_info": [],
                "download_url": "",
                "unavailable": False,
            }

    def handle_data(self, data):
        if self.current is not None and self.capture:
            self.current[self.capture].append(data)
        elif self.language_capture:
            self.language_parts.append(data)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.language_capture and tag in {"div", "span", "p"}:
            self.current_language = _clean_text(" ".join(self.language_parts))
            self.language_capture = False
        if self.capture and tag in {"div", "span", "p"}:
            self.capture = None
        if tag == "a":
            self.anchor_href = None
        if self.depth and tag == self.container_tag:
            self.depth -= 1
            if self.depth == 0 and self.current is not None:
                self._finish_current()
                self.current = None
                self.container_tag = None

    def _finish_current(self):
        if self.current["unavailable"]:
            return
        language_label = _clean_text(" ".join(self.current["language"]))
        language = site_language_to_payload(language_label, self.requested_languages)
        download_url = self.current.get("download_url")
        if not language or not download_url:
            return
        self.rows.append(
            {
                "language": language,
                "release_info": _clean_text(" ".join(self.current["release_info"])),
                "download_url": urllib.parse.urljoin(BASE_URL, download_url),
                "page_url": self.page_url,
            }
        )


def parse_episode_page(body, requested_languages, page_url):
    decoded = (body or b"").decode("utf-8", errors="replace")
    title_parser = EpisodeTitleParser()
    title_parser.feed(decoded)
    title = _clean_text(" ".join(title_parser.title_parts))

    version_parser = VersionParser(requested_languages, page_url)
    version_parser.feed(decoded)
    rows = version_parser.rows
    for row in rows:
        row["title"] = title.lower()
    return rows


def _pick_choice(choices, number):
    try:
        expected = int(number)
    except (TypeError, ValueError):
        return None
    return next((choice for choice in choices if choice["number"] == expected), None)


def _matches():
    return ["episode", "season", "series", "title"]


def _retry_after_seconds(error):
    try:
        value = error.headers.get("Retry-After")
    except AttributeError:
        return None
    if not value:
        return None
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return min(seconds, RETRY_BACKOFF_CAP_SECONDS)


def _backoff_seconds(attempt):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    return min(delay, RETRY_BACKOFF_CAP_SECONDS)


def _require_subtitulamostv_url(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("subtitulamostv URL must use https://subtitulamos.tv") from exc
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or not (host == "subtitulamos.tv" or host.endswith(".subtitulamos.tv"))
    ):
        raise ValueError("subtitulamostv URL must use https://subtitulamos.tv")
    return str(url)


class _SubtitulamosTVRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only within subtitulamos.tv."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        _require_subtitulamostv_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get(url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, user_agent=None, opener=None):
    url = _require_subtitulamostv_url(url)
    headers = {
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    }
    if user_agent:
        headers["User-Agent"] = user_agent
    if referer:
        headers["Referer"] = referer
    active_opener = opener or urllib.request.build_opener(_SubtitulamosTVRedirectHandler())
    for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
        request = urllib.request.Request(url, headers=dict(headers))
        try:
            with active_opener.open(request, timeout=timeout) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("subtitulamostv response exceeded size limit")
            return data
        except urllib.error.HTTPError as error:
            # Retry only transient server-side / rate-limit statuses; 4xx
            # (other than 429) propagate unchanged on the first occurrence.
            if error.code not in RETRY_STATUS_CODES or attempt >= HTTP_MAX_ATTEMPTS:
                raise
            delay = _retry_after_seconds(error)
            error.close()
            if delay is None:
                delay = _backoff_seconds(attempt)
            time.sleep(delay)
        except (urllib.error.URLError, socket.timeout, TimeoutError):
            # Connection refused / DNS failure / reset / read timeout.
            if attempt >= HTTP_MAX_ATTEMPTS:
                raise
            time.sleep(_backoff_seconds(attempt))


def _sleep(config):
    delay_ms = _safe_nonneg_int((config or {}).get("request_delay_ms"))
    if delay_ms:
        time.sleep(min(delay_ms, 5000) / 1000)


def _format_from_url(url):
    ext = os.path.splitext(urllib.parse.urlparse(url or "").path)[1].lower().lstrip(".")
    return ext if ext in SUBTITLE_EXTENSIONS else "srt"


def _normalize_subtitle_bytes(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _safe_nonneg_int(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _content_payload(body, subtitle_format, video=None):
    if not body:
        raise ValueError("subtitulamostv download returned an empty body")
    if body.startswith(_ARCHIVE_MAGICS) or zipfile.is_zipfile(io.BytesIO(body)):
        archive = {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            "empty": False,
        }
        for key in ("season", "episode"):
            num = _safe_nonneg_int((video or {}).get(key))
            if num is not None:
                archive[key] = num
        return archive
    snippet = body[:4096].lstrip().lower()
    if snippet.startswith((b"<!doctype html", b"<html")) or b"<html" in snippet or b"<body" in snippet:
        raise ValueError("subtitulamostv download returned an HTML page instead of a subtitle")
    body = _normalize_subtitle_bytes(body)
    payload = {
        "content_b64": base64.b64encode(body).decode("ascii"),
        "content_sha256": hashlib.sha256(body).hexdigest(),
        "content_type": CONTENT_TYPES.get(subtitle_format, "text/plain"),
        "format": subtitle_format,
        "empty": False,
    }
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        payload["encoding"] = "utf-8"
    return payload


class SubtitulamosTVProvider:
    def __init__(self):
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform=("linux", "windows"),
            browser=("firefox", "chrome"),
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(_SubtitulamosTVRedirectHandler())
        self._http_get = partial(_http_get, user_agent=self._user_agent, opener=self._opener)

    def search(self, video, languages, config):
        requested_languages = _supported_requested_languages(languages)
        if not requested_languages:
            return []

        queries = build_queries(video)
        if not queries:
            return []

        config = dict(config or {})
        for query in queries:
            _sleep(config)
            search_body = self._http_get(build_search_url(query), timeout=HTTP_TIMEOUT_SECONDS, referer=BASE_URL)
            search_results = filter_exact_show_results(parse_search_results(search_body), query)
            if not search_results:
                continue

            for show in search_results:
                page_url = urllib.parse.urljoin(BASE_URL, f"/shows/{show['show_id']}")
                _sleep(config)
                page_body = self._http_get(page_url, timeout=HTTP_TIMEOUT_SECONDS, referer=BASE_URL)

                season = _pick_choice(parse_choice_links(page_body, "season-choices"), video.get("season"))
                if not season:
                    continue
                if not season["selected"] and season["href"]:
                    page_url = urllib.parse.urljoin(BASE_URL, season["href"])
                    _sleep(config)
                    page_body = self._http_get(page_url, timeout=HTTP_TIMEOUT_SECONDS, referer=BASE_URL)

                episode = _pick_choice(parse_choice_links(page_body, "episode-choices"), video.get("episode"))
                if not episode:
                    continue
                if episode["href"]:
                    episode_url = urllib.parse.urljoin(BASE_URL, episode["href"])
                    if not episode["selected"]:
                        _sleep(config)
                        page_body = self._http_get(episode_url, timeout=HTTP_TIMEOUT_SECONDS, referer=page_url)
                    page_url = episode_url

                rows = parse_episode_page(page_body, requested_languages, page_url)
                candidates = [
                    self._candidate_from_row(row, video)
                    for row in rows
                ]
                if candidates:
                    return candidates
        return []

    def _candidate_from_row(self, row, video):
        download_url = row["download_url"]
        release_info = row.get("release_info") or ""
        return {
            "provider": PROVIDER_ID,
            "id": download_url,
            "language": row["language"],
            "release_info": release_info,
            "filename": f"{PROVIDER_ID}.{hashlib.md5(download_url.encode()).hexdigest()[:12]}.srt",
            "matches": _matches(),
            "score": 100,
            "score_without_hash": 100,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": row["page_url"],
            "display": {
                "source": "subtitulamos.tv",
                "series": _clean_text((video or {}).get("series")),
                "title": row.get("title") or "",
                "release": release_info,
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "download_url": download_url,
                "page_url": row["page_url"],
                "video": dict(video or {}),
            },
        }

    def download(self, provider_payload, language, config):
        del language, config
        payload = provider_payload or {}
        download_url = payload.get("download_url")
        if not download_url:
            raise ValueError("subtitulamostv download requires download_url")
        body = self._http_get(
            download_url,
            timeout=HTTP_TIMEOUT_SECONDS,
            referer=payload.get("page_url"),
        )
        return _content_payload(body, _format_from_url(download_url), video=payload.get("video"))
