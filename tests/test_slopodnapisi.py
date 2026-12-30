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
PROVIDER_DIR = ROOT / "providers" / "slopodnapisi"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("slopodnapisi_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_INTERSTELLAR = (FIXTURE_DIR / "slopodnapisi_search_interstellar.html").read_bytes()
SEARCH_THE_ARK_EP = (FIXTURE_DIR / "slopodnapisi_search_the_ark_ep.html").read_bytes()
DETAIL_INTERSTELLAR = (FIXTURE_DIR / "slopodnapisi_detail_interstellar.html").read_bytes()
DETAIL_THE_ARK_EP = (FIXTURE_DIR / "slopodnapisi_detail_the_ark_ep.html").read_bytes()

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


class SloPodnapisiParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_movie_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_INTERSTELLAR)
        self.assertGreaterEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["subtitle_id"], "19786")
        self.assertEqual(first["title"], "Interstellar")
        self.assertEqual(first["year"], 2014)
        self.assertEqual(first["lang_alpha3"], "hrv")
        self.assertAlmostEqual(first["fps"], 23.976, places=3)
        self.assertIsNone(first["season"])
        self.assertIsNone(first["episode"])
        self.assertIsNone(first["uploader"])

    def test_parse_search_results_episode_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_THE_ARK_EP)
        self.assertGreaterEqual(len(rows), 1)
        ep = rows[0]
        self.assertEqual(ep["subtitle_id"], "36994")
        self.assertEqual(ep["title"], "The Ark")
        self.assertEqual(ep["season"], 2)
        self.assertEqual(ep["episode"], 1)
        self.assertEqual(ep["lang_alpha3"], "slv")
        self.assertEqual(ep["uploader"], "viper")
        self.assertIn("The.Ark.S02E01", ep["release"])

    def test_parse_detail_page_extracts_download_link_and_release(self):
        movie_detail = self.mod.parse_detail_page(DETAIL_INTERSTELLAR)
        self.assertEqual(
            movie_detail["download_url"],
            "https://www.slo-podnapisi.net/prenesi-podnapis/prenos/a7c51465e59fbcd0f9305d83cbec570a.zip/",
        )
        self.assertEqual(movie_detail["release"], "")

        ep_detail = self.mod.parse_detail_page(DETAIL_THE_ARK_EP)
        self.assertIn("prenesi-podnapis/prenos/", ep_detail["download_url"])
        self.assertEqual(ep_detail["release"], "The.Ark.S02E01.720p.HDTV.x264-SYNCOPY")

    def test_parse_search_results_empty_html(self):
        self.assertEqual(self.mod.parse_search_results(b"<html><body></body></html>"), [])


class SloPodnapisiProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_croatian_returns_matching_candidates(self):
        provider = self.mod.SloPodnapisiProvider()
        calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            calls.append((url, referer))
            return SEARCH_INTERSTELLAR

        provider._http_get = fake_get
        video = {"kind": "movie", "title": "Interstellar", "year": 2014, "fps": 23.976}
        results = provider.search(video, [{"alpha3": "hrv", "hi": False, "forced": False}], {})
        self.assertGreaterEqual(len(results), 1)
        self.assertIn("isci=Interstellar", calls[0][0])
        self.assertIn("j=2", calls[0][0])
        top = results[0]
        self.assertTrue(REQUIRED_CANDIDATE_KEYS.issubset(top.keys()))
        self.assertEqual(top["language"], {"alpha3": "hrv", "alpha2": "hr", "hi": False, "forced": False})
        self.assertIn("title", top["matches"])
        self.assertIn("year", top["matches"])
        self.assertIn("fps", top["matches"])

    def test_search_episode_slovenian_passes_se_and_ep_params(self):
        provider = self.mod.SloPodnapisiProvider()
        calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            calls.append(url)
            return SEARCH_THE_ARK_EP

        provider._http_get = fake_get
        video = {"kind": "episode", "series": "The Ark", "season": 2, "episode": 1, "resolution": "720p"}
        results = provider.search(video, [{"alpha3": "slv", "hi": False, "forced": False}], {})
        self.assertEqual(len(results), 1)
        self.assertIn("se=2", calls[0])
        self.assertIn("ep=1", calls[0])
        self.assertIn("j=1", calls[0])
        self.assertEqual(results[0]["language"], {"alpha3": "slv", "alpha2": "sl", "hi": False, "forced": False})
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_search_skips_forced_and_hi_requests_and_wrong_episode(self):
        provider = self.mod.SloPodnapisiProvider()
        provider._http_get = lambda *a, **kw: SEARCH_THE_ARK_EP
        video = {"kind": "episode", "series": "The Ark", "season": 2, "episode": 1}
        self.assertEqual(provider.search(video, [{"alpha3": "slv", "forced": True, "hi": False}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "slv", "forced": False, "hi": True}], {}), [])
        self.assertEqual(
            provider.search({"kind": "episode", "series": "The Ark", "season": 2, "episode": 9}, ["slv"], {}),
            [],
        )

    def test_download_fetches_detail_then_returns_raw_zip_archive(self):
        provider = self.mod.SloPodnapisiProvider()
        zip_data = _zip_bytes({"Interstellar.2014.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBok\n"})
        calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            calls.append((url, referer))
            if "/info/p/" in url:
                return DETAIL_INTERSTELLAR
            return zip_data

        provider._http_get = fake_get
        result = provider.download(
            {"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/", "episode": None},
            {"alpha3": "hrv"},
            {},
        )
        self.assertEqual(len(calls), 2)
        self.assertIn("prenesi-podnapis/prenos/", calls[1][0])
        self.assertEqual(calls[1][1], "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/")
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_data).hexdigest())
        self.assertEqual(base64.b64decode(result["archive_b64"]), zip_data)
        self.assertNotIn("encoding", result)

    def test_download_rejects_missing_link_empty_and_html_body(self):
        provider = self.mod.SloPodnapisiProvider()
        provider._http_get = lambda *a, **kw: b"<html><body>No download link</body></html>"
        with self.assertRaises(ValueError):
            provider.download({"page_url": "https://www.slo-podnapisi.net/info/p/1/l/2020/i/x/"}, {"alpha3": "slv"}, {})

        provider._http_get = lambda url, *a, **kw: DETAIL_INTERSTELLAR if "/info/p/" in url else b""
        with self.assertRaises(ValueError):
            provider.download({"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/"}, {"alpha3": "hrv"}, {})

        provider._http_get = lambda url, *a, **kw: (
            DETAIL_INTERSTELLAR if "/info/p/" in url else b"<!doctype html><html><body>Error</body></html>"
        )
        with self.assertRaises(ValueError):
            provider.download({"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/"}, {"alpha3": "hrv"}, {})


class SloPodnapisiHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_url_guard_and_redirect_handler_block_disallowed_targets(self):
        provider = self.mod.SloPodnapisiProvider()
        for bad_url in (
            "",
            " https://www.slo-podnapisi.net/podnapisi/",
            "file:///etc/passwd",
            "http://www.slo-podnapisi.net/podnapisi/",
            "https://evil.example/podnapisi/",
            "https://user:pass@www.slo-podnapisi.net/podnapisi/",
            "https://slo-podnapisi.net.evil.example/podnapisi/",
            "https://evil.example\\.slo-podnapisi.net/podnapisi/",
            "https://.slo-podnapisi.net/podnapisi/",
            "https://a..slo-podnapisi.net/podnapisi/",
            "https://www.slo-podnapisi.net./podnapisi/",
            "https://www.slo-podnapisi.net/podnapisi/\r\nX-Injected: 1",
            "https://www.slo-podnapisi.net/podnapisi/\x00",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)

        handler = self.mod._SloPodnapisiRedirectHandler()
        req = urllib.request.Request("https://www.slo-podnapisi.net/podnapisi/")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://www.slo-podnapisi.net/podnapisi/")

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        bad_html = (
            '<div id="podnapisi_okno_podatki">'
            + '<span class="podnapisi_podnapis_text_levo" ' + "a" * 60000 + ">"
            + '<span class="podnapisi_naslov_text_sezona">' * 3000
        )
        start = time.perf_counter()
        self.mod.parse_search_results(bad_html)
        self.mod.parse_detail_page(bad_html)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_select_zip_member_excludes_forced_for_normal_requests(self):
        provider = self.mod.SloPodnapisiProvider()
        forced_ep1 = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_get = lambda url, *a, **kw: DETAIL_INTERSTELLAR if "/info/p/" in url else forced_ep1
        with self.assertRaises(ValueError):
            provider.download(
                {"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/", "season": 1, "episode": 1, "forced": False},
                {"alpha3": "slv"},
                {},
            )

        mixed = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nNormal\n",
        })
        provider._http_get = lambda url, *a, **kw: DETAIL_INTERSTELLAR if "/info/p/" in url else mixed
        res = provider.download(
            {"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/", "season": 1, "episode": 1, "forced": False},
            {"alpha3": "slv"},
            {},
        )
        self.assertEqual(res["member"], "Show.S01E01.srt")

        forced_only = _zip_bytes({"Movie.2014.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n"})
        provider._http_get = lambda url, *a, **kw: DETAIL_INTERSTELLAR if "/info/p/" in url else forced_only
        with self.assertRaises(ValueError):
            provider.download(
                {"page_url": "https://www.slo-podnapisi.net/info/p/19786/l/2014/i/interstellar/", "forced": False},
                {"alpha3": "hrv"},
                {},
            )


if __name__ == "__main__":
    unittest.main()
