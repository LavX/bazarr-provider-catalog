"""R3Sub provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "r3sub"
BASE_URL = "https://r3sub.com"
HOME_URL = f"{BASE_URL}/"
SEARCH_URL = f"{BASE_URL}/search.php"
SHOW_URL = f"{BASE_URL}/show.php"
DOWNLOAD_URL = f"{BASE_URL}/download.php"
JPDOWN_URL = f"{BASE_URL}/jpdown1.php"
HTTP_TIMEOUT_SECONDS = 15
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
BITMAP_MARKERS = (".sup", "-sup", "_sup", "sups.")

_TAG_RE = re.compile(r"<[^<>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_P_OPEN_RE = re.compile(r"<p\b(?P<attrs>[^<>]*)>", re.I)
_P_CLOSE_RE = re.compile(r"</p>", re.I | re.ASCII)
_SPAN_OPEN_RE = re.compile(r"<span\b(?P<attrs>[^<>]*)>", re.I)
_SPAN_CLOSE_RE = re.compile(r"</span>", re.I | re.ASCII)
_META_TAG_RE = re.compile(r"<meta\b(?P<attrs>[^<>]*)>", re.I)
_ATTR_HREF_RE = re.compile(r"(?<![A-Za-z0-9_-])href=['\"](?P<val>[^'\"]+)['\"]", re.I)
_ATTR_CLASS_RE = re.compile(r"(?<![A-Za-z0-9_-])class=['\"](?P<val>[^'\"]+)['\"]", re.I)
_ATTR_CONTENT_RE = re.compile(r"(?<![A-Za-z0-9_-])content=['\"](?P<val>[^'\"]*)['\"]", re.I)
_SHOW_HREF_RE = re.compile(r"^/?show\.php\?id=(?P<id>[A-Za-z0-9_-]+)$", re.I)
_IMDB_RE = re.compile(r"\b(tt\d{6,9})\b", re.I)
_YEAR_PARENS_RE = re.compile(r"\((19\d{2}|20\d{2})\)")
_SIZE_RE = re.compile(r"fa-hdd-o[^<>]*></span>\s*([0-9.]+)\s*(KB|MB|GB|B)", re.I)
_DOWNLOADS_RE = re.compile(r"fa-download[^<>]*></span>\s*(\d+)", re.I)
_FORM_OPEN_RE = re.compile(r"<form\b(?P<attrs>[^<>]*)>", re.I)
_FORM_CLOSE_RE = re.compile(r"</form>", re.I | re.ASCII)
_ACTION_RE = re.compile(r"(?<![A-Za-z0-9_-])action=['\"](?P<action>[^'\"]+)['\"]", re.I)
_INPUT_TAG_RE = re.compile(r"<input\b(?P<attrs>[^<>]*)>", re.I)
_ATTR_NAME_RE = re.compile(r"(?<![A-Za-z0-9_-])name=['\"](?P<val>[^'\"]+)['\"]", re.I)
_ATTR_VALUE_RE = re.compile(r"(?<![A-Za-z0-9_-])value=['\"](?P<val>[^'\"]*)['\"]", re.I)
_SEASON_EP_SXXEXX_RE = re.compile(r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]{0,3}e0*(?P<episode>\d{1,3})(?!\d)", re.I)
_SEASON_ONLY_EN_RE = re.compile(r"(?<![a-z0-9])(?:season\s{0,3}|s)0*(?P<season>\d{1,2})(?!\d)", re.I)
_SEASON_CN_RE = re.compile(r"第\s{0,3}([0-9一二三四五六七八九十]{1,3})\s{0,3}季")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _verify_r3sub_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise ValueError("r3sub URL contains disallowed whitespace, backslash, or control characters")
    split = urllib.parse.urlsplit(raw)
    if split.username is not None or split.password is not None or "@" in split.netloc:
        raise ValueError("r3sub URL must not contain credentials")
    host, _, port = split.netloc.lower().partition(":")
    if split.scheme.lower() != "https" or port not in ("", "443"):
        raise ValueError("r3sub URL must target https://r3sub.com")
    if (
        not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in ".-" for ch in host)
    ):
        raise ValueError("r3sub URL must target https://r3sub.com")
    if host not in ("r3sub.com", "www.r3sub.com"):
        raise ValueError("r3sub URL must target https://r3sub.com")
    return raw


class _R3SubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _verify_r3sub_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def parse_search_results(body):
    text = _decode_html(body)
    marker = '<div class="movie movie--preview'
    parts = text.split(marker)
    if len(parts) < 2:
        return []
    rows = []
    for chunk in parts[1:]:
        end_idx = chunk.find('<div class="clearfix">')
        block = chunk[:end_idx] if end_idx >= 0 else chunk[:4000]
        sub_id, zh_title, uploader = _extract_card_links(block)
        if not sub_id:
            continue
        raw_option = _extract_movie_option(block)
        en_title, year = _parse_title_year(raw_option)
        imdb_match = _IMDB_RE.search(block)
        imdb_id = imdb_match.group(1).lower() if imdb_match else None
        badges = _extract_card_badges(block)
        size_kb = _parse_size_kb(block)
        downloads = _parse_downloads(block)
        rows.append(
            {
                "sub_id": sub_id,
                "page_url": f"{SHOW_URL}?id={sub_id}",
                "zh_title": zh_title,
                "en_title": en_title,
                "year": year,
                "imdb_id": imdb_id,
                "media_badge": badges.get("btn--slow", ""),
                "source_badge": badges.get("btn--info", ""),
                "lang_badge": badges.get("btn--shine", ""),
                "format_badge": badges.get("btn--warning", ""),
                "uploader": uploader or None,
                "size_kb": size_kb,
                "downloads": downloads,
            }
        )
    return rows


def _extract_card_links(block):
    sub_id = None
    zh_title = ""
    uploader = ""
    pos = 0
    while True:
        a_open = _ANCHOR_OPEN_RE.search(block, pos)
        if not a_open:
            break
        a_close = _ANCHOR_CLOSE_RE.search(block, a_open.end())
        if not a_close:
            break
        pos = a_close.end()
        href_match = _ATTR_HREF_RE.search(a_open.group("attrs"))
        if not href_match:
            continue
        href = html.unescape(href_match.group("val")).strip()
        if sub_id is None:
            show_match = _SHOW_HREF_RE.match(href)
            if show_match:
                sub_id = show_match.group("id")
                zh_title = _strip_tags(block[a_open.end():a_close.start()])
                continue
        if not uploader and "search.php?" in href.lower() and "type=user" in href.lower():
            uploader = _strip_tags(block[a_open.end():a_close.start()])
    return sub_id, zh_title, uploader


def _extract_movie_option(block):
    pos = 0
    while True:
        p_open = _P_OPEN_RE.search(block, pos)
        if not p_open:
            break
        p_close = _P_CLOSE_RE.search(block, p_open.end())
        if not p_close:
            break
        pos = p_close.end()
        cls_match = _ATTR_CLASS_RE.search(p_open.group("attrs"))
        if cls_match and cls_match.group("val").strip().lower() == "movie__option":
            return _strip_tags(block[p_open.end():p_close.start()])
    return ""


def _extract_card_badges(block):
    badges = {}
    pos = 0
    while True:
        s_open = _SPAN_OPEN_RE.search(block, pos)
        if not s_open:
            break
        s_close = _SPAN_CLOSE_RE.search(block, s_open.end())
        if not s_close:
            break
        pos = s_close.end()
        cls_match = _ATTR_CLASS_RE.search(s_open.group("attrs"))
        if not cls_match:
            continue
        classes = set(cls_match.group("val").split())
        for key in ("btn--slow", "btn--info", "btn--shine", "btn--warning"):
            if key in classes and key not in badges:
                badges[key] = _strip_tags(block[s_open.end():s_close.start()])
    return badges


def parse_show_download_form(body):
    text = _decode_html(body)
    forms = _extract_forms(text, target_action="download.php")
    # Prefer the Taiwan / zh download form (not the China Geetest captcha form).
    preferred = None
    for form in forms:
        fields = form["fields"]
        if not fields.get("id"):
            continue
        if fields.get("lang") == "zh":
            preferred = fields
            break
        if preferred is None and fields.get("lang") != "cn":
            preferred = fields
    if preferred is None:
        return None
    filename = preferred.get("filename") or _filename_from_meta(text)
    return {
        "id": preferred["id"],
        "lang": preferred.get("lang") or "zh",
        "filename": filename or "",
    }


def parse_jpdown_form(body):
    text = _decode_html(body)
    forms = _extract_forms(text, target_action="jpdown1.php")
    for form in forms:
        if "embed-captcha" in form["body"].lower() or "g-recaptcha" in form["body"].lower():
            raise ValueError("r3sub download requires interactive captcha verification")
        fields = form["fields"]
        if fields.get("id"):
            return {
                "action": urllib.parse.urljoin(BASE_URL + "/", form["action"]),
                "id": fields["id"],
                "lang": fields.get("lang") or "tw",
            }
    return None


def derive_matches(video, item):
    video = video or {}
    matches = []
    video_imdb = _normalize_imdb(
        video.get("series_imdb_id") if item.get("media_type") == "episode" else video.get("imdb_id")
    )
    if not video_imdb and item.get("media_type") == "episode":
        video_imdb = _normalize_imdb(video.get("imdb_id"))
    if video_imdb and item.get("imdb_id") and video_imdb == item["imdb_id"].lower():
        matches.append("imdb_id")

    if item.get("media_type") == "episode":
        if _title_matches(video.get("series"), item.get("en_title")):
            matches.append("series")
    else:
        if _title_matches(video.get("title"), item.get("en_title")):
            matches.append("title")
        req_year = _safe_int(video.get("year"))
        item_year = _safe_int(item.get("year"))
        if req_year is not None and item_year is not None and req_year == item_year:
            matches.append("year")

    release_text = _normalize_release(
        f"{item.get('source_badge') or ''} {item.get('en_title') or ''} {item.get('zh_title') or ''}"
    )
    for match_name, key in (("release_group", "release_group"), ("source", "source"), ("resolution", "resolution")):
        value = _normalize_release(video.get(key))
        if value and value in release_text:
            matches.append(match_name)
    return matches


class R3SubProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            _R3SubRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES):
        safe_url = _verify_r3sub_url(url)
        headers = _headers(referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("r3sub response exceeded size limit")
            return body

    def _http_post(self, url, data, timeout=HTTP_TIMEOUT_SECONDS, referer=HOME_URL, max_bytes=MAX_ARCHIVE_BYTES):
        safe_url = _verify_r3sub_url(url)
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        headers = _headers(referer)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(safe_url, data=encoded, headers=headers, method="POST")
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("r3sub download exceeded size limit")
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
            imdb_id = _normalize_imdb(video.get("series_imdb_id") or video.get("imdb_id"))
            title_query = str(video["series"]).strip()
        elif video.get("kind") == "movie":
            if not video.get("title") and not video.get("imdb_id"):
                return []
            media_type = "movie"
            imdb_id = _normalize_imdb(video.get("imdb_id"))
            title_query = str(video.get("title") or "").strip()
        else:
            return []

        queries = []
        if imdb_id:
            queries.append(imdb_id)
        if title_query and title_query not in queries:
            queries.append(title_query)

        config = dict(config or {})
        rows = []
        for query in queries:
            _sleep(config)
            search_url = f"{SEARCH_URL}?{urllib.parse.urlencode({'s': query})}"
            body = self._http_get(search_url, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES)
            rows = parse_search_results(body)
            if rows:
                break

        results = []
        seen = set()
        for row in rows[:25]:
            if not _row_matches_language(row):
                continue
            if not _row_matches_media_and_video(row, video, media_type, imdb_id):
                continue
            if _is_probable_bitmap_pack(row):
                continue
            for variant in requested:
                # r3sub does not advertise forced or HI subtitles; never echo them onto normal rows.
                if variant["forced"] or variant["hi"]:
                    continue
                key = (row["sub_id"], variant["country_alpha2"])
                if key in seen:
                    continue
                seen.add(key)
                item = {**row, "media_type": media_type, "language": variant}
                results.append(self._result(video, item))
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, item):
        language = item["language"]
        matches = derive_matches(video, item)
        score = 35
        for match_name, points in (
            ("imdb_id", 25),
            ("title", 20),
            ("series", 20),
            ("year", 10),
            ("release_group", 7),
            ("source", 5),
            ("resolution", 4),
        ):
            if match_name in matches:
                score += points
        if (item.get("format_badge") or "").upper() == "SRT":
            score += 5
        if item.get("lang_badge") == "繁":
            score += 3

        release_parts = [part for part in (item.get("en_title") or item.get("zh_title"), item.get("source_badge"), item.get("format_badge")) if part]
        release_name = " ".join(release_parts) or f"r3sub-{item['sub_id']}"
        season = video.get("season") if item.get("media_type") == "episode" else None
        episode = video.get("episode") if item.get("media_type") == "episode" else None

        lang_dict = {
            "alpha3": "zho",
            "alpha2": "zh",
            "hi": False,
            "forced": False,
        }
        if language.get("country_alpha2"):
            lang_dict["country_alpha2"] = language["country_alpha2"]

        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "sub_id": item["sub_id"],
            "page_url": item["page_url"],
            "filename": release_name,
            "title": item.get("en_title") or item.get("zh_title"),
            "year": item.get("year"),
            "season": season,
            "episode": episode,
            "language": "zho-TW" if language.get("country_alpha2") == "TW" else "zho",
            "forced": False,
            "hi": False,
            "release_info": release_name,
        }
        lang_key = language.get("country_alpha2") or "plain"
        return {
            "provider": PROVIDER_ID,
            "id": f"r3sub-{hashlib.sha1((item['sub_id'] + ':' + lang_key).encode('utf-8')).hexdigest()[:16]}",
            "language": lang_dict,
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
                "source": "r3sub.com",
                "title": item.get("en_title") or item.get("zh_title"),
                "release": release_name,
                "uploader": item.get("uploader"),
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = dict(provider_payload or {})
        page_url = payload.get("page_url")
        sub_id = payload.get("sub_id")
        if not page_url and sub_id:
            page_url = f"{SHOW_URL}?id={sub_id}"
        if not page_url:
            raise ValueError("r3sub download requires page_url or sub_id")

        safe_page_url = _verify_r3sub_url(page_url)
        show_body = self._http_get(safe_page_url, referer=HOME_URL, max_bytes=MAX_PAGE_BYTES)
        dl_form = parse_show_download_form(show_body)
        if not dl_form:
            raise ValueError(f"r3sub detail page did not expose a download form for {safe_page_url}")

        filename = dl_form.get("filename") or payload.get("filename") or ""
        if _is_bitmap_filename(filename):
            raise ValueError(f"r3sub file {filename} is a bitmap subtitle pack (.sup), not text subtitles")

        _sleep(config)
        step2_body = self._http_post(
            DOWNLOAD_URL,
            {"id": dl_form["id"], "lang": dl_form["lang"], "filename": filename},
            referer=safe_page_url,
            max_bytes=MAX_PAGE_BYTES,
        )
        jp_form = parse_jpdown_form(step2_body)
        if not jp_form:
            raise ValueError(f"r3sub download page did not expose a final download form for {safe_page_url}")

        _sleep(config)
        file_body = self._http_post(
            jp_form["action"],
            {"id": jp_form["id"], "lang": jp_form["lang"]},
            referer=DOWNLOAD_URL,
            max_bytes=MAX_ARCHIVE_BYTES,
        )
        return _download_payload(file_body, {**payload, "filename": filename})


def _download_payload(body, payload):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"r3sub empty download for {payload.get('page_url')}")
    if _is_html_body(body):
        raise ValueError(f"r3sub returned an HTML/error page for {payload.get('page_url')}")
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
    return _content_payload(_normalize_line_endings(body), subtitle_format)


def _content_payload(content, subtitle_format):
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
        raise ValueError("r3sub archive contains no subtitle matching requested forced variant")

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
            raise ValueError(f"r3sub archive contains no subtitle matching S{season:02d}E{episode:02d}")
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
    match = _SEASON_EP_SXXEXX_RE.search(name or "")
    if not match:
        return True
    return int(match.group("season")) == season and int(match.group("episode")) == episode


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


def _extract_forms(text, target_action):
    forms = []
    pos = 0
    while True:
        f_open = _FORM_OPEN_RE.search(text, pos)
        if not f_open:
            break
        f_close = _FORM_CLOSE_RE.search(text, f_open.end())
        if not f_close:
            break
        pos = f_close.end()
        attrs = f_open.group("attrs")
        action_match = _ACTION_RE.search(attrs)
        action = html.unescape(action_match.group("action")) if action_match else ""
        if target_action not in action.lower():
            continue
        body = text[f_open.end():f_close.start()]
        fields = {}
        for inp in _INPUT_TAG_RE.finditer(body):
            i_attrs = inp.group("attrs")
            n_match = _ATTR_NAME_RE.search(i_attrs)
            if not n_match:
                continue
            v_match = _ATTR_VALUE_RE.search(i_attrs)
            fields[n_match.group("val")] = html.unescape(v_match.group("val")) if v_match else ""
        forms.append({"action": action, "fields": fields, "body": body})
    return forms


def _filename_from_meta(text):
    for tag in _META_TAG_RE.finditer(text or ""):
        attrs = tag.group("attrs")
        name_match = _ATTR_NAME_RE.search(attrs)
        if not name_match or name_match.group("val").strip().lower() != "description":
            continue
        content_match = _ATTR_CONTENT_RE.search(attrs)
        if not content_match:
            continue
        desc = html.unescape(content_match.group("val"))
        match = re.search(r"字幕檔名:([^,]+)", desc)
        if match:
            return match.group(1).strip()
    return ""


def _parse_title_year(raw_option):
    text = str(raw_option or "").strip().strip('"').strip("'")
    year = None
    year_match = _YEAR_PARENS_RE.search(text)
    if year_match:
        year = int(year_match.group(1))
        text = (text[:year_match.start()] + text[year_match.end():]).strip()
    return text.strip('"').strip(), year


def _parse_size_kb(block):
    match = _SIZE_RE.search(block or "")
    if not match:
        return None
    val = float(match.group(1))
    unit = match.group(2).upper()
    if unit == "GB":
        return val * 1024 * 1024
    if unit == "MB":
        return val * 1024
    if unit == "B":
        return val / 1024.0
    return val


def _parse_downloads(block):
    match = _DOWNLOADS_RE.search(block or "")
    return int(match.group(1)) if match else None


def _is_probable_bitmap_pack(row):
    # Huge non-SRT packs on r3sub (e.g. 49.5MB PGS .sup dumps) are bitmap subtitles, not text.
    fmt = (row.get("format_badge") or "").upper()
    size_kb = row.get("size_kb")
    if fmt != "SRT" and size_kb is not None and size_kb >= 15 * 1024:
        return True
    return False


def _is_bitmap_filename(filename):
    lowered = (filename or "").lower()
    return any(marker in lowered for marker in BITMAP_MARKERS)


def _row_matches_language(row):
    badge = (row.get("lang_badge") or "").strip()
    # r3sub is a Traditional Chinese archive; exclude explicitly English or Simplified-only uploads.
    return badge not in ("英", "簡")


def _row_matches_media_and_video(row, video, media_type, wanted_imdb):
    media_badge = (row.get("media_badge") or "").strip()
    if media_type == "movie" and media_badge == "電視劇":
        return False
    if media_type == "episode" and media_badge == "電影":
        return False

    row_imdb = (row.get("imdb_id") or "").lower()
    if wanted_imdb and row_imdb:
        if wanted_imdb != row_imdb:
            return False
    else:
        wanted_title = video.get("series") if media_type == "episode" else video.get("title")
        if not _title_matches(wanted_title, row.get("en_title")) and not _title_matches(
            wanted_title, row.get("zh_title")
        ):
            return False
        req_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if media_type == "movie" and req_year is not None and row_year is not None:
            if abs(req_year - row_year) > 1:
                return False

    if media_type == "episode":
        # If the upload explicitly pins a specific season/episode that conflicts, reject it.
        combined = f"{row.get('zh_title') or ''} {row.get('en_title') or ''}"
        req_season = _safe_int(video.get("season"))
        req_episode = _safe_int(video.get("episode"))
        se_match = _SEASON_EP_SXXEXX_RE.search(combined)
        if se_match:
            if (req_season is not None and int(se_match.group("season")) != req_season) or (
                req_episode is not None and int(se_match.group("episode")) != req_episode
            ):
                return False
        else:
            explicit_season = _explicit_single_season(combined)
            if explicit_season is not None and req_season is not None and explicit_season != req_season:
                return False
    return True


def _explicit_single_season(text):
    if "全" in text:
        return None
    cn = _SEASON_CN_RE.search(text)
    if cn:
        token = cn.group(1)
        if token.isdigit():
            return int(token)
        if token in _CN_NUM:
            return _CN_NUM[token]
    en = _SEASON_ONLY_EN_RE.search(text)
    if en:
        return int(en.group("season"))
    return None


def _requested_languages(languages):
    requested = []
    seen = set()
    for language in languages or []:
        parsed = _parse_requested_language(language)
        if not parsed:
            continue
        key = (parsed["country_alpha2"], parsed["hi"], parsed["forced"])
        if key in seen:
            continue
        seen.add(key)
        requested.append(parsed)
    return requested


def _parse_requested_language(language):
    if isinstance(language, str):
        lowered = language.strip().lower()
        if lowered in ("zho-tw", "zho-hk", "zho-mo", "zho-hant", "zh-tw", "zh-hant"):
            return {"country_alpha2": "TW", "hi": False, "forced": False}
        if lowered in ("zho", "zh"):
            return {"country_alpha2": None, "hi": False, "forced": False}
        return None
    if not isinstance(language, dict):
        return None
    alpha3 = (language.get("alpha3") or "").strip().lower()
    alpha2 = (language.get("alpha2") or "").strip().lower()
    country = (language.get("country_alpha2") or language.get("country") or "").strip().upper()
    script = (language.get("script") or "").strip().lower()
    hi = bool(language.get("hi"))
    forced = bool(language.get("forced"))

    if alpha3 in ("zho-tw", "zho-hk", "zho-mo", "zho-hant"):
        return {"country_alpha2": "TW", "hi": hi, "forced": forced}
    if alpha3 in ("zho-cn", "zho-sg", "zho-hans"):
        return None
    if alpha3 == "zho" or (not alpha3 and alpha2 == "zh"):
        if country in ("CN", "SG") or script == "hans":
            return None
        if country in ("TW", "HK", "MO") or script == "hant":
            return {"country_alpha2": "TW", "hi": hi, "forced": forced}
        return {"country_alpha2": None, "hi": hi, "forced": forced}
    return None


def _normalize_imdb(value):
    match = _IMDB_RE.search(str(value or ""))
    return match.group(1).lower() if match else None


def _headers(referer=HOME_URL):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _first_group(pattern, text):
    match = pattern.search(text or "")
    return _strip_tags(match.group("val")) if match else ""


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
    for encoding in ("utf-8-sig", "utf-8", "big5", "cp950", "latin-1"):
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
