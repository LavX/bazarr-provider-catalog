"""BanglaSubtitle provider for the Bazarr+ Provider Hub catalog."""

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

PROVIDER_ID = "banglasubtitle"
BASE_URL = "https://banglasubtitle.com"
API_MOVIES_URL = f"{BASE_URL}/wp-json/wp/v2/movies"
API_TVSHOWS_URL = f"{BASE_URL}/wp-json/wp/v2/tvshows"
API_WPDMPRO_URL = f"{BASE_URL}/wp-json/wp/v2/wpdmpro"
HTTP_TIMEOUT_SECONDS = 20
MAX_API_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ALLOWED_HOSTS = frozenset({"banglasubtitle.com", "www.banglasubtitle.com"})
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
_MAX_SEARCH_RESULTS = 20

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_IMDB_RE = re.compile(r"\btt\d{6,9}\b", re.I)
_YEAR_RE = re.compile(r"(?:^|[^0-9])(19\d{2}|20\d{2})(?:[^0-9]|$)")
_URL_ATTR_RE = re.compile(r"""(?<![a-z0-9_-])(?:data-downloadurl|href)=(?:"([^"]*)"|'([^']*)')""", re.I)
_HREF_RE = re.compile(r"""(?<![a-z0-9_-])href=(?:"([^"]*)"|'([^']*)')""", re.I)
_WPDMDL_PARAM_RE = re.compile(r"(?:\?|&)wpdmdl=\d+", re.I)
_SE_RE = re.compile(r"(?<![a-z0-9])s0{0,2}(\d{1,2})[\s._:-]{0,3}e0{0,2}(\d{1,3})(?!\d)", re.I)
_NX_RE = re.compile(r"(?<!\d)(\d{1,2})x0{0,2}(\d{1,3})(?!\d)", re.I)
_SEASON_ALL_RE = re.compile(
    r"(?:(?<![a-z0-9])s0{0,2}(\d{1,2})[\s._-]{0,3}(?:e[\s._-]{0,3}all|all|complete)\b"
    r"|(?<![a-z0-9])s0{0,2}(\d{1,2})(?![a-z0-9])"
    r"|\bseason[\s._-]{0,3}0{0,2}(\d{1,2})\b)",
    re.I,
)
_BANGLA_SUFFIX_RE = re.compile(r"\bbangla[ \t]+subtitles?\b.*$", re.I)
_FORCED_RE = re.compile(r"(?:^|\.)forced(?:\.|$)")
_HI_RE = re.compile(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)")
_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


def _verify_banglasubtitle_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        raise ValueError("banglasubtitle URL contains disallowed characters")
    split = urllib.parse.urlsplit(raw)
    if split.scheme.lower() != "https" or "@" in split.netloc:
        raise ValueError("banglasubtitle URL must target https://banglasubtitle.com")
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
        raise ValueError("banglasubtitle URL must target https://banglasubtitle.com")
    return raw


def _canonical_wpdmdl_url(raw_url, base_url=BASE_URL + "/"):
    unescaped = html.unescape(str(raw_url or "").strip())
    joined = urllib.parse.urljoin(base_url, unescaped)
    safe = _verify_banglasubtitle_url(joined)
    split = urllib.parse.urlsplit(safe)
    params = urllib.parse.parse_qs(split.query, keep_blank_values=False)
    wpdmdl_values = params.get("wpdmdl") or []
    wpdmdl_id = _safe_int(wpdmdl_values[0]) if wpdmdl_values else None
    if wpdmdl_id is None:
        return None, None
    clean_query = urllib.parse.urlencode({"wpdmdl": wpdmdl_id})
    canonical = urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, clean_query, ""))
    return _verify_banglasubtitle_url(canonical), wpdmdl_id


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


def parse_media_posts(posts, media_type):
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
            page_url = _verify_banglasubtitle_url(raw_link)
        except ValueError:
            continue
        title_obj = post.get("title")
        raw_title = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
        full_title = _strip_tags(raw_title)
        if not full_title:
            continue
        clean_title = _clean_title(full_title)
        post_year = _extract_year(clean_title)
        content_obj = post.get("content")
        raw_content = content_obj.get("rendered", "") if isinstance(content_obj, dict) else str(content_obj or "")
        imdb_match = _IMDB_RE.search(raw_content)
        imdb_id = imdb_match.group(0).lower() if imdb_match else None

        packages = _extract_wpdm_packages(raw_content, page_url, clean_title)
        for pkg in packages:
            pkg_title = pkg["package_title"] or clean_title
            season, episode = _extract_season_episode(pkg_title)
            if season is None:
                season, episode = _extract_season_episode(pkg["download_url"])
            year = _extract_year(pkg_title) or post_year
            rows.append(
                {
                    "post_id": post_id,
                    "wpdmdl_id": pkg["wpdmdl_id"],
                    "title": clean_title,
                    "package_title": pkg_title,
                    "page_url": pkg["package_page_url"] or page_url,
                    "download_url": pkg["download_url"],
                    "year": year,
                    "season": season,
                    "episode": episode,
                    "imdb_id": imdb_id,
                    "source_type": media_type,
                }
            )
    return rows


def parse_wpdmpro_posts(posts):
    if not isinstance(posts, list):
        return []
    rows = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        pkg_id = _safe_int(post.get("id"))
        if pkg_id is None:
            continue
        raw_link = str(post.get("link") or "").strip()
        try:
            page_url = _verify_banglasubtitle_url(raw_link)
        except ValueError:
            continue
        title_obj = post.get("title")
        raw_title = title_obj.get("rendered", "") if isinstance(title_obj, dict) else str(title_obj or "")
        pkg_title = _strip_tags(raw_title)
        if not pkg_title:
            continue
        clean_title = _clean_title(pkg_title)
        split = urllib.parse.urlsplit(page_url)
        download_url = _verify_banglasubtitle_url(
            urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, f"wpdmdl={pkg_id}", ""))
        )
        season, episode = _extract_season_episode(pkg_title)
        if season is None:
            season, episode = _extract_season_episode(str(post.get("slug") or ""))
        year = _extract_year(pkg_title)
        content_obj = post.get("content")
        raw_content = content_obj.get("rendered", "") if isinstance(content_obj, dict) else str(content_obj or "")
        imdb_match = _IMDB_RE.search(raw_content)
        imdb_id = imdb_match.group(0).lower() if imdb_match else None
        rows.append(
            {
                "post_id": pkg_id,
                "wpdmdl_id": pkg_id,
                "title": clean_title,
                "package_title": pkg_title,
                "page_url": page_url,
                "download_url": download_url,
                "year": year,
                "season": season,
                "episode": episode,
                "imdb_id": imdb_id,
                "source_type": "wpdmpro",
            }
        )
    return rows


def _iter_wpdm_attr_urls(html_text):
    for match in _URL_ATTR_RE.finditer(html_text or ""):
        raw = match.group(1) if match.group(1) is not None else match.group(2)
        if _WPDMDL_PARAM_RE.search(raw):
            yield raw


def _extract_package_title_inner(chunk):
    lower = chunk.lower()
    pos = 0
    while True:
        start = lower.find("<h3", pos)
        if start == -1:
            return None
        after = start + 3
        if after < len(chunk) and lower[after] not in (" ", "\t", "\r", "\n", ">"):
            pos = after
            continue
        open_end = lower.find(">", after)
        if open_end == -1:
            return None
        if "package-title" in lower[after:open_end]:
            close = lower.find("</h3>", open_end + 1)
            if close == -1:
                return None
            return chunk[open_end + 1 : close]
        pos = open_end + 1


def _extract_wpdm_packages(content_html, page_url, fallback_title):
    packages = []
    seen = set()
    marker = "link-template-default"
    text = content_html or ""
    pos = 0
    while True:
        start = text.find(marker, pos)
        if start == -1:
            break
        next_start = text.find(marker, start + len(marker))
        chunk = text[start:next_start] if next_start != -1 else text[start : start + 4000]
        pos = next_start if next_start != -1 else len(text)
        raw_dl_url = next(_iter_wpdm_attr_urls(chunk), None)
        if not raw_dl_url:
            continue
        try:
            canonical_url, wpdmdl_id = _canonical_wpdmdl_url(raw_dl_url, page_url)
        except ValueError:
            continue
        if not canonical_url or canonical_url in seen:
            continue
        seen.add(canonical_url)
        pkg_title = fallback_title
        pkg_page_url = None
        inner = _extract_package_title_inner(chunk)
        if inner is not None:
            extracted = _strip_tags(inner)
            if extracted:
                pkg_title = extracted
            href_match = _HREF_RE.search(inner)
            if href_match:
                raw_href = href_match.group(1) if href_match.group(1) is not None else href_match.group(2)
                try:
                    pkg_page_url = _verify_banglasubtitle_url(
                        urllib.parse.urljoin(page_url, html.unescape(raw_href).strip())
                    )
                except ValueError:
                    pkg_page_url = None
        packages.append(
            {
                "wpdmdl_id": wpdmdl_id,
                "download_url": canonical_url,
                "package_title": pkg_title,
                "package_page_url": pkg_page_url,
            }
        )

    if packages:
        return packages

    # Fallback: pick up any bare wpdmdl links in content if template class changed.
    for raw_dl_url in _iter_wpdm_attr_urls(text):
        try:
            canonical_url, wpdmdl_id = _canonical_wpdmdl_url(raw_dl_url, page_url)
        except ValueError:
            continue
        if not canonical_url or canonical_url in seen:
            continue
        seen.add(canonical_url)
        packages.append(
            {
                "wpdmdl_id": wpdmdl_id,
                "download_url": canonical_url,
                "package_title": fallback_title,
                "package_page_url": None,
            }
        )
    return packages


def _clean_title(text):
    cleaned = _BANGLA_SUFFIX_RE.sub("", str(text or ""))
    # Strip trailing Bengali text separated by dash or en-dash
    cleaned = re.sub(r"[\u0980-\u09ff]+", " ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip(" -:\u2013\u2014|")


def _extract_season_episode(text):
    value = str(text or "")
    match = _SE_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _NX_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2))
    pack = _SEASON_ALL_RE.search(value)
    if pack:
        season_str = pack.group(1) or pack.group(2) or pack.group(3)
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
            if alpha3 != "ben" and alpha2 != "bn":
                continue
            hi = bool(language.get("hi"))
            forced = bool(language.get("forced"))
        else:
            code = str(language or "").strip().lower()
            if code not in ("ben", "bn"):
                continue
            hi = False
            forced = False
        key = (hi, forced)
        if key not in seen:
            seen.add(key)
            variants.append({"alpha3": "ben", "alpha2": "bn", "hi": hi, "forced": forced})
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
    candidate_titles = [t for t in (row.get("title"), row.get("package_title")) if t]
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
    candidate_titles = [t for t in (row.get("title"), row.get("package_title")) if t]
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

    release_tokens = set(_normalize_release(row.get("package_title") or row.get("title")).split("."))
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


class BanglaSubtitleProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                try:
                    target = _verify_banglasubtitle_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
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
        safe_url = _verify_banglasubtitle_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/html, */*;q=0.8",
            "Accept-Language": "bn-BD,bn;q=0.9,en-US;q=0.7,en;q=0.6",
        }
        if referer:
            headers["Referer"] = _verify_banglasubtitle_url(referer)
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("banglasubtitle response exceeded size limit")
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
        primary_endpoint = API_TVSHOWS_URL if media_type == "episode" else API_MOVIES_URL

        for query in queries:
            _sleep(config)
            params = urllib.parse.urlencode(
                {
                    "search": query,
                    "per_page": 10,
                    "_fields": "id,slug,link,title,content",
                }
            )
            raw = self._http_get(f"{primary_endpoint}?{params}", referer=BASE_URL + "/", max_bytes=MAX_API_BYTES)
            if _is_challenge_html(raw):
                raise RuntimeError("banglasubtitle search blocked by bot challenge")
            rows = parse_media_posts(_parse_json_list(raw), media_type)
            self._collect_results(video, rows, media_type, variants, results, seen_candidates)
            if results:
                break

        # Fallback to wpdmpro endpoint when primary custom post type returned no matches.
        if not results:
            wpdm_query = queries[0]
            if media_type == "episode":
                season = _safe_int(video.get("season"))
                if season is not None:
                    wpdm_query = f"{queries[0]} S{season:02d}"
            _sleep(config)
            params = urllib.parse.urlencode(
                {
                    "search": wpdm_query,
                    "per_page": 10,
                    "_fields": "id,slug,link,title,content",
                }
            )
            raw = self._http_get(f"{API_WPDMPRO_URL}?{params}", referer=BASE_URL + "/", max_bytes=MAX_API_BYTES)
            if _is_challenge_html(raw):
                raise RuntimeError("banglasubtitle wpdmpro search blocked by bot challenge")
            rows = parse_wpdmpro_posts(_parse_json_list(raw))
            self._collect_results(video, rows, media_type, variants, results, seen_candidates)

        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _collect_results(self, video, rows, media_type, variants, results, seen_candidates):
        for row in rows:
            if not _row_matches_video(row, video, media_type):
                continue
            release_text = row.get("package_title") or row["title"]
            for variant in variants:
                if not _variant_matches_entry(variant, release_text):
                    continue
                cand_key = (row["download_url"], variant["hi"], variant["forced"])
                if cand_key in seen_candidates:
                    continue
                seen_candidates.add(cand_key)
                results.append(self._result(video, row, media_type, variant))
                if len(results) >= _MAX_SEARCH_RESULTS:
                    return

    def _result(self, video, row, media_type, variant):
        matches = derive_matches(video, row, media_type)
        score = _score_matches(matches)
        season = _safe_int(video.get("season")) if media_type == "episode" else None
        episode = _safe_int(video.get("episode")) if media_type == "episode" else None
        release_info = row.get("package_title") or row["title"]
        filename = _release_filename(row)
        variant_key = f"ben:{int(variant['hi'])}:{int(variant['forced'])}"
        digest = hashlib.sha1(f"{row['wpdmdl_id']}:{row['download_url']}:{variant_key}".encode("utf-8")).hexdigest()[:16]
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "post_id": row["post_id"],
            "wpdmdl_id": row["wpdmdl_id"],
            "download_url": row["download_url"],
            "page_url": row["page_url"],
            "filename": filename,
            "title": row["title"],
            "year": row.get("year"),
            "imdb_id": row.get("imdb_id"),
            "season": season,
            "episode": episode,
            "language": "ben",
            "forced": bool(variant["forced"]),
            "hi": bool(variant["hi"]),
            "release_info": release_info,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"banglasubtitle-{digest}",
            "language": {
                "alpha3": "ben",
                "alpha2": "bn",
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
                "source": "banglasubtitle.com",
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
            raise ValueError("banglasubtitle download requires download_url")
        safe_url = _verify_banglasubtitle_url(download_url)
        referer = payload.get("page_url") or (BASE_URL + "/")
        body = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        # If WPDM returned the package page with a fresh refresh= token, follow it once.
        if _is_html_body(body) and not _is_challenge_html(body):
            refreshed = _extract_refreshed_wpdmdl_url(body, safe_url, payload.get("wpdmdl_id"))
            if refreshed and refreshed != safe_url:
                body = self._http_get(refreshed, referer=safe_url, max_bytes=MAX_ARCHIVE_BYTES)
        return _download_payload(body, payload)


def _extract_refreshed_wpdmdl_url(body, base_url, expected_id):
    text = (body or b"").decode("utf-8", errors="replace")
    wanted_id = _safe_int(expected_id)
    for raw_url in _iter_wpdm_attr_urls(text):
        raw_href = html.unescape(raw_url).strip()
        if "refresh=" not in raw_href:
            continue
        joined = urllib.parse.urljoin(base_url, raw_href)
        try:
            safe = _verify_banglasubtitle_url(joined)
        except ValueError:
            continue
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(safe).query)
        found_id = _safe_int((params.get("wpdmdl") or [None])[0])
        if wanted_id is None or found_id == wanted_id:
            return safe
    return None


def _release_filename(row):
    url_path = urllib.parse.urlsplit(row.get("download_url") or "").path
    direct_ext = _subtitle_extension(url_path)
    slug = _normalize_release(row.get("package_title") or row.get("title") or "banglasubtitle")
    suffix = row.get("wpdmdl_id") or row.get("post_id") or "sub"
    return f"{slug or 'banglasubtitle'}.{suffix}.{direct_ext or 'zip'}"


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
        raise ValueError(f"banglasubtitle empty download for {payload.get('download_url')}")
    if _is_challenge_html(body):
        raise ValueError(f"banglasubtitle returned a bot challenge for {payload.get('download_url')}")
    if _is_html_body(body):
        raise ValueError(f"banglasubtitle returned an HTML page for {payload.get('download_url')}")
    if _is_archive_body(body):
        body = _unwrap_nested_zip(body, payload)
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


def _unwrap_nested_zip(body, payload):
    # BanglaSubtitle season packs (e.g. "S01 E All") often package per-episode .zip files
    # inside an outer .zip. When an outer ZIP contains no direct subtitle files and holds
    # nested archive entries, safely unwrap the matching inner archive (bounded against zip
    # bombs) so the host receives a single-layer archive containing actual subtitle files.
    if _is_rar_archive(body) or _is_7z_archive(body) or not zipfile.is_zipfile(io.BytesIO(body or b"")):
        return body
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        infos = [
            info
            for info in archive.infolist()
            if not info.is_dir() and not os.path.basename(info.filename).startswith(".")
        ]
        direct_subs = [info for info in infos if _is_subtitle_file(info.filename)]
        if direct_subs:
            return body
        nested = [info for info in infos if info.filename.lower().endswith((".zip", ".rar", ".7z"))]
        if not nested:
            return body
        season = _safe_int((payload or {}).get("season"))
        episode = _safe_int((payload or {}).get("episode"))
        chosen = None
        if season is not None and episode is not None:
            matches = [info for info in nested if _member_has_episode(info.filename, season, episode)]
            if len(matches) == 1:
                chosen = matches[0]
            elif not matches:
                raise ValueError(f"banglasubtitle season pack does not contain S{season:02d}E{episode:02d}")
            else:
                chosen = matches[0]
        elif len(nested) == 1:
            chosen = nested[0]
        if chosen is None:
            return body
        if chosen.file_size > MAX_ARCHIVE_BYTES:
            raise ValueError("banglasubtitle nested archive exceeded size limit")
        with archive.open(chosen, "r") as stream:
            inner = stream.read(MAX_ARCHIVE_BYTES + 1)
        if len(inner) > MAX_ARCHIVE_BYTES:
            raise ValueError("banglasubtitle nested archive exceeded size limit")
        if not _is_archive_body(inner):
            raise ValueError("banglasubtitle nested entry is not a valid archive")
        return inner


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
        raise ValueError("banglasubtitle archive contains no subtitle matching requested forced variant")
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    if len(eligible) == 1:
        if season is not None and episode is not None:
            m_season, m_episode = _extract_season_episode(eligible[0])
            if m_season is not None and m_episode is not None and (m_season != season or m_episode != episode):
                raise ValueError(f"banglasubtitle archive does not contain S{season:02d}E{episode:02d}")
        return eligible[0] if len(members) > 1 else None
    if season is None or episode is None:
        return None
    matches = [name for name in eligible if _member_has_episode(name, season, episode)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        all_tagged = all(_extract_season_episode(name)[1] is not None for name in eligible)
        if all_tagged:
            raise ValueError(f"banglasubtitle archive does not contain S{season:02d}E{episode:02d}")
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
        raise ValueError("banglasubtitle returned invalid JSON") from exc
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
