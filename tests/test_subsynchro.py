import base64
import hashlib
import importlib.util
import io
import json
import unittest
import urllib.error
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subsynchro"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "subsynchro_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zip_files(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


FILM_HTML = (FIXTURE_DIR / "subsynchro_film_the_plastic_detox.html").read_bytes()
RELEASE_HTML = (FIXTURE_DIR / "subsynchro_release_the_plastic_detox.html").read_bytes()
SEARCH_HTML = (FIXTURE_DIR / "subsynchro_search_dune.html").read_bytes()
VIDEO = json.loads((FIXTURE_DIR / "subsynchro_video_the_plastic_detox.json").read_text(encoding="utf-8"))
LEGACY_JSON = json.dumps(
    {
        "status": 200,
        "data": [
            {
                "titre": "The Plastic Detox",
                "titre_original": "The Plastic Detox",
                "release": "The.Plastic.Detox.2026.1080p.WEB.H264-EDITH",
                "filename": "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt",
                "telechargement": "https://www.subsynchro.com/download.php?id=986",
                "fichier": "zip",
            }
        ],
    }
).encode("utf-8")


class SubsynchroParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_film_releases_extracts_release_page(self):
        rows = self.mod.parse_film_releases(FILM_HTML)

        self.assertEqual(rows[0]["release_id"], "163562")
        self.assertEqual(rows[0]["movie_title"], "The Plastic Detox")
        self.assertEqual(rows[0]["movie_year"], 2025)
        self.assertEqual(rows[0]["release_info"], "The.Plastic.Detox.2026.1080p.WEB.H264-EDITH")
        self.assertEqual(rows[0]["release_group"], "EDITH")
        self.assertEqual(rows[0]["file_count"], 1)
        self.assertEqual(
            rows[0]["release_url"],
            "https://www.subsynchro.com/2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html",
        )

    def test_parse_film_releases_handles_malformed_group_anchor(self):
        body = b"""
        <h1><strong>The Plastic Detox</strong> <a href="2025.html"><span>, realise en </span> 2025</a></h1>
        <table>
          <tr id="release_163562" class="ligne fichier_1" data-format="web_1080p">
            <td class="col2"><a href="toutes-les-releases-du-groupe-EDITH.html" title="Les releases du groupe EDITH">EDITH</<a></li>
            <td class="col3"><a href="2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html" title="The.Plastic.Detox.2026.1080p.WEB.H264-EDITH">The.Plastic.Detox.2026.1080p.WEB.H264-</a><a href="toutes-les-releases-du-groupe-EDITH.html" title="EDITH"><strong class="group_name">EDITH</strong></a></td>
          </tr>
        </table>
        """

        rows = self.mod.parse_film_releases(body)

        self.assertEqual(rows[0]["release_id"], "163562")
        self.assertEqual(
            rows[0]["release_url"],
            "https://www.subsynchro.com/2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html",
        )

    def test_parse_release_files_extracts_download_link(self):
        rows = self.mod.parse_release_files(
            RELEASE_HTML,
            {
                "release_id": "163562",
                "release_info": "The.Plastic.Detox.2026.1080p.WEB.H264-EDITH",
                "release_url": "https://www.subsynchro.com/2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html",
            },
        )

        self.assertEqual(rows[0]["file_id"], "986")
        self.assertEqual(rows[0]["filename"], "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt")
        self.assertEqual(rows[0]["format"], "srt")
        self.assertEqual(rows[0]["downloads"], 195)
        self.assertEqual(
            rows[0]["download_url"],
            "https://www.subsynchro.com/telecharger-le-fichier-986-the-plastic-detox-2026-1080p-web-h264-edith-srt.html",
        )

    def test_parse_search_results_extracts_movie_pages(self):
        rows = self.mod.parse_search_results(SEARCH_HTML)

        self.assertEqual(rows[-1]["title"], "Dune")
        self.assertEqual(rows[-1]["year"], 2021)
        self.assertEqual(rows[-1]["url"], "https://www.subsynchro.com/2021/20176-dune.html")

    def test_parse_legacy_ajax_results_preserves_old_endpoint_shape(self):
        rows = self.mod.parse_legacy_ajax_results(LEGACY_JSON, VIDEO)

        self.assertEqual(rows[0]["filename"], "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt")
        self.assertEqual(rows[0]["download_url"], "https://www.subsynchro.com/download.php?id=986")
        self.assertIn("title", rows[0]["matches"])
        self.assertIn("year", rows[0]["matches"])

    def test_title_matches_requires_exact_for_short_and_whole_word_phrase_otherwise(self):
        cases = [
            ("Up", "Up", True),
            ("Up", "Upgrade", False),
            ("Up", "Up in the Air", False),
            ("It", "It", True),
            ("It", "It Follows", False),
            ("Her", "Her", True),
            ("Her", "Herself", False),
            ("Dune", "Dune", True),
            ("Dune", "Dune Part Two", False),
            ("Matrix", "The Matrix", True),
            ("Matrix", "The Matrix Reloaded", True),
            ("Matrix", "Matrixxx", False),
            ("The Matrix", "Matrix The", False),
            ("Terminator", "Terminator 2: Judgment Day", True),
            ("Terminator", "Exterminator", False),
            ("Spider-Man", "Spider Man", True),
            ("Inception", "Inception", True),
            ("", "Inception", False),
            ("Inception", "", False),
        ]
        for video_title, candidate, expected in cases:
            with self.subTest(video_title=video_title, candidate=candidate):
                self.assertIs(self.mod._title_matches(video_title, candidate), expected)

    def test_legacy_ajax_rejects_short_title_false_positives_and_matches_original_title(self):
        body = json.dumps(
            {
                "status": 200,
                "data": [
                    {
                        "titre": "Upgrade",
                        "titre_original": "Upgrade",
                        "release": "Upgrade.2009.1080p.BluRay-GRP",
                        "filename": "Upgrade.2009.srt",
                        "telechargement": "https://www.subsynchro.com/download.php?id=10",
                    },
                    {
                        "titre": "La-haut",
                        "titre_original": "Up",
                        "release": "Up.2009.1080p.BluRay-SPARKS",
                        "filename": "Up.2009.srt",
                        "telechargement": "https://www.subsynchro.com/download.php?id=11",
                    },
                ],
            }
        ).encode("utf-8")
        video = {"kind": "movie", "title": "Up", "year": 2009}

        rows = self.mod.parse_legacy_ajax_results(body, video)
        provider = self.mod.SubsynchroProvider()

        self.assertEqual(rows[0]["matches"], [])
        self.assertEqual(provider._result(video, rows[0])["matches"], [])
        self.assertEqual(rows[1]["matches"], ["title", "year"])
        self.assertEqual(provider._result(video, rows[1])["matches"], ["title", "year"])


class SubsynchroProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_posts_current_site_and_fetches_release_page(self):
        provider = self.mod.SubsynchroProvider()
        calls = []
        responses = {
            self.mod.SEARCH_URL: FILM_HTML,
            "https://www.subsynchro.com/2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html": RELEASE_HTML,
        }

        def stub(url, data=None, timeout=15, referer=None):
            del timeout
            calls.append((url, data, referer))
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_request = stub
        results = provider.search(
            VIDEO,
            [{"alpha3": "fra", "alpha2": "fr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(calls[0], (self.mod.SEARCH_URL, b"q=The+Plastic+Detox", None))
        self.assertEqual(calls[1][2], self.mod.SEARCH_URL)
        self.assertEqual(results[0]["provider"], "subsynchro")
        self.assertEqual(results[0]["language"]["alpha3"], "fra")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["file_id"], "986")
        self.assertEqual(results[0]["provider_payload"]["schema"], 1)

    def test_search_uses_legacy_ajax_fallback_when_current_site_has_no_match(self):
        provider = self.mod.SubsynchroProvider()
        calls = []

        def stub(url, data=None, timeout=15, referer=None):
            del timeout, referer
            calls.append((url, data))
            if url == self.mod.SEARCH_URL:
                return b"<html><body>No matching film page here</body></html>"
            if url.startswith(self.mod.LEGACY_AJAX_URL):
                return LEGACY_JSON
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            VIDEO,
            [{"alpha3": "fra", "alpha2": "fr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(calls[0], (self.mod.SEARCH_URL, b"q=The+Plastic+Detox"))
        self.assertTrue(calls[1][0].startswith(self.mod.LEGACY_AJAX_URL))
        self.assertEqual(results[0]["provider_payload"]["url"], "https://www.subsynchro.com/download.php?id=986")

    def test_search_uses_legacy_ajax_fallback_when_current_site_request_fails(self):
        provider = self.mod.SubsynchroProvider()
        calls = []

        def stub(url, data=None, timeout=15, referer=None):
            del timeout, referer
            calls.append((url, data))
            if url == self.mod.SEARCH_URL:
                raise urllib.error.URLError("timeout")
            if url.startswith(self.mod.LEGACY_AJAX_URL):
                return LEGACY_JSON
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            VIDEO,
            [{"alpha3": "fra", "alpha2": "fr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(calls[0], (self.mod.SEARCH_URL, b"q=The+Plastic+Detox"))
        self.assertTrue(calls[1][0].startswith(self.mod.LEGACY_AJAX_URL))
        self.assertEqual(results[0]["provider_payload"]["url"], "https://www.subsynchro.com/download.php?id=986")

    def test_rank_film_pages_rejects_same_title_wrong_year(self):
        pages = [
            {
                "title": "Dune",
                "year": 2021,
                "url": "https://www.subsynchro.com/2021/20176-dune.html",
            }
        ]

        ranked = self.mod._rank_film_pages({"kind": "movie", "title": "Dune", "year": 1984}, pages)

        self.assertEqual(ranked, [])

    def test_short_title_html_search_skips_unrelated_films_even_with_same_year(self):
        list_page = b"""
        <ul>
          <li class="col2" title="Upgrade"><h2><a href="2009/9999-upgrade.html">Upgrade</a></h2></li>
          <li class="col2" title="Up in the Air"><h2><a href="2009/9998-up-in-the-air.html">Up in the Air</a></h2></li>
          <li class="col2" title="Up"><h2><a href="2009/1-up.html">Up</a></h2></li>
        </ul>
        """
        up_film = b"""
        <h1><strong>Up</strong> <a href="2009.html"><span>, realise en </span> 2009</a></h1>
        <table class="liste_release">
          <tr id="release_55" class="ligne fichier_1" data-format="bluray">
            <td class="col3"><a href="2009/up/up-2009-1080p-sparks.html" title="Up.2009.1080p.BluRay-SPARKS">Up</a></td>
          </tr>
        </table>
        """
        up_release = b"""
        <article id="fichier_77">
          <h4><a href="#">Up.2009.1080p.BluRay-SPARKS.srt</a></h4>
          <a class="telecharger" href="telecharger-le-fichier-77-up.html">Telecharger</a>
        </article>
        """
        calls = []
        responses = {
            self.mod.SEARCH_URL: list_page,
            "https://www.subsynchro.com/2009/1-up.html": up_film,
            "https://www.subsynchro.com/2009/up/up-2009-1080p-sparks.html": up_release,
        }
        provider = self.mod.SubsynchroProvider()

        def stub(url, data=None, timeout=15, referer=None):
            del data, timeout, referer
            calls.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_request = stub
        results = provider.search(
            {"kind": "movie", "title": "Up", "year": 2009},
            [{"alpha3": "fra", "alpha2": "fr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(
            calls,
            [
                self.mod.SEARCH_URL,
                "https://www.subsynchro.com/2009/1-up.html",
                "https://www.subsynchro.com/2009/up/up-2009-1080p-sparks.html",
            ],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["matches"], ["title", "year"])

    def test_search_rejects_redirected_film_page_with_wrong_year(self):
        provider = self.mod.SubsynchroProvider()
        calls = []
        legacy_json = json.dumps(
            {
                "status": 200,
                "data": [
                    {
                        "titre": "The Plastic Detox",
                        "titre_original": "The Plastic Detox",
                        "release": "The.Plastic.Detox.1984.1080p.WEB.H264-LEGACY",
                        "filename": "The.Plastic.Detox.1984.1080p.WEB.h264-LEGACY.srt",
                        "telechargement": "https://www.subsynchro.com/download.php?id=42",
                        "fichier": "zip",
                    }
                ],
            }
        ).encode("utf-8")

        release_url = "https://www.subsynchro.com/2025/the-plastic-detox/the-plastic-detox-2026-1080p-web-h264-edith.html"

        def stub(url, data=None, timeout=15, referer=None):
            del timeout, referer
            calls.append((url, data))
            if url == self.mod.SEARCH_URL:
                return FILM_HTML
            if url == release_url:
                return RELEASE_HTML
            if url.startswith(self.mod.LEGACY_AJAX_URL):
                return legacy_json
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            {"kind": "movie", "title": "The Plastic Detox", "year": 1984},
            [{"alpha3": "fra", "alpha2": "fr"}],
            {"request_delay_ms": 0},
        )

        # The redirected film page is for 2025, so its releases must not be
        # fetched or returned for a 1984 request; the search must fall through
        # to legacy AJAX instead of returning the wrong-year release.
        self.assertNotIn(release_url, [call[0] for call in calls])
        self.assertTrue(calls[-1][0].startswith(self.mod.LEGACY_AJAX_URL))
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0]["provider_payload"]["url"],
            "https://www.subsynchro.com/download.php?id=42",
        )

    def test_legacy_ajax_without_year_does_not_claim_year_match(self):
        video = {"kind": "movie", "title": "The Plastic Detox"}
        rows = self.mod.parse_legacy_ajax_results(LEGACY_JSON, video)

        self.assertIn("title", rows[0]["matches"])
        self.assertNotIn("year", rows[0]["matches"])

        result = self.mod.SubsynchroProvider()._result(video, rows[0])
        self.assertEqual(result["matches"], ["title"])
        self.assertEqual(result["score"], 80)

    def test_search_rejects_unsupported_media_or_language(self):
        provider = self.mod.SubsynchroProvider()
        provider._http_request = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network should not be used"))

        self.assertEqual(
            provider.search({"kind": "episode", "series": "Any", "season": 1, "episode": 1}, [{"alpha3": "fra"}], {}),
            [],
        )
        self.assertEqual(
            provider.search({"kind": "movie", "title": "Any"}, [{"alpha3": "eng"}], {}),
            [],
        )

    def test_download_returns_raw_zip_and_selected_member_for_host_extraction(self):
        provider = self.mod.SubsynchroProvider()
        body = _zip_files(
            {
                ".hidden.srt": b"hidden",
                "readme.nfo": b"nfo",
                "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nBonjour\r\n",
                "poster.jpg": b"image",
            }
        )
        provider._http_request = lambda url, data=None, timeout=15, referer=None: body

        result = provider.download(
            {
                "provider": "subsynchro",
                "schema": 1,
                "url": "https://www.subsynchro.com/telecharger-le-fichier-986-example.html",
                "page_url": "https://www.subsynchro.com/2025/the-plastic-detox/release.html",
                "filename": "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt",
            },
            {"alpha3": "fra", "alpha2": "fr"},
            {},
        )

        # Archive mode: hand the raw zip bytes plus the member we selected (skipping the
        # dotfile and the non-subtitle entries) to the host, which extracts and decodes.
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["member"], "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt")

    def test_download_returns_content_mode_for_direct_subtitle_body(self):
        result = self.mod.extract_download(
            b"1\r\n00:00:01,000 --> 00:00:02,000\r\nBonjour\r\n",
            {"filename": "The.Plastic.Detox.2026.1080p.WEB.h264-EDITH.srt"},
        )

        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n")
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())
        self.assertNotIn("encoding", result)

    def test_download_rejects_empty_body(self):
        result = self.mod.extract_download(b"", {"filename": "subtitle.zip"})
        self.assertTrue(result["empty"])
        self.assertNotIn("encoding", result)

    def test_download_rejects_html_body_when_not_zip(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"<html><title>blocked</title></html>", {"filename": "subtitle.zip"})

    def test_download_returns_rar_and_7z_as_archive_b64(self):
        for body in (
            b"Rar!\x1a\x07\x00rar-bytes",
            b"Rar!\x1a\x07\x01\x00rar5-bytes",
            b"7z\xbc\xaf\x27\x1c\x00\x04sevenzip",
        ):
            result = self.mod.extract_download(body, {"filename": "Movie.2025.srt"})
            self.assertEqual(base64.b64decode(result["archive_b64"]), body)
            self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
            self.assertNotIn("content_b64", result)

    def test_select_subtitle_file_excludes_forced_and_macosx_members(self):
        chosen = self.mod.select_subtitle_file(
            [
                "__MACOSX/._Movie.fr.srt",
                "Movie.2025.forced.fr.srt",
                "forced/Movie.2025.srt",
                "Movie.2025.fr.srt",
            ]
        )
        self.assertEqual(chosen, "Movie.2025.fr.srt")

        with self.assertRaises(ValueError):
            self.mod.select_subtitle_file(["Movie.2025.forced.fr.srt"])

    def test_legacy_ajax_guards_non_dict_json_and_http_bounds_read_and_delay(self):
        from unittest import mock

        self.assertEqual(self.mod.parse_legacy_ajax_results(b'["not", "a", "dict"]'), [])
        self.assertEqual(self.mod.parse_legacy_ajax_results(b'{"status": 200, "data": "bad"}'), [])

        provider = self.mod.SubsynchroProvider()

        class _BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, amt=-1):
                return b"x" * amt

        class _BigOpener:
            def open(self, req, timeout=15):
                return _BigResp()

        provider._opener = _BigOpener()
        with self.assertRaises(ValueError):
            provider._http_request("https://www.subsynchro.com/tous-les-films.html")

        with mock.patch.object(self.mod.time, "sleep") as sleep_mock:
            self.mod._sleep({"request_delay_ms": "300"})
            self.mod._sleep({"request_delay_ms": "bad"})
            self.mod._sleep({"request_delay_ms": True})
        sleep_mock.assert_called_once_with(0.3)


if __name__ == "__main__":
    unittest.main()
