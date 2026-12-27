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
PROVIDER_DIR = ROOT / "providers" / "animekalesi"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "animekalesi_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SERIES_HTML = (FIXTURE_DIR / "animekalesi_series_list.html").read_bytes()
LISTING_HTML = (FIXTURE_DIR / "animekalesi_subtitles_jujutsu_kaisen_2.html").read_bytes()
EPISODE_HTML = (FIXTURE_DIR / "animekalesi_episode_jujutsu_kaisen_2_e01.html").read_bytes()


class AnimeKalesiParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_normalize_series_name_folds_turkish_characters(self):
        self.assertEqual(
            self.mod.normalize_series_name("İĞÜŞÖÇ ı + Jujutsu: Kaisen!!"),
            "igusoc i jujutsu kaisen",
        )

    def test_parse_series_index_extracts_bolumler_rows(self):
        rows = self.mod.parse_series_index(SERIES_HTML)

        self.assertEqual(rows[0]["title"], "Ignored Anime")
        self.assertEqual(
            rows[1],
            {
                "title": "Jujutsu Kaisen 2",
                "url": "https://animekalesi.com/bolumler-347-jujutsu-kaisen-2.html",
            },
        )

    def test_select_series_prefers_exact_then_normalized_partial_match(self):
        rows = self.mod.parse_series_index(SERIES_HTML)

        exact = self.mod.select_series(rows, "Jujutsu Kaisen 2")
        partial = self.mod.select_series(rows, "Jujutsu Kaisen 2 TV")

        self.assertEqual(exact["title"], "Jujutsu Kaisen 2")
        self.assertEqual(partial["title"], "Jujutsu Kaisen 2")

    def test_select_series_prefers_most_specific_partial_match(self):
        rows = [
            {"title": "Boku no Hero Academia", "url": "https://example.test/base"},
            {"title": "Boku no Hero Academia 2", "url": "https://example.test/season-2"},
            {"title": "Boku no Hero Academia 3", "url": "https://example.test/season-3"},
        ]

        selected = self.mod.select_series(rows, "Boku no Hero Academia 2nd Season")

        self.assertEqual(selected["title"], "Boku no Hero Academia 2")

    def test_parse_subtitle_listing_extracts_turkish_episode_links(self):
        rows = self.mod.parse_subtitle_listing(LISTING_HTML)

        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[0]["season"])
        self.assertEqual(rows[0]["episode"], 1)
        self.assertEqual(
            rows[0]["url"],
            "https://animekalesi.com/indir_bolum-8993-jujutsu-kaisen-2-1-bolum.html",
        )
        self.assertEqual(rows[2]["season"], 2)
        self.assertEqual(rows[2]["episode"], 12)

    def test_parse_season_episode_distinguishes_seasonless_and_explicit_season(self):
        self.assertEqual(
            self.mod.parse_season_episode("One Piece 62. Bölüm Türkçe Altyazısı"),
            (None, 62),
        )
        self.assertEqual(
            self.mod.parse_season_episode("Jujutsu Kaisen 2. Sezon 12. Bölüm Türkçe Altyazısı"),
            (2, 12),
        )

    def test_parse_episode_page_extracts_download_link_and_translator(self):
        data = self.mod.parse_episode_page(EPISODE_HTML)

        self.assertEqual(
            data["download_url"],
            "https://animekalesi.com/sa-8993-test-token",
        )
        self.assertEqual(data["uploader"], "AnimeKalesi Ekibi")


class AnimeKalesiProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_returns_matching_turkish_episode(self):
        provider = self.mod.AnimeKalesiProvider()
        responses = {
            "https://animekalesi.com/tum-anime-serileri.html": SERIES_HTML,
            "https://animekalesi.com/altyazib-347-jujutsu-kaisen-2.html": LISTING_HTML,
            "https://animekalesi.com/indir_bolum-8993-jujutsu-kaisen-2-1-bolum.html": EPISODE_HTML,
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
            {"kind": "episode", "series": "Jujutsu Kaisen 2", "season": 1, "episode": 1},
            [{"alpha3": "tur", "alpha2": "tr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(called, list(responses))
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider"], "animekalesi")
        self.assertEqual(first["language"]["alpha3"], "tur")
        self.assertIn("series", first["matches"])
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])
        self.assertEqual(first["release_info"], "Jujutsu Kaisen 2 - S01E01 by AnimeKalesi Ekibi")
        self.assertEqual(first["provider_payload"]["episode"], 1)
        self.assertEqual(
            first["provider_payload"]["download_url"],
            "https://animekalesi.com/sa-8993-test-token",
        )

    def test_search_matches_seasonless_entry_by_absolute_episode_and_preserves_metadata(self):
        provider = self.mod.AnimeKalesiProvider()
        listing_html = b"""
        <html><body><table>
          <tr><td id="ayazi_indir">
            <a href="indir_bolum-9062-jujutsu-kaisen-2-62-bolum.html"
               title="Jujutsu Kaisen 2 62. B\xc3\xb6l\xc3\xbcm T\xc3\xbcrk\xc3\xa7e Altyaz\xc4\xb1s\xc4\xb1">62. bolum</a>
          </td></tr>
          <tr><td id="ayazi_indir">
            <a href="indir_bolum-9001-jujutsu-kaisen-2-1-bolum.html"
               title="Jujutsu Kaisen 2 1. B\xc3\xb6l\xc3\xbcm T\xc3\xbcrk\xc3\xa7e Altyaz\xc4\xb1s\xc4\xb1">1. bolum</a>
          </td></tr>
        </table></body></html>
        """
        responses = {
            "https://animekalesi.com/tum-anime-serileri.html": SERIES_HTML,
            "https://animekalesi.com/altyazib-347-jujutsu-kaisen-2.html": listing_html,
            "https://animekalesi.com/indir_bolum-9062-jujutsu-kaisen-2-62-bolum.html": EPISODE_HTML,
        }
        provider._http_get = lambda url, timeout=15, referer=None: responses[url]

        results = provider.search(
            {
                "kind": "episode",
                "series": "Jujutsu Kaisen 2",
                "season": 2,
                "episode": 1,
                "absolute_episode": 62,
            },
            [{"alpha3": "tur", "alpha2": "tr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["release_info"], "Jujutsu Kaisen 2 - S02E01 by AnimeKalesi Ekibi")
        self.assertEqual(first["filename"], "animekalesi.jujutsu-kaisen-2.s02e01.tr.srt")
        self.assertEqual(first["provider_payload"]["season"], 2)
        self.assertEqual(first["provider_payload"]["episode"], 1)
        self.assertEqual(first["provider_payload"]["absolute_episode"], 62)
        self.assertEqual(first["provider_payload"]["numbering_mode"], "absolute")
        self.assertTrue({"series", "season", "episode"}.issubset(first["matches"]))

    def test_search_does_not_match_seasonless_entry_for_later_season_without_absolute_episode(self):
        provider = self.mod.AnimeKalesiProvider()
        responses = {
            "https://animekalesi.com/tum-anime-serileri.html": SERIES_HTML,
            "https://animekalesi.com/altyazib-347-jujutsu-kaisen-2.html": LISTING_HTML,
        }
        provider._http_get = lambda url, timeout=15, referer=None: responses[url]

        # LISTING_HTML has seasonless "1. Bolum", which must only match season 1 when absolute_episode is absent.
        results = provider.search(
            {"kind": "episode", "series": "Jujutsu Kaisen 2", "season": 2, "episode": 1},
            [{"alpha3": "tur", "alpha2": "tr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(results, [])

    def test_search_matches_explicit_season_entry_when_absolute_episode_is_present(self):
        provider = self.mod.AnimeKalesiProvider()
        responses = {
            "https://animekalesi.com/tum-anime-serileri.html": SERIES_HTML,
            "https://animekalesi.com/altyazib-347-jujutsu-kaisen-2.html": LISTING_HTML,
            "https://animekalesi.com/indir_bolum-7777-jujutsu-kaisen-2-s2e12.html": EPISODE_HTML,
        }
        provider._http_get = lambda url, timeout=15, referer=None: responses[url]

        results = provider.search(
            {
                "kind": "episode",
                "series": "Jujutsu Kaisen 2",
                "season": 2,
                "episode": 12,
                "absolute_episode": 36,
            },
            [{"alpha3": "tur", "alpha2": "tr"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["release_info"], "Jujutsu Kaisen 2 - S02E12 by AnimeKalesi Ekibi")
        self.assertEqual(results[0]["provider_payload"]["season"], 2)
        self.assertEqual(results[0]["provider_payload"]["episode"], 12)
        self.assertEqual(results[0]["provider_payload"]["numbering_mode"], "seasonal")

    def test_search_rejects_unsupported_media_language_or_missing_episode(self):
        provider = self.mod.AnimeKalesiProvider()

        self.assertEqual(
            provider.search(
                {"kind": "movie", "title": "Jujutsu Kaisen 0", "year": 2021},
                [{"alpha3": "tur", "alpha2": "tr"}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Jujutsu Kaisen 2", "season": 1, "episode": 1},
                [{"alpha3": "eng", "alpha2": "en"}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Jujutsu Kaisen 2", "season": 1},
                [{"alpha3": "tur", "alpha2": "tr"}],
                {},
            ),
            [],
        )


class AnimeKalesiProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_returns_direct_subtitle_with_normalized_line_endings(self):
        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: (
            b"1\r\n00:00:01,000 --> 00:00:02,000\r\nMerhaba.\r\n"
        )

        result = provider.download(
            {
                "provider": "animekalesi",
                "schema": 1,
                "download_url": "https://www.animekalesi.com/sa-8993-test-token",
                "filename": "Jujutsu.Kaisen.2.S01E01.srt",
            },
            {"alpha3": "tur", "alpha2": "tr"},
            {},
        )

        body = base64.b64decode(result["content_b64"])
        self.assertEqual(body, b"1\n00:00:01,000 --> 00:00:02,000\nMerhaba.\n")
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())

    def test_download_returns_zip_archive_with_selected_member(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Jujutsu.Kaisen.2.S01E02.srt", "wrong episode")
            archive.writestr("Jujutsu.Kaisen.2.S01E01.ass", "[Script Info]\r\nTitle: ok\r\n")
        body = archive_body.getvalue()

        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: body
        result = provider.download(
            {
                "provider": "animekalesi",
                "schema": 1,
                "download_url": "https://www.animekalesi.com/sa-8993-test-token",
                "filename": "Jujutsu.Kaisen.2.S01E01.zip",
                "season": 1,
                "episode": 1,
                "release_info": "Jujutsu Kaisen 2 - S01E01",
            },
            {"alpha3": "tur", "alpha2": "tr"},
            {},
        )

        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["member"], "Jujutsu.Kaisen.2.S01E01.ass")

    def test_download_zip_selects_absolute_episode_member(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Jujutsu.Kaisen.E61.srt", "wrong episode")
            archive.writestr("Jujutsu.Kaisen.E62.ass", "[Script Info]\r\nTitle: ok\r\n")
        body = archive_body.getvalue()

        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: body
        result = provider.download(
            {
                "provider": "animekalesi",
                "schema": 1,
                "download_url": "https://www.animekalesi.com/sa-9062-test-token",
                "filename": "animekalesi.jujutsu-kaisen-2.s02e01.tr.srt",
                "season": 2,
                "episode": 1,
                "absolute_episode": 62,
                "release_info": "Jujutsu Kaisen 2 - S02E01",
            },
            {"alpha3": "tur", "alpha2": "tr"},
            {},
        )

        self.assertEqual(result["member"], "Jujutsu.Kaisen.E62.ass")

    def test_download_zip_absolute_mode_prefers_absolute_episode_over_seasonal_extension_tie(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Show.E01.srt", "wrong seasonal episode")
            archive.writestr("Show.E62.ass", "[Script Info]\r\nTitle: ok\r\n")
        body = archive_body.getvalue()

        provider = self.mod.AnimeKalesiProvider()
        listing_html = b"""
        <html><body><table>
          <tr><td id="ayazi_indir">
            <a href="indir_bolum-9062-jujutsu-kaisen-2-62-bolum.html"
               title="Jujutsu Kaisen 2 62. B\xc3\xb6l\xc3\xbcm T\xc3\xbcrk\xc3\xa7e Altyaz\xc4\xb1s\xc4\xb1">62. bolum</a>
          </td></tr>
        </table></body></html>
        """
        responses = {
            "https://animekalesi.com/tum-anime-serileri.html": SERIES_HTML,
            "https://animekalesi.com/altyazib-347-jujutsu-kaisen-2.html": listing_html,
            "https://animekalesi.com/indir_bolum-9062-jujutsu-kaisen-2-62-bolum.html": EPISODE_HTML,
            "https://animekalesi.com/sa-8993-test-token": body,
        }
        provider._http_get = lambda url, timeout=15, referer=None: responses[url]

        results = provider.search(
            {
                "kind": "episode",
                "series": "Jujutsu Kaisen 2",
                "season": 2,
                "episode": 1,
                "absolute_episode": 62,
            },
            [{"alpha3": "tur", "alpha2": "tr"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(len(results), 1)
        payload = results[0]["provider_payload"]
        self.assertEqual(payload["numbering_mode"], "absolute")

        downloaded = provider.download(payload, {"alpha3": "tur", "alpha2": "tr"}, {})
        self.assertEqual(downloaded["member"], "Show.E62.ass")

    def test_download_zip_seasonal_mode_ignores_absolute_episode_number(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Show.E62.srt", "wrong absolute episode")
            archive.writestr("Show.E01.ass", "[Script Info]\r\nTitle: ok\r\n")
        body = archive_body.getvalue()

        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: body
        downloaded = provider.download(
            {
                "provider": "animekalesi",
                "schema": 1,
                "download_url": "https://www.animekalesi.com/sa-9001-test-token",
                "filename": "animekalesi.jujutsu-kaisen-2.s02e01.tr.srt",
                "season": 2,
                "episode": 1,
                "absolute_episode": 62,
                "numbering_mode": "seasonal",
                "release_info": "Jujutsu Kaisen 2 - S02E01",
            },
            {"alpha3": "tur", "alpha2": "tr"},
            {},
        )
        self.assertEqual(downloaded["member"], "Show.E01.ass")

    def test_download_rejects_zip_with_only_other_episode_files(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Jujutsu.Kaisen.2.S01E02.srt", "wrong episode")
            archive.writestr("Jujutsu.Kaisen.2.S01E03.ass", "[Script Info]\r\nTitle: wrong\r\n")

        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: archive_body.getvalue()

        with self.assertRaisesRegex(ValueError, "matching episode"):
            provider.download(
                {
                    "provider": "animekalesi",
                    "schema": 1,
                    "download_url": "https://www.animekalesi.com/sa-8993-test-token",
                    "filename": "Jujutsu.Kaisen.2.S01E01.zip",
                    "season": 1,
                    "episode": 1,
                    "release_info": "Jujutsu Kaisen 2 - S01E01",
                },
                {"alpha3": "tur", "alpha2": "tr"},
                {},
            )

    def test_download_rejects_html_direct_download_body(self):
        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: (
            b"<!doctype html><html><body>expired token</body></html>"
        )

        with self.assertRaisesRegex(ValueError, "supported subtitle"):
            provider.download(
                {
                    "provider": "animekalesi",
                    "schema": 1,
                    "download_url": "https://www.animekalesi.com/sa-8993-test-token",
                    "filename": "Jujutsu.Kaisen.2.S01E01.srt",
                },
                {"alpha3": "tur", "alpha2": "tr"},
                {},
            )

    def test_download_detects_ass_direct_download_body(self):
        provider = self.mod.AnimeKalesiProvider()
        provider._http_get = lambda url, timeout=15, referer=None: (
            b"\xef\xbb\xbf[Script Info]\r\nTitle: ok\r\n[Events]\r\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Merhaba\r\n"
        )

        result = provider.download(
            {
                "provider": "animekalesi",
                "schema": 1,
                "download_url": "https://www.animekalesi.com/sa-8993-test-token",
                "filename": "Jujutsu.Kaisen.2.S01E01.srt",
            },
            {"alpha3": "tur", "alpha2": "tr"},
            {},
        )

        body = base64.b64decode(result["content_b64"])
        self.assertTrue(body.startswith(b"\xef\xbb\xbf[Script Info]\n"))
        self.assertEqual(result["format"], "ass")


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]


class _FakeOpener:
    """Stub opener whose open() replays a queued list of outcomes per call."""

    def __init__(self, outcomes):
        self._all = list(outcomes)
        self._outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout=None):
        del request, timeout
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResponse(outcome)

    def close(self):
        # HTTPError opens a backing temp file on read; close them so Python 3.14
        # does not emit ResourceWarning during garbage collection.
        for outcome in self._all:
            closer = getattr(outcome, "close", None)
            if callable(closer):
                closer()


def _http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError(
        url="https://www.animekalesi.com/x",
        code=code,
        msg="boom",
        hdrs=headers,
        fp=io.BytesIO(b""),
    )


class AnimeKalesiTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.slept = []
        self._real_sleep = self.mod.time.sleep
        self.mod.time.sleep = lambda seconds: self.slept.append(seconds)

    def tearDown(self):
        self.mod.time.sleep = self._real_sleep

    def _provider_with(self, outcomes):
        provider = self.mod.AnimeKalesiProvider()
        opener = _FakeOpener(outcomes)
        provider._opener = opener
        self.addCleanup(opener.close)
        return provider, opener

    def test_http_get_retries_url_error_then_succeeds(self):
        provider, opener = self._provider_with(
            [urllib.error.URLError("connection refused"), b"ok"]
        )

        body = provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(body, b"ok")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self.slept), 1)

    def test_http_get_retries_timeout_twice_then_succeeds(self):
        provider, opener = self._provider_with(
            [socket.timeout("slow"), TimeoutError("slow"), b"late"]
        )

        body = provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(body, b"late")
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self.slept), 2)

    def test_http_get_retries_on_503_then_succeeds(self):
        provider, opener = self._provider_with([_http_error(503), b"recovered"])

        body = provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(body, b"recovered")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self.slept), 1)

    def test_http_get_honors_retry_after_on_429(self):
        provider, opener = self._provider_with([_http_error(429, retry_after="5"), b"ok"])

        body = provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(body, b"ok")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(self.slept, [5.0])

    def test_http_get_does_not_retry_404(self):
        provider, opener = self._provider_with([_http_error(404), b"never"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self.slept, [])

    def test_http_get_raises_after_exhausting_retries(self):
        provider, opener = self._provider_with(
            [_http_error(500), _http_error(500), _http_error(500)]
        )

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_get("https://www.animekalesi.com/page")

        self.assertEqual(ctx.exception.code, 500)
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self.slept), 2)

    def test_retry_delay_is_exponential_and_capped(self):
        self.assertEqual(self.mod._retry_delay(0), self.mod.RETRY_BACKOFF_SECONDS)
        self.assertEqual(self.mod._retry_delay(1), self.mod.RETRY_BACKOFF_SECONDS * 2)
        self.assertLessEqual(self.mod._retry_delay(20), self.mod.RETRY_BACKOFF_CAP_SECONDS)


class AnimeKalesiHtmlEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_links_inside_container_ignore_unclosed_void_and_stray_end_tags(self):
        html = b"""<html><body><table>
          <tr>
            <td id="bolumler">
              <img src="/bullet.png"><br></span>
              <a href="bolumler-347-jujutsu-kaisen-2.html">Jujutsu Kaisen 2</a>
            </td>
          </tr>
          <tr>
            <td id="other">
              <a href="bolumler-999-leaked.html">Leaked Outside Cell</a>
            </td>
          </tr>
        </table></body></html>"""

        rows = self.mod.parse_series_index(html)

        self.assertEqual(
            rows,
            [
                {
                    "title": "Jujutsu Kaisen 2",
                    "url": "https://animekalesi.com/bolumler-347-jujutsu-kaisen-2.html",
                }
            ],
        )

    def test_omega_layout_series_index_listing_and_episode_page(self):
        omega_index = b"""<!DOCTYPE html><html lang="tr" data-design="omega"><body>
          <ul class="namelist">
            <li><a href="/anime_tanitim-312-91-days.html">91 Days</a><span class="cnt">12 bolum</span></li>
            <li><a href="/anime_tanitim-347-jujutsu-kaisen-2.html">Jujutsu Kaisen 2</a></li>
          </ul>
          <aside><a href="/anime_tanitim-999-sidebar.html">Sidebar</a></aside>
        </body></html>"""
        rows = self.mod.parse_series_index(omega_index)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "91 Days")
        self.assertEqual(
            self.mod.subtitle_listing_url(rows[0]["url"]),
            "https://animekalesi.com/bolumler-312-91-days.html",
        )

        omega_listing = b"""<div id="elList"><ul class="rows">
          <li><span class="grow"><a href="/indir_bolum-8202-91-days-1-bolum.html"><span class="ept">91 Days</span> <span class="epb">1. B\xc3\xb6l\xc3\xbcm</span></a></span></li>
          <li><a href="/indir_bolum-8202-91-days-1-bolum.html#yorum-1">comment</a></li>
        </ul></div>"""
        episodes = self.mod.parse_subtitle_listing(omega_listing)
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["episode"], 1)
        self.assertEqual(
            episodes[0]["url"],
            "https://animekalesi.com/indir_bolum-8202-91-days-1-bolum.html",
        )

        omega_ep = b"""<dl class="facts">
          <dt>Altyaz\xc4\xb1 / \xc3\xa7eviri</dt><dd><a href="/cevirmen-animehon.html">animehon</a></dd>
        </dl>
        <div class="btnrow dl"><a class="btn green lg" href="/sa-8202-indir">T\xc3\xbcrk\xc3\xa7e Altyaz\xc4\xb1y\xc4\xb1 \xc4\xb0ndir</a></div>"""
        ep_data = self.mod.parse_episode_page(omega_ep)
        self.assertEqual(ep_data["download_url"], "https://animekalesi.com/sa-8202-indir")
        self.assertEqual(ep_data["uploader"], "animehon")

    def test_url_allowlist_redirect_guard_bounded_read_rar_7z_and_forced_zip(self):
        provider = self.mod.AnimeKalesiProvider()
        with self.assertRaises(ValueError):
            provider._http_get("https://evil.example/sub.srt")
        with self.assertRaises(ValueError):
            provider.download({"download_url": "http://www.animekalesi.com/sa-1-indir"}, {}, {})

        handler = self.mod._AnimeKalesiRedirectHandler()
        req = self.mod.urllib.request.Request("https://www.animekalesi.com/tum-anime-serileri.html")
        allowed = handler.redirect_request(req, None, 301, "Moved", {}, "https://animekalesi.com/tum-anime-serileri.html")
        self.assertEqual(allowed.full_url, "https://animekalesi.com/tum-anime-serileri.html")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

        provider._opener = _FakeOpener([b"x" * 100])
        with self.assertRaisesRegex(ValueError, "size limit"):
            provider._http_get("https://animekalesi.com/page", max_bytes=32)

        for magic in (b"Rar!\x1a\x07\x00data", b"7z\xbc\xaf\x27\x1cdata"):
            res = self.mod._download_payload(magic, {"season": 1, "episode": 2})
            self.assertEqual(base64.b64decode(res["archive_b64"]), magic)
            self.assertEqual(res["episode"], 2)

        selected = self.mod.select_subtitle_file(
            ["__MACOSX/._ep1.srt", "Show.S01E01.forced.srt", "Show.S01E01.srt"],
            {"season": 1, "episode": 1},
        )
        self.assertEqual(selected, "Show.S01E01.srt")
        with self.assertRaises(ValueError):
            self.mod.select_subtitle_file(["Show.S01E01.forced.srt"], {"season": 1, "episode": 1})

    def test_download_warms_session_from_page_url_when_first_attempt_returns_html(self):
        provider = self.mod.AnimeKalesiProvider()
        calls = []

        def stub(url, timeout=15, referer=None):
            del timeout
            calls.append((url, referer))
            if len(calls) == 1:
                return b"<!DOCTYPE html><html><body>session required</body></html>"
            if len(calls) == 2:
                return b'<a href="/sa-8202-indir">download</a>'
            return b"[Script Info]\r\nTitle: Fresh\r\n"

        provider._http_get = stub
        result = provider.download(
            {
                "provider": "animekalesi",
                "download_url": "https://www.animekalesi.com/sa-8202-indir",
                "page_url": "https://www.animekalesi.com/indir_bolum-8202-91-days-1-bolum.html",
                "filename": "91.days.s01e01.srt",
            },
            {"alpha3": "tur"},
            {},
        )
        self.assertEqual(result["format"], "ass")
        self.assertEqual(
            calls,
            [
                ("https://animekalesi.com/sa-8202-indir", "https://animekalesi.com/indir_bolum-8202-91-days-1-bolum.html"),
                ("https://animekalesi.com/indir_bolum-8202-91-days-1-bolum.html", None),
                ("https://animekalesi.com/sa-8202-indir", "https://animekalesi.com/indir_bolum-8202-91-days-1-bolum.html"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
