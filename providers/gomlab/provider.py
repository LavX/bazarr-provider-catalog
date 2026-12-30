"""GOM Lab Subtitle Archive provider for the Bazarr+ Provider Hub catalog."""

import base64
import codecs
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

PROVIDER_ID = "gomlab"
BASE_URL = "https://www.gomlab.com"
SUBTITLE_LIST_URL = f"{BASE_URL}/en/subtitle"
SUBTITLE_INFO_URL = f"{BASE_URL}/en/subtitle-info"
SUBTITLE_DOWNLOAD_URL = f"{BASE_URL}/en/subtitle-download"
HTTP_TIMEOUT_SECONDS = 15
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SUPPORTED_LANGUAGES = {"kor": "ko", "eng": "en", "jpn": "ja"}
ALPHA2_TO_ALPHA3 = {"ko": "kor", "kr": "kor", "en": "eng", "ja": "jpn", "jp": "jpn"}
ALPHA3_TO_PREFACE = {"kor": "kr", "eng": "eng", "jpn": "ja"}
CATEGORY_TO_ALPHA3 = {
    "한국어": "kor",
    "korean": "kor",
    "kr": "kor",
    "ko": "kor",
    "english": "eng",
    "eng": "eng",
    "en": "eng",
    "日本語": "jpn",
    "japanese": "jpn",
    "ja": "jpn",
    "jp": "jpn",
    "integration": "multi",
    "통합": "multi",
    "multi": "multi",
}
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".smi")

_TR_OPEN_RE = re.compile(r"<tr\b[^<>]*>", re.I)
_TR_CLOSE_RE = re.compile(r"</tr>", re.I | re.ASCII)
_TD_OPEN_RE = re.compile(r"<td\b(?P<attrs>[^<>]*)>", re.I)
_TD_CLOSE_RE = re.compile(r"</td>", re.I | re.ASCII)
_ANCHOR_OPEN_RE = re.compile(r"<a\b(?P<attrs>[^<>]*)>", re.I)
_ANCHOR_CLOSE_RE = re.compile(r"</a>", re.I | re.ASCII)
_HREF_RE = re.compile(r"(?<![A-Za-z0-9_-])href=['\"](?P<href>[^'\"]+)['\"]", re.I)
_INTSEQ_RE = re.compile(r"(?:\?|&|&amp;)intseq=(?P<id>\d+)", re.I)
_TAG_RE = re.compile(r"<[^<>]+>")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")
_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;\r\n]+)")
_CD_FILENAME_QUOTED_RE = re.compile(r'filename\s*=\s*"([^"\r\n]+)"')
_CD_FILENAME_PLAIN_RE = re.compile(r"filename\s*=\s*([^;\r\n]+)")
_SYNC_OPEN_RE = re.compile(r"<sync\b(?P<attrs>[^<>]*)>", re.I)
_START_ATTR_RE = re.compile(r"(?<![A-Za-z0-9_-])start\s*=\s*['\"]?(?P<ms>\d+)['\"]?", re.I)
_P_OPEN_RE = re.compile(r"<p\b(?P<attrs>[^<>]*)>", re.I)
_CLASS_ATTR_RE = re.compile(r"(?<![A-Za-z0-9_-])class\s*=\s*['\"]?(?P<cls>[A-Za-z0-9_-]+)['\"]?", re.I)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_SAMI_END_RE = re.compile(r"</(?:body|sami)>", re.I)
_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_EPISODE_SXXEXX_RE = re.compile(r"(?<![a-z0-9])s0*(?P<season>\d{1,2})[\s._-]{0,3}e0*(?P<episode>\d{1,3})(?!\d)", re.I)
_EPISODE_X_RE = re.compile(r"(?<![a-z0-9])0*(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})(?!\d)", re.I)
_EPISODE_WORDS_RE = re.compile(r"\bseason\s+0*(?P<season>\d{1,2})\s+episode\s+0*(?P<episode>\d{1,3})\b", re.I)


def _verify_gomlab_url(url):
    raw = str(url or "")
    if not raw or raw != raw.strip() or "\\" in raw or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise ValueError("gomlab URL contains disallowed whitespace, backslash, or control characters")
    split = urllib.parse.urlsplit(raw)
    if split.username is not None or split.password is not None or "@" in split.netloc:
        raise ValueError("gomlab URL must not contain credentials")
    host, _, port = split.netloc.lower().partition(":")
    if split.scheme.lower() != "https" or port not in ("", "443"):
        raise ValueError("gomlab URL must target https://www.gomlab.com")
    if (
        not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in ".-" for ch in host)
    ):
        raise ValueError("gomlab URL must target https://www.gomlab.com")
    if host != "gomlab.com" and not host.endswith(".gomlab.com"):
        raise ValueError("gomlab URL must target https://www.gomlab.com")
    return raw


class _GomLabRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            target = _verify_gomlab_url(urllib.parse.urljoin(req.full_url, str(newurl or "")))
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, target)


def parse_search_results(body):
    text = _decode_html(body)
    rows = []
    pos = 0
    while True:
        tr_open = _TR_OPEN_RE.search(text, pos)
        if not tr_open:
            break
        tr_close = _TR_CLOSE_RE.search(text, tr_open.end())
        if not tr_close:
            break
        pos = tr_close.end()
        row_html = text[tr_open.end():tr_close.start()]
        if "subtitle-info" not in row_html:
            continue
        cells = _extract_cells(row_html)
        if len(cells) < 2:
            continue
        category = _strip_tags(cells[0])
        lang_code = _category_to_lang(category)
        anchor = _first_anchor(cells[1])
        if not anchor:
            continue
        href = anchor["href"]
        seq_match = _INTSEQ_RE.search(href)
        if not seq_match:
            continue
        intseq = seq_match.group("id")
        title = _strip_tags(anchor["body"])
        if not title:
            continue
        uploader = _strip_tags(cells[2]) if len(cells) > 2 else None
        downloads = _parse_int(cells[3]) if len(cells) > 3 else None
        date_text = _strip_tags(cells[4]) if len(cells) > 4 else None
        season, episode = _season_episode_from_text(title)
        year = _year_from_text(title)
        rows.append(
            {
                "intseq": intseq,
                "category": category,
                "lang_code": lang_code,
                "title": title,
                "page_url": f"{SUBTITLE_INFO_URL}?intseq={intseq}",
                "download_url": f"{SUBTITLE_DOWNLOAD_URL}?intseq={intseq}",
                "uploader": uploader or None,
                "downloads": downloads,
                "date": date_text or None,
                "season": season,
                "episode": episode,
                "year": year,
            }
        )
    return rows


def convert_sami_to_srt(raw_bytes, preferred_alpha3=None):
    """Convert SAMI (.smi) subtitle bytes into UTF-8 SubRip (.srt) bytes."""
    text = _decode_sami_text(raw_bytes)
    end_marker = _SAMI_END_RE.search(text)
    if end_marker:
        text = text[:end_marker.start()]

    raw_cues = []
    sync_tokens = []
    for match in _SYNC_OPEN_RE.finditer(text):
        start_match = _START_ATTR_RE.search(match.group("attrs"))
        if start_match:
            sync_tokens.append((match.start(), match.end(), int(start_match.group("ms"))))
    if not sync_tokens:
        raise ValueError("gomlab SAMI file contains no SYNC cues")

    for index, (_, seg_start, start_ms) in enumerate(sync_tokens):
        seg_end = sync_tokens[index + 1][0] if index + 1 < len(sync_tokens) else len(text)
        segment = text[seg_start:seg_end]
        p_matches = list(_P_OPEN_RE.finditer(segment))
        if p_matches:
            for p_idx, p_open in enumerate(p_matches):
                p_body_end = p_matches[p_idx + 1].start() if p_idx + 1 < len(p_matches) else len(segment)
                cls_match = _CLASS_ATTR_RE.search(p_open.group("attrs"))
                cls_name = cls_match.group("cls").upper() if cls_match else ""
                cue_text = _clean_sami_segment(segment[p_open.end():p_body_end])
                raw_cues.append((start_ms, cls_name, cue_text))
        else:
            cue_text = _clean_sami_segment(segment)
            raw_cues.append((start_ms, "", cue_text))

    selected_cues = _select_sami_track(raw_cues, preferred_alpha3)
    srt_entries = []
    for index, (start_ms, cue_text) in enumerate(selected_cues):
        if not cue_text:
            continue
        if index + 1 < len(selected_cues):
            next_ms = selected_cues[index + 1][0]
            if next_ms > start_ms:
                end_ms = min(next_ms, start_ms + 10000)
            else:
                end_ms = start_ms + 2500
        else:
            end_ms = start_ms + 3000
        if end_ms <= start_ms:
            end_ms = start_ms + 500
        srt_entries.append((start_ms, end_ms, cue_text))

    if not srt_entries:
        raise ValueError("gomlab SAMI file produced no usable subtitle cues")

    lines = []
    for idx, (start_ms, end_ms, cue_text) in enumerate(srt_entries, start=1):
        lines.append(f"{idx}\n{_format_srt_time(start_ms)} --> {_format_srt_time(end_ms)}\n{cue_text}\n")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _sami_class_to_alpha3(cls_name):
    lowered = (cls_name or "").lower()
    if lowered.startswith(("kr", "ko")):
        return "kor"
    if lowered.startswith("en"):
        return "eng"
    if lowered.startswith(("jp", "ja")):
        return "jpn"
    return None


def _select_sami_track(raw_cues, preferred_alpha3):
    non_empty_classes = {
        cls_name: _sami_class_to_alpha3(cls_name)
        for _, cls_name, cue_text in raw_cues
        if cue_text and cls_name
    }
    known_langs = {lang for lang in non_empty_classes.values() if lang is not None}
    if preferred_alpha3 and known_langs:
        if preferred_alpha3 in known_langs:
            target_classes = {
                cls_name for cls_name, lang in non_empty_classes.items() if lang == preferred_alpha3
            }
            return [(ms, txt) for ms, cls_name, txt in raw_cues if cls_name in target_classes or not cls_name]
        found = ", ".join(sorted(known_langs))
        raise ValueError(
            f"gomlab SAMI file language ({found}) does not match requested {preferred_alpha3}"
        )
    return [(ms, txt) for ms, _, txt in raw_cues]


def _clean_sami_segment(segment):
    cleaned = _BR_RE.sub("\n", segment or "")
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in cleaned.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def _format_srt_time(ms):
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


_SAMI_CHARSET_RE = re.compile(rb"charset\s*=\s*['\"]?([A-Za-z0-9._-]{2,32})", re.IGNORECASE)


def _declared_sami_encoding(raw_bytes):
    match = _SAMI_CHARSET_RE.search((raw_bytes or b"")[:4096])
    if not match:
        return None
    name = match.group(1).decode("ascii", errors="ignore").strip().lower()
    aliases = {
        "ks_c_5601-1987": "cp949",
        "ks_c_5601": "cp949",
        "windows-949": "cp949",
        "x-sjis": "shift_jis",
        "sjis": "shift_jis",
        "shift-jis": "shift_jis",
        "ms932": "cp932",
        "windows-31j": "cp932",
    }
    candidate = aliases.get(name, name)
    try:
        return codecs.lookup(candidate).name
    except LookupError:
        return None


def _decode_sami_text(raw_bytes):
    raw = raw_bytes or b""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    encodings = []
    declared = _declared_sami_encoding(raw)
    if declared:
        encodings.append(declared)
    for encoding in ("utf-8", "cp949", "euc-kr", "shift_jis", "cp1252"):
        if encoding not in encodings:
            encodings.append(encoding)
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def derive_matches(video, item):
    video = video or {}
    matches = []
    if item.get("media_type") == "episode":
        if _title_matches(video.get("series"), item.get("title")):
            matches.append("series")
        season = _safe_int(item.get("season"))
        episode = _safe_int(item.get("episode"))
        req_season = _safe_int(video.get("season"))
        req_episode = _safe_int(video.get("episode"))
        if season is not None and req_season is not None and season == req_season:
            matches.append("season")
        if episode is not None and req_episode is not None and episode == req_episode:
            matches.append("episode")
    else:
        if _title_matches(video.get("title"), item.get("title")):
            matches.append("title")
        req_year = _safe_int(video.get("year"))
        item_year = _safe_int(item.get("year"))
        if req_year is not None and item_year is not None and req_year == item_year:
            matches.append("year")
    release_text = _normalize_release(item.get("title") or "")
    for match_name, key in (("release_group", "release_group"), ("source", "source"), ("resolution", "resolution")):
        value = _normalize_release(video.get(key))
        if value and value in release_text:
            matches.append(match_name)
    return matches


class GomLabProvider:
    def __init__(self):
        self._cookie_jar = CookieJar()
        self._opener = urllib.request.build_opener(
            _GomLabRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._cookie_jar),
        )

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, max_bytes=MAX_PAGE_BYTES):
        safe_url = _verify_gomlab_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ko;q=0.8,ja;q=0.7",
            "Connection": "keep-alive",
        }
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(safe_url, headers=headers)
        with self._opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError("gomlab response exceeded size limit")
            cd = response.headers.get("Content-Disposition") or ""
            return body, cd

    def search(self, video, languages, config):
        video = dict(video or {})
        requested = _requested_languages(languages)
        if not requested:
            return []

        if video.get("kind") == "episode":
            season = _safe_int(video.get("season"))
            episode = _safe_int(video.get("episode"))
            if not video.get("series") or season is None or episode is None:
                return []
            media_type = "episode"
            queries = [
                f"{video['series']} S{season:02d}E{episode:02d}",
                str(video["series"]),
            ]
        elif video.get("kind") == "movie":
            if not video.get("title"):
                return []
            media_type = "movie"
            queries = [str(video["title"])]
        else:
            return []

        results = []
        seen = set()
        config = dict(config or {})
        for alpha3, variants in requested.items():
            prefaces = [ALPHA3_TO_PREFACE[alpha3]]
            if alpha3 in ("kor", "eng"):
                prefaces.append("multi")

            matched_for_lang = 0
            for preface in prefaces:
                if preface == "multi" and matched_for_lang >= 5:
                    continue
                for query in queries:
                    _sleep(config)
                    search_url = _build_search_url(query, preface)
                    body, _ = self._http_get(search_url, referer=SUBTITLE_LIST_URL, max_bytes=MAX_PAGE_BYTES)
                    rows = parse_search_results(body)
                    for row in rows[:20]:
                        if not _row_matches_language(row, alpha3):
                            continue
                        if not _row_matches_video(row, video, media_type):
                            continue
                        for variant in variants:
                            if not _variant_matches_title(variant, row["title"]):
                                continue
                            key = (row["intseq"], _language_variant_key(variant))
                            if key in seen:
                                continue
                            seen.add(key)
                            item = {**row, "media_type": media_type, "language": variant}
                            results.append(self._result(video, item))
                            matched_for_lang += 1
                    if matched_for_lang >= 5:
                        break
        return sorted(results, key=lambda item: item["score"], reverse=True)

    def _result(self, video, item):
        language = item["language"]
        alpha3 = language["alpha3"]
        language_key = ":".join(str(value) for value in _language_variant_key(language))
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
        ):
            if match_name in matches:
                score += points
        if item.get("lang_code") == alpha3:
            score += 3

        season = item.get("season")
        episode = item.get("episode")
        if item.get("media_type") == "episode":
            if season is None:
                season = video.get("season")
            if episode is None:
                episode = video.get("episode")

        release_name = item["title"]
        payload = {
            "provider": PROVIDER_ID,
            "schema": 1,
            "intseq": item["intseq"],
            "download_url": item["download_url"],
            "page_url": item["page_url"],
            "filename": release_name,
            "title": item["title"],
            "year": item.get("year"),
            "season": season,
            "episode": episode,
            "language": alpha3,
            "forced": bool(language.get("forced")),
            "hi": bool(language.get("hi")),
            "release_info": release_name,
        }
        return {
            "provider": PROVIDER_ID,
            "id": f"gomlab-{hashlib.sha1((item['intseq'] + ':' + language_key).encode('utf-8')).hexdigest()[:16]}",
            "language": {
                "alpha3": alpha3,
                "alpha2": SUPPORTED_LANGUAGES[alpha3],
                "hi": bool(language.get("hi")),
                "forced": bool(language.get("forced")),
            },
            "release_info": release_name,
            "filename": release_name,
            "matches": matches,
            "score": min(score, 100),
            "score_without_hash": min(score, 100),
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": False,
            "hearing_impaired": bool(language.get("hi")),
            "page_link": item["page_url"],
            "display": {
                "source": "gomlab.com",
                "title": item["title"],
                "release": release_name,
                "uploader": item.get("uploader"),
            },
            "provider_payload": payload,
        }

    def download(self, provider_payload, language, config):
        del config
        payload = dict(provider_payload or {})
        preferred_alpha3 = payload.get("language")
        if isinstance(language, dict):
            req_alpha3 = _alpha3_for_language(language)
            if req_alpha3 in SUPPORTED_LANGUAGES:
                preferred_alpha3 = req_alpha3
        url = payload.get("download_url")
        if not url and payload.get("intseq"):
            url = f"{SUBTITLE_DOWNLOAD_URL}?intseq={payload['intseq']}"
        if not url:
            raise ValueError("gomlab download requires download_url or intseq")
        safe_url = _verify_gomlab_url(url)
        referer = payload.get("page_url") or SUBTITLE_LIST_URL
        body, content_disposition = self._http_get(safe_url, referer=referer, max_bytes=MAX_ARCHIVE_BYTES)
        cd_filename = _filename_from_content_disposition(content_disposition)
        return _download_payload(body, {**payload, "cd_filename": cd_filename, "language": preferred_alpha3})


def _download_payload(body, payload):
    payload = payload or {}
    if not body or not body.strip():
        raise ValueError(f"gomlab empty download for {payload.get('download_url')}")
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

    filename = payload.get("cd_filename") or payload.get("filename") or ""
    if _is_sami_body(body) or filename.lower().endswith(".smi"):
        srt_bytes = convert_sami_to_srt(body, preferred_alpha3=payload.get("language"))
        return _content_payload(srt_bytes, "srt")

    if _is_html_body(body):
        raise ValueError(f"gomlab returned an HTML/error page for {payload.get('download_url')}")

    subtitle_format = _detect_subtitle_format(body, filename)
    return _content_payload(_normalize_line_endings(body), subtitle_format)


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


def _detect_subtitle_format(body, filename):
    lowered = (filename or "").lower()
    for ext in (".srt", ".ass", ".ssa", ".sub", ".vtt"):
        if lowered.endswith(ext):
            return ext[1:]
    head = (body or b"")[:256].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"[Script Info]") or head.startswith(b"[script info]"):
        return "ass"
    if head.startswith(b"WEBVTT"):
        return "vtt"
    return "srt"


def _is_sami_body(body):
    if not body:
        return False
    sample = body[:1024]
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        sample_text = sample.decode("utf-16", errors="ignore").lstrip().lower()
    else:
        sample_text = sample.lstrip(b"\xef\xbb\xbf \t\r\n").decode("ascii", errors="ignore").lower()
    return sample_text.startswith("<sami") or "<sync " in sample_text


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
            and name.lower().endswith((".srt", ".ass", ".ssa", ".sub", ".vtt"))
            and not os.path.basename(name).startswith(".")
        ]
    if not members:
        return None
    want_forced = bool(payload.get("forced"))
    eligible = [name for name in members if _entry_flags(name)[0] == want_forced]
    if not eligible:
        raise ValueError("gomlab archive contains no subtitle matching requested forced variant")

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
            raise ValueError(f"gomlab archive contains no subtitle matching S{season:02d}E{episode:02d}")
        if len(non_conflicting) == 1 and len(non_conflicting) < len(members):
            return non_conflicting[0]
        return None
    if len(eligible) == 1 and len(eligible) < len(members):
        return eligible[0]
    return None


def _member_episode_compatible(name, season, episode):
    found_s, found_e = _season_episode_from_text(name)
    if found_s is None or found_e is None:
        return True
    return found_s == season and found_e == episode


def _member_has_episode(name, season, episode):
    text = (name or "").lower()
    return bool(
        re.search(rf"(?<![a-z0-9])s0*{season}[\s._-]*e0*{episode}(?!\d)", text)
        or re.search(rf"(?<!\d){season}x0*{episode}(?!\d)", text)
    )


def _build_search_url(query, preface):
    params = urllib.parse.urlencode({"preface": preface, "keyword": query})
    return f"{SUBTITLE_LIST_URL}?{params}"


def _extract_cells(row_html):
    cells = []
    pos = 0
    while True:
        td_open = _TD_OPEN_RE.search(row_html, pos)
        if not td_open:
            break
        td_close = _TD_CLOSE_RE.search(row_html, td_open.end())
        if not td_close:
            break
        cells.append(row_html[td_open.end():td_close.start()])
        pos = td_close.end()
    return cells


def _first_anchor(fragment):
    a_open = _ANCHOR_OPEN_RE.search(fragment or "")
    if not a_open:
        return None
    a_close = _ANCHOR_CLOSE_RE.search(fragment, a_open.end())
    if not a_close:
        return None
    href_match = _HREF_RE.search(a_open.group("attrs"))
    if not href_match:
        return None
    return {
        "href": html.unescape(href_match.group("href")),
        "body": fragment[a_open.end():a_close.start()],
    }


def _category_to_lang(category):
    return CATEGORY_TO_ALPHA3.get((category or "").strip().lower())


def _row_matches_language(row, alpha3):
    lang_code = row.get("lang_code")
    if lang_code == alpha3:
        return True
    if lang_code != "multi":
        return False
    title = row.get("title") or ""
    normalized = _normalize(title)
    if alpha3 == "kor":
        if "english" in normalized and not _HANGUL_RE.search(title) and "kor" not in normalized:
            return False
        return True
    if alpha3 == "eng":
        if _HANGUL_RE.search(title) and "eng" not in normalized and "english" not in normalized:
            return False
        return True
    if alpha3 == "jpn":
        return bool(_KANA_RE.search(title) or "jpn" in normalized or "japanese" in normalized)
    return False


def _row_matches_video(row, video, media_type):
    title = row.get("title") or ""
    if media_type == "movie":
        if not _title_matches(video.get("title"), title):
            return False
        if row.get("season") is not None and row.get("episode") is not None:
            return False
        req_year = _safe_int(video.get("year"))
        row_year = _safe_int(row.get("year"))
        if req_year is not None and row_year is not None:
            if abs(req_year - row_year) > 1:
                return False
        return True
    if not _title_matches(video.get("series"), title):
        return False
    season = _safe_int(row.get("season"))
    episode = _safe_int(row.get("episode"))
    req_season = _safe_int(video.get("season"))
    req_episode = _safe_int(video.get("episode"))
    if season is None or episode is None or req_season is None or req_episode is None:
        return False
    return season == req_season and episode == req_episode


def _season_episode_from_text(value):
    text = str(value or "")
    for pattern in (_EPISODE_SXXEXX_RE, _EPISODE_X_RE, _EPISODE_WORDS_RE):
        match = pattern.search(text)
        if match:
            return int(match.group("season")), int(match.group("episode"))
    return None, None


def _year_from_text(value):
    match = _YEAR_RE.search(str(value or ""))
    return int(match.group(1)) if match else None


def _entry_flags(text):
    normalized = _normalize_release(text)
    forced = bool(re.search(r"(?:^|\.)forced(?:\.|$)", normalized))
    hi = bool(re.search(r"(?:^|\.)(?:hi|sdh|cc)(?:\.|$)", normalized))
    return forced, hi


def _variant_matches_title(variant, title):
    forced, hi = _entry_flags(title)
    if bool(variant.get("forced")) != forced:
        return False
    if bool(variant.get("hi")) != hi:
        return False
    return True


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


def _language_variant_key(language):
    return (language["alpha3"], bool(language.get("hi")), bool(language.get("forced")))


def _filename_from_content_disposition(header_value):
    value = str(header_value or "")
    star = _CD_FILENAME_STAR_RE.search(value)
    if star:
        return os.path.basename(urllib.parse.unquote(star.group(1).strip()))
    quoted = _CD_FILENAME_QUOTED_RE.search(value)
    if quoted:
        return os.path.basename(quoted.group(1).strip())
    plain = _CD_FILENAME_PLAIN_RE.search(value)
    if plain:
        return os.path.basename(plain.group(1).strip().strip('"'))
    return ""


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


def _parse_int(value):
    digits = re.sub(r"[^0-9]", "", _strip_tags(value))
    return int(digits) if digits else None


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
    for encoding in ("utf-8-sig", "utf-8", "cp949", "latin-1"):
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
