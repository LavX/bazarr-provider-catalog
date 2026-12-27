import base64
import hashlib
import importlib.util
import io
import socket
import unittest
import urllib.error
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "soustitreseu"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "soustitreseu_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_GOT_HTML = (FIXTURE_DIR / "soustitreseu_search_game_of_thrones.html").read_bytes()
SERIES_GOT_HTML = (FIXTURE_DIR / "soustitreseu_series_game_of_thrones.html").read_bytes()
SEARCH_DUNE_HTML = (FIXTURE_DIR / "soustitreseu_search_dune.html").read_bytes()
FILM_DUNE_HTML = (FIXTURE_DIR / "soustitreseu_film_dune.html").read_bytes()


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


# The members of The.Walking.Dead.1x01.ENFR.STAYIN.zip in the order the archive
# downloaded from sous-titres.eu lists them. Every member carries a bare .EN. or
# .FR. tag and nothing else that names its language.
TWD_1X01_ENFR_MEMBERS = [
    "The.Walking.Dead.101.CTU.EN.TAG.srt",
    "The.Walking.Dead.101.CTU.FR.NOTAG.srt",
    "The.Walking.Dead.101.CTU.EN.ass",
    "The.Walking.Dead.101.FQM.FR.TAG.srt",
    "The.Walking.Dead.101.CTU.FR.TAG.srt",
    "The.Walking.Dead.101.FQM.EN.TAG.srt",
    "The.Walking.Dead.101.FQM.EN.ass",
    "The.Walking.Dead.101.FQM.EN.NOTAG.srt",
    "The.Walking.Dead.101.FQM.FR.ass",
    "The.Walking.Dead.101.CTU.EN.NOTAG.srt",
    "The.Walking.Dead.101.CTU.FR.ass",
    "The.Walking.Dead.101.FQM.FR.NOTAG.srt",
    "The.Walking.Dead.101.ETP.EN.ass",
    "The.Walking.Dead.101.ETP.EN.NOTAG.srt",
    "The.Walking.Dead.101.ETP.EN.TAG.srt",
    "The.Walking.Dead.101.ETP.FR.ass",
    "The.Walking.Dead.101.ETP.FR.NOTAG.srt",
    "The.Walking.Dead.101.ETP.FR.TAG.srt",
]

# Two rows of the live The Walking Dead series page: the bilingual 1x01 archive and
# the French-only 1x02 one, each with its flag images.
TWD_ARCHIVE_ROWS_HTML = """
<a href="download/e6cjutmal0lap2c/The.Walking.Dead.1x01.ENFR.STAYIN.zip" class="subList">
  <span class="episodenum">1&times;01</span>
  <span class="lang"><img src="../img/uk.jpg" width="16" height="11" alt="en" title="en" /> <img src="../img/fr.jpg" width="16" height="11" alt="fr" title="fr" /></span>
  <span class="filenameSerie">The.Walking.Dead.1x01.ENFR.STAYIN.zip</span>
  <span class="team">Stayin' alive&nbsp;</span>
  <span class="update">04/05/11</span>
</a>
<a href="download/486ffy0n9ac2i3z/The.Walking.Dead.1x02.FR.STAYIN.zip" class="subList">
  <span class="episodenum">1&times;02</span>
  <span class="lang"> <img src="../img/fr.jpg" width="16" height="11" alt="fr" title="fr" /></span>
  <span class="filenameSerie">The.Walking.Dead.1x02.FR.STAYIN.zip</span>
  <span class="team">Stayin' alive&nbsp;</span>
  <span class="update">02/12/10</span>
</a>
"""


def _member_language_text(name):
    # Stand-in subtitle bytes that say which language the member really holds.
    return "English dialogue" if ".EN." in name else "Dialogue en francais"


class SoustitreseuParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_extracts_media_rows(self):
        rows = self.mod.parse_search_results(SEARCH_GOT_HTML)

        self.assertEqual(rows[0]["media_type"], "series")
        self.assertTrue(rows[0]["exact"])
        self.assertEqual(rows[0]["title"], "Game Of Thrones")
        self.assertEqual(rows[0]["url"], "https://www.sous-titres.eu/series/game_of_thrones.html")
        self.assertEqual(rows[1]["media_type"], "film")
        self.assertEqual(rows[1]["year"], 2014)

    def test_parse_series_archive_rows_extracts_episode_and_languages(self):
        rows = self.mod.parse_archive_rows(
            SERIES_GOT_HTML,
            "https://www.sous-titres.eu/series/game_of_thrones.html",
            "series",
        )

        self.assertEqual(rows[0]["season"], 1)
        self.assertEqual(rows[0]["episode"], 1)
        self.assertEqual(rows[0]["filename"], "Game.Of.Thrones.1x01.ENFR.FBK.zip")
        self.assertEqual(rows[0]["languages"], ["eng", "fra"])
        self.assertIn("FBK", rows[0]["release_info"])
        self.assertEqual(rows[1]["season"], 1)
        self.assertIsNone(rows[1]["episode"])

    def test_parse_film_archive_rows_extracts_movie_downloads(self):
        rows = self.mod.parse_archive_rows(
            FILM_DUNE_HTML,
            "https://www.sous-titres.eu/films/dune_part_one.html",
            "film",
        )

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["filename"], "Dune.Part.One.(2021).Z2.WEB.zip")
        self.assertEqual(rows[1]["languages"], ["fra"])
        self.assertEqual(
            rows[1]["url"],
            "https://www.sous-titres.eu/films/download/krbse0p1duwc8oi/Dune.Part.One.%282021%29.Z2.WEB.zip",
        )

    def test_archive_languages_from_vo_vf_filenames(self):
        self.assertEqual(
            self.mod._languages_from_archive("Game.Of.Thrones.1x01.VO.FBK.zip", "<img src='img/flag.jpg' />"),
            ["eng"],
        )
        self.assertEqual(
            self.mod._languages_from_archive("Game.Of.Thrones.1x01.VF.FBK.zip", "<img src='img/flag.jpg' />"),
            ["fra"],
        )

    def test_parse_archive_rows_detects_vo_language_without_flag_alt(self):
        rows = self.mod.parse_archive_rows(
            """
            <a class="subList download" href="download/abc/Game.Of.Thrones.1x01.VO.zip">
              <span class="filenameSerie">Game.Of.Thrones.1x01.VO.zip</span>
              <span class="episodeNum">1 x 01</span>
              <span class="lang"><img src="img/flag.jpg" /></span>
            </a>
            """,
            "https://www.sous-titres.eu/series/game_of_thrones.html",
            "series",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["languages"], ["eng"])

    def test_parse_archive_rows_accepts_sublist_before_href(self):
        rows = self.mod.parse_archive_rows(
            """
            <a class="subList download" href="download/abc/Game.Of.Thrones.1x01.ENFR.zip">
              <span class="filenameSerie">Game.Of.Thrones.1x01.ENFR.zip</span>
              <span class="episodeNum">1 x 01</span>
              <img title="en" />
            </a>
            """,
            "https://www.sous-titres.eu/series/game_of_thrones.html",
            "series",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["url"],
            "https://www.sous-titres.eu/series/download/abc/Game.Of.Thrones.1x01.ENFR.zip",
        )

    def test_member_language_reads_two_letter_en_fr_tags(self):
        tag = self.mod._language_from_subtitle_filename
        self.assertEqual(tag("The.Walking.Dead.101.CTU.EN.TAG.srt"), "eng")
        self.assertEqual(tag("The.Walking.Dead.101.FQM.FR.ass"), "fra")
        self.assertEqual(tag("English/The.Walking.Dead.101.EN.srt"), "eng")
        # Other than in capitals, two-letter tags count only as the last token before the
        # extension. The Interstellar name is the member of a live sous-titres.eu archive.
        self.assertEqual(tag("the.walking.dead.101.en.srt"), "eng")
        self.assertEqual(tag("the.walking.dead.101.fr.srt"), "fra")
        self.assertEqual(tag("Interstellar.2014.1080p.BluRay.FRA.AVC.DTS-HD.MA.5.1-WiHD.Fr.srt"), "fra")
        # Every member of the real bilingual archive is tagged, and with the right language.
        for name in TWD_1X01_ENFR_MEMBERS:
            self.assertEqual(tag(name), "eng" if ".EN." in name else "fra", name)

    def test_member_language_ignores_en_fr_title_words(self):
        tag = self.mod._language_from_subtitle_filename
        for name in (
            "Asterix.en.Bretagne.srt",
            "Asterix.En.Bretagne.srt",
            "Il.etait.une.fois.en.Amerique.srt",
            "Paris.Fr.Show.101.srt",
            "Frenchy.Enemy.101.srt",
        ):
            self.assertIsNone(tag(name), name)

    def test_member_language_keeps_vo_vf_forms_and_refuses_conflicts(self):
        tag = self.mod._language_from_subtitle_filename
        self.assertEqual(tag("Game.Of.Thrones.101.ctu.720p.VO.NoTAG.srt"), "eng")
        self.assertEqual(tag("Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt"), "fra")
        self.assertEqual(tag("Show.S01E01.ENG.srt"), "eng")
        self.assertEqual(tag("Show.S01E01.fre.srt"), "fra")
        # An explicit VO/VF tag outranks a capitalised title word.
        self.assertEqual(tag("ASTERIX.EN.BRETAGNE.VF.srt"), "fra")
        # A single file tagged as both languages cannot be pinned to either.
        self.assertIsNone(tag("Show.S01E01.VO.VF.srt"))
        self.assertIsNone(tag("Show.S01E01.EN.FR.srt"))

    def test_archive_languages_ignore_en_fr_title_words(self):
        # A French-only archive whose title contains "en" must not also declare English,
        # or search offers an English row that can only ever deliver French.
        self.assertEqual(self.mod._languages_from_archive("Il.etait.une.fois.en.Amerique.VF.zip", ""), ["fra"])
        self.assertEqual(self.mod._languages_from_archive("Asterix.en.Bretagne.zip", ""), [])
        self.assertEqual(self.mod._languages_from_archive("The.Walking.Dead.1x02.FR.STAYIN.zip", ""), ["fra"])
        self.assertEqual(self.mod._languages_from_archive("Show.1x01.EN.TEAM.zip", ""), ["eng"])
        self.assertEqual(
            self.mod._languages_from_archive("The.Walking.Dead.1x01.ENFR.STAYIN.zip", ""), ["eng", "fra"]
        )

    def test_archive_and_member_tagging_agree(self):
        # The row's declared languages and the member choice read names the same way.
        for name in TWD_1X01_ENFR_MEMBERS + [
            "Asterix.en.Bretagne.VF.srt",
            "Il.etait.une.fois.en.Amerique.VF.srt",
            "Game.Of.Thrones.101.ctu.720p.VO.NoTAG.srt",
            "the.walking.dead.101.fr.srt",
            "Show.S01E01.srt",
        ]:
            member_language = self.mod._language_from_subtitle_filename(name)
            self.assertEqual(
                self.mod._languages_from_archive(name, ""),
                [member_language] if member_language else [],
                name,
            )

    def test_parse_archive_rows_reads_live_walking_dead_rows(self):
        rows = self.mod.parse_archive_rows(
            TWD_ARCHIVE_ROWS_HTML,
            "https://www.sous-titres.eu/series/the_walking_dead.html",
            "series",
        )

        self.assertEqual([(row["season"], row["episode"]) for row in rows], [(1, 1), (1, 2)])
        self.assertEqual(rows[0]["languages"], ["eng", "fra"])
        self.assertEqual(rows[1]["languages"], ["fra"])


class SoustitreseuProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_episode_returns_requested_languages(self):
        provider = self.mod.SoustitreseuProvider()
        calls = []
        responses = {
            "https://www.sous-titres.eu/search.html?q=Game+of+Thrones": SEARCH_GOT_HTML,
            "https://www.sous-titres.eu/series/game_of_thrones.html": SERIES_GOT_HTML,
        }

        def get_stub(url, timeout=15, referer=None):
            del timeout, referer
            calls.append(url)
            return responses[url]

        provider._http_get = get_stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "season": 1,
                "episode": 1,
                "release_group": "FBK",
            },
            [{"alpha3": "fra", "alpha2": "fr"}, {"alpha3": "eng", "alpha2": "en"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual({item["language"]["alpha3"] for item in results}, {"eng", "fra"})
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertIn("episode", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertEqual(calls[-1], "https://www.sous-titres.eu/series/game_of_thrones.html")

    def test_search_movie_returns_matching_film_archive(self):
        provider = self.mod.SoustitreseuProvider()
        provider._http_get = lambda url, timeout=15, referer=None: (
            SEARCH_DUNE_HTML if "search.html" in url else FILM_DUNE_HTML
        )

        results = provider.search(
            {
                "kind": "movie",
                "title": "Dune: Part One",
                "year": 2021,
                "source": "WEB",
            },
            [{"alpha3": "fra", "alpha2": "fr"}],
            {},
        )

        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0]["language"]["alpha3"], "fra")
        self.assertEqual(results[0]["provider_payload"]["media_type"], "film")
        self.assertIn("title", results[0]["matches"])

    def test_search_movie_drops_unrelated_fallback_rows(self):
        provider = self.mod.SoustitreseuProvider()
        calls = []

        def get_stub(url, timeout=15, referer=None):
            del timeout, referer
            calls.append(url)
            if "search.html" in url:
                return SEARCH_DUNE_HTML
            raise AssertionError(f"unexpected detail request: {url}")

        provider._http_get = get_stub
        results = provider.search(
            {"kind": "movie", "title": "Interstellar", "year": 2014},
            [{"alpha3": "fra", "alpha2": "fr"}],
            {},
        )

        self.assertEqual(results, [])
        self.assertEqual(calls, ["https://www.sous-titres.eu/search.html?q=Interstellar"])

    def test_search_movie_rejects_explicit_year_mismatch(self):
        provider = self.mod.SoustitreseuProvider()
        calls = []

        def get_stub(url, timeout=15, referer=None):
            del timeout, referer
            calls.append(url)
            if "search.html" in url:
                return SEARCH_DUNE_HTML
            if url == "https://www.sous-titres.eu/films/dune.html":
                return b"<html><body></body></html>"
            raise AssertionError(f"unexpected detail request: {url}")

        provider._http_get = get_stub
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 1984},
            [{"alpha3": "fra", "alpha2": "fr"}],
            {},
        )

        self.assertEqual(results, [])
        self.assertNotIn(
            "https://www.sous-titres.eu/films/dune_part_one.html",
            calls,
        )

    def test_search_ignores_unsupported_or_incomplete_requests(self):
        provider = self.mod.SoustitreseuProvider()

        self.assertEqual(provider.search({"kind": "episode", "series": "Game of Thrones"}, [{"alpha3": "fra"}], {}), [])
        self.assertEqual(provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "deu"}], {}), [])

    def test_download_zip_archive_returns_select_member(self):
        provider = self.mod.SoustitreseuProvider()
        body = _zip_body(
            {
                "Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt": "french subtitle",
                "Game.Of.Thrones.101.ctu.720p.VO.NoTAG.srt": "english subtitle",
            }
        )
        provider._http_get = lambda url, timeout=30, referer=None: body

        content = provider.download(
            {
                "url": "https://www.sous-titres.eu/series/download/1f7d3i5ypv2bv0m/Game.Of.Thrones.1x01.ENFR.FBK.zip",
                "filename": "Game.Of.Thrones.1x01.ENFR.FBK.zip",
                "media_type": "series",
                "season": 1,
                "episode": 1,
                "release_info": "Game.Of.Thrones.1x01.ENFR.FBK.zip",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        # Archive mode: the worker hands the raw archive bytes back with select_member set.
        # The host lists the members and calls select_archive_member to language-pin one;
        # download() never extracts, names a member, or guesses an episode itself.
        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertIs(content["select_member"], True)
        self.assertNotIn("member", content)
        self.assertEqual(content["season"], 1)
        self.assertEqual(content["episode"], 1)
        self.assertNotIn("content_b64", content)
        self.assertNotIn("encoding", content)

    def test_download_rar_archive_returns_select_member(self):
        provider = self.mod.SoustitreseuProvider()
        # Minimal RAR4 signature; the host lists and extracts, the worker only forwards bytes
        # and then language-pins via select_archive_member against the host-listed names.
        body = b"Rar!\x1a\x07\x00" + b"\x00" * 32
        provider._http_get = lambda url, timeout=30, referer=None: body

        content = provider.download(
            {
                "url": "https://www.sous-titres.eu/series/download/1f7d3i5ypv2bv0m/Game.Of.Thrones.S01.ENFR.rar",
                "filename": "Game.Of.Thrones.S01.ENFR.rar",
                "media_type": "series",
                "season": 1,
                "episode": 7,
                "release_info": "Game.Of.Thrones.S01.ENFR.rar",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertIs(content["select_member"], True)
        self.assertNotIn("member", content)
        self.assertEqual(content["season"], 1)
        self.assertEqual(content["episode"], 7)
        self.assertNotIn("content_b64", content)

    def test_download_movie_archive_returns_select_member(self):
        provider = self.mod.SoustitreseuProvider()
        body = _zip_body({"Dune.Part.One.2021.WEB.VF.srt": "movie subtitle"})
        provider._http_get = lambda url, timeout=30, referer=None: body

        content = provider.download(
            {
                "url": "https://www.sous-titres.eu/films/download/krbse0p1duwc8oi/Dune.Part.One.(2021).Z2.WEB.zip",
                "filename": "Dune.Part.One.(2021).Z2.WEB.zip",
                "media_type": "film",
                "season": None,
                "episode": None,
                "release_info": "Dune.Part.One.(2021).Z2.WEB.zip",
            },
            {"alpha3": "fra", "alpha2": "fr"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertIs(content["select_member"], True)
        self.assertNotIn("member", content)
        self.assertNotIn("episode", content)
        self.assertNotIn("content_b64", content)

    def test_pick_archive_member_pins_language_when_archive_mixes_languages(self):
        # The archive carries both VO (English) and VF (French); a French request must
        # pin the VF member rather than let the host stream the English one.
        members = [
            "Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt",
            "Game.Of.Thrones.101.ctu.720p.VO.NoTAG.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "fra", "season": 1, "episode": 1}),
            ("Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt", "pin"),
        )

    def test_pick_archive_member_pins_language_episode_in_season_pack(self):
        # Both languages and both episodes present: resolve language and episode together.
        members = [
            "Game.Of.Thrones.S01E01.VF.srt",
            "Game.Of.Thrones.S01E01.VO.srt",
            "Game.Of.Thrones.S01E02.VF.srt",
            "Game.Of.Thrones.S01E02.VO.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "eng", "season": 1, "episode": 2}),
            ("Game.Of.Thrones.S01E02.VO.srt", "pin"),
        )

    def test_pick_archive_member_defers_single_language(self):
        # Only one language present: nothing to disambiguate, let the host pick by episode.
        members = ["Game.Of.Thrones.S01E01.VF.srt", "Game.Of.Thrones.S01E02.VF.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "fra", "season": 1, "episode": 2}),
            (None, "defer"),
        )

    def test_pick_archive_member_rejects_nxnn_episode_absent(self):
        # A mixed-language pack whose members use the 1xNN form: a request for episode 2
        # must NOT pin the "1x20" (episode 20) member via a "1x2" substring. The requested
        # episode is absent from a multilingual pack, so reject (defer would risk English).
        members = ["Game.Of.Thrones.1x20.VF.srt", "Game.Of.Thrones.1x20.VO.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "fra", "season": 1, "episode": 2}),
            (None, "reject"),
        )

    def test_pick_archive_member_does_not_read_resolution_as_episode(self):
        # S07E20 yields episode code "720", which must not match the "720p" resolution in a
        # wrong-episode member. The requested episode is absent, so reject.
        members = ["Show.S03E05.720p.VF.srt", "Show.S03E05.720p.VO.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "fra", "season": 7, "episode": 20}),
            (None, "reject"),
        )

    def test_pick_archive_member_does_not_mislabel_french_word_as_english(self):
        # "Asterix.en.Bretagne" is a French (VF) release; the bare ".en." token must not
        # tag it English, so an English movie request pins the real VO member.
        members = ["Asterix.en.Bretagne.VF.srt", "Asterix.in.Britain.VO.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "eng", "season": None, "episode": None}),
            ("Asterix.in.Britain.VO.srt", "pin"),
        )

    def test_pick_archive_member_pins_en_fr_members_of_real_archive_in_both_orders(self):
        for members in (TWD_1X01_ENFR_MEMBERS, list(reversed(TWD_1X01_ENFR_MEMBERS))):
            for language, tag in (("eng", ".EN."), ("fra", ".FR.")):
                member, decision = self.mod._pick_archive_member(
                    members, {"language": language, "season": 1, "episode": 1}
                )
                self.assertEqual(decision, "pin", (language, members[0]))
                self.assertIn(tag, member)
                self.assertEqual(member, next(name for name in members if tag in name))

    def test_select_archive_member_saves_requested_language_bytes_from_real_archive(self):
        # Drive the whole worker side the host uses: download hands the archive back, the
        # host lists its members, select_archive_member pins one, and the host reads it.
        provider = self.mod.SoustitreseuProvider()
        payload = {
            "url": "https://www.sous-titres.eu/series/download/e6cjutmal0lap2c/The.Walking.Dead.1x01.ENFR.STAYIN.zip",
            "filename": "The.Walking.Dead.1x01.ENFR.STAYIN.zip",
            "media_type": "series",
            "season": 1,
            "episode": 1,
        }
        for members in (TWD_1X01_ENFR_MEMBERS, list(reversed(TWD_1X01_ENFR_MEMBERS))):
            body = _zip_body({name: _member_language_text(name) for name in members})
            provider._http_get = lambda url, timeout=30, referer=None, body=body: body
            for alpha3, alpha2, expected in (
                ("eng", "en", "English dialogue"),
                ("fra", "fr", "Dialogue en francais"),
            ):
                language = {"alpha3": alpha3, "alpha2": alpha2}
                content = provider.download({**payload, "language": alpha3}, language, {})
                archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(content["archive_b64"])))
                result = provider.select_archive_member(
                    {**payload, "language": alpha3}, language, archive.namelist(), {}
                )
                self.assertEqual(result["decision"], "pin")
                self.assertEqual(archive.read(result["member"]).decode("ascii"), expected)

    def test_pick_archive_member_rejects_single_language_archive_of_other_language(self):
        # A French-only archive must not hand an English request French bytes.
        for members in (
            ["Il.etait.une.fois.en.Amerique.VF.srt"],
            ["The.Walking.Dead.102.CTU.FR.TAG.srt", "The.Walking.Dead.102.CTU.FR.ass"],
        ):
            self.assertEqual(
                self.mod._pick_archive_member(members, {"language": "eng", "season": None, "episode": None}),
                (None, "reject"),
                members,
            )

    def test_pick_archive_member_pins_tagged_member_beside_untagged_one(self):
        # Only one member is tagged: the untagged one may be the other language, so the
        # host's language-blind pick is not safe. Pin the tagged member of the requested
        # language, and reject a request for a language no member is tagged with.
        members = ["Show.S01E01.srt", "Show.S01E01.FR.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "fra", "season": 1, "episode": 1}),
            ("Show.S01E01.FR.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "eng", "season": 1, "episode": 1}),
            (None, "reject"),
        )

    def test_pick_archive_member_defers_untagged_archive(self):
        members = ["Show.S01E01.srt", "Show.S01E02.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "eng", "season": 1, "episode": 2}),
            (None, "defer"),
        )

    def test_pick_archive_member_ignores_macosx_sidecar(self):
        # An AppleDouble sidecar (listed first) matching the requested episode and language
        # must not be pinned in place of the real subtitle member.
        members = [
            "__MACOSX/._Show.S01E01.VF.srt",
            "Show.S01E01.VO.srt",
            "Show.S01E01.VF.srt",
        ]
        member, decision = self.mod._pick_archive_member(
            members, {"language": "fra", "season": 1, "episode": 1}
        )
        self.assertEqual((member, decision), ("Show.S01E01.VF.srt", "pin"))

    def test_select_archive_member_op_pins_language(self):
        provider = self.mod.SoustitreseuProvider()
        members = [
            "Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt",
            "Game.Of.Thrones.101.ctu.720p.VO.NoTAG.srt",
        ]
        result = provider.select_archive_member(
            {"language": "fra", "season": 1, "episode": 1}, {"alpha3": "fra", "alpha2": "fr"}, members, {}
        )
        self.assertEqual(
            result, {"member": "Game.Of.Thrones.101.ctu.720p.VF.NoTAG.srt", "decision": "pin"}
        )

    def test_download_direct_subtitle_body_returns_content_mode(self):
        provider = self.mod.SoustitreseuProvider()
        body = b"1\n00:00:01,000 --> 00:00:02,000\nText\n"
        provider._http_get = lambda url, timeout=30, referer=None: body

        content = provider.download(
            {
                "url": "https://www.sous-titres.eu/series/download/abc/Game.Of.Thrones.1x01.srt",
                "filename": "Game.Of.Thrones.1x01.srt",
                "media_type": "series",
                "season": 1,
                "episode": 1,
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )
        data = base64.b64decode(content["content_b64"])

        self.assertEqual(data, body)
        self.assertEqual(content["content_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(content["format"], "srt")
        # Direct content path must not ship a worker-guessed encoding; the host normalizes.
        self.assertNotIn("encoding", content)
        self.assertNotIn("archive_b64", content)

    def test_download_rejects_html_error_page(self):
        provider = self.mod.SoustitreseuProvider()
        provider._http_get = lambda url, timeout=30, referer=None: (
            b"<!DOCTYPE html>\n<html><head><title>404</title></head>"
            b"<body>Subtitle not found</body></html>"
        )

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "url": "https://www.sous-titres.eu/series/download/abc/Game.Of.Thrones.1x01.zip",
                    "filename": "Game.Of.Thrones.1x01.zip",
                },
                {"alpha3": "eng", "alpha2": "en"},
                {},
            )

    def test_download_rejects_empty_body(self):
        provider = self.mod.SoustitreseuProvider()
        provider._http_get = lambda url, timeout=30, referer=None: b"   \r\n  "

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "url": "https://www.sous-titres.eu/series/download/abc/Game.Of.Thrones.1x01.zip",
                    "filename": "Game.Of.Thrones.1x01.zip",
                },
                {"alpha3": "eng", "alpha2": "en"},
                {},
            )


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """Stubs the lowest urllib transport: opener.open() raises a queued error or returns a body."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout=None):
        del request, timeout
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResponse(outcome)


class SoustitreseuTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.sleeps = []
        self.mod.time.sleep = lambda seconds: self.sleeps.append(seconds)

    def _http_error(self, url, code, reason, headers=None):
        # urllib.error.HTTPError allocates a temp file for its body; close it on
        # teardown so 3.14 does not emit a ResourceWarning during GC.
        error = urllib.error.HTTPError(url, code, reason, headers or {}, None)
        self.addCleanup(error.close)
        return error

    def _provider_with_outcomes(self, outcomes):
        provider = self.mod.SoustitreseuProvider()
        opener = _FakeOpener(outcomes)
        provider._opener = opener
        return provider, opener

    def test_http_get_retries_url_error_then_succeeds(self):
        provider, opener = self._provider_with_outcomes(
            [urllib.error.URLError("connection reset"), b"<html>ok</html>"]
        )

        body = provider._http_get("https://www.sous-titres.eu/search.html?q=x")

        self.assertEqual(body, b"<html>ok</html>")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_http_get_retries_timeout_then_succeeds(self):
        provider, opener = self._provider_with_outcomes(
            [socket.timeout("read timed out"), TimeoutError("timed out"), b"body"]
        )

        body = provider._http_get("https://www.sous-titres.eu/x.html")

        self.assertEqual(body, b"body")
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self.sleeps), 2)
        # Exponential backoff: 0.5s then 1.0s.
        self.assertEqual(self.sleeps, [0.5, 1.0])

    def test_http_get_retries_503_then_succeeds(self):
        error = self._http_error("https://www.sous-titres.eu/x.html", 503, "Service Unavailable")
        provider, opener = self._provider_with_outcomes([error, b"recovered"])

        body = provider._http_get("https://www.sous-titres.eu/x.html")

        self.assertEqual(body, b"recovered")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_http_get_honors_retry_after_on_429(self):
        error = self._http_error(
            "https://www.sous-titres.eu/x.html",
            429,
            "Too Many Requests",
            {"Retry-After": "3"},
        )
        provider, opener = self._provider_with_outcomes([error, b"ok"])

        body = provider._http_get("https://www.sous-titres.eu/x.html")

        self.assertEqual(body, b"ok")
        self.assertEqual(opener.calls, 2)
        # Retry-After (3s) wins over the 0.5s base backoff.
        self.assertEqual(self.sleeps, [3.0])

    def test_http_get_does_not_retry_404(self):
        error = self._http_error("https://www.sous-titres.eu/missing.html", 404, "Not Found")
        # Only the error is queued: a retry would pop past it and raise IndexError,
        # so reaching the assertions proves the 404 propagated on the first call.
        provider, opener = self._provider_with_outcomes([error])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_get("https://www.sous-titres.eu/missing.html")

        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_http_get_gives_up_after_max_attempts(self):
        outcomes = [urllib.error.URLError("down")] * 3
        provider, opener = self._provider_with_outcomes(outcomes)

        with self.assertRaises(urllib.error.URLError):
            provider._http_get("https://www.sous-titres.eu/x.html")

        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_hardening_url_redirect_7z_forced_defer_and_delay(self):
        provider = self.mod.SoustitreseuProvider()
        for bad in ("file:///etc/passwd", "http://www.sous-titres.eu/x.zip", "https://evil.example/x.zip"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    provider.download({"url": bad}, {"alpha3": "eng"}, {})
        guard = self.mod._SoustitresRedirectGuard()
        req = self.mod.urllib.request.Request("https://www.sous-titres.eu/x.zip")
        with self.assertRaises(ValueError):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/x.zip")

        seven_z = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 16
        res = self.mod._download_payload(seven_z, {"url": "https://www.sous-titres.eu/a.7z", "season": 2, "episode": 5})
        self.assertEqual(base64.b64decode(res["archive_b64"]), seven_z)
        self.assertEqual(res["season"], 2)
        self.assertEqual(res["episode"], 5)

        self.assertEqual(
            self.mod._pick_archive_member(
                ["__MACOSX/Show.S01E01.EN.srt", "Show.S01E01.EN.forced.srt"],
                {"language": "eng", "season": 1, "episode": 1},
            ),
            (None, "reject"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(
                ["Show.S01E01.EN.forced.srt", "Show.S01E01.EN.srt"],
                {"language": "eng", "season": 1, "episode": 1},
            ),
            ("Show.S01E01.EN.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(
                ["Show.S01E01.srt", "Show.S01E02.forced.srt"],
                {"language": "eng", "season": 1, "episode": 2},
            ),
            (None, "reject"),
        )
        self.assertEqual(self.mod._requested_languages([{"alpha3": "eng", "forced": True}, {"alpha3": "fra", "hi": True}]), set())
        self.mod._sleep({"request_delay_ms": "0"})
        self.mod._sleep({"request_delay_ms": "bad"})


if __name__ == "__main__":
    unittest.main()
