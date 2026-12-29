import base64
import hashlib
import importlib.util
import io
import time
import urllib.parse
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subsarr"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

URL = "https://subsarr.test"
ENGLISH = [{"alpha3": "eng", "alpha2": "en", "hi": False}]


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "subsarr_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def _item(
    filename,
    title="Kim Possible - First Season",
    pack="1",
    language="English",
    hi=False,
    releases=(),
    imdb_id="tt0278866",
    slug="kim-possible",
):
    fmt = filename.rsplit(".", 1)[-1] if isinstance(filename, str) and "." in filename else "srt"
    return {
        "id": f"{pack}/{filename}",
        "subscene_id": pack,
        "title": title,
        "slug": slug,
        "imdb_id": imdb_id,
        "language": language,
        "hi": hi,
        "releases": list(releases),
        "filename": filename,
        "format": fmt,
        "download_url": f"{URL}/api/v1/subtitles/{pack}/download",
    }


def _episode(season, episode, title, series="Kim Possible", imdb_id="tt0278866", absolute=None, year=2002):
    return {
        "kind": "episode",
        "series": series,
        "season": season,
        "episode": episode,
        "title": title,
        "year": year,
        "series_imdb_id": imdb_id,
        "absolute_episode": absolute,
    }


class _FakeSubsarrServer:
    """In-memory Subsarr API applying exact language, imdb_id, and slug matching."""

    def __init__(
        self,
        items,
        languages=("English", "Arabic", "Farsi/Persian", "Brazillian Portuguese"),
    ):
        self.items = list(items)
        self.languages = list(languages)
        self.language_calls = 0
        self.searches = []

    def handle(self, url, timeout=30, config=None):
        del timeout, config
        parsed = urllib.parse.urlparse(url)
        if parsed.path.endswith("/api/v1/languages"):
            self.language_calls += 1
            return {"items": [{"name": name, "count": 1} for name in self.languages]}
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.searches.append(query)
        found = [
            item
            for item in self.items
            if all(item.get(name) == query[name] for name in ("language", "imdb_id", "slug") if name in query)
        ]
        page = int(query.get("page", "1"))
        size = int(query.get("per_page", "200"))
        return {"items": found[(page - 1) * size : page * size], "total_items": len(found)}


SECOND = "Kim Possible - Second Season"
TITLED = [
    _item(f"Kim Possible - S02E{n:02} - {name}.srt", SECOND, "titled")
    for n, name in (
        (9, "Two to Tutor"),
        (10, "Vir-Tu-Ron"),
        (11, "The Fearless Ferret"),
        (12, "Exchange"),
    )
]
SHIFTED = [_item(f"Kim S2 E{n}.srt", SECOND, "shifted") for n in ("8", "9", "10", "11", "12A", "12B")]


class SubsarrProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _find(self, server, video, languages=None, base_url=URL):
        provider = self.mod.SubsarrProvider()
        provider._http_get_json = server.handle
        return provider.search(video, languages or ENGLISH, {"base_url": base_url, "request_delay_ms": 0})

    def _names(self, server, video, languages=None):
        return [row["filename"] for row in self._find(server, video, languages)]

    def test_base_url_is_required_and_must_include_scheme(self):
        provider = self.mod.SubsarrProvider()
        with self.assertRaises(ValueError):
            provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "eng"}], {})
        with self.assertRaises(ValueError):
            provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "eng"}], {"base_url": "subsarr.local"})

    def test_language_is_sent_the_way_it_is_stored(self):
        for stored in ("English", "english"):
            with self.subTest(stored=stored):
                server = _FakeSubsarrServer([_item("Kim S1 E1.srt", language=stored)], languages=[stored])
                self.assertEqual(self._names(server, _episode(1, 1, "Crush")), ["Kim S1 E1.srt"])
                self.assertEqual({search["language"] for search in server.searches}, {stored})

    def test_language_names_with_other_spellings(self):
        cases = [
            ("Farsi/Persian", {"alpha3": "fas"}, "fas", None),
            ("farsi_persian", {"alpha3": "fas"}, "fas", None),
            ("Brazillian Portuguese", {"alpha3": "por", "country_alpha2": "BR"}, "por", "BR"),
            ("brazillian-portuguese", {"alpha3": "por", "country_alpha2": "BR"}, "por", "BR"),
            ("Ukrainian", {"alpha3": "ukr"}, "ukr", None),
            ("ukranian", {"alpha3": "ukr"}, "ukr", None),
            ("Cambodian/Khmer", {"alpha3": "khm"}, "khm", None),
            ("Chinese BG code", {"alpha3": "zho"}, "zho", None),
        ]
        for stored_name, requested, expected_alpha3, expected_country in cases:
            with self.subTest(name=stored_name):
                server = _FakeSubsarrServer([_item("Kim S1 E1.srt", language=stored_name)], languages=[stored_name])
                found = self._find(server, _episode(1, 1, "Crush"), [requested])
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["language"]["alpha3"], expected_alpha3)
                self.assertEqual(found[0]["language"].get("country_alpha2"), expected_country)

    def test_languages_are_requested_once_per_provider_instance(self):
        server = _FakeSubsarrServer([_item("Kim S1 E1.srt")])
        provider = self.mod.SubsarrProvider()
        provider._http_get_json = server.handle
        for _ in range(3):
            provider.search(_episode(1, 1, "Crush"), ENGLISH, {"base_url": URL})
        self.assertEqual(server.language_calls, 1)

    def test_language_that_subsarr_does_not_have_returns_empty_without_searching(self):
        server = _FakeSubsarrServer([_item("Kim S1 E1.srt")])
        self.assertEqual(self._find(server, _episode(1, 1, "Crush"), [{"alpha3": "fra"}]), [])
        self.assertEqual(server.searches, [])

    def test_imdb_match_sets_series_imdb_id_and_works_for_alternate_titles(self):
        server = _FakeSubsarrServer(
            [
                _item(
                    "LoGH001.srt",
                    title="Legend of the Galactic Heroes (Ginga Eiyuu Densetsu)",
                    imdb_id="tt0096633",
                    slug="legend-of-the-galactic-heroes-ginga-eiyuu-densetsu",
                )
            ]
        )
        video = _episode(
            1, 1, "In the Eternal Night", series="Legend of the Galactic Heroes", imdb_id="tt0096633", absolute=1, year=1988
        )
        results = self._find(server, video)
        self.assertEqual(len(results), 1)
        self.assertTrue({"series_imdb_id", "series", "season", "episode"}.issubset(results[0]["matches"]))

    def test_specials_match_season_zero(self):
        server = _FakeSubsarrServer([_item("Kim Possible - S00E04 - Crush.srt")])
        results = self._find(server, _episode(0, 4, "Crush"))
        self.assertEqual(len(results), 1)
        self.assertTrue({"season", "episode"}.issubset(results[0]["matches"]))

    def test_movie_found_without_year_and_skips_multi_disc_files(self):
        server = _FakeSubsarrServer(
            [
                _item("Dune.2021.srt", title="Dune", imdb_id="tt1160419", slug="dune"),
                _item("Dune.2021.CD1.srt", title="Dune", imdb_id="tt1160419", slug="dune"),
            ]
        )
        results = self._find(server, {"kind": "movie", "title": "Dune", "year": 2021, "imdb_id": "tt1160419"})
        self.assertEqual([r["filename"] for r in results], ["Dune.2021.srt"])
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertTrue(all("year" not in search for search in server.searches))

    def test_all_pages_are_read_once_and_cached_across_episodes(self):
        items = [_item(f"Kim Possible - S01E{n:03}.srt", pack=str(n)) for n in range(1, 451)]
        server = _FakeSubsarrServer(items)
        provider = self.mod.SubsarrProvider()
        provider._http_get_json = server.handle
        for number in (1, 250, 450):
            found = provider.search(_episode(1, number, None), ENGLISH, {"base_url": URL})
            self.assertEqual([row["filename"] for row in found], [f"Kim Possible - S01E{number:03}.srt"])
        self.assertEqual([search["page"] for search in server.searches], ["1", "2", "3"])

    def test_regular_hi_and_forced_language_filtering(self):
        items = [_item("Kim S1 E1.HI.srt", hi=True), _item("Kim S1 E1.srt", pack="2")]
        cases = [
            (ENGLISH, ["Kim S1 E1.HI.srt", "Kim S1 E1.srt"]),
            ([{"alpha3": "eng", "hi": True}], ["Kim S1 E1.HI.srt"]),
            ([{"alpha3": "eng", "forced": True}], []),
        ]
        for langs, expected in cases:
            with self.subTest(langs=langs):
                server = _FakeSubsarrServer(items)
                found = self._find(server, _episode(1, 1, "Crush"), langs)
                self.assertEqual(sorted(row["filename"] for row in found), expected)
                for row in found:
                    self.assertEqual(row["language"]["hi"], ".HI." in row["filename"])
                    self.assertEqual(row["hearing_impaired"], row["language"]["hi"])

    def test_title_fallback_ignores_other_shows_with_imdb_id(self):
        server = _FakeSubsarrServer(
            [
                _item("Kim S1 E1.srt", imdb_id=""),
                _item("Other S1 E1.srt", imdb_id="tt9999999"),
            ]
        )
        results = self._find(server, _episode(1, 1, "Crush"))
        self.assertEqual([r["filename"] for r in results], ["Kim S1 E1.srt"])
        self.assertNotIn("series_imdb_id", results[0]["matches"])
        self.assertIn("series", results[0]["matches"])

    def test_imdb_results_for_other_episode_still_trigger_title_slug_fallback(self):
        # IMDb returns Season 1 rows only; searching Season 2 must fall back to the untagged V2 season slug.
        server = _FakeSubsarrServer(
            [
                _item("Kim Possible - S01E01 - Crush.srt", title="Kim Possible - First Season", imdb_id="tt0278866", slug="kim-possible"),
                _item("Kim Possible - S02E05 - Vir-Tu-Ron.srt", title="Kim Possible Second Season", imdb_id="", slug="kim-possible-second-season"),
            ]
        )
        results = self._find(server, _episode(2, 5, "Vir-Tu-Ron", imdb_id="tt0278866"))
        self.assertEqual([r["filename"] for r in results], ["Kim Possible - S02E05 - Vir-Tu-Ron.srt"])
        self.assertTrue({"series", "season", "episode"}.issubset(results[0]["matches"]))
        self.assertTrue(any("slug" in search for search in server.searches))

    def test_archives_previews_and_partial_subtitles_are_skipped(self):
        server = _FakeSubsarrServer(
            [
                _item("Kim S1 E1.zip"),
                _item("Kim+Possible+Episode+1+Preview.srt"),
                _item("Kim.S01E01.H264_track3_[eng][forced].srt"),
                _item("Kim S01E01 Signs & Songs.ass"),
                _item("Kim.S01E01.en.forced.srt"),
                _item("Kim.S01E01.H264_track2_[eng].srt"),
            ]
        )
        self.assertEqual(self._names(server, _episode(1, 1, "Crush")), ["Kim.S01E01.H264_track2_[eng].srt"])

    def test_forced_in_episode_title_is_not_rejected(self):
        server = _FakeSubsarrServer([_item("Kim S01E01 - Forced Entry.srt")])
        self.assertEqual(self._names(server, _episode(1, 1, "Forced Entry")), ["Kim S01E01 - Forced Entry.srt"])

    def test_episode_number_compared_as_whole_and_multi_episode_or_recap_skipped(self):
        server = _FakeSubsarrServer(
            [
                _item("KIMPOSSIBLE S01E010.srt"),
                _item("KIMPOSSIBLE S01E001.srt"),
                _item("Kim S01E01E02.srt", pack="2"),
                _item("Kim S01E01-E02.srt", pack="3"),
                _item("Kim S01E01-02.srt", pack="4"),
                _item("Kim S01E01 & 02.srt", pack="5"),
                _item("Kim 1x01-1x02.srt", pack="6"),
                _item("001-002.srt", pack="7"),
            ]
        )
        self.assertEqual(self._names(server, _episode(1, 1, "Crush", absolute=1)), ["KIMPOSSIBLE S01E001.srt"])

        for recap in ("Kim S01E07.5 - Recap.srt", "07.5.srt", "[Grp] Kim - 07.5 [720p].srt"):
            with self.subTest(recap=recap):
                self.assertEqual(self._names(_FakeSubsarrServer([_item(recap)]), _episode(1, 7, "Crush")), [])

    def test_episode_zero_and_subscene_v2_ordinal_season_pages(self):
        server = _FakeSubsarrServer([_item("Kim S01E00.srt")])
        results = self._find(server, _episode(1, 0, "Unaired Pilot"))
        self.assertTrue({"season", "episode"}.issubset(results[0]["matches"]))

        for season, slug, title in (
            (2, "kim-possible-second-season", "Kim Possible Second Season"),
            (21, "kim-possible-twenty-first-season", "Kim Possible Twenty First Season"),
        ):
            with self.subTest(season=season):
                v2_server = _FakeSubsarrServer(
                    [_item(f"Kim S{season}E05.srt", title, imdb_id="", slug=slug, language="english")],
                    languages=["english"],
                )
                results = self._find(v2_server, _episode(season, 5, "Crush"))
                self.assertTrue({"series", "season", "episode"}.issubset(results[0]["matches"]))

    def test_accents_and_empty_slug_guard_and_incomplete_records(self):
        server = _FakeSubsarrServer([_item("Pokemon S01E05.srt", "Pokemon", imdb_id="", slug="pokemon")])
        results = self._find(server, _episode(1, 5, "Crush", "Pok\u00e9mon"))
        self.assertIn("series", results[0]["matches"])

        empty_server = _FakeSubsarrServer([_item("Other.srt", "Other", imdb_id="", slug="")])
        self.assertEqual(self._find(empty_server, {"kind": "movie", "title": "???"}), [])
        self.assertEqual(empty_server.searches, [])

        items = [_item("Dune.srt", "Dune", releases=["Dune.2021", None]), _item("b.srt", "Dune"), _item("c.srt", None)]
        items[1]["filename"] = None
        incomplete = _FakeSubsarrServer(items)
        found = self._find(incomplete, {"kind": "movie", "title": "Dune", "imdb_id": "tt0278866"})
        self.assertEqual([row["release_info"] for row in found], ["Dune.2021", "", "c.srt"])

    def test_shifted_numbers_half_episodes_renumbered_titles_and_absolute_numbers(self):
        self.assertEqual(
            self._names(_FakeSubsarrServer(SHIFTED + TITLED), _episode(2, 10, "Vir-Tu-Ron")),
            ["Kim Possible - S02E10 - Vir-Tu-Ron.srt"],
        )
        self.assertEqual(
            self._names(
                _FakeSubsarrServer(SHIFTED + [dict(row, hi=True) for row in TITLED]),
                _episode(2, 10, "Vir-Tu-Ron"),
            ),
            ["Kim Possible - S02E10 - Vir-Tu-Ron.srt"],
        )
        untitled = [_item(f"Kim S2 E{n}.srt", SECOND, "untitled") for n in (9, 10, 11, 12)]
        self.assertEqual(
            self._names(
                _FakeSubsarrServer(untitled + [dict(row, hi=True) for row in TITLED]),
                _episode(2, 10, "Vir-Tu-Ron"),
            ),
            ["Kim Possible - S02E10 - Vir-Tu-Ron.srt", "Kim S2 E10.srt"],
        )
        self.assertEqual(self._names(_FakeSubsarrServer(SHIFTED), _episode(2, 12, "Exchange")), [])
        self.assertEqual(self._names(_FakeSubsarrServer(SHIFTED), _episode(2, 11, "The Fearless Ferret")), ["Kim S2 E11.srt"])

        renumbered_pack = [
            _item(f"Kim Possible - S02E{n:02} - {name}.srt", SECOND)
            for n, name in ((10, "The Fearless Ferret"), (11, "Vir-Tu-Ron"), (12, "Exchange"))
        ]
        found = self._find(_FakeSubsarrServer(renumbered_pack), _episode(2, 10, "Vir-Tu-Ron"))
        self.assertEqual(found[0]["filename"], "Kim Possible - S02E11 - Vir-Tu-Ron.srt")
        self.assertIn("season", found[0]["matches"])
        self.assertNotIn("episode", found[0]["matches"])

        # Absolute numbering for anime packs
        title = "Legend of the Galactic Heroes (Ginga Eiyuu Densetsu)"
        logh_items = (
            [_item(f"LoGH{n:03}.srt", title, "a") for n in range(1, 111)]
            + [_item(f"Legend.of.the.Galactic.Heroes.{n:03}.[x264.720p.10bit.AAC].ass", title, "b") for n in range(1, 111)]
            + [_item("LOGH Movie - Golden Wings [1C88CBCA]- Central Anime.ass", title, "c")]
        )
        self.assertEqual(
            self._names(
                _FakeSubsarrServer(logh_items),
                _episode(2, 1, "Something", "Legend of the Galactic Heroes", absolute=27),
            ),
            ["LoGH027.srt", "Legend.of.the.Galactic.Heroes.027.[x264.720p.10bit.AAC].ass"],
        )

    def test_ambiguous_season_pages_and_plain_numbers_and_single_upload_releases(self):
        for page in (
            "Kim Possible: The Final Season",
            "Kim Possible II",
            "Kim Possible 2 (Kim Kariusu 2)",
            "Kim Possible Season 3 Part 2",
        ):
            with self.subTest(page=page):
                server = _FakeSubsarrServer([_item("05.srt", page), _item("Kim S01E05.srt", page)])
                self.assertEqual(self._names(server, _episode(1, 5, "Crush", absolute=5)), ["Kim S01E05.srt"])
                self.assertEqual(self._names(server, _episode(3, 5, "Crush", absolute=47)), [])

        # Plain number is never a special
        self.assertEqual(
            self._names(_FakeSubsarrServer([_item("Kim 01.srt", "Kim Possible")]), _episode(0, 1, "Behind the Scenes", absolute=1)),
            [],
        )

        # Release names count for single uploads only
        releases = ["Kim.Possible.S01E01.DVDRip"]
        self.assertEqual(
            self._names(_FakeSubsarrServer([_item("subtitle.srt", pack="1", releases=releases)]), _episode(1, 1, "Crush")),
            ["subtitle.srt"],
        )
        self.assertEqual(
            self._names(
                _FakeSubsarrServer([_item("a.srt", releases=releases), _item("b.srt", releases=releases)]),
                _episode(1, 1, "Crush"),
            ),
            [],
        )

    def test_parsed_names_and_title_season_and_language_key(self):
        cases = [
            ("Kim Possible - S01E01 - Crush.srt", None, (1, 1, "")),
            ("Kim S2 E12B.srt", None, (2, 12, "b")),
            ("MasterChef - 08x05 - Shell-Shocked.srt", None, (8, 5, "")),
            ("Squad.38.E08.160709.720p-NEXT.srt", "Squad 38", (None, 8, "")),
            ("[HorribleSubs] Tate no Yuusha - 01 [720p]_track3_eng.ass", None, (None, 1, "")),
            ("35 - Hobo 13.srt", None, (None, 35, "")),
            ("[S01E07] Number One.srt", None, (1, 7, "")),
            ("aaf-red.vs.blue.season.1.720p.bluray.x264.srt", None, (None, None, "")),
            ("Foo OVA 2.srt", None, (None, None, "")),
            ("Kim Possible Season 2 Episode 5.srt", None, (2, 5, "")),
            ("[Grp] Kim S2 - 05 [720p].srt", None, (2, 5, "")),
            ("Kim 2nd Season - 05.srt", None, (2, 5, "")),
            ("2.Broke.Girls.05.srt", "2 Broke Girls", (None, 5, "")),
            ("24 - 05.srt", "24", (None, 5, "")),
            ("24.srt", "24", (None, 24, "")),
            ("Kim 12A.srt", None, (None, 12, "a")),
            ("Kim.7.AAC.5.1.srt", None, (None, 7, "")),
            ("[Grp] Kim - 10.5 [720p].srt", None, (None, None, "")),
            ("Kim.4K.60fps.srt", None, (None, None, "")),
        ]
        for filename, series, expected in cases:
            with self.subTest(filename=filename):
                parsed = self.mod._ParsedName(_item(filename), series)
                self.assertEqual((parsed.season, parsed.episode, parsed.part), expected)

        for title, season in (
            ("Kim Possible - Second Season", 2),
            ("MasterChef (US) - Eighth Season", 8),
            ("The Simpsons - Twenty-First Season", 21),
            ("Lost - 3rd Season", 3),
            ("Foo Season 12 (Bar Season 12)", 12),
            ("Season of the Witch", None),
            ("Law & Order - Twentieth Season", 20),
            ("Johnny Bravo", None),
            ("", None),
        ):
            self.assertEqual(self.mod._title_season(title), season)

        self.assertEqual(self.mod._language_key("Farsi/Persian"), self.mod._language_key("farsi_persian"))
        self.assertEqual(self.mod.language_slug({"alpha3": "por", "country": "BR"}), "brazillian-portuguese")
        self.assertEqual(self.mod._country({"alpha3": "por", "country_alpha2": "BR"}), "BR")

    def test_download_url_preserves_tls_scheme_and_path_prefix(self):
        server = _FakeSubsarrServer(
            [
                {
                    "id": "sub-1",
                    "language": "English",
                    "hi": False,
                    "imdb_id": "tt1160419",
                    "download_url": "http://subsarr.internal/api/v1/subtitles/sub-1/download",
                    "title": "Dune: Part One",
                    "releases": ["Dune.2021.1080p"],
                    "filename": "Dune.2021.1080p.srt",
                }
            ]
        )
        results = self._find(
            server,
            {"kind": "movie", "title": "Dune: Part One", "year": 2021, "imdb_id": "tt1160419"},
            base_url="https://subsarr.public/subsarr",
        )
        self.assertEqual(
            results[0]["provider_payload"]["download_url"],
            "https://subsarr.public/subsarr/api/v1/subtitles/sub-1/download",
        )

    def test_download_fetches_raw_subtitle_and_normalizes_line_endings(self):
        provider = self.mod.SubsarrProvider()
        provider._http_get_bytes = lambda url, timeout=30, config=None: (
            b"1\r\n00:00:01,000 --> 00:00:02,000\r\nMovie line\r\n"
        )
        result = provider.download(
            {
                "provider": "subsarr",
                "schema": 1,
                "record_id": "sub-1",
                "download_url": "https://subsarr.test/download/sub-1.srt",
                "filename": "Dune.srt",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {"base_url": "https://subsarr.test"},
        )
        decoded = base64.b64decode(result["content_b64"])
        self.assertNotIn(b"\r\n", decoded)
        self.assertIn(b"Movie line", decoded)
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_http_get_sends_provider_hub_user_agent(self):
        self.assertEqual(self.mod.USER_AGENT, "BazarrProviderHub/1.0")
        provider = self.mod.SubsarrProvider()
        seen = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"{}" if size is None or size < 0 else b"{}"[:size]

        class _FakeOpener:
            def open(self, request, timeout=None):
                del timeout
                seen.append(request.get_header("User-agent"))
                return _FakeResp()

        with mock.patch.object(self.mod.urllib.request, "build_opener", return_value=_FakeOpener()):
            provider._http_get_bytes("https://subsarr.test/api/v1/subtitles/search")

        self.assertEqual(seen, ["BazarrProviderHub/1.0"])

    def test_hardening_origin_pin_http_error_close_malformed_items_and_multi_episode(self):
        provider = self.mod.SubsarrProvider()
        with self.assertRaisesRegex(ValueError, "origin"):
            provider.download(
                {"download_url": "https://evil.example/sub.srt", "filename": "a.srt"},
                {"alpha3": "eng"},
                {"base_url": "https://subsarr.test"},
            )

        guard = self.mod._SubsarrRedirectHandler(self.mod._url_origin("https://subsarr.test"))
        req = self.mod.urllib.request.Request("https://subsarr.test/download/1")
        with self.assertRaisesRegex(ValueError, "origin"):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

        closed = []

        class _TrackedError(self.mod.urllib.error.HTTPError):
            def close(self):
                closed.append(True)
                super().close()

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"ok"

        attempts = [0]

        class _RetryOpener:
            buf = io.BytesIO(b"down")

            def open(self, request, timeout=None):
                del request, timeout
                attempts[0] += 1
                if attempts[0] == 1:
                    raise _TrackedError("https://subsarr.test/x", 503, "Down", {}, self.buf)
                return _FakeResp()

        with mock.patch.object(self.mod.urllib.request, "build_opener", return_value=_RetryOpener()), mock.patch.object(
            self.mod.time, "sleep"
        ):
            self.assertEqual(
                provider._http_get_bytes("https://subsarr.test/x", config={"base_url": "https://subsarr.test"}),
                b"ok",
            )
        self.assertTrue(closed)

        # Malformed items, missing id / download_url skipped cleanly
        def malformed_stub(url, timeout=30, config=None):
            del timeout, config
            if url.endswith("/api/v1/languages"):
                return {"items": [{"name": "english"}, "bad", {"name": None}]}
            return {
                "items": [
                    "not-a-dict",
                    {"language": "english", "hi": False, "download_url": "/dl/1"},
                    {"id": None, "language": "english", "hi": False, "download_url": "/dl/2"},
                    {"id": "ok-1", "language": "english", "hi": False, "download_url": ""},
                    {"id": "ok-2", "language": "english", "hi": False, "download_url": "/dl/ok", "title": "Dune", "filename": "dune.srt", "imdb_id": "tt1160419"},
                ]
            }

        provider._http_get_json = malformed_stub
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021, "imdb_id": "tt1160419"},
            [{"alpha3": "eng", "hi": False}],
            {"base_url": "https://subsarr.test", "request_delay_ms": 0},
        )
        self.assertEqual([r["provider_payload"]["record_id"] for r in results], ["ok-2"])

        # Multi-episode list [1, 2] coerced cleanly to scalar int during episode matching
        ep_server = _FakeSubsarrServer([_item("Kim Possible - S01E01 - Crush.srt")])
        multi_results = self._find(
            ep_server,
            {"kind": "episode", "series": "Kim Possible", "season": 1, "episode": [1, 2], "title": "Crush", "series_imdb_id": "tt0278866"},
        )
        self.assertEqual([r["filename"] for r in multi_results], ["Kim Possible - S01E01 - Crush.srt"])

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        start = time.perf_counter()
        self.mod._title_without_season("Show - " + (" " * 40000) + "x")
        self.mod._ParsedName(_item("S01E01" + (" " * 40000) + "x"), "Show", "Title")
        self.mod._ParsedName(_item("[" * 25000 + "(" * 25000, title="(" * 25000), "Show", "Title")
        self.mod._PARTIAL.search("forced" + ("." * 40000) + "x")
        self.mod._SEASON_ORDINAL.search("a " * 20000)
        self.assertLess(time.perf_counter() - start, 0.25)


if __name__ == "__main__":
    unittest.main()
