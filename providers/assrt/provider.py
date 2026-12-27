"""Assrt provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import io
import json
import math
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROVIDER_ID = "assrt"
BASE_URL = "https://api.assrt.net/v1"
HTTP_TIMEOUT_SECONDS = 15
ARCHIVE_TIMEOUT_SECONDS = 30
USER_AGENT = "BazarrProviderHub/1.0"
MEANINGLESS_VIDEO_NAMES = {"\u4e0d\u77e5\u9053"}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
_TITLE_CACHE_TTL = 3600
_MAX_ARCHIVE_CACHE_ENTRIES = 4
_MAX_ARCHIVE_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_MAX_SELECTED_FILE_CACHE_ENTRIES = 64
_ASSRT_SEARCH_UNAVAILABLE_STATUS = 30002

# The Assrt quota is per account, while searches for series and movies can run
# in parallel threads with separate provider instances. Pace every request
# through one process-wide clock so concurrent instances stay under quota.
_request_lock = threading.Lock()
_last_request = [None]
_CN_DIGITS = {char: str(index) for index, char in enumerate("\u3007\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d", 0)}

LANGUAGE_CODES = {
    "eng": {
        "alpha3": "eng",
        "alpha2": "en",
        "assrt": "eng",
        "aliases": {"eng", "english"},
    },
    "zho-CN": {
        "alpha3": "zho",
        "alpha2": "zh",
        "country": "CN",
        "assrt": "chs",
        "aliases": {"chs", "chn"},
    },
    "zho-TW": {
        "alpha3": "zho",
        "alpha2": "zh",
        "country": "TW",
        "assrt": "cht",
        "aliases": {"cht", "twn"},
    },
}
ASSRT_TO_LANGUAGE = {}
for _key, _meta in LANGUAGE_CODES.items():
    for _alias in _meta["aliases"]:
        ASSRT_TO_LANGUAGE[_alias] = _meta

_LANGLIST_RE = re.compile(r"^lang(?P<code>\w+)$")
# Further episodes after the first one of a tag: chained ("E01E02", "E01.E02",
# "E01+E02", "E01,E02") or a range ("E01-E03", "E01-03"). A tilde marks a range
# too: NFKD folds the full-width one into "~", and the Japanese wave dash is
# listed as itself. So do an en or em dash, and the "至" and "到" ("to") of
# Chinese names ("S01E01至E05"). A range can also repeat its season at the far
# end ("S01E01-S01E03"), when it is the same season. Only a range mark right
# after the tag may lead a bare number, so "S01E05 - 10 Things" stays one
# episode. The tag's closing guard keeps "-720p" and "-1080p" from reading as
# the end of a range, and a bit depth ("-10-bit") is ruled out by name.
# Each continuation matches one way only: a "0*" before the digits would let
# "E001E001..." split many ways, and a long crafted name would then backtrack
# for minutes.
_RANGE_MARKS = frozenset("-~\N{WAVE DASH}\N{EN DASH}\N{EM DASH}至到")
_RANGE_MARK = "".join(re.escape(mark) for mark in sorted(_RANGE_MARKS))


def _more_episodes(repeat_season):
    continuations = [
        r"[\s._&+,]*e\d{1,3}",
        r"\s*[" + _RANGE_MARK + r"]\s*e\d{1,3}",
        r"[" + _RANGE_MARK + r"]\d{1,3}(?![\s._-]*bit)",
    ]
    if repeat_season:
        continuations.append(r"\s*[" + _RANGE_MARK + r"]\s*s0*(?P=season)[\s._-]*e\d{1,3}")
    return r"(?P<more>(?:" + "|".join(continuations) + r")*)"


_MORE_EPISODE_RE = re.compile(
    r"(?P<separator>[\s._&+," + _RANGE_MARK + r"]*)(?:s\d+[\s._-]*)?e?0*(?P<episode>\d{1,3})", re.I
)
# An Assrt name can run a Chinese title straight into the tag ("剧集S01E02中英").
# \b finds no boundary there, so the guards check for an ASCII letter or digit.
# The season and episode can also sit apart ("S01.E02", "S01 - E02").
_SXXEYY_RE = re.compile(
    r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]*e0*(?P<episode>\d{1,3})" + _more_episodes(True) + r"(?![a-z0-9])",
    re.I,
)
_EPISODE_RE = re.compile(
    r"(?<![a-z0-9])(?:episode|ep|e)[\W_]*0*(?P<episode>\d{1,3})" + _more_episodes(False) + r"(?![a-z0-9])",
    re.I,
)
# A season on its own ("S01", "S01.E02", "Season 1"). A contiguous tag gives its
# season only once it parses, so "S01E01v2" names no season at all.
_SEASON_RE = re.compile(
    r"(?<![a-z0-9])s0*(?P<season>\d{1,2})(?![a-z0-9])"
    r"|(?<![a-z0-9])season[\W_]+0*(?P<season_word>\d{1,2})(?![a-z0-9])",
    re.I,
)
# Any SxxEyy-shaped tag, including one the parser cannot read ("S01E01v2",
# "S01.E01HDTV"). A name carrying one is about an episode, not a season pack.
_EPISODE_TAG_RE = re.compile(r"(?<![a-z0-9])s\d+[\s._-]*e\d", re.I)
_PATH_SEPARATOR_RE = re.compile(r"[/\\]")
# A range wider than this gives only its two ends, so one misread number cannot
# spread a release over a whole season.
MAX_EPISODE_RANGE = 100
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_QUERY_STRIP_RE = re.compile(r"[^\w]+")
_PACK_BRACKETS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|\u3010[^\u3011]*\u3011")
_PACK_MULTI_SEASON_RE = re.compile(r"\d\s*\+\s*\d")
_PACK_SEASON_PATTERNS = (
    re.compile(r"(?i)(?<![a-z])(?:s|season\s*)0*(?P<season>\d{1,2})(?![\da-z])"),
    re.compile(r"(?i)(?<!\d)(?P<season>\d{1,2})(?:st|nd|rd|th)\s*season"),
    re.compile(r"\u7b2c\s*(?P<season>[\d\u3007\u96f6\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d\u5341]{1,3})\s*\u5b63"),
    re.compile(r"[\s!?]0*(?P<season>\d)$"),
)
_LEADING_CJK_RE = re.compile(r"^[\u4e00-\u9fff\u3400-\u4dbf\u3000-\u303f\uff00-\uffef\s]+")
# Anime fansub season-pack members often carry bare episode numbers such as
# "[03]", "[03v2]", " - 03 ", or "第03话" without an SxxEyy prefix.
_ANIME_BRACKET_EPISODE_RE = re.compile(
    r"[\[\(\u3010]\s*0*(?P<episode>[1-9]\d{0,2}|0)(?:v\d)?(?:\s*(?:end|fin|\u8bdd|\u8a71|\u96c6))?\s*[\]\)\u3011]",
    re.I,
)
_ANIME_CN_EPISODE_RE = re.compile(r"\u7b2c\s*0*(?P<episode>[1-9]\d{0,2}|0)\s*[\u8bdd\u8a71\u96c6]")
_ANIME_DASH_EPISODE_RE = re.compile(
    r"(?:^|\s)-\s+0*(?P<episode>[1-9]\d{0,2}|0)(?:v\d)?(?=$|[\s.\[\(\u3010])",
    re.I,
)
_EXPLICIT_LANG_PATTERNS = {
    "chs": re.compile(r"(?i)(?<![a-z])(?:chs|chn)(?![a-z])|\u7b80\u4f53|\u7c21\u9ad4|\u7b80\u4e2d|\u7b80\u82f1"),
    "cht": re.compile(r"(?i)(?<![a-z])(?:cht|twn)(?![a-z])|\u7e41\u4f53|\u7e41\u9ad4|\u7e41\u4e2d|\u7e41\u82f1"),
    "eng": re.compile(r"(?i)(?<![a-z])(?:eng|english)(?![a-z])|\u82f1\u6587"),
}
_SCRIPT_SHORT_PATTERNS = {
    "chs": re.compile(r"(?i)(?<![a-z])sc(?![a-z])"),
    "cht": re.compile(r"(?i)(?<![a-z])tc(?![a-z])"),
}
_BILINGUAL_CHINESE_RE = re.compile(r"eng|\u82f1|\u53cc\u8bed|\u96d9\u8a9e|&", re.I)
_BILINGUAL_ENGLISH_RE = re.compile(
    r"(?<![a-z])(?:chs|cht|chn|twn)(?![a-z])|\u7b80|\u7c21|\u7e41|\u4e2d|\u53cc\u8bed|\u96d9\u8a9e|&",
    re.I,
)


class _AssrtRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to HTTPS Assrt hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = _assrt_host_parts(newurl)
        if parts is None or parts.scheme != "https":
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class AssrtProvider:
    def __init__(self):
        self._quota_by_token = {}
        self._title_cache = {}
        self._detail_cache = {}
        self._archive_cache = {}
        self._pack_shows = {}
        self._selected_file_by_key = {}

    def search(self, video, languages, config):
        token = _token(config)
        requested = _requested_languages(languages)
        if not requested:
            return []
        video = dict(video or {})
        if video.get("kind") not in {"movie", "episode"}:
            return []
        quota = self._quota(token, config)
        candidate_titles = _candidate_titles(video)
        suffix_keywords = _suffix_keywords(video)
        show_key = (token, tuple(candidate_titles))
        known_pack_show = (
            video.get("kind") == "episode"
            and bool(suffix_keywords)
            and (time.monotonic() - self._pack_shows.get(show_key, -1e9)) < _TITLE_CACHE_TTL
        )

        if known_pack_show:
            pack_subs = self._search_bare_title_packs(token, candidate_titles, quota, config)
            pack_results = self._build_results(video, pack_subs, requested, title_only=True)
            if pack_results:
                self._pack_shows[show_key] = time.monotonic()
                return pack_results
            # Cached bare-title packs did not cover this season/episode, so fall
            # back to episode-specific queries instead of returning empty.
            episode_subs = self._search_episode_queries(token, candidate_titles, suffix_keywords, quota, config)
            return self._build_results(video, episode_subs, requested, title_only=False)

        subs = self._search_episode_queries(token, candidate_titles, suffix_keywords, quota, config)
        title_only = False
        # When "<title> SxxEyy" finds nothing for an episode, fall back to a
        # bare-title search so whole-season packs (common for anime) are found.
        if video.get("kind") == "episode" and suffix_keywords and not subs:
            subs = self._search_bare_title_packs(token, candidate_titles, quota, config)
            if subs:
                title_only = True

        results = self._build_results(video, subs, requested, title_only=title_only)
        if title_only and results:
            self._pack_shows[show_key] = time.monotonic()
        return results

    def _search_episode_queries(self, token, candidate_titles, suffix_keywords, quota, config):
        subs = []
        tried_queries = set()
        for title in candidate_titles:
            raw_query = " ".join([title] + suffix_keywords) if title else " ".join(suffix_keywords)
            query = search_query(raw_query)
            if query in tried_queries:
                continue
            tried_queries.add(query)
            payload = self._search_api(token, query, quota, config)
            subs = _extract_subs(payload)
            if subs:
                break
        return subs

    def _search_bare_title_packs(self, token, candidate_titles, quota, config):
        subs = []
        tried_bare = set()
        for title in candidate_titles:
            query = search_query(title)
            if not query or query in tried_bare:
                continue
            tried_bare.add(query)
            cache_key = (token, query)
            cached = self._title_cache.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < _TITLE_CACHE_TTL:
                payload = cached[1]
            else:
                payload = self._search_api(token, query, quota, config)
                if payload is not None:
                    self._title_cache[cache_key] = (time.monotonic(), payload)
            subs = _extract_subs(payload)
            if subs:
                break
        return subs

    def _build_results(self, video, subs, requested, title_only):
        results = []
        seen = set()
        for item in subs:
            if _subtitle_id(item) is None:
                # A row that carries neither "id" nor "fileid" has nothing to
                # download with, so no candidate is built for it at all.
                continue
            video_name = _video_name(item)
            if not video_name:
                continue
            if title_only and video_name in MEANINGLESS_VIDEO_NAMES:
                continue
            if _names_other_episode(video, video_name):
                continue
            matches = derive_matches(video, video_name, title_only=title_only)
            if title_only and video.get("kind") == "episode" and not _any_episode(video_name):
                if "season" not in matches or "episode" not in matches:
                    continue
            for language_code, language_meta in _languages_from_search_item(item):
                requested_language = _match_requested_language(language_meta, requested)
                if not requested_language:
                    continue
                result = self._result(
                    video,
                    item,
                    video_name,
                    language_code,
                    requested_language,
                    matches=matches,
                    title_only=title_only,
                )
                key = (
                    result["provider_payload"]["subtitle_id"],
                    result["provider_payload"]["language_code"],
                    result["language"]["alpha3"],
                    result["language"].get("country_alpha2"),
                )
                if key in seen:
                    continue
                seen.add(key)
                results.append(result)
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def download(self, provider_payload, language, config):
        del language
        token = _token(config)
        payload = dict(provider_payload or {})
        subtitle_id = payload.get("subtitle_id")
        if not subtitle_id:
            raise ValueError("assrt download requires subtitle_id")
        quota = self._quota(token, config)
        detail = self._get_detail(token, str(subtitle_id), quota, config)
        subs = ((detail or {}).get("sub") or {}).get("subs") or []
        sub = subs[0] if subs else {}
        has_filelist = isinstance(sub.get("filelist"), list) and bool(sub.get("filelist"))
        archive_url = sub.get("url") if has_filelist and sub.get("url") else None

        selected_file = select_download_file(detail, payload)
        download_url = selected_file.get("url") if selected_file else None
        if not download_url:
            raise ValueError(f"assrt detail did not contain a download URL for {subtitle_id}")
        download_url = _https_download_url(download_url)
        wanted_name = selected_file.get("f") if selected_file else None
        if wanted_name:
            self._remember_selected_file(payload, wanted_name)

        # For bare-title season packs, fetch and cache the archive once so
        # multiple episodes do not each pay an extra /onthefly/ request.
        if payload.get("title_only") and archive_url:
            try:
                return self._download_from_archive(
                    archive_url=archive_url,
                    wanted_name=wanted_name,
                    payload=payload,
                    quota=quota,
                    config=config,
                    subtitle_id=subtitle_id,
                )
            except Exception as error:
                if isinstance(error, urllib.error.HTTPError):
                    error.close()

        self._throttle(quota)
        try:
            body = self._http_get_bytes(download_url, config=config)
        except urllib.error.HTTPError as error:
            # Assrt's /onthefly/ per-file endpoint returns HTTP 493 for some
            # archives while the whole archive URL still downloads cleanly.
            if not archive_url:
                raise
            error.close()
            return self._download_from_archive(
                archive_url=archive_url,
                wanted_name=wanted_name,
                payload=payload,
                quota=quota,
                config=config,
                subtitle_id=subtitle_id,
            )
        # A login, quota or expired-file page can come back as HTTP 200.
        if not body or not body.strip():
            raise ValueError(f"assrt returned an empty file for {subtitle_id}")
        if _looks_like_html(body):
            raise ValueError(f"assrt returned an HTML page instead of a subtitle for {subtitle_id}")
        body = _normalize_line_endings(body)
        return _content_payload(body, _subtitle_extension(wanted_name or payload.get("filename")) or "srt")

    def select_archive_member(self, provider_payload, language, members, config):
        del config
        payload = dict(provider_payload or {})
        subtitle_members = [
            name
            for name in (members or [])
            if isinstance(name, str) and not name.endswith("/") and _subtitle_extension(name)
        ]
        if not subtitle_members:
            return {"member": None, "decision": "reject"}
        wanted_name = self._selected_file_by_key.get(_selected_file_key(payload))
        if wanted_name:
            matched = _match_archive_member_name(subtitle_members, wanted_name)
            if matched is not None:
                return {"member": matched, "decision": "pin"}
        if not payload.get("language_code") and isinstance(language, dict):
            meta = _requested_language_meta(language)
            if meta:
                payload["language_code"] = meta["assrt"]
        fake_files = [{"f": name} for name in subtitle_members]
        for episode_files in _episode_file_tiers(fake_files, payload):
            selected = _select_language_file(episode_files, payload)
            if selected:
                return {"member": selected["f"], "decision": "pin"}
        return {"member": None, "decision": "reject"}

    def _search_api(self, token, query, quota, config):
        self._throttle(quota)
        payload = self._http_get_json(
            f"{BASE_URL}/sub/search?{urllib.parse.urlencode({'token': token, 'q': query, 'is_file': 1})}",
            config=config,
        )
        # Assrt returns status 30002 when its search engine rejects a query;
        # treat it as an empty query result instead of throttling the provider.
        if isinstance(payload, dict) and payload.get("status") == _ASSRT_SEARCH_UNAVAILABLE_STATUS:
            return None
        check_api_status(payload)
        return payload

    def _get_detail(self, token, subtitle_id, quota, config):
        cache_key = (token, subtitle_id)
        cached = self._detail_cache.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < _TITLE_CACHE_TTL:
            return cached[1]
        self._throttle(quota)
        detail = self._http_get_json(
            f"{BASE_URL}/sub/detail?{urllib.parse.urlencode({'token': token, 'id': subtitle_id})}",
            config=config,
        )
        check_api_status(detail)
        if ((detail or {}).get("sub") or {}).get("subs"):
            self._detail_cache[cache_key] = (time.monotonic(), detail)
        return detail

    def _download_from_archive(self, archive_url, wanted_name, payload, quota, config, subtitle_id):
        archive_url = _https_download_url(archive_url)
        cached = self._archive_cache.get(archive_url)
        if cached and (time.monotonic() - cached[0]) < _TITLE_CACHE_TTL:
            archive_bytes = cached[1]
        else:
            self._throttle(quota)
            archive_bytes = self._http_get_bytes(archive_url, timeout=ARCHIVE_TIMEOUT_SECONDS, config=config)
            if not archive_bytes or not archive_bytes.strip():
                raise ValueError(f"assrt returned an empty archive for {subtitle_id}")
            if _looks_like_html(archive_bytes):
                raise ValueError(f"assrt returned an HTML page instead of an archive for {subtitle_id}")
            self._archive_cache[archive_url] = (time.monotonic(), archive_bytes)
            while len(self._archive_cache) > _MAX_ARCHIVE_CACHE_ENTRIES:
                oldest = min(self._archive_cache, key=lambda key: self._archive_cache[key][0])
                self._archive_cache.pop(oldest, None)

        stream = io.BytesIO(archive_bytes)
        if zipfile.is_zipfile(stream):
            with zipfile.ZipFile(stream) as archive:
                member_name = _find_zip_member(archive, wanted_name, payload)
                if member_name is None:
                    raise ValueError(f"{wanted_name or subtitle_id} not found in Assrt archive")
                chunks = []
                total = 0
                with archive.open(member_name, "r") as handle:
                    while chunk := handle.read(min(65536, _MAX_ARCHIVE_MEMBER_BYTES - total + 1)):
                        total += len(chunk)
                        if total > _MAX_ARCHIVE_MEMBER_BYTES:
                            raise ValueError(f"assrt archive member exceeds size limit for {subtitle_id}")
                        chunks.append(chunk)
                member_bytes = b"".join(chunks)
            if not member_bytes or not member_bytes.strip():
                raise ValueError(f"assrt archive member is empty for {subtitle_id}")
            if _looks_like_html(member_bytes):
                raise ValueError(f"assrt archive member is HTML for {subtitle_id}")
            member_bytes = _normalize_line_endings(member_bytes)
            ext = _subtitle_extension(wanted_name or member_name or payload.get("filename")) or "srt"
            return _content_payload(member_bytes, ext)

        if _is_rar_archive(archive_bytes) or _is_7z_archive(archive_bytes):
            # RAR and 7z archives cannot be listed with stdlib; hand the raw
            # archive to the host and let select_archive_member pin the entry.
            result = {
                "archive_b64": base64.b64encode(archive_bytes).decode("ascii"),
                "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
                "select_member": True,
            }
            season = _safe_int(payload.get("season"))
            episode = _safe_int(payload.get("episode"))
            if season is not None and season >= 0:
                result["season"] = season
            if episode is not None and episode >= 0:
                result["episode"] = episode
            return result

        raise ValueError(f"assrt archive is neither zip, rar, nor 7z for {subtitle_id}")

    def _remember_selected_file(self, payload, filename):
        key = _selected_file_key(payload)
        self._selected_file_by_key[key] = filename
        while len(self._selected_file_by_key) > _MAX_SELECTED_FILE_CACHE_ENTRIES:
            self._selected_file_by_key.pop(next(iter(self._selected_file_by_key)))

    def _quota(self, token, config):
        if token not in self._quota_by_token:
            payload = self._http_get_json(
                f"{BASE_URL}/user/quota?{urllib.parse.urlencode({'token': token})}",
                config=config,
            )
            check_api_status(payload)
            quota = ((payload.get("user") or {}).get("quota"))
            if not isinstance(quota, int) or quota <= 0:
                raise ValueError(f"Cannot get a positive Assrt quota from provider: {payload}")
            self._quota_by_token[token] = quota
        return self._quota_by_token[token]

    def _http_get_json(self, url, timeout=HTTP_TIMEOUT_SECONDS, config=None):
        body = self._http_get_bytes(url, timeout=timeout, config=config)
        return json.loads(body.decode("utf-8"))

    def _http_get_bytes(self, url, timeout=HTTP_TIMEOUT_SECONDS, config=None):
        del config
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": os.environ.get("SZ_USER_AGENT") or USER_AGENT,
                "Accept": "application/json,*/*",
            },
        )
        opener = urllib.request.build_opener(_AssrtRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError(f"assrt response exceeds {_MAX_RESPONSE_BYTES} bytes")
        return body

    def _sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)

    def _throttle(self, max_request_per_minute):
        throttle(max_request_per_minute, sleep_fn=self._sleep)

    def _result(self, video, item, video_name, language_code, requested_language, matches=None, title_only=False):
        if matches is None:
            matches = derive_matches(video, video_name, title_only=title_only)
        else:
            matches = list(matches)
        score = 95 if "episode" in matches or "title" in matches else 80
        subtitle_id = _subtitle_id(item)
        language_id = requested_language["alpha3"]
        if requested_language.get("country"):
            language_id = f"{language_id}-{requested_language['country']}"
        filename = f"assrt.{_slug(video_name)}.{language_code}.{language_id}.{subtitle_id}.srt"
        language = {
            "alpha3": requested_language["alpha3"],
            "alpha2": requested_language["alpha2"],
            "hi": False,
            "forced": False,
        }
        if requested_language.get("country"):
            language["country_alpha2"] = requested_language["country"]
        provider_payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "subtitle_id": subtitle_id,
            "language_code": language_code,
            "filename": filename,
            "season": _safe_int((video or {}).get("season")),
            "episode": _safe_int((video or {}).get("episode")),
        }
        if title_only:
            provider_payload["title_only"] = True
        return {
            "provider": PROVIDER_ID,
            "id": f"assrt-{subtitle_id}-{language_code}-{language_id}",
            "language": language,
            "release_info": video_name,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": False,
            "page_link": None,
            "display": {
                "source": "assrt",
                "title": video_name,
                "language_code": language_code,
            },
            "provider_payload": provider_payload,
        }


def check_api_status(payload):
    if isinstance(payload, dict) and "status" in payload and "errmsg" in payload:
        raise ValueError(f"{payload['errmsg']} ({payload['status']})")


def request_delay_seconds(max_request_per_minute):
    return int(math.ceil(60 / max_request_per_minute))


def throttle(max_request_per_minute, sleep_fn=None):
    delay = request_delay_seconds(max_request_per_minute)
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    with _request_lock:
        now = time.monotonic()
        last = _last_request[0]
        wait = (last + delay - now) if last is not None else 0.0
        if wait > 0:
            sleeper(wait)
            now = time.monotonic()
        _last_request[0] = now


def search_query(text):
    """Strip punctuation that causes Assrt to answer 30002 (search unavailable)."""
    return " ".join(_QUERY_STRIP_RE.sub(" ", str(text or "")).split())


def _parse_season_digits(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    cn_digits = dict(_CN_DIGITS, **{"\u96f6": "0"})
    if "\u5341" in text:
        tens, _, ones = text.partition("\u5341")
        if "\u5341" in ones:
            return None
        if tens and (len(tens) != 1 or tens not in cn_digits):
            return None
        if ones and (len(ones) != 1 or ones not in cn_digits):
            return None
        tens_val = int(cn_digits[tens]) if tens else 1
        ones_val = int(cn_digits[ones]) if ones else 0
        return tens_val * 10 + ones_val
    if any(char not in cn_digits for char in text):
        return None
    return int("".join(cn_digits[char] for char in text))


def pack_season(name):
    """Return the season number of a whole-season pack title, or None if multi-season."""
    normalized = unicodedata.normalize("NFKC", str(name or ""))
    cleaned = _PACK_BRACKETS_RE.sub(" ", normalized).strip()
    if _PACK_MULTI_SEASON_RE.search(cleaned):
        return None
    explicit_seasons = []
    for pattern in _PACK_SEASON_PATTERNS[:-1]:
        for match in pattern.finditer(normalized):
            season = _parse_season_digits(match.group("season"))
            if season is not None and season not in explicit_seasons:
                explicit_seasons.append(season)
    if len(explicit_seasons) > 1:
        return None
    if len(explicit_seasons) == 1:
        return explicit_seasons[0]
    match = _PACK_SEASON_PATTERNS[-1].search(cleaned)
    if match:
        season = _parse_season_digits(match.group("season"))
        if season is not None:
            return season
    return 1


def _has_non_ascii_alpha(text):
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", str(text or ""))
        if not unicodedata.combining(char)
    )
    return any(char.isalpha() and not char.isascii() for char in folded)


def _candidate_titles(video):
    video = video or {}
    if video.get("kind") == "episode":
        primary, alts = video.get("series"), video.get("alternative_series")
    else:
        primary, alts = video.get("title"), video.get("alternative_titles")
    raw_titles = [primary]
    if isinstance(alts, str):
        raw_titles.append(alts)
    elif isinstance(alts, (list, tuple)):
        raw_titles.extend(alts)
    deduped = {}
    for raw in raw_titles:
        if isinstance(raw, str) and (cleaned := raw.strip()):
            deduped.setdefault("".join(_tokens(cleaned)) or cleaned.casefold(), cleaned)
    titles = list(deduped.values())
    if len(titles) > 2:
        lead_non_ascii = _has_non_ascii_alpha(titles[0])
        titles = [titles[0]] + sorted(titles[1:], key=lambda name: _has_non_ascii_alpha(name) == lead_non_ascii)
    return titles or [""]


def _suffix_keywords(video):
    video = video or {}
    if video.get("kind") == "episode":
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if season is not None and episode is not None:
            return [f"S{season:02d}E{episode:02d}"]
        if episode is not None:
            return [f"E{episode:02d}"]
        return []
    if video.get("year"):
        return [str(video["year"])]
    return []


def _extract_subs(payload):
    if not isinstance(payload, dict):
        return []
    subs = (payload.get("sub") or {}).get("subs")
    return subs if isinstance(subs, list) else []


def build_query(video):
    video = video or {}
    titles = _candidate_titles(video)
    suffix = _suffix_keywords(video)
    title = titles[0] if titles else ""
    raw_query = " ".join([title] + suffix) if title else " ".join(suffix)
    return search_query(raw_query)


def _matches_any_title(names, video_name):
    candidate_tokens = set(_tokens(video_name))
    compact_candidate = "".join(_tokens(video_name))
    stripped = _LEADING_CJK_RE.sub("", str(video_name or ""))
    stripped_tokens = set(_tokens(stripped)) if stripped and stripped != video_name else set()
    for name in names:
        wanted_tokens = _tokens(name)
        if not wanted_tokens:
            continue
        if all(token in candidate_tokens for token in wanted_tokens):
            return True
        if stripped_tokens and all(token in stripped_tokens for token in wanted_tokens):
            return True
        if _has_non_ascii_alpha(name):
            compact_wanted = "".join(wanted_tokens)
            if len(compact_wanted) >= 2 and compact_wanted in compact_candidate:
                return True
    return False


def derive_matches(video, video_name, title_only=False):
    video = video or {}
    candidate_tokens = set(_tokens(video_name))
    matches = []
    if video.get("kind") == "episode":
        series_names = [name for name in _candidate_titles(video) if name]
        if _matches_any_title(series_names, video_name):
            matches.append("series")
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if title_only and not _any_episode(video_name):
            # Packs from the bare-title search carry no SxxEyy; validate the
            # season from the pack title and drop "series" when it mismatches.
            if "series" in matches and season is not None and pack_season(video_name) == season:
                matches.extend(["season", "episode"])
            elif "series" in matches:
                matches.remove("series")
            return matches
        if season is not None and _text_has_season(video_name, season):
            matches.append("season")
        if season is not None and episode is not None:
            if _text_has_episode(video_name, season, episode):
                matches.append("episode")
            elif "series" in matches and "season" in matches and not _any_episode(video_name):
                matches.append("episode")
    else:
        titles = [name for name in _candidate_titles(video) if name]
        if _matches_any_title(titles, video_name):
            matches.append("title")
        year = _safe_int(video.get("year"))
        if year is not None and str(year) in candidate_tokens:
            matches.append("year")
    return matches


def select_download_url(detail, payload):
    selected_file = select_download_file(detail, payload)
    return selected_file.get("url") if selected_file else None


def select_download_file(detail, payload):
    subs = ((detail or {}).get("sub") or {}).get("subs") or []
    if not subs:
        return None
    sub = subs[0]
    files = sub.get("filelist") if isinstance(sub.get("filelist"), list) else []
    if not files:
        return {"url": sub.get("url"), "f": (payload or {}).get("filename")}
    files = [item for item in files if item.get("url")]
    if not files:
        return None
    for episode_files in _episode_file_tiers(files, payload):
        selected = _select_language_file(episode_files, payload)
        if selected:
            return selected
    return None


def _select_language_file(files, payload):
    language_code = str((payload or {}).get("language_code") or "").lower()
    if not language_code:
        return files[0]
    if language_code == "dou":
        requested = "chs"
    else:
        requested = ASSRT_TO_LANGUAGE.get(language_code, {}).get("assrt", language_code)

    explicit_matches = []
    untagged_explicit = []
    for item in files:
        name = str(item.get("f") or "")
        tags = {
            lang
            for lang, pattern in _EXPLICIT_LANG_PATTERNS.items()
            if pattern.search(name)
        }
        if requested in tags:
            explicit_matches.append(item)
        elif not tags:
            untagged_explicit.append(item)
    if explicit_matches:
        bilingual_re = _BILINGUAL_CHINESE_RE if requested in {"chs", "cht"} else _BILINGUAL_ENGLISH_RE
        explicit_matches.sort(key=lambda item: bool(bilingual_re.search(str(item.get("f") or ""))))
        return explicit_matches[0]

    # Fansub packs often mark Simplified/Traditional files with "-SC"/"-TC".
    if requested in _SCRIPT_SHORT_PATTERNS:
        other = "cht" if requested == "chs" else "chs"
        short_matches = []
        unlabelled = []
        for item in untagged_explicit:
            name = str(item.get("f") or "")
            has_wanted = bool(_SCRIPT_SHORT_PATTERNS[requested].search(name))
            has_other = bool(_SCRIPT_SHORT_PATTERNS[other].search(name))
            if has_wanted:
                short_matches.append(item)
            elif not has_other:
                unlabelled.append(item)
        if short_matches:
            short_matches.sort(key=lambda item: bool(_BILINGUAL_CHINESE_RE.search(str(item.get("f") or ""))))
            return short_matches[0]
        return unlabelled[0] if unlabelled else None

    return untagged_explicit[0] if untagged_explicit else None


def _episode_file_tiers(files, payload):
    """The pack members that hold the requested episode, most specific first.

    A member made for that episode alone comes first. A combined subtitle is
    timed for the joined video, so a member listing the episode among others
    ("S01E01E02", or either end of "S01E01-E03") only follows it. A member whose
    range spans the episode comes last, since search offered the subtitle for
    every episode of that range. Each group gets its own language pick.
    """
    target_episode = _safe_int((payload or {}).get("episode"))
    if target_episode is None:
        return [files]
    target_season = _safe_int((payload or {}).get("season"))

    def holds(season_episode):
        season, episode = season_episode
        return episode == target_episode and (target_season is None or season is None or season == target_season)

    alone, listed, spanned = [], [], []
    has_structured_episodes = False
    for item in files:
        file_episodes = _file_episodes(item.get("f"))
        if not file_episodes:
            continue
        has_structured_episodes = True
        if all(map(holds, file_episodes)):
            alone.append(item)
        elif any(map(holds, file_episodes)):
            listed.append(item)
        elif any(map(holds, _file_episodes(item.get("f"), between=True))):
            spanned.append(item)
    if not has_structured_episodes:
        if (payload or {}).get("title_only"):
            return []
        return [files]
    return [tier for tier in (alone, listed, spanned) if tier]


def _requested_languages(languages):
    requested = []
    seen = set()
    for language in languages or []:
        meta = _requested_language_meta(language)
        if not meta:
            continue
        key = (meta["alpha3"], meta.get("country"))
        if key in seen:
            continue
        seen.add(key)
        requested.append(meta)
    return requested


def _requested_language_meta(language):
    if isinstance(language, str):
        alpha3 = language
        country = None
    elif isinstance(language, dict):
        # Assrt has no forced or HI metadata, so it cannot satisfy either variant.
        if language.get("forced") or language.get("hi"):
            return None
        alpha3 = language.get("alpha3") or language.get("code") or language.get("alpha2")
        country = language.get("country") or language.get("country_alpha2") or language.get("region")
    else:
        return None
    alpha3 = str(alpha3 or "").lower()
    # The manifest advertises the declared variant codes "zho-CN"/"zho-TW", so
    # callers may pass them verbatim as the alpha3 value. Split off the region
    # suffix here so they resolve to the correct Simplified/Traditional meta.
    if "-" in alpha3:
        base, _, suffix = alpha3.partition("-")
        if base in {"zh", "zho"}:
            alpha3 = base
            if not country:
                country = suffix
    if alpha3 in {"zh", "zho"}:
        country = str(country or "").upper() or None
        if country == "TW":
            return dict(LANGUAGE_CODES["zho-TW"])
        if country == "CN":
            return dict(LANGUAGE_CODES["zho-CN"])
        return {
            "alpha3": "zho",
            "alpha2": "zh",
            "assrt": "chs",
            "aliases": {"chs", "chn"},
        }
    if alpha3 in {"en", "eng"}:
        return dict(LANGUAGE_CODES["eng"])
    return None


def _languages_from_search_item(item):
    # Legacy rows list their languages in "lang.langlist", keyed by "lang<code>".
    # Current rows carry "m_langn" instead, as a single string or a list of the
    # same keys. Read both sources and drop duplicate and non-string entries.
    item = item or {}
    legacy_lang = item.get("lang")
    if legacy_lang is not None and not isinstance(legacy_lang, dict):
        return
    langlist = (legacy_lang or {}).get("langlist")
    keys = [str(key) for key, present in langlist.items() if present] if isinstance(langlist, dict) else []
    m_langn = item.get("m_langn")
    if isinstance(m_langn, str):
        m_langn = [m_langn]
    if isinstance(m_langn, list):
        keys.extend(key for key in m_langn if isinstance(key, str))
    seen = set()
    for key in keys:
        if key in seen:
            continue
        seen.add(key)
        match = _LANGLIST_RE.fullmatch(key)
        if not match:
            continue
        code = match.group("code").lower()
        if code == "dou":
            # "langdou" (双语) marks a bilingual subtitle. Assrt always pairs the
            # second language with Chinese, so only the Chinese half is reliable
            # here. The other half is not guaranteed to be English (it can be
            # Korean, Japanese, etc.), so we advertise English only when an
            # explicit "langeng" entry is present below.
            yield code, LANGUAGE_CODES["zho-CN"]
            continue
        meta = ASSRT_TO_LANGUAGE.get(code)
        if meta:
            yield code, meta


def _match_requested_language(found_language, requested_languages):
    found_country = found_language.get("country")
    for requested in requested_languages:
        if requested["alpha3"] != found_language["alpha3"]:
            continue
        req_country = requested.get("country")
        # Bazarr represents Simplified Chinese as plain zho (no country) while
        # Assrt tags Traditional Chinese as zho-TW. A regional variant other
        # than CN must not satisfy plain zho.
        if req_country is None and found_country is not None and found_country != "CN":
            continue
        if req_country and req_country != found_country:
            continue
        return requested
    return None


def _video_name(item):
    name = item.get("videoname")
    if isinstance(name, str) and name and name not in MEANINGLESS_VIDEO_NAMES:
        return name
    native = item.get("native_name")
    if isinstance(native, str) and native:
        return native
    if isinstance(native, list):
        for entry in native:
            if isinstance(entry, str) and entry:
                return entry
    # Current rows title the record with "sub_name".
    sub_name = item.get("sub_name")
    if isinstance(sub_name, str) and sub_name:
        return sub_name
    return name if isinstance(name, str) else None


def _subtitle_id(item):
    # Legacy rows carry "id"; current rows carry "fileid" instead. A row with
    # neither has nothing to download with, so search skips it entirely. An
    # empty string is as good as a missing field, so the fallback reads past
    # an empty "id" and an empty "fileid" is no id either.
    item = item or {}
    value = item.get("id")
    if value is None or value == "":
        value = item.get("fileid")
    return None if value is None or value == "" else str(value)


def _token(config):
    token = str((config or {}).get("token") or "").strip()
    if not token:
        raise ValueError("assrt token must be specified")
    return token


def _assrt_host_parts(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        if parts.port is not None:
            return None
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or not (host == "assrt.net" or host.endswith(".assrt.net")):
        return None
    return parts


def _https_download_url(url):
    # The API documents file links as plain http; the same hosts serve HTTPS.
    parts = _assrt_host_parts(url)
    if parts is None or parts.scheme not in {"http", "https"}:
        raise ValueError("assrt download URL is outside the Assrt file hosts")
    return urllib.parse.urlunsplit(("https", parts.netloc, parts.path, parts.query, ""))


def _names_other_episode(video, video_name):
    season = _safe_int(video.get("season"))
    episode = _safe_int(video.get("episode"))
    if video.get("kind") != "episode" or season is None or episode is None:
        return False
    episodes = _episode_set(video_name)
    return bool(episodes) and (season, episode) not in episodes


def _text_has_episode(text, season, episode):
    return (season, episode) in _episode_set(text)


def _text_has_season(text, season):
    if any(tag_season == season for tag_season, _ in _episode_set(text)):
        return True
    for match in _SEASON_RE.finditer(_normalize(text)):
        if _safe_int(match.group("season") or match.group("season_word")) == season:
            return True
    return False


def _any_episode(text):
    return bool(_EPISODE_TAG_RE.search(_normalize(text)))


def _episode_set(text, between=True):
    """Every (season, episode) pair the SxxEyy tags in a name give.

    A chained tag such as "S01E01E02" gives each episode it lists and no other.
    A range such as "S01E01-E03" or "S01E01-03" gives its first and last
    episode, and with ``between`` the ones between them too, since a release
    or a pack holds each of them.
    """
    episodes = set()
    for match in _SXXEYY_RE.finditer(_normalize(text)):
        season = int(match.group("season"))
        episodes.update((season, episode) for episode in _tag_episodes(match, between))
    return episodes


def _tag_episodes(match, between):
    previous = int(match.group("episode"))
    episodes = {previous}
    for more in _MORE_EPISODE_RE.finditer(match.group("more")):
        episode = int(more.group("episode"))
        if _RANGE_MARKS.isdisjoint(more.group("separator")):
            episodes.add(episode)
        elif episode > previous:
            episodes.add(episode)
            if between and episode - previous < MAX_EPISODE_RANGE:
                episodes.update(range(previous + 1, episode))
        previous = episode
    return episodes


def _file_episodes(filename, between=False):
    """The (season, episode) pairs a pack member names, with season None when it names none.

    The member's own name answers before its folder does: a folder can tag a
    whole range ("Show.S01E01-E10/Show.S01E05.srt"), which would name the same
    episodes for every member inside it.
    """
    path = _normalize(filename).replace("_", " ")
    name = _PATH_SEPARATOR_RE.split(path)[-1]
    for text in (name,) if name == path else (name, path):
        episodes = _episode_set(text, between)
        if episodes:
            return episodes
        match = _EPISODE_RE.search(text)
        if match:
            season = _member_season(text, path)
            return {(season, episode) for episode in _tag_episodes(match, between)}
        for anime_pattern in (_ANIME_BRACKET_EPISODE_RE, _ANIME_CN_EPISODE_RE, _ANIME_DASH_EPISODE_RE):
            anime_match = anime_pattern.search(text)
            if anime_match:
                season = _member_season(text, path)
                return {(season, int(anime_match.group("episode")))}
    return set()


def _member_season(text, path):
    """The season beside a pack member's bare episode tag, or None when it gives none."""
    season = _SEASON_RE.search(text) or _SEASON_RE.search(path)
    if season:
        return _safe_int(season.group("season") or season.group("season_word"))
    # A folder can give it only in a full tag ("Show.S02E05/Show.E05.srt" or
    # "Show.S01E01-E10/Show.E05.srt"), which _SEASON_RE leaves to the tag parser.
    seasons = {tag_season for tag_season, _ in _episode_set(path, between=False)}
    return seasons.pop() if len(seasons) == 1 else None


def _selected_file_key(payload):
    payload = payload or {}
    return (
        str(payload.get("subtitle_id") or ""),
        str(payload.get("language_code") or "").lower(),
        _safe_int(payload.get("season")),
        _safe_int(payload.get("episode")),
    )


def _decode_cp437_gbk(value):
    try:
        # Zip entries without the UTF-8 flag come back decoded as cp437; on
        # Assrt they are usually encoded in GBK.
        return value.encode("cp437").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _match_archive_member_name(names, wanted_name):
    if not wanted_name:
        return None
    wanted_norm = str(wanted_name).replace("\\", "/")
    wanted_base = wanted_norm.rsplit("/", 1)[-1]
    basename_matches = []
    for name in names:
        if not isinstance(name, str) or name.endswith("/"):
            continue
        norm = name.replace("\\", "/")
        alt_norm = _decode_cp437_gbk(norm)
        if wanted_norm in (norm, alt_norm):
            return name
        base = norm.rsplit("/", 1)[-1]
        alt_base = _decode_cp437_gbk(base)
        if wanted_base in (base, alt_base):
            basename_matches.append(name)
    return basename_matches[0] if len(basename_matches) == 1 else None


def _find_zip_member(archive, wanted_name, payload):
    names = [name for name in archive.namelist() if not name.endswith("/")]
    if wanted_name:
        matched = _match_archive_member_name(names, wanted_name)
        if matched is not None:
            return matched
    subtitle_names = [name for name in names if _subtitle_extension(name)]
    if not subtitle_names:
        return None
    fake_files = [{"f": name} for name in subtitle_names]
    for episode_files in _episode_file_tiers(fake_files, payload):
        selected = _select_language_file(episode_files, payload)
        if selected:
            return selected["f"]
    return None


def _is_rar_archive(body):
    return bool(body) and body[:7] in (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01")


def _is_7z_archive(body):
    return bool(body) and body[:6] == b"7z\xbc\xaf\x27\x1c"


def _looks_like_html(body):
    sample = body[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return sample.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _normalize_line_endings(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _content_payload(body, extension, empty=False):
    data = body or b""
    subtitle_format = (extension or "srt").lstrip(".").lower()
    return {
        "content_b64": base64.b64encode(data).decode("ascii"),
        "content_sha256": hashlib.sha256(data).hexdigest(),
        "content_type": _content_type(subtitle_format),
        "format": subtitle_format,
        "empty": bool(empty),
    }


def _content_type(subtitle_format):
    if subtitle_format in {"ass", "ssa"}:
        return "text/x-ssa"
    if subtitle_format == "vtt":
        return "text/vtt"
    if subtitle_format == "sub":
        return "text/plain"
    return "application/x-subrip"


def _subtitle_extension(name):
    lower_name = str(name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower_name.endswith(extension):
            return extension.lstrip(".")
    return None


def _slug(value, max_length=80):
    slug = "-".join(_tokens(value))
    return (slug[:max_length].strip("-") or "subtitle")


def _tokens(value):
    normalized = _normalize(value)
    return [token for token in _NON_ALNUM_RE.split(normalized) if token]


def _normalize(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return _WS_RE.sub(" ", value.lower()).strip()


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
