import base64
import hashlib
import importlib.util
import io
import json
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "isubtitles"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


BRAZIL_HTML = b"""
<html>
  <body>
    <table>
      <tr>
        <td data-title="Download"><a href="/download/chernobyl/brazillian-portuguese/2001">Download</a></td>
        <td data-title="Language"><a href="/chernobyl/brazillian-portuguese/2001">Brazillian Portuguese</a></td>
        <td class="movie-release" data-title="Release / Movie">
          <a href="/chernobyl/brazillian-portuguese/2001">Chernobyl.S01E01.WEBRip.x264-ION10</a>
        </td>
        <td class="text-nowrap" data-title="Created">6 years ago</td>
        <td data-title="File">1</td>
        <td class="text-nowrap" data-title="Size">15.0KB</td>
        <td class="movie-release" data-title="Comment"></td>
      </tr>
    </table>
  </body>
</html>
"""


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "isubtitles_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_HTML = (FIXTURE_DIR / "isubtitles_search_chernobyl.html").read_bytes()
ENGLISH_HTML = (FIXTURE_DIR / "isubtitles_chernobyl_english.html").read_bytes()


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


class ISubtitlesParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_extracts_title_page(self):
        rows = self.mod.parse_search_results(SEARCH_HTML)
        self.assertEqual(rows[1]["title"], "Chernobyl - (2019)")
        self.assertEqual(rows[1]["slug"], "chernobyl")
        self.assertEqual(rows[1]["url"], "https://isubtitles.org/chernobyl-subtitles")

    def test_parse_subtitle_rows_extracts_download_rows(self):
        rows = self.mod.parse_subtitle_rows(ENGLISH_HTML)
        self.assertEqual(rows[0]["subtitle_id"], "1415636")
        self.assertEqual(rows[0]["language"], "eng")
        self.assertEqual(rows[0]["file_count"], 1)
        self.assertEqual(rows[0]["size"], "15.7KB")
        self.assertIn("s01e01", rows[0]["release_info"].lower())

    def test_parse_subtitle_rows_maps_brazillian_portuguese_slug(self):
        body = b"""
          <tr>
            <td data-title="Release / Movie"><a>Movie.2024.WEBRip</a></td>
            <td data-title="File">1</td>
            <td data-title="Size">20KB</td>
            <td data-title="Created">today</td>
            <td data-title="Comment"></td>
            <td><a href="/download/movie/brazillian-portuguese/123">download</a></td>
          </tr>
        """

        rows = self.mod.parse_subtitle_rows(body)

        self.assertEqual(rows[0]["language"], "por")

    def test_parse_subtitle_rows_maps_big5_chinese_slug(self):
        body = b"""
          <tr>
            <td data-title="Release / Movie"><a>Movie.2024.WEBRip</a></td>
            <td data-title="File">1</td>
            <td data-title="Size">20KB</td>
            <td data-title="Created">today</td>
            <td data-title="Comment"></td>
            <td><a href="/download/movie/big-5-code/124">download</a></td>
          </tr>
        """

        rows = self.mod.parse_subtitle_rows(body)

        self.assertEqual(rows[0]["language"], "zho")

    def test_parse_subtitle_rows_maps_browse_language_slugs(self):
        cases = {
            "albanian": "sqi",
            "azerbaijani": "aze",
            "belarusian": "bel",
            "bosnian": "bos",
            "burmese": "mya",
            "cambodian-khmer": "khm",
            "catalan": "cat",
            "estonian": "est",
            "georgian": "kat",
            "icelandic": "isl",
            "japanese": "jpn",
            "kannada": "kan",
            "kurdish": "kur",
            "latvian": "lav",
            "lithuanian": "lit",
            "macedonian": "mkd",
            "malayalam": "mal",
            "pashto": "pus",
            "serbian": "srp",
            "slovak": "slk",
            "slovenian": "slv",
            "tagalog": "fil",
            "telugu": "tel",
            "urdu": "urd",
            "ukranian": "ukr",
        }
        for language_slug, alpha3 in cases.items():
            with self.subTest(language_slug=language_slug):
                body = f"""
                  <tr>
                    <td data-title="Release / Movie"><a>Movie.2024.WEBRip</a></td>
                    <td data-title="File">1</td>
                    <td data-title="Size">20KB</td>
                    <td data-title="Created">today</td>
                    <td data-title="Comment"></td>
                    <td><a href="/download/movie/{language_slug}/124">download</a></td>
                  </tr>
                """.encode("utf-8")

                rows = self.mod.parse_subtitle_rows(body)

                self.assertEqual(rows[0]["language"], alpha3)

    def test_derive_matches_accepts_1x_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            "Chernobyl [1x01] WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_separated_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            "Chernobyl S01.E01 WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_combined_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            "Chernobyl S01E01E02 WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_season_word_e_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            "Chernobyl Season 1 E01 WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_dash_multi_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 2},
            "Chernobyl S01E01-02 WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_slash_multi_episode_tags(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 2},
            "Chernobyl S01E01/02 WEBRip",
        )

        self.assertIn("episode", matches)

    def test_derive_matches_accepts_season_word_packs(self):
        matches = self.mod.derive_matches(
            {"kind": "episode", "series": "Succession", "season": 1, "episode": 1},
            "Succession Season 1 Complete 720p WEB",
        )

        self.assertIn("season", matches)

    def test_movie_row_rejects_mismatched_candidate_year(self):
        self.assertFalse(
            self.mod._row_matches_video(
                {"kind": "movie", "title": "Suspiria", "year": 2018},
                {"release_info": "Suspiria.1977.1080p", "comment": "", "file_count": 1},
                {"title": "Suspiria - (1977)", "year": 1977},
            )
        )

    def test_episode_row_rejects_explicit_mismatched_episode_pack(self):
        self.assertFalse(
            self.mod._row_matches_video(
                {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
                {"release_info": "Chernobyl S01E02 WEBRip", "comment": "", "file_count": 2},
                {"title": "Chernobyl - (2019)", "year": 2019},
            )
        )

    def test_episode_row_rejects_season_word_mismatched_episode(self):
        self.assertFalse(
            self.mod._row_matches_video(
                {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
                {"release_info": "Chernobyl Season 1 E02 WEBRip", "comment": "", "file_count": 2},
                {"title": "Chernobyl - (2019)", "year": 2019},
            )
        )

    def test_hearing_impaired_detection_uses_whole_word_tags(self):
        self.assertFalse(
            self.mod._looks_hearing_impaired(
                {"release_info": "Pathaan Hindi WEBRip", "comment": "high quality"}
            )
        )
        self.assertTrue(
            self.mod._looks_hearing_impaired(
                {"release_info": "Chernobyl HI WEBRip", "comment": ""}
            )
        )

    def test_rank_title_pages_ignores_non_numeric_year(self):
        pages = [{"title": "Chernobyl - (2019)", "year": 2019}]
        ranked = self.mod._rank_title_pages(
            {"kind": "movie", "title": "Chernobyl", "year": "N/A"},
            pages,
        )

        self.assertEqual(ranked, pages)


class ISubtitlesProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_fetches_language_page_and_returns_requested_episode(self):
        provider = self.mod.ISubtitlesProvider()
        responses = {
            "https://isubtitles.org/search?kwd=Chernobyl+S01E01": SEARCH_HTML,
            "https://isubtitles.org/chernobyl/english": ENGLISH_HTML,
        }
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout
            called.append((url, referer))
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual([item[0] for item in called], list(responses))
        self.assertEqual(results[0]["provider"], "isubtitles")
        self.assertEqual(results[0]["language"]["alpha3"], "eng")
        self.assertIn("episode", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["subtitle_id"], "1415636")

    def test_download_returns_raw_zip_with_selected_member(self):
        provider = self.mod.ISubtitlesProvider()
        body = _zip_body(
            {
                "Chernobyl.S01E01.WEBRip.x264-ION10.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEpisode one\n",
                "Chernobyl.S01E02.WEBRip.x264-ION10.srt": b"1\nEpisode two\n",
            }
        )
        provider._http_get = lambda url, timeout=15, referer=None: body

        result = provider.download(
            {
                "provider": "isubtitles",
                "schema": 1,
                "subtitle_id": "1415636",
                "url": "https://isubtitles.org/download/chernobyl/english/1415636",
                "page_url": "https://isubtitles.org/chernobyl/english/1415636",
                "filename": "chernobyl.s01e01.720p.webrip.x264-tbs.srt",
                "season": 1,
                "episode": 1,
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        # Archive mode: the worker still picks the member but hands the raw zip bytes
        # back to the host, which extracts the member and detects the encoding.
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["member"], "Chernobyl.S01E01.WEBRip.x264-ION10.srt")
        self.assertNotIn("content_b64", result)
        self.assertNotIn("episode", result)
        self.assertNotIn("encoding", result)

    def test_download_selects_1x_episode_file_from_zip(self):
        body = _zip_body(
            {
                "Chernobyl.S01E02.WEBRip.x264-ION10.srt": b"1\nEpisode two\n",
                "Chernobyl.1x01.WEBRip.x264-ION10.srt": b"1\nEpisode one\n",
            }
        )

        result = self.mod.extract_download(body, {"season": 1, "episode": 1})

        self.assertEqual(result["member"], "Chernobyl.1x01.WEBRip.x264-ION10.srt")
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)

    def test_download_rejects_single_file_archive_with_wrong_episode(self):
        body = _zip_body(
            {
                "Chernobyl.S01E02.WEBRip.x264-ION10.srt": b"1\nEpisode two\n",
            }
        )

        with self.assertRaises(ValueError):
            self.mod.extract_download(body, {"season": 1, "episode": 1})

    def test_download_avoids_cross_season_episode_fallback(self):
        body = _zip_body(
            {
                "Chernobyl.S02.E01.WEBRip.x264-ION10.srt": b"1\nSeason two\n",
                "Chernobyl.S01.E01.WEBRip.x264-ION10.srt": b"1\nSeason one\n",
            }
        )

        result = self.mod.extract_download(body, {"season": 1, "episode": 1})

        self.assertEqual(result["member"], "Chernobyl.S01.E01.WEBRip.x264-ION10.srt")

    def test_download_selects_numeric_episode_file_from_season_pack(self):
        body = _zip_body(
            {
                "01.srt": b"1\nEpisode one\n",
                "02.srt": b"1\nEpisode two\n",
            }
        )

        result = self.mod.extract_download(body, {"season": 1, "episode": 1})

        self.assertEqual(result["member"], "01.srt")

    def test_download_scores_season_folder_paths(self):
        body = _zip_body(
            {
                "Season 2/01.srt": b"1\nSeason two\n",
                "Season 1/01.srt": b"1\nSeason one\n",
            }
        )

        result = self.mod.extract_download(body, {"season": 1, "episode": 1})

        self.assertEqual(result["member"], "Season 1/01.srt")

    def test_download_rejects_html_body_when_not_zip_or_subtitle(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(
                b"<html><title>challenge</title></html>",
                {"filename": "isubtitles.bad.zip"},
            )

    def test_download_rejects_empty_body(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"", {"filename": "isubtitles.bad.zip"})

    def test_download_returns_direct_subtitle_body_as_content(self):
        body = b"1\n00:00:01,000 --> 00:00:02,000\nDirect subtitle\n"

        result = self.mod.extract_download(body, {"filename": "isubtitles.direct.srt"})

        # Genuine non-archive subtitle bodies stay in content mode, with no worker encoding.
        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertNotIn("archive_b64", result)
        self.assertNotIn("encoding", result)

    def test_search_fetches_brazillian_portuguese_page_for_br_request(self):
        provider = self.mod.ISubtitlesProvider()
        responses = {
            "https://isubtitles.org/search?kwd=Chernobyl+S01E01": SEARCH_HTML,
            "https://isubtitles.org/chernobyl/brazillian-portuguese": BRAZIL_HTML,
        }
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            called.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            [{"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"}],
            {"request_delay_ms": 0},
        )

        # S1: the BR request must hit the brazillian-portuguese listing, never the
        # generic portuguese page.
        self.assertIn("https://isubtitles.org/chernobyl/brazillian-portuguese", called)
        self.assertNotIn("https://isubtitles.org/chernobyl/portuguese", called)
        # S2: Brazilian rows carry alpha3 por + alpha2 pt + country_alpha2 BR.
        self.assertEqual(
            results[0]["language"],
            {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False},
        )
        self.assertEqual(results[0]["provider_payload"]["country_alpha2"], "BR")
        self.assertTrue(results[0]["id"].endswith("-BR"))

    def test_search_accepts_por_br_alpha3_shorthand(self):
        provider = self.mod.ISubtitlesProvider()
        responses = {
            "https://isubtitles.org/search?kwd=Chernobyl+S01E01": SEARCH_HTML,
            "https://isubtitles.org/chernobyl/brazillian-portuguese": BRAZIL_HTML,
        }

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            [{"alpha3": "por-BR"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(results[0]["language"]["country_alpha2"], "BR")

    def test_result_shape_omits_country_for_generic_portuguese(self):
        provider = self.mod.ISubtitlesProvider()
        row = {
            "subtitle_id": "3001",
            "slug": "chernobyl",
            "language": "por",
            "language_slug": "portuguese",
            "release_info": "Chernobyl.S01E01.WEBRip.x264-ION10",
            "download_url": "https://isubtitles.org/download/chernobyl/portuguese/3001",
            "page_url": "https://isubtitles.org/chernobyl/portuguese/3001",
            "file_count": 1,
            "size": "15KB",
            "updated": "today",
            "comment": "",
        }
        result = provider._result(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            {"title": "Chernobyl - (2019)", "year": 2019, "slug": "chernobyl"},
            row,
            None,
        )

        self.assertNotIn("country_alpha2", result["language"])
        self.assertNotIn("country_alpha2", result["provider_payload"])
        self.assertFalse(result["id"].endswith("-BR"))


class ISubtitlesManifestTests(unittest.TestCase):
    def test_manifest_languages_include_pt_br(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        # S3: the manifest must advertise Brazilian Portuguese so Bazarr+ routes
        # pt-BR requests to this provider.
        self.assertIn("pt-BR", manifest["languages"])

    def test_select_subtitle_file_filters_hidden_forced_and_prefers_matching_hi(self):
        mod = _load_provider_module()
        names = [
            "__MACOSX/._Movie.2024.srt",
            "sub\\._Movie.2024.srt",
            "Movie.2024.forced.srt",
            "Movie.2024.CHI.srt",
            "Movie.2024.HI.srt",
            "Movie.2024.srt",
        ]
        self.assertEqual(mod.select_subtitle_file(names, {"language": "eng"}), "Movie.2024.srt")
        self.assertEqual(mod.select_subtitle_file(names, {"language": "eng", "hi": True}), "Movie.2024.CHI.srt")
        self.assertEqual(
            mod.select_subtitle_file(
                ["Show.S01E01.CHI.srt", "Show.S01E01.srt", "Show.S01E02.srt"],
                {"season": 1, "episode": 1, "language": "eng"},
            ),
            "Show.S01E01.srt",
        )
        with self.assertRaises(ValueError):
            mod.select_subtitle_file(["__MACOSX/._a.srt", "Movie.forced.srt"], {"language": "eng"})

    def test_http_get_bounds_response_size(self):
        mod = _load_provider_module()
        provider = mod.ISubtitlesProvider()

        class _BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"x" * (size if size and size > 0 else 64)

        class _Opener:
            def open(self, req, timeout=None):
                del req, timeout
                return _BigResp()

        orig_max = mod.MAX_RESPONSE_BYTES
        try:
            mod.MAX_RESPONSE_BYTES = 16
            provider._opener = _Opener()
            with self.assertRaisesRegex(ValueError, "exceeds"):
                provider._http_get("https://isubtitles.org/search?kwd=test")
        finally:
            mod.MAX_RESPONSE_BYTES = orig_max

    def test_parse_subtitle_rows_is_linear_on_adversarial_unclosed_tr(self):
        mod = _load_provider_module()
        import time as _time

        start = _time.perf_counter()
        self.assertEqual(mod.parse_subtitle_rows(b"<tr " * 20000), [])
        self.assertEqual(mod.parse_subtitle_rows(b"<tr><td>x</td>" * 20000), [])
        self.assertLess(_time.perf_counter() - start, 0.2)


if __name__ == "__main__":
    unittest.main()
