"""Subkade provider for the Bazarr+ Provider Hub catalog."""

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
from http.cookiejar import CookieJar

PROVIDER_ID = "subkade"
BASE_URL = "https://subkade.ir"
API_POSTS_URL = f"{BASE_URL}/wp-json/wp/v2/posts"
HTTP_TIMEOUT_SECONDS = 20
MAX_API_BYTES = 4 * 1024 * 1024
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SUPPORTED_LANGUAGES = {"fas": "fa", "ara": "ar", "eng": "en"}
ALPHA2_TO_ALPHA3 = {"fa": "fas", "per": "fas", "ar": "ara", "en": "eng"}
_SECTION_CLASS_TO_LANG = {
    "farsi": "fas",
    "persian": "fas",
    "english": "eng",
    "arabic": "ara",
}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
_MAX_DETAIL_FETCHES = 5
_MAX_SEARCH_RESULTS = 20

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_HREF_RE = re.compile(r"""(?<![a-z0-9_-])href=(?:"([^"]*)"|'([^']*)')""", re.I)
_IMDB_RE = re.compile(r"\btt\d{6,9}\b", re.I)
_YEAR_RE = re.compile(r"(?:^|[^0-9])(19\d{2}|20\d{2})(?:[^0-9]|$)")
_SE_RE = re.compile(r"(?<![a-z0-9])s0{0,2}(\d{1,2})[\s._-]{0,3}e0{0,2}(\d{1,3})(?!\d)", re.I)
_NX_RE = re.compile(r"(?<!\d)(\d{1,2})x0{0,2}(\d{1,3})(?!\d)", re.I)
_SEASON_TOKEN_RE = re.compile(r"(?<![a-z0-9])s0{0,2}(\d{1,2})(?![a-z0-9])", re.I)
_PERSIAN_SEASON_RE = re.compile(r"فصل[ \t]{0,3}(\d{1,2})")
_PERSIAN_EP_RANGE_RE = re.compile(r"قسمت[ \t]{0,3}(\d{1,3})[ \t]{0,3}تا[ \t]{0,3}(\d{1,3})")
_PERSIAN_EP_SINGLE_RE = re.compile(r"قسمت[ \t]{0,3}(\d{1,3})")
_FORCED_RE = re.compile(r"(?:^|\.)forced(?:\.|$)")
_HI_RE = re.compile(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)")
_PERSIAN_PREFIX_RE = re.compile(
    r"^(?:دانلود[ \t]+)?زیرنویس[ \t]+(?:فارسی[ \t]+)?(?:انیمیشن[ \t]+سریالی|انیمه[ \t]+سریالی|فیلم|سریال|مستند|انیمیشن|انیمه)[ \t]*",
)
_DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def _verify_subkade_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        raise ValueError("subkade URL contains disallowed characters")
    split = urllib.parse.urlsplit(raw)
    if split.scheme.lower() != "https" or "@" in split.netloc:
        raise ValueError("subkade URL must target https://subkade.ir or https://*.subkade.ir")
    host, _, port = split.netloc.lower().partition(":")
    if port not in ("", "443") or not host:
        raise ValueError("subkade URL must target https://subkade.ir or https://*.subkade.ir")
    if ".." in host or host.startswith(".") or host.endswith("."):
        raise ValueError("subkade URL has invalid host")
    if not all(ch in _HOST_CHARS for ch in host):
        raise ValueError("subkade URL has invalid host")
    if host != "subkade.ir" and not host.endswith(".subkade.ir"):
        raise ValueError("subkade URL must target https://subkade.ir or https://*.subkade.ir")
    return raw


def _build_queries(video):
    video = video or {}
    kind = video.get("kind")
    queries = []

    def add(value):
        cleaned = _WS_RE.sub(" ", str(value or "").strip())
        if cleaned and cleaned not in queries:
            queries.append(cleaned)

    if kind == "episode":
        series = str(video.get("series") or "").strip()
        if not series or _safe_int(video.get("season")) is None or _safe_int(video.get("episode")) is None:
            return []
        add(series)
        return queries

    if kind == "movie":
        title = str(video.get("title") or "").strip()
        if not title:
            return []
        add(title)
        original = str(video.get("original_title") or "").strip()
        if original and _normalize(original) != _normalize(title):
            add(original)
        return queries

    return []


def parse_search_posts(posts):
    if not isinstance(posts, list):
        return []
    rows = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        post_id = _safe_int(post.get("id"))
        if post_id is None:
            continue
        raw_link = str(post.get("link") or "").strip()
        try:
            page_url = _verify_subkade_url(raw_link)
        except ValueError:
            continue
        title_obj = post.get("title")
        raw_title = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
        full_title = _strip_tags(raw_title)
        if not full_title:
            continue
        clean_title, year, post_media = _parse_post_title(full_title)
        content_obj = post.get("content")
        raw_content = content_obj.get("rendered", "") if isinstance(content_obj, dict) else str(content_obj or "")
        imdb_match = _IMDB_RE.search(raw_content)
        rows.append(
            {
                "post_id": post_id,
                "raw_title": full_title,
                "title": clean_title,
                "year": year,
                "post_media": post_media,
                "page_url": page_url,
                "imdb_id": imdb_match.group(0).lower() if imdb_match else None,
            }
        )
    return rows


def _parse_post_title(full_title):
    text = _translate_digits(str(full_title or "").strip())
    post_media = None
    if "سریال" in text or "سریالی" in text:
        post_media = "episode"
    elif "فیلم" in text or "مستند" in text:
        post_media = "movie"
    cleaned = _PERSIAN_PREFIX_RE.sub("", text).strip()
    year = _extract_year(cleaned)
    if year is not None:
        cleaned = re.sub(rf"\b{year}\b", "", cleaned).strip(" -:\u2013()")
    return cleaned or text, year, post_media


def parse_post_page(body, post_meta=None):
    text = _decode_html(body)
    post_meta = post_meta or {}
    page_url = post_meta.get("page_url") or (BASE_URL + "/")
    imdb_match = _IMDB_RE.search(text)
    imdb_id = imdb_match.group(0).lower() if imdb_match else post_meta.get("imdb_id")

    items = []
    seen_urls = set()
    marker = '<div class="sk-download-list '
    pos = 0
    while True:
        start = text.find(marker, pos)
        if start == -1:
            break
        cls_start = start + len(marker)
        cls_end = text.find('"', cls_start)
        if cls_end == -1:
            break
        section_classes = text[cls_start:cls_end].lower().split()
        lang_alpha3 = None
        for token in section_classes:
            if token in _SECTION_CLASS_TO_LANG:
                lang_alpha3 = _SECTION_CLASS_TO_LANG[token]
                break
        next_section = text.find(marker, cls_end)
        block = text[cls_end:next_section] if next_section != -1 else text[cls_end:]
        pos = next_section if next_section != -1 else len(text)
        if not lang_alpha3:
            continue
        body_start = block.find('<div class="body">')
        if body_start == -1:
            continue
        body_end = block.find("</div>", body_start)
        body_html = block[body_start:body_end] if body_end != -1 else block[body_start:]
        for li_html in _iter_list_items(body_html):
            if 'class="lock"' in li_html or "class='lock'" in li_html:
                continue
            item = _parse_download_li(li_html, lang_alpha3, page_url)
            if not item or item["download_url"] in seen_urls:
                continue
            seen_urls.add(item["download_url"])
            items.append(item)

    return {"imdb_id": imdb_id, "items": items}


def _iter_list_items(section_html):
    pos = 0
    lower = section_html.lower()
    while True:
        start = lower.find("<li", pos)
        if start == -1:
            break
        open_end = lower.find(">", start)
        if open_end == -1:
            break
        close = lower.find("</li>", open_end)
        if close == -1:
            break
        yield section_html[open_end + 1 : close]
        pos = close + 5


def _parse_download_li(li_html, lang_alpha3, page_url):
    download_url = None
    for match in _HREF_RE.finditer(li_html):
        href = html.unescape(match.group(1) if match.group(1) is not None else match.group(2)).strip()
        if not href or "/account/vip" in href.lower():
            continue
        joined = urllib.parse.urljoin(page_url, href)
        try:
            safe_url = _verify_subkade_url(joined)
        except ValueError:
            continue
        path_lower = urllib.parse.urlsplit(safe_url).path.lower()
        if path_lower.endswith(ARCHIVE_EXTENSIONS) or path_lower.endswith(SUBTITLE_EXTENSIONS):
            download_url = safe_url
            break
    if not download_url:
        return None

    filename = urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(download_url).path)) or "subkade.zip"
    text = _translate_digits(_strip_tags(li_html))
    season, episode, ep_start, ep_end = _parse_episode_metadata(filename, text)
    return {
        "language": lang_alpha3,
        "download_url": download_url,
        "filename": filename,
        "description": text,
        "season": season,
        "episode": episode,
        "episode_start": ep_start,
        "episode_end": ep_end,
    }


def _parse_episode_metadata(filename, description):
    season, episode = _extract_season_episode(filename)
    ep_start = None
    ep_end = None
    if season is None:
        ps = _PERSIAN_SEASON_RE.search(description or "")
        if ps:
            season = int(ps.group(1))
    if episode is None and description:
        range_match = _PERSIAN_EP_RANGE_RE.search(description)
        if range_match:
            ep_start = int(range_match.group(1))
            ep_end = int(range_match.group(2))
        else:
            single_match = _PERSIAN_EP_SINGLE_RE.search(description)
            if single_match:
                episode = int(single_match.group(1))
    return season, episode, ep_start, ep_end


def _extract_season_episode(text):
    value = str(text or "")
    match = _SE_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _NX_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    season_match = _SEASON_TOKEN_RE.search(value)
    if season_match:
        return int(season_match.group(1)), None
    return None, None


def _extract_year(text):
    match = _YEAR_RE.search(str(text or ""))
    return int(match.group(1)) if match else None


def _requested_languages(languages):
    grouped = {}
    for language in languages or []:
        alpha3 = _alpha3_for_language(language)
        if alpha3 not in SUPPORTED_LANGUAGES:
            continue
        variant = {
            "alpha3": alpha3,
            "alpha2": SUPPORTED_LANGUAGES[alpha3],
            "hi": bool(language.get("hi")) if isinstance(language, dict) else False,
            "forced": bool(language.get("forced")) if isinstance(language, dict) else False,
        }
        grouped.setdefault(alpha3, []).append(variant)
    return grouped


def _alpha3_for_language(language):
    if isinstance(language, dict):
        alpha3 = str(language.get("alpha3") or "").strip().lower()
        if alpha3 in SUPPORTED_LANGUAGES:
            return alpha3
        if alpha3 in ALPHA2_TO_ALPHA3:
            return ALPHA2_TO_ALPHA3[alpha3]
        alpha2 = str(language.get("alpha2") or "").strip().lower()
        return ALPHA2_TO_ALPHA3.get(alpha2)
    value = str(language or "").strip().lower()
    if value in SUPPORTED_LANGUAGES:
        return value
    return ALPHA2_TO_ALPHA3.get(value)


def _entry_flags(text):
    normalized = _normalize_release(text)
    forced = bool(_FORCED_RE.search(normalized))
    hi = bool(_HI_RE.search(normalized))
    return forced, hi


def _variant_matches_entry(variant, text):
    forced, hi = _entry_flags(text)
    return bool(variant.get("forced")) == forced and bool(variant.get("hi")) == hi


def _video_titles(video, media_type):
    titles = []

    def add(value):
        cleaned = str(value or "").strip()
        if cleaned and cleaned not in titles:
            titles.append(cleaned)

    if media_type == "episode":
        add(video.get("series"))
    else:
        add(video.get("title"))
        add(video.get("original_title"))
    for key in ("alternative_titles", "alternative_series"):
        extra = video.get(key)
        if isinstance(extra, (list, tuple, set)):
            for item in extra:
                add(item)
    return titles


def _post_matches_video(post, video, media_type):
    wanted_titles = _video_titles(video, media_type)
    if not any(_title_matches(wanted, post.get("title")) for wanted in wanted_titles):
        return False
    if media_type == "movie":
        if post.get("post_media") == "episode":
            return False
        video_year = _safe_int(video.get("year"))
        post_year = _safe_int(post.get("year"))
        if video_year is not None and post_year is not None and video_year != post_year:
            return False
    else:
        if post.get("post_media") == "movie":
            return False
    return True


def _item_matches_video(item, video, media_type):
    if media_type == "movie":
        return item.get("season") is None and item.get("episode") is None
    wanted_season = _safe_int(video.get("season"))
    wanted_episode = _safe_int(video.get("episode"))
    if wanted_season is None or wanted_episode is None:
        return False
    item_season = _safe_int(item.get("season"))
    item_episode = _safe_int(item.get("episode"))
    if item_season is not None and item_season != wanted_season:
        return False
    if item_episode is not None and item_episode != wanted_episode:
        return False
    ep_start = _safe_int(item.get("episode_start"))
    ep_end = _safe_int(item.get("episode_end"))
    if ep_start is not None and ep_end is not None:
        if not (ep_start <= wanted_episode <= ep_end):
            return False
    return True


def derive_matches(video, post, item, media_type):
    video = video or {}
    matches = []
    wanted_titles = _video_titles(video, media_type)
    title_ok = any(_title_matches(wanted, post.get("title")) for wanted in wanted_titles)
    post_imdb = _normalize_imdb(post.get("imdb_id"))
    if media_type == "episode":
        if title_ok:
            matches.append("series")
        video_imdb = _normalize_imdb(video.get("series_imdb_id"))
        if video_imdb and post_imdb and video_imdb == post_imdb:
            matches.append("series_imdb_id")
        wanted_season = _safe_int(video.get("season"))
        wanted_episode = _safe_int(video.get("episode"))
        if wanted_season is not None and item.get("season") == wanted_season:
            matches.append("season")
        if wanted_episode is not None and item.get("episode") == wanted_episode:
            matches.append("episode")
    else:
        if title_ok:
            matches.append("title")
        video_imdb = _normalize_imdb(video.get("imdb_id"))
        if video_imdb and post_imdb and video_imdb == post_imdb:
            matches.append("imdb_id")
        video_year = _safe_int(video.get("year"))
        post_year = _safe_int(post.get("year"))
        if video_year is not None and post_year is not None and video_year == post_year:
            matches.append("year")

    release_tokens = set(_normalize_release(item.get("filename")).split("."))
    for key in ("release_group", "source", "resolution", "video_codec", "audio_codec"):
        value = _normalize_release(video.get(key))
        if not value:
            continue
        parts = [part for part in value.split(".") if part]
        if parts and all(part in release_tokens for part in parts):
            matches.append(key)
    return matches


def _score_matches(matches):
    score = 35
    weights = {
        "title": 20,
        "series": 20,
        "imdb_id": 20,
        "series_imdb_id": 20,
        "year": 10,
        "season": 12,
        "episode": 15,
        "release_group": 7,
        "source": 5,
        "resolution": 4,
        "video_codec": 3,
        "audio_codec": 3,
    }
    for name in matches:
        score += weights.get(name, 0)
    return min(score, 100)


class SubkadeProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                try:
                    target = _verify_subkade_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
                except ValueError:
                    if fp is not None:
                        fp.close()
                    raise
                return super().redirect_request(req, fp, code, msg, headers, target)

        self._opener = urllib.request.build_opener(
            _RedirectGuard(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, max_bytes=MAX_ARCHIVE_BYTES):
        safe_url = _verify_subkade_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "fa-IR,fa;q=0.9,en-US;q=0.7,en;q=0.6",
        }
        if referer:
            headers["Referer"] = _verify_subkade_url(referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("subkade response exceeded size limit")
            return body

    def search(self, video, languages, config):
        video = dict(video or {})
        requested = _requested_languages(languages)
        if not requested:
            return []
        media_type = video.get("kind")
        if media_type not in ("movie", "episode"):
            return []
        queries = _build_queries(video)
        if not queries:
            return []

        config = dict(config or {})
        matched_posts = []
        seen_post_ids = set()

        for query in queries:
            _sleep(config)
            params = urllib.parse.urlencode(
                {
                    "search": query,
                    "per_page": 10,
                    "_fields": "id,slug,link,title,content,categories",
                }
            )
            raw = self._http_get(f"{API_POSTS_URL}?{params}", referer=BASE_URL + "/", max_bytes=MAX_API_BYTES)
            if _is_challenge_html(raw):
                raise RuntimeError("subkade search blocked by bot challenge")
            for post in parse_search_posts(_parse_json_list(raw)):
                if post["post_id"] in seen_post_ids:
                    continue
                if not _post_matches_video(post, video, media_type):
                    continue
                seen_post_ids.add(post["post_id"])
                matched_posts.append(post)
            if matched_posts:
                break

        video_imdb = _normalize_imdb(
            video.get("series_imdb_id") if media_type == "episode" else video.get("imdb_id")
        )
        results = []
        seen_candidates = set()

        for post in matched_posts[:_MAX_DETAIL_FETCHES]:
            _sleep(config)
            page_body = self._http_get(post["page_url"], referer=BASE_URL + "/", max_bytes=MAX_PAGE_BYTES)
            if _is_challenge_html(page_body):
                raise RuntimeError("subkade post page blocked by bot challenge")
            parsed_page = parse_post_page(page_body, post)
            page_imdb = _normalize_imdb(parsed_page.get("imdb_id"))
            if video_imdb and page_imdb and video_imdb != page_imdb:
                continue
            enriched_post = {**post, "imdb_id": page_imdb or post.get("imdb_id")}
            for item in parsed_page.get("items") or []:
                lang_alpha3 = item["language"]
                if lang_alpha3 not in requested:
                    continue
                if not _item_matches_video(item, video, media_type):
                    continue
                for variant in requested[lang_alpha3]:
                    if not _variant_matches_entry(variant, item["filename"]):
                        continue
                    cand_key = (item["download_url"], lang_alpha3, variant["hi"], variant["forced"])
                    if cand_key in seen_candidates:
                        continue
                    seen_candidates.add(cand_key)
                    results.append(self._result(video, enriched_post, item, media_type, variant))
                    if len(results) >= _MAX_SEARCH_RESULTS:
                        break
                if len(results) >= _MAX_SEARCH_RESULTS:
                    break
            if len(results) >= _MAX_SEARCH_RESULTS:
                break

        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, post, item, media_type, variant):
        matches = derive_matches(video, post, item, media_type)
        score = _score_matches(matches)
        season = _safe_int(video.get("season")) if media_type == "episode" else None
        episode = _safe_int(video.get("episode")) if media_type == "episode" else None
        release_info = item["filename"]
        variant_key = f"{variant['alpha3']}:{int(variant['hi'])}:{int(variant['forced'])}"
        digest = hashlib.sha1(f"{post['post_id']}:{item['download_url']}:{variant_key}".encode("utf-8")).hexdigest()[:16]
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "post_id": post["post_id"],
            "download_url": item["download_url"],
            "page_url": post["page_url"],
            "filename": item["filename"],
            "title": post["title"],
            "year": post.get("year"),
            "imdb_id": post.get("imdb_id"),
            "season": season,
            "episode": episode,
            "language": variant["alpha3"],
            "forced": bool(variant["forced"]),
            "hi": bool(variant["hi"]),
            "release_info": release_info,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"subkade-{digest}",
            "language": {
                "alpha3": variant["alpha3"],
                "alpha2": variant["alpha2"],
                "hi": bool(variant["hi"]),
                "forced": bool(variant["forced"]),
            },
            "release_info": release_info,
            "filename": item["filename"],
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": bool(variant["hi"]),
            "page_link": post["page_url"],
            "display": {
                "source": "subkade.ir",
                "title": post["title"],
                "release": release_info,
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del config
        payload = dict(provider_payload or {})
        if isinstance(language, dict):
            if "forced" in language:
                payload["forced"] = bool(language["forced"])
            if "hi" in language:
                payload["hi"] = bool(language["hi"])
        download_url = payload.get("download_url")
        if not download_url:
            raise ValueError("subkade download requires download_url")
        safe_url = _verify_subkade_url(download_url)
        referer = payload.get("page_url") or (BASE_URL + "/")
        body = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _detect_subtitle_format(body):
    sample = (body or b"")[:2048].lstrip(b"\xef\xbb\xbf").lstrip().lower()
    if sample.startswith(b"webvtt"):
        return "vtt"
    if sample.startswith(b"[script info]") or b"\n[script info]" in sample:
        return "ass"
    if re.match(rb"^\{\d+\}\{\d+\}", sample):
        return "sub"
    return None


def _download_payload(body, payload):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"subkade empty download for {payload.get('download_url')}")
    if _is_challenge_html(body):
        raise ValueError(f"subkade returned a bot challenge for {payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"subkade returned an HTML page for {payload.get('download_url')}")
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
    url_path = urllib.parse.urlsplit(payload.get("download_url") or "").path
    ext = (
        _subtitle_extension(payload.get("filename"))
        or _subtitle_extension(url_path)
        or _detect_subtitle_format(body)
        or "srt"
    )
    return _content_payload(_normalize_line_endings(body), ext)


def _select_zip_member(body, payload):
    payload = payload or {}
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body or b"")):
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = [
            name
            for name in archive.namelist()
            if not name.endswith("/")
            and _is_subtitle_file(name)
            and not os.path.basename(name).startswith(".")
        ]
    if not members:
        return None
    want_forced = bool(payload.get("forced"))
    eligible = [name for name in members if _entry_flags(name)[0] == want_forced]
    if not eligible:
        raise ValueError("subkade archive contains no subtitle matching requested forced variant")
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if len(eligible) == 1:
        if season is not None and episode is not None:
            m_season, m_episode = _extract_season_episode(eligible[0])
            if m_season is not None and m_episode is not None and (m_season != season or m_episode != episode):
                raise ValueError(f"subkade archive does not contain S{season:02d}E{episode:02d}")
        return eligible[0] if len(members) > 1 else None
    if season is None or episode is None:
        return None
    matches = [name for name in eligible if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        all_tagged = all(_extract_season_episode(name)[1] is not None for name in eligible)
        if all_tagged:
            raise ValueError(f"subkade archive does not contain S{season:02d}E{episode:02d}")
    return None


def _member_has_episode(name, season, episode):
    text = (name or "").lower()
    return bool(
        re.search(rf"(?<![a-z0-9])s0{{0,2}}{season}[\s._-]{{0,3}}e0{{0,2}}{episode}(?!\d)", text)
        or re.search(rf"(?<!\d){season}x0{{0,2}}{episode}(?!\d)", text)
        or re.search(rf"(?<![a-z0-9]){season}{episode:02d}(?![a-z0-9])", text)
    )


def _is_rar_archive(body):
    return bool(body) and (body.startswith(b"Rar!\x1a\x07\x00") or body.startswith(b"Rar!\x1a\x07\x01\x00"))


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _is_archive_body(body):
    return _is_rar_archive(body) or _is_7z_archive(body) or zipfile.is_zipfile(io.BytesIO(body or b""))


def _is_subtitle_file(filename):
    lowered = (filename or "").lower()
    return lowered.endswith(SUBTITLE_EXTENSIONS)


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for ext in SUBTITLE_EXTENSIONS:
        if lowered.endswith(ext):
            return ext[1:]
    return None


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


def _is_challenge_html(body):
    if not _is_html_body(body):
        return False
    sample = (body or b"")[:8192].lower()
    return any(
        marker in sample
        for marker in (
            b"cf-chl",
            b"challenges.cloudflare.com",
            b"turnstile",
            b"just a moment",
            b"verify you are human",
            b"g-recaptcha",
            b"hcaptcha",
        )
    )


def _content_payload(content, subtitle_format):
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": False,
    }


def _content_type(subtitle_format):
    if subtitle_format == "srt":
        return "application/x-subrip"
    if subtitle_format == "vtt":
        return "text/vtt"
    return "text/plain"


def _normalize_line_endings(content):
    return (content or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _parse_json_list(raw):
    try:
        parsed = json.loads((raw or b"[]").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("subkade returned invalid JSON") from exc
    return parsed if isinstance(parsed, list) else []


def _normalize_imdb(value):
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text.isdigit():
        return f"tt{text}"
    match = _IMDB_RE.search(text)
    return match.group(0).lower() if match else None


def _decode_html(body):
    if isinstance(body, str):
        return body
    return (body or b"").decode("utf-8", errors="replace")


def _translate_digits(value):
    return str(value or "").translate(_DIGIT_TRANSLATION)


def _sleep(config):
    delay_ms = _safe_int((config or {}).get("request_delay_ms")) or 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)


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


def _strip_tags(value):
    stripped = _TAG_RE.sub(" ", value or "")
    return _WS_RE.sub(" ", html.unescape(stripped)).strip()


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
