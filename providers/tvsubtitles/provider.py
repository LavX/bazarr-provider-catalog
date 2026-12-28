"""TVsubtitles.net provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import re
import socket
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.cookiejar import CookieJar

import ua_generator
from ua_generator.options import Options


PROVIDER_ID = "tvsubtitles"
BASE_URL = "https://www.tvsubtitles.net"
HTTP_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
HTTP_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 8.0
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
SHOW_INDEX_CACHE_TTL_SECONDS = 3600
SUPPORTED_EXTENSIONS = (".srt", ".sub", ".ass", ".ssa", ".vtt")
_ARCHIVE_MAGICS = (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00", b"7z\xbc\xaf\x27\x1c")

LANGUAGES = {
    "ara": {"alpha2": "ar"},
    "bul": {"alpha2": "bg"},
    "ces": {"alpha2": "cs"},
    "dan": {"alpha2": "da"},
    "deu": {"alpha2": "de"},
    "ell": {"alpha2": "el"},
    "eng": {"alpha2": "en"},
    "fin": {"alpha2": "fi"},
    "fra": {"alpha2": "fr"},
    "hun": {"alpha2": "hu"},
    "ita": {"alpha2": "it"},
    "jpn": {"alpha2": "ja"},
    "kor": {"alpha2": "ko"},
    "nld": {"alpha2": "nl"},
    "pol": {"alpha2": "pl"},
    "por": {"alpha2": "pt"},
    "ron": {"alpha2": "ro"},
    "rus": {"alpha2": "ru"},
    "spa": {"alpha2": "es"},
    "swe": {"alpha2": "sv"},
    "tur": {"alpha2": "tr"},
    "ukr": {"alpha2": "uk"},
    "zho": {"alpha2": "zh"},
}
ALPHA2_TO_ALPHA3 = {value["alpha2"]: key for key, value in LANGUAGES.items()}
FLAG_TO_LANGUAGE = {
    "br": ("por", "BR"),
    "cn": ("zho", None),
    "cz": ("ces", None),
    "gr": ("ell", None),
    "jp": ("jpn", None),
    "ua": ("ukr", None),
}
LANGUAGE_LABEL_TO_LANGUAGE = {
    "arabic": ("ara", None),
    "bulgarian": ("bul", None),
    "chinese": ("zho", None),
    "czech": ("ces", None),
    "danish": ("dan", None),
    "dutch": ("nld", None),
    "english": ("eng", None),
    "finnish": ("fin", None),
    "french": ("fra", None),
    "german": ("deu", None),
    "greek": ("ell", None),
    "hungarian": ("hun", None),
    "italian": ("ita", None),
    "japanese": ("jpn", None),
    "korean": ("kor", None),
    "polish": ("pol", None),
    "portuguese": ("por", None),
    "portuguese(br)": ("por", "BR"),
    "portuguese (br)": ("por", "BR"),
    "romanian": ("ron", None),
    "russian": ("rus", None),
    "spanish": ("spa", None),
    "swedish": ("swe", None),
    "turkish": ("tur", None),
    "ukrainian": ("ukr", None),
}

_ANCHOR_OPEN_RE = re.compile(rb"<a\b(?P<attrs>[^<>]*)>", re.I)
_HREF_ATTR_RE = re.compile(rb"""\bhref\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_SHOW_HREF_RE = re.compile(rb"^/?tvshow-(?P<id>\d+)-\d+\.html$", re.I)
_SUBTITLE_HREF_RE = re.compile(rb"^/?subtitle-(?P<id>\d+)\.html$", re.I)
_P_OPEN_RE = re.compile(rb"<p\b(?P<attrs>[^<>]*)>", re.I)
_TITLE_ATTR_RE = re.compile(rb"""\btitle\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)')""", re.I)
_BOLD_TEXT_RE = re.compile(rb"<b>(?P<inner>[^<]+)</b>", re.I)
_ROW_RE = re.compile(rb"<tr\b[^>]*>(?P<body>.*?)</tr>", re.I | re.S)
_CELL_RE = re.compile(rb"<td\b[^>]*>(?P<body>.*?)</td>", re.I | re.S)
_SHOW_YEAR_RE = re.compile(rb"\b(?P<year>\d{4})(?:\s*-\s*\d{4})?\b")
_EPISODE_PAGE_RE = re.compile(rb"episode-(?P<id>\d+)\.html", re.I)
_FLAG_RE = re.compile(rb"flags/(?P<flag>[a-z]{2})\.(?:gif|png)", re.I)
_H5_RE = re.compile(rb"<h5\b[^>]*>(?P<body>.*?)</h5>", re.I | re.S)
_SCRIPT_VAR_RE = re.compile(rb"var\s+s(?P<num>\d+)\s*=\s*['\"](?P<value>[^'\"]+)['\"]", re.I)
_TAG_RE = re.compile(rb"<[^<>]+>")
_WS_BYTES_RE = re.compile(rb"\s+")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_SRT_TIMECODE_RE = re.compile(
    rb"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}"
)


def _iter_anchors_by_href(body, href_re):
    data = body or b""
    lower = data.lower()
    pos = 0
    while True:
        match = _ANCHOR_OPEN_RE.search(data, pos)
        if not match:
            break
        href_match = _HREF_ATTR_RE.search(match.group("attrs"))
        if not href_match:
            pos = match.end()
            continue
        href = href_match.group("dq") if href_match.group("dq") is not None else href_match.group("sq")
        parsed_href = href_re.match(href or b"")
        if not parsed_href:
            pos = match.end()
            continue
        end = lower.find(b"</a>", match.end())
        if end < 0:
            break
        yield match.start(), parsed_href, data[match.end():end]
        pos = end + 4


def _first_rip_body(chunk):
    data = chunk or b""
    lower = data.lower()
    for match in _P_OPEN_RE.finditer(data):
        title_match = _TITLE_ATTR_RE.search(match.group("attrs"))
        if not title_match:
            continue
        title = title_match.group("dq") if title_match.group("dq") is not None else title_match.group("sq")
        if (title or b"").lower() != b"rip":
            continue
        end = lower.find(b"</p>", match.end())
        if end < 0:
            return b""
        return data[match.end():end]
    return b""


def parse_show_index(body):
    rows = []
    for row_match in _ROW_RE.finditer(body or b""):
        row = row_match.group("body")
        show_entry = next(_iter_anchors_by_href(row, _SHOW_HREF_RE), None)
        if not show_entry:
            continue
        _, href_match, link_title = show_entry
        cells = [match.group("body") for match in _CELL_RE.finditer(row)]
        year_match = _SHOW_YEAR_RE.search(_strip_tags_bytes(cells[-1])) if cells else None
        title = _strip_tags(link_title)
        rows.append(
            {
                "show_id": _decode(href_match.group("id")),
                "series": title,
                "first_year": int(year_match.group("year")) if year_match else None,
                "title": title,
            }
        )
    return rows


def pick_show_id(suggestions, series, year=None):
    wanted = _normalize(series)
    wanted_year = _safe_int(year)
    exact_close = None
    for item in suggestions or []:
        if _normalize(item.get("series")) != wanted:
            continue
        item_year = _safe_int(item.get("first_year"))
        if wanted_year is None or item_year == wanted_year:
            return item.get("show_id")
        if exact_close is None and item_year is not None and abs(item_year - wanted_year) <= 1:
            exact_close = item.get("show_id")
    wanted_alias = _normalize(_show_name_without_region(series))
    if not wanted_alias:
        return exact_close
    has_explicit_region = _has_region_suffix(series)
    if has_explicit_region and any(
        _normalize(item.get("series")) == wanted for item in suggestions or []
    ):
        return exact_close
    alias_close = None
    for item in suggestions or []:
        if has_explicit_region and _has_region_suffix(item.get("series")):
            continue
        item_base, suffix_year = _split_show_alias(item.get("series"))
        if _normalize(item_base) != wanted_alias:
            continue
        item_year = suffix_year if suffix_year is not None else _safe_int(item.get("first_year"))
        if wanted_year is None or item_year == wanted_year:
            return item.get("show_id")
        if alias_close is None and item_year is not None and abs(item_year - wanted_year) <= 1:
            alias_close = item.get("show_id")
    return exact_close or alias_close


def _find_episode_number(data):
    raw = data or b""
    lower = raw.lower()
    length = len(raw)
    pos = 0
    while True:
        x_idx = lower.find(b"x", pos)
        if x_idx < 0:
            return None
        pos = x_idx + 1
        left_end = x_idx
        while left_end > 0 and raw[left_end - 1:left_end].isspace():
            left_end -= 1
        left_start = left_end
        while left_start > 0 and 48 <= raw[left_start - 1] <= 57:
            left_start -= 1
        if left_start == left_end:
            continue
        right_start = x_idx + 1
        while right_start < length and raw[right_start:right_start + 1].isspace():
            right_start += 1
        right_end = right_start
        while right_end < length and 48 <= raw[right_end] <= 57:
            right_end += 1
        if right_end == right_start:
            continue
        return int(raw[left_start:left_end]), int(raw[right_start:right_end])


def parse_episode_ids(body):
    episode_ids = {}
    for row in _ROW_RE.finditer(body or b""):
        chunk = row.group("body")
        episode_pair = _find_episode_number(_strip_tags_bytes(chunk))
        page_match = _EPISODE_PAGE_RE.search(chunk)
        if not episode_pair or not page_match:
            continue
        episode_ids[episode_pair[1]] = _decode(page_match.group("id"))
    return episode_ids


def parse_episode_subtitles(body, series, season, episode, year=None):
    rows = []
    for block_start, href_match, chunk in _iter_anchors_by_href(body, _SUBTITLE_HREF_RE):
        if b"subtitlen" not in chunk:
            continue
        flag_match = _FLAG_RE.search(chunk)
        language = _language_from_flag(_decode(flag_match.group("flag")) if flag_match else "")
        if not language:
            language = _language_from_previous_header(body, block_start)
        if language:
            h5_match = _H5_RE.search(chunk)
            rip_body = _first_rip_body(chunk)
            release = _strip_tags(h5_match.group("body")) if h5_match else ""
            rip = _strip_tags(rip_body) if rip_body else ""
            subtitle_id = _decode(href_match.group("id"))
            alpha3, country = language
            rows.append(
                {
                    "subtitle_id": subtitle_id,
                    "language": alpha3,
                    "country": country,
                    "series": _coerce_text(series) or "",
                    "season": _safe_int(season),
                    "episode": _safe_int(episode),
                    "year": _safe_int(year),
                    "rip": rip or None,
                    "release": release or None,
                    "release_info": _release_info(rip, release),
                    "page_link": f"{BASE_URL}/subtitle-{subtitle_id}.html",
                }
            )
    return rows


def _is_archive_body(body):
    return bool(body) and (body.startswith(_ARCHIVE_MAGICS) or zipfile.is_zipfile(io.BytesIO(body)))


_MEMBER_EPISODE_RE = re.compile(
    r"(?<![a-z0-9])(?:s(?P<s>\d{1,2})[\s._-]{0,3}e(?P<e>\d{1,3})|(?P<xs>\d{1,2})x(?P<xe>\d{1,3}))(?!\d)",
    re.I,
)


def _is_forced_subtitle_member(name):
    stem_path = str(name or "").replace("\\", "/").rsplit(".", 1)[0]
    return any(
        token in {"forced", "forcedsub", "forcedsubs"}
        for token in _NON_ALNUM_RE.split(stem_path.lower())
    )


def _extract_episode_tags(text):
    tags = []
    for match in _MEMBER_EPISODE_RE.finditer(text):
        if match.group("s") is not None:
            tags.append((int(match.group("s")), int(match.group("e"))))
        else:
            tags.append((int(match.group("xs")), int(match.group("xe"))))
    return tags


def _member_episode_tags(name):
    clean = str(name or "").replace("\\", "/")
    base = clean.rsplit("/", 1)[-1]
    return _extract_episode_tags(base) or _extract_episode_tags(clean)


def _member_matches_episode(name, season, episode):
    tags = _member_episode_tags(name)
    if not tags:
        return False
    if season is not None:
        return any(tag_s == season and tag_e == episode for tag_s, tag_e in tags)
    return any(tag_e == episode for _tag_s, tag_e in tags)


def _partition_zip_subtitles(raw_names):
    idx_stems = {
        n.replace("\\", "/").lower()[:-4]
        for n in raw_names
        if n.replace("\\", "/").lower().endswith(".idx")
    }
    subtitles = []
    excluded_forced = []
    for name in raw_names:
        norm = name.replace("\\", "/")
        if (
            not _subtitle_extension(name)
            or norm.endswith("/")
            or "__MACOSX" in norm.split("/")
            or norm.rsplit("/", 1)[-1].startswith(".")
            or (norm.lower().endswith(".sub") and norm.lower()[:-4] in idx_stems)
        ):
            continue
        if _is_forced_subtitle_member(name):
            excluded_forced.append(name)
        else:
            subtitles.append(name)
    return subtitles, excluded_forced


def _select_zip_member(subtitles, excluded_forced, meta):
    if "episode" in meta:
        wanted_season = meta.get("season")
        wanted_episode = meta["episode"]
        matched = [
            n for n in subtitles if _member_matches_episode(n, wanted_season, wanted_episode)
        ]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            return None
        if any(_member_matches_episode(n, wanted_season, wanted_episode) for n in excluded_forced):
            raise ValueError(
                "tvsubtitles archive contains only forced subtitles for the requested episode"
            )
        if any(_member_episode_tags(n) for n in subtitles):
            raise ValueError("tvsubtitles archive does not match requested episode")
    return subtitles[0] if len(subtitles) == 1 else None


def extract_download(body, payload=None):
    payload = payload or {}
    if not body:
        raise ValueError("tvsubtitles download returned an empty body")
    season = _safe_int(payload.get("season"))
    episode = _safe_int(payload.get("episode"))
    meta = {}
    if season is not None and season >= 0:
        meta["season"] = season
    if episode is not None and episode >= 0:
        meta["episode"] = episode
    if body.startswith(_ARCHIVE_MAGICS):
        return {
            "archive_b64": base64.b64encode(body).decode("ascii"),
            "archive_sha256": hashlib.sha256(body).hexdigest(),
            **meta,
        }
    stream = io.BytesIO(body)
    if not zipfile.is_zipfile(stream):
        raise ValueError("tvsubtitles download did not return an archive")
    with zipfile.ZipFile(stream) as archive:
        raw_names = archive.namelist()
    subtitles, excluded_forced = _partition_zip_subtitles(raw_names)
    if not subtitles:
        raise ValueError("tvsubtitles archive contains no supported subtitle file")
    out = {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
    }
    member = _select_zip_member(subtitles, excluded_forced, meta)
    if member is not None:
        out["member"] = member
        return out
    out.update(meta)
    return out


_ALLOWED_TVSUBTITLES_NETLOCS = frozenset(
    {
        "tvsubtitles.net",
        "www.tvsubtitles.net",
        "tvsubtitles.net:443",
        "www.tvsubtitles.net:443",
    }
)


def _is_tvsubtitles_url(url):
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc.lower() in _ALLOWED_TVSUBTITLES_NETLOCS


def _require_tvsubtitles_url(url):
    candidate = str(url or "").strip()
    if not _is_tvsubtitles_url(candidate):
        raise ValueError("tvsubtitles URL must use https://www.tvsubtitles.net")
    return candidate


class _TvSubtitlesRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_url = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        if not _is_tvsubtitles_url(next_url):
            fp.close()
            raise ValueError("tvsubtitles redirect must stay on https://www.tvsubtitles.net")
        return super().redirect_request(req, fp, code, msg, headers, next_url)


class TvSubtitlesProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()
        self._user_agent = ua_generator.generate(
            device="desktop",
            platform="linux",
            browser="firefox",
            options=Options(latest_versions=True),
        ).text
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
            _TvSubtitlesRedirectHandler(),
        )
        self._show_index_body = None
        self._show_index_cached_at = 0.0

    def _http_request(self, url, data=None, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        safe_url = _require_tvsubtitles_url(url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer or f"{BASE_URL}/",
            "X-Requested-With": "XMLHttpRequest",
        }
        request = urllib.request.Request(safe_url, data=data, headers=headers)
        return _urlopen_with_retry(request, timeout, opener=self._opener)

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None):
        return self._http_request(url, timeout=timeout, referer=referer)

    def _get_show_index(self, config):
        now = time.monotonic()
        if (
            self._show_index_body is None
            or now - self._show_index_cached_at >= SHOW_INDEX_CACHE_TTL_SECONDS
        ):
            _sleep(config)
            body = self._http_get(f"{BASE_URL}/tvshows.html")
            if not parse_show_index(body):
                return body
            self._show_index_body = body
            self._show_index_cached_at = time.monotonic()
        return self._show_index_body

    def search(self, video, languages, config):
        if (video or {}).get("kind") != "episode":
            return []
        video = video or {}
        config = dict(config or {})
        requested = _requested_languages(languages)
        if not requested:
            return []
        season = _safe_int(video.get("season"))
        episode = _episode_number(video.get("episode"))
        if not season or not episode:
            return []
        results = []
        seen = set()
        titles = _candidate_titles(video)
        if not titles:
            return []
        suggestions = parse_show_index(self._get_show_index(config))
        for title in titles:
            show_id = pick_show_id(suggestions, title, video.get("year"))
            if not show_id:
                continue
            _sleep(config)
            episode_ids = parse_episode_ids(
                self._http_get(f"{BASE_URL}/tvshow-{show_id}-{season}.html")
            )
            episode_id = episode_ids.get(episode)
            if not episode_id:
                continue
            _sleep(config)
            rows = parse_episode_subtitles(
                self._http_get(f"{BASE_URL}/episode-{episode_id}.html"),
                series=title,
                season=season,
                episode=episode,
                year=video.get("year"),
            )
            for row in rows:
                if (row["language"], row.get("country")) not in requested:
                    continue
                key = (row["subtitle_id"], row["language"], row.get("country"))
                if key in seen:
                    continue
                seen.add(key)
                results.append(_result(video, row))
            if results:
                return sorted(results, key=lambda item: item["score"], reverse=True)
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def download(self, provider_payload, language, config):
        del language, config
        payload = provider_payload or {}
        subtitle_id = payload.get("subtitle_id")
        if not subtitle_id:
            raise ValueError("tvsubtitles download requires subtitle_id")
        url = f"{BASE_URL}/download-{urllib.parse.quote(str(subtitle_id), safe='')}.html"
        body = self._http_get(url)
        if not _is_archive_body(body) and b"</script>" in body:
            direct_path = _script_download_path(body)
            if not direct_path:
                raise ValueError("tvsubtitles download script did not expose a file path")
            direct_path = urllib.parse.quote(direct_path.lstrip("/"), safe="/%")
            body = self._http_get(f"{BASE_URL}/{direct_path}", referer=url)
        return extract_download(body, payload)


def _result(video, row):
    alpha3 = row["language"]
    language = dict(LANGUAGES[alpha3])
    language["alpha3"] = alpha3
    language["hi"] = False
    language["forced"] = False
    if row.get("country"):
        language["country_alpha2"] = row["country"]
    matches = derive_matches(video, row)
    score = 95 if "episode" in matches else 80
    filename = (
        f"tvsubtitles.{_slug(row.get('series'))}."
        f"s{int(row.get('season') or 0):02d}e{int(row.get('episode') or 0):02d}."
        f"{_slug(row.get('release') or row.get('rip') or 'release')}.{language['alpha2']}.zip"
    )
    provider_payload = {
        "provider": PROVIDER_ID,
        "schema": 1,
        "subtitle_id": row["subtitle_id"],
        "page_link": row["page_link"],
        "filename": filename,
        "language": alpha3,
        "series": row["series"],
        "season": row["season"],
        "episode": row["episode"],
    }
    if row.get("country"):
        provider_payload["country_alpha2"] = row["country"]
    return {
        "provider": PROVIDER_ID,
        "id": f"tvsubtitles-{row['subtitle_id']}-{alpha3}",
        "language": language,
        "release_info": row["release_info"],
        "filename": filename,
        "matches": matches,
        "score": score,
        "score_without_hash": score,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": False,
        "hearing_impaired": False,
        "page_link": row["page_link"],
        "display": {
            "source": "tvsubtitles.net",
            "series": row["series"],
            "release": row["release"],
            "rip": row["rip"],
        },
        "provider_payload": provider_payload,
    }


def derive_matches(video, row):
    video = video or {}
    matches = []
    if _title_matches(row.get("series"), [video.get("series")] + list(video.get("alternative_series") or [])):
        matches.append("series")
    if _safe_int(video.get("season")) == row.get("season"):
        matches.append("season")
    if _episode_number(video.get("episode")) == row.get("episode"):
        matches.append("episode")
    if video.get("year") and _safe_int(video.get("year")) == row.get("year"):
        matches.append("year")
    release_text = " ".join(str(row.get(field) or "") for field in ("rip", "release"))
    for field, match_name in (
        ("resolution", "resolution"),
        ("source", "source"),
        ("video_codec", "video_codec"),
        ("audio_codec", "audio_codec"),
        ("release_group", "release_group"),
    ):
        value = video.get(field)
        if value and _normalize(value) in _normalize(release_text):
            matches.append(match_name)
    return matches


def _has_region_suffix(value):
    text = _coerce_text(value) or ""
    return len(text) >= 5 and text[-5].isspace() and text[-4:].upper() in ("(US)", "(UK)")


def _show_name_without_region(value):
    text = _coerce_text(value) or ""
    if _has_region_suffix(text):
        return text[:-4].strip()
    return text.strip()


def _split_show_alias(value):
    text = (_coerce_text(value) or "").strip()
    if _has_region_suffix(text):
        return text[:-4].strip(), None
    if (
        len(text) >= 7
        and text[-7].isspace()
        and text[-6] == "("
        and text[-1] == ")"
        and text[-5:-1].isdigit()
    ):
        return text[:-7].strip(), int(text[-5:-1])
    if len(text) >= 5 and text[-5].isspace() and text[-4:].isdigit():
        return text[:-5].strip(), int(text[-4:])
    return text, None


def _language_from_flag(flag):
    flag = (flag or "").lower()
    if flag in FLAG_TO_LANGUAGE:
        return FLAG_TO_LANGUAGE[flag]
    alpha3 = ALPHA2_TO_ALPHA3.get(flag)
    if alpha3:
        return alpha3, None
    return None


def _language_from_previous_header(body, position):
    prefix = (body or b"")[:position]
    language = None
    for match in _BOLD_TEXT_RE.finditer(prefix):
        inner = match.group("inner").strip()
        if not inner.lower().endswith(b"subtitles"):
            continue
        label = inner[: -len(b"subtitles")]
        if not label or not label[-1:].isspace():
            continue
        parsed = _language_from_label(_strip_tags(label.strip()))
        if parsed:
            language = parsed
    return language


def _language_from_label(label):
    normalized = _WS_RE.sub(" ", html.unescape(_coerce_text(label) or "").lower()).strip()
    return LANGUAGE_LABEL_TO_LANGUAGE.get(normalized)


def _requested_languages(languages):
    requested = set()
    for language in languages or []:
        if not isinstance(language, dict):
            continue
        alpha3 = (language.get("alpha3") or "").lower()
        alpha2 = (language.get("alpha2") or "").lower()
        country = language.get("country_alpha2") or language.get("country")
        country = country.upper() if isinstance(country, str) and country else None
        if alpha3 in LANGUAGES:
            requested.add((alpha3, country))
        elif alpha2 in ALPHA2_TO_ALPHA3:
            requested.add((ALPHA2_TO_ALPHA3[alpha2], country))
    return requested


def _candidate_titles(video):
    titles = []
    for title in [video.get("series")] + list(video.get("alternative_series") or []):
        title = _coerce_text(title)
        if title and title not in titles:
            titles.append(title)
    return titles


def _episode_number(value):
    if isinstance(value, list):
        values = [_safe_int(item) for item in value]
        values = [item for item in values if item is not None]
        return min(values) if values else None
    return _safe_int(value)


def _script_download_path(body):
    parts = []
    for match in _SCRIPT_VAR_RE.finditer(body or b""):
        parts.append((int(match.group("num")), _decode(match.group("value"))))
    if not parts:
        return None
    parts.sort(key=lambda item: item[0])
    return "".join(value for _index, value in parts)


def _subtitle_extension(name):
    lowered = (name or "").lower()
    for extension in SUPPORTED_EXTENSIONS:
        if lowered.endswith(extension):
            return extension[1:]
    return None


def _title_matches(candidate, titles):
    candidate_norm = _normalize(candidate)
    if not candidate_norm:
        return False
    return any(_normalize(title) == candidate_norm for title in titles if title)


def _release_info(rip, release):
    return ", ".join(part for part in [rip, release] if part)


def _strip_tags(value):
    stripped = _strip_tags_bytes(value)
    return _WS_RE.sub(" ", html.unescape(_decode(stripped))).strip()


def _strip_tags_bytes(value):
    stripped = _TAG_RE.sub(b"", value or b"")
    return _WS_BYTES_RE.sub(b" ", stripped).strip()


def _normalize(value):
    if value is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def _slug(value):
    normalized = _normalize(value)
    return "-".join(part for part in normalized.split() if part) or "release"


def _coerce_text(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        joined = " ".join(str(item) for item in value if item not in (None, ""))
        return joined or None
    return str(value)


def _safe_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decode(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return value.decode("utf-8", errors="replace")


def _urlopen_with_retry(request, timeout, opener=None):
    # Bounded retry around urllib transport. Build a fresh Request on each attempt so
    # proxy handlers cannot mutate selector/tunnel state across retries (HTTP 400).
    orig_url = request.full_url
    orig_data = request.data
    orig_headers = dict(request.header_items())
    orig_method = request.get_method()
    open_request = opener.open if opener is not None else urllib.request.urlopen
    for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
        attempt_request = urllib.request.Request(
            orig_url,
            data=orig_data,
            headers=dict(orig_headers),
            method=orig_method,
        )
        try:
            with open_request(attempt_request, timeout=timeout) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("tvsubtitles response exceeded size limit")
            return data
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUS_CODES or attempt >= HTTP_MAX_ATTEMPTS:
                raise
            retry_after = _retry_after_seconds(error) if error.code == 429 else None
            error.close()
        except (urllib.error.URLError, socket.timeout, TimeoutError):
            if attempt >= HTTP_MAX_ATTEMPTS:
                raise
            retry_after = None
        time.sleep(_retry_delay_seconds(attempt, retry_after))


def _retry_delay_seconds(attempt, retry_after=None):
    delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
    if retry_after is not None:
        delay = max(delay, retry_after)
    return min(delay, RETRY_BACKOFF_CAP_SECONDS)


def _retry_after_seconds(error):
    header = None
    try:
        header = error.headers.get("Retry-After")
    except AttributeError:
        header = None
    if not header:
        return None
    try:
        return max(0.0, float(header.strip()))
    except (TypeError, ValueError):
        return None


def _sleep(config):
    delay_ms = _safe_int((config or {}).get("request_delay_ms", 0)) or 0
    if delay_ms > 0:
        time.sleep(min(delay_ms, 5000) / 1000.0)
