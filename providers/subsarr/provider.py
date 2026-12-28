"""Subsarr provider for the Bazarr+ Provider Hub catalog."""

import base64
from collections import Counter
from difflib import SequenceMatcher
import hashlib
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

PROVIDER_ID = "subsarr"
HTTP_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_RESULTS = 200
PAGE_SIZE = 200
PER_PAGE = PAGE_SIZE
MAX_PAGES = 25
LANGUAGES_EXPIRATION_TIME = 24 * 60 * 60
SEARCH_EXPIRATION_TIME = 10 * 60
SEARCH_CACHE_SIZE = 20
USER_AGENT = "BazarrProviderHub/1.0"

# Archives that Subsarr could not unpack are stored as they are ("zip").
SUBTITLE_FORMATS = ("srt", "ass", "ssa", "sub", "vtt", "smi")
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi")

LANGUAGE_SLUGS = {
    "abk": {"alpha2": "ab", "slug": "abkhazian"},
    "afr": {"alpha2": "af", "slug": "afrikaans"},
    "amh": {"alpha2": "am", "slug": "amharic"},
    "ara": {"alpha2": "ar", "slug": "arabic"},
    "arg": {"alpha2": "an", "slug": "aragonese"},
    "asm": {"alpha2": "as", "slug": "assamese"},
    "aze": {"alpha2": "az", "slug": "azerbaijani"},
    "bel": {"alpha2": "be", "slug": "belarusian"},
    "ben": {"alpha2": "bn", "slug": "bengali"},
    "bos": {"alpha2": "bs", "slug": "bosnian"},
    "bre": {"alpha2": "br", "slug": "breton"},
    "bul": {"alpha2": "bg", "slug": "bulgarian"},
    "cat": {"alpha2": "ca", "slug": "catalan"},
    "ces": {"alpha2": "cs", "slug": "czech"},
    "cym": {"alpha2": "cy", "slug": "welsh"},
    "dan": {"alpha2": "da", "slug": "danish"},
    "deu": {"alpha2": "de", "slug": "german"},
    "ell": {"alpha2": "el", "slug": "greek"},
    "eng": {"alpha2": "en", "slug": "english"},
    "epo": {"alpha2": "eo", "slug": "esperanto"},
    "est": {"alpha2": "et", "slug": "estonian"},
    "eus": {"alpha2": "eu", "slug": "basque"},
    "fas": {"alpha2": "fa", "slug": "farsi_persian"},
    "fin": {"alpha2": "fi", "slug": "finnish"},
    "fra": {"alpha2": "fr", "slug": "french"},
    "gla": {"alpha2": "gd", "slug": "gaelic"},
    "gle": {"alpha2": "ga", "slug": "irish"},
    "heb": {"alpha2": "he", "slug": "hebrew"},
    "hin": {"alpha2": "hi", "slug": "hindi"},
    "hrv": {"alpha2": "hr", "slug": "croatian"},
    "hun": {"alpha2": "hu", "slug": "hungarian"},
    "hye": {"alpha2": "hy", "slug": "armenian"},
    "ibo": {"alpha2": "ig", "slug": "igbo"},
    "ina": {"alpha2": "ia", "slug": "interlingua"},
    "ind": {"alpha2": "id", "slug": "indonesian"},
    "isl": {"alpha2": "is", "slug": "icelandic"},
    "ita": {"alpha2": "it", "slug": "italian"},
    "jpn": {"alpha2": "ja", "slug": "japanese"},
    "kan": {"alpha2": "kn", "slug": "kannada"},
    "kat": {"alpha2": "ka", "slug": "georgian"},
    "kaz": {"alpha2": "kk", "slug": "kazakh"},
    "khm": {"alpha2": "km", "slug": "cambodian-khmer"},
    "kin": {"alpha2": "rw", "slug": "kinyarwanda"},
    "kor": {"alpha2": "ko", "slug": "korean"},
    "kur": {"alpha2": "ku", "slug": "kurdish"},
    "lav": {"alpha2": "lv", "slug": "latvian"},
    "lit": {"alpha2": "lt", "slug": "lithuanian"},
    "ltz": {"alpha2": "lb", "slug": "luxembourgish"},
    "mal": {"alpha2": "ml", "slug": "malayalam"},
    "mar": {"alpha2": "mr", "slug": "marathi"},
    "mkd": {"alpha2": "mk", "slug": "macedonian"},
    "mon": {"alpha2": "mn", "slug": "mongolian"},
    "msa": {"alpha2": "ms", "slug": "malay"},
    "mya": {"alpha2": "my", "slug": "burmese"},
    "nav": {"alpha2": "nv", "slug": "navajo"},
    "nep": {"alpha2": "ne", "slug": "nepali"},
    "nld": {"alpha2": "nl", "slug": "dutch"},
    "nor": {"alpha2": "no", "slug": "norwegian"},
    "oci": {"alpha2": "oc", "slug": "occitan"},
    "pan": {"alpha2": "pa", "slug": "punjabi"},
    "pol": {"alpha2": "pl", "slug": "polish"},
    "por": {"alpha2": "pt", "slug": "portuguese"},
    "por-BR": {"alpha2": "pt", "slug": "brazillian-portuguese", "country": "BR"},
    "pus": {"alpha2": "ps", "slug": "pashto"},
    "ron": {"alpha2": "ro", "slug": "romanian"},
    "rus": {"alpha2": "ru", "slug": "russian"},
    "sin": {"alpha2": "si", "slug": "sinhala"},
    "slk": {"alpha2": "sk", "slug": "slovak"},
    "slv": {"alpha2": "sl", "slug": "slovenian"},
    "sme": {"alpha2": "se", "slug": "northen-sami"},
    "snd": {"alpha2": "sd", "slug": "sindhi"},
    "som": {"alpha2": "so", "slug": "somali"},
    "spa": {"alpha2": "es", "slug": "spanish"},
    "sqi": {"alpha2": "sq", "slug": "albanian"},
    "srp": {"alpha2": "sr", "slug": "serbian"},
    "sun": {"alpha2": "su", "slug": "sundanese"},
    "swa": {"alpha2": "sw", "slug": "swahili"},
    "swe": {"alpha2": "sv", "slug": "swedish"},
    "tam": {"alpha2": "ta", "slug": "tamil"},
    "tat": {"alpha2": "tt", "slug": "tatar"},
    "tel": {"alpha2": "te", "slug": "telugu"},
    "tgl": {"alpha2": "tl", "slug": "tagalog"},
    "tha": {"alpha2": "th", "slug": "thai"},
    "tuk": {"alpha2": "tk", "slug": "turkmen"},
    "tur": {"alpha2": "tr", "slug": "turkish"},
    "ukr": {"alpha2": "uk", "slug": "ukranian"},
    "urd": {"alpha2": "ur", "slug": "urdu"},
    "uzb": {"alpha2": "uz", "slug": "uzbek"},
    "vie": {"alpha2": "vi", "slug": "vietnamese"},
    "yor": {"alpha2": "yo", "slug": "yoruba"},
    "zho": {"alpha2": "zh", "slug": "chinese-bg-code"},
}

SLUG_TO_LANGUAGE = {value["slug"]: (key, value) for key, value in LANGUAGE_SLUGS.items()}
ALIAS_ALPHA3 = {
    "cze": "ces",
    "dut": "nld",
    "fre": "fra",
    "ger": "deu",
    "gre": "ell",
    "ice": "isl",
    "per": "fas",
    "rum": "ron",
}

_UNITS = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
    "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth",
    "eighteenth", "nineteenth",
)
_ORDINALS = {name: number for number, name in enumerate(_UNITS, 1)}
for _tens, _ordinal, _cardinal in ((20, "twentieth", "twenty"), (30, "thirtieth", "thirty"), (40, "fortieth", "forty")):
    _ORDINALS[_ordinal] = _tens
    _ORDINALS.update({f"{_cardinal}{sep}{name}": _tens + n for n, name in enumerate(_UNITS[:9], 1) for sep in " -"})
_ORDINAL_NAMES = {number: name for name, number in _ORDINALS.items() if " " not in name}

_SEASON_NUMBER = re.compile(r"\bseason\s{1,4}(\d{1,2})\b", re.I)
_SEASON_ORDINAL = re.compile(r"\b((?:[a-z]{1,12}[ -])?[a-z]{1,16}|\d{1,2}(?:st|nd|rd|th))\s{1,4}season\b", re.I)
# A season that a name gives before a separate episode number: "S2 - 05", "Season 2 Episode 5"
_NAME_SEASON = re.compile(r"(?<![a-z0-9])s(?:eason[ ._-]{0,2})?(\d{1,2})(?![a-z0-9])", re.I)
# Normalized names that may start counting again, without telling the season: "Foo The Final Season", "Foo II"
_UNKNOWN_SEASON_WORD = re.compile(r"\bseason\b")
_UNKNOWN_SEASON_SUFFIX = re.compile(r"(?<=\S )(?:i{2,3}|iv|vi{0,3}|ix|[2-9])$")
_LATER_PART = re.compile(r"\b(?:part|cour) (?:i{2,3}|iv|vi{0,3}|ix|[2-9])\b|\b(?:2nd|second) (?:part|cour)\b")
_YEAR = re.compile(r"\((?:19|20)\d{2}\)")
_SEASON_EPISODE = re.compile(
    r"(?<![a-z0-9])s(\d{1,2})[ ._-]{0,4}e(?:p)?[ ._-]{0,4}(\d{1,4})([a-d](?![a-z]))?(?!\d)",
    re.I,
)
_CROSS = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})([a-d](?![a-z]))?(?!\d)", re.I)
_EPISODE = re.compile(
    r"(?<![a-z0-9])e(?:p(?:isode)?)?[ ._+-]{0,4}(\d{1,4})([a-d](?![a-z]))?(?!\d|st|nd|rd|th|e(?![a-z]))",
    re.I,
)
# What follows the number if a file holds several episodes ("E02", "-02", "& 02"), or a recap in between ("07.5").
_MORE_EPISODES = re.compile(
    r"[\s._]{0,4}[-~&+,]?[\s._]{0,4}e(?:p)?\d{1,4}(?!\d|e(?![a-z]))|"
    r"(?:[-~]\d{2}|(?<=\d{3})[-~]\d{3})(?:v\d)?(?![\da-z])|\s{0,4}[&+]\s{0,4}\d{1,3}(?![\da-z])|"
    r"\.5(?=[\s._]{0,4}(?:[-\[(]|v\d|\d{3,4}[pi]|$))",
    re.I,
)
_BRACKETS = re.compile(r"\[[^\[\]]*\]")
_PARENTHESES = re.compile(r"\([^()]*\)")
_RELEASE_TAG = re.compile(
    r"(?<![a-z0-9])(?:\d{3,4}[pi]|\d{3,4}x\d{3,4}|\d+bit|[xh][ .]?26[45]|hevc|avc|xvid|divx|hdtv|pdtv|dsr|"
    r"web(?:[ .-]?(?:dl|rip))?|b[dr]rip|blu-?ray|dvd(?:rip)?|remux|proper|repack|rerip|internal|"
    r"aac|ac3|dts|ddp?|flac|track\d+|v\d)(?![a-z])",
    re.I,
)
# Numbers that are not episodes: "S01", "season.1", "Vol 2", "2nd", "4K", "60fps", "5.1", "mp4"
_OTHER_NUMBER = re.compile(
    r"(?<![a-z0-9])(?:s(?:eason)?|vol(?:ume)?|part|movie|ova|disc|disk|cd)[ ._-]{0,2}\d+|"
    r"(?<![a-z0-9])(?:\d{1,2}(?:st|nd|rd|th)|[48]k|3d|\d{2,3}fps|2[3-9]\.\d{2,3}(?:fps)?)(?![a-z0-9])|"
    r"(?<!\d)[1-9]\.[01](?!\d)|(?<![\d.])\d\.\d(?![\d.])|mp[34]",
    re.I,
)
_NOT_AN_EPISODE = re.compile(r"(?<![a-z])(?:preview|trailer|teaser|creditless|ncop|nced)(?![a-z])", re.I)
# Tracks that translate only a few lines. Subsarr does not mark them, and they are useless as a full subtitle.
_PARTIAL = re.compile(
    r"[\[(]forced[\])]|(?<![a-z])forced[ ._-]{0,4}\.[a-z]{3}$|"
    r"(?<![a-z])signs?[ ._&+-]{0,6}(?:and[ ._-]{0,4})?songs?(?![a-z])",
    re.I,
)
_DISC = re.compile(r"(?<![a-z0-9])(?:cd|disc|disk)[ ._-]?\d(?!\d)", re.I)
_PLACEHOLDER_TITLE = re.compile(r"(?:(?:episode|part|chapter) ?)?\d{0,6}|tb[ad]")
_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_TRAILING_SEASON_NUM_RE = re.compile(r"\s{1,4}season\s{1,4}\d{1,2}$", re.I)
_LEADING_PLAIN_SEP_RE = re.compile(r"\s{0,4}(\d{1,3})()(?=\s{0,4}[-_.])", re.I)
_LEADING_PLAIN_END_RE = re.compile(r"\s{0,4}(\d{1,3})()(?=\s{0,4}(?:[a-z]{2})?$)", re.I)


def _norm_words(text):
    """Lowercase words only, so names from different sources can be compared."""
    text = (text or "").lower().replace("&", " and ")
    text = re.sub(r"['\u2019`]", "", text)
    return " ".join(re.findall(r"[^\W_]+", text))


def _language_key(name):
    """'Farsi/Persian', 'farsi_persian' and 'Farsi Persian' are the same language."""
    key = re.sub(r"[\W_]+", "", (name or "").lower())
    # Subscene misspelled these, but not in every archive.
    return key.replace("brazillian", "brazilian").replace("ukranian", "ukrainian")


def _slug(title):
    title = unicodedata.normalize("NFKD", _YEAR.sub("", title or ""))
    return _norm_words("".join(char for char in title if not unicodedata.combining(char))).replace(" ", "-")


def _same_title(first, second):
    slug = _slug(first)
    return bool(slug) and slug == _slug(second)


def _title_season(title):
    """Season number in a Subscene title ('Kim Possible - Second Season', 'Foo Season 2'), or None."""
    match = _SEASON_NUMBER.search(title or "")
    return int(match.group(1)) if match else _ordinal_season(title)


def _ordinal_season(title):
    """Season number if it is given as an ordinal ('Second Season', '2nd Season'), or None."""
    for ordinal in _SEASON_ORDINAL.findall(title or ""):
        ordinal = ordinal.lower()
        if ordinal[0].isdigit():
            return int(ordinal[:-2])
        # Either "twenty-first", or "second" with the word before it.
        found = _ORDINALS.get(ordinal) or _ORDINALS.get(re.split(r"[ -]", ordinal)[-1])
        if found:
            return found
    return None


def _title_without_season(title):
    """Strip trailing Subscene season suffixes in linear time."""
    text = str(title or "").rstrip()
    if not text:
        return ""
    stripped = _TRAILING_SEASON_NUM_RE.sub("", text)
    if stripped != text:
        return stripped.rstrip()
    lower = text.lower()
    if lower.endswith(" season"):
        head, sep, tail = text.rpartition(" - ")
        if sep and head.strip() and len(tail) <= 40:
            return head.rstrip()
        name = _ORDINAL_NAMES.get(_ordinal_season(text), "")
        if name:
            for variant in {name, name.replace("-", " ")}:
                suffix = f" {variant} season"
                if lower.endswith(suffix):
                    return text[: -len(suffix)].rstrip()
    return text


class _ParsedName:
    """What the name of a subtitle file says about the episode it belongs to."""

    def __init__(self, item, series=None, title=None):
        self.item = item
        filename = str(item.get("filename") or "")
        self.pack = item.get("subscene_id") or item.get("id")
        item_title = str(item.get("title") or "")
        self.title_season = _title_season(item_title)
        self.season = None
        self.episode = None
        self.part = ""
        self.name = ""
        # "Trailer Park Boys" is not a trailer.
        known = _norm_words(f"{series or ''} {title or ''}").split()
        self.usable = all(word.lower() in known for word in _NOT_AN_EPISODE.findall(filename))
        page = _PARENTHESES.sub(" ", item_title)
        self.unknown_season = self._may_start_again(page, series, self.title_season)

        filename = re.sub(r"\.[a-z0-9]{2,4}$", "", filename, flags=re.I)
        text = _BRACKETS.sub(" ", filename)

        numbering = next((pattern for pattern in (_SEASON_EPISODE, _CROSS) if pattern.search(text)), None)
        if not numbering and _SEASON_EPISODE.search(filename):
            text, numbering = filename, _SEASON_EPISODE
        if numbering:
            match = numbering.search(text)
            self.season, self.episode = int(match.group(1)), int(match.group(2))
            self.part = (match.group(3) or "").lower()
        else:
            match = _EPISODE.search(text) or self._plain_number(text, series)
            if match:
                self.episode, self.part = int(match.group(1)), (match.group(2) or "").lower()
                before = re.sub(r"[._]", " ", text[: match.start()])
                season = _NAME_SEASON.search(text)
                self.season = int(season.group(1)) if season else _ordinal_season(before)
                if self._may_start_again(before, series, self.season or self.title_season):
                    self.season, self.unknown_season = None, True

        if match:
            rest = text[match.end() :]
            others = {(int(m.group(1)), int(m.group(2))) for m in numbering.finditer(rest)} if numbering else set()
            if _MORE_EPISODES.match(text, match.end()) or others - {(self.season, self.episode)}:
                # Several episodes in one file never fit a single one.
                self.usable = False
            tag = _RELEASE_TAG.search(rest)
            self.name = rest[: tag.start()] if tag else rest

    @staticmethod
    def _may_start_again(text, series, season):
        """Whether the text names a part or a season that may count from 1 again, without telling which season it is."""
        normalized = _norm_words(text)
        found = _LATER_PART.search(normalized)
        if not found and season is None:
            found = _UNKNOWN_SEASON_WORD.search(normalized) or _UNKNOWN_SEASON_SUFFIX.search(normalized)
        # "Season of the Witch" has the word in its own name.
        return bool(found) and f" {found.group()} " not in f" {_norm_words(series)} "

    @staticmethod
    def _plain_number(text, series):
        """The episode number in names such as 'LoGH001', '01en' or '03 - Walk of Doom', and the half ('12B')."""
        text = _PARENTHESES.sub(lambda m: " " * len(m.group()), text)
        leading = _LEADING_PLAIN_SEP_RE.match(text) or _LEADING_PLAIN_END_RE.match(text)
        # The first number of "24 - 05" and "2.Broke.Girls.05" belongs to the series.
        if leading and not (_norm_words(series) and _norm_words(text).startswith(f"{_norm_words(series)} ")):
            return leading
        for other in (_RELEASE_TAG, _OTHER_NUMBER):
            text = other.sub(lambda m: " " * len(m.group()), text)
        in_series = set(re.findall(r"\d+", series or ""))
        numbers = [
            match
            for match in re.finditer(r"(?<!\d)(\d{1,3})(?!\d)([a-d](?![a-z0-9]))?", text, re.I)
            if match.group(1) not in in_series
        ]
        return numbers[0] if len(numbers) == 1 else None

    @property
    def label(self):
        return self.episode, self.part

    def has_number_of(self, video):
        if self.episode is None:
            return False
        video_season = _safe_int((video or {}).get("season"))
        video_episode = _safe_int((video or {}).get("episode"))
        if video_episode is None:
            return False
        if self.season is not None:
            return (self.season, self.episode) == (video_season, video_episode)
        if self.unknown_season:
            return False
        if self.title_season is not None:
            return (self.title_season, self.episode) == (video_season, video_episode)
        if not video_season:
            # A bare number is too ambiguous for a special (it could be an OVA, a disc, anything):
            # specials only match through an explicit season marker (S00E01) or the title's own season.
            return False
        absolute = _safe_int((video or {}).get("absolute_episode"))
        if absolute:
            return self.episode == absolute
        return video_season == 1 and self.episode == video_episode

    def matched_numbers(self, video):
        """Season and episode to compare with the video, in the numbering of the video."""
        if self.has_number_of(video):
            return _safe_int((video or {}).get("season")), _safe_int((video or {}).get("episode"))
        return self.season, self.episode

    def in_season_of(self, video):
        video_season = _safe_int((video or {}).get("season"))
        season = self.title_season if self.season is None else self.season
        return not video_season or season in (None, video_season)

    def has_exact_title(self, wanted):
        return _norm_words(self.name) == wanted

    def has_title(self, wanted):
        # has_title() marks a pack "confirmed", which sets the reference episode set and can reject
        # correctly numbered files from other packs. A loose ratio risks confirming the wrong episode
        # ("Walk of Doom" vs. "Talk of Doom"), so only near-identical titles count beyond exact/prefix.
        names = {_norm_words(self.name), _norm_words(_PARENTHESES.sub(" ", self.name))} - {""}
        return any(
            name == wanted
            or name.startswith(wanted + " ")
            or SequenceMatcher(None, name, wanted).ratio() >= 0.92
            for name in names
        )


def _select_episode(items, video):
    """Return the parsed names that belong to the episode, each carrying its own file numbers."""
    video = video or {}
    episode_title = video.get("title") or video.get("episode_title")
    wanted = _norm_words(episode_title)
    if _PLACEHOLDER_TITLE.fullmatch(wanted):
        wanted = None

    series = video.get("series")
    video_season = _safe_int(video.get("season"))
    video_episode = _safe_int(video.get("episode"))
    parsed = [p for p in (_ParsedName(item, series, episode_title) for item in items) if p.usable]
    numbered = [p for p in parsed if p.has_number_of(video)]
    exact = [p for p in parsed if wanted and p.in_season_of(video) and p.has_exact_title(wanted)]
    confirmed = [p for p in numbered if wanted and p.has_title(wanted)]

    # The title alone is enough only if it always stands for the same episode.
    renumbered = []
    if len({(p.season, p.title_season, p.episode) for p in exact}) == 1:
        renumbered = [p for p in exact if p not in confirmed]
    renumbered_packs = {p.pack for p in renumbered}

    packs = {}
    for p in parsed:
        if p.episode is not None and p.in_season_of(video):
            packs.setdefault(p.pack, set()).add(p.label)
    reference = max((packs.get(p.pack, set()) for p in confirmed), key=len, default=set())

    others = []
    for p in numbered:
        if p in confirmed:
            continue
        labels = packs.get(p.pack, set())
        if p.part or any(part and episode <= p.episode for episode, part in labels):
            # Half an episode, or numbers that have shifted because of the halves before it.
            continue
        if p.pack in renumbered_packs:
            continue
        if (confirmed or renumbered) and wanted and re.search(r"[^\W\d_]{3}", p.name):
            # Carries another title, while there are files with the right one.
            continue
        if len(labels) > 2 and len(reference) > 2 and labels - reference:
            # Has episodes that a correctly numbered upload does not have.
            continue
        others.append(p)

    selected = confirmed + renumbered + others
    if selected:
        return selected

    if video_season is None or video_episode is None:
        return []

    # A file name without any number: rely on the release names if the file was uploaded on its own.
    pack_counts = Counter(p.pack for p in parsed)
    single = {pack for pack, count in pack_counts.items() if count == 1}
    for p in parsed:
        if p.episode is None and p.pack in single:
            releases = p.item.get("releases")
            found = {
                (int(s), int(e))
                for release in (releases if isinstance(releases, list) else [])
                for s, e, _ in _SEASON_EPISODE.findall(str(release))
            }
            if found == {(video_season, video_episode)}:
                selected.append(p)
    return selected


class SubsarrProvider:
    def __init__(self):
        self._searches = {}
        self._languages_cache = {}

    def search(self, video, languages, config):
        base_url = _base_url(config)
        requested = _requested_language_groups(languages)
        if not requested:
            return []
        video = dict(video or {})
        kind = video.get("kind")
        if kind not in {"movie", "episode"}:
            return []

        is_episode = kind == "episode"
        title = _title(video)
        imdb_id = _imdb_id(video)
        season = _safe_int(video.get("season")) if is_episode else None

        # Subsarr returns everything for an empty slug, so a title such as "???" has none to search for.
        title_slug = _slug(title)
        slugs = [title_slug] if title_slug else []
        if is_episode and slugs and season in _ORDINAL_NAMES:
            # The pages of single seasons. Subscene V2 has no IMDb ids, so this is the only way to find them.
            slugs.append(f"{slugs[0]}-{_ORDINAL_NAMES[season]}-season")

        stored_languages = self._stored_languages(base_url, config)
        results = []
        seen = set()

        for lang_group in requested:
            stored_names = stored_languages.get(_language_key(lang_group["slug"]), [])
            if not stored_names:
                continue

            # The year is not part of the search: Subsarr has none for the imported subtitles.
            imdb_items = []
            for stored_name in stored_names:
                if imdb_id:
                    imdb_items.extend(self._search_all(base_url, config, language=stored_name, imdb_id=imdb_id))

            selection = _select_matching_items(imdb_items, video, is_episode, lang_group)

            # Fall back to the title slug if IMDb yielded no usable match for the requested
            # episode or language variant. The slug is indexed, a text query is not.
            if not selection:
                slug_items = []
                for stored_name in stored_names:
                    for slug in slugs:
                        found = self._search_all(base_url, config, language=stored_name, slug=slug)
                        slug_items.extend(item for item in found if not (imdb_id and item.get("imdb_id")))
                selection = _select_matching_items(slug_items, video, is_episode, lang_group)

            row_language = (lang_group["alpha3"], lang_group)
            for item, file_season, file_episode in selection:
                imdb_match = bool(imdb_id) and item.get("imdb_id") == imdb_id
                result = self._result(
                    video,
                    item,
                    row_language,
                    base_url,
                    file_season=file_season,
                    file_episode=file_episode,
                    imdb_match=imdb_match,
                )
                key = (
                    result["provider_payload"]["record_id"],
                    result["language"]["alpha3"],
                    result["language"].get("country_alpha2"),
                    result["language"]["hi"],
                )
                if key in seen:
                    continue
                seen.add(key)
                results.append(result)
                if len(results) >= MAX_RESULTS:
                    return _sort_results(results)
        return _sort_results(results)

    def download(self, provider_payload, language, config):
        del language
        payload = dict(provider_payload or {})
        url = payload.get("download_url")
        if not url:
            raise ValueError("subsarr download requires download_url")
        base_url = _base_url(config)
        _require_same_origin(url, _url_origin(base_url))
        body = self._http_get_bytes(url, config=config)
        body = _normalize_line_endings(body)
        return _content_payload(body, _subtitle_extension(payload.get("filename")) or "srt")

    def _stored_languages(self, base_url, config):
        """Language names as stored by Subsarr, keyed by their normalized form.

        Subsarr compares names exactly, and the stored form depends on the archive that was imported:
        "English" for Subscene Final and "english" for Subscene V2.
        """
        now = time.monotonic()
        cached = self._languages_cache.get(base_url)
        if cached and now - cached[0] < LANGUAGES_EXPIRATION_TIME:
            names = cached[1]
        else:
            url = f"{base_url}/api/v1/languages"
            payload = self._http_get_json(url, config=config)
            raw_items = payload.get("items") if isinstance(payload, dict) else []
            names = [
                item["name"]
                for item in (raw_items if isinstance(raw_items, list) else [])
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip()
            ]
            if names:
                self._languages_cache[base_url] = (now, names)

        stored = {}
        for name in names:
            stored.setdefault(_language_key(name), []).append(name)
        return stored

    def _search_all(self, base_url, config, **params):
        """Every result of a search. Kept for a while, because all episodes of a show need the same list."""
        key = (base_url, tuple(sorted(params.items())))
        now = time.monotonic()
        cached = self._searches.get(key)
        if cached and now - cached[0] < SEARCH_EXPIRATION_TIME:
            return cached[1]

        items = []
        for page in range(1, MAX_PAGES + 1):
            _sleep(config)
            found = self._search(base_url, {**params, "per_page": PAGE_SIZE, "page": page}, config)
            items.extend(found)
            if len(found) < PAGE_SIZE:
                break

        if len(self._searches) >= SEARCH_CACHE_SIZE:
            self._searches.clear()
        self._searches[key] = (time.monotonic(), items)
        return items

    def _search(self, base_url, params, config):
        url = f"{base_url}/api/v1/subtitles/search?{urllib.parse.urlencode(params)}"
        payload = self._http_get_json(url, config=config)
        items = payload.get("items", []) if isinstance(payload, dict) else []
        return items if isinstance(items, list) else []

    def _http_get_json(self, url, timeout=HTTP_TIMEOUT_SECONDS, config=None):
        body = self._http_get_bytes(url, timeout=timeout, config=config)
        return json.loads(body.decode("utf-8"))

    def _http_get_bytes(self, url, timeout=HTTP_TIMEOUT_SECONDS, config=None):
        expected_origin = _url_origin(_base_url(config)) if (config or {}).get("base_url") else _url_origin(url)
        url = _require_same_origin(url, expected_origin)
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,*/*"})
        opener = urllib.request.build_opener(_SubsarrRedirectHandler(expected_origin))
        last_error = None
        for attempt in range(3):
            try:
                with opener.open(request, timeout=timeout) as response:
                    data = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise ValueError("subsarr response exceeded size limit")
                    return data
            except urllib.error.HTTPError as error:
                last_error = error
                delay = _retry_delay_seconds(attempt, error)
                code = error.code
                error.close()
                if code < 500 or attempt == 2:
                    raise
                time.sleep(delay)
            except urllib.error.URLError as error:
                last_error = error
                if attempt == 2:
                    raise
                time.sleep(_retry_delay_seconds(attempt))
        if last_error:
            raise last_error
        return b""

    def _result(self, video, item, row_language, base_url, file_season=None, file_episode=None, imdb_match=False):
        alpha3, meta = row_language
        is_hi = bool(item.get("hi"))
        raw_releases = item.get("releases")
        releases = [str(release) for release in raw_releases if release] if isinstance(raw_releases, list) else []
        filename = str(item.get("filename") or "")
        release_info = ", ".join(releases) or filename
        item_title = str(item.get("title") or "")
        matches = derive_matches(
            video,
            item_title,
            release_info,
            season=file_season,
            episode=file_episode,
            imdb_match=imdb_match,
        )
        score = _score_matches(video, matches)
        display_alpha3 = "por" if alpha3 == "por-BR" else alpha3
        country = meta.get("country")
        download_url = _download_url(base_url, item.get("download_url"))
        language_block = {
            "alpha3": display_alpha3,
            "alpha2": meta["alpha2"],
            "hi": is_hi,
            "forced": False,
        }
        if country:
            language_block["country_alpha2"] = country
        return {
            "provider": PROVIDER_ID,
            "id": f"subsarr-{item.get('id')}-{display_alpha3}-{country.lower() if country else 'xx'}-{'hi' if is_hi else 'normal'}",
            "language": language_block,
            "release_info": release_info,
            "filename": filename,
            "matches": matches,
            "score": score,
            "score_without_hash": score,
            "score_out_of": 100,
            "hash_verifiable": False,
            "hearing_impaired_verifiable": True,
            "hearing_impaired": is_hi,
            "page_link": download_url,
            "display": {
                "source": "subsarr",
                "title": item_title,
                "release": release_info,
            },
            "provider_payload": {
                "provider": PROVIDER_ID,
                "schema": 1,
                "record_id": str(item.get("id")),
                "download_url": download_url,
                "filename": filename,
                "language": display_alpha3,
                "country_alpha2": country,
                "language_slug": item.get("language"),
                "language_name": _language_name(alpha3),
                "hi": is_hi,
            },
        }


def language_slug(language):
    code = _language_code(language)
    if code == "por" and _country(language) == "BR":
        code = "por-BR"
    meta = LANGUAGE_SLUGS.get(code)
    return meta["slug"] if meta else None


def derive_matches(video, title, release_info, season=None, episode=None, imdb_match=False):
    video = video or {}
    item_title = str(title or "")
    matches = []
    if video.get("kind") == "episode":
        if imdb_match:
            # Bazarr rejects episodes without "series", and titles often differ ("Foo (Original Title)").
            matches.extend(("series_imdb_id", "series"))
        if item_title and _same_title(video.get("series"), _title_without_season(item_title)):
            if "series" not in matches:
                matches.append("series")
        video_season = _safe_int(video.get("season"))
        video_episode = _safe_int(video.get("episode"))
        # Season 0 holds the specials.
        if video_season is not None and season == video_season:
            matches.append("season")
        if video_episode is not None and episode == video_episode:
            matches.append("episode")
    else:
        if imdb_match:
            matches.append("imdb_id")
        if _same_title(video.get("title"), item_title):
            matches.append("title")
        year = _safe_int(video.get("year"))
        if year is not None and str(year) in set(_tokens(f"{item_title} {release_info or ''}")):
            matches.append("year")
    return matches


def _score_matches(video, matches):
    match_set = set(matches)
    if (video or {}).get("kind") == "episode":
        score = 50
        if "series_imdb_id" in match_set:
            score += 20
        elif "series" in match_set:
            score += 15
        if "season" in match_set:
            score += 15
        if "episode" in match_set:
            score += 15
        return min(score, 100)
    score = 55
    if "imdb_id" in match_set:
        score += 25
    if "title" in match_set:
        score += 15
    if "year" in match_set:
        score += 5
    return min(score, 100)


def _is_valid_item(item):
    if not isinstance(item, dict):
        return False
    item_id = item.get("id")
    if item_id is None or isinstance(item_id, bool) or not str(item_id).strip():
        return False
    return bool(str(item.get("download_url") or "").strip())


def _select_matching_items(raw_items, video, is_episode, lang_group):
    """Filter raw search rows by format, partial/disc rules, episode match, and HI preference."""
    items = [
        item
        for item in raw_items
        if _is_valid_item(item)
        and str(item.get("format") or "srt").lower() in SUBTITLE_FORMATS
        and not _PARTIAL.search(str(item.get("filename") or ""))
    ]
    if is_episode:
        # Not simply video.season/video.episode: a file whose number is not the one of the video
        # must not claim a match it did not earn.
        selection = [(p.item, *p.matched_numbers(video)) for p in _select_episode(items, video)]
    else:
        selection = [
            (item, None, None)
            for item in items
            if not _DISC.search(str(item.get("filename") or ""))
        ]
    # A regular request accepts HI too. Bazarr prefers the others, and drops HI if the profile excludes it.
    return [
        entry
        for entry in selection
        if lang_group["want_regular"] or (bool(entry[0].get("hi", False)) and lang_group["want_hi"])
    ]


def _base_url(config):
    base_url = str((config or {}).get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("subsarr base_url must be specified")
    _url_origin(base_url)
    return base_url


def _requested_languages(languages):
    requested = []
    seen = set()
    for language in languages or []:
        # Subsarr returns full subtitles and cannot verify forced status, so a
        # forced-only request must be skipped instead of surfacing regular subs.
        if isinstance(language, dict) and language.get("forced"):
            continue
        slug = language_slug(language)
        code = _language_code(language)
        if code == "por" and _country(language) == "BR":
            code = "por-BR"
        if not slug or code not in LANGUAGE_SLUGS:
            continue
        hi = bool(language.get("hi")) if isinstance(language, dict) else False
        key = (code, hi)
        if key in seen:
            continue
        seen.add(key)
        meta = dict(LANGUAGE_SLUGS[code])
        meta.update({"alpha3": code, "hi": hi, "name": _language_name(code)})
        requested.append(meta)
    return requested


def _requested_language_groups(languages):
    groups = {}
    order = []
    for entry in _requested_languages(languages):
        code = entry["alpha3"]
        if code not in groups:
            group = dict(entry)
            group["want_regular"] = False
            group["want_hi"] = False
            groups[code] = group
            order.append(code)
        if entry["hi"]:
            groups[code]["want_hi"] = True
        else:
            groups[code]["want_regular"] = True
    return [groups[code] for code in order]


def _download_url(base_url, download_url):
    if not download_url:
        return download_url
    base = urllib.parse.urlparse(base_url)
    parsed = urllib.parse.urlparse(str(download_url))
    base_path = base.path.rstrip("/")
    if not parsed.scheme and not parsed.netloc:
        # Relative URL: anchor on the configured base_url (scheme, host, prefix).
        return urllib.parse.urljoin(base_url.rstrip("/") + "/", str(download_url).lstrip("/"))
    # Absolute URL from the Subsarr response. Subsarr builds it from only scheme and
    # host (from the upstream request), so behind a TLS-terminating or path-prefixing
    # reverse proxy it can drop the configured scheme and prefix. Rebuild the scheme,
    # host, and prefix from the configured base_url while keeping the response path and
    # query (which may carry download tokens).
    path = parsed.path
    if base_path and not path.startswith(base_path + "/") and path != base_path:
        path = base_path + path
    return urllib.parse.urlunparse((base.scheme, base.netloc, path, parsed.params, parsed.query, parsed.fragment))


def _language_name(code):
    if code == "por-BR":
        return "Brazilian Portuguese"
    slug = LANGUAGE_SLUGS.get(code, {}).get("slug", str(code or ""))
    return slug.replace("-", " ").replace("_", " ").title()


def _imdb_id(video):
    video = video or {}
    if video.get("kind") == "episode":
        return video.get("series_imdb_id")
    return video.get("imdb_id")


def _title(video):
    video = video or {}
    return video.get("series") if video.get("kind") == "episode" else video.get("title")


def _language_code(language):
    if isinstance(language, str):
        code = language
    elif isinstance(language, dict):
        code = language.get("alpha3") or language.get("code") or language.get("alpha2") or ""
    else:
        code = ""
    code = str(code)
    if code in LANGUAGE_SLUGS:
        return code
    code = code.lower()
    if len(code) == 2:
        for alpha3, meta in LANGUAGE_SLUGS.items():
            if meta["alpha2"] == code and alpha3 != "por-BR":
                return alpha3
    return ALIAS_ALPHA3.get(code, code)


def _country(language):
    if not isinstance(language, dict):
        return None
    value = language.get("country") or language.get("country_alpha2") or language.get("region")
    if not value and str(language.get("alpha3") or "").lower() in {"por-br", "pt-br"}:
        value = "BR"
    return str(value).upper() if value else None


def _sort_results(results):
    return sorted(results, key=lambda item: item["score"], reverse=True)


def _normalize_line_endings(body):
    return (body or b"").replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _content_payload(body, extension, empty=False):
    data = body or b""
    return {
        "content_b64": base64.b64encode(data).decode("ascii"),
        "content_sha256": hashlib.sha256(data).hexdigest(),
        "format": (extension or "srt").lstrip(".").lower(),
        "empty": bool(empty),
    }


def _subtitle_extension(name):
    lower_name = str(name or "").lower()
    for extension in SUBTITLE_EXTENSIONS:
        if lower_name.endswith(extension):
            return extension.lstrip(".")
    return None


RETRY_BACKOFF_SECONDS = 0.5
RETRY_BACKOFF_CAP_SECONDS = 4.0


def _retry_delay_seconds(attempt, error=None):
    headers = getattr(error, "headers", None) if error is not None else None
    raw = headers.get("Retry-After") if headers else None
    if raw is not None:
        try:
            seconds = float(str(raw).strip())
            if seconds >= 0:
                return min(seconds, RETRY_BACKOFF_CAP_SECONDS)
        except (TypeError, ValueError):
            pass
    return min(RETRY_BACKOFF_SECONDS * (2 ** max(attempt, 0)), RETRY_BACKOFF_CAP_SECONDS)


def _url_origin(url):
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        port = parts.port
    except ValueError as exc:
        raise ValueError("subsarr URL must use http:// or https://") from exc
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("subsarr URL must use http:// or https://")
    default_port = 443 if scheme == "https" else 80
    return (scheme, host, port or default_port)


def _require_same_origin(url, expected_origin):
    if _url_origin(url) != expected_origin:
        raise ValueError("subsarr URL must match configured base_url origin")
    return str(url)


class _SubsarrRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow http/https redirects only within the configured Subsarr origin."""

    def __init__(self, expected_origin=None):
        self._expected_origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            origin = self._expected_origin or _url_origin(req.full_url)
            _require_same_origin(resolved, origin)
        except ValueError:
            if fp is not None:
                fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _sleep(config):
    try:
        delay = int((config or {}).get("request_delay_ms") or 0)
    except (TypeError, ValueError):
        delay = 0
    if delay > 0:
        time.sleep(min(delay, 5000) / 1000.0)


def _tokens(value):
    normalized = _normalize(value)
    return [token for token in _NON_ALNUM_RE.split(normalized) if token]


def _normalize(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char))
    return _WS_RE.sub(" ", value.lower()).strip()


def _safe_int(value):
    if isinstance(value, (list, tuple)):
        return next((v for item in value if (v := _safe_int(item)) is not None), None)
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
