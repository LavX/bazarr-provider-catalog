import base64
import hashlib
import importlib.util
import io
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "grupahatak"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("grupahatak_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_TULSA = (FIXTURE_DIR / "grupahatak_search_tulsa.html").read_bytes()
SERIES_TULSA_KING = (FIXTURE_DIR / "grupahatak_series_tulsa_king.html").read_bytes()

REQUIRED_CANDIDATE_KEYS = {
    "provider",
    "id",
    "language",
    "release_info",
    "filename",
    "matches",
    "score",
    "score_without_hash",
    "score_out_of",
    "hash_verifiable",
    "hearing_impaired_verifiable",
    "hearing_impaired",
    "display",
    "provider_payload",
}


def _zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buf.getvalue()


class GrupaHatakParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_series_results_reads_main_content_only(self):
        series = self.mod.parse_series_results(SEARCH_TULSA)
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["series_id"], "889")
        self.assertEqual(series[0]["title"], "Tulsa King")
        self.assertEqual(series[0]["url"], "https://grupahatak.pl/napisy/889/Tulsa_King/")

    def test_parse_series_episodes_extracts_episodes_and_releases(self):
        episodes = self.mod.parse_series_episodes(
            SERIES_TULSA_KING,
            series_title="Tulsa King",
            page_url="https://grupahatak.pl/napisy/889/Tulsa_King/",
        )
        self.assertEqual(len(episodes), 9)
        ep1 = episodes[0]
        self.assertEqual(ep1["season"], 1)
        self.assertEqual(ep1["episode_start"], 1)
        self.assertEqual(ep1["episode_end"], 1)
        self.assertEqual(ep1["subtitle_id"], "34115")
        self.assertEqual(ep1["episode_title"], "Go West, Old Man")
        self.assertEqual(ep1["download_url"], "https://grupahatak.pl/napisy/pobierz/34115/")
        self.assertEqual(ep1["translator"], "HydeFromT70s")
        self.assertIn("1080p.AMZN.WEB-DL.DDP5.1.x264-NTb", ep1["releases"])
        self.assertNotIn("---", ep1["releases"])

    def test_parse_series_episodes_handles_empty_html(self):
        self.assertEqual(self.mod.parse_series_episodes(b"<html><body></body></html>"), [])


class GrupaHatakProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_episode_finds_matching_episode_and_scores_releases(self):
        provider = self.mod.GrupaHatakProvider()
        post_calls = []
        get_calls = []

        def fake_post(url, data, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            post_calls.append((url, data, referer))
            return SEARCH_TULSA

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            get_calls.append((url, referer))
            return SERIES_TULSA_KING

        provider._http_post = fake_post
        provider._http_get = fake_get
        video = {
            "kind": "episode",
            "series": "Tulsa King",
            "season": 1,
            "episode": 1,
            "resolution": "1080p",
            "source": "WEB-DL",
            "release_group": "NTb",
        }
        results = provider.search(video, [{"alpha3": "pol", "hi": False, "forced": False}], {})
        self.assertEqual(len(results), 1)
        self.assertEqual(post_calls[0][0], "https://grupahatak.pl/szukaj/")
        self.assertEqual(post_calls[0][1], {"szukaj": "Tulsa King"})
        self.assertEqual(get_calls[0][0], "https://grupahatak.pl/napisy/889/Tulsa_King/")

        top = results[0]
        self.assertTrue(REQUIRED_CANDIDATE_KEYS.issubset(top.keys()))
        self.assertEqual(top["language"], {"alpha3": "pol", "alpha2": "pl", "hi": False, "forced": False})
        self.assertIn("series", top["matches"])
        self.assertIn("season", top["matches"])
        self.assertIn("episode", top["matches"])
        self.assertIn("release_group", top["matches"])
        self.assertIn("resolution", top["matches"])
        self.assertIn("NTb", top["release_info"])

    def test_search_rejects_movies_wrong_language_wrong_episode_and_forced_hi(self):
        provider = self.mod.GrupaHatakProvider()
        provider._http_post = lambda *a, **kw: SEARCH_TULSA
        provider._http_get = lambda *a, **kw: SERIES_TULSA_KING

        self.assertEqual(provider.search({"kind": "movie", "title": "Interstellar"}, ["pol"], {}), [])
        self.assertEqual(
            provider.search({"kind": "episode", "series": "Tulsa King", "season": 1, "episode": 1}, ["eng"], {}),
            [],
        )
        self.assertEqual(
            provider.search({"kind": "episode", "series": "Tulsa King", "season": 2, "episode": 1}, ["pol"], {}),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Tulsa King", "season": 1, "episode": 1},
                [{"alpha3": "pol", "forced": True, "hi": False}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Tulsa King", "season": 1, "episode": 1},
                [{"alpha3": "pol", "forced": False, "hi": True}],
                {},
            ),
            [],
        )

    def test_download_returns_raw_zip_archive_with_referer(self):
        provider = self.mod.GrupaHatakProvider()
        zip_data = _zip_bytes({"Tulsa.King.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nCzesc\n"})
        seen = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            seen.append((url, referer))
            return zip_data

        provider._http_get = fake_get
        result = provider.download(
            {
                "subtitle_id": "34115",
                "download_url": "https://grupahatak.pl/napisy/pobierz/34115/",
                "page_url": "https://grupahatak.pl/napisy/889/Tulsa_King/",
                "season": 1,
                "episode": 1,
            },
            {"alpha3": "pol"},
            {},
        )
        self.assertEqual(
            seen[0],
            ("https://grupahatak.pl/napisy/pobierz/34115/", "https://grupahatak.pl/napisy/889/Tulsa_King/"),
        )
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_data).hexdigest())
        self.assertEqual(base64.b64decode(result["archive_b64"]), zip_data)
        self.assertEqual(result["member"], "Tulsa.King.S01E01.srt")
        self.assertNotIn("encoding", result)

    def test_download_rejects_empty_and_html_responses(self):
        provider = self.mod.GrupaHatakProvider()
        provider._http_get = lambda *a, **kw: b""
        with self.assertRaises(ValueError):
            provider.download({"subtitle_id": "34115"}, {"alpha3": "pol"}, {})

        provider._http_get = lambda *a, **kw: b"<!doctype html><html><body>Not found</body></html>"
        with self.assertRaises(ValueError):
            provider.download({"subtitle_id": "34115"}, {"alpha3": "pol"}, {})


class GrupaHatakHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_url_guard_and_redirect_handler_block_disallowed_targets(self):
        provider = self.mod.GrupaHatakProvider()
        for bad_url in (
            "",
            " https://grupahatak.pl/napisy/",
            "file:///etc/passwd",
            "http://grupahatak.pl/napisy/",
            "https://evil.example/napisy/",
            "https://user:pass@grupahatak.pl/napisy/",
            "https://grupahatak.pl.evil.example/napisy/",
            "https://evil.example\\.grupahatak.pl/napisy/",
            "https://.grupahatak.pl/napisy/",
            "https://a..grupahatak.pl/napisy/",
            "https://grupahatak.pl./napisy/",
            "https://grupahatak.pl/napisy/\r\nX-Injected: 1",
            "https://grupahatak.pl/napisy/\x00",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)

        handler = self.mod._GrupaHatakRedirectHandler()
        req = urllib.request.Request("https://grupahatak.pl/napisy/pobierz/34115/")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://grupahatak.pl/napisy/pobierz/34115/")

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        bad_html = (
            'role="main"'
            + "<a " + "a" * 30000 + ">"
            + "<td " + "b" * 30000 + ">"
            + "<p>" + " " * 30000 + "Tłumaczenie:" + " " * 20000
            + "<tr><td class='num_released'>01x01</td>Pasujące wydania:</b>" * 2000
        )
        start = time.perf_counter()
        self.mod.parse_series_results(bad_html)
        self.mod.parse_series_episodes(bad_html)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_select_zip_member_excludes_forced_for_normal_requests(self):
        provider = self.mod.GrupaHatakProvider()
        forced_ep1 = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_get = lambda *a, **kw: forced_ep1
        with self.assertRaises(ValueError):
            provider.download({"subtitle_id": "34115", "season": 1, "episode": 1, "forced": False}, {"alpha3": "pol"}, {})

        mixed = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nNormal\n",
        })
        provider._http_get = lambda *a, **kw: mixed
        res = provider.download({"subtitle_id": "34115", "season": 1, "episode": 1, "forced": False}, {"alpha3": "pol"}, {})
        self.assertEqual(res["member"], "Show.S01E01.srt")

        forced_only = _zip_bytes({"Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n"})
        provider._http_get = lambda *a, **kw: forced_only
        with self.assertRaises(ValueError):
            provider.download({"subtitle_id": "34115", "season": 1, "episode": 1, "forced": False}, {"alpha3": "pol"}, {})

    def test_multi_episode_list_input_supported(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Show", "season": [1], "episode": [2, 3]},
            {"series_title": "Show", "season": 1, "episode_start": 2, "episode_end": 2, "releases": []},
        )
        self.assertIn("season", matches)
        self.assertIn("episode", matches)
        provider = self.mod.GrupaHatakProvider()
        res = provider._result(
            {"kind": "episode", "series": "Show", "season": [1], "episode": [2, 3]},
            {
                "subtitle_id": "34115",
                "series_title": "Show",
                "season": 1,
                "episode_start": 2,
                "episode_end": 2,
                "releases": [],
                "page_url": "https://grupahatak.pl/napisy/1",
                "download_url": "https://grupahatak.pl/pobierz/34115",
            },
        )
        self.assertIn("S01E02", res["release_info"])


if __name__ == "__main__":
    unittest.main()
