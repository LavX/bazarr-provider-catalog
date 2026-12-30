"""Slo-Podnapisi provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "slopodnapisi"
BASE_URL = "https://www.slo-podnapisi.net"
SEARCH_URL = f"{BASE_URL}/podnapisi/"
HTTP_TIMEOUT_SECONDS = 15
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SUPPORTED_LANGUAGES = {"slv": "sl", "hrv": "hr", "eng": "en"}
ALPHA2_TO_ALPHA3 = {"sl": "slv", "slo": "slv", "hr": "hrv", "en": "eng"}
ALPHA3_TO_QUERY_ID = {"slv": "1", "hrv": "2", "eng": "3"}
FLAG_TO_ALPHA3 = {"slo.png": "slv", "hr.png": "hrv", "en.png": "eng"}
SUBTITLE_EXTENSIONS = (".srt", ".sub", ".ass", ".ssa", ".vtt", ".txt")

_TAG_RE = re.compile(r"<[^<>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_TITLE_LINK_RE = re.compile(
    r'<span\b[^<>]*\bclass=["\']podnapisi_podnapis_text_levo["\'][^<>]*>\s*'
    r'<a\b[^<>]*\bhref=["\'](?P<href>[^"\']+/info/p/(?P<id>\d+)/[^"\']+)["\'][^<>]*>(?P<title>[^<]+)</a>',
    re.I,
)
_FLAG_RE = re.compile(r'class=["\']podnapisi_jezik_slikca["\'][^<>]*\bsrc=["\'][^"\']*/(?P<flag>[a-z]+\.png)["\']', re.I)
_FPS_RE = re.compile(r'class=["\']podnapisi_naslov_text_fps["\'][^<>]*>(?P<val>[^<]+)</span>', re.I)
_CDS_RE = re.compile(r'class=["\']podnapisi_naslov_text_st_cd["\'][^<>]*>(?P<val>[^<]+)</span>', re.I)
_DOWNLOADS_RE = re.compile(r'class=["\']podnapisi_naslov_text_prenosi["\'][^<>]*>(?P<val>[^<]+)</span>', re.I)
_UPLOADER_RE = re.compile(
    r'class=["\']podnapisi_naslov_text_poslal["\'][^<>]*><b>[^<]*</b><span[^<>]*>(?:<a[^<>]*>)?(?P<val>[^<]+)',
    re.I,
)
_SEASON_RE = re.compile(
    r'class=["\']podnapisi_naslov_text_sezona["\'][^<>]*><b>[^<]*</b><span[^<>]*>(?P<val>[^<]+)</span>',
    re.I,
)
_EPISODE_RE = re.compile(
    r'class=["\']podnapisi_naslov_text_epizoda["\'][^<>]*><b>[^<]*</b><span[^<>]*>(?P<val>[^<]+)</span>',
    re.I,
)
_RELEASE_ROW_RE = re.compile(
    r'class=["\']podnapisi_naslov_text_relese[^"\']*["\'][^<>]*><b>[^<]*</b><span[^<>]*>(?P<val>[^<]+)</span>',
    re.I,
)
_YEAR_PARENS_RE = re.compile(r"\((19\d{2}|20\d{2})\)\s*$")
_DETAIL_DOWNLOAD_RE = re.compile(
    r'<a\b[^<>]*\bhref=["\'](?P<href>[^"\']*prenesi-podnapis/prenos/[^"\']+)["\']',
    re.I,
)
_DETAIL_RELEASE_RE = re.compile(r'class=["\']info_podnapisi_text_relse["\'][^<>]*>(?P<val>[^<]+)</span>', re.I)


def _verify_slopodnapisi_url(url):
    raw = str(url or "").strip()
    split = urllib.parse.urlsplit(raw)
    if split.username is not None or split.password is not None or "@" in split.netloc:
        raise ValueError("slopodnapisi URL must not contain credentials")
    host, _, port = split.netloc.lower().partition(":")
    if split.scheme.lower() != "https" or port not in ("", "443"):
        raise ValueError("slopodnapisi URL must target https://www.slo-podnapisi.net")
    if not host or not all(ch.isalnum() or ch in ".-" for ch in host):
        raise ValueError("slopodnapisi URL must target https://www.slo-podnapisi.net")
    if host != "slo-podnapisi.net" and not host.endswith(".slo-podnapisi.net"):
        raise ValueError("slopodnapisi URL must target https://www.slo-podnapisi.net")
    return raw


class _SloPodnapisiRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _verify_slopodnapisi_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def parse_search_results(body):
    text = _decode_html(body)
    marker = '<div id="podnapisi_okno_podatki">'
    parts = text.split(marker)
    if len(parts) < 2:
        return []
    rows = []
    for chunk in parts[1:]:
        block = chunk[:4000]
        title_match = _TITLE_LINK_RE.search(block)
        if not title_match:
            continue
        href = html.unescape(title_match.group("href"))
        subtitle_id = title_match.group("id")
        raw_title = _strip_tags(title_match.group("title"))
        title, year = _parse_title_year(raw_title)
        flag_match = _FLAG_RE.search(block)
        lang_alpha3 = FLAG_TO_ALPHA3.get(flag_match.group("flag").lower()) if flag_match else None
        fps = _parse_float(_first_group(_FPS_RE, block))
        num_cds = _parse_int(_first_group(_CDS_RE, block))
        downloads = _parse_int(_first_group(_DOWNLOADS_RE, block))
        uploader_raw = _strip_tags(_first_group(_UPLOADER_RE, block))
        uploader = _clean_uploader(uploader_raw)
        season = _parse_int(_first_group(_SEASON_RE, block))
        episode = _parse_int(_first_group(_EPISODE_RE, block))
        release_preview = _strip_tags(_first_group(_RELEASE_ROW_RE, block))
        rows.append(
            {
                "subtitle_id": subtitle_id,
                "page_url": urllib.parse.urljoin(BASE_URL + "/", href),
                "title": title,
                "year": year,
                "lang_alpha3": lang_alpha3,
                "fps": fps,
                "num_cds": num_cds,
                "downloads": downloads,
                "uploader": uploader,
                "season": season,
                "episode": episode,
                "release": release_preview,
            }
        )
    return rows


def parse_detail_page(body, page_url=BASE_URL):
    text = _decode_html(body)
    dl_match = _DETAIL_DOWNLOAD_RE.search(text)
    download_url = urllib.parse.urljoin(page_url or BASE_URL + "/", html.unescape(dl_match.group("href"))) if dl_match else None
    rel_match = _DETAIL_RELEASE_RE.search(text)
    release = _strip_tags(rel_match.group("val")) if rel_match else ""
    if release.lower() in ("ni podatka", "n/a", "-"):
        release = ""
    return {
        "download_url": download_url,
        "release": release,
    }


def derive_matches(video, item):
    video = video or {}
    matches = []
    if item.get("media_type") == "episode":
        if _title_matches(video.get("series"), item.get("title")):
            matches.append("series")
        if item.get("season") is not None and video.get("season") is not None:
            if int(item["season"]) == int(video["season"]):
                matches.append("season")
        if item.get("episode") is not None and video.get("episode") is not None:
            if int(item["episode"]) == int(video["episode"]):
                matches.append("episode")
    else:
        if _title_matches(video.get("title"), item.get("title")):
            matches.append("title")
        if video.get("year") is not None and item.get("year") is not None:
            if int(video["year"]) == int(item["year"]):
                matches.append("year")

    if item.get("fps") and video.get("fps"):
        try:
            if abs(float(item["fps"]) - float(video["fps"])) < 0.005:
                matches.append("fps")
        except (TypeError, ValueError):
            pass

    release_text = _normalize_release(item.get("release") or "")
    for match_name, key in (("release_group", "release_group"), ("source", "source"), ("resolution", "resolution")):
        value = _normalize_release(video.get(key))
        if value and value in release_text:
            matches.append(match_name)
    return matches


class SloPodnapisiProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            _SloPodnapisiRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=SEARCH_URL, max_bytes=MAX_PAGE_BYTES):
        safe_url = _verify_slopodnapisi_url(url)
        request = urllib.request.Request(safe_url, headers=_headers(referer))
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("slopodnapisi response exceeded size limit")
            return body

    def search(self, video, languages, config):
        video = dict(video or {})
        requested = _requested_languages(languages)
        if not requested:
            return []

        if video.get("kind") == "episode":
            if not video.get("series") or video.get("season") is None or video.get("episode") is None:
                return []
            media_type = "episode"
            query = str(video["series"]).strip()
        elif video.get("kind") == "movie":
            if not video.get("title"):
                return []
            media_type = "movie"
            query = str(video["title"]).strip()
        else:
            return []

        results = []
        seen = set()
        config = dict(config or {})
        for alpha3, variants in requested.items():
            # Slo-Podnapisi lists normal subtitles without forced/HI metadata.
            normal_variants = [v for v in variants if not v["forced"] and not v["hi"]]
            if not normal_variants:
                continue
            _sleep(config)
            params = {"isci": query, "j": ALPHA3_TO_QUERY_ID[alpha3]}
            if media_type == "episode":
                params["se"] = str(int(video["season"]))
                params["ep"] = str(int(video["episode"]))
            search_url = f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"
            body = self._http_get(search_url, referer=SEARCH_URL, max_bytes=MAX_PAGE_BYTES)
            rows = parse_search_results(body)
            for row in rows[:25]:
                if row.get("lang_alpha3") and row["lang_alpha3"] != alpha3:
                    continue
                if not _row_matches_video(row, video, media_type):
                    continue
                key = (row["subtitle_id"], alpha3)
                if key in seen:
                    continue
                seen.add(key)
                item = {**row, "media_type": media_type, "alpha3": alpha3}
                results.append(self._result(video, item))
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, item):
        alpha3 = item["alpha3"]
        matches = derive_matches(video, item)
        score = 35
        for match_name, points in (
            ("title", 20),
            ("series", 20),
            ("year", 10),
            ("season", 12),
            ("episode", 15),
            ("release_group", 7),
            ("source", 5),
            ("resolution", 4),
            ("fps", 4),
        ):
            if match_name in matches:
                score += points

        release_name = item.get("release") or _default_release_name(item)
        season = item.get("season") if item.get("media_type") == "episode" else None
        episode = item.get("episode") if item.get("media_type") == "episode" else None

        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": item["subtitle_id"],
            "page_url": item["page_url"],
            "filename": release_name,
            "title": item.get("title"),
            "year": item.get("year"),
            "season": season,
            "episode": episode,
            "language": alpha3,
            "forced": False,
            "hi": False,
            "release_info": release_name,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"slopodnapisi-{hashlib.sha1((item['subtitle_id'] + ':' + alpha3).encode('utf-8')).hexdigest()[:16]}",
            "language": {
                "alpha3": alpha3,
                "alpha2": SUPPORTED_LANGUAGES[alpha3],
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
            "page_link": item["page_url"],
            "display": {
                "source": "slo-podnapisi.net",
                "title": item.get("title"),
                "release": release_name,
                "uploader": item.get("uploader"),
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = dict(provider_payload or {})
        download_url = payload.get("download_url")
        page_url = payload.get("page_url")
        if not download_url:
            if not page_url:
                raise ValueError("slopodnapisi download requires page_url or download_url")
            safe_page_url = _verify_slopodnapisi_url(page_url)
            detail_body = self._http_get(safe_page_url, referer=SEARCH_URL, max_bytes=MAX_PAGE_BYTES)
            detail = parse_detail_page(detail_body, page_url=safe_page_url)
            download_url = detail.get("download_url")
            if not download_url:
                raise ValueError(f"slopodnapisi detail page did not expose a download link for {safe_page_url}")
            if detail.get("release"):
                payload["filename"] = detail["release"]
                payload["release_info"] = detail["release"]
            _sleep(config)
        safe_download_url = _verify_slopodnapisi_url(download_url)
        body = self._http_get(safe_download_url, referer=page_url or SEARCH_URL, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _download_payload(body, payload):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"slopodnapisi empty download for {payload.get('page_url') or payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"slopodnapisi returned an HTML/error page for {payload.get('page_url') or payload.get('download_url')}")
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
    content = _normalize_line_endings(body)
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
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


def _row_matches_video(row, video, media_type):
    if media_type == "movie":
        if row.get("season") is not None or row.get("episode") is not None:
            return False
        if not _title_matches(video.get("title"), row.get("title")):
            return False
        if video.get("year") is not None and row.get("year") is not None:
            if abs(int(video["year"]) - int(row["year"])) > 1:
                return False
        return True
    if not _title_matches(video.get("series"), row.get("title")):
        return False
    if row.get("season") is None or row.get("episode") is None:
        return False
    return int(row["season"]) == int(video["season"]) and int(row["episode"]) == int(video["episode"])


def _default_release_name(item):
    title = item.get("title") or "Subtitle"
    if item.get("media_type") == "episode" and item.get("season") is not None and item.get("episode") is not None:
        return f"{title} S{int(item['season']):02d}E{int(item['episode']):02d}"
    if item.get("year"):
        return f"{title} ({item['year']})"
    return title


def _parse_title_year(raw_title):
    text = str(raw_title or "").strip()
    match = _YEAR_PARENS_RE.search(text)
    if match:
        return text[:match.start()].strip(), int(match.group(1))
    return text, None


def _clean_uploader(value):
    cleaned = re.sub(r"^Pošiljatelj:\s*", "", value or "", flags=re.I).strip()
    if not cleaned or cleaned.lower() in ("je skrit", "neznano", "-"):
        return None
    return cleaned


def _requested_languages(languages):
    grouped = {}
    for language in languages or []:
        alpha3 = _alpha3_for_language(language)
        if alpha3 not in SUPPORTED_LANGUAGES:
            continue
        variant = {
            "alpha3": alpha3,
            "hi": bool(language.get("hi")) if isinstance(language, dict) else False,
            "forced": bool(language.get("forced")) if isinstance(language, dict) else False,
        }
        grouped.setdefault(alpha3, []).append(variant)
    return grouped


def _alpha3_for_language(language):
    if isinstance(language, dict):
        alpha3 = (language.get("alpha3") or "").strip().lower()
        if alpha3:
            return alpha3
        return ALPHA2_TO_ALPHA3.get((language.get("alpha2") or "").strip().lower())
    value = str(language or "").strip().lower()
    return ALPHA2_TO_ALPHA3.get(value, value)


def _headers(referer=SEARCH_URL):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "sl,hr;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _first_group(pattern, text):
    match = pattern.search(text or "")
    return match.group("val") if match else ""


def _parse_int(value):
    digits = re.sub(r"[^0-9]", "", _strip_tags(value))
    return int(digits) if digits else None


def _parse_float(value):
    cleaned = _strip_tags(value).strip().replace(",", ".")
    try:
        return float(cleaned)
    except (TypeError, ValueError):
        return None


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
