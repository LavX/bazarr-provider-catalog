import base64
import hashlib
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

# Keep PROVIDER_ID stable as "gestdown" so existing Provider Hub installations,
# enabled_providers, provider_priorities, plugin settings, blacklists, history,
# and built-in shadowing stay intact across all Bazarr+ host versions.
PROVIDER_ID = "gestdown"
_API_HOST = "api.subvault.tv"
BASE_URL = f"https://{_API_HOST}"
USER_AGENT = "BazarrProviderHub/1.0"
DEFAULT_TIMEOUT_SECONDS = 30
LOCKED_RETRY_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

# Values the API returns when it has no episode record for the requested slot.
_NO_EPISODE_TITLE = frozenset({"", "n/a", "na", "unknown", "tbd", "tba", "-"})

# Fields that decide episode identity. A release name must never supply them.
_IDENTITY_FIELDS = frozenset({"title", "season", "episode", "tvdb_id", "imdb_id"})

_CONFIRMED = "confirmed"
_CONFLICT = "conflict"
_UNRESOLVED = "unresolved"

SUPPORTED_LANGUAGES = [
    "ara",
    "aze",
    "ben",
    "bos",
    "bul",
    "cat",
    "ces",
    "dan",
    "deu",
    "ell",
    "eng",
    "eus",
    "fas",
    "fin",
    "fra",
    "glg",
    "heb",
    "hrv",
    "hun",
    "hye",
    "ind",
    "ita",
    "jpn",
    "kor",
    "mkd",
    "msa",
    "nld",
    "nor",
    "pol",
    "por",
    "ron",
    "rus",
    "slk",
    "slv",
    "spa",
    "sqi",
    "srp",
    "swe",
    "tha",
    "tur",
    "ukr",
    "vie",
    "zho",
]

_ALPHA2 = {
    "ara": "ar",
    "aze": "az",
    "ben": "bn",
    "bos": "bs",
    "bul": "bg",
    "cat": "ca",
    "ces": "cs",
    "dan": "da",
    "deu": "de",
    "ell": "el",
    "eng": "en",
    "eus": "eu",
    "fas": "fa",
    "fin": "fi",
    "fra": "fr",
    "glg": "gl",
    "heb": "he",
    "hrv": "hr",
    "hun": "hu",
    "hye": "hy",
    "ind": "id",
    "ita": "it",
    "jpn": "ja",
    "kor": "ko",
    "mkd": "mk",
    "msa": "ms",
    "nld": "nl",
    "nor": "no",
    "pol": "pl",
    "por": "pt",
    "ron": "ro",
    "rus": "ru",
    "slk": "sk",
    "slv": "sl",
    "spa": "es",
    "sqi": "sq",
    "srp": "sr",
    "swe": "sv",
    "tha": "th",
    "tur": "tr",
    "ukr": "uk",
    "vie": "vi",
    "zho": "zh",
}

_SUBVAULT_LANGUAGE_NAMES = {
    "ara": "Arabic",
    "aze": "Azerbaijani",
    "ben": "Bengali",
    "bos": "Bosnian",
    "bul": "Bulgarian",
    "cat": "Català",
    "ces": "Czech",
    "dan": "Danish",
    "deu": "German",
    "ell": "Greek",
    "eng": "English",
    "eus": "Euskera",
    "fas": "Persian",
    "fin": "Finnish",
    "fra": "French",
    "glg": "Galego",
    "heb": "Hebrew",
    "hrv": "Croatian",
    "hun": "Hungarian",
    "hye": "Armenian",
    "ind": "Indonesian",
    "ita": "Italian",
    "jpn": "Japanese",
    "kor": "Korean",
    "mkd": "Macedonian",
    "msa": "Malay",
    "nld": "Dutch",
    "nor": "Norwegian",
    "pol": "Polish",
    "por": "Portuguese",
    "ron": "Romanian",
    "rus": "Russian",
    "slk": "Slovak",
    "slv": "Slovenian",
    "spa": "Spanish",
    "sqi": "Albanian",
    "srp": "Serbian",
    "swe": "Swedish",
    "tha": "Thai",
    "tur": "Turkish",
    "ukr": "Ukrainian",
    "vie": "Vietnamese",
    "zho": "Chinese (Simplified)",
}

# Region/script variants that Subvault advertises under their own Addic7ed
# labels. Keyed by (alpha3, country_alpha2, script); any unset part is None.
_SUBVAULT_VARIANT_NAMES = {
    ("por", "BR", None): "Portuguese (Brazilian)",
    ("srp", None, "Cyrl"): "Serbian (Cyrillic)",
    ("srp", None, "Latn"): "Serbian (Latin)",
}


def _json_loads(body):
    if isinstance(body, str):
        body = body.encode("utf-8")
    return json.loads((body or b"{}").decode("utf-8"))


def _language_payload(language):
    payload = dict(language or {}) if isinstance(language, dict) else {"alpha3": str(language)}
    alpha3 = str(payload.get("alpha3") or "").lower()
    payload["alpha3"] = alpha3
    payload.setdefault("alpha2", _ALPHA2.get(alpha3, ""))
    payload["country_alpha2"] = str(payload.get("country_alpha2") or "").upper() or None
    payload["script"] = str(payload.get("script") or "").title() or None
    payload["hi"] = bool(payload.get("hi"))
    payload["forced"] = bool(payload.get("forced"))
    return payload


def _language_key(payload):
    return (payload.get("alpha3"), payload.get("country_alpha2"), payload.get("script"))


def _language_id_suffix(payload):
    parts = [payload.get("alpha3") or ""]
    if payload.get("country_alpha2"):
        parts.append(payload["country_alpha2"])
    if payload.get("script"):
        parts.append(payload["script"])
    return "-".join(parts)


def _clean_releases(version):
    return [item.strip() for item in str(version or "").split(",") if item.strip()]


def _series_already_named(series, lowered):
    """True when the tag already carries the series title.

    Compared token-wise, not as a raw substring. A show named "V" would
    otherwise consider "DVDRip" to already carry its title and never get
    formatted. Separators are treated as interchangeable so both "Breaking Bad"
    and "Breaking.Bad" are recognised.
    """
    tokens = [t for t in re.split(r"[^a-z0-9]+", str(series).lower()) if t]
    if not tokens:
        return False
    pattern = r"[^a-z0-9]+".join(re.escape(t) for t in tokens)
    return re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", lowered) is not None


# What turns a season into a whole season. "complete" and "pack" say it on their
# own; "full" does not, because "Full HD" is a resolution, so it counts only in
# the phrase "full season". "season" is deliberately absent: it is the token that
# names the season in the first place, so accepting it here would classify an
# ordinary "Season 1 WEB-DL" as a pack and defeat the formatter for the most
# common tag shape there is.
_PACK_QUALIFIER = re.compile(
    r"(?<![a-z0-9])(?:complete|pack)(?![a-z0-9])"
    r"|(?<![a-z0-9])full[^a-z0-9]+season(?![a-z0-9])"
)


def _season_pack_for(lowered, season_num):
    """True when the tag names the whole of the requested season.

    A pack covers the episode being asked for without naming it, so prefixing
    "Show.SxxEyy." would leave two conflicting season markers in one name and
    give guessit less to work with than the proper pack name it already had.

    Only the requested season counts: "S03.COMPLETE" says nothing about a
    season 1 episode and still deserves the marker. Both spellings of the number
    are accepted, since Subvault returns "S01", "Season 1" and "Season 01".
    """
    if _SERIES_PACK.search(lowered):
        return True
    if not _names_season(lowered, season_num):
        return False
    return _PACK_QUALIFIER.search(lowered) is not None


# "s01-s03", "s01-03", "seasons 1-3", "season 1-season 3". The endpoints are
# captured so the caller can ask whether the requested season falls between them.
_SEASON_RANGE = re.compile(
    r"(?<![a-z0-9])s(\d{1,4})(?:[\s._]*-[\s._]*|[\s._]+to[\s._]+)s?(\d{1,4})(?![a-z0-9])"
    r"|(?<![a-z0-9])seasons?[\s._-]{0,3}(\d{1,4})(?:[\s._]*-[\s._]*|[\s._]+to[\s._]+)"
    r"(?:seasons?[\s._-]{0,3})?(\d{1,4})(?![0-9])"
)

# A pack of the whole show. It covers the requested season whatever that season
# is, so unlike every other pack shape it needs no number. Both words are
# required: "complete" alone says nothing about scope, and "series" alone is an
# ordinary word in a release name ("Series.Finale").
# "tv" is allowed between the two words because "Complete TV Series" is as
# ordinary a spelling as "Complete Series". Nothing else is: an arbitrary word
# in between would start matching release names that only happen to contain both.
_SERIES_PACK = re.compile(
    r"(?<![a-z0-9])(?:complete|full)[^a-z0-9]+(?:tv[^a-z0-9]+)?"
    r"(?:series|show|collection)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:series|show|collection)[^a-z0-9]+(?:complete|pack)(?![a-z0-9])"
)


def _names_season(lowered, season_num):
    """Whether the tag names the requested season, singly or inside a range.

    A multi-season pack covers the requested episode exactly as a single-season
    one does, so "S01-S03.COMPLETE" has to count for a season 2 episode.
    """
    singles = (
        rf"(?<![a-z0-9])s0*{season_num}(?![a-z0-9])",
        rf"(?<![a-z0-9])seasons?[^a-z0-9]*0*{season_num}(?![0-9])",
    )
    if any(re.search(pattern, lowered) for pattern in singles):
        return True

    for match in _SEASON_RANGE.finditer(lowered):
        first, last = (match.group(1), match.group(2)) if match.group(1) else (
            match.group(3), match.group(4))
        if int(first) <= season_num <= int(last):
            return True
    return False


def _episode_already_marked(lowered, season_num, episode_num):
    """True when the tag already identifies the episode, in either notation.

    Both checks are anchored at token boundaries. Bare substring tests produce
    false negatives that silently skip the formatting: a group name like
    "2HDS014U" contains "s01", a codec like "MAX1x264" contains "1x", and a
    resolution like "1280x720" contains "0x".
    """
    if re.search(rf"(?<![a-z0-9])s{season_num:02d}[ex]\d", lowered):
        return True
    return re.search(rf"(?<![a-z0-9]){season_num}x\d{{1,3}}(?![a-z0-9])", lowered) is not None


def _format_release(version_item, series, season, episode):
    """Give a bare Addic7ed version tag a scene-style name.

    The API returns tags like "LOL" or "DVDRip ORPHEUS" with no series title and
    no season/episode marker. guessit extracts nothing useful from those, so the
    host cannot derive source, resolution or release group when it re-parses
    release_info, and candidates tie on identifiers alone.

    A tag that already identifies the episode, or already carries the series
    name, is returned unchanged.
    """
    season_num = _int_or_none(season)
    episode_num = _int_or_none(episode)
    if season_num is None or episode_num is None:
        return version_item

    lowered = version_item.lower()
    if _episode_already_marked(lowered, season_num, episode_num):
        return version_item
    if _season_pack_for(lowered, season_num):
        return version_item
    if series and _series_already_named(series, lowered):
        return version_item

    marker = f"S{season_num:02d}E{episode_num:02d}"
    tag = version_item.replace(" ", ".")
    show = str(series).strip().replace(" ", ".") if series else ""
    return f"{show}.{marker}.{tag}" if show else f"{marker}.{tag}"


def _url_origin(url):
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
    ):
        return None
    return parts.scheme.lower(), parts.hostname.lower(), 443 if port is None else port


def _validate_url(url):
    if _url_origin(url) != ("https", _API_HOST, 443):
        raise ValueError("Subvault URL is outside the provider endpoints")
    return url


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow HTTPS redirects only when the destination stays on the same origin."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        if _url_origin(request.full_url) != _url_origin(new_url):
            return None
        return super().redirect_request(request, response, code, message, headers, new_url)


def _absolute_url(uri):
    return urllib.parse.urljoin(BASE_URL, str(uri or ""))


def _normalise_match_text(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _int_or_none(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_title(value):
    """Fold a title so case and composition do not matter, but meaning does."""
    if not isinstance(value, str):
        return ""
    # NFC keeps composed forms together. Strip nothing: combining marks carry
    # meaning, so dropping them collapses distinct scripts and voicing marks.
    folded = [
        char if char.isalnum() or unicodedata.category(char).startswith("M") else " "
        for char in unicodedata.normalize("NFC", value).casefold()
    ]
    return " ".join("".join(folded).split())


def _episode_state(episode, video):
    """Classify the episode record the API returned for the requested slot.

    The endpoint answers 200 for any episode number. When the show has no
    matching episode it echoes the request, reports title "N/A", and serves one
    subtitle for every episode of that season. A titled record for another
    episode is a conflict and must be rejected outright.
    """
    if not isinstance(episode, dict):
        return _UNRESOLVED

    title = episode.get("title")
    if not isinstance(title, str) or title.strip().lower() in _NO_EPISODE_TITLE:
        return _UNRESOLVED

    video = video or {}
    if (
        _int_or_none(episode.get("season")) != _int_or_none(video.get("season"))
        or _int_or_none(episode.get("number")) != _int_or_none(video.get("episode"))
    ):
        return _CONFLICT

    video_title = _normalize_title(video.get("title") or video.get("episode_title"))
    if not video_title or _normalize_title(title) != video_title:
        return _CONFLICT

    return _CONFIRMED


def _timeout_seconds(config):
    raw = (config or {}).get("request_timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        return max(1, min(int(raw), 120))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS


def _locked_retry_delay_seconds(config):
    raw = (config or {}).get("locked_retry_delay_ms", 30000)
    try:
        return max(0, min(int(raw), 30000)) / 1000.0
    except (TypeError, ValueError):
        return 30.0


def parse_show_lookup(body):
    payload = _json_loads(body)
    if not isinstance(payload, dict):
        return []
    shows = []
    for item in payload.get("shows") or []:
        if not isinstance(item, dict):
            continue
        show_id = item.get("id")
        if not show_id:
            continue
        shows.append(
            {
                "id": str(show_id),
                "name": item.get("name") or "",
                "tvdb_id": _int_or_none(item.get("tvDbId")),
                "tmdb_id": _int_or_none(item.get("tmdbId")),
                "slug": item.get("slug") or "",
            }
        )
    return shows


def parse_subtitle_results(body, series=None, season=None, episode=None, video=None):
    payload = _json_loads(body)
    if not isinstance(payload, dict):
        return []
    # The response carries its own episode object; prefer it over whatever the
    # search was issued with, since it describes the episode actually returned.
    raw_episode = payload.get("episode")
    episode_info = raw_episode if isinstance(raw_episode, dict) else {}
    episode_state = _episode_state(raw_episode, video) if video is not None else None
    series = episode_info.get("show") or series
    season = episode_info.get("season") if episode_info.get("season") is not None else season
    episode = episode_info.get("number") if episode_info.get("number") is not None else episode
    entries = []
    for item in payload.get("matchingSubtitles") or []:
        if not isinstance(item, dict) or not item.get("completed"):
            continue
        subtitle_id = item.get("subtitleId")
        download_uri = item.get("downloadUri")
        if not subtitle_id or not download_uri:
            continue
        download_url = _absolute_url(download_uri)
        if _url_origin(download_url) != ("https", _API_HOST, 443):
            continue
        # `releases` stays RAW. derive_matches searches it for the video's
        # release group, and injecting the series title there would let a group
        # name occurring in the show's own title score a false match.
        releases = _clean_releases(item.get("version"))
        if video is not None and episode_state != _CONFIRMED:
            # Never fabricate or forward an episode marker onto release_info when
            # the API did not confirm episode identity; the host re-parses
            # release_info and would otherwise award false season/episode matches.
            release_info = ""
            display_release = "\n".join(releases) if releases else str(subtitle_id)
        else:
            formatted = [
                _format_release(release, series, season, episode) for release in releases
            ]
            release_info = "\n".join(formatted) if formatted else str(subtitle_id)
            display_release = release_info
        entries.append(
            {
                "subtitle_id": str(subtitle_id),
                "version": item.get("version") or "",
                "releases": releases,
                "release_info": release_info,
                "display_release": display_release,
                "episode_info": episode_info or None,
                "episode_state": episode_state,
                "download_url": download_url,
                "language_name": item.get("language") or "",
                "hearing_impaired": bool(item.get("hearingImpaired")),
                "corrected": bool(item.get("corrected")),
                "hd": bool(item.get("hd")),
                "qualities": list(item.get("qualities") or []),
                "download_count": int(item.get("downloadCount") or 0),
                "source": item.get("source") or "Subvault",
                "discovered": item.get("discovered") or "",
            }
        )
    return entries


def subvault_language_name(language):
    payload = _language_payload(language)
    variant = _SUBVAULT_VARIANT_NAMES.get(_language_key(payload))
    if variant:
        return variant
    return _SUBVAULT_LANGUAGE_NAMES.get(payload.get("alpha3"))


gestdown_language_name = subvault_language_name


def show_lookup_url(tvdb_id):
    return f"{BASE_URL}/shows/external/tvdb/{int(tvdb_id)}"


def subtitles_url(show_id, season, episode, language_name):
    encoded_show_id = urllib.parse.quote(str(show_id), safe="")
    encoded_language = urllib.parse.quote(str(language_name), safe="")
    return f"{BASE_URL}/subtitles/get/{encoded_show_id}/{int(season)}/{int(episode)}/{encoded_language}"


def derive_matches(video, entry):
    video = video or {}
    entry = entry or {}
    state = entry.get("episode_state")
    if state is None:
        state = _episode_state(entry.get("episode_info"), video)

    # The API echoes the requested season/episode back, so those fields are only
    # real matches when the returned episode carries our title. tvdb_id is never
    # claimed because the API exposes no episode-level id and the host scorer
    # expands tvdb_id into series/year/season/episode/title.
    if state == _CONFLICT:
        return []

    matches = {"title", "series", "season", "episode"} if state == _CONFIRMED else {"series"}
    requested_tvdb_id = _video_series_tvdb_id(video)
    returned_tvdb_id = _int_or_none(entry.get("show_tvdb_id"))
    if requested_tvdb_id is not None and returned_tvdb_id == requested_tvdb_id:
        matches.add("year")
    release_group = _normalise_match_text(video.get("release_group"))
    if release_group:
        for release in entry.get("releases") or []:
            if release_group in _normalise_match_text(release):
                matches.add("release_group")
                break
    resolution = str(video.get("resolution") or "")
    if resolution and resolution in (entry.get("qualities") or []):
        matches.add("resolution")
    if state != _CONFIRMED:
        matches -= _IDENTITY_FIELDS
    return sorted(matches)


def compute_score(video, entry):
    matches = set(derive_matches(video, entry))
    if not matches:
        return 0
    score = 75 if {"title", "season", "episode"}.issubset(matches) else 20
    if "year" in matches:
        score += 10
    if "release_group" in matches:
        score += 10
    if "resolution" in matches:
        score += 10
    if entry.get("hearing_impaired"):
        score += 1
    return min(score, 100)


def _video_series_tvdb_id(video):
    video = video or {}
    for key in ("series_tvdb_id", "tvdb_id", "seriesTvdbId", "tvdbId"):
        value = _int_or_none(video.get(key))
        if value:
            return value
    return None


class SubvaultProvider:
    def _http_get(self, url, timeout=DEFAULT_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES):
        _validate_url(url)
        try:
            max_bytes = int(max_bytes)
        except (TypeError, ValueError):
            max_bytes = MAX_RESPONSE_BYTES
        max_bytes = max(1, min(max_bytes, MAX_RESPONSE_BYTES))
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        opener = urllib.request.build_opener(_SameOriginRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError("Subvault response exceeded the size limit")
        return body

    def _get_with_locked_retry(self, url, config):
        timeout = _timeout_seconds(config)
        delay = _locked_retry_delay_seconds(config)
        for attempt in range(LOCKED_RETRY_ATTEMPTS):
            try:
                return self._http_get(url, timeout=timeout)
            except urllib.error.HTTPError as exc:
                if exc.code != 423:
                    raise
                exc.close()
                if attempt == LOCKED_RETRY_ATTEMPTS - 1:
                    return b""
                if delay:
                    time.sleep(delay)
        return b""

    def search(self, video, languages, config):
        video = video or {}
        if video.get("kind") != "episode":
            return []
        season = _int_or_none(video.get("season"))
        episode = _int_or_none(video.get("episode"))
        tvdb_id = _video_series_tvdb_id(video)
        if not tvdb_id or season is None or episode is None:
            return []

        requested_languages = []
        for language in languages or []:
            language_payload = _language_payload(language)
            if language_payload.get("forced"):
                continue
            language_name = subvault_language_name(language_payload)
            if language_name:
                requested_languages.append((language_payload, language_name))
        if not requested_languages:
            return []

        try:
            show_body = self._get_with_locked_retry(show_lookup_url(tvdb_id), config or {})
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                exc.close()
                return []
            raise
        shows = parse_show_lookup(show_body)
        if not shows:
            return []

        results = []
        seen = set()
        for language_payload, language_name in requested_languages:
            for show in shows:
                try:
                    body = self._get_with_locked_retry(
                        subtitles_url(show["id"], season, episode, language_name),
                        config or {},
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        exc.close()
                        continue
                    raise
                for entry in parse_subtitle_results(
                    body,
                    series=show.get("name") or video.get("series"),
                    season=season,
                    episode=episode,
                    video=video,
                ):
                    entry["show_tvdb_id"] = show.get("tvdb_id")
                    key = (entry["subtitle_id"],) + _language_key(language_payload)
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append(self._result(video, language_payload, entry))
        return results

    def _result(self, video, language, entry):
        language_payload = _language_payload(language)
        language_payload["hi"] = bool(entry.get("hearing_impaired"))
        language_payload["forced"] = False
        subtitle_id = entry["subtitle_id"]
        score = compute_score(video, entry)
        language_code = _language_id_suffix(language_payload)
        release_info = entry["release_info"] if entry.get("release_info") is not None else subtitle_id
        display_release = entry.get("display_release") or release_info or subtitle_id
        return {
            "provider": PROVIDER_ID,
            "id": f"gestdown-{subtitle_id}-{language_code}",
            "language": language_payload,
            "release_info": release_info,
            "filename": f"gestdown.{subtitle_id}.{language_code}.srt",
            "matches": derive_matches(video, entry),
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": True,
            "hearing_impaired": bool(entry.get("hearing_impaired")),
            "page_link": entry.get("download_url"),
            "display": {
                "source": entry.get("source") or "Subvault",
                "release": display_release,
                "downloads": entry.get("download_count", 0),
                "corrected": bool(entry.get("corrected")),
                "hd": bool(entry.get("hd")),
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "subtitle_id": subtitle_id,
                "download_url": entry["download_url"],
                "language": language_payload["alpha3"],
                "release_info": display_release,
            },
        }

    def download(self, provider_payload, language, config):
        del language
        payload = provider_payload or {}
        download_url = payload.get("download_url")
        if not download_url:
            raise ValueError("subvault download requires download_url")
        _validate_url(download_url)
        content = self._get_with_locked_retry(download_url, config or {})
        if not content:
            raise ValueError("subvault download returned an empty subtitle")
        return {
            "content_b64": base64.b64encode(content).decode("ascii"),
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "content_type": "application/x-subrip",
            "format": "srt",
            "encoding": "utf-8",
            "empty": False,
        }


GestdownProvider = SubvaultProvider
