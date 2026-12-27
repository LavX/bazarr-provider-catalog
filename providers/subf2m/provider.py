"""SubF2M provider for the Bazarr+ Provider Hub catalog."""

import base64
import hashlib
import html
import io
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import ua_generator
from ua_generator.options import Options

logger = logging.getLogger(__name__)


def _new_user_agent():
    return ua_generator.generate(device="desktop", options=Options(latest_versions=True)).text


PROVIDER_ID = "subf2m"
BASE_URL = "https://subf2m.co"
HTTP_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_TITLE_PATHS = 3
MAX_TITLE_QUERIES = 4
MAX_SLUG_CANDIDATES = 4
MAX_RESULTS = 30
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BazarrProviderHub"
)

SEASON_WORDS = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
}

LANGUAGES = {
    "ara": {"alpha2": "ar", "path": "arabic", "name": "Arabic"},
    "ben": {"alpha2": "bn", "path": "bengali", "name": "Bengali"},
    "bul": {"alpha2": "bg", "path": "bulgarian", "name": "Bulgarian"},
    "ces": {"alpha2": "cs", "path": "czech", "name": "Czech"},
    "dan": {"alpha2": "da", "path": "danish", "name": "Danish"},
    "deu": {"alpha2": "de", "path": "german", "name": "German"},
    "ell": {"alpha2": "el", "path": "greek", "name": "Greek"},
    "eng": {"alpha2": "en", "path": "english", "name": "English"},
    "fas": {"alpha2": "fa", "path": "farsi_persian", "name": "Farsi/Persian"},
    "fin": {"alpha2": "fi", "path": "finnish", "name": "Finnish"},
    "fra": {"alpha2": "fr", "path": "french", "name": "French"},
    "heb": {"alpha2": "he", "path": "hebrew", "name": "Hebrew"},
    "hrv": {"alpha2": "hr", "path": "croatian", "name": "Croatian"},
    "hun": {"alpha2": "hu", "path": "hungarian", "name": "Hungarian"},
    "ind": {"alpha2": "id", "path": "indonesian", "name": "Indonesian"},
    "isl": {"alpha2": "is", "path": "icelandic", "name": "Icelandic"},
    "ita": {"alpha2": "it", "path": "italian", "name": "Italian"},
    "jpn": {"alpha2": "ja", "path": "japanese", "name": "Japanese"},
    "mkd": {"alpha2": "mk", "path": "macedonian", "name": "Macedonian"},
    "msa": {"alpha2": "ms", "path": "malay", "name": "Malay"},
    "nld": {"alpha2": "nl", "path": "dutch", "name": "Dutch"},
    "nor": {"alpha2": "no", "path": "norwegian", "name": "Norwegian"},
    "pol": {"alpha2": "pl", "path": "polish", "name": "Polish"},
    "por": {"alpha2": "pt", "path": "portuguese", "name": "Portuguese"},
    "ron": {"alpha2": "ro", "path": "romanian", "name": "Romanian"},
    "rus": {"alpha2": "ru", "path": "russian", "name": "Russian"},
    "spa": {"alpha2": "es", "path": "spanish", "name": "Spanish"},
    "srp": {"alpha2": "sr", "path": "serbian", "name": "Serbian"},
    "swe": {"alpha2": "sv", "path": "swedish", "name": "Swedish"},
    "tha": {"alpha2": "th", "path": "thai", "name": "Thai"},
    "tur": {"alpha2": "tr", "path": "turkish", "name": "Turkish"},
    "vie": {"alpha2": "vi", "path": "vietnamese", "name": "Vietnamese"},
}

ALIAS_ALPHA3 = {
    "cze": "ces",
    "dut": "nld",
    "fre": "fra",
    "ger": "deu",
    "gre": "ell",
    "ice": "isl",
    "may": "msa",
    "per": "fas",
    "rum": "ron",
}

_SEARCH_LINK_RE = re.compile(
    rb"<div\b[^>]*class=['\"][^'\"]*\btitle\b[^'\"]*['\"][^>]*>\s*"
    rb"<a\b[^>]*href=['\"](?P<href>/subtitles/[^'\"]+)['\"][^>]*>(?P<title>.*?)</a>",
    re.I | re.S,
)
_ITEM_START_RE = re.compile(
    rb"<li\b[^>]*class=['\"][^'\"]*\bitem\b[^'\"]*['\"][^>]*>",
    re.I | re.S,
)
_SCROLLLIST_RE = re.compile(
    rb"<ul\b[^>]*class=['\"][^'\"]*\bscrolllist\b[^'\"]*['\"][^>]*>(?P<body>.*?)</ul>",
    re.I | re.S,
)
_LI_RE = re.compile(rb"<li\b[^>]*>(?P<body>.*?)</li>", re.I | re.S)
_COMMENT_DIV_RE = re.compile(
    rb"<div\b[^<>]*class=['\"][^'\"<>]*\bcomment-col\b[^'\"<>]*['\"][^<>]*>",
    re.I,
)
_P_OPEN_RE = re.compile(rb"<p\b[^<>]*>", re.I)
_P_CLOSE_RE = re.compile(rb"</p\s*>", re.I)
_DOWNLOAD_LINK_RE = re.compile(
    rb"<a\b(?=[^>]*class=['\"][^'\"]*\bdownload\b)(?=[^>]*href=['\"](?P<href>[^'\"]+)['\"])[^>]*>",
    re.I | re.S,
)
_DOWNLOAD_BUTTON_RE = re.compile(
    rb"<a\b(?=[^>]*id=['\"]downloadButton['\"])(?=[^>]*href=['\"](?P<href>[^'\"]+)['\"])[^>]*>",
    re.I | re.S,
)
_IMDB_RE = re.compile(rb"imdb\.com/title/(?P<imdb>tt\d+)", re.I)
_PAGE_TITLE_RE = re.compile(rb"<title\b[^>]*>(?P<title>.*?)</title\s*>", re.I | re.S)
_YEAR_RE = re.compile(r"\((\d{4})\)")
_SXXEYY_RE = re.compile(r"\bs0*(?P<season>\d{1,2})\s*e0*(?P<episode>\d{1,3})\b", re.I)
_XX_YY_RE = re.compile(r"\b0*(?P<season>\d{1,2})x0*(?P<episode>\d{1,3})\b", re.I)
_SPECIAL_EPISODE_RE = re.compile(
    r"\b(?:season|s)\s*0*(?P<season>\d{1,2})\s*[-]\s*0*(?P<episode>\d{1,3})\b",
    re.I,
)
_SEASON_NUMBER_RE = re.compile(r"\b(?:season|series|s)\s*0*(?P<season>\d{1,2})\b", re.I)
_COMPLETE_SEASON_RE = re.compile(
    r"\bcomplete[\W_]+(?:season|series)[\W_]+0*(?P<season>\d{1,2})\b|\bs0*(?P<s_only>\d{1,2})\b",
    re.I,
)
_TAG_RE = re.compile(rb"<[^>]+>")
_WS_BYTES_RE = re.compile(rb"\s+")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)


def parse_search_results(body):
    rows = []
    seen = set()
    for match in _SEARCH_LINK_RE.finditer(body or b""):
        path = html.unescape(_decode(match.group("href")))
        if path in seen:
            continue
        seen.add(path)
        title = _strip_tags(match.group("title"))
        rows.append(
            {
                "path": path,
                "url": urllib.parse.urljoin(BASE_URL, path),
                "title": title,
                "year": _year_from_text(title),
                "season": _season_from_title(title),
                "index": len(rows),
            }
        )
    return rows


def parse_page_title(body):
    """The title a subtitle page names, taken from its ``<title>`` text."""
    match = _PAGE_TITLE_RE.search(body or b"")
    if not match:
        return ""
    title = _strip_tags(match.group("title"))
    prefix = "subtitles for "
    if title.lower().startswith(prefix):
        title = title[len(prefix):].strip()
    return title


def _video_titles(video):
    video = video or {}
    if video.get("kind") == "episode":
        primary = _coerce_text(video.get("series"))
        extras = video.get("alternative_series")
    else:
        primary = _coerce_text(video.get("title"))
        extras = video.get("alternative_titles")
    seen = set()
    titles = []
    if primary:
        titles.append(primary)
        seen.add(_normalize(primary))
    if isinstance(extras, (list, tuple, set)):
        alt_list = []
        for entry in extras:
            text = _coerce_text(entry)
            norm = _normalize(text)
            if text and norm and norm not in seen:
                seen.add(norm)
                alt_list.append(text)
        alt_list.sort(key=lambda text: 0 if any(ch.isascii() and ch.isalpha() for ch in text) else 1)
        titles.extend(alt_list)
    return titles


def _best_title_match_score(wanted_titles, candidate_title, all_tokens_bonus):
    candidate_tokens = set(_tokens(candidate_title))
    best = 0
    for wanted in wanted_titles:
        score = _similarity_score(wanted, candidate_title)
        wanted_tokens = set(_tokens(wanted))
        if wanted_tokens and all(token in candidate_tokens for token in wanted_tokens):
            score += all_tokens_bonus
        if score > best:
            best = score
    return best


def rank_movie_paths(video, rows):
    wanted_titles = _video_titles(video)
    wanted_year = _safe_int((video or {}).get("year"))
    ranked = []
    for row in rows or []:
        if wanted_year is not None and row.get("year") is not None and row["year"] != wanted_year:
            continue
        title = _title_without_year(row.get("title"))
        score = _best_title_match_score(wanted_titles, title, 40)
        if score == 0:
            continue
        if wanted_year is not None and row.get("year") == wanted_year:
            score += 30
        ranked.append((score, row.get("index", 0), row))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [row for _score, _index, row in ranked[:MAX_TITLE_PATHS]]


def rank_imdb_paths(rows):
    ordered = sorted(rows or [], key=lambda row: row.get("index", 0))
    return ordered[:MAX_TITLE_PATHS]


def rank_episode_paths(video, rows):
    wanted_titles = _video_titles(video)
    wanted_year = _safe_int((video or {}).get("year"))
    wanted_season = _safe_int((video or {}).get("season"))
    ranked = []
    for row in rows or []:
        if wanted_year is not None and row.get("year") is not None and row["year"] != wanted_year:
            continue
        title = _series_title_without_season(row.get("title"))
        score = _best_title_match_score(wanted_titles, title, 50)
        if score == 0:
            continue
        if wanted_season is not None and row.get("season") == wanted_season:
            score += 35
        if wanted_year is not None and row.get("year") == wanted_year:
            score += 15
        ranked.append((score, row.get("index", 0), row))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [row for _score, _index, row in ranked[:MAX_TITLE_PATHS]]


def parse_subtitle_page(body, alpha3, video, require_imdb=False):
    if require_imdb and not _imdb_confirmed(body, video):
        return []
    if not _imdb_matches(body, video):
        return []
    imdb_matched = _imdb_confirmed(body, video)
    rows = []
    for item in _iter_item_blocks(body or b""):
        row = _parse_item(item, alpha3, video, imdb_matched=imdb_matched)
        if row is not None:
            rows.append(row)
    return rows


def parse_download_url(body, page_url):
    match = _DOWNLOAD_BUTTON_RE.search(body or b"")
    if not match:
        raise ValueError(f"subf2m download button was not found: {page_url}")
    return urllib.parse.urljoin(page_url, html.unescape(_decode(match.group("href"))))


def _require_subf2m_url(url, allow_cdn=False):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("subf2m URL must use https://subf2m.co") from exc
    host = (parts.hostname or "").lower()
    allowed_host = host == "subf2m.co" or host.endswith(".subf2m.co") or (
        allow_cdn and (host == "isubcdn.com" or host.endswith(".isubcdn.com"))
    )
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or not allowed_host
    ):
        raise ValueError("subf2m URL must use https://subf2m.co")
    return str(url)


class _SubF2MRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects within subf2m.co and to isubcdn.com on downloads."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        orig = urllib.parse.urlsplit(req.full_url)
        orig_host = (orig.hostname or "").lower()
        allow_cdn = (
            "/download" in orig.path.lower()
            or orig_host == "isubcdn.com"
            or orig_host.endswith(".isubcdn.com")
        )
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            _require_subf2m_url(resolved, allow_cdn=allow_cdn)
        except Exception:
            if fp is not None:
                fp.close()
            raise
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None:
            dest = urllib.parse.urlsplit(resolved)
            if (orig.scheme.lower(), orig_host, orig.port or 443) != (
                dest.scheme.lower(),
                (dest.hostname or "").lower(),
                dest.port or 443,
            ):
                for hdr_map in (redirected.headers, redirected.unredirected_hdrs):
                    for key in [
                        k for k in list(hdr_map)
                        if k.lower() in {"cookie", "authorization", "proxy-authorization"}
                    ]:
                        del hdr_map[key]
        return redirected


class SubF2MProvider:
    def __init__(self):
        self._user_agent = _new_user_agent()
        self._opener = urllib.request.build_opener(_SubF2MRedirectHandler())

    def search(self, video, languages, config):
        video = dict(video or {})
        if video.get("kind") not in {"movie", "episode"}:
            return []
        requested = _requested_languages(languages)
        if not requested:
            return []
        results = []
        seen = set()
        search_errors = []
        queries = [(query, False) for query in build_queries(video)]
        if video.get("kind") == "movie":
            imdb_id = _coerce_text(video.get("imdb_id"))
            if imdb_id and re.fullmatch(r"tt\d+", imdb_id, re.IGNORECASE):
                imdb_query = imdb_id.lower()
                matching_query = next(
                    (index for index, (query, _is_imdb_fallback) in enumerate(queries) if query.lower() == imdb_query),
                    None,
                )
                if matching_query is None:
                    queries.append((imdb_query, True))
                else:
                    queries[matching_query] = (queries[matching_query][0], True)
        for query, is_imdb_fallback in queries:
            _sleep(config)
            search_url = f"{BASE_URL}/subtitles/searchbytitle?query={urllib.parse.quote(query, safe='')}&l="
            try:
                search_body = self._http_get(search_url, config=config)
            except (urllib.error.HTTPError, urllib.error.URLError) as error:
                # This query could not reach the search endpoint. The remaining
                # queries still get their chance, and the first failure is
                # remembered: when every query fails, the title can still be
                # resolved directly through its slug, and the original error
                # stands when that also comes back empty.
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                search_errors.append(error)
                continue
            rows = parse_search_results(search_body)
            if video.get("kind") == "episode":
                paths = rank_episode_paths(video, rows)
            elif is_imdb_fallback:
                paths = rank_imdb_paths(rows)
            else:
                paths = rank_movie_paths(video, rows)
            for path in paths:
                for language in requested:
                    _sleep(config)
                    page_url = f"{BASE_URL}{path['path']}/{language['path']}"
                    try:
                        page_body = self._http_get(page_url, referer=search_url, config=config)
                    except urllib.error.HTTPError as error:
                        error.close()
                        if error.code in {403, 404}:
                            continue
                        raise
                    for row in parse_subtitle_page(
                        page_body,
                        language["alpha3"],
                        video,
                        require_imdb=is_imdb_fallback,
                    ):
                        if not _row_matches_language(row, language):
                            continue
                        key = (row["subtitle_id"], row["language"])
                        if key in seen:
                            continue
                        seen.add(key)
                        results.append(self._result(video, path, row, language))
                        if len(results) >= MAX_RESULTS:
                            return _sort_results(results)
                if results:
                    return _sort_results(results)
            if results:
                return _sort_results(results)
        if search_errors and len(search_errors) == len(queries):
            # The search endpoint answered none of the queries, which has
            # happened while the rest of the site stayed up. Resolve the title
            # straight through its slug instead of failing the whole search.
            return self._search_by_slug(video, requested, search_errors[0], seen, config)
        return _sort_results(results)

    def _search_by_slug(self, video, requested, original_error, seen, config):
        """Resolve the title directly through its slug when search is unavailable.

        Rows are accepted only from a page that parses subtitle rows and
        passes a positive identity check, because the site also serves
        auto-generated placeholder pages under slugs adjacent to the real
        entry. A slug whose language pages all answer nothing is settled
        through its base page once its languages had their chance: when that
        page proves the entry, the site carries the title and simply has no
        subtitles for the wanted languages, so the search answers empty
        rather than reporting the search endpoint's failure. Every candidate
        keeps its turn even after one resolves, so rows a later slug carries
        are still found. When no candidate resolves, the original search
        error stands, so the host's throttle keeps its meaning.
        """
        results = []
        resolved = False
        try:
            for slug in slug_candidates(video):
                slug_confirmed = False
                for language in requested:
                    _sleep(config)
                    page_url = f"{BASE_URL}/subtitles/{slug}/{language['path']}"
                    try:
                        page_body = self._http_get(page_url, referer=BASE_URL, config=config)
                    except urllib.error.HTTPError as error:
                        error.close()
                        if error.code in {403, 404}:
                            continue
                        raise
                    rows = parse_subtitle_page(page_body, language["alpha3"], video)
                    if not rows or not _page_identity_confirmed(page_body, video):
                        continue
                    slug_confirmed = True
                    resolved = True
                    path = {
                        "path": f"/subtitles/{slug}",
                        "url": page_url,
                        "title": parse_page_title(page_body)
                        or _coerce_text(video.get("title") or video.get("series")),
                    }
                    for row in rows:
                        if not _row_matches_language(row, language):
                            continue
                        key = (row["subtitle_id"], row["language"])
                        if key in seen:
                            continue
                        seen.add(key)
                        results.append(self._result(video, path, row, language))
                        if len(results) >= MAX_RESULTS:
                            return _sort_results(results)
                if results:
                    return _sort_results(results)
                if not slug_confirmed:
                    # None of this slug's language pages answered with rows
                    # the identity check accepts: 404s, 403s, or pages that
                    # parsed no rows. The base page decides whether the site
                    # carries the title under this slug without subtitles in
                    # the wanted languages, or does not carry it at all. It
                    # waits until the language pages had their chance, so it
                    # cannot preempt a language that would still answer, and
                    # one base request per unresolved slug bounds the cost.
                    _sleep(config)
                    base_body = None
                    try:
                        base_body = self._http_get(
                            f"{BASE_URL}/subtitles/{slug}", referer=BASE_URL, config=config
                        )
                    except urllib.error.HTTPError as error:
                        error.close()
                        if error.code not in {403, 404}:
                            raise
                    if base_body is not None and _base_page_identity_confirmed(base_body, video):
                        resolved = True
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            # The slug pages could not be reached either, so the site as a
            # whole is unavailable and the original failure is the one to
            # report and throttle on.
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            raise original_error
        if results:
            return _sort_results(results)
        if resolved:
            # Some page proved the title is on the site, so the wanted
            # languages have no subtitles there that survived the requested
            # filters. That is an answer, not a provider failure, and
            # reporting the original error would throttle a site that
            # answered every request.
            return []
        raise original_error

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        page_url = payload.get("page_url")
        if not page_url:
            raise ValueError("subf2m download requires page_url")
        _sleep(config)
        detail_body = self._http_get(page_url, referer=BASE_URL, config=config)
        download_url = parse_download_url(detail_body, page_url)
        _sleep(config)
        body = self._http_get(download_url, referer=page_url, config=config)
        payload.setdefault("download_url", download_url)
        return build_download_payload(body, payload)

    def _http_get(self, url, timeout=HTTP_TIMEOUT_SECONDS, referer=None, config=None):
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
        is_cdn = host == "isubcdn.com" or host.endswith(".isubcdn.com")
        url = _require_subf2m_url(url, allow_cdn=is_cdn and bool(referer))
        config = dict(config or {})
        headers = {
            "User-Agent": _user_agent(config, self._user_agent),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if referer and not is_cdn:
            headers["Referer"] = referer
        if config.get("verify_ssl") is False:
            logger.warning("subf2m verify_ssl=False is ignored; TLS certificate verification is always enforced")
        last_error = None
        for attempt in range(3):
            request = urllib.request.Request(url, headers=headers)
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    try:
                        body = response.read(MAX_RESPONSE_BYTES + 1)
                    except TypeError:
                        body = response.read()
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError("subf2m response exceeded maximum size")
                    return body
            except urllib.error.HTTPError as error:
                last_error = error
                error.close()
                if error.code not in {404, 503} or attempt == 2:
                    raise
                time.sleep(3)
        if last_error is not None:
            raise last_error
        return b""

    def _result(self, video, path, row, language):
        candidate = f"{path.get('title') or ''} {row['release_info']}"
        matches = derive_matches(video, candidate, imdb_matched=row.get("imdb_matched"), season_pack=row.get("season_pack"))
        score = 95 if "episode" in matches or "year" in matches else 85
        filename = f"subf2m.{_slug(row['release_info'])}.{language['alpha2']}.{row['subtitle_id']}.zip"
        hearing_impaired = bool(row.get("hearing_impaired"))
        forced = bool(row.get("forced"))
        language_block = {
            "alpha3": row["language"],
            "alpha2": language["alpha2"],
            "hi": hearing_impaired,
            "forced": forced,
        }
        country_alpha2 = _country_alpha2_for_path(language.get("path"))
        if country_alpha2:
            language_block["country_alpha2"] = country_alpha2
        return {
            "provider": PROVIDER_ID,
            "id": f"subf2m-{row['subtitle_id']}-{row['language']}",
            "language": language_block,
            "release_info": row["release_info"],
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": True,
            "hearing_impaired": hearing_impaired,
            "page_link": row["page_url"],
            "display": {
                "source": "subf2m",
                "title": path.get("title"),
                "release": row["release_info"],
                "comment": row.get("comment"),
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "subtitle_id": row["subtitle_id"],
                "page_url": row["page_url"],
                "filename": filename,
                "language": row["language"],
                "language_path": language["path"],
                "country_alpha2": country_alpha2,
                "hi": hearing_impaired,
                "forced": forced,
                "season": _safe_int(video.get("season")),
                "episode": _safe_int(video.get("episode")),
            },
        }


def build_queries(video):
    video = video or {}
    titles = _video_titles(video)
    if not titles:
        return []
    if video.get("kind") == "episode":
        return titles[:MAX_TITLE_QUERIES]
    queries = []
    for title in titles:
        queries.append(title)
        if ":" in title:
            queries.append(title.split(":", 1)[0].strip())
    return _dedupe(queries)[:MAX_TITLE_QUERIES]


def slug_candidates(video):
    """Bounded title slug guesses, used when the search endpoint is unavailable.

    The same title variants the search itself would query feed the guesses,
    with the year as a suffix first: the site names some entries after its
    own short title ("Dune", not "Dune: Part One"), while entries added
    since 2026 carry the year. Every guess stays a guess: callers must
    confirm a page's identity before trusting its rows.
    """
    video = video or {}
    year = _safe_int(video.get("year"))
    candidates = []
    for query in build_queries(video):
        if year is not None:
            candidates.append(_slug(f"{query} {year}"))
        candidates.append(_slug(query))
    return _dedupe(candidates)[:MAX_SLUG_CANDIDATES]


def derive_matches(video, candidate_title, imdb_matched=False, season_pack=False):
    video = video or {}
    candidate_tokens = set(_tokens(candidate_title))
    wanted_titles = _video_titles(video)
    title_matched = bool(imdb_matched) or any(
        tokens and all(token in candidate_tokens for token in tokens)
        for tokens in (_tokens(item) for item in wanted_titles)
    )
    matches = []
    if video.get("kind") == "episode":
        if title_matched:
            matches.append("series")
        season = _safe_int(video.get("season"))
        episode = _safe_int(video.get("episode"))
        if season is not None and (season_pack or _text_has_season(candidate_title, season)):
            matches.append("season")
        if episode is not None and _text_has_episode(candidate_title, season, episode):
            matches.append("episode")
        year = _safe_int(video.get("year"))
        if year is not None and str(year) in candidate_tokens:
            matches.append("year")
    else:
        if title_matched:
            matches.append("title")
        year = _safe_int(video.get("year"))
        if year is not None and str(year) in candidate_tokens:
            matches.append("year")
    if imdb_matched:
        matches.append("imdb_id")
    return matches


def build_download_payload(body, payload=None):
    payload = payload or {}
    if not body or _is_html_body(body):
        raise ValueError(f"subf2m returned an empty or HTML body for {payload.get('page_url')}")
    if zipfile.is_zipfile(io.BytesIO(body)):
        # Host-side extraction (Provider Hub v1.1+): hand back the raw archive. The zip can
        # be listed cheaply with stdlib zipfile, so pick the member here; the host extracts
        # and detects the encoding via Subtitle.normalize().
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            member = select_subtitle_file(archive.namelist(), payload)
        if member is not None:
            return _archive_payload(body, member=member)
        return _archive_payload(
            body,
            episode=_non_negative_int(payload.get("episode")),
            season=_non_negative_int(payload.get("season")),
        )
    if _is_rar_archive(body) or _is_7z_archive(body):
        # rar/7z cannot be listed with the stdlib, so let the host pick by guessit.
        return _archive_payload(
            body,
            episode=_non_negative_int(payload.get("episode")),
            season=_non_negative_int(payload.get("season")),
        )
    # Direct, non-archive subtitle body.
    extension = _subtitle_extension(payload.get("filename", "")) or "srt"
    return _content_payload(body, extension)


def select_subtitle_file(names, payload=None):
    payload = payload or {}
    subtitles = []
    for name in names:
        norm = str(name or "").replace("\\", "/")
        parts = norm.split("/")
        base = parts[-1]
        if (
            norm.endswith("/")
            or any(part.lower() == "__macosx" for part in parts)
            or base.startswith(".")
            or not _subtitle_extension(base)
        ):
            continue
        subtitles.append(name)
    if not subtitles:
        raise ValueError("subf2m archive contains no supported subtitle files")
    want_forced = bool(payload.get("forced"))
    candidates = []
    excluded_forced = []
    for name in subtitles:
        base_stem = os.path.splitext(name.replace("\\", "/").rsplit("/", 1)[-1])[0]
        if not want_forced and _looks_forced(base_stem):
            excluded_forced.append(name)
        else:
            candidates.append(name)
    if not candidates:
        raise ValueError("subf2m archive contains no matching non-forced subtitle files")
    season = _non_negative_int(payload.get("season"))
    episode = _non_negative_int(payload.get("episode"))
    if episode is not None:
        scored = [(_episode_file_score(name, season, episode), index, name) for index, name in enumerate(candidates)]
        best_score, _index, best_name = max(scored, key=lambda item: (item[0], -item[1]))
        if best_score > 0:
            return best_name
        if any(_episode_file_score(name, season, episode) > 0 for name in excluded_forced):
            raise ValueError("subf2m archive contains only forced subtitles for the requested episode")
        if len(candidates) == 1 and not _episode_pairs(candidates[0].replace("\\", "/").rsplit("/", 1)[-1]):
            return candidates[0]
        return None
    return sorted(candidates, key=_file_preference_key)[0]


def _parse_item(item, alpha3, video, imdb_matched=False):
    releases = []
    for list_match in _SCROLLLIST_RE.finditer(item or b""):
        for release_match in _LI_RE.finditer(list_match.group("body")):
            text = _strip_tags(release_match.group("body"))
            if text:
                releases.append(text)
    release_text = "\n".join(part for part in releases if part)
    comment = ""
    div_match = _COMMENT_DIV_RE.search(item or b"")
    if div_match:
        p_open = _P_OPEN_RE.search(item, div_match.end())
        if p_open:
            p_close = _P_CLOSE_RE.search(item, p_open.end())
            if p_close:
                comment = _strip_tags(item[p_open.end():p_close.start()])
    if comment:
        releases.append(comment)
    release_info = "\n".join(part for part in releases if part)
    if not release_info:
        return None
    link_match = _DOWNLOAD_LINK_RE.search(item or b"")
    if not link_match:
        return None
    if video and video.get("kind") == "episode" and not _release_matches_episode(release_text, video):
        return None
    page_path = html.unescape(_decode(link_match.group("href")))
    page_url = urllib.parse.urljoin(BASE_URL, page_path)
    subtitle_id = page_url.rstrip("/").split("/")[-1]
    return {
        "subtitle_id": subtitle_id,
        "language": alpha3,
        "release_info": release_info,
        "comment": comment,
        "page_url": page_url,
        "forced": _looks_forced(release_info),
        "hearing_impaired": _looks_hearing_impaired(release_info),
        "imdb_matched": bool(imdb_matched),
        "season_pack": _release_is_season_pack(release_text, _safe_int((video or {}).get("season"))),
    }


def _iter_item_blocks(body):
    starts = list(_ITEM_START_RE.finditer(body or b""))
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(body or b"")
        yield body[match.end():end]


def _base_page_lists_subtitles(body):
    """True when the base page parses at least one well-formed subtitle item.

    A placeholder names the title but lists no downloadable subtitles, so an
    item marker alone proves nothing: the item has to parse. Episode
    matching is deliberately skipped, because the base page lists the whole
    title and the wanted episode may have no subtitles at all. The language
    label is unused here; only the parse result matters.
    """
    for item in _iter_item_blocks(body or b""):
        if _parse_item(item, None, None) is not None:
            return True
    return False


def _release_matches_episode(release_info, video):
    season = _safe_int((video or {}).get("season"))
    episode = _safe_int((video or {}).get("episode"))
    if season is None or episode is None:
        return False
    for parsed_season, parsed_episode in _episode_pairs(release_info):
        if parsed_season == season and parsed_episode == episode:
            return True
    return _release_is_season_pack(release_info, season)


def _release_is_season_pack(text, season):
    if season is None:
        return False
    normalized = _normalize(text)
    if "complete series" in normalized and f"s{season:02d}" not in normalized:
        return True
    for match in _COMPLETE_SEASON_RE.finditer(normalized):
        value = match.group("season") or match.group("s_only")
        if _safe_int(value) == season:
            return True
    return False


def _episode_pairs(text):
    normalized = _normalize(text)
    pairs = []
    for regex in (_SXXEYY_RE, _XX_YY_RE, _SPECIAL_EPISODE_RE):
        for match in regex.finditer(normalized):
            season = _safe_int(match.group("season"))
            episode = _safe_int(match.group("episode"))
            if season is not None and episode is not None:
                pairs.append((season, episode))
    return pairs


def _imdb_matches(body, video):
    expected = _expected_imdb(video)
    match = _IMDB_RE.search(body or b"")
    parsed = _decode(match.group("imdb")) if match else None
    if expected is None or parsed is None:
        return True
    return parsed == expected


def _imdb_confirmed(body, video):
    expected = _expected_imdb(video)
    if expected is None:
        return False
    match = _IMDB_RE.search(body or b"")
    parsed = _decode(match.group("imdb")) if match else None
    return parsed is not None and parsed == expected


def _page_identity_confirmed(body, video):
    """A positive identity check for a slug-guessed page.

    IMDb equality is the strongest proof and is required whenever the video
    carries an id. Without one, the page has to name the wanted title itself,
    with the site's season suffix ("Chernobyl - First Season") stripped first.
    The site's placeholder pages share a title text with the real entry, so
    this check only ever runs on a page that already parsed subtitle rows.
    """
    video = video or {}
    if _expected_imdb(video) is not None:
        return _imdb_confirmed(body, video)
    if video.get("kind") == "episode":
        page_title = _series_title_without_season(parse_page_title(body))
    else:
        page_title = parse_page_title(body)
    page_tokens = _tokens(page_title)
    if not page_tokens:
        return False
    return any(_tokens(candidate) == page_tokens for candidate in _video_titles(video))


def _base_page_identity_confirmed(body, video):
    """A positive identity check for a slug's base page.

    The base page is not language filtered, so it never yields rows; it only
    proves the entry exists under the slug. It is trusted on strong evidence
    alone: the matching IMDb id when the video carries one, since the site's
    placeholder pages carry none, or, without an id on the video, a title
    match plus at least one parsed subtitle item, since a placeholder names
    the title but lists no downloadable subtitles.
    """
    video = video or {}
    if _expected_imdb(video) is not None:
        return _imdb_confirmed(body, video)
    if not _base_page_lists_subtitles(body):
        return False
    return _page_identity_confirmed(body, video)


def _expected_imdb(video):
    video = video or {}
    return video.get("series_imdb_id") or video.get("imdb_id")


def _requested_languages(languages):
    requested = []
    seen = set()
    for language in languages or []:
        alpha3 = _alpha3_for_language(language)
        if alpha3 not in LANGUAGES:
            continue
        meta = dict(LANGUAGES[alpha3])
        if alpha3 == "por" and _is_brazilian_portuguese(language):
            meta["path"] = "brazillian-portuguese"
        meta["alpha3"] = alpha3
        if isinstance(language, dict):
            meta["hi"] = _optional_bool(language.get("hi"))
            meta["forced"] = _optional_bool(language.get("forced"))
        key = (alpha3, meta["path"], meta.get("hi"), meta.get("forced"))
        if key in seen:
            continue
        seen.add(key)
        requested.append(meta)
    return requested


def _alpha3_for_language(language):
    if isinstance(language, str):
        code = language
    elif isinstance(language, dict):
        code = language.get("alpha3") or language.get("alpha2") or ""
    else:
        code = ""
    code = str(code).lower()
    if len(code) == 2:
        for alpha3, meta in LANGUAGES.items():
            if meta["alpha2"] == code:
                return alpha3
    return ALIAS_ALPHA3.get(code, code)


def _country_alpha2_for_path(path):
    if path == "brazillian-portuguese":
        return "BR"
    return None


def _is_brazilian_portuguese(language):
    if not isinstance(language, dict):
        return False
    value = (
        language.get("country_alpha2")
        or language.get("country")
        or language.get("region")
        or language.get("alpha2")
    )
    return str(value or "").upper() in {"BR", "PT-BR"}


def _row_matches_language(row, language):
    requested_hi = language.get("hi")
    requested_forced = language.get("forced")
    if requested_hi is not None and bool(row.get("hearing_impaired")) != requested_hi:
        return False
    if requested_forced is not None and bool(row.get("forced")) != requested_forced:
        return False
    return True


def _looks_forced(value):
    normalized = _normalize(value)
    if re.search(r"\bforced\b", normalized):
        return True
    return bool(
        re.search(r"\bforeign(?:[\W_]+parts)?[\W_]+only\b", normalized)
        or re.search(r"\b(?:sign|signs|songs)[\W_]+(?:and[\W_]+songs[\W_]+)?(?:only|parts)\b", normalized)
    )


def _looks_hearing_impaired(value):
    tokens = set(_tokens(value))
    if tokens & {"hi", "sdh"}:
        return True
    normalized = _normalize(value)
    return bool(re.search(r"\bhearing[\W_]+impaired\b", normalized))


def _optional_bool(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _user_agent(config, default=DEFAULT_USER_AGENT):
    value = _coerce_text((config or {}).get("user_agent"))
    return value or default


def _sleep(config):
    try:
        delay = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay = 0
    if delay > 0:
        time.sleep(min(delay, 5000) / 1000.0)


def _sort_results(results):
    return sorted(results, key=lambda item: item["score"], reverse=True)


def _title_without_year(value):
    return _YEAR_RE.sub("", _coerce_text(value)).strip()


_SEASON_SUFFIX_RE = re.compile(r"[-(]\s*(?:\w+\s+)?(?:season|series)\s*\d*\)?$", re.I)


def _series_title_without_season(value):
    title = _title_without_year(value).rstrip()
    match = _SEASON_SUFFIX_RE.search(title)
    if match:
        title = title[:match.start()]
    return title.strip()


def _season_from_title(value):
    text = _normalize(_title_without_year(value))
    for word, number in SEASON_WORDS.items():
        if re.search(rf"\b{word}\s+(?:season|series)\b", text):
            return number
    match = _SEASON_NUMBER_RE.search(text)
    if match:
        return _safe_int(match.group("season"))
    return None


def _year_from_text(value):
    match = _YEAR_RE.search(_coerce_text(value))
    return _safe_int(match.group(1)) if match else None


def _text_has_season(text, season):
    return any(parsed_season == season for parsed_season, _episode in _episode_pairs(text)) or _release_is_season_pack(text, season)


def _text_has_episode(text, season, episode):
    return any(parsed_season == season and parsed_episode == episode for parsed_season, parsed_episode in _episode_pairs(text))


def _episode_file_score(name, season, episode):
    lower_name = _normalize(os.path.basename(name))
    score = 0
    for parsed_season, parsed_episode in _episode_pairs(lower_name):
        if parsed_episode == episode and (season is None or parsed_season == season):
            score += 100
    if "hi" in _tokens(lower_name) or "sdh" in _tokens(lower_name):
        score -= 5
    return score


def _file_preference_key(name):
    basename = os.path.basename(name).lower()
    penalty = 1 if re.search(r"\b(?:hi|sdh|hearing)\b", basename) else 0
    return (penalty, basename)


def _slug(value, max_length=80):
    slug = "-".join(_tokens(value))
    return (slug[:max_length].strip("-") or "subtitle")


def _archive_payload(body, member=None, episode=None, season=None):
    data = body or b""
    payload = {
        "archive_b64": base64.b64encode(data).decode("ascii"),
        "archive_sha256": hashlib.sha256(data).hexdigest(),
    }
    if member is not None:
        payload["member"] = member
    else:
        payload["episode"] = episode
        if season is not None:
            payload["season"] = season
    return payload


def _content_payload(body, extension):
    data = body or b""
    return {
        "content_b64": base64.b64encode(data).decode("ascii"),
        "content_sha256": hashlib.sha256(data).hexdigest(),
        "format": (extension or "srt").lstrip(".").lower(),
        "empty": False,
    }


def _is_html_body(body):
    if not body:
        return True
    head = body[:1024].lstrip().lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or head.startswith(b"<?xml")
        or b"<body" in head
        or b"<head" in head
    )


def _is_rar_archive(body):
    return bool(body) and body.startswith(b"Rar!\x1a\x07")


def _is_7z_archive(body):
    return bool(body) and body.startswith(b"7z\xbc\xaf\x27\x1c")


def _subtitle_extension(name):
    lower_name = str(name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower_name.endswith(extension):
            return extension.lstrip(".")
    return None


def _similarity_score(left, right):
    left_norm = _normalize(left)
    right_norm = _normalize(right)
    if not left_norm or not right_norm:
        return 0
    if left_norm == right_norm:
        return 100
    left_tokens = set(_tokens(left_norm))
    right_tokens = set(_tokens(right_norm))
    if not left_tokens or not right_tokens:
        return 0
    overlap = len(left_tokens & right_tokens)
    return int(80 * overlap / max(len(left_tokens), len(right_tokens)))


def _tokens(value):
    normalized = _normalize(value)
    return [token for token in _NON_ALNUM_RE.split(normalized) if token]


def _normalize(value):
    value = unicodedata.normalize("NFKD", _coerce_text(value))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return _WS_RE.sub(" ", value.lower()).strip()


def _strip_tags(value):
    text = _TAG_RE.sub(b" ", value or b"")
    text = html.unescape(_decode(_WS_BYTES_RE.sub(b" ", text)).strip())
    return _WS_RE.sub(" ", text).strip()


def _decode(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _coerce_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _safe_int(value):
    if isinstance(value, bool):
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


def _non_negative_int(value):
    parsed = _safe_int(value)
    if parsed is None or parsed < 0:
        return None
    return parsed


def _dedupe(values):
    seen = set()
    output = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            output.append(value)
    return output
