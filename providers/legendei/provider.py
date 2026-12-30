"""Legendei provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "legendei"
BASE_URL = "https://legendei.net"
API_POSTS_URL = f"{BASE_URL}/wp-json/wp/v2/posts"
HTTP_TIMEOUT_SECONDS = 20
MAX_API_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ALLOWED_HOSTS = frozenset({"legendei.net", "www.legendei.net"})
# Exclude non-PT-BR categories (8112: Aplicativos, 8261: PT-PT, 25526: English, 25527: Espanol).
_EXCLUDED_CATEGORY_IDS = frozenset({8112, 8261, 25526, 25527})
_MOVIE_CATEGORY_ID = 3
_SERIES_CATEGORY_ID = 4
_PACK_CATEGORY_ID = 8081
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
ARCHIVE_EXTENSIONS = (".zip", ".rar", ".7z")
_MAX_SEARCH_RESULTS = 20

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_HREF_RE = re.compile(r"""(?<![a-z0-9_-])href=(?:"([^"]*)"|'([^']*)')""", re.I)
_IMDB_RE = re.compile(r"\btt\d{6,9}\b", re.I)
_YEAR_RE = re.compile(r"(?:^|[^0-9])(19\d{2}|20\d{2})(?:[^0-9]|$)")
_CONTENT_HEADER_RE = re.compile(
    r"Legenda[ \t]+d[oa][ \t]+(?:filme|s[ée]rie)[ \t]+([^\r\n(]{1,160})\((\d{4})\)",
    re.I,
)
_SE_RE = re.compile(r"(?<![a-z0-9])s0{0,2}(\d{1,2})[\s._-]{0,3}e0{0,2}(\d{1,3})(?!\d)", re.I)
_NX_RE = re.compile(r"(?<!\d)(\d{1,2})x0{0,2}(\d{1,3})(?!\d)", re.I)
_SEASON_PACK_RE = re.compile(
    r"(?:(?<![a-z0-9])s0{0,2}(\d{1,2})(?![a-z0-9])|(?<!\d)(\d{1,2})(?:[ªa][ \t]{0,3}|[ \t]{1,3})temporada\b)",
    re.I,
)
_FORCED_RE = re.compile(r"(?:^|\.)forced(?:\.|$)")
_HI_RE = re.compile(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)")
_QUERY_DOWNLOAD_RE = re.compile(r"(?:\?|&)download=\d+", re.I)
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def _verify_legendei_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        raise ValueError("legendei URL contains disallowed characters")
    split = urllib.parse.urlsplit(raw)
    if split.scheme.lower() != "https" or "@" in split.netloc:
        raise ValueError("legendei URL must target https://legendei.net")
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
        raise ValueError("legendei URL must target https://legendei.net")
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
        categories = {
            cat_id
            for cat_id in (post.get("categories") or [])
            if isinstance(cat_id, int) and not isinstance(cat_id, bool)
        }
        if categories & _EXCLUDED_CATEGORY_IDS:
            continue
        raw_link = str(post.get("link") or "").strip()
        try:
            page_url = _verify_legendei_url(raw_link)
        except ValueError:
            continue
        title_obj = post.get("title")
        raw_title = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
        title = _strip_tags(raw_title)
        if not title:
            continue
        content_obj = post.get("content")
        raw_content = content_obj.get("rendered", "") if isinstance(content_obj, dict) else str(content_obj or "")
        download_url = _extract_download_url(raw_content, page_url)
        if not download_url:
            continue
        content_text = _strip_tags(raw_content)
        original_title, content_year = _extract_content_header(content_text)
        imdb_match = _IMDB_RE.search(raw_content)
        imdb_id = imdb_match.group(0).lower() if imdb_match else None
        season, episode = _extract_season_episode(title)
        if season is None:
            season, episode = _extract_season_episode(str(post.get("slug") or ""))
        year = content_year or _extract_year(title)
        rows.append(
            {
                "post_id": post_id,
                "title": title,
                "original_title": original_title,
                "slug": str(post.get("slug") or ""),
                "page_url": page_url,
                "download_url": download_url,
                "year": year,
                "season": season,
                "episode": episode,
                "imdb_id": imdb_id,
                "categories": sorted(categories),
                "is_pack": _PACK_CATEGORY_ID in categories or (season is not None and episode is None),
            }
        )
    return rows


def _extract_download_url(content_html, page_url):
    fallback = None
    for match in _HREF_RE.finditer(content_html or ""):
        href = html.unescape(match.group(1) if match.group(1) is not None else match.group(2)).strip()
        if not href:
            continue
        joined = urllib.parse.urljoin(page_url, href)
        try:
            safe_url = _verify_legendei_url(joined)
        except ValueError:
            continue
        if _QUERY_DOWNLOAD_RE.search(safe_url):
            return safe_url
        path_lower = urllib.parse.urlsplit(safe_url).path.lower()
        if path_lower.endswith(ARCHIVE_EXTENSIONS) or path_lower.endswith(SUBTITLE_EXTENSIONS):
            if fallback is None:
                fallback = safe_url
    return fallback


def _extract_content_header(content_text):
    match = _CONTENT_HEADER_RE.search(content_text or "")
    if not match:
        return None, None
    title = match.group(1).strip(" -:\u2013")
    year = _safe_int(match.group(2))
    return (title or None), year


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
        if not isinstance(language, dict):
            continue
        alpha3 = str(language.get("alpha3") or "").strip()
        country = str(language.get("country_alpha2") or "").strip().upper()
        if not country and "-" in alpha3:
            base, suffix = alpha3.split("-", 1)
            alpha3 = base
            country = suffix.upper()
        if alpha3.lower() != "por" or country != "BR":
            continue
        variant = {
            "alpha3": "por",
            "alpha2": "pt",
            "country_alpha2": "BR",
            "hi": bool(language.get("hi")),
            "forced": bool(language.get("forced")),
        }
        key = (variant["hi"], variant["forced"])
        if key not in seen:
            seen.add(key)
            variants.append(variant)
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
    categories = set(row.get("categories") or [])
    candidate_titles = [t for t in (row.get("original_title"), row.get("title")) if t]
    wanted_titles = _video_titles(video, media_type)
    if not any(_title_matches(wanted, cand) for wanted in wanted_titles for cand in candidate_titles):
        return False

    video_imdb = _normalize_imdb(
        video.get("series_imdb_id") if media_type == "episode" else video.get("imdb_id")
    )
    row_imdb = _normalize_imdb(row.get("imdb_id"))
    if video_imdb and row_imdb and video_imdb != row_imdb:
        return False

    if media_type == "movie":
        if row.get("season") is not None or row.get("episode") is not None:
            return False
        if _SERIES_CATEGORY_ID in categories and _MOVIE_CATEGORY_ID not in categories:
            return False
        video_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if video_year is not None and row_year is not None and video_year != row_year:
            return False
        return True

    # Episode matching
    if _MOVIE_CATEGORY_ID in categories and _SERIES_CATEGORY_ID not in categories and _PACK_CATEGORY_ID not in categories:
        return False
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
    candidate_titles = [t for t in (row.get("original_title"), row.get("title")) if t]
    wanted_titles = _video_titles(video, media_type)
    title_ok = any(_title_matches(wanted, cand) for wanted in wanted_titles for cand in candidate_titles)
    if media_type == "episode":
        if title_ok:
            matches.append("series")
        video_imdb = _normalize_imdb(video.get("series_imdb_id"))
        row_imdb = _normalize_imdb(row.get("imdb_id"))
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
        row_imdb = _normalize_imdb(row.get("imdb_id"))
        if video_imdb and row_imdb and video_imdb == row_imdb:
            matches.append("imdb_id")
        video_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if video_year is not None and row_year is not None and video_year == row_year:
            matches.append("year")

    release_tokens = set(_normalize_release(row.get("title")).split("."))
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
        "imdb_id": 18,
        "series_imdb_id": 18,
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


class LegendeiProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                try:
                    target = _verify_legendei_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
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
        safe_url = _verify_legendei_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.7,en;q=0.6",
        }
        if referer:
            headers["Referer"] = _verify_legendei_url(referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("legendei response exceeded size limit")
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
        seen_posts = set()
        seen_candidates = set()

        for query in queries:
            _sleep(config)
            params = urllib.parse.urlencode(
                {
                    "search": query,
                    "per_page": 15,
                    "_fields": "id,slug,link,title,content,categories",
                }
            )
            url = f"{API_POSTS_URL}?{params}"
            raw = self._http_get(url, referer=BASE_URL + "/", max_bytes=MAX_API_BYTES)
            if _is_challenge_html(raw):
                raise RuntimeError("legendei search blocked by bot challenge")
            posts = _parse_json_list(raw)
            for row in parse_search_posts(posts):
                if row["post_id"] in seen_posts:
                    continue
                if not _row_matches_video(row, video, media_type):
                    continue
                seen_posts.add(row["post_id"])
                for variant in variants:
                    if not _variant_matches_entry(variant, row["title"]):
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
        release_info = row["title"]
        filename = _release_filename(row)
        variant_key = f"por-BR:{int(variant['hi'])}:{int(variant['forced'])}"
        digest = hashlib.sha1(f"{row['post_id']}:{row['download_url']}:{variant_key}".encode("utf-8")).hexdigest()[:16]
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "post_id": row["post_id"],
            "download_url": row["download_url"],
            "page_url": row["page_url"],
            "filename": filename,
            "title": row.get("original_title") or row["title"],
            "year": row.get("year"),
            "season": season,
            "episode": episode,
            "language": "por",
            "country_alpha2": "BR",
            "forced": bool(variant["forced"]),
            "hi": bool(variant["hi"]),
            "release_info": release_info,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"legendei-{digest}",
            "language": {
                "alpha3": "por",
                "alpha2": "pt",
                "country_alpha2": "BR",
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
                "source": "legendei.net",
                "title": row.get("original_title") or row["title"],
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
            raise ValueError("legendei download requires download_url")
        safe_url = _verify_legendei_url(download_url)
        referer = payload.get("page_url") or (BASE_URL + "/")
        body = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _release_filename(row):
    url_path = urllib.parse.urlsplit(row.get("download_url") or "").path
    direct_ext = _subtitle_extension(url_path)
    slug = (row.get("slug") or "").strip("/")
    ext = direct_ext or "zip"
    if slug:
        return f"{slug}.{ext}"
    return f"legendei-{row.get('post_id') or 'sub'}.{ext}"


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
        raise ValueError(f"legendei empty download for {payload.get('download_url')}")
    if _is_challenge_html(body):
        raise ValueError(f"legendei returned a bot challenge for {payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"legendei returned an HTML page for {payload.get('download_url')}")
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
        raise ValueError("legendei archive contains no subtitle matching requested forced variant")
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if len(eligible) == 1:
        if season is not None and episode is not None:
            m_season, m_episode = _extract_season_episode(eligible[0])
            if m_season is not None and m_episode is not None and (m_season != season or m_episode != episode):
                raise ValueError(f"legendei archive does not contain S{season:02d}E{episode:02d}")
        return eligible[0] if len(members) > 1 else None
    if season is None or episode is None:
        return None
    matches = [name for name in eligible if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        all_tagged = all(_extract_season_episode(name)[1] is not None for name in eligible)
        if all_tagged:
            raise ValueError(f"legendei archive does not contain S{season:02d}E{episode:02d}")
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
        raise ValueError("legendei returned invalid JSON") from exc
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
