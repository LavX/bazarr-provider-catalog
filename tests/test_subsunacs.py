import base64
import hashlib
import importlib.util
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subsunacs"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("subsunacs_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_DUNE_EN = (FIXTURE_DIR / "subsunacs_search_dune_en.html").read_bytes()
SEARCH_GOT_BG = (FIXTURE_DIR / "subsunacs_search_game_of_thrones_bg.html").read_bytes()
DETAIL_DUNE = (FIXTURE_DIR / "subsunacs_detail_dune.html").read_bytes()
DETAIL_GOT = (FIXTURE_DIR / "subsunacs_detail_game_of_thrones.html").read_bytes()

SEARCH_BACK_TO_FUTURE_3_EN = b"""
<!doctype html>
<html>
<body>
<table>
  <tr bgcolor="#333333" onmouseover="this.style.backgroundColor='#454545'">
    <td class="tdMovie">
      <a href="/subtitles/Back_To_The_Future_3-10001/" class="tooltip"
         title="&lt;div&gt;&lt;b&gt;Movie: Back to the Future 3&lt;/b&gt;&lt;br&gt;Back.to.the.Future.3.1990.1080p.BluRay&lt;/div&gt;">Back to the Future 3</a>
      <span class="smGray">&nbsp;(1990)</span><span class="smSilver"> English</span>
    </td>
    <td>1</td>
    <td>23.976</td>
    <td><a href="/subtitles/Back_To_The_Future_3-10001/!" target="_blank">----</a></td>
    <td><a href="/subtitles/Back_To_The_Future_3-10001/!#comments" target="_blank">0</a></td>
    <td><a href="/search.php?t=1&amp;memid=154075">subs</a></td>
    <td>12176</td>
    <td><a href="/subtitles/Back_To_The_Future_3-10001/!" target="_blank"><span class="sm">download</span></a></td>
    <td align="center">---</td>
    <td><input class="filesChk" type="checkbox" name="ids[]" value="10001" /></td>
  </tr>
</table>
</body>
</html>
"""

SEARCH_GOT_WRONG_EPISODE_BG = b"""
<!doctype html>
<html>
<body>
<table>
  <tr bgcolor="#333333" onmouseover="this.style.backgroundColor='#454545'">
    <td class="tdMovie">
      <a href="/subtitles/Game_Of_Thrones_01x02-70363/" class="tooltip"
         title="&lt;div&gt;&lt;b&gt;Movie: Game Of Thrones - 01x02&lt;/b&gt;&lt;br&gt;generic.release&lt;/div&gt;">Game Of Thrones - 01x02</a>
      <span class="smGray">&nbsp;(2011)</span>
    </td>
    <td>1</td>
    <td>23.976</td>
    <td><a href="/subtitles/Game_Of_Thrones_01x02-70363/!" target="_blank">----</a></td>
    <td><a href="/subtitles/Game_Of_Thrones_01x02-70363/!#comments" target="_blank">0</a></td>
    <td><a href="/search.php?t=1&amp;u=naliareev">naliareev</a></td>
    <td>24533</td>
    <td><a href="/subtitles/Game_Of_Thrones_01x02-70363/!" target="_blank"><span class="sm">download</span></a></td>
    <td align="center">---</td>
    <td><input class="filesChk" type="checkbox" name="ids[]" value="70363" /></td>
  </tr>
</table>
</body>
</html>
"""

DETAIL_GENERIC_EPISODE = b"""
<!doctype html>
<html>
<body>
<div class="rarview">
  <label><a href="/getentry.php?id=70363&amp;ei=0">generic.release.srt</a></label>
</div>
</body>
</html>
"""

DETAIL_SINGLE_FILE = b"""
<!doctype html>
<html>
<body>
<div class="rarview">
  <label><a href="/getentry.php?id=144478&amp;ei=0">Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX.srt</a></label>
</div>
</body>
</html>
"""

SEARCH_SHOW_S01E05_BG = b"""
<!doctype html>
<html>
<body>
<table>
  <tr bgcolor="#333333" onmouseover="this.style.backgroundColor='#454545'">
    <td class="tdMovie">
      <a href="/subtitles/Some_Show_01x05-80808/" class="tooltip"
         title="&lt;div&gt;&lt;b&gt;Movie: Some Show - 01x05&lt;/b&gt;&lt;br&gt;some.show.release&lt;/div&gt;">Some Show - 01x05</a>
      <span class="smGray">&nbsp;(2015)</span>
    </td>
    <td>1</td>
    <td>23.976</td>
    <td><a href="/subtitles/Some_Show_01x05-80808/!" target="_blank">----</a></td>
    <td><a href="/subtitles/Some_Show_01x05-80808/!#comments" target="_blank">0</a></td>
    <td><a href="/search.php?t=1&amp;u=naliareev">naliareev</a></td>
    <td>24533</td>
    <td><a href="/subtitles/Some_Show_01x05-80808/!" target="_blank"><span class="sm">download</span></a></td>
    <td align="center">---</td>
    <td><input class="filesChk" type="checkbox" name="ids[]" value="80808" /></td>
  </tr>
</table>
</body>
</html>
"""

DETAIL_GENERIC_RESOLUTION_FILE = b"""
<!doctype html>
<html>
<body>
<div class="rarview">
  <label><a href="/getentry.php?id=80808&amp;ei=0">Some.Show.720p.HDTV.x264.srt</a></label>
</div>
</body>
</html>
"""

DETAIL_FORCED_ONLY = b"""
<!doctype html>
<html>
<body>
<div class="rarview">
  <label><a href="/getentry.php?id=144478&amp;ei=0">Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX_FORCED.srt</a></label>
</div>
</body>
</html>
"""


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


class SubsUnacsParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_extracts_public_rows(self):
        rows = self.mod.parse_search_results(SEARCH_DUNE_EN)

        self.assertEqual(rows[0]["title"], "Dune")
        self.assertEqual(rows[0]["year"], 2021)
        self.assertEqual(rows[0]["download_url"], "https://subsunacs.net/subtitles/Dune-144478/")
        self.assertEqual(rows[0]["num_cds"], 1)
        self.assertEqual(rows[0]["fps"], 23.976)
        self.assertEqual(rows[0]["rating"], None)
        self.assertEqual(rows[0]["uploader"], "subs")

    def test_parse_detail_entries_filters_site_readme_files(self):
        entries = self.mod.parse_detail_entries(DETAIL_DUNE)

        self.assertEqual([entry["filename"] for entry in entries], [
            "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX.srt",
            "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX_FORCED.srt",
        ])
        self.assertEqual(entries[0]["entry_url"], "https://subsunacs.net/getentry.php?id=144478&ei=0")

    def test_archive_signature_detects_zip_rar_and_7z(self):
        # download() hands zip/rar/7z bytes back to the host; non-archive bytes stay content.
        self.assertTrue(self.mod._is_archive_body(_zip_body({"Movie.srt": "subtitle"})))
        self.assertTrue(self.mod._is_archive_body(b"Rar!\x1a\x07\x00payload"))
        self.assertTrue(self.mod._is_archive_body(b"7z\xbc\xaf\x27\x1cpayload"))
        self.assertFalse(self.mod._is_archive_body(b"1\r\nplain srt text\r\n"))


class SubsUnacsProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_posts_expected_payload_and_returns_direct_archive_candidate(self):
        provider = self.mod.SubsUnacsProvider()
        calls = []

        def post_stub(url, data, timeout=10, referer=None):
            del timeout, referer
            calls.append((url, data))
            return SEARCH_DUNE_EN

        def fail_get(url, timeout=10, referer=None):
            del timeout, referer
            raise AssertionError(f"search() must not fetch {url}")

        provider._http_post = post_stub
        provider._http_get = fail_get

        results = provider.search(
            {
                "kind": "movie",
                "title": "Dune",
                "year": 2021,
                "imdb_id": "tt1160419",
                "source": "WEBRip",
                "resolution": "1080p",
                "release_group": "SHITBOX",
                "fps": 23.976,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {},
        )

        self.assertEqual(calls[0][0], "https://subsunacs.net/search.php")
        self.assertEqual(calls[0][1]["m"], "Dune")
        self.assertEqual(calls[0][1]["l"], 1)
        self.assertEqual(calls[0][1]["y"], 2021)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"]["alpha3"], "eng")
        self.assertEqual(results[0]["filename"], "Dune")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertIn("source", results[0]["matches"])
        self.assertIn("resolution", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["download_url"], "https://subsunacs.net/subtitles/Dune-144478/")
        self.assertIsNone(results[0]["provider_payload"]["entry_url"])

    def test_search_episode_formats_query_and_returns_direct_archive_candidate(self):
        provider = self.mod.SubsUnacsProvider()
        calls = []

        provider._http_post = lambda url, data, timeout=10, referer=None: calls.append(data) or SEARCH_GOT_BG
        provider._http_get = lambda url, timeout=10, referer=None: (_ for _ in ()).throw(AssertionError(url))

        results = provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "season": 1,
                "episode": 1,
                "source": "HDTV",
                "release_group": "fever",
                "fps": 23.976,
            },
            [{"alpha3": "bul", "alpha2": "bg"}],
            {},
        )

        self.assertEqual(calls[0]["m"], "Game of Thrones 01 01")
        self.assertEqual(calls[0]["l"], 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["filename"], "Game Of Thrones S01E01")
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["download_url"], "https://subsunacs.net/subtitles/Game_Of_Thrones_01x01-70362/")
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 1)

    def test_search_applies_legacy_movie_title_aliases(self):
        provider = self.mod.SubsUnacsProvider()
        calls = []
        provider._http_post = lambda url, data, timeout=10, referer=None: calls.append(data) or b""
        provider._http_get = lambda url, timeout=10, referer=None: b""

        provider.search(
            {"kind": "movie", "title": "Bill & Ted Face the Music", "year": 2020},
            [{"alpha3": "eng", "alpha2": "en"}],
            {},
        )

        self.assertEqual(calls[0]["m"], "Bill Ted Face the Music")

    def test_search_movie_uses_rewritten_title_for_row_filter(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_post = lambda url, data, timeout=10, referer=None: SEARCH_BACK_TO_FUTURE_3_EN
        provider._http_get = lambda url, timeout=10, referer=None: DETAIL_SINGLE_FILE

        results = provider.search(
            {"kind": "movie", "title": "Back to the Future Part III", "year": 1990},
            [{"alpha3": "eng", "alpha2": "en"}],
            {},
        )

        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])

    def test_search_episode_rejects_rows_for_other_episodes(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_post = lambda url, data, timeout=10, referer=None: SEARCH_GOT_WRONG_EPISODE_BG
        provider._http_get = lambda url, timeout=10, referer=None: DETAIL_GENERIC_EPISODE

        results = provider.search(
            {"kind": "episode", "series": "Game of Thrones", "season": 1, "episode": 1},
            [{"alpha3": "bul", "alpha2": "bg"}],
            {},
        )

        self.assertEqual(results, [])

    def test_search_does_not_mislabel_unmarked_row_as_forced_variant(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_post = lambda url, data, timeout=10, referer=None: SEARCH_DUNE_EN

        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [
                {"alpha3": "eng", "alpha2": "en", "forced": False, "hi": False},
                {"alpha3": "eng", "alpha2": "en", "forced": True, "hi": False},
            ],
            {},
        )

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["language"]["forced"])
        self.assertEqual(results[0]["filename"], "Dune")

    def test_download_fetches_direct_entry_and_normalizes_line_endings(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_get = lambda url, timeout=10, referer=None: b"1\r\nText\r\n"

        content = provider.download(
            {
                "entry_url": "https://subsunacs.net/getentry.php?id=144478&ei=0",
                "filename": "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX.srt",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )
        data = base64.b64decode(content["content_b64"])

        self.assertEqual(data, b"1\nText\n")
        self.assertEqual(content["content_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(content["format"], "srt")

    def test_download_resolves_html_detail_page_entries(self):
        provider = self.mod.SubsUnacsProvider()
        seen_urls = []

        def get_stub(url, timeout=10, referer=None):
            del timeout, referer
            seen_urls.append(url)
            if "getentry.php" in url:
                return b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"
            return DETAIL_DUNE

        provider._http_get = get_stub
        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Dune-144478/",
                "filename": "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX.srt",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        self.assertEqual(
            seen_urls,
            [
                "https://subsunacs.net/subtitles/Dune-144478/",
                "https://subsunacs.net/getentry.php?id=144478&ei=0",
            ],
        )
        self.assertEqual(base64.b64decode(content["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")

    def test_download_detail_page_rejects_forced_only_for_normal_request(self):
        provider = self.mod.SubsUnacsProvider()
        seen_urls = []

        def get_stub(url, timeout=10, referer=None):
            del timeout, referer
            seen_urls.append(url)
            if "getentry.php" in url:
                return b"1\r\n00:00:01,000 --> 00:00:02,000\r\nForced\r\n"
            return DETAIL_FORCED_ONLY

        provider._http_get = get_stub
        with self.assertRaisesRegex(ValueError, "language variant"):
            provider.download(
                {"download_url": "https://subsunacs.net/subtitles/Dune-144478/", "filename": "Dune"},
                {"alpha3": "eng", "alpha2": "en", "forced": False, "hi": False},
                {},
            )
        self.assertEqual(seen_urls, ["https://subsunacs.net/subtitles/Dune-144478/"])

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Dune-144478/", "filename": "Dune"},
            {"alpha3": "eng", "alpha2": "en", "forced": True, "hi": False},
            {},
        )
        self.assertEqual(base64.b64decode(content["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nForced\n")

    def test_download_detail_page_filters_season_pack_by_season_and_episode(self):
        provider = self.mod.SubsUnacsProvider()
        seen_urls = []

        def get_stub(url, timeout=10, referer=None):
            del timeout, referer
            seen_urls.append(url)
            if "getentry.php" in url:
                return b"1\r\n00:00:01,000 --> 00:00:02,000\r\nEpisode 2\r\n"
            return DETAIL_GOT

        provider._http_get = get_stub
        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Game_Of_Thrones_Season_1-70362/",
                "filename": "Game Of Thrones",
                "season": 1,
                "episode": 2,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )
        self.assertEqual(
            seen_urls,
            [
                "https://subsunacs.net/subtitles/Game_Of_Thrones_Season_1-70362/",
                "https://subsunacs.net/getentry.php?id=70362&ei=1",
            ],
        )
        self.assertEqual(base64.b64decode(content["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nEpisode 2\n")

        with self.assertRaisesRegex(ValueError, "S01E99"):
            provider.download(
                {
                    "download_url": "https://subsunacs.net/subtitles/Game_Of_Thrones_Season_1-70362/",
                    "filename": "Game Of Thrones",
                    "season": 1,
                    "episode": 99,
                },
                {"alpha3": "bul", "alpha2": "bg"},
                {},
            )

    def test_search_keeps_generic_resolution_file_for_other_episodes(self):
        # Without the fix, "720p" is parsed as S07E20 and the file is dropped for S01E05.
        self.assertTrue(
            self.mod._file_matches_video(
                "Some.Show.720p.HDTV.x264.srt",
                {"kind": "episode", "series": "Some Show", "season": 1, "episode": 5},
                "episode",
            )
        )
        provider = self.mod.SubsUnacsProvider()
        provider._http_post = lambda url, data, timeout=10, referer=None: SEARCH_SHOW_S01E05_BG

        results = provider.search(
            {"kind": "episode", "series": "Some Show", "season": 1, "episode": 5},
            [{"alpha3": "bul", "alpha2": "bg"}],
            {},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["filename"], "Some Show S01E05")

    def test_variant_does_not_label_forced_file_for_normal_request(self):
        # A normal request must reject a _FORCED filename and accept a normal filename.
        self.assertFalse(
            self.mod._variant_matches_entry(
                {"forced": False, "hi": False},
                "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX_FORCED.srt",
            )
        )
        self.assertTrue(
            self.mod._variant_matches_entry(
                {"forced": True, "hi": False},
                "Dune.2021.1080p.WEBRip.DD5.1.x264-SHITBOX_FORCED.srt",
            )
        )

    def test_search_raises_on_browser_verification_challenge(self):
        provider = self.mod.SubsUnacsProvider()
        challenge = b"<!DOCTYPE html><html><head><title>Browser verification</title></head><body><script>fetch('/verify_bot.php')</script></body></html>"
        provider._http_post = lambda url, data, timeout=10, referer=None: challenge

        with self.assertRaisesRegex(RuntimeError, "browser verification"):
            provider.search(
                {"kind": "movie", "title": "Dune", "year": 2021},
                [{"alpha3": "bul", "alpha2": "bg"}],
                {},
            )

    def test_download_legacy_bang_url_falls_back_to_direct_archive_on_bot_challenge(self):
        provider = self.mod.SubsUnacsProvider()
        challenge = b"<!DOCTYPE html><html><head><title>Browser verification</title></head><body><script>fetch('/verify_bot.php')</script></body></html>"
        archive = _zip_body({"Dune.2021.srt": "1\n00:00:01,000 --> 00:00:02,000\nHi\n"})
        calls = []

        def get_stub(url, timeout=10, referer=None):
            del timeout, referer
            calls.append(url)
            if url.endswith("/!"):
                return challenge
            return archive

        provider._http_get = get_stub
        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!"},
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(
            calls,
            [
                "https://subsunacs.net/subtitles/Dune-144478/!",
                "https://subsunacs.net/subtitles/Dune-144478/",
            ],
        )
        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)

    def test_download_raises_on_browser_verification_challenge(self):
        provider = self.mod.SubsUnacsProvider()
        challenge = b"<!DOCTYPE html><html><head><title>Browser verification</title></head><body><script>fetch('/verify_bot.php')</script></body></html>"
        provider._http_get = lambda url, timeout=10, referer=None: challenge

        with self.assertRaisesRegex(ValueError, "browser verification"):
            provider.download(
                {"download_url": "https://subsunacs.net/subtitles/Dune-144478/"},
                {"alpha3": "bul", "alpha2": "bg"},
                {},
            )

    def test_search_season_pack_row_carries_requested_season_and_episode(self):
        provider = self.mod.SubsUnacsProvider()
        pack_html = b"""
        <!doctype html><html><body><table>
          <tr onmouseover="this.style.backgroundColor='#454545'">
            <td class="tdMovie">
              <a href="/subtitles/Some_Show_Season_1-90909/" class="tooltip" title="Some Show Season 1">Some Show</a>
              <span class="smGray">&nbsp;(2015)</span>
            </td>
            <td>1</td><td>23.976</td><td>----</td><td>0</td><td>subs</td>
          </tr>
        </table></body></html>
        """
        provider._http_post = lambda url, data, timeout=10, referer=None: pack_html

        results = provider.search(
            {"kind": "episode", "series": "Some Show", "season": 1, "episode": 5},
            [{"alpha3": "bul", "alpha2": "bg"}],
            {},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 5)

    def test_search_emits_single_archive_candidate_for_zip_download(self):
        # Members are no longer listed in the worker. A zip download becomes one candidate
        # whose download() hands the raw archive to the host.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body({"cd1/Movie.srt": "first", "cd2/Movie.srt": "second"})
        provider._http_post = lambda url, data, timeout=10, referer=None: SEARCH_DUNE_EN
        provider._http_get = lambda url, timeout=10, referer=None: archive

        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [{"alpha3": "eng", "alpha2": "en"}],
            {},
        )

        self.assertEqual(len(results), 1)
        payload = results[0]["provider_payload"]
        self.assertIsNone(payload.get("path"))
        self.assertIsNone(payload.get("entry_url"))

        provider._http_get = lambda url, timeout=10, referer=None: archive
        content = provider.download(payload, {"alpha3": "eng", "alpha2": "en"}, {})
        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertNotIn("encoding", content)

    def test_download_zip_returns_archive_bytes_and_carries_episode(self):
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body({"Show.S01E05.srt": "subtitle"})
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!", "episode": 5},
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(content["episode"], 5)
        self.assertNotIn("content_b64", content)
        self.assertNotIn("encoding", content)

    def test_download_rar_returns_archive_bytes(self):
        provider = self.mod.SubsUnacsProvider()
        archive = b"Rar!\x1a\x07\x00" + b"rar-archive-body"
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!", "episode": None},
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertIsNone(content["episode"])

    def test_download_archive_episode_is_none_for_movies(self):
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body({"Dune.2021.1080p.srt": "subtitle"})
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!"},
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        self.assertIn("archive_b64", content)
        self.assertIsNone(content["episode"])

    def test_download_rejects_empty_body(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_get = lambda url, timeout=10, referer=None: b"   \n\t  "

        with self.assertRaises(ValueError):
            provider.download(
                {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!"},
                {"alpha3": "eng", "alpha2": "en"},
                {},
            )

    def test_download_rejects_html_error_body(self):
        provider = self.mod.SubsUnacsProvider()
        provider._http_get = lambda url, timeout=10, referer=None: b"<!doctype html><html><body>error</body></html>"

        with self.assertRaises(ValueError):
            provider.download(
                {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!"},
                {"alpha3": "eng", "alpha2": "en"},
                {},
            )

    def test_download_zip_pins_member_matching_season_and_episode(self):
        # A season-pack zip carries several episodes; pin the member matching BOTH the
        # requested season and episode so the host reads the right one instead of guessing.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01E04.HDTV.x264.srt": "ep4",
                "Some.Show.S01E05.HDTV.x264.srt": "ep5",
                "Some.Show.S01E06.HDTV.x264.srt": "ep6",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!",
                "season": 1,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(content["member"], "Some.Show.S01E05.HDTV.x264.srt")
        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertNotIn("episode", content)

    def test_download_zip_defers_when_requested_episode_absent(self):
        # The requested S02E05 is in a different season; pinning a wrong member would
        # hard-fail the host download, so defer to host episode selection.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01E05.HDTV.x264.srt": "s1e5",
                "Some.Show.S03E05.HDTV.x264.srt": "s3e5",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show-80808/!",
                "season": 2,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertNotIn("member", content)
        self.assertEqual(content["episode"], 5)
        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)

    def test_download_zip_does_not_pin_wrong_season_for_repeated_episode(self):
        # The same episode number repeats across seasons; narrowing by BOTH season and
        # episode pins S02E05, never the S01E05 member.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01E05.720p.WEB.srt": "s1e5",
                "Some.Show.S02E05.720p.WEB.srt": "s2e5",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_02x05-80808/!",
                "season": 2,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(content["member"], "Some.Show.S02E05.720p.WEB.srt")

    def test_download_zip_ignores_macosx_sidecar_when_pinning(self):
        # __MACOSX/._ sidecars and dotfiles must never be pinned; only the real member is.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01E05.HDTV.srt": "real",
                "__MACOSX/._Some.Show.S01E05.HDTV.srt": "sidecar",
                "Some.Show.S01E06.HDTV.srt": "other",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!",
                "season": 1,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(content["member"], "Some.Show.S01E05.HDTV.srt")

    def test_download_zip_episode_token_does_not_match_resolution(self):
        # "720" (S07E20) must not match "720p"; the real S07E20 member is pinned, not the
        # S01E01 720p member.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01E01.720p.WEB.srt": "wrong",
                "Some.Show.S07E20.HDTV.srt": "right",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_07x20-80808/!",
                "season": 7,
                "episode": 20,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(content["member"], "Some.Show.S07E20.HDTV.srt")

    def test_download_zip_matches_separated_season_episode_token(self):
        # Tolerate a separator between the season and episode parts (S01.E05).
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body(
            {
                "Some.Show.S01.E05.HDTV.srt": "ep5",
                "Some.Show.S01.E06.HDTV.srt": "ep6",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!",
                "season": 1,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(content["member"], "Some.Show.S01.E05.HDTV.srt")

    def test_download_zip_defers_for_movie_multimember_archive(self):
        # Movies carry no episode to narrow on; a multi-member zip defers to the host.
        provider = self.mod.SubsUnacsProvider()
        archive = _zip_body({"cd1/Movie.srt": "first", "cd2/Movie.srt": "second"})
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Dune-144478/!"},
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        self.assertNotIn("member", content)
        self.assertIsNone(content["episode"])
        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)

    def test_download_rar_multimember_defers_to_episode_path(self):
        # rar is not stdlib-listable: always defer to host episode selection.
        provider = self.mod.SubsUnacsProvider()
        archive = b"Rar!\x1a\x07\x00" + b"rar-season-pack"
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {
                "download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!",
                "season": 1,
                "episode": 5,
            },
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertNotIn("member", content)
        self.assertEqual(content["episode"], 5)

    def test_download_seven_zip_returns_archive_bytes_and_carries_episode(self):
        # The host extraction stack now covers 7z too, so a .7z body is handed back as the
        # raw archive instead of being extracted in the worker.
        provider = self.mod.SubsUnacsProvider()
        archive = b"7z\xbc\xaf\x27\x1c" + b"seven-zip-body"
        provider._http_get = lambda url, timeout=10, referer=None: archive

        content = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!", "episode": 5},
            {"alpha3": "bul", "alpha2": "bg"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), archive)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(content["episode"], 5)
        self.assertNotIn("content_b64", content)
        self.assertNotIn("encoding", content)

    def test_download_zip_excludes_forced_members_for_normal_request(self):
        provider = self.mod.SubsUnacsProvider()
        only_forced = _zip_body(
            {
                "Some.Show.S01E05.HDTV.forced.srt": "forced",
                "Some.Show.S01E06.HDTV.srt": "ep6",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: only_forced
        deferred = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!", "season": 1, "episode": 5},
            {"alpha3": "bul", "alpha2": "bg", "forced": False},
            {},
        )
        self.assertNotIn("member", deferred)
        self.assertEqual(deferred["episode"], 5)

        mixed = _zip_body(
            {
                "Some.Show.S01E05.HDTV.forced.bg.srt": "forced",
                "Some.Show.S01E05.HDTV.srt": "normal",
            }
        )
        provider._http_get = lambda url, timeout=10, referer=None: mixed
        pinned = provider.download(
            {"download_url": "https://subsunacs.net/subtitles/Some_Show_01x05-80808/!", "season": 1, "episode": 5},
            {"alpha3": "bul", "alpha2": "bg", "forced": False},
            {},
        )
        self.assertEqual(pinned["member"], "Some.Show.S01E05.HDTV.srt")

    def test_url_allowlist_redirect_guard_read_cap_delay_and_linear_row_parse(self):
        import time
        import urllib.request
        from unittest.mock import patch

        provider = self.mod.SubsUnacsProvider()
        for bad in ("file:///etc/passwd", "http://subsunacs.net/search.php", "https://evil.example/x"):
            with self.assertRaises(ValueError):
                provider._http_get(bad)
            with self.assertRaises(ValueError):
                provider.download({"download_url": bad}, {"alpha3": "bul"}, {})

        handler = next(h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://subsunacs.net/search.php")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

        class BigResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                return b"A" * (n if n > 0 else 100)

        with patch.object(self.mod, "MAX_ARCHIVE_BYTES", 16), patch.object(provider._opener, "open", return_value=BigResponse()):
            with self.assertRaisesRegex(ValueError, "size limit"):
                provider._http_get("https://subsunacs.net/subtitles/Dune-144478/!")

        with patch.object(self.mod.time, "sleep") as mock_sleep:
            self.mod._sleep({"request_delay_ms": "250"})
            mock_sleep.assert_called_once_with(0.25)

        start = time.monotonic()
        self.assertEqual(self.mod.parse_search_results(b"<tr " * 5000), [])
        self.assertLess(time.monotonic() - start, 0.5)


if __name__ == "__main__":
    unittest.main()
