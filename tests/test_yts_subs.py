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
PROVIDER_DIR = ROOT / "providers" / "yts_subs"
FIXTURES_DIR = ROOT / "tests" / "fixtures"

SRT_BODY = b"1\n00:00:01,000 --> 00:00:02,000\nYTS-Subs test subtitle.\n"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("yts_subs_provider", PROVIDER_DIR / "provider.py")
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


class _FakeResponse:
    def __init__(self, body=b"ok"):
        self._body = body

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeOpener:
    def __init__(self, module, statuses, body=b"ok"):
        self.module = module
        self.statuses = list(statuses)
        self.body = body
        self.calls = 0

    def open(self, request, timeout=None):
        del timeout
        self.calls += 1
        status = self.statuses.pop(0)
        if status != 200:
            raise self.module.urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(b""))
        return _FakeResponse(self.body)


class YtsSubsParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_movie_fixture_extracts_rows_ratings_and_multiline_releases(self):
        html_bytes = (FIXTURES_DIR / "yts_subs_movie_matrix.html").read_bytes()
        rows = self.mod.parse_movie_page(html_bytes)

        self.assertGreaterEqual(len(rows), 6)
        by_id = {row["subtitle_id"]: row for row in rows}
        self.assertIn("248341", by_id)
        english = by_id["248341"]
        self.assertEqual(english["language"], "eng")
        self.assertEqual(english["alpha2"], "en")
        self.assertIsNone(english["country"])
        self.assertEqual(english["rating"], 4)
        self.assertEqual(english["uploader"], "sub")
        self.assertEqual(
            english["page_url"],
            "https://yts-subs.com/subtitles/the-matrix-1999-english-yify-119099",
        )

        # Negative rating row parsed from rating-cell
        chinese = by_id["248334"]
        self.assertEqual(chinese["language"], "zho")
        self.assertEqual(chinese["rating"], -1)

        # Multi-line <br /> release preserves each line
        multiline = by_id["283556"]
        self.assertIn("\n", multiline["release"])
        self.assertIn("AMIABLE", multiline["release"])
        self.assertIn("RARBG", multiline["release"])
        self.assertEqual(multiline["rating"], 30)

        # Brazilian Portuguese maps to por + BR
        br_rows = [row for row in rows if row["language"] == "por" and row["country"] == "BR"]
        self.assertTrue(br_rows)

    def test_parse_movie_page_normalizes_spellings_and_skips_unknown_languages(self):
        sample = b"""
        <table><tbody>
          <tr data-id="1"><td class="rating-cell"><span>5</span></td><td class="flag-cell"><span class="sub-lang">Brazillian Portuguese</span></td><td><a href="/subtitles/m-br-1">subtitle M.1080p</a></td><td class="uploader-cell">u1</td></tr>
          <tr data-id="2"><td class="rating-cell"><span>3</span></td><td class="flag-cell"><span class="sub-lang">Spanish (Latin America)</span></td><td><a href="/subtitles/m-mx-2">subtitle M.1080p</a></td><td class="uploader-cell">u2</td></tr>
          <tr data-id="3"><td class="rating-cell"><span>4</span></td><td class="flag-cell"><span class="sub-lang">Big 5 code</span></td><td><a href="/subtitles/m-tw-3">subtitle M.1080p</a></td><td class="uploader-cell">u3</td></tr>
          <tr data-id="4"><td class="rating-cell"><span>2</span></td><td class="flag-cell"><span class="sub-lang">farsi_persian</span></td><td><a href="/subtitles/m-fa-4">subtitle M.1080p</a></td><td class="uploader-cell">u4</td></tr>
          <tr data-id="5"><td class="rating-cell"><span>1</span></td><td class="flag-cell"><span class="sub-lang">Chinese Bilingual</span></td><td><a href="/subtitles/m-bi-5">subtitle M.1080p</a></td><td class="uploader-cell">u5</td></tr>
          <tr data-id="6"><td class="rating-cell"><span>1</span></td><td class="flag-cell"><span class="sub-lang">Klingon</span></td><td><a href="/subtitles/m-kl-6">subtitle M.1080p</a></td><td class="uploader-cell">u6</td></tr>
        </tbody></table>
        """
        rows = self.mod.parse_movie_page(sample)
        self.assertEqual(
            [(r["subtitle_id"], r["language"], r["alpha2"], r["country"]) for r in rows],
            [
                ("1", "por", "pt", "BR"),
                ("2", "spa", "es", "MX"),
                ("3", "zho", "zh", "TW"),
                ("4", "fas", "fa", None),
            ],
        )

    def test_parse_movie_page_empty_and_missing_fields(self):
        self.assertEqual(self.mod.parse_movie_page(b""), [])
        self.assertEqual(self.mod.parse_movie_page(b"<html><body>No subtitles</body></html>"), [])

    def test_parse_detail_fixture_decodes_base64_data_link(self):
        detail_html = (FIXTURES_DIR / "yts_subs_detail_matrix.html").read_bytes()
        url = self.mod.parse_download_url(detail_html)
        self.assertEqual(
            url,
            "https://subtitles.yts-subs.com/subtitles/the-matrix-1999-english-yify-119099.zip",
        )

    def test_parse_download_url_falls_back_to_href_and_rejects_bad_links(self):
        href_html = b'<a class="btn-icon download-subtitle" href="/subtitle/test.zip">DOWNLOAD</a>'
        self.assertEqual(self.mod.parse_download_url(href_html), "https://yts-subs.com/subtitle/test.zip")

        with self.assertRaises(ValueError):
            self.mod.parse_download_url(b"<html><body>No link</body></html>")
        with self.assertRaises(ValueError):
            self.mod.parse_download_url(b'<a id="btn-download-subtitle" data-link="!!!not-base64!!!"></a>')
        bad_host = base64.b64encode(b"https://evil.example/sub.zip").decode("ascii")
        with self.assertRaises(ValueError):
            self.mod.parse_download_url(f'<a id="btn-download-subtitle" data-link="{bad_host}"></a>'.encode("utf-8"))

    def test_parse_search_fixture_extracts_imdb_title_and_year(self):
        search_html = (FIXTURES_DIR / "yts_subs_search_matrix.html").read_bytes()
        entries = self.mod.parse_search_results(search_html)
        self.assertTrue(entries)
        self.assertEqual(entries[0]["imdb_id"], "tt10838180")
        self.assertEqual(entries[0]["title"], "The Matrix Resurrections")
        self.assertEqual(entries[0]["year"], 2021)


class YtsSubsSearchAndDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.YtsSubsProvider()
        self.video = json.loads((FIXTURES_DIR / "yts_subs_video_matrix_1999.json").read_text(encoding="utf-8"))
        self.movie_html = (FIXTURES_DIR / "yts_subs_movie_matrix.html").read_bytes()
        self.detail_html = (FIXTURES_DIR / "yts_subs_detail_matrix.html").read_bytes()

    def test_search_movie_by_imdb_returns_worker_contract_candidates(self):
        with mock.patch.object(self.provider, "_http_get", return_value=self.movie_html) as http_get:
            results = self.provider.search(
                self.video,
                [{"alpha3": "eng", "hi": False, "forced": False}],
                {},
            )

        http_get.assert_called_once_with(
            "https://yts-subs.com/movie-imdb/tt0133093",
            referer="https://yts-subs.com/",
        )
        self.assertTrue(results)
        candidate = results[0]
        self.assertEqual(candidate["provider"], "yts_subs")
        self.assertEqual(candidate["language"], {"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False})
        self.assertIn("imdb_id", candidate["matches"])
        self.assertFalse(candidate["hash_verifiable"])
        self.assertFalse(candidate["hearing_impaired_verifiable"])
        self.assertFalse(candidate["hearing_impaired"])
        self.assertEqual(candidate["score_out_of"], 100)
        self.assertEqual(candidate["provider_payload"]["provider"], "yts_subs")

    def test_search_skips_episodes_forced_and_hi_only_requests(self):
        with mock.patch.object(self.provider, "_http_get") as http_get:
            self.assertEqual(
                self.provider.search({"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1}, [{"alpha3": "eng"}], {}),
                [],
            )
            self.assertEqual(
                self.provider.search(self.video, [{"alpha3": "eng", "forced": True, "hi": False}], {}),
                [],
            )
            self.assertEqual(
                self.provider.search(self.video, [{"alpha3": "eng", "forced": False, "hi": True}], {}),
                [],
            )
            http_get.assert_not_called()

    def test_search_brazilian_portuguese_country_variant(self):
        with mock.patch.object(self.provider, "_http_get", return_value=self.movie_html):
            results = self.provider.search(
                self.video,
                [{"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False}],
                {},
            )
        self.assertTrue(results)
        self.assertEqual(results[0]["language"]["alpha3"], "por")
        self.assertEqual(results[0]["language"]["alpha2"], "pt")
        self.assertEqual(results[0]["language"]["country_alpha2"], "BR")
        self.assertEqual(results[0]["provider_payload"]["country_alpha2"], "BR")

    def test_search_title_fallback_does_not_award_imdb_id_match(self):
        search_html = (FIXTURES_DIR / "yts_subs_search_matrix.html").read_bytes()
        video = {"kind": "movie", "title": "The Matrix Resurrections", "year": 2021}
        with mock.patch.object(self.provider, "_http_get", side_effect=[search_html, self.movie_html]) as http_get:
            results = self.provider.search(video, [{"alpha3": "eng"}], {})

        self.assertEqual(http_get.call_count, 2)
        self.assertEqual(http_get.call_args_list[0].args[0], "https://yts-subs.com/search/The%20Matrix%20Resurrections")
        self.assertEqual(http_get.call_args_list[1].args[0], "https://yts-subs.com/movie-imdb/tt10838180")
        self.assertTrue(results)
        self.assertNotIn("imdb_id", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_search_returns_empty_on_404(self):
        err = urllib.error.HTTPError("https://yts-subs.com/movie-imdb/tt99999999", 404, "Not Found", {}, io.BytesIO(b""))
        with mock.patch.object(self.provider, "_http_get", side_effect=err):
            self.assertEqual(self.provider.search(self.video, [{"alpha3": "eng"}], {}), [])

    def test_release_group_matches_token_boundaries_only(self):
        matches_wrong = self.mod.derive_matches(
            {"title": "The Matrix", "release_group": "CM"},
            {"release": "The.Matrix.1999.1080p.BluRay-CMRG"},
        )
        self.assertNotIn("release_group", matches_wrong)
        matches_right = self.mod.derive_matches(
            {"title": "The Matrix", "release_group": "CM"},
            {"release": "The.Matrix.1999.1080p.BluRay-CM"},
        )
        self.assertIn("release_group", matches_right)

    def test_download_returns_raw_zip_archive_with_selected_member(self):
        zip_bytes = _zip_with({
            "The.Matrix.1999.forced.srt": SRT_BODY,
            "The.Matrix.1999.720p.BluRay.srt": SRT_BODY,
            "The.Matrix.1999.1080p.BluRay-YTS.srt": SRT_BODY,
        })
        payload = {
            "page_url": "https://yts-subs.com/subtitles/the-matrix-1999-english-yify-119099",
            "filename": "yts_subs.248341.en.zip",
            "release": "The.Matrix.1999.1080p.BluRay-YTS",
            "resolution": "1080p",
            "source": "BluRay",
            "release_group": "YTS",
        }
        with mock.patch.object(self.provider, "_http_get", side_effect=[self.detail_html, zip_bytes]) as http_get:
            result = self.provider.download(payload, {"alpha3": "eng"}, {})

        self.assertEqual(
            http_get.call_args_list[1].args[0],
            "https://subtitles.yts-subs.com/subtitles/the-matrix-1999-english-yify-119099.zip",
        )
        self.assertEqual(result["member"], "The.Matrix.1999.1080p.BluRay-YTS.srt")
        self.assertEqual(base64.b64decode(result["archive_b64"]), zip_bytes)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_bytes).hexdigest())
        self.assertNotIn("encoding", result)

    def test_extract_download_handles_rar_raw_srt_and_rejects_bad_bodies(self):
        rar_bytes = b"Rar!\x1a\x07\x00" + b"payload"
        rar_result = self.mod.extract_download(rar_bytes, {"filename": "test.rar"})
        self.assertEqual(base64.b64decode(rar_result["archive_b64"]), rar_bytes)
        self.assertNotIn("member", rar_result)

        raw_result = self.mod.extract_download(SRT_BODY, {"filename": "movie.srt"})
        self.assertEqual(base64.b64decode(raw_result["content_b64"]), SRT_BODY)
        self.assertEqual(raw_result["format"], "srt")
        self.assertEqual(raw_result["content_type"], "application/x-subrip")
        self.assertNotIn("encoding", raw_result)

        for bad in (
            b"",
            b"   \r\n\t  ",
            b"<!DOCTYPE html><html><body>Error</body></html>",
            b"PK\x03\x04corrupt-zip",
            _zip_with({"readme.txt": b"no subs"}),
            _zip_with({"movie.forced.srt": SRT_BODY}),
            _zip_with({"movie.srt": b"<html><body>Not found</body></html>"}),
            _zip_with({"movie.srt": b"   "}),
        ):
            with self.assertRaises(ValueError):
                self.mod.extract_download(bad, {"filename": "test.zip"})


class YtsSubsHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.YtsSubsProvider()

    def test_url_allowlist_and_redirect_handler(self):
        for bad_url in (
            "",
            " https://yts-subs.com/movie-imdb/tt0133093",
            "https://yts-subs.com/movie-imdb/tt0133093 ",
            "file:///etc/passwd",
            "http://yts-subs.com/movie-imdb/tt0133093",
            "https://evil.example/sub.zip",
            "https://yts-subs.com.evil.example/sub.zip",
            r"https://evil.example\.yts-subs.com/sub.zip",
            "https://.yts-subs.com/sub.zip",
            "https://a..yts-subs.com/sub.zip",
            "https://yts-subs.com./sub.zip",
            "https://bad_host.yts-subs.com/sub.zip",
            "https://yts-subs.com/sub\r\nX-Injected: 1",
            "https://yts-subs.com/sub\x00.zip",
            "https://user:pass@yts-subs.com/sub.zip",
            "https://@yts-subs.com/sub.zip",
            "https://yts-subs.com:8443/sub.zip",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.provider._http_get(bad_url)

        handler = self.mod._YtsSubsRedirectHandler()
        req = urllib.request.Request("https://yts-subs.com/movie-imdb/tt0133093")
        allowed = handler.redirect_request(
            req, None, 302, "Found", {}, "https://subtitles.yts-subs.com/subtitles/a.zip"
        )
        self.assertIsNotNone(allowed)
        fp = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, fp, 302, "Found", {}, "https://evil.example/a.zip")
        self.assertTrue(fp.closed)
        fp2 = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, fp2, 302, "Found", {}, "file:///etc/passwd")
        self.assertTrue(fp2.closed)

    def test_transient_503_retries_once_and_response_size_is_bounded(self):
        opener = _FakeOpener(self.mod, [503, 200], body=b"ok")
        self.provider._opener = opener
        with mock.patch.object(self.mod.time, "sleep"):
            body = self.provider._http_get("https://yts-subs.com/movie-imdb/tt0133093")
        self.assertEqual(body, b"ok")
        self.assertEqual(opener.calls, 2)

        oversized = _FakeOpener(self.mod, [200], body=b"x" * (self.mod.MAX_RESPONSE_BYTES + 1))
        self.provider._opener = oversized
        with self.assertRaises(ValueError):
            self.provider._http_get("https://yts-subs.com/movie-imdb/tt0133093")

    def test_parsers_stay_linear_on_adversarial_html(self):
        adversarial = ("<tr " + ("data-x='1' " * 3000) + "<a href='/subtitles/x' " * 3000).encode("utf-8")
        start = time.perf_counter()
        self.assertEqual(self.mod.parse_movie_page(adversarial), [])
        self.assertLess(time.perf_counter() - start, 0.2)

        start = time.perf_counter()
        self.assertEqual(self.mod._attrs("a" * 20000 + "!"), {})
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_manifest_is_valid(self):
        from sdk import cli

        manifest = cli.validate_manifest(ROOT, PROVIDER_DIR, set())
        self.assertEqual(manifest["provider_id"], "yts_subs")
        self.assertEqual(manifest["supported_media"], ["movie"])
        self.assertIn("por-BR", manifest["languages"])
        self.assertIn("spa-MX", manifest["languages"])
        self.assertIn("zho-TW", manifest["languages"])


if __name__ == "__main__":
    unittest.main()
