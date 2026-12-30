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
PROVIDER_DIR = ROOT / "providers" / "r3sub"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("r3sub_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_INTERSTELLAR = (FIXTURE_DIR / "r3sub_search_interstellar.html").read_bytes()
SEARCH_BREAKING_BAD = (FIXTURE_DIR / "r3sub_search_breaking_bad.html").read_bytes()
SHOW_INTERSTELLAR = (FIXTURE_DIR / "r3sub_show_interstellar.html").read_bytes()

DOWNLOAD_STEP2_HTML = b"""<!DOCTYPE html>
<html><body>
<form id="commentForm" method="post" action="/jpdown1.php" enctype="multipart/form-data">
  <input name="id" type="hidden" value="e346a95772"/>
  <input name="lang" type="hidden" value="tw">
</form>
</body></html>
"""

DOWNLOAD_STEP2_CAPTCHA_HTML = b"""<!DOCTYPE html>
<html><body>
<form id="commentForm" method="post" action="/jpdown1.php">
  <input name="id" type="hidden" value="e346a95772"/>
  <input name="lang" type="hidden" value="cn">
  <div id="embed-captcha"></div>
</form>
</body></html>
"""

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


class R3SubParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_movie_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_INTERSTELLAR)
        self.assertEqual(len(rows), 3)
        first = rows[0]
        self.assertEqual(first["sub_id"], "e346a95772")
        self.assertEqual(first["en_title"], "Interstellar")
        self.assertEqual(first["year"], 2014)
        self.assertEqual(first["imdb_id"], "tt0816692")
        self.assertEqual(first["format_badge"], "SRT")
        self.assertEqual(first["media_badge"], "電影")
        self.assertEqual(first["page_url"], "https://r3sub.com/show.php?id=e346a95772")

    def test_parse_search_results_episode_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_BREAKING_BAD)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["en_title"], "Breaking Bad")
        self.assertEqual(rows[0]["imdb_id"], "tt0903747")
        self.assertEqual(rows[0]["year"], 2008)

    def test_parse_show_download_form_extracts_zh_form_not_cn(self):
        form = self.mod.parse_show_download_form(SHOW_INTERSTELLAR)
        self.assertIsNotNone(form)
        self.assertEqual(form["id"], "e346a95772")
        self.assertEqual(form["lang"], "zh")
        self.assertEqual(form["filename"], "Interstellar.HK.rar")

    def test_parse_jpdown_form_parses_clean_form_and_rejects_captcha(self):
        jp = self.mod.parse_jpdown_form(DOWNLOAD_STEP2_HTML)
        self.assertEqual(jp["action"], "https://r3sub.com/jpdown1.php")
        self.assertEqual(jp["id"], "e346a95772")
        self.assertEqual(jp["lang"], "tw")

        with self.assertRaises(ValueError):
            self.mod.parse_jpdown_form(DOWNLOAD_STEP2_CAPTCHA_HTML)


class R3SubProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_by_imdb_for_zho_tw_filters_huge_bitmap_pack(self):
        provider = self.mod.R3SubProvider()
        calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            calls.append((url, referer))
            return SEARCH_INTERSTELLAR

        provider._http_get = fake_get
        video = {"kind": "movie", "title": "Interstellar", "year": 2014, "imdb_id": "tt0816692"}
        results = provider.search(video, [{"alpha3": "zho", "country_alpha2": "TW", "hi": False, "forced": False}], {})
        self.assertEqual(len(calls), 1)
        self.assertIn("s=tt0816692", calls[0][0])
        self.assertEqual(calls[0][1], "https://r3sub.com/")
        # 49.5MB non-SRT bitmap .sup pack (6b46155176) is filtered out; 2 SRT packs remain.
        sub_ids = [r["provider_payload"]["sub_id"] for r in results]
        self.assertIn("e346a95772", sub_ids)
        self.assertNotIn("6b46155176", sub_ids)

        top = results[0]
        self.assertTrue(REQUIRED_CANDIDATE_KEYS.issubset(top.keys()))
        self.assertEqual(
            top["language"],
            {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW", "hi": False, "forced": False},
        )
        self.assertIn("imdb_id", top["matches"])
        self.assertIn("title", top["matches"])
        self.assertIn("year", top["matches"])

    def test_search_supports_plain_zho_and_skips_zho_cn_and_forced_hi(self):
        provider = self.mod.R3SubProvider()
        provider._http_get = lambda *a, **kw: SEARCH_INTERSTELLAR
        video = {"kind": "movie", "title": "Interstellar", "year": 2014, "imdb_id": "tt0816692"}

        plain = provider.search(video, [{"alpha3": "zho", "hi": False, "forced": False}], {})
        self.assertGreaterEqual(len(plain), 1)
        self.assertEqual(plain[0]["language"], {"alpha3": "zho", "alpha2": "zh", "hi": False, "forced": False})

        self.assertEqual(provider.search(video, [{"alpha3": "zho", "country_alpha2": "CN"}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "zho", "country_alpha2": "TW", "forced": True}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "zho", "country_alpha2": "TW", "hi": True}], {}), [])

    def test_search_episode_sets_season_and_episode_in_payload(self):
        provider = self.mod.R3SubProvider()
        provider._http_get = lambda *a, **kw: SEARCH_BREAKING_BAD
        video = {"kind": "episode", "series": "Breaking Bad", "season": 2, "episode": 5, "series_imdb_id": "tt0903747"}
        results = provider.search(video, ["zho-TW"], {})
        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["season"], 2)
        self.assertEqual(results[0]["provider_payload"]["episode"], 5)
        self.assertIn("imdb_id", results[0]["matches"])

    def test_download_executes_three_step_flow_and_returns_rar_archive(self):
        provider = self.mod.R3SubProvider()
        rar_bytes = b"Rar!\x1a\x07\x00" + b"payload-bytes"
        get_calls = []
        post_calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            get_calls.append((url, referer))
            return SHOW_INTERSTELLAR

        def fake_post(url, data, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            post_calls.append((url, data, referer))
            if url.endswith("/download.php"):
                return DOWNLOAD_STEP2_HTML
            return rar_bytes

        provider._http_get = fake_get
        provider._http_post = fake_post
        result = provider.download({"sub_id": "e346a95772", "episode": None}, {"alpha3": "zho"}, {})
        self.assertEqual(get_calls[0], ("https://r3sub.com/show.php?id=e346a95772", "https://r3sub.com/"))
        self.assertEqual(post_calls[0][0], "https://r3sub.com/download.php")
        self.assertEqual(post_calls[0][1]["filename"], "Interstellar.HK.rar")
        self.assertEqual(post_calls[1][0], "https://r3sub.com/jpdown1.php")
        self.assertEqual(post_calls[1][2], "https://r3sub.com/download.php")
        self.assertEqual(result["archive_sha256"], hashlib.sha256(rar_bytes).hexdigest())
        self.assertEqual(base64.b64decode(result["archive_b64"]), rar_bytes)
        self.assertNotIn("encoding", result)

    def test_download_rejects_empty_and_html_and_sup_bitmap(self):
        provider = self.mod.R3SubProvider()
        sup_show = SHOW_INTERSTELLAR.replace(b"Interstellar.HK.rar", b"Interstellar-Sups.rar")
        provider._http_get = lambda *a, **kw: sup_show
        with self.assertRaises(ValueError):
            provider.download({"sub_id": "6b46155176"}, {"alpha3": "zho"}, {})

        provider._http_get = lambda *a, **kw: SHOW_INTERSTELLAR
        provider._http_post = lambda url, *a, **kw: DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else b""
        with self.assertRaises(ValueError):
            provider.download({"sub_id": "e346a95772"}, {"alpha3": "zho"}, {})

        provider._http_post = lambda url, *a, **kw: (
            DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else b"<html><body>Error</body></html>"
        )
        with self.assertRaises(ValueError):
            provider.download({"sub_id": "e346a95772"}, {"alpha3": "zho"}, {})

    def test_download_pins_multi_member_zip_for_episode(self):
        provider = self.mod.R3SubProvider()
        zip_data = _zip_bytes({
            "Breaking.Bad.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
            "Breaking.Bad.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_get = lambda *a, **kw: SHOW_INTERSTELLAR
        provider._http_post = lambda url, *a, **kw: DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else zip_data
        result = provider.download({"sub_id": "e346a95772", "season": 1, "episode": 2}, {"alpha3": "zho"}, {})
        self.assertEqual(result["member"], "Breaking.Bad.S01E02.srt")


class R3SubHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_url_guard_and_redirect_handler_block_disallowed_targets(self):
        provider = self.mod.R3SubProvider()
        for bad_url in (
            "",
            " https://r3sub.com/search.php?s=test",
            "file:///etc/passwd",
            "http://r3sub.com/search.php?s=test",
            "https://evil.example/search.php",
            "https://user:pass@r3sub.com/search.php",
            "https://r3sub.com.evil.example/search.php",
            "https://evil.example\\.r3sub.com/search.php",
            "https://.r3sub.com/search.php",
            "https://a..r3sub.com/search.php",
            "https://r3sub.com./search.php",
            "https://r3sub.com/search.php\r\nX-Injected: 1",
            "https://r3sub.com/search.php\x00",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)

        handler = self.mod._R3SubRedirectHandler()
        req = urllib.request.Request("https://r3sub.com/search.php")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        bad_html = (
            '<div class="movie movie--preview">'
            + "<a " + "a" * 30000 + ">"
            + "<p " + "b" * 30000 + ">"
            + '<meta name="description" ' + "c" * 30000 + ">"
            + '<form action="/download.php">' * 2000
        )
        start = time.perf_counter()
        self.mod.parse_search_results(bad_html)
        self.mod.parse_show_download_form(bad_html)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_select_zip_member_excludes_forced_for_normal_requests(self):
        provider = self.mod.R3SubProvider()
        provider._http_get = lambda *a, **kw: SHOW_INTERSTELLAR

        forced_ep1 = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_post = lambda url, *a, **kw: DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else forced_ep1
        with self.assertRaises(ValueError):
            provider.download({"sub_id": "e346a95772", "season": 1, "episode": 1, "forced": False}, {"alpha3": "zho"}, {})

        mixed = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nNormal\n",
        })
        provider._http_post = lambda url, *a, **kw: DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else mixed
        res = provider.download({"sub_id": "e346a95772", "season": 1, "episode": 1, "forced": False}, {"alpha3": "zho"}, {})
        self.assertEqual(res["member"], "Show.S01E01.srt")

        forced_only = _zip_bytes({"Movie.2014.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n"})
        provider._http_post = lambda url, *a, **kw: DOWNLOAD_STEP2_HTML if url.endswith("/download.php") else forced_only
        with self.assertRaises(ValueError):
            provider.download({"sub_id": "e346a95772", "forced": False}, {"alpha3": "zho"}, {})


if __name__ == "__main__":
    unittest.main()
