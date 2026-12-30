"""Zoom.lk provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "zoomlk"
BASE_URL = "https://zoom.lk"
API_POSTS_URL = f"{BASE_URL}/wp-json/wp/v2/posts"
HTTP_TIMEOUT_SECONDS = 20
MAX_API_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ALLOWED_HOSTS = frozenset({"zoom.lk", "www.zoom.lk"})
_TV_CATEGORY_IDS = frozenset({10, 15, 16, 53})
_FILM_CATEGORY_ID = 13
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
_MAX_SEARCH_RESULTS = 20

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_HREF_RE = re.compile(r"""(?<![a-z0-9_-])href=(?:"([^"]*)"|'([^']*)')""", re.I)
_SUB_DOWNLOAD_RE = re.compile(r"/sub-download/(\d+)/?$", re.I)
_IMDB_RE = re.compile(r"\btt\d{6,9}\b", re.I)
_YEAR_RE = re.compile(r"(?:^|[^0-9])(19\d{2}|20\d{2})(?:[^0-9]|$)")
_SE_RE = re.compile(r"(?<![a-z0-9])s0{0,2}(\d{1,2})[\s._:-]{0,3}e0{0,2}(\d{1,3})(?!\d)", re.I)
_NX_RE = re.compile(r"(?<!\d)(\d{1,2})x0{0,2}(\d{1,3})(?!\d)", re.I)
_SEASON_PACK_RE = re.compile(
    r"(?:(?<![a-z0-9])s0{0,2}(\d{1,2})(?![a-z0-9])|\bseason[\s._-]{0,3}0{0,2}(\d{1,2})\b)",
    re.I,
)
_SINHALA_SUFFIX_RE = re.compile(r"\bsinhala[ \t]+subtitles?\b.*$", re.I)
_HITS_SUFFIX_RE = re.compile(r"\b[\d,]+[ \t]+hits\b", re.I)
_FORCED_RE = re.compile(r"(?:^|\.)forced(?:\.|$)")
_HI_RE = re.compile(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def _verify_zoomlk_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        raise ValueError("zoomlk URL contains disallowed characters")
    split = urllib.parse.urlsplit(raw)
    if split.scheme.lower() != "https" or "@" in split.netloc:
        raise ValueError("zoomlk URL must target https://zoom.lk")
    host, _, port = split.netloc.lower().partition(":")
    if (
        port not in ("", "443")
        or not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not all(ch in _HOST_CHARS for ch in host)
        or host not in _ALLOWED_HOSTS
    ):
        raise ValueError("zoomlk URL must target https://zoom.lk")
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
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if not series or season is None or episode is None:
            return []
        add(f"{series} S{season:02d} E{episode:02d}")
        add(f"{series} S{season:02d}E{episode:02d}")
        add(f"{series} S{season:02d}")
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
            page_url = _verify_zoomlk_url(raw_link)
        except ValueError:
            continue
        title_obj = post.get("title")
        raw_title = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
        full_title = _strip_tags(raw_title)
        if not full_title:
            continue
        content_obj = post.get("content")
        raw_content = content_obj.get("rendered", "") if isinstance(content_obj, dict) else str(content_obj or "")
        imdb_match = _IMDB_RE.search(raw_content)
        imdb_id = imdb_match.group(0).lower() if imdb_match else None
        categories = sorted(
            {
                cat_id
                for cat_id in (post.get("categories") or [])
                if isinstance(cat_id, int) and not isinstance(cat_id, bool)
            }
        )
        clean_title = _clean_title(full_title)
        post_year = _extract_year(clean_title)
        post_season, post_episode = _extract_season_episode(clean_title)

        links = _extract_download_links(raw_content, page_url)
        for link in links:
            label = link["label"] or clean_title
            season, episode = _extract_season_episode(label)
            if season is None:
                season, episode = post_season, post_episode
            year = _extract_year(label) or post_year
            rows.append(
                {
                    "post_id": post_id,
                    "download_id": link["download_id"],
                    "title": clean_title,
                    "label": label,
                    "page_url": page_url,
                    "download_url": link["download_url"],
                    "year": year,
                    "season": season,
                    "episode": episode,
                    "imdb_id": imdb_id,
                    "categories": categories,
                }
            )
    return rows


def _iter_anchors(html_text):
    text = html_text or ""
    lower = text.lower()
    length = len(text)
    pos = 0
    while pos < length:
        start = lower.find("<a", pos)
        if start == -1:
            break
        after = start + 2
        if after < length and lower[after] not in (" ", "\t", "\r", "\n", ">", "/"):
            pos = after
            continue
        open_end = lower.find(">", after)
        if open_end == -1:
            break
        close = lower.find("</a>", open_end + 1)
        if close == -1:
            break
        # If another <a appears before </a>, advance to the inner anchor instead of spanning.
        next_open = lower.find("<a", open_end + 1, close)
        if next_open != -1 and (
            next_open + 2 >= length or lower[next_open + 2] in (" ", "\t", "\r", "\n", ">", "/")
        ):
            pos = next_open
            continue
        yield text[after:open_end], text[open_end + 1 : close]
        pos = close + 4


def _extract_download_links(content_html, page_url):
    found = []
    seen = set()
    for attrs, body in _iter_anchors(content_html):
        href_match = _HREF_RE.search(attrs)
        if not href_match:
            continue
        raw_href = href_match.group(1) if href_match.group(1) is not None else href_match.group(2)
        href = html.unescape(raw_href).strip()
        if not href:
            continue
        joined = urllib.parse.urljoin(page_url, href)
        try:
            safe_url = _verify_zoomlk_url(joined)
        except ValueError:
            continue
        path = urllib.parse.urlsplit(safe_url).path
        sub_match = _SUB_DOWNLOAD_RE.search(path)
        path_lower = path.lower()
        is_direct = path_lower.endswith(ARCHIVE_EXTENSIONS) or path_lower.endswith(SUBTITLE_EXTENSIONS)
        if not sub_match and not is_direct:
            continue
        if safe_url in seen:
            continue
        seen.add(safe_url)
        raw_label = _strip_tags(body)
        label = _clean_download_label(raw_label)
        found.append(
            {
                "download_url": safe_url,
                "download_id": sub_match.group(1) if sub_match else None,
                "label": label,
            }
        )
    return found


def _clean_title(text):
    cleaned = _SINHALA_SUFFIX_RE.sub("", str(text or "")).strip()
    cleaned = re.sub(r"\([^)\u0d80-\u0dff]*[\u0d80-\u0dff][^)]*\)", "", cleaned)
    return _WS_RE.sub(" ", cleaned).strip(" -:\u2013")


def _clean_download_label(text):
    cleaned = _HITS_SUFFIX_RE.sub("", str(text or ""))
    cleaned = re.sub(r"^download\s*:\s*", "", cleaned, flags=re.I)
    cleaned = _SINHALA_SUFFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"[\u0d80-\u0dff]+", " ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip(" -:\u2013")


def _extract_season_episode(text):
    value = str(text or "")
    match = _SE_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _NX_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    pack = _SEASON_PACK_RE.search(value)
    if pack:
        season_str = pack.group(1) or pack.group(2)
        if season_str is not None:
            return int(season_str), None
    return None, None


def _extract_year(text):
    match = _YEAR_RE.search(str(text or ""))
    return int(match.group(1)) if match else None


def _requested_languages(languages):
    variants = []
    seen = set()
    for language in languages or []:
        if isinstance(language, dict):
            alpha3 = str(language.get("alpha3") or "").strip().lower()
            alpha2 = str(language.get("alpha2") or "").strip().lower()
            if alpha3 != "sin" and alpha2 != "si":
                continue
            hi = bool(language.get("hi"))
            forced = bool(language.get("forced"))
        else:
            code = str(language or "").strip().lower()
            if code not in ("sin", "si"):
                continue
            hi = False
            forced = False
        key = (hi, forced)
        if key not in seen:
            seen.add(key)
            variants.append({"alpha3": "sin", "alpha2": "si", "hi": hi, "forced": forced})
    return variants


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


def _row_matches_video(row, video, media_type):
    wanted_titles = _video_titles(video, media_type)
    candidate_titles = [t for t in (row.get("title"), row.get("label")) if t]
    if not any(_title_matches(wanted, cand) for wanted in wanted_titles for cand in candidate_titles):
        return False

    video_imdb = _normalize_imdb(
        video.get("series_imdb_id") if media_type == "episode" else video.get("imdb_id")
    )
    row_imdb = _normalize_imdb(row.get("imdb_id"))
    if video_imdb and row_imdb and video_imdb != row_imdb:
        return False

    categories = set(row.get("categories") or [])
    if media_type == "movie":
        if row.get("season") is not None or row.get("episode") is not None:
            return False
        if (categories & _TV_CATEGORY_IDS) and _FILM_CATEGORY_ID not in categories:
            return False
        video_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if video_year is not None and row_year is not None and video_year != row_year:
            return False
        return True

    wanted_season = _safe_int(video.get("season"))
    wanted_episode = _safe_int(video.get("episode"))
    row_season = _safe_int(row.get("season"))
    row_episode = _safe_int(row.get("episode"))
    if wanted_season is None or wanted_episode is None:
        return False
    if row_season is None or row_season != wanted_season:
        return False
    if row_episode is not None and row_episode != wanted_episode:
        return False
    return True


def derive_matches(video, row, media_type):
    video = video or {}
    matches = []
    wanted_titles = _video_titles(video, media_type)
    candidate_titles = [t for t in (row.get("title"), row.get("label")) if t]
    title_ok = any(_title_matches(wanted, cand) for wanted in wanted_titles for cand in candidate_titles)
    row_imdb = _normalize_imdb(row.get("imdb_id"))

    if media_type == "episode":
        if title_ok:
            matches.append("series")
        video_imdb = _normalize_imdb(video.get("series_imdb_id"))
        if video_imdb and row_imdb and video_imdb == row_imdb:
            matches.append("series_imdb_id")
        wanted_season = _safe_int(video.get("season"))
        wanted_episode = _safe_int(video.get("episode"))
        if wanted_season is not None and row.get("season") == wanted_season:
            matches.append("season")
        if wanted_episode is not None and row.get("episode") == wanted_episode:
            matches.append("episode")
    else:
        if title_ok:
            matches.append("title")
        video_imdb = _normalize_imdb(video.get("imdb_id"))
        if video_imdb and row_imdb and video_imdb == row_imdb:
            matches.append("imdb_id")
        video_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if video_year is not None and row_year is not None and video_year == row_year:
            matches.append("year")

    release_tokens = set(_normalize_release(f"{row.get('title') or ''} {row.get('label') or ''}").split("."))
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


class ZoomLkProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                try:
                    target = _verify_zoomlk_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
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
        safe_url = _verify_zoomlk_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "si-LK,si;q=0.9,en-US;q=0.7,en;q=0.6",
        }
        if referer:
            headers["Referer"] = _verify_zoomlk_url(referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("zoomlk response exceeded size limit")
            return body

    def search(self, video, languages, config):
        video = dict(video or {})
        variants = _requested_languages(languages)
        if not variants:
            return []
        media_type = video.get("kind")
        if media_type not in ("movie", "episode"):
            return []
        queries = _build_queries(video)
        if not queries:
            return []

        config = dict(config or {})
        results = []
        seen_candidates = set()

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
                raise RuntimeError("zoomlk search blocked by bot challenge")
            for row in parse_search_posts(_parse_json_list(raw)):
                if not _row_matches_video(row, video, media_type):
                    continue
                release_text = row.get("label") or row["title"]
                for variant in variants:
                    if not _variant_matches_entry(variant, release_text):
                        continue
                    cand_key = (row["download_url"], variant["hi"], variant["forced"])
                    if cand_key in seen_candidates:
                        continue
                    seen_candidates.add(cand_key)
                    results.append(self._result(video, row, media_type, variant))
                    if len(results) >= _MAX_SEARCH_RESULTS:
                        break
                if len(results) >= _MAX_SEARCH_RESULTS:
                    break
            if results and media_type == "movie":
                break
            if len(results) >= _MAX_SEARCH_RESULTS:
                break

        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, row, media_type, variant):
        matches = derive_matches(video, row, media_type)
        score = _score_matches(matches)
        season = _safe_int(video.get("season")) if media_type == "episode" else None
        episode = _safe_int(video.get("episode")) if media_type == "episode" else None
        release_info = row.get("label") or row["title"]
        filename = _release_filename(row)
        variant_key = f"sin:{int(variant['hi'])}:{int(variant['forced'])}"
        digest = hashlib.sha1(f"{row['post_id']}:{row['download_url']}:{variant_key}".encode("utf-8")).hexdigest()[:16]
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "post_id": row["post_id"],
            "download_id": row.get("download_id"),
            "download_url": row["download_url"],
            "page_url": row["page_url"],
            "filename": filename,
            "title": row["title"],
            "year": row.get("year"),
            "imdb_id": row.get("imdb_id"),
            "season": season,
            "episode": episode,
            "language": "sin",
            "forced": bool(variant["forced"]),
            "hi": bool(variant["hi"]),
            "release_info": release_info,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"zoomlk-{digest}",
            "language": {
                "alpha3": "sin",
                "alpha2": "si",
                "hi": bool(variant["hi"]),
                "forced": bool(variant["forced"]),
            },
            "release_info": release_info,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": bool(variant["hi"]),
            "page_link": row["page_url"],
            "display": {
                "source": "zoom.lk",
                "title": row["title"],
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
            raise ValueError("zoomlk download requires download_url")
        safe_url = _verify_zoomlk_url(download_url)
        referer = payload.get("page_url") or (BASE_URL + "/")
        body = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _release_filename(row):
    url_path = urllib.parse.urlsplit(row.get("download_url") or "").path
    direct_ext = _subtitle_extension(url_path)
    slug = _normalize_release(row.get("label") or row.get("title") or "zoomlk")
    suffix = row.get("download_id") or row.get("post_id") or "sub"
    if direct_ext:
        return f"{slug or 'zoomlk'}.{suffix}.{direct_ext}"
    return f"{slug or 'zoomlk'}.{suffix}.rar"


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
        raise ValueError(f"zoomlk empty download for {payload.get('download_url')}")
    if _is_challenge_html(body):
        raise ValueError(f"zoomlk returned a bot challenge for {payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"zoomlk returned an HTML page for {payload.get('download_url')}")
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
        raise ValueError("zoomlk archive contains no subtitle matching requested forced variant")
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if len(eligible) == 1:
        if season is not None and episode is not None:
            m_season, m_episode = _extract_season_episode(eligible[0])
            if m_season is not None and m_episode is not None and (m_season != season or m_episode != episode):
                raise ValueError(f"zoomlk archive does not contain S{season:02d}E{episode:02d}")
        return eligible[0] if len(members) > 1 else None
    if season is None or episode is None:
        return None
    matches = [name for name in eligible if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        all_tagged = all(_extract_season_episode(name)[1] is not None for name in eligible)
        if all_tagged:
            raise ValueError(f"zoomlk archive does not contain S{season:02d}E{episode:02d}")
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
        raise ValueError("zoomlk returned invalid JSON") from exc
    return parsed if isinstance(parsed, list) else []


def _normalize_imdb(value):
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text.isdigit():
        return f"tt{text}"
    match = _IMDB_RE.search(text)
    return match.group(0).lower() if match else None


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
