import base64
import hashlib
import importlib.util
import io
import urllib.error
import urllib.parse
import urllib.request
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "greeksubsnet"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "greeksubsnet_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOVIE_HTML = (FIXTURE_DIR / "greeksubsnet_movie_dune.html").read_bytes()
SERIES_HTML = (FIXTURE_DIR / "greeksubsnet_series_game_of_thrones.html").read_bytes()
EPISODE_HTML = (FIXTURE_DIR / "greeksubsnet_episode_game_of_thrones_s01e01.html").read_bytes()
DOWNLOAD_GATE_HTML = (FIXTURE_DIR / "greeksubsnet_download_gate.html").read_bytes()
# Live GreekSubs.net markup, trimmed: greekmtdb pages carry no IMDb id.
SEARCH_MAMMA_ROMA_HTML = (FIXTURE_DIR / "greeksubsnet_search_mamma_roma.html").read_bytes()
SEARCH_LOVE_LEGEND_HTML = (FIXTURE_DIR / "greeksubsnet_search_love_legend.html").read_bytes()
GREEKMTDB_MOVIE_HTML = (FIXTURE_DIR / "greeksubsnet_greekmtdb_movie_mamma_roma.html").read_bytes()
GREEKMTDB_SERIES_HTML = (FIXTURE_DIR / "greeksubsnet_greekmtdb_series_love_legend.html").read_bytes()
GREEKMTDB_EPISODE_HTML = (FIXTURE_DIR / "greeksubsnet_greekmtdb_episode_love_legend_s01e01.html").read_bytes()


class GreekSubsParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_subtitle_page_extracts_movie_rows(self):
        page = self.mod.parse_subtitle_page(MOVIE_HTML, "https://greeksubs.net/en/view/tt1160419")

        self.assertEqual(page["sec_code"], "8Iza7aiF9")
        self.assertEqual(page["title"], "Dune")
        self.assertEqual(page["rows"][0]["subtitle_id"], "Keylo-616ed4e09f037")
        self.assertEqual(page["rows"][0]["language"], "ell")
        self.assertEqual(page["rows"][0]["release"], "DUNE (2021)")
        self.assertEqual(page["rows"][0]["downloads"], 34117)
        self.assertEqual(page["rows"][0]["uploader"], "Magico Team")

    def test_parse_series_page_finds_matching_episode_link(self):
        episodes = self.mod.parse_episode_links(SERIES_HTML)

        self.assertEqual(
            episodes[(1, 1)]["url"],
            "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1",
        )
        self.assertEqual(episodes[(1, 1)]["episode_imdb_id"], "tt1480055")
        self.assertNotIn((1, 3), episodes)

    def test_extract_download_form_reads_post_fields(self):
        form = self.mod.extract_download_form(DOWNLOAD_GATE_HTML)

        self.assertEqual(
            form,
            {
                "langcode": "el",
                "uid": "tt1480055",
                "output": "game_of_thrones_-_01x01_-_winter_is_coming.hdtv.xvid-fever.srt",
                "dll": "1",
            },
        )


    def test_hearing_impaired_is_told_by_a_standalone_hi_or_sdh_tag(self):
        cases = {
            "Dune.2021.1080p.WEB-DL.SDH": True,
            "Dune (2021) HI 1080p": True,
            "Dune.2021.non-SDH.1080p": False,
            "Dune.2021.NonSDH.1080p": False,
            "Chihiro.2001.1080p": False,
            "Hide.and.Seek.2005": False,
        }
        for release, expected in cases.items():
            with self.subTest(release=release):
                self.assertIs(self.mod.is_hearing_impaired(release), expected)

    def test_response_filename_reads_plain_and_rfc2231_content_disposition(self):
        def response(value):
            return self.mod.HttpResponse(200, b"", {"content-disposition": value})

        self.assertEqual(self.mod._response_filename(response('attachment; filename="dune (2021).srt"')), "dune (2021).srt")
        self.assertEqual(
            self.mod._response_filename(response("attachment; filename*=UTF-8''%CE%B1%CE%B2.srt")),
            "\u03b1\u03b2.srt",
        )
        self.assertEqual(self.mod._response_filename(response('attachment; filename="../x/evil.srt"')), "evil.srt")
        self.assertEqual(self.mod._response_filename(self.mod.HttpResponse(200, b"", {})), "")


class GreekSubsProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_returns_greek_subtitle_result(self):
        provider = self.mod.GreekSubsProvider()
        requests = []

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            requests.append(url)
            if url == "https://greeksubs.net/en/view/tt1160419":
                return MOVIE_HTML
            if url == "https://greeksubs.net/search/Dune/all":
                return b"<html><body></body></html>"
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Dune",
                "year": 2021,
                "imdb_id": "tt1160419",
                "source": "WEBRip",
            },
            [{"alpha3": "ell", "alpha2": "el"}],
            {},
        )

        self.assertEqual(requests, ["https://greeksubs.net/en/view/tt1160419", "https://greeksubs.net/search/Dune/all"])
        self.assertEqual(results[0]["provider"], "greeksubs")
        self.assertEqual(results[0]["language"]["alpha3"], "ell")
        self.assertEqual(results[0]["filename"], "greeksubs.DUNE.2021.el.srt")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        # The page is the one for the video's IMDb id, which Bazarr+ scores as title and year.
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["download_url"], "https://greeksubs.net/dll/Keylo-616ed4e09f037/0/8Iza7aiF9")

    def test_search_episode_fetches_series_page_then_episode_page(self):
        provider = self.mod.GreekSubsProvider()
        requests = []

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            requests.append(url)
            if url == "https://greeksubs.net/en/view/tt0944947":
                return SERIES_HTML
            if url == "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1":
                return EPISODE_HTML
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "series_imdb_id": "tt0944947",
                "imdb_id": "tt1480055",
                "season": 1,
                "episode": 1,
            },
            [{"alpha3": "ell", "alpha2": "el"}],
            {},
        )

        self.assertEqual(len(requests), 2)
        # The series page is the series IMDb id's, and the episode link is the episode's.
        self.assertIn("series_imdb_id", results[0]["matches"])
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["page_url"], requests[1])
        self.assertEqual(results[0]["release_info"], "Game_of_thrones_-_01x01_-_winter_is_coming.hdtv.xvid-fever")
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_episode_matches_the_series_by_imdb_id_whatever_its_title(self):
        # Live GreekSubs.net pages and releases of foreign shows: they use the original or a
        # French title, never the English one Sonarr sends.
        cases = [
            (
                "Locked Up", "tt4524056", 4, 1,
                "Derrière les barreaux: La Barbie | Season 4 | Episode 1",
                "Vis.a.vis.4x01.(Spa).HDTV.720.x265-10bit",
            ),
            (
                "Money Heist", "tt6468322", 1, 1,
                "La casa de papel: Efectuar lo acordado | Season 1 | Episode 1",
                "La casa de papel-1x01- newpct HDTV",
            ),
            (
                "Gomorrah", "tt2049116", 1, 1,
                "Gomorra: Il clan dei Savastano | Season 1 | Episode 1",
                "Gomorra-1x01-Episodio 1 eW 1080p.BDRip",
            ),
            (
                "Elite", "tt7134908", 1, 1,
                # Served garbled: "Élite" as "Ã‰lite".
                "Ã‰lite: Ã‰pisode #1.1 | Season 1 | Episode 1",
                "Ã‰lite.S01E01.1080p.NF.WEB-DL.DDP5.1.x264-MZABI",
            ),
        ]
        for series, imdb_id, season, episode, page_title, release in cases:
            with self.subTest(series=series):
                video = {
                    "kind": "episode", "series": series, "series_imdb_id": imdb_id,
                    "season": season, "episode": episode,
                }
                matches = self.mod._derive_matches(video, page_title, release)

                self.assertEqual(matches[:3], ["series", "season", "episode"])

    def test_movie_matches_the_title_by_imdb_id_whatever_its_title(self):
        matches = self.mod._derive_matches(
            {"kind": "movie", "title": "The Motorcycle Diaries", "imdb_id": "tt0318462", "year": 2004},
            "Diarios de motocicleta (2004)",
            "Diarios.de.motocicleta.2004.DVDRip.XviD",
        )

        self.assertIn("title", matches)
        self.assertIn("year", matches)

    def test_search_requests_an_episode_link_with_non_ascii_characters(self):
        # Live: Vis a vis S01E01 links "un-mal-día" (served garbled as "dÃ­a"), Élite and
        # Babylon Berlin "Ã‰pisode-1.1". urllib refused such a URL, so the search crashed.
        episode_href = (
            "https://greeksubs.net/en/view/tt4597334/"
            "subtitle-for-locked-up-vis-a-vis-s01-s04-un-mal-d\u00c3\u00ada-season-1-episode-1"
        )
        series_html = (
            f'<a href="{episode_href}" class="btn btn-default btn100">'
            "Subtitles for: Locked Up (Vis a vis) (S01-S04)(Un mal d\u00c3\u00ada) Season 1 Episode 1</a>"
        ).encode("utf-8")
        encoded_url = (
            "https://greeksubs.net/en/view/tt4597334/"
            "subtitle-for-locked-up-vis-a-vis-s01-s04-un-mal-d%C3%83%C2%ADa-season-1-episode-1"
        )
        provider = self.mod.GreekSubsProvider()
        requests = []

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout
            requests.append((url, referer))
            if url == "https://greeksubs.net/en/view/tt4524056":
                return series_html
            if url == encoded_url:
                return EPISODE_HTML
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_request = stub
        results = provider.search(
            {"kind": "episode", "series": "Locked Up", "series_imdb_id": "tt4524056", "season": 1, "episode": 1},
            [{"alpha3": "ell", "alpha2": "el"}],
            {},
        )

        self.assertEqual(requests[1], (encoded_url, "https://greeksubs.net/en/view/tt4524056"))
        self.assertTrue(results)
        self.assertEqual(results[0]["provider_payload"]["page_url"], encoded_url)

    def test_http_fetch_sends_non_ascii_urls_and_referers_percent_encoded(self):
        provider = self.mod.GreekSubsProvider()
        sent = []

        class FakeResponse:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def getcode(self):
                return 200

            def read(self, size=-1):
                body = b"<html></html>"
                return body if size is None or size < 0 else body[:size]

        class FakeOpener:
            def open(self, request, timeout=None):
                del timeout
                sent.append((request.full_url, request.get_header("Referer")))
                return FakeResponse()

        provider._opener = FakeOpener()
        provider._http_fetch(
            "https://greeksubs.net/en/view/tt7671662/subtitle-for-elite-s01--s08-\u00c3\u2030pisode-1.1",
            referer="https://greeksubs.net/en/view/tt4597334/un-mal-d\u00c3\u00ada",
        )

        self.assertEqual(
            sent,
            [(
                "https://greeksubs.net/en/view/tt7671662/subtitle-for-elite-s01--s08-%C3%83%E2%80%B0pisode-1.1",
                "https://greeksubs.net/en/view/tt4597334/un-mal-d%C3%83%C2%ADa",
            )],
        )

    def test_ascii_url_leaves_an_encoded_or_plain_url_unchanged(self):
        for url in (
            "https://greeksubs.net/en/view/tt4597334/un-mal-d%C3%83%C2%ADa",
            "https://greeksubs.net/dll/Keylo-616ed4e09f037/0/8Iza7aiF9",
            "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.mod._ascii_url(url), url)

    def test_search_requires_unforced_greek_and_an_imdb_id_or_a_title(self):
        provider = self.mod.GreekSubsProvider()
        provider._http_request = lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("network should not be called")
        )

        self.assertEqual(
            provider.search(
                {"kind": "movie", "title": "Dune", "year": 2021, "imdb_id": "tt1160419"},
                [{"alpha3": "eng", "alpha2": "en"}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "movie", "year": 2021},
                [{"alpha3": "ell", "alpha2": "el"}],
                {},
            ),
            [],
        )
        # GreekSubs.net has no forced subtitles.
        self.assertEqual(
            provider.search(
                {"kind": "movie", "title": "Dune", "year": 2021, "imdb_id": "tt1160419"},
                [{"alpha3": "ell", "alpha2": "el", "forced": True}],
                {},
            ),
            [],
        )

    def test_download_returns_subtitle_served_directly_by_the_gate_url(self):
        provider = self.mod.GreekSubsProvider()
        page_url = "https://greeksubs.net/en/view/tt1160419"
        download_url = "https://greeksubs.net/dll/Keylo-616ed4e09f037/0/8Iza7aiF9"
        subtitle = "1\r\n00:00:04,120 --> 00:00:08,690\r\nΤα όνειρα είναι μηνύματα.\r\n".encode("windows-1253")
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del timeout
            calls.append((url, data, referer, allow_redirects))
            return self.mod.HttpResponse(200, subtitle, _headers("application/octet-stream", 'attachment; filename="dune (2021).srt"'))

        provider._http_fetch = stub
        result = provider.download(
            {
                "provider": "greeksubs",
                "schema": 1,
                "download_url": download_url,
                "page_url": page_url,
                "subtitle_id": "Keylo-616ed4e09f037",
                "filename": "greeksubs.DUNE.2021.el.ass",
            },
            {"alpha3": "ell", "alpha2": "el"},
            {},
        )

        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(calls, [(download_url, None, page_url, False)])
        self.assertEqual(decoded, subtitle.replace(b"\r\n", b"\n"))
        self.assertEqual(result["format"], "srt")
        # The host detects the encoding; it tries windows-1253 first for Greek.
        self.assertNotIn("encoding", result)
        self.assertEqual(decoded.decode("windows-1253").splitlines()[2], "Τα όνειρα είναι μηνύματα.")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())
        self.assertFalse(result["empty"])

    def test_download_returns_a_utf16_subtitle_as_utf8_with_single_line_breaks(self):
        # Shaped like the live "Gladiator (2000) EXTENDED" upload: UTF-16 with a BOM and CRLF.
        # It used to come back declared latin-1, with every line break doubled.
        text = "1\r\n00:01:04,607 --> 00:01:07,234\r\nΣTO AΠOΓEIO THΣ ΔOΞΑΣ THΣ,\r\n\r\n2\r\n00:01:08,000 --> 00:01:09,000\r\nΆκου.\r\n"
        expected = text.replace("\r\n", "\n")
        for codec in ("utf-16", "utf-16-be"):
            with self.subTest(codec=codec):
                body = text.encode(codec) if codec == "utf-16" else b"\xfe\xff" + text.encode(codec)
                provider = self.mod.GreekSubsProvider()
                provider._http_fetch = lambda *args, **kwargs: self.mod.HttpResponse(
                    200, body, _headers("application/octet-stream", 'attachment; filename="gladiator.srt"')
                )

                result = provider.download(
                    {"download_url": "https://greeksubs.net/dll/x/0/code", "page_url": "https://greeksubs.net/en/view/tt0172495"},
                    {"alpha3": "ell", "alpha2": "el"},
                    {},
                )

                decoded = base64.b64decode(result["content_b64"])
                self.assertEqual(decoded.decode("utf-8"), expected)
                self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_utf8_from_wide_unicode_handles_utf32_and_leaves_other_bytes_alone(self):
        self.assertEqual(self.mod._utf8_from_wide_unicode("Άκου\r\n".encode("utf-32")), "Άκου\r\n".encode("utf-8"))
        cp1253 = "Άκου\r\n".encode("windows-1253")
        self.assertEqual(self.mod._utf8_from_wide_unicode(cp1253), cp1253)
        broken = b"\xff\xfe\x00\xd8"  # a UTF-16 BOM followed by a lone surrogate
        self.assertEqual(self.mod._utf8_from_wide_unicode(broken), broken)

    def test_download_posts_legacy_gate_fields_and_returns_subtitle_payload(self):
        provider = self.mod.GreekSubsProvider()
        subtitle = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nGreek line\r\n"
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del timeout
            calls.append((url, data, referer))
            if data is None:
                self.assertFalse(allow_redirects)
                self.assertEqual(referer, "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1")
                return self.mod.HttpResponse(200, DOWNLOAD_GATE_HTML, _headers("text/html; charset=UTF-8"))
            self.assertEqual(
                urllib.parse.parse_qs(data.decode("ascii")),
                {
                    "langcode": ["el"],
                    "uid": ["tt1480055"],
                    "output": ["game_of_thrones_-_01x01_-_winter_is_coming.hdtv.xvid-fever.srt"],
                    "dll": ["1"],
                },
            )
            return self.mod.HttpResponse(200, subtitle, _headers("application/octet-stream"))

        provider._http_fetch = stub
        result = provider.download(
            {
                "provider": "greeksubs",
                "schema": 1,
                "download_url": "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/QyjKcYY2K",
                "page_url": "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1",
                "filename": "game_of_thrones_-_01x01_-_winter_is_coming.hdtv.xvid-fever.srt",
            },
            {"alpha3": "ell", "alpha2": "el"},
            {},
        )

        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:02,000\nGreek line\n")
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_type"], "application/x-subrip")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())
        self.assertFalse(result["empty"])

    def test_download_rejects_missing_gate_form(self):
        provider = self.mod.GreekSubsProvider()
        provider._http_fetch = lambda *args, **kwargs: self.mod.HttpResponse(
            200, b"<html>expired token</html>", _headers("text/html")
        )

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "provider": "greeksubs",
                    "schema": 1,
                    "download_url": "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/QyjKcYY2K",
                    "page_url": "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1",
                },
                {"alpha3": "ell", "alpha2": "el"},
                {},
            )

    def test_download_refreshes_used_sec_code_from_matching_detail_page(self):
        provider = self.mod.GreekSubsProvider()
        page_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        stale_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/stale-token"
        fresh_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/dZCzW0PjQ"
        subtitle = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nGreek line\r\n"
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del timeout
            calls.append((url, data, referer, allow_redirects))
            if url == stale_url and data is None:
                # GreekSubs.net refuses a used or foreign-session token by redirecting home.
                return self.mod.HttpResponse(302, b"", _headers("text/html", location="https://greeksubs.net/"))
            if url == page_url and data is None:
                return self.mod.HttpResponse(200, EPISODE_HTML, _headers("text/html; charset=UTF-8"))
            if url == fresh_url and data is None:
                return self.mod.HttpResponse(200, subtitle, _headers("application/octet-stream", 'attachment; filename="got.srt"'))
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_fetch = stub
        result = provider.download(
            {
                "provider": "greeksubs",
                "schema": 1,
                "download_url": stale_url,
                "page_url": page_url,
                "subtitle_id": "kDCtQ-5a72ef1d3756e",
                "filename": "game-of-thrones.srt",
            },
            {"alpha3": "ell", "alpha2": "el"},
            {},
        )

        self.assertEqual([call[0] for call in calls], [stale_url, page_url, fresh_url])
        self.assertEqual(calls[0][2:], (page_url, False))
        self.assertIsNone(calls[1][2])
        self.assertEqual(calls[2][2:], (page_url, False))
        self.assertEqual(base64.b64decode(result["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nGreek line\n")

    def test_download_refreshes_expired_legacy_gate_from_matching_detail_page(self):
        provider = self.mod.GreekSubsProvider()
        page_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        stale_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/stale-token"
        fresh_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/dZCzW0PjQ"
        subtitle = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nGreek line\r\n"
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del timeout, allow_redirects
            calls.append((url, data, referer))
            if url == stale_url and data is None:
                return self.mod.HttpResponse(200, b"<html>expired token</html>", _headers("text/html"))
            if url == page_url and data is None:
                return self.mod.HttpResponse(200, EPISODE_HTML, _headers("text/html"))
            if url == fresh_url and data is None:
                return self.mod.HttpResponse(200, DOWNLOAD_GATE_HTML, _headers("text/html"))
            if url == fresh_url and data is not None:
                return self.mod.HttpResponse(200, subtitle, _headers("application/octet-stream"))
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_fetch = stub
        result = provider.download(
            {
                "provider": "greeksubs",
                "schema": 1,
                "download_url": stale_url,
                "page_url": page_url,
                "subtitle_id": "kDCtQ-5a72ef1d3756e",
                "filename": "game-of-thrones.srt",
            },
            {"alpha3": "ell", "alpha2": "el"},
            {},
        )

        self.assertEqual([call[0] for call in calls], [stale_url, page_url, fresh_url, fresh_url])
        self.assertEqual(calls[3][2], fresh_url)
        self.assertEqual(base64.b64decode(result["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nGreek line\n")

    def test_download_refreshes_the_token_when_the_legacy_post_is_refused(self):
        # A refused POST used to be followed to the home page, whose HTML came back as the subtitle.
        page_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        stale_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/stale-token"
        fresh_url = "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/dZCzW0PjQ"
        subtitle = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nGreek line\r\n"
        refusals = {
            "redirect": self.mod.HttpResponse(302, b"", _headers("text/html", location="https://greeksubs.net/")),
            "html page": self.mod.HttpResponse(200, b"<!DOCTYPE html><html>home</html>", _headers("text/html")),
        }
        for kind, refusal in refusals.items():
            with self.subTest(refusal=kind):
                provider = self.mod.GreekSubsProvider()
                calls = []

                def stub(url, data=None, timeout=20, referer=None, allow_redirects=True, refusal=refusal):
                    del timeout, referer
                    calls.append((url, data is not None, allow_redirects))
                    if data is None and url in (stale_url, fresh_url):
                        return self.mod.HttpResponse(200, DOWNLOAD_GATE_HTML, _headers("text/html"))
                    if data is None and url == page_url:
                        return self.mod.HttpResponse(200, EPISODE_HTML, _headers("text/html"))
                    if data is not None and url == stale_url:
                        return refusal
                    if data is not None and url == fresh_url:
                        return self.mod.HttpResponse(200, subtitle, _headers("application/octet-stream"))
                    raise AssertionError(f"unexpected URL: {url}")

                provider._http_fetch = stub
                result = provider.download(
                    {"download_url": stale_url, "page_url": page_url, "subtitle_id": "kDCtQ-5a72ef1d3756e", "filename": "got.srt"},
                    {"alpha3": "ell", "alpha2": "el"},
                    {},
                )

                self.assertEqual(
                    calls,
                    [(stale_url, False, False), (stale_url, True, False), (page_url, False, True), (fresh_url, False, False), (fresh_url, True, False)],
                )
                self.assertEqual(base64.b64decode(result["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nGreek line\n")

    def test_download_gives_up_when_refreshed_token_is_refused_too(self):
        provider = self.mod.GreekSubsProvider()
        page_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del data, timeout, referer, allow_redirects
            calls.append(url)
            if url == page_url:
                return self.mod.HttpResponse(200, EPISODE_HTML, _headers("text/html"))
            return self.mod.HttpResponse(302, b"", _headers("text/html", location="https://greeksubs.net/"))

        provider._http_fetch = stub
        with self.assertRaisesRegex(ValueError, "after a token refresh"):
            provider.download(
                {
                    "provider": "greeksubs",
                    "schema": 1,
                    "download_url": "https://greeksubs.net/dll/kDCtQ-5a72ef1d3756e/0/stale-token",
                    "page_url": page_url,
                    "subtitle_id": "kDCtQ-5a72ef1d3756e",
                },
                {"alpha3": "ell", "alpha2": "el"},
                {},
            )

        self.assertEqual(len(calls), 3)

    def test_expired_download_rejects_subtitle_id_missing_from_detail_page(self):
        provider = self.mod.GreekSubsProvider()
        page_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        stale_url = "https://greeksubs.net/dll/wrong-subtitle-id/0/stale-token"
        calls = []

        def stub(url, data=None, timeout=20, referer=None, allow_redirects=True):
            del data, timeout, referer, allow_redirects
            calls.append(url)
            if url == stale_url:
                return self.mod.HttpResponse(302, b"", _headers("text/html", location="https://greeksubs.net/"))
            if url == page_url:
                return self.mod.HttpResponse(200, EPISODE_HTML, _headers("text/html"))
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_fetch = stub
        with self.assertRaisesRegex(ValueError, "subtitle id"):
            provider.download(
                {
                    "provider": "greeksubs",
                    "schema": 1,
                    "download_url": stale_url,
                    "page_url": page_url,
                    "subtitle_id": "wrong-subtitle-id",
                },
                {"alpha3": "ell", "alpha2": "el"},
                {},
            )

        self.assertEqual(calls, [stale_url, page_url])


class GreekSubsGreekmtdbTests(unittest.TestCase):
    # GreekSubs.net files much of what it carries under its own catalogue,
    # /view/greekmtdb:<id>, which the IMDb lookup never reaches.
    MAMMA_ROMA_IMDB = "https://greeksubs.net/en/view/tt0056215"
    MAMMA_ROMA_SEARCH = "https://greeksubs.net/search/Mamma+Roma/all"
    MAMMA_ROMA_GREEKMTDB = "https://greeksubs.net/en/view/greekmtdb:157805"
    LOVE_LEGEND_SEARCH = "https://greeksubs.net/search/Love+Legend/all"
    LOVE_LEGEND_SERIES = "https://greeksubs.net/en/view/greekmtdb:343913"
    LOVE_LEGEND_E01 = (
        "https://greeksubs.net/en/view/greekmtdb:episode:763587/"
        "subtitle-for-love-legend-s01-episode-1-season-1-episode-1"
    )

    def setUp(self):
        self.mod = _load_provider_module()

    def _search(self, video, pages):
        provider = self.mod.GreekSubsProvider()
        requests = []

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            requests.append(url)
            if url not in pages:
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)
            return pages[url]

        provider._http_request = stub
        return provider.search(video, [{"alpha3": "ell", "alpha2": "el"}], {}), requests

    def test_parse_search_results_keeps_greekmtdb_title_pages_only(self):
        self.assertEqual(
            self.mod.parse_search_results(SEARCH_MAMMA_ROMA_HTML),
            [{"url": self.MAMMA_ROMA_GREEKMTDB, "title": "Mamma Roma", "year": 1962, "kind": "movie"}],
        )
        # The series card stays; its greekmtdb:episode card is reached through the series.
        self.assertEqual(
            self.mod.parse_search_results(SEARCH_LOVE_LEGEND_HTML),
            [{"url": self.LOVE_LEGEND_SERIES, "title": "Love Legend (S01)", "year": 2026, "kind": "series"}],
        )

    def test_movie_search_adds_the_greekmtdb_page_to_the_imdb_page(self):
        # Live: Mamma Roma's IMDb page lists two subtitles, and its greekmtdb page a third.
        results, requests = self._search(
            {"kind": "movie", "title": "Mamma Roma", "year": 1962, "imdb_id": "tt0056215"},
            {
                self.MAMMA_ROMA_IMDB: MOVIE_HTML,
                self.MAMMA_ROMA_SEARCH: SEARCH_MAMMA_ROMA_HTML,
                self.MAMMA_ROMA_GREEKMTDB: GREEKMTDB_MOVIE_HTML,
            },
        )

        self.assertEqual(requests, [self.MAMMA_ROMA_IMDB, self.MAMMA_ROMA_SEARCH, self.MAMMA_ROMA_GREEKMTDB])
        by_id = {result["provider_payload"]["subtitle_id"]: result for result in results}
        self.assertIn("Keylo-616ed4e09f037", by_id)
        greekmtdb = by_id["lLf9C-6b2421ead74ac"]
        self.assertEqual(greekmtdb["release_info"], "Mamma Roma (1962) ITALIAN 1080p WEBRip H265")
        self.assertEqual(greekmtdb["page_link"], self.MAMMA_ROMA_GREEKMTDB)
        self.assertEqual(
            greekmtdb["provider_payload"]["download_url"],
            "https://greeksubs.net/dll/lLf9C-6b2421ead74ac/0/eLYReRj85",
        )
        self.assertEqual(greekmtdb["display"]["uploader"], "Magico Team")
        self.assertEqual(greekmtdb["display"]["uploaded"], "Dec 17, 2026")
        self.assertEqual(greekmtdb["matches"][:2], ["title", "year"])

    def test_movie_search_finds_a_movie_filed_only_under_greekmtdb(self):
        # Live: Crossplot, Hands Across the Table and others answer 404 by IMDb id.
        results, requests = self._search(
            {"kind": "movie", "title": "Mamma Roma", "year": 1962, "imdb_id": "tt0056215"},
            {self.MAMMA_ROMA_SEARCH: SEARCH_MAMMA_ROMA_HTML, self.MAMMA_ROMA_GREEKMTDB: GREEKMTDB_MOVIE_HTML},
        )

        self.assertEqual(requests, [self.MAMMA_ROMA_IMDB, self.MAMMA_ROMA_SEARCH, self.MAMMA_ROMA_GREEKMTDB])
        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in results], ["lLf9C-6b2421ead74ac"])

    def test_movie_search_skips_a_greekmtdb_page_of_another_title_or_year(self):
        cases = {
            "another year": {"title": "Mamma Roma", "year": 1988},
            "another title": {"title": "Roma", "year": 1962},
        }
        for name, video in cases.items():
            with self.subTest(name):
                search_url = f"https://greeksubs.net/search/{video['title'].replace(' ', '+')}/all"
                results, requests = self._search(
                    {"kind": "movie", "imdb_id": "tt0056215", **video},
                    {search_url: SEARCH_MAMMA_ROMA_HTML, self.MAMMA_ROMA_GREEKMTDB: GREEKMTDB_MOVIE_HTML},
                )

                self.assertEqual(results, [])
                self.assertEqual(requests, [self.MAMMA_ROMA_IMDB, search_url])

    def test_movie_search_matches_an_alternative_title(self):
        results, requests = self._search(
            {
                "kind": "movie", "title": "Mamma Roma", "year": 1963, "imdb_id": "tt0056215",
                "alternative_titles": ["Mama Roma"],
            },
            {self.MAMMA_ROMA_SEARCH: SEARCH_MAMMA_ROMA_HTML, self.MAMMA_ROMA_GREEKMTDB: GREEKMTDB_MOVIE_HTML},
        )

        # A year off by one, as release and festival dates can be, still matches the page,
        # but it is no year match: the release says 1962.
        self.assertEqual(requests[-1], self.MAMMA_ROMA_GREEKMTDB)
        self.assertEqual(len(results), 1)
        self.assertNotIn("year", results[0]["matches"])
        self.assertNotIn("imdb_id", results[0]["matches"])

    def test_episode_search_finds_a_series_filed_only_under_greekmtdb(self):
        results, requests = self._search(
            {"kind": "episode", "series": "Love Legend", "year": 2026, "series_imdb_id": "tt38000000", "season": 1, "episode": 1},
            {
                self.LOVE_LEGEND_SEARCH: SEARCH_LOVE_LEGEND_HTML,
                self.LOVE_LEGEND_SERIES: GREEKMTDB_SERIES_HTML,
                self.LOVE_LEGEND_E01: GREEKMTDB_EPISODE_HTML,
            },
        )

        self.assertEqual(
            requests,
            ["https://greeksubs.net/en/view/tt38000000", self.LOVE_LEGEND_SEARCH, self.LOVE_LEGEND_SERIES, self.LOVE_LEGEND_E01],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["page_link"], self.LOVE_LEGEND_E01)
        self.assertEqual(results[0]["matches"][:4], ["series", "season", "episode", "year"])
        self.assertNotIn("series_imdb_id", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 1)

    def test_episode_search_skips_greekmtdb_when_the_imdb_series_has_the_episode(self):
        _results, requests = self._search(
            {"kind": "episode", "series": "Game of Thrones", "series_imdb_id": "tt0944947", "season": 1, "episode": 1},
            {
                "https://greeksubs.net/en/view/tt0944947": SERIES_HTML,
                "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1": EPISODE_HTML,
            },
        )

        self.assertEqual(len(requests), 2)

    def test_movie_search_without_an_imdb_id_finds_both_pages_by_title(self):
        results, requests = self._search(
            {"kind": "movie", "title": "Mamma Roma", "year": 1962},
            {
                self.MAMMA_ROMA_SEARCH: SEARCH_MAMMA_ROMA_HTML,
                self.MAMMA_ROMA_GREEKMTDB: GREEKMTDB_MOVIE_HTML,
                self.MAMMA_ROMA_IMDB: MOVIE_HTML,
            },
        )

        self.assertEqual(requests, [self.MAMMA_ROMA_SEARCH, self.MAMMA_ROMA_GREEKMTDB, self.MAMMA_ROMA_IMDB])
        self.assertEqual(len(results), 2)
        for result in results:
            # Found by title and year, not by IMDb id.
            self.assertEqual(result["matches"][:2], ["title", "year"])
            self.assertNotIn("imdb_id", result["matches"])

    def test_episode_search_without_an_imdb_id_finds_the_series_by_title(self):
        # Sonarr names a namesake with its year; the site search finds nothing for that.
        results, requests = self._search(
            {"kind": "episode", "series": "Love Legend (2026)", "year": 2026, "season": 1, "episode": 1},
            {
                self.LOVE_LEGEND_SEARCH: SEARCH_LOVE_LEGEND_HTML,
                self.LOVE_LEGEND_SERIES: GREEKMTDB_SERIES_HTML,
                self.LOVE_LEGEND_E01: GREEKMTDB_EPISODE_HTML,
            },
        )

        self.assertEqual(requests, [self.LOVE_LEGEND_SEARCH, self.LOVE_LEGEND_SERIES, self.LOVE_LEGEND_E01])
        self.assertEqual(len(results), 1)

    def test_video_names_drop_the_namesake_suffix_first(self):
        self.assertEqual(
            self.mod._video_names({"series": "Doctor Who (2005)", "alternative_series": ["Shameless (US)"]}, "series"),
            ["Doctor Who", "Doctor Who (2005)", "Shameless", "Shameless (US)"],
        )
        self.assertEqual(self.mod._video_names({"title": "Dune"}, "movie"), ["Dune"])

    def test_hearing_impaired_request_gets_only_tagged_releases(self):
        sdh_page = GREEKMTDB_MOVIE_HTML.replace(b"H265</td>", b"H265 SDH</td>")
        pages = {self.MAMMA_ROMA_IMDB: MOVIE_HTML, self.MAMMA_ROMA_SEARCH: SEARCH_MAMMA_ROMA_HTML, self.MAMMA_ROMA_GREEKMTDB: sdh_page}
        video = {"kind": "movie", "title": "Mamma Roma", "year": 1962, "imdb_id": "tt0056215"}
        provider = self.mod.GreekSubsProvider()
        provider._http_request = lambda url, data=None, timeout=20, referer=None: pages[url]

        hi_only = provider.search(video, [{"alpha3": "ell", "alpha2": "el", "hi": True}], {})
        both = provider.search(video, [{"alpha3": "ell", "alpha2": "el"}], {})

        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in hi_only], ["lLf9C-6b2421ead74ac"])
        self.assertTrue(hi_only[0]["hearing_impaired"])
        self.assertTrue(hi_only[0]["language"]["hi"])
        self.assertEqual(
            {r["provider_payload"]["subtitle_id"]: r["hearing_impaired"] for r in both},
            {"Keylo-616ed4e09f037": False, "lLf9C-6b2421ead74ac": True},
        )

    def test_an_episode_link_proves_season_and_episode_the_release_does_not_name(self):
        # Live releases: "Astrid et Raphaelle - Saison 7 Episode 5", "The Chosen: ... | Season 6 | Episode 5".
        video = {"kind": "episode", "series": "Astrid", "season": 7, "episode": 5}
        release = "Astrid et Raphaelle - Saison 7 Episode 5"

        self.assertEqual(self.mod._derive_matches(video, "", release), ["series"])
        self.assertEqual(
            self.mod._derive_matches(video, "", release, ["series_imdb_id", "season", "episode"]),
            ["series", "season", "episode", "series_imdb_id"],
        )

    def test_a_failed_title_search_keeps_the_imdb_page_results(self):
        provider = self.mod.GreekSubsProvider()

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            if url == self.MAMMA_ROMA_IMDB:
                return MOVIE_HTML
            raise urllib.error.HTTPError(url, 500, "error", {}, None)

        provider._http_request = stub
        results = provider.search(
            {"kind": "movie", "title": "Mamma Roma", "year": 1962, "imdb_id": "tt0056215"},
            [{"alpha3": "ell", "alpha2": "el"}],
            {},
        )

        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in results], ["Keylo-616ed4e09f037"])

    def test_a_failed_title_search_after_a_missing_episode_page_is_no_result(self):
        # The IMDb series page answered and links the episode, whose page is missing: that is
        # an empty result, as before, even when the title lookup then fails.
        provider = self.mod.GreekSubsProvider()
        episode_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            if url == "https://greeksubs.net/en/view/tt0944947":
                return SERIES_HTML
            code = 404 if url == episode_url else 500
            raise urllib.error.HTTPError(url, code, "error", {}, None)

        provider._http_request = stub
        video = {"kind": "episode", "series": "Game of Thrones", "series_imdb_id": "tt0944947", "season": 1, "episode": 1}

        self.assertEqual(provider.search(video, [{"alpha3": "ell", "alpha2": "el"}], {}), [])

    def test_a_failed_title_search_after_a_missing_series_page_still_fails(self):
        # The title lookup is then the only one left, so its failure is the search's.
        provider = self.mod.GreekSubsProvider()

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            code = 404 if url == "https://greeksubs.net/en/view/tt0944947" else 500
            raise urllib.error.HTTPError(url, code, "error", {}, None)

        provider._http_request = stub
        video = {"kind": "episode", "series": "Game of Thrones", "series_imdb_id": "tt0944947", "season": 1, "episode": 1}

        with self.assertRaises(urllib.error.HTTPError) as raised:
            provider.search(video, [{"alpha3": "ell", "alpha2": "el"}], {})
        raised.exception.close()
        self.assertEqual(raised.exception.code, 500)

    def test_search_query_spells_the_title_as_the_site_redirects_to(self):
        cases = {
            "Mamma Roma": "Mamma+Roma",
            "Mission: Impossible": "Mission:+Impossible",
            "Tom & Jerry": "Tom+&+Jerry",
            "Face/Off": "Face+Off",  # the site answers 404 for an encoded slash
            "Amélie": "Am%C3%A9lie",
        }
        for title, query in cases.items():
            with self.subTest(title=title):
                self.assertEqual(self.mod._search_query(title), query)

    def test_card_titles_compare_without_season_span_year_or_punctuation(self):
        cases = {
            "Love Legend (S01)": "love legend",
            "Abbott Elementary (έως S06E07)": "abbott elementary",
            "Black Mirror (S01 - S07)": "black mirror",
            "Dune (2021)": "dune",
            "Law &amp; Order: Toronto": "law and order toronto",
            "Amélie": "amelie",
        }
        for title, key in cases.items():
            with self.subTest(title=title):
                self.assertEqual(self.mod._title_key(self.mod._strip_title_suffix(title)), key)


class GreekSubsArchiveDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _download(self, body, payload=None):
        provider = self.mod.GreekSubsProvider()
        provider._http_fetch = lambda *args, **kwargs: self.mod.HttpResponse(
            200, body, _headers("application/zip", 'attachment; filename="pack.zip.zip"')
        )
        return provider.download(
            {"download_url": "https://greeksubs.net/dll/x/0/code", "page_url": "https://greeksubs.net/en/view/tt1", **(payload or {})},
            {"alpha3": "ell", "alpha2": "el"},
            {},
        )

    def test_download_hands_a_zip_to_the_host_with_the_episode(self):
        # GreekSubs.net serves its season packs as zips of every episode's subtitles.
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("Game.of.Thrones.S03E01.720p.HDTV.x264-EVOLVE.srt", "1\n")
            archive.writestr("Game.of.Thrones.S03E02.720p.HDTV.x264-IMMERSE.srt", "1\n")
        body = buffer.getvalue()

        result = self._download(body, {"season": 3, "episode": 2})

        self.assertEqual(
            result,
            {
                "archive_b64": base64.b64encode(body).decode("ascii"),
                "archive_sha256": hashlib.sha256(body).hexdigest(),
                "episode": 2,
            },
        )

    def test_download_hands_a_rar_to_the_host(self):
        body = b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32

        result = self._download(body)

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertIsNone(result["episode"])

    def test_download_hands_a_7z_archive_to_the_host(self):
        body = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32

        result = self._download(body, {"season": 1, "episode": 4})

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["episode"], 4)


def _headers(content_type, disposition=None, location=None):
    headers = {"Content-Type": content_type}
    if disposition:
        headers["Content-Disposition"] = disposition
    if location:
        headers["Location"] = location
    return headers


class _FakeResponse:
    def __init__(self, body):
        self._body = body
        self.headers = {}

    def getcode(self):
        return 200

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GreekSubsMissingTitleTests(unittest.TestCase):
    # GreekSubs answers 404 for a title or episode it does not carry.
    def setUp(self):
        self.mod = _load_provider_module()

    def _search(self, video, pages):
        provider = self.mod.GreekSubsProvider()
        requests = []

        def stub(url, data=None, timeout=20, referer=None):
            del data, timeout, referer
            requests.append(url)
            page = pages.get(url, 404)
            if isinstance(page, int):
                raise urllib.error.HTTPError(url, page, "error", {}, None)
            return page

        provider._http_request = stub
        return provider.search(video, [{"alpha3": "ell", "alpha2": "el"}], {}), requests

    def test_search_returns_nothing_for_a_movie_the_site_lacks(self):
        results, requests = self._search({"kind": "movie", "title": "Nonexistent", "imdb_id": "tt9999999"}, {})

        self.assertEqual(results, [])
        self.assertEqual(requests, ["https://greeksubs.net/en/view/tt9999999", "https://greeksubs.net/search/Nonexistent/all"])

    def test_search_returns_nothing_for_a_series_the_site_lacks(self):
        # The British Shameless, which GreekSubs does not carry.
        results, _requests = self._search(
            {"kind": "episode", "series": "Shameless", "series_imdb_id": "tt0377260", "season": 1, "episode": 1},
            {},
        )

        self.assertEqual(results, [])

    def test_search_returns_nothing_when_the_episode_page_is_missing(self):
        episode_url = "https://greeksubs.net/en/view/tt1480055/subtitle-for-game-of-thrones-winter-is-coming-season-1-episode-1"
        results, requests = self._search(
            {"kind": "episode", "series": "Game of Thrones", "series_imdb_id": "tt0944947", "season": 1, "episode": 1},
            {"https://greeksubs.net/en/view/tt0944947": SERIES_HTML},
        )

        self.assertEqual(results, [])
        self.assertEqual(
            requests,
            ["https://greeksubs.net/en/view/tt0944947", episode_url, "https://greeksubs.net/search/Game+of+Thrones/all"],
        )

    def test_search_returns_nothing_when_the_episode_fallback_page_is_missing(self):
        # S01E03 is not linked from the series page, so the episode's own IMDb page is tried.
        results, requests = self._search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "series_imdb_id": "tt0944947",
                "imdb_id": "tt1480057",
                "season": 1,
                "episode": 3,
            },
            {"https://greeksubs.net/en/view/tt0944947": SERIES_HTML},
        )

        self.assertEqual(results, [])
        self.assertEqual(requests[1], "https://greeksubs.net/en/view/tt1480057")

    def test_search_still_raises_other_http_errors(self):
        for code in (403, 500):
            with self.subTest(code=code):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    self._search(
                        {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
                        {"https://greeksubs.net/en/view/tt1160419": code},
                    )
                raised.exception.close()
                self.assertEqual(raised.exception.code, code)


class GreekSubsTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.slept = []
        self._real_sleep = self.mod.time.sleep
        self.mod.time.sleep = lambda seconds: self.slept.append(seconds)

    def tearDown(self):
        self.mod.time.sleep = self._real_sleep

    def _http_error(self, code, headers=None):
        return urllib.error.HTTPError(
            "https://greeksubs.net/x", code, "boom", headers or {}, None
        )

    def test_retries_on_url_error_then_succeeds(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            if len(attempts) < 3:
                raise urllib.error.URLError("connection reset")
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        self.assertEqual(provider._http_request("https://greeksubs.net/x"), b"ok")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(self.slept), 2)

    def test_retries_on_503_then_succeeds(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise self._http_error(503)
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        self.assertEqual(provider._http_request("https://greeksubs.net/x"), b"ok")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(self.slept), 1)

    def test_honors_retry_after_header_on_429(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise self._http_error(429, {"Retry-After": "5"})
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        self.assertEqual(provider._http_request("https://greeksubs.net/x"), b"ok")
        self.assertEqual(self.slept, [5.0])

    def test_timeout_is_retried(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError("timed out")
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        self.assertEqual(provider._http_request("https://greeksubs.net/x"), b"ok")
        self.assertEqual(len(attempts), 2)

    def test_does_not_retry_on_404(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            raise self._http_error(404)

        provider._opener.open = fake_open

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_request("https://greeksubs.net/x")
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.slept, [])

    def test_gives_up_after_max_attempts(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            raise urllib.error.URLError("dns failure")

        provider._opener.open = fake_open

        with self.assertRaises(urllib.error.URLError):
            provider._http_request("https://greeksubs.net/x")
        self.assertEqual(len(attempts), self.mod.HTTP_MAX_ATTEMPTS)
        self.assertEqual(len(self.slept), self.mod.HTTP_MAX_ATTEMPTS - 1)

    def test_gate_fetch_returns_redirect_unfollowed_without_retrying(self):
        provider = self.mod.GreekSubsProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(request.full_url)
            raise self._http_error(302, {"Location": "https://greeksubs.net/"})

        provider._no_redirect_opener.open = fake_open

        response = provider._http_fetch("https://greeksubs.net/dll/x/0/used", allow_redirects=False)
        self.assertEqual(
            (response.status, response.headers["Location"], response.body),
            (302, "https://greeksubs.net/", b""),
        )
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.slept, [])

    def test_no_redirect_opener_does_not_allow_redirects(self):
        provider = self.mod.GreekSubsProvider()
        handler = next(
            h for h in provider._no_redirect_opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        self.assertIsInstance(handler, self.mod._NoRedirectHandler)
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "Found", {}, "https://greeksubs.net/")
        )

    def test_http_fetch_rejects_non_greeksubs_urls(self):
        provider = self.mod.GreekSubsProvider()
        provider._opener.open = lambda req, timeout=None: self.fail("unexpected network call")
        for bad_url in (
            "http://greeksubs.net/en/view/tt1160419",
            "https://evil.example/en/view/tt1160419",
            "https://sub.greeksubs.net/en/view/tt1160419",
            "https://greeksubs.net:8443/en/view/tt1160419",
            "https://user:pass@greeksubs.net/en/view/tt1160419",
            "file:///etc/passwd",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaisesRegex(ValueError, "https://greeksubs.net"):
                    provider._http_fetch(bad_url)

    def test_download_rejects_off_origin_download_url_before_fetch(self):
        provider = self.mod.GreekSubsProvider()
        provider._http_fetch = lambda *args, **kwargs: self.fail("unexpected fetch")
        with self.assertRaisesRegex(ValueError, "https://greeksubs.net"):
            provider.download(
                {
                    "provider": "greeksubs",
                    "schema": 1,
                    "download_url": "https://evil.example/dll/abc/0/token",
                    "page_url": "https://greeksubs.net/en/view/tt1160419",
                },
                {"alpha3": "ell", "alpha2": "el"},
                {},
            )

    def test_opener_rejects_cross_host_and_http_redirects(self):
        provider = self.mod.GreekSubsProvider()
        handler = next(
            h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        self.assertIsInstance(handler, self.mod._GreekSubsRedirectHandler)
        req = urllib.request.Request("https://greeksubs.net/en/view/tt1160419")
        for bad_target in (
            "https://evil.example/steal",
            "http://greeksubs.net/en/view/tt1160419",
            "file:///etc/passwd",
            "//evil.example/path",
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaisesRegex(ValueError, "https://greeksubs.net"):
                    handler.redirect_request(req, None, 302, "Found", {}, bad_target)
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "/en/view/tt1160419/dune")
        self.assertEqual(redirected.full_url, "https://greeksubs.net/en/view/tt1160419/dune")

    def test_parse_episode_links_skips_off_origin_hrefs(self):
        html_body = (
            b'<a href="https://evil.example/en/view/tt1480055">Season 1 Episode 1</a>'
            b'<a href="javascript:alert(1)">Season 1 Episode 2</a>'
            b'<a href="/en/view/tt1480055/ep3">Season 1 Episode 3</a>'
        )
        episodes = self.mod.parse_episode_links(html_body)
        self.assertEqual(list(episodes.keys()), [(1, 3)])
        self.assertEqual(episodes[(1, 3)]["url"], "https://greeksubs.net/en/view/tt1480055/ep3")

    def test_http_fetch_bounds_response_size(self):
        provider = self.mod.GreekSubsProvider()

        class _BigOpener:
            def open(self, req, timeout=None):
                del req, timeout
                return _FakeResponse(b"x" * 64)

        orig_max = self.mod.MAX_RESPONSE_BYTES
        try:
            self.mod.MAX_RESPONSE_BYTES = 16
            provider._opener = _BigOpener()
            with self.assertRaisesRegex(ValueError, "exceeded"):
                provider._http_fetch("https://greeksubs.net/en/view/tt1160419")
        finally:
            self.mod.MAX_RESPONSE_BYTES = orig_max

    def test_title_lookup_fallback_closes_http_error_for_movie_and_episode(self):
        for kind, video, start_body in (
            ("movie", {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"}, b"<html>movie</html>"),
            (
                "episode",
                {"kind": "episode", "series": "Show", "series_imdb_id": "tt0944947", "season": 1, "episode": 1},
                b"<html>series</html>",
            ),
        ):
            with self.subTest(kind=kind):
                provider = self.mod.GreekSubsProvider()
                fp = io.BytesIO(b"server error")
                err = urllib.error.HTTPError("https://greeksubs.net/search/Show/all", 503, "Busy", {}, fp)

                def stub_view(url, referer=None):
                    del referer
                    if "/view/" in url:
                        return start_body
                    raise err

                provider._view_page = stub_view
                if kind == "movie":
                    pages = provider._movie_pages(video, "tt1160419", {})
                    self.assertEqual(len(pages), 1)
                else:
                    pages = provider._episode_pages(video, "tt0944947", {})
                    self.assertEqual(len(pages), 1)
                self.assertTrue(fp.closed)
