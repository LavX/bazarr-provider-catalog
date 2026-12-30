"""GrupaHatak provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import CookieJar

PROVIDER_ID = "grupahatak"
BASE_URL = "https://grupahatak.pl"
HOME_URL = f"{BASE_URL}/"
SEARCH_URL = f"{BASE_URL}/szukaj/"
SERIES_LIST_URL = f"{BASE_URL}/napisy/"
HTTP_TIMEOUT_SECONDS = 15
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SUBTITLE_EXTENSIONS = (".srt", ".txt", ".ass", ".ssa", ".sub", ".vtt")

_TAG_RE = re.compile(r"<[^<>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_SERIES_LINK_RE = re.compile(
    r'<a\b[^<>]*\bhref=["\'](?P<href>/napisy/(?P<id>\d+)/[^"\']+)["\'][^<>]*>(?P<title>[^<]+)</a>',
    re.I,
)
_TR_OPEN_RE = re.compile(r"<tr\b[^<>]*>", re.I)
_TR_CLOSE_RE = re.compile(r"</tr>", re.I | re.ASCII)
_NUM_CELL_RE = re.compile(r'<td\b[^<>]*\bclass=["\']num_released["\'][^<>]*>(?P<val>[^<]+)</td>', re.I)
_EP_CODE_RE = re.compile(r"(?P<season>\d{1,2})x(?P<ep_start>\d{1,3})(?:-(?P<ep_end>\d{1,3}))?", re.I)
_POBIERZ_LINK_RE = re.compile(
    r'<a\b[^<>]*\bhref=["\'](?P<href>/napisy/pobierz/(?P<id>\d+)/?)["\'][^<>]*>(?P<title>[^<]*)</a>',
    re.I,
)
_TRANSLATOR_RE = re.compile(r"<p>\s*Tłumaczenie:\s*(?P<val>[^<]+)</p>", re.I)
_RELEASES_OPEN_RE = re.compile(r"Pasujące wydania:\s*</b>\s*(?:<br\s*/?>\s*)?", re.I)
_P_CLOSE_RE = re.compile(r"</p>", re.I | re.ASCII)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_DIVIDER_RE = re.compile(r"^-{2,}$")


def _verify_grupahatak_url(url):
    raw = str(url or "").strip()
    split = urllib.parse.urlsplit(raw)
    if split.username is not None or split.password is not None or "@" in split.netloc:
        raise ValueError("grupahatak URL must not contain credentials")
    host, _, port = split.netloc.lower().partition(":")
    if split.scheme.lower() != "https" or port not in ("", "443"):
        raise ValueError("grupahatak URL must target https://grupahatak.pl")
    if not host or not all(ch.isalnum() or ch in ".-" for ch in host):
        raise ValueError("grupahatak URL must target https://grupahatak.pl")
    if host not in ("grupahatak.pl", "www.grupahatak.pl"):
        raise ValueError("grupahatak URL must target https://grupahatak.pl")
    return raw


class _GrupaHatakRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _verify_grupahatak_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def _main_content_slice(text):
    marker = 'role="main"'
    idx = text.find(marker)
    if idx < 0:
        return text
    footer = text.find('<div class="footer">', idx)
    return text[idx:footer] if footer > idx else text[idx:]


def parse_series_results(body):
    text = _main_content_slice(_decode_html(body))
    series = []
    seen = set()
    for match in _SERIES_LINK_RE.finditer(text):
        series_id = match.group("id")
        if series_id in seen:
            continue
        seen.add(series_id)
        href = html.unescape(match.group("href"))
        title = _strip_tags(match.group("title"))
        if not title:
            continue
        series.append(
            {
                "series_id": series_id,
                "title": title,
                "url": urllib.parse.urljoin(BASE_URL + "/", href),
            }
        )
    return series


def parse_series_episodes(body, series_title="", page_url=""):
    text = _main_content_slice(_decode_html(body))
    episodes = []
    pos = 0
    while True:
        tr_open = _TR_OPEN_RE.search(text, pos)
        if not tr_open:
            break
        tr_close = _TR_CLOSE_RE.search(text, tr_open.end())
        if not tr_close:
            break
        pos = tr_close.end()
        row = text[tr_open.end():tr_close.start()]
        num_match = _NUM_CELL_RE.search(row)
        if not num_match:
            continue
        code_match = _EP_CODE_RE.search(_strip_tags(num_match.group("val")))
        if not code_match:
            continue
        dl_match = _POBIERZ_LINK_RE.search(row)
        if not dl_match:
            continue
        season = int(code_match.group("season"))
        ep_start = int(code_match.group("ep_start"))
        ep_end = int(code_match.group("ep_end")) if code_match.group("ep_end") else ep_start
        pobierz_id = dl_match.group("id")
        download_url = urllib.parse.urljoin(BASE_URL + "/", html.unescape(dl_match.group("href")))
        ep_title = _strip_tags(dl_match.group("title"))
        tr_match = _TRANSLATOR_RE.search(row)
        translator = _strip_tags(tr_match.group("val")) if tr_match else None
        releases = _parse_releases(row)
        episodes.append(
            {
                "subtitle_id": pobierz_id,
                "series_title": series_title,
                "episode_title": ep_title,
                "season": season,
                "episode_start": ep_start,
                "episode_end": ep_end,
                "download_url": download_url,
                "page_url": page_url,
                "translator": translator,
                "releases": releases,
            }
        )
    return episodes


def _parse_releases(row_html):
    text = row_html or ""
    match = _RELEASES_OPEN_RE.search(text)
    if not match:
        return []
    close = _P_CLOSE_RE.search(text, match.end())
    raw_body = text[match.end():close.start()] if close else text[match.end():match.end() + 2000]
    body = _BR_RE.sub("\n", raw_body)
    body = _TAG_RE.sub("", body)
    body = html.unescape(body)
    releases = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or _DIVIDER_RE.match(line):
            continue
        releases.append(line)
    return releases


def derive_matches(video, item):
    video = video or {}
    matches = []
    if _title_matches(video.get("series"), item.get("series_title")):
        matches.append("series")
    if item.get("season") is not None and video.get("season") is not None:
        if int(item["season"]) == int(video["season"]):
            matches.append("season")
    if video.get("episode") is not None and item.get("episode_start") is not None:
        req_ep = int(video["episode"])
        if int(item["episode_start"]) <= req_ep <= int(item.get("episode_end") or item["episode_start"]):
            matches.append("episode")

    release_blob = _normalize_release(" ".join(item.get("releases") or []))
    for match_name, key in (("release_group", "release_group"), ("source", "source"), ("resolution", "resolution")):
        value = _normalize_release(video.get(key))
        if value and value in release_blob:
            matches.append(match_name)
    return matches


class GrupaHatakProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            _GrupaHatakRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES):
        safe_url = _verify_grupahatak_url(url)
        request = urllib.request.Request(safe_url, headers=_headers(referer))
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("grupahatak response exceeded size limit")
            return body

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES):
        safe_url = _verify_grupahatak_url(url)
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        headers = _headers(referer)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(safe_url, data=encoded, headers=headers, method="POST")
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("grupahatak search response exceeded size limit")
            return body

    def search(self, video, languages, config):
        video = dict(video or {})
        if video.get("kind") != "episode":
            return []
        if not video.get("series") or video.get("season") is None or video.get("episode") is None:
            return []

        requested = _requested_languages(languages)
        if not requested:
            return []

        # GrupaHatak publishes normal Polish translations only; skip forced-only and HI-only requests.
        if not any(not v["forced"] and not v["hi"] for v in requested):
            return []

        config = dict(config or {})
        series_name = str(video["series"]).strip()
        req_season = int(video["season"])
        req_episode = int(video["episode"])

        _sleep(config)
        search_body = self._http_post(SEARCH_URL, {"szukaj": series_name}, referer=HOME_URL)
        candidates = _matching_series(parse_series_results(search_body), series_name)
        if not candidates:
            _sleep(config)
            index_body = self._http_get(SERIES_LIST_URL, referer=HOME_URL)
            candidates = _matching_series(parse_series_results(index_body), series_name)

        results = []
        seen = set()
        for show in candidates[:3]:
            _sleep(config)
            page_body = self._http_get(show["url"], referer=SEARCH_URL)
            episodes = parse_series_episodes(page_body, series_title=show["title"], page_url=show["url"])
            for ep in episodes:
                if ep["season"] != req_season:
                    continue
                if not (ep["episode_start"] <= req_episode <= ep["episode_end"]):
                    continue
                if ep["subtitle_id"] in seen:
                    continue
                seen.add(ep["subtitle_id"])
                results.append(self._result(video, ep))
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, item):
        matches = derive_matches(video, item)
        score = 35
        for match_name, points in (
            ("series", 20),
            ("season", 15),
            ("episode", 15),
            ("release_group", 7),
            ("source", 5),
            ("resolution", 4),
        ):
            if match_name in matches:
                score += points

        best_release = _pick_display_release(video, item)
        req_season = int(video["season"])
        req_episode = int(video["episode"])
        series_label = item.get("series_title") or video.get("series") or "Series"
        if best_release:
            release_name = f"{series_label} S{req_season:02d}E{req_episode:02d} {best_release}"
        elif item.get("episode_title"):
            release_name = f"{series_label} S{req_season:02d}E{req_episode:02d} {item['episode_title']}"
        else:
            release_name = f"{series_label} S{req_season:02d}E{req_episode:02d}"

        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": item["subtitle_id"],
            "download_url": item["download_url"],
            "page_url": item["page_url"],
            "filename": release_name,
            "series": series_label,
            "season": req_season,
            "episode": req_episode,
            "language": "pol",
            "forced": False,
            "hi": False,
            "release_info": release_name,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"grupahatak-{hashlib.sha1((item['subtitle_id'] + ':' + item['download_url']).encode('utf-8')).hexdigest()[:16]}",
            "language": {
                "alpha3": "pol",
                "alpha2": "pl",
                "hi": False,
                "forced": False,
            },
            "release_info": release_name,
            "filename": release_name,
            "matches": matches,
            "score": min(score, 100),
            "score_without_hash": min(score, 100),
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": item.get("page_url") or item["download_url"],
            "display": {
                "source": "grupahatak.pl",
                "title": series_label,
                "release": release_name,
                "uploader": item.get("translator"),
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del language, config
        payload = dict(provider_payload or {})
        url = payload.get("download_url")
        if not url and payload.get("subtitle_id"):
            url = f"{BASE_URL}/napisy/pobierz/{payload['subtitle_id']}/"
        if not url:
            raise ValueError("grupahatak download requires download_url or subtitle_id")
        safe_url = _verify_grupahatak_url(url)
        referer = payload.get("page_url") or SERIES_LIST_URL
        body = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _download_payload(body, payload):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"grupahatak empty download for {payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"grupahatak returned an HTML/error page for {payload.get('download_url')}")
    if _is_archive_body(body):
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
    subtitle_format = _detect_subtitle_format(body, payload.get("filename"))
    return {
        "content_b64": base64.b64encode(_normalize_line_endings(body)).decode("ascii"),
        "content_sha256": hashlib.sha256(_normalize_line_endings(body)).hexdigest(),
        "content_type": "application/x-subrip" if subtitle_format == "srt" else "text/plain",
        "format": subtitle_format,
        "empty": False,
    }


def _detect_subtitle_format(body, filename):
    lowered = (filename or "").lower()
    for ext in SUBTITLE_EXTENSIONS:
        if lowered.endswith(ext):
            return ext[1:]
    head = (body or b"")[:256].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith((b"[Script Info]", b"[script info]")):
        return "ass"
    if head.startswith(b"WEBVTT"):
        return "vtt"
    return "srt"


def _is_rar_archive(body):
    return bool(body) and (body.startswith(b"Rar!\x1a\x07\x00") or body.startswith(b"Rar!\x1a\x07\x01\x00"))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _select_zip_member(body, payload):
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body or b"")):
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and name.lower().endswith(SUBTITLE_EXTENSIONS)
            and not os.path.basename(name).startswith(".")
        ]
    if len(members) < 2:
        return None
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if season is None or episode is None:
        return None
    matches = [name for name in members if _member_has_episode(name, season, episode)]
    return matches[0] if len(matches) == 1 else None


def _member_has_episode(name, season, episode):
    text = (name or "").lower()
    return bool(
        re.search(rf"(?<![a-z0-9])s0*{season}[\s._-]*e0*{episode}(?!\d)", text)
        or re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", text)
    )


def _is_html_body(body):
    if not body:
        return False
    head = body[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or b"<body" in head
        or b"<head" in head
    )


def _matching_series(entries, wanted_series):
    wanted_norm = _normalize(wanted_series)
    exact = [entry for entry in entries if _normalize(entry["title"]) == wanted_norm]
    if exact:
        return exact
    return [entry for entry in entries if _title_matches(wanted_series, entry["title"])]


def _pick_display_release(video, item):
    releases = item.get("releases") or []
    if not releases:
        return ""
    tokens = [
        _normalize_release(video.get(key))
        for key in ("release_group", "source", "resolution")
        if video.get(key)
    ]
    if tokens:
        scored = []
        for release in releases:
            norm = _normalize_release(release)
            hits = sum(1 for tok in tokens if tok and tok in norm)
            scored.append((hits, release))
        best_hits, best = max(scored, key=lambda pair: pair[0])
        if best_hits > 0:
            return best
    return releases[0]


def _requested_languages(languages):
    matched = []
    for language in languages or []:
        if isinstance(language, dict):
            alpha3 = (language.get("alpha3") or "").strip().lower()
            alpha2 = (language.get("alpha2") or "").strip().lower()
            if alpha3 == "pol" or (not alpha3 and alpha2 == "pl"):
                matched.append({"hi": bool(language.get("hi")), "forced": bool(language.get("forced"))})
        else:
            val = str(language or "").strip().lower()
            if val in ("pol", "pl"):
                matched.append({"hi": False, "forced": False})
    return matched


def _headers(referer=HOME_URL):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _normalize_line_endings(content):
    return (content or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sleep(config):
    delay_ms = _safe_int((config or {}).get("request_delay_ms")) or 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


def _strip_tags(value):
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub("", value or ""))).strip()


def _decode_html(body):
    if isinstance(body, str):
        return body
    raw = body or b""
    for encoding in ("utf-8-sig", "utf-8", "cp1250", "iso-8859-2", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _title_matches(wanted, candidate):
    wanted_tokens = _tokens(wanted)
    candidate_tokens = set(_tokens(candidate))
    return bool(wanted_tokens) and all(token in candidate_tokens for token in wanted_tokens)


def _tokens(value):
    return [token for token in _normalize(value).split(" ") if token]


def _normalize(value):
    if value is None:
        return ""
    return _NON_ALNUM_RE.sub(" ", _ascii_fold(value).lower()).strip()


def _normalize_release(value):
    if value is None:
        return ""
    return re.sub(r"[^a-z0-9]+", ".", _ascii_fold(value).lower()).strip(".")


def _ascii_fold(value):
    decomposed = unicodedata.normalize("NFKD", str(value))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))
