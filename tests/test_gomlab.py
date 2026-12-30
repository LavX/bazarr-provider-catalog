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
PROVIDER_DIR = ROOT / "providers" / "gomlab"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("gomlab_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_INTERSTELLAR_ENG = (FIXTURE_DIR / "gomlab_search_interstellar_eng.html").read_bytes()
SEARCH_AVENGERS_KR = (FIXTURE_DIR / "gomlab_search_avengers_kr.html").read_bytes()
SEARCH_BREAKING_BAD_EP = (FIXTURE_DIR / "gomlab_search_breaking_bad_ep.html").read_bytes()
SAMPLE_SMI_CP949 = (FIXTURE_DIR / "gomlab_sample_breaking_bad.smi").read_bytes()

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


class GomLabParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_movie_english_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_INTERSTELLAR_ENG)
        self.assertGreaterEqual(len(rows), 1)
        first = rows[0]
        self.assertEqual(first["lang_code"], "eng")
        self.assertIn("Interstellar", first["title"])
        self.assertTrue(first["intseq"].isdigit())
        self.assertEqual(
            first["download_url"],
            f"https://www.gomlab.com/en/subtitle-download?intseq={first['intseq']}",
        )

    def test_parse_search_results_korean_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_AVENGERS_KR)
        self.assertGreaterEqual(len(rows), 1)
        self.assertEqual(rows[0]["lang_code"], "kor")
        self.assertIn("Avengers", rows[0]["title"])

    def test_parse_search_results_episode_fixture(self):
        rows = self.mod.parse_search_results(SEARCH_BREAKING_BAD_EP)
        self.assertGreaterEqual(len(rows), 2)
        ep_rows = [r for r in rows if r["season"] == 1 and r["episode"] == 1]
        self.assertGreaterEqual(len(ep_rows), 2)

    def test_parse_search_results_empty_html(self):
        self.assertEqual(self.mod.parse_search_results(b"<html><body><table></table></body></html>"), [])

    def test_convert_sami_cp949_fixture_to_utf8_srt(self):
        srt_bytes = self.mod.convert_sami_to_srt(SAMPLE_SMI_CP949, preferred_alpha3="kor")
        srt_text = srt_bytes.decode("utf-8")
        self.assertIn("1\n00:02:12,773 --> 00:02:15,187\n", srt_text)
        self.assertIn("월터", srt_text)
        self.assertNotIn("<SYNC", srt_text)
        self.assertNotIn("&nbsp;", srt_text)

    def test_convert_sami_rejects_mismatched_single_language_track(self):
        with self.assertRaises(ValueError):
            self.mod.convert_sami_to_srt(SAMPLE_SMI_CP949, preferred_alpha3="eng")

    def test_convert_sami_selects_requested_track_from_multilingual_smi(self):
        multi_smi = (
            "<SAMI><BODY>"
            "<SYNC Start=1000><P Class=KRCC>안녕<br>세상"
            "<SYNC Start=3000><P Class=KRCC>&nbsp;"
            "<SYNC Start=1000><P Class=ENCC>Hello<br>World"
            "<SYNC Start=3000><P Class=ENCC>&nbsp;"
            "</BODY></SAMI>"
        ).encode("utf-8")
        en_srt = self.mod.convert_sami_to_srt(multi_smi, preferred_alpha3="eng").decode("utf-8")
        self.assertIn("Hello\nWorld", en_srt)
        self.assertNotIn("안녕", en_srt)

        ko_srt = self.mod.convert_sami_to_srt(multi_smi, preferred_alpha3="kor").decode("utf-8")
        self.assertIn("안녕\n세상", ko_srt)
        self.assertNotIn("Hello", ko_srt)

    def test_convert_sami_utf16_bom(self):
        utf16_smi = (
            "<SAMI><BODY>"
            "<SYNC Start=500><P Class=JPCC>こんにちは"
            "<SYNC Start=2500><P Class=JPCC>&nbsp;"
            "</BODY></SAMI>"
        ).encode("utf-16")
        srt = self.mod.convert_sami_to_srt(utf16_smi, preferred_alpha3="jpn").decode("utf-8")
        self.assertIn("00:00:00,500 --> 00:00:02,500\nこんにちは", srt)


class GomLabProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_english_returns_valid_candidates(self):
        provider = self.mod.GomLabProvider()
        calls = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            calls.append((url, referer))
            return SEARCH_INTERSTELLAR_ENG, ""

        provider._http_get = fake_get
        video = {
            "kind": "movie",
            "title": "Interstellar",
            "year": 2014,
            "resolution": "720p",
            "source": "BluRay",
            "release_group": "YIFY",
        }
        results = provider.search(video, [{"alpha3": "eng", "hi": False, "forced": False}], {})
        self.assertGreaterEqual(len(results), 1)
        self.assertTrue(any("preface=eng" in url for url, _ in calls))
        top = results[0]
        self.assertTrue(REQUIRED_CANDIDATE_KEYS.issubset(top.keys()))
        self.assertEqual(top["language"], {"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False})
        self.assertIn("title", top["matches"])
        self.assertIn("year", top["matches"])
        self.assertIn("release_group", top["matches"])

    def test_search_episode_finds_matching_season_and_episode(self):
        provider = self.mod.GomLabProvider()

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del url, timeout, referer, max_bytes
            return SEARCH_BREAKING_BAD_EP, ""

        provider._http_get = fake_get
        video = {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1}
        results = provider.search(video, [{"alpha3": "kor", "hi": False, "forced": False}], {})
        self.assertGreaterEqual(len(results), 1)
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])
        self.assertEqual(results[0]["language"]["alpha2"], "ko")

    def test_search_skips_forced_and_hi_when_normal_only(self):
        provider = self.mod.GomLabProvider()
        provider._http_get = lambda *a, **kw: (SEARCH_INTERSTELLAR_ENG, "")
        video = {"kind": "movie", "title": "Interstellar", "year": 2014}
        self.assertEqual(provider.search(video, [{"alpha3": "eng", "forced": True, "hi": False}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "eng", "forced": False, "hi": True}], {}), [])

    def test_download_direct_srt_returns_raw_content_without_encoding(self):
        provider = self.mod.GomLabProvider()
        raw_srt = b"1\r\n00:00:01,000 --> 00:00:03,000\r\nHello world\r\n"
        seen = []

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, max_bytes
            seen.append((url, referer))
            return raw_srt, 'attachment; filename="Interstellar.2014.English.srt"'

        provider._http_get = fake_get
        payload = {
            "intseq": "218834",
            "download_url": "https://www.gomlab.com/en/subtitle-download?intseq=218834",
            "page_url": "https://www.gomlab.com/en/subtitle-info?intseq=218834",
            "language": "eng",
        }
        result = provider.download(payload, {"alpha3": "eng"}, {})
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_type"], "application/x-subrip")
        self.assertNotIn("encoding", result)
        self.assertFalse(result["empty"])
        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:03,000\nHello world\n")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())
        self.assertEqual(seen[0][1], "https://www.gomlab.com/en/subtitle-info?intseq=218834")

    def test_download_smi_converts_to_utf8_srt(self):
        provider = self.mod.GomLabProvider()
        provider._http_get = lambda *a, **kw: (SAMPLE_SMI_CP949, 'attachment; filename="Breaking.Bad.S01E01.smi"')
        result = provider.download(
            {"intseq": "199391", "language": "kor"},
            {"alpha3": "kor"},
            {},
        )
        self.assertEqual(result["format"], "srt")
        self.assertNotIn("encoding", result)
        text = base64.b64decode(result["content_b64"]).decode("utf-8")
        self.assertIn("00:02:12,773 --> 00:02:15,187", text)
        self.assertIn("월터", text)

    def test_download_archive_returns_raw_archive_payload_and_pins_episode_member(self):
        provider = self.mod.GomLabProvider()
        archive_data = _zip_bytes({
            "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
            "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_get = lambda *a, **kw: (archive_data, 'attachment; filename="Show.S01.zip"')
        result = provider.download({"intseq": "999", "season": 1, "episode": 2}, {"alpha3": "kor"}, {})
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive_data).hexdigest())
        self.assertEqual(result["member"], "Show.S01E02.srt")
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive_data)

    def test_download_rejects_empty_and_html_error_responses(self):
        provider = self.mod.GomLabProvider()
        provider._http_get = lambda *a, **kw: (b"   ", "")
        with self.assertRaises(ValueError):
            provider.download({"intseq": "1"}, {"alpha3": "eng"}, {})

        provider._http_get = lambda *a, **kw: (b"<!DOCTYPE html><html><body>Error</body></html>", "")
        with self.assertRaises(ValueError):
            provider.download({"intseq": "1"}, {"alpha3": "eng"}, {})


class GomLabHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_url_guard_and_redirect_handler_block_disallowed_targets(self):
        provider = self.mod.GomLabProvider()
        for bad_url in (
            "",
            " https://www.gomlab.com/en/subtitle",
            "https://www.gomlab.com/en/subtitle ",
            "file:///etc/passwd",
            "http://www.gomlab.com/en/subtitle",
            "https://evil.example/en/subtitle",
            "https://user:pass@www.gomlab.com/en/subtitle",
            "https://gomlab.com.evil.example/en/subtitle",
            "https://evil.example\\.gomlab.com/en/subtitle",
            "https://.gomlab.com/en/subtitle",
            "https://a..gomlab.com/en/subtitle",
            "https://www.gomlab.com./en/subtitle",
            "https://www.gomlab.com/en/subtitle\r\nX-Injected: 1",
            "https://www.gomlab.com/en/subtitle\x00",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)

        handler = self.mod._GomLabRedirectHandler()
        req = urllib.request.Request("https://www.gomlab.com/en/subtitle")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://www.gomlab.com/en/subtitle")

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        bad_html = "<tr><td>" * 5000 + "subtitle-info"
        start = time.perf_counter()
        self.mod.parse_search_results(bad_html)
        self.assertLess(time.perf_counter() - start, 0.1)

        bad_sami = (b"<SYNC " + b"a" * 30000 + b"><P " + b"b" * 30000 + b">")
        start = time.perf_counter()
        with self.assertRaises(ValueError):
            self.mod.convert_sami_to_srt(bad_sami)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_select_zip_member_excludes_forced_for_normal_requests(self):
        provider = self.mod.GomLabProvider()
        # Forced S01E01 + normal S01E02 must fail for normal S01E01 request.
        forced_ep1 = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
        })
        provider._http_get = lambda *a, **kw: (forced_ep1, 'attachment; filename="Show.zip"')
        with self.assertRaises(ValueError):
            provider.download({"intseq": "1", "season": 1, "episode": 1, "forced": False}, {"alpha3": "kor"}, {})

        # Normal + forced siblings pin the normal member for normal requests.
        mixed = _zip_bytes({
            "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nNormal\n",
        })
        provider._http_get = lambda *a, **kw: (mixed, 'attachment; filename="Show.zip"')
        res = provider.download({"intseq": "1", "season": 1, "episode": 1, "forced": False}, {"alpha3": "kor"}, {})
        self.assertEqual(res["member"], "Show.S01E01.srt")

        # Forced-only archive rejected for normal movie request.
        forced_only = _zip_bytes({"Movie.2014.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n"})
        provider._http_get = lambda *a, **kw: (forced_only, 'attachment; filename="Movie.zip"')
        with self.assertRaises(ValueError):
            provider.download({"intseq": "1", "forced": False}, {"alpha3": "eng"}, {})

    def test_convert_sami_splits_multiple_language_paragraphs_under_same_sync(self):
        multilingual_sami = (
            b"<SAMI><BODY>"
            b"<SYNC Start=1000><P Class=KRCC>Korean line<P Class=ENCC>English line"
            b"<SYNC Start=3000><P Class=KRCC>&nbsp;<P Class=ENCC>&nbsp;"
            b"</BODY></SAMI>"
        )
        en_srt = self.mod.convert_sami_to_srt(multilingual_sami, preferred_alpha3="eng").decode("utf-8")
        kr_srt = self.mod.convert_sami_to_srt(multilingual_sami, preferred_alpha3="kor").decode("utf-8")
        self.assertIn("English line", en_srt)
        self.assertNotIn("Korean line", en_srt)
        self.assertIn("Korean line", kr_srt)
        self.assertNotIn("English line", kr_srt)

    def test_convert_sami_respects_declared_shift_jis_charset(self):
        jp_text = "こんにちは世界"
        sami_bytes = (
            '<SAMI><HEAD><META http-equiv="Content-Type" content="text/html; charset=shift_jis"></HEAD>'
            f"<BODY><SYNC Start=1000><P Class=JPCC>{jp_text}<SYNC Start=3000><P Class=JPCC>&nbsp;</BODY></SAMI>"
        ).encode("shift_jis")
        srt_text = self.mod.convert_sami_to_srt(sami_bytes, preferred_alpha3="jpn").decode("utf-8")
        self.assertIn(jp_text, srt_text)

    def test_convert_sami_rejects_multilingual_file_missing_requested_language(self):
        multilingual_sami = (
            b"<SAMI><BODY>"
            b"<SYNC Start=1000><P Class=KRCC>Korean line<P Class=ENCC>English line"
            b"<SYNC Start=3000><P Class=KRCC>&nbsp;<P Class=ENCC>&nbsp;"
            b"</BODY></SAMI>"
        )
        with self.assertRaises(ValueError):
            self.mod.convert_sami_to_srt(multilingual_sami, preferred_alpha3="jpn")

    def test_multi_episode_list_input_does_not_raise(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Show", "season": [1], "episode": [2, 3]},
            {"media_type": "episode", "title": "Show S01E02", "season": 1, "episode": 2},
        )
        self.assertIn("season", matches)
        self.assertIn("episode", matches)
        self.assertTrue(
            self.mod._row_matches_video(
                {"title": "Show S01E02", "season": 1, "episode": 2},
                {"kind": "episode", "series": "Show", "season": [1], "episode": [2, 3]},
                "episode",
            )
        )


if __name__ == "__main__":
    unittest.main()
