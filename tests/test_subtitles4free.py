import base64
import hashlib
import importlib.util
import io
import json
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subtitles4free"
FIXTURES_DIR = ROOT / "tests" / "fixtures"

SRT_BODY = b"1\n00:00:01,000 --> 00:00:02,000\nSubtitles4Free test subtitle.\n"
ASS_BODY = b"[Script Info]\nTitle: Test\n"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("subtitles4free_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _zip_with(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return stream.getvalue()


class _FakeHeaders(dict):
    pass


class _FakeResponse:
    def __init__(self, body=b"ok", url="https://subtitles4free.net/", headers=None):
        self._body = body
        self._url = url
        self.headers = _FakeHeaders(headers or {})

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeOpener:
    def __init__(self, module, statuses, body=b"ok", url="https://subtitles4free.net/"):
        self.module = module
        self.statuses = list(statuses)
        self.body = body
        self.url = url
        self.calls = 0

    def open(self, request, timeout=None):
        del timeout
        self.calls += 1
        status = self.statuses.pop(0)
        if status != 200:
            raise self.module.urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(b""))
        return _FakeResponse(self.body, url=self.url)


class Subtitles4FreeParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_movie_fixture_extracts_rows_formats_hi_and_pager(self):
        html_bytes = (FIXTURES_DIR / "subtitles4free_movie_matrix_eng.html").read_bytes()
        rows = self.mod.parse_subtitle_rows(html_bytes, expected_site_lang="eng")

        # Fixture has 20 rows including 3 TXT rows that must be skipped
        self.assertEqual(len(rows), 17)
        by_id = {row["subtitle_id"]: row for row in rows}
        self.assertIn("13181197", by_id)
        sdh = by_id["13181197"]
        self.assertEqual(sdh["format"], "srt")
        self.assertTrue(sdh["hi"])
        self.assertEqual(sdh["added"], "2025-07-10")
        self.assertEqual(sdh["page_url"], "https://subtitles4free.net/The-Matrix-1999-s13181197-subtitles.htm")

        non_hi = by_id["1775434752"]
        self.assertEqual(non_hi["format"], "srt")
        self.assertFalse(non_hi["hi"])

        ass_hi = by_id["1693438720"]
        self.assertEqual(ass_hi["format"], "ass")
        self.assertTrue(ass_hi["hi"])

        sub_row = by_id["4563587"]
        self.assertEqual(sub_row["format"], "sub")
        self.assertFalse(sub_row["hi"])

        # TXT rows skipped
        self.assertNotIn("1000022784", by_id)

        next_url = self.mod.parse_next_page_url(html_bytes)
        self.assertEqual(
            next_url,
            "https://subtitles4free.net/search-subtitles-The-Matrix-1999-133093-eng-all-2.htm",
        )

    def test_parse_subtitle_rows_rejects_mismatched_canonical_language(self):
        html_bytes = (FIXTURES_DIR / "subtitles4free_movie_matrix_eng.html").read_bytes()
        # Requesting Kazakh on an English canonical page must return []
        self.assertEqual(self.mod.parse_subtitle_rows(html_bytes, expected_site_lang="kaz"), [])

        # Redirect to -all-all-1.htm must also return []
        all_redirect = b'<html><head><link rel="canonical" href="https://subtitles4free.net/search-subtitles-The-Matrix-1999-133093-all-all-1.htm"></head><body></body></html>'
        self.assertEqual(self.mod.parse_subtitle_rows(all_redirect, expected_site_lang="kaz"), [])

    def test_parse_detail_fixture_extracts_download_url(self):
        detail_html = (FIXTURES_DIR / "subtitles4free_detail_matrix.html").read_bytes()
        self.assertEqual(
            self.mod.parse_download_url(detail_html),
            "https://subtitles4free.net/download/13181197/",
        )
        with self.assertRaises(ValueError):
            self.mod.parse_download_url(b"<html><body>No download</body></html>")

    def test_parse_series_and_episode_fixtures(self):
        series_html = (FIXTURES_DIR / "subtitles4free_series_breaking_bad.html").read_bytes()
        episodes = self.mod.parse_series_episodes(series_html)
        self.assertIn((1, 1), episodes)
        self.assertEqual(episodes[(1, 1)]["imdb_num"], "959621")
        self.assertIn((2, 13), episodes)
        self.assertEqual(episodes[(2, 13)]["imdb_num"], "1232248")

        ep_html = (FIXTURES_DIR / "subtitles4free_episode_breaking_bad_s01e01_eng.html").read_bytes()
        rows = self.mod.parse_subtitle_rows(ep_html, expected_site_lang="eng")
        self.assertTrue(rows)
        by_id = {row["subtitle_id"]: row for row in rows}
        self.assertIn("4414598", by_id)
        self.assertEqual(by_id["4414598"]["release"], "Breaking.Bad.S01E01.720p.HDTV.x264-BiA")
        self.assertFalse(by_id["4414598"]["hi"])
        self.assertTrue(by_id["14132991"]["hi"])

    def test_parse_search_fixture_extracts_movies_and_series(self):
        search_html = (FIXTURES_DIR / "subtitles4free_search_matrix.html").read_bytes()
        results = self.mod.parse_search_results(search_html)
        self.assertTrue(results)
        first = results[0]
        self.assertEqual(first["imdb_num"], "133093")
        self.assertEqual(first["title"], "The Matrix")
        self.assertEqual(first["year"], 1999)
        self.assertEqual(first["kind"], "movie")
        series_hits = [r for r in results if r["kind"] == "episode"]
        self.assertTrue(series_hits)

    def test_season_zero_special_is_parsed_and_supported(self):
        special_html = b"""
        <ol class="eps">
          <li><a href="/search-subtitles-Show-Special-2020-777777-all-all-1.htm"><span class="code">S00E01</span>Special</a></li>
        </ol>
        """
        episodes = self.mod.parse_series_episodes(special_html)
        self.assertIn((0, 1), episodes)
        self.assertEqual(episodes[(0, 1)]["imdb_num"], "777777")


class Subtitles4FreeSearchAndDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.Subtitles4FreeProvider()
        self.movie_video = json.loads((FIXTURES_DIR / "subtitles4free_video_matrix_1999.json").read_text(encoding="utf-8"))
        self.episode_video = json.loads(
            (FIXTURES_DIR / "subtitles4free_video_breaking_bad_s01e01.json").read_text(encoding="utf-8")
        )
        self.movie_html = (FIXTURES_DIR / "subtitles4free_movie_matrix_eng.html").read_bytes()
        self.detail_html = (FIXTURES_DIR / "subtitles4free_detail_matrix.html").read_bytes()
        self.series_html = (FIXTURES_DIR / "subtitles4free_series_breaking_bad.html").read_bytes()
        self.ep_html = (FIXTURES_DIR / "subtitles4free_episode_breaking_bad_s01e01_eng.html").read_bytes()

    def test_search_movie_filters_hi_honestly_and_respects_forced_skip(self):
        page1_no_next = self.movie_html.replace(b'rel="next"', b"")
        with mock.patch.object(
            self.provider,
            "_http_get_with_meta",
            return_value=(page1_no_next, "https://subtitles4free.net/search-subtitles-The-Matrix-1999-133093-eng-all-1.htm", {}),
        ):
            normal = self.provider.search(self.movie_video, [{"alpha3": "eng", "hi": False, "forced": False}], {})
            hi_only = self.provider.search(self.movie_video, [{"alpha3": "eng", "hi": True, "forced": False}], {})
            forced_only = self.provider.search(self.movie_video, [{"alpha3": "eng", "hi": False, "forced": True}], {})

        self.assertTrue(normal)
        self.assertTrue(all(not item["hearing_impaired"] for item in normal))
        self.assertTrue(all(item["hearing_impaired_verifiable"] for item in normal))
        self.assertTrue(all(not item["language"]["hi"] and not item["language"]["forced"] for item in normal))

        self.assertTrue(hi_only)
        self.assertTrue(all(item["hearing_impaired"] for item in hi_only))
        self.assertTrue(all(item["language"]["hi"] and not item["language"]["forced"] for item in hi_only))
        self.assertEqual(hi_only[0]["provider_payload"]["subtitle_id"], "13181197")

        self.assertEqual(forced_only, [])

    def test_search_country_variants_map_to_exact_site_codes(self):
        reqs = self.mod._requested_languages([
            {"alpha3": "por", "country_alpha2": "BR"},
            {"alpha3": "spa", "country_alpha2": "MX"},
            {"alpha3": "zho", "country_alpha2": "TW"},
            {"alpha3": "ell"},
            {"alpha3": "heb"},
            {"alpha3": "srp"},
        ])
        self.assertEqual(
            [(r["alpha3"], r["country"], r["site_code"], r["alpha2"]) for r in reqs],
            [
                ("por", "BR", "bra", "pt"),
                ("spa", "MX", "ea", "es"),
                ("zho", "TW", "zt", "zh"),
                ("ell", None, "grc", "el"),
                ("heb", None, "isr", "he"),
                ("srp", None, "zaf", "sr"),
            ],
        )

    def test_search_episode_via_series_imdb_id_resolves_episode_and_preserves_season_episode(self):
        ep_no_next = self.ep_html.replace(b'rel="next"', b"")
        with mock.patch.object(
            self.provider,
            "_http_get_with_meta",
            side_effect=[
                (self.series_html, "https://subtitles4free.net/search-subtitles-Breaking-Bad-2008-903747-all-all-1.htm", {}),
                (ep_no_next, "https://subtitles4free.net/search-subtitles-Breaking-Bad-Pilot-Episode-2008-959621-eng-all-1.htm", {}),
            ],
        ) as http_get:
            results = self.provider.search(self.episode_video, [{"alpha3": "eng", "hi": False}], {})

        self.assertEqual(http_get.call_count, 2)
        self.assertIn("903747-all-all-1.htm", http_get.call_args_list[0].args[0])
        self.assertIn("959621-eng-all-1.htm", http_get.call_args_list[1].args[0])
        self.assertTrue(results)
        best = results[0]
        self.assertEqual(best["provider_payload"]["subtitle_id"], "4414598")
        self.assertEqual(best["provider_payload"]["season"], 1)
        self.assertEqual(best["provider_payload"]["episode"], 1)
        self.assertIn("series_imdb_id", best["matches"])
        self.assertIn("season", best["matches"])
        self.assertIn("episode", best["matches"])
        self.assertIn("release_group", best["matches"])

    def test_search_episode_with_raw_imdb_id_as_series_auto_resolves(self):
        ep_no_next = self.ep_html.replace(b'rel="next"', b"")
        video = {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1, "imdb_id": "tt0903747"}
        with mock.patch.object(
            self.provider,
            "_http_get_with_meta",
            side_effect=[
                (self.series_html, "https://subtitles4free.net/search-subtitles-Breaking-Bad-2008-903747-all-all-1.htm", {}),
                (ep_no_next, "https://subtitles4free.net/search-subtitles-Breaking-Bad-Pilot-Episode-2008-959621-eng-all-1.htm", {}),
            ],
        ):
            results = self.provider.search(video, [{"alpha3": "eng", "hi": False}], {})
        self.assertTrue(results)

    def test_search_movie_title_fallback_when_imdb_missing(self):
        search_html = (FIXTURES_DIR / "subtitles4free_search_matrix.html").read_bytes()
        page1_no_next = self.movie_html.replace(b'rel="next"', b"")
        video = {"kind": "movie", "title": "The Matrix", "year": 1999}
        with mock.patch.object(
            self.provider,
            "_http_get_with_meta",
            side_effect=[
                (search_html, "https://subtitles4free.net/search.htm?q=The+Matrix&l=all", {}),
                (page1_no_next, "https://subtitles4free.net/search-subtitles-The-Matrix-1999-133093-eng-all-1.htm", {}),
            ],
        ):
            results = self.provider.search(video, [{"alpha3": "eng", "hi": False}], {})
        self.assertTrue(results)
        self.assertNotIn("imdb_id", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_download_returns_raw_subtitle_content_with_detected_format_and_no_encoding(self):
        payload = {
            "page_url": "https://subtitles4free.net/The-Matrix-1999-s13181197-subtitles.htm",
            "filename": "subtitles4free.13181197.en.srt",
            "format": "srt",
        }
        with mock.patch.object(
            self.provider,
            "_http_get_with_meta",
            side_effect=[
                (self.detail_html, payload["page_url"], {}),
                (
                    ASS_BODY,
                    "https://subtitles4free.net/download/13181197/",
                    {"Content-Disposition": 'attachment; filename="The.Matrix.1999.en.13181197.ass"'},
                ),
            ],
        ):
            result = self.provider.download(payload, {"alpha3": "eng"}, {})

        self.assertEqual(base64.b64decode(result["content_b64"]), ASS_BODY)
        self.assertEqual(result["content_sha256"], hashlib.sha256(ASS_BODY).hexdigest())
        self.assertEqual(result["format"], "ass")
        self.assertEqual(result["content_type"], "text/x-ssa")
        self.assertFalse(result["empty"])
        self.assertNotIn("encoding", result)

    def test_extract_download_handles_zip_rar_episode_selection_and_rejects_bad_bodies(self):
        ep_zip = _zip_with({
            "Show.S01E01.720p.HDTV-BiA.srt": SRT_BODY,
            "Show.S01E02.720p.HDTV-BiA.srt": SRT_BODY,
        })
        zip_res = self.mod.extract_download(ep_zip, {"season": 1, "episode": 1, "release_group": "BiA"})
        self.assertEqual(zip_res["member"], "Show.S01E01.720p.HDTV-BiA.srt")
        self.assertEqual(zip_res["episode"], 1)
        self.assertEqual(base64.b64decode(zip_res["archive_b64"]), ep_zip)

        # Wrong episode in archive must raise
        with self.assertRaises(ValueError):
            self.mod.extract_download(ep_zip, {"season": 1, "episode": 9})

        # Sole unmarked subtitle in an episode archive is allowed, while an explicitly
        # conflicting sole episode subtitle is still rejected.
        unmarked_zip = _zip_with({"English.srt": SRT_BODY})
        unmarked_res = self.mod.extract_download(unmarked_zip, {"season": 1, "episode": 1})
        self.assertEqual(unmarked_res["member"], "English.srt")
        wrong_sole_zip = _zip_with({"Show.S01E02.srt": SRT_BODY})
        with self.assertRaises(ValueError):
            self.mod.extract_download(wrong_sole_zip, {"season": 1, "episode": 1})

        # RAR passthrough preserves episode hint
        rar_bytes = b"Rar!\x1a\x07\x01\x00payload"
        rar_res = self.mod.extract_download(rar_bytes, {"episode": 3})
        self.assertEqual(rar_res["episode"], 3)
        self.assertEqual(base64.b64decode(rar_res["archive_b64"]), rar_bytes)

        for bad in (
            b"",
            b"   \r\n\t  ",
            b"<!doctype html><html><body>Rate limited</body></html>",
            b"PK\x03\x04broken",
            _zip_with({"Show.S01E01.srt": b"<html><body>Error</body></html>"}),
        ):
            with self.assertRaises(ValueError):
                self.mod.extract_download(bad, {"season": 1, "episode": 1})


class Subtitles4FreeHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.Subtitles4FreeProvider()

    def test_url_allowlist_and_redirect_handler(self):
        for bad_url in (
            "",
            " https://subtitles4free.net/download/13181197/",
            "https://subtitles4free.net/download/13181197/ ",
            "file:///etc/passwd",
            "http://subtitles4free.net/download/13181197/",
            "https://evil.example/download/13181197/",
            "https://subtitles4free.net.evil.example/download/13181197/",
            r"https://evil.example\.subtitles4free.net/download/13181197/",
            "https://.subtitles4free.net/download/13181197/",
            "https://a..subtitles4free.net/download/13181197/",
            "https://subtitles4free.net./download/13181197/",
            "https://bad_host.subtitles4free.net/download/13181197/",
            "https://subtitles4free.net/download/1\r\nX-Injected: 1",
            "https://subtitles4free.net/download/1\x00/",
            "https://user:pass@subtitles4free.net/download/13181197/",
            "https://@subtitles4free.net/download/13181197/",
            "https://subtitles4free.net:8443/download/13181197/",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.provider._http_get(bad_url)

        handler = self.mod._Subtitles4FreeRedirectHandler()
        req = urllib.request.Request("https://subtitles4free.net/search-subtitles-x-0-133093-eng-all-1.htm")
        allowed = handler.redirect_request(
            req, None, 301, "Moved", {}, "/search-subtitles-The-Matrix-1999-133093-eng-all-1.htm"
        )
        self.assertIsNotNone(allowed)
        fp = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, fp, 302, "Found", {}, "https://evil.example/a.srt")
        self.assertTrue(fp.closed)
        fp2 = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, fp2, 302, "Found", {}, "file:///etc/passwd")
        self.assertTrue(fp2.closed)

    def test_transient_502_retries_once_and_response_size_is_bounded(self):
        opener = _FakeOpener(self.mod, [502, 200], body=b"ok")
        self.provider._opener = opener
        with mock.patch.object(self.mod.time, "sleep"):
            body = self.provider._http_get("https://subtitles4free.net/")
        self.assertEqual(body, b"ok")
        self.assertEqual(opener.calls, 2)

        oversized = _FakeOpener(self.mod, [200], body=b"x" * (self.mod.MAX_RESPONSE_BYTES + 1))
        self.provider._opener = oversized
        with self.assertRaises(ValueError):
            self.provider._http_get("https://subtitles4free.net/")

    def test_parsers_stay_linear_on_adversarial_inputs(self):
        adversarial_html = ('<table class="subs">' + ('<td class="rel"><a href="/a" ' * 4000)).encode("utf-8")
        start = time.perf_counter()
        self.assertEqual(self.mod.parse_subtitle_rows(adversarial_html), [])
        self.assertLess(time.perf_counter() - start, 0.2)

        adversarial_url = "/search-subtitles-" + ("-1" * 20000)
        start = time.perf_counter()
        self.assertIsNone(self.mod._parse_listing_path(adversarial_url))
        self.assertLess(time.perf_counter() - start, 0.05)

        start = time.perf_counter()
        self.assertEqual(self.mod._attrs("a" * 20000 + "!"), {})
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_manifest_is_valid(self):
        from sdk import cli

        manifest = cli.validate_manifest(ROOT, PROVIDER_DIR, set())
        self.assertEqual(manifest["provider_id"], "subtitles4free")
        self.assertEqual(manifest["supported_media"], ["movie", "episode"])
        self.assertIn("por-BR", manifest["languages"])
        self.assertIn("spa-MX", manifest["languages"])
        self.assertIn("zho-TW", manifest["languages"])

    def test_parses_hex_token_subtitle_and_download_urls(self):
        listing_html = (
            b'<!doctype html><html><head>'
            b'<link rel="canonical" href="https://subtitles4free.net/search-subtitles-The-Matrix-1999-133093-eng-dae489-1.htm">'
            b'</head><body><table class="subs"><tbody>'
            b'<tr><td class="rel"><a href="/The-Matrix-1999-s1775434752-d5c3a3-subtitles.htm">The.Matrix.1999.WEB-DL.TUBI</a></td>'
            b'<td class="sm">SRT</td><td class="sm">2023-03-02</td>'
            b'<td class="act"><a class="get" href="/The-Matrix-1999-s1775434752-d5c3a3-subtitles.htm">Download</a></td></tr>'
            b'</tbody></table></body></html>'
        )
        rows = self.mod.parse_subtitle_rows(listing_html, expected_site_lang="eng")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["subtitle_id"], "1775434752")
        self.assertEqual(
            rows[0]["page_url"],
            "https://subtitles4free.net/The-Matrix-1999-s1775434752-d5c3a3-subtitles.htm",
        )

        detail_html = (
            b'<html><body><p class="dlrow">'
            b'<a class="sbtn big" href="/download/1775434752-d5c3a3/" rel="nofollow">Download</a>'
            b'</p></body></html>'
        )
        self.assertEqual(
            self.mod.parse_download_url(detail_html),
            "https://subtitles4free.net/download/1775434752-d5c3a3/",
        )


if __name__ == "__main__":
    unittest.main()
