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
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_SPAN_OPEN_RE = re.compile(r"<span\b(?P<attrs>[^<>]*)>", re.I)
_SPAN_CLOSE_RE = re.compile(r"</span>", re.I | re.ASCII)
_IMG_TAG_RE = re.compile(r"<img\b(?P<attrs>[^<>]*)>", re.I)
_ATTR_HREF_RE = re.compile(r"(?<![A-Za-z0-9_-])href=['\"](?P<val>[^'\"]+)['\"]", re.I)
_ATTR_CLASS_RE = re.compile(r"(?<![A-Za-z0-9_-])class=['\"](?P<val>[^'\"]+)['\"]", re.I)
_ATTR_SRC_RE = re.compile(r"(?<![A-Za-z0-9_-])src=['\"](?P<val>[^'\"]+)['\"]", re.I)
_INFO_ID_RE = re.compile(r"/info/p/(?P<id>\d+)/", re.I)
_YEAR_PARENS_RE = re.compile(r"\((19\d{2}|20\d{2})\)\s*$")
_MEMBER_SXXEXX_RE = re.compile(r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]{0,3}e0*(?P<episode>\d{1,3})(?!\d)", re.I)
_MEMBER_X_RE = re.compile(r"(?<!\d)(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})(?!\d)", re.I)


def _verify_slopodnapisi_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise ValueError("slopodnapisi URL contains disallowed whitespace, backslash, or control characters")
    split = urllib.parse.urlsplit(raw)
    if split.username is not None or split.password is not None or "@" in split.netloc:
        raise ValueError("slopodnapisi URL must not contain credentials")
    host, _, port = split.netloc.lower().partition(":")
    if split.scheme.lower() != "https" or port not in ("", "443"):
        raise ValueError("slopodnapisi URL must target https://www.slo-podnapisi.net")
    if (
        not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in ".-" for ch in host)
    ):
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
        title_info = _extract_title_link(block)
        if not title_info:
            continue
        subtitle_id, href, raw_title = title_info
        title, year = _parse_title_year(raw_title)
        lang_alpha3 = _extract_flag_lang(block)
        spans = _extract_span_fields(block)
        fps = _parse_float(spans.get("podnapisi_naslov_text_fps", ""))
        num_cds = _parse_int(spans.get("podnapisi_naslov_text_st_cd", ""))
        downloads = _parse_int(spans.get("podnapisi_naslov_text_prenosi", ""))
        uploader = _clean_uploader(spans.get("podnapisi_naslov_text_poslal", ""))
        season = _parse_int(spans.get("podnapisi_naslov_text_sezona", ""))
        episode = _parse_int(spans.get("podnapisi_naslov_text_epizoda", ""))
        release_preview = _clean_release_label(spans.get("release", ""))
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
    download_url = None
    for a_open in _ANCHOR_OPEN_RE.finditer(text):
        href_match = _ATTR_HREF_RE.search(a_open.group("attrs"))
        if not href_match:
            continue
        href = html.unescape(href_match.group("val")).strip()
        if "prenesi-podnapis/prenos/" in href.lower():
            download_url = urllib.parse.urljoin(page_url or BASE_URL + "/", href)
            break

    release = ""
    pos = 0
    while True:
        s_open = _SPAN_OPEN_RE.search(text, pos)
        if not s_open:
            break
        s_close = _SPAN_CLOSE_RE.search(text, s_open.end())
        if not s_close:
            break
        pos = s_close.end()
        cls_match = _ATTR_CLASS_RE.search(s_open.group("attrs"))
        if cls_match and "info_podnapisi_text_relse" in cls_match.group("val").split():
            release = _strip_tags(text[s_open.end():s_close.start()])
            break
    if release.lower() in ("ni podatka", "n/a", "-"):
        release = ""
    return {
        "download_url": download_url,
        "release": release,
    }


def _extract_title_link(block):
    pos = 0
    while True:
        s_open = _SPAN_OPEN_RE.search(block, pos)
        if not s_open:
            return None
        s_close = _SPAN_CLOSE_RE.search(block, s_open.end())
        if not s_close:
            return None
        pos = s_close.end()
        cls_match = _ATTR_CLASS_RE.search(s_open.group("attrs"))
        if not cls_match or "podnapisi_podnapis_text_levo" not in cls_match.group("val").split():
            continue
        inner = block[s_open.end():s_close.start()]
        a_open = _ANCHOR_OPEN_RE.search(inner)
        if not a_open:
            return None
        a_close = _ANCHOR_CLOSE_RE.search(inner, a_open.end())
        if not a_close:
            return None
        href_match = _ATTR_HREF_RE.search(a_open.group("attrs"))
        if not href_match:
            return None
        href = html.unescape(href_match.group("val")).strip()
        id_match = _INFO_ID_RE.search(href)
        if not id_match:
            return None
        return id_match.group("id"), href, _strip_tags(inner[a_open.end():a_close.start()])


def _extract_flag_lang(block):
    for img in _IMG_TAG_RE.finditer(block):
        attrs = img.group("attrs")
        cls_match = _ATTR_CLASS_RE.search(attrs)
        if not cls_match or "podnapisi_jezik_slikca" not in cls_match.group("val").split():
            continue
        src_match = _ATTR_SRC_RE.search(attrs)
        if not src_match:
            continue
        basename = os.path.basename(urllib.parse.urlsplit(src_match.group("val")).path).lower()
        return FLAG_TO_ALPHA3.get(basename)
    return None


def _extract_span_fields(block):
    fields = {}
    simple_classes = {
        "podnapisi_naslov_text_fps",
        "podnapisi_naslov_text_st_cd",
        "podnapisi_naslov_text_prenosi",
    }
    nested_classes = {
        "podnapisi_naslov_text_poslal",
        "podnapisi_naslov_text_sezona",
        "podnapisi_naslov_text_epizoda",
    }
    pos = 0
    while True:
        s_open = _SPAN_OPEN_RE.search(block, pos)
        if not s_open:
            break
        cls_match = _ATTR_CLASS_RE.search(s_open.group("attrs"))
        cls_tokens = cls_match.group("val").split() if cls_match else []
        s_close = _SPAN_CLOSE_RE.search(block, s_open.end())
        if not s_close:
            break
        matched_simple = next((c for c in cls_tokens if c in simple_classes), None)
        if matched_simple:
            if matched_simple not in fields:
                fields[matched_simple] = _strip_tags(block[s_open.end():s_close.start()])
            pos = s_close.end()
            continue
        matched_nested = next((c for c in cls_tokens if c in nested_classes), None)
        is_release = any(c.startswith("podnapisi_naslov_text_relese") for c in cls_tokens)
        if matched_nested or is_release:
            # These wrappers contain <b>Label:</b><span class="crna_barva">VALUE</span></span>
            inner_open = _SPAN_OPEN_RE.search(block, s_open.end(), s_close.start())
            if inner_open:
                val = _strip_tags(block[inner_open.end():s_close.start()])
            else:
                val = _strip_tags(block[s_open.end():s_close.start()])
            key = matched_nested if matched_nested else "release"
            if key not in fields:
                fields[key] = val
            pos = s_close.end()
            continue
        pos = s_open.end()
    return fields


def _clean_release_label(value):
    return re.sub(r"^Release:\s*", "", value or "", flags=re.I).strip()


def derive_matches(video, item):
    video = video or {}
    matches = []
    if item.get("media_type") == "episode":
        if _title_matches(video.get("series"), item.get("title")):
            matches.append("series")
        req_season = _safe_int(video.get("season"))
        req_episode = _safe_int(video.get("episode"))
        if item.get("season") is not None and req_season is not None:
            if int(item["season"]) == req_season:
                matches.append("season")
        if item.get("episode") is not None and req_episode is not None:
            if int(item["episode"]) == req_episode:
                matches.append("episode")
    else:
        if _title_matches(video.get("title"), item.get("title")):
            matches.append("title")
        req_year = _safe_int(video.get("year"))
        item_year = _safe_int(item.get("year"))
        if req_year is not None and item_year is not None and req_year == item_year:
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
                req_season = _safe_int(video.get("season"))
                req_episode = _safe_int(video.get("episode"))
                if req_season is None or req_episode is None:
                    return []
                params["se"] = str(req_season)
                params["ep"] = str(req_episode)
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
    if not members:
        return None
    want_forced = bool(payload.get("forced"))
    eligible = [name for name in members if _entry_flags(name)[0] == want_forced]
    if not eligible:
        raise ValueError("slopodnapisi archive contains no subtitle matching requested forced variant")

    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if season is not None and episode is not None:
        matches = [name for name in eligible if _member_has_episode(name, season, episode)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None
        non_conflicting = [name for name in eligible if _member_episode_compatible(name, season, episode)]
        if not non_conflicting:
            raise ValueError(f"slopodnapisi archive contains no subtitle matching S{season:02d}E{episode:02d}")
        if len(non_conflicting) == 1 and len(non_conflicting) < len(members):
            return non_conflicting[0]
        return None
    if len(eligible) == 1 and len(eligible) < len(members):
        return eligible[0]
    return None


def _entry_flags(text):
    normalized = _normalize_release(text)
    forced = bool(re.search(r"(?:^|\.)forced(?:\.|$)", normalized))
    hi = bool(re.search(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)", normalized))
    return forced, hi


def _member_episode_compatible(name, season, episode):
    text = (name or "").lower()
    for pat in (_MEMBER_SXXEXX_RE, _MEMBER_X_RE):
        match = pat.search(text)
        if match:
            return int(match.group("season")) == season and int(match.group("episode")) == episode
    return True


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
        req_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if req_year is not None and row_year is not None:
            if abs(req_year - row_year) > 1:
                return False
        return True
    if not _title_matches(video.get("series"), row.get("title")):
        return False
    req_season = _safe_int(video.get("season"))
    req_episode = _safe_int(video.get("episode"))
    if row.get("season") is None or row.get("episode") is None or req_season is None or req_episode is None:
        return False
    return int(row["season"]) == req_season and int(row["episode"]) == req_episode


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
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _safe_int(item)
            if parsed is not None:
                return parsed
        return None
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
