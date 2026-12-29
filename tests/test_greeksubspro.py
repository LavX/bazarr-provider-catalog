import base64
import hashlib
import importlib.util
import io
import json
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "greeksubspro"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "greeksubspro_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOVIE_HTML = (FIXTURE_DIR / "greeksubspro_movie_interstellar.html").read_bytes()
SEASON_HTML = (FIXTURE_DIR / "greeksubspro_season_stranger_things_s1.html").read_bytes()
MISSING_MOVIE_HTML = (FIXTURE_DIR / "greeksubspro_movie_missing.html").read_bytes()
LOGIN_HTML = (FIXTURE_DIR / "greeksubspro_login.html").read_bytes()
LOGIN_FAILED_HTML = (FIXTURE_DIR / "greeksubspro_login_failed.html").read_bytes()
LIVE_INTERSTELLAR = (FIXTURE_DIR / "greeksubspro_live_search_interstellar.json").read_bytes()
LIVE_STRANGER_THINGS = (FIXTURE_DIR / "greeksubspro_live_search_stranger_things.json").read_bytes()
LIVE_GLADIATOR = (FIXTURE_DIR / "greeksubspro_live_search_gladiator.json").read_bytes()
LIVE_TRON = (FIXTURE_DIR / "greeksubspro_live_search_tron.json").read_bytes()
SEARCH_PAGE_TRON = (FIXTURE_DIR / "greeksubspro_search_page_tron.html").read_bytes()

GREEK = {"alpha3": "ell", "alpha2": "el", "hi": False, "forced": False}
GREEK_HI = {"alpha3": "ell", "alpha2": "el", "hi": True, "forced": False}
CONFIG = {"username": "fixture-user", "password": "fixture-secret", "request_delay_ms": 0}
SRT = "1\n00:00:01,000 --> 00:00:02,000\nΚαλημέρα\n".encode()
INTERSTELLAR = {
    "kind": "movie",
    "title": "Interstellar",
    "year": 2014,
    "imdb_id": "tt0816692",
    "source": "Blu-ray",
    "resolution": "1080p",
}
STRANGER_THINGS_S01E03 = {
    "kind": "episode",
    "series": "Stranger Things",
    "year": 2016,
    "season": 1,
    "episode": 3,
    "source": "Blu-ray",
    "resolution": "1080p",
    "release_group": "SHORTBREHD",
}


def _live_url(query):
    return "https://greeksubs.pro/ajax/live_search.php?" + urllib.parse.urlencode({"query": query})


MOVIE_URL = "https://greeksubs.pro/movie_details.php?id=157336"
SEASON_URL = "https://greeksubs.pro/season_details.php?show_id=66732&season=1"
LOGIN_URL = "https://greeksubs.pro/login.php"


def _download_url(subtitle_id):
    return f"https://greeksubs.pro/download.php?id={subtitle_id}"


class _Route:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}


class _StubbedProvider:
    """A provider whose _http_fetch answers from a route table and records each call."""

    def __init__(self, mod, routes):
        self.mod = mod
        self.provider = mod.GreekSubsProProvider()
        self.routes = {key: list(value) if isinstance(value, list) else [value] for key, value in routes.items()}
        self.calls = []
        self.provider._http_fetch = self._fetch

    def _fetch(self, url, data=None, timeout=None, referer=None, allow_redirects=True, headers=None):
        method = "POST" if data is not None else "GET"
        self.calls.append({"method": method, "url": url, "data": data, "referer": referer, "headers": headers})
        key = (method, url)
        if key not in self.routes or not self.routes[key]:
            raise AssertionError(f"unexpected request: {method} {url}")
        queue = self.routes[key]
        route = queue.pop(0) if len(queue) > 1 else queue[0]
        return self.mod.HttpResponse(route.status, route.body, route.headers)

    def urls(self):
        return [(call["method"], call["url"]) for call in self.calls]


def _login_routes():
    return {
        ("GET", LOGIN_URL): _Route(body=LOGIN_HTML),
        ("POST", LOGIN_URL): _Route(status=302, headers={"Location": "index.php"}),
    }


def _subtitle_route(body=SRT, filename="show.s01e03.el.srt", content_type="application/x-subrip; charset=utf-8"):
    return _Route(
        body=body,
        headers={
            "Content-Type": content_type,
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


class GreekSubsProParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_movie_page_reads_rows_year_and_title(self):
        page = self.mod.parse_title_page(MOVIE_HTML)

        self.assertEqual(page["year"], 2014)
        self.assertEqual(page["page_title"], "Interstellar - Movie Subtitles")
        self.assertEqual([row["subtitle_id"] for row in page["rows"]], ["13264", "1705"])
        first = page["rows"][0]
        self.assertEqual(first["language"], "el")
        self.assertEqual(first["release_tag"], "YTS")
        self.assertEqual(
            first["original_name"], "Interstellar.2014.2160p.4K.BluRay.x265.10bit.AAC5.1-YTS.vtt"
        )
        self.assertEqual(first["uploader"], "tsatilas")
        self.assertIsNone(first["episode"])
        self.assertTrue(first["uploaded"])

    def test_parse_season_page_assigns_rows_to_their_episode_card(self):
        page = self.mod.parse_title_page(SEASON_HTML)

        rows = {row["subtitle_id"]: row for row in page["rows"]}
        self.assertEqual(len(rows), 16)
        self.assertEqual(sorted({row["episode"] for row in rows.values()}), list(range(1, 9)))
        self.assertEqual(rows["5372"]["episode"], 1)
        self.assertEqual(rows["5372"]["downloads"], 50)
        self.assertEqual(rows["5372"]["quality"], "1080p-bluray")
        self.assertEqual(rows["5372"]["uploader"], "tsatilas")
        self.assertEqual(rows["12949"]["episode"], 8)
        self.assertIsNone(page["year"])

    def test_download_button_icon_is_not_read_as_the_download_count(self):
        html = (
            '<div class="subtitle-item" data-subtitle-id="7">'
            '<span class="lang-flag" data-lang="el"></span>'
            '<p class="original-name">a.srt</p>'
            '<div class="subtitle-meta"><span><i class="fas fa-download"></i> 1,234</span></div>'
            '<div class="subtitle-actions"><a href="download.php?id=7" class="btn-download">'
            '<i class="fas fa-download"></i> Download 99</a></div></div>'
        )
        row = self.mod.parse_title_page(html)["rows"][0]

        self.assertEqual(row["downloads"], 1234)

    def test_stray_end_tags_and_void_elements_do_not_end_a_row_early(self):
        html = (
            '<div class="episode-card" id="episode-4"><br></span></p>'
            '<div class="subtitle-item" data-subtitle-id="9"><img src="x"><br>'
            '<span class="lang-flag" data-lang="el"></span></td>'
            '<p class="original-name">show.s01e04.srt</p></div></div>'
            '<div class="subtitle-item" data-subtitle-id="10">'
            '<span class="lang-flag" data-lang="el"></span></div>'
        )
        rows = self.mod.parse_title_page(html)["rows"]

        self.assertEqual([(row["subtitle_id"], row["episode"]) for row in rows], [("9", 4), ("10", None)])
        self.assertEqual(rows[0]["original_name"], "show.s01e04.srt")

    def test_parse_page_of_a_title_the_site_lacks_has_no_rows(self):
        self.assertEqual(self.mod.parse_title_page(MISSING_MOVIE_HTML)["rows"], [])

    def test_parse_live_search_normalizes_results(self):
        results = self.mod.parse_live_search(LIVE_GLADIATOR)

        self.assertEqual([item["id"] for item in results], [1499984, 558449, 98])
        self.assertEqual(results[2]["year"], 2000)
        self.assertEqual(self.mod.parse_live_search(LIVE_STRANGER_THINGS)[0]["type"], "tv_show")

    def test_parse_live_search_rejects_non_json_and_failures(self):
        with self.assertRaises(ValueError):
            self.mod.parse_live_search(b"<html>Just a moment...</html>")
        with self.assertRaises(ValueError):
            self.mod.parse_live_search(b'{"success": false, "error": "x"}')

    def test_pick_live_search_match_uses_kind_name_and_year(self):
        gladiator = self.mod.parse_live_search(LIVE_GLADIATOR)
        pick = self.mod.pick_live_search_match

        self.assertEqual(pick(gladiator, {"kind": "movie", "year": 2000}, ["Gladiator"])["id"], 98)
        self.assertEqual(pick(gladiator, {"kind": "movie", "year": 2001}, ["Gladiator"])["id"], 98)
        self.assertIsNone(pick(gladiator, {"kind": "movie", "year": 1984}, ["Gladiator"]))
        self.assertIsNone(pick(gladiator, {"kind": "episode", "year": 2000}, ["Gladiator"]))
        self.assertEqual(pick(gladiator, {"kind": "movie", "year": 2024}, ["Gladiator II"])["id"], 558449)

        shows = self.mod.parse_live_search(LIVE_STRANGER_THINGS)
        self.assertEqual(pick(shows, {"kind": "episode"}, ["Stranger Things"])["id"], 66732)
        self.assertEqual(pick(shows, {"kind": "episode", "year": 2019}, ["stranger things"])["id"], 66732)

    def test_pick_live_search_match_accepts_the_greek_title_and_needs_a_unique_match_without_year(self):
        results = [
            {"id": 1, "type": "movie", "title": "The Godfather", "title_el": "Ο Νονός", "year": 1972},
            {"id": 2, "type": "movie", "title": "Dune", "title_el": "Dune", "year": 1984},
            {"id": 3, "type": "movie", "title": "Dune", "title_el": "Dune", "year": 2021},
        ]
        pick = self.mod.pick_live_search_match

        self.assertEqual(pick(results, {"kind": "movie", "year": 1972}, ["Ο νονός"])["id"], 1)
        self.assertIsNone(pick(results, {"kind": "movie"}, ["Dune"]))
        self.assertEqual(pick(results, {"kind": "movie", "year": 2021}, ["Dune"])["id"], 3)

    def test_parse_csrf_token_reads_the_login_form(self):
        self.assertEqual(self.mod.parse_csrf_token(LOGIN_HTML), "0" * 64)
        self.assertEqual(self.mod.parse_csrf_token(b"<form></form>"), "")

    def test_season_episode_markers_ignore_codecs_and_read_multi_episode_tags(self):
        markers = self.mod._season_episode_markers

        self.assertEqual(markers("Stranger_Things-1x01-Chapter_One"), {(1, 1)})
        self.assertEqual(markers("Movie.2014.AAC5.1x264-YTS"), set())
        self.assertEqual(markers("Movie.1920x1080.x265"), set())
        self.assertEqual(markers("show.S02E03E04.1080p"), {(2, 3), (2, 4)})
        self.assertEqual(markers("show s01e10 web"), {(1, 10)})

    def test_hearing_impaired_is_read_from_standalone_file_name_tags(self):
        hi = self.mod.is_hearing_impaired

        self.assertTrue(hi({"original_name": "dig.2026.s01e02.1080p.web.h264-cakes.Hi.el.srt"}))
        self.assertTrue(hi({"original_name": "Show.S01E01.SDH.srt"}))
        self.assertFalse(hi({"original_name": "Show.S01E01.non-SDH.srt"}))
        self.assertFalse(hi({"original_name": "Highlander.1986.srt"}))
        self.assertFalse(hi({"original_name": ""}))

    def test_derive_matches_for_movie_and_episode(self):
        movie_row = {"original_name": "Interstellar.2014.1080p.BluRay.5.1.RARBG.vtt"}
        self.assertEqual(
            self.mod.derive_matches(INTERSTELLAR, movie_row, {"year": 2014}),
            ["title", "year", "source", "resolution"],
        )
        self.assertEqual(
            self.mod.derive_matches(dict(INTERSTELLAR, year=2015), {"original_name": "x.srt"}, {"year": 2014}),
            ["title"],
        )
        episode_row = {"original_name": "stranger things-s01e03 shortbrehd 1080p.bluray.srt"}
        self.assertEqual(
            self.mod.derive_matches(STRANGER_THINGS_S01E03, episode_row, {"year": None}),
            ["series", "season", "episode", "source", "resolution", "release_group"],
        )
        self.assertIn(
            "video_codec",
            self.mod.derive_matches(
                dict(INTERSTELLAR, video_codec="H.265"),
                {"original_name": "Interstellar.2014.2160p.x265.vtt"},
                {},
            ),
        )

    def test_derive_matches_reads_release_names_the_way_bazarr_reads_videos(self):
        # Bazarr+ takes video metadata from guessit, so its values are guessit's names.
        video = {
            "kind": "episode",
            "streaming_service": "Amazon Prime",
            "audio_codec": "Dolby Digital Plus",
            "video_codec": "H.264",
            "source": "Web",
            "release_group": "NTb",
        }
        row = {"original_name": "Show.S01E01.1080p.AMZN.WEB-DL.DDP5.1.H.264-NTb.srt"}

        matches = self.mod.derive_matches(video, row, {})

        for key in ("streaming_service", "audio_codec", "video_codec", "source", "release_group"):
            self.assertIn(key, matches)

    def test_release_group_is_not_read_from_part_of_a_word(self):
        video = {"kind": "movie", "release_group": "RAR"}

        self.assertNotIn(
            "release_group",
            self.mod.derive_matches(video, {"original_name": "Interstellar.2014.1080p.BluRay.RARBG.srt"}, {}),
        )

    def test_derive_matches_accepts_list_valued_metadata(self):
        video = dict(INTERSTELLAR, audio_codec=["DTS-HD", "MA"], source=["Blu-ray"])
        matches = self.mod.derive_matches(video, {"original_name": "Interstellar.BluRay.DTS-HD.MA.srt"}, {})

        self.assertIn("audio_codec", matches)
        self.assertIn("source", matches)

    def test_score_is_scaled_by_kind_and_ranks_release_fit(self):
        score = self.mod._score
        full_episode = ["series", "season", "episode", "year", "release_group", "source", "resolution"]
        partial_episode = ["series", "season", "episode", "year", "source"]

        self.assertGreater(score(full_episode, {}, "episode"), score(partial_episode, {}, "episode"))
        self.assertLess(score(full_episode, {}, "episode"), 100)
        self.assertEqual(score([], {}, "movie"), 40)
        self.assertEqual(score([], {"downloads": 10_000}, "movie"), 45)

    def test_extract_download_returns_subtitle_content(self):
        payload = self.mod.extract_download(SRT, {}, "a.el.srt", "application/x-subrip")

        self.assertEqual(base64.b64decode(payload["content_b64"]), SRT)
        self.assertEqual(payload["content_sha256"], hashlib.sha256(SRT).hexdigest())
        self.assertEqual(payload["format"], "srt")
        self.assertEqual(payload["content_type"], "application/x-subrip")
        self.assertFalse(payload["empty"])
        self.assertNotIn("encoding", payload)

    def test_extract_download_detects_format_from_type_or_content(self):
        vtt = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n"
        self.assertEqual(self.mod.extract_download(vtt, {}, "", "text/vtt")["format"], "vtt")
        self.assertEqual(self.mod.extract_download(vtt, {}, "", "")["format"], "vtt")
        self.assertEqual(self.mod.extract_download(SRT, {}, "", "application/octet-stream")["format"], "srt")
        # A stored name the site never serves does not decide the format; the content does.
        self.assertEqual(self.mod.extract_download(SRT, {"filename": "x.ass"}, "", "")["format"], "srt")

    def test_extract_download_rejects_an_archive(self):
        # download.php serves single .srt and .vtt files; an archive is not one.
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("show.s01e03.srt", SRT)

        with self.assertRaises(ValueError):
            self.mod.extract_download(buffer.getvalue(), {}, "", "application/zip")

    def test_extract_download_rejects_error_pages_and_empty_bodies(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"Subtitle not found in database", {}, "", "text/html; charset=UTF-8")
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"<!DOCTYPE html><html></html>", {}, "x.srt", "")
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"", {})
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"just some text", {}, "", "text/plain")


class GreekSubsProSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_movie_by_title_uses_live_search_then_the_movie_page(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Interstellar")): _Route(body=LIVE_INTERSTELLAR),
                ("GET", MOVIE_URL): _Route(body=MOVIE_HTML),
            },
        )

        results = stub.provider.search(INTERSTELLAR, [GREEK], dict(CONFIG))

        self.assertEqual(stub.urls(), [("GET", _live_url("Interstellar")), ("GET", MOVIE_URL)])
        self.assertEqual(stub.calls[0]["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["1705", "13264"])
        best = results[0]
        self.assertEqual(best["provider"], "greeksubspro")
        self.assertEqual(best["id"], "greeksubspro-1705")
        self.assertEqual(best["language"], GREEK)
        self.assertEqual(best["release_info"], "Interstellar.2014.1080p.BluRay.5.1.RARBG")
        self.assertEqual(best["filename"], "Interstellar.2014.1080p.BluRay.5.1.RARBG.vtt")
        self.assertEqual(best["matches"], ["title", "year", "source", "resolution"])
        self.assertEqual(best["page_link"], MOVIE_URL)
        self.assertEqual(
            best["provider_payload"],
            {
                "provider": "greeksubspro",
                "schema": 1,
                "subtitle_id": "1705",
                "page_url": MOVIE_URL,
                "filename": "Interstellar.2014.1080p.BluRay.5.1.RARBG.vtt",
                "season": None,
                "episode": None,
            },
        )
        serialized = json.dumps(results)
        self.assertNotIn(CONFIG["username"], serialized)
        self.assertNotIn(CONFIG["password"], serialized)

    def test_search_movie_by_tmdb_id_skips_live_search_and_takes_the_year_from_the_page(self):
        stub = _StubbedProvider(self.mod, {("GET", MOVIE_URL): _Route(body=MOVIE_HTML)})
        video = dict(INTERSTELLAR, title="Something Else", tmdb_id=157336)

        results = stub.provider.search(video, [GREEK], dict(CONFIG))

        self.assertEqual(stub.urls(), [("GET", MOVIE_URL)])
        self.assertTrue(all("year" in item["matches"] for item in results))

    def test_search_does_not_log_in(self):
        stub = _StubbedProvider(self.mod, {("GET", MOVIE_URL): _Route(body=MOVIE_HTML)})

        stub.provider.search(dict(INTERSTELLAR, tmdb_id=157336), [GREEK], dict(CONFIG))

        self.assertNotIn(("GET", LOGIN_URL), stub.urls())

    def test_search_movie_tries_alternative_titles_and_skips_mismatched_years(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Gladiator")): _Route(body=LIVE_GLADIATOR),
                ("GET", _live_url("Il gladiatore")): _Route(body=b'{"success":true,"results":[]}'),
            },
        )
        video = {"kind": "movie", "title": "Gladiator", "year": 1992, "alternative_titles": ["Il gladiatore"]}

        self.assertEqual(stub.provider.search(video, [GREEK], dict(CONFIG)), [])
        self.assertEqual(
            stub.urls(), [("GET", _live_url("Gladiator")), ("GET", _live_url("Il gladiatore"))]
        )

    def test_search_episode_keeps_only_that_episode_and_ranks_the_release_fit(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Stranger Things")): _Route(body=LIVE_STRANGER_THINGS),
                ("GET", SEASON_URL): _Route(body=SEASON_HTML),
            },
        )

        results = stub.provider.search(STRANGER_THINGS_S01E03, [GREEK], dict(CONFIG))

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["5374", "12954"])
        self.assertGreater(results[0]["score"], results[1]["score"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 3)
        self.assertIn("year", results[0]["matches"])

    def test_search_episode_by_series_tmdb_id_and_series_name_with_year_suffix(self):
        stub = _StubbedProvider(self.mod, {("GET", SEASON_URL): _Route(body=SEASON_HTML)})
        video = dict(STRANGER_THINGS_S01E03, series="Stranger Things (2016)", series_tmdb_id=66732, episode=8)

        results = stub.provider.search(video, [GREEK], dict(CONFIG))

        self.assertEqual(stub.urls(), [("GET", SEASON_URL)])
        self.assertEqual(sorted(item["provider_payload"]["subtitle_id"] for item in results), ["12949", "5379"])
        self.assertNotIn("year", results[0]["matches"])

    def test_search_episode_drops_rows_whose_name_points_at_another_episode(self):
        html = (
            b'<div class="episode-card" id="episode-2">'
            b'<div class="subtitle-item" data-subtitle-id="1"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">show.s01e02.srt</p></div>'
            b'<div class="subtitle-item" data-subtitle-id="2"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">show.s01e03.srt</p></div></div>'
        )
        url = "https://greeksubs.pro/season_details.php?show_id=5&season=1"
        stub = _StubbedProvider(self.mod, {("GET", url): _Route(body=html)})
        video = {"kind": "episode", "series": "Show", "season": 1, "episode": 2, "series_tmdb_id": 5}

        results = stub.provider.search(video, [GREEK], dict(CONFIG))

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["1"])

    def test_search_returns_nothing_for_a_season_the_site_redirects_away(self):
        url = "https://greeksubs.pro/season_details.php?show_id=66732&season=0"
        stub = _StubbedProvider(
            self.mod, {("GET", url): _Route(status=302, headers={"Location": "tv_shows.php"})}
        )
        video = dict(STRANGER_THINGS_S01E03, season=0, series_tmdb_id=66732)

        self.assertEqual(stub.provider.search(video, [GREEK], dict(CONFIG)), [])

    def test_search_returns_nothing_for_a_title_the_site_lacks(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Unknown Film")): _Route(body=b'{"success":true,"results":[]}'),
                ("GET", "https://greeksubs.pro/movie_details.php?id=999999999"): _Route(body=MISSING_MOVIE_HTML),
            },
        )

        self.assertEqual(
            stub.provider.search({"kind": "movie", "title": "Unknown Film", "year": 2020}, [GREEK], dict(CONFIG)),
            [],
        )
        self.assertEqual(
            stub.provider.search({"kind": "movie", "title": "X", "tmdb_id": 999999999}, [GREEK], dict(CONFIG)),
            [],
        )

    def test_search_lets_a_failed_live_search_raise(self):
        stub = _StubbedProvider(
            self.mod, {("GET", _live_url("Interstellar")): _Route(body=b"<html>blocked</html>")}
        )

        with self.assertRaises(ValueError):
            stub.provider.search(INTERSTELLAR, [GREEK], dict(CONFIG))

    def test_search_skips_other_languages_forced_and_unsupported_media_without_http(self):
        stub = _StubbedProvider(self.mod, {})
        provider = stub.provider

        self.assertEqual(provider.search(INTERSTELLAR, [{"alpha3": "eng", "alpha2": "en"}], CONFIG), [])
        self.assertEqual(provider.search(INTERSTELLAR, [dict(GREEK, forced=True)], CONFIG), [])
        self.assertEqual(provider.search({"kind": "other"}, [GREEK], CONFIG), [])
        self.assertEqual(provider.search({"kind": "episode", "series": "X"}, [GREEK], CONFIG), [])
        self.assertEqual(stub.calls, [])

    def test_search_requires_credentials(self):
        stub = _StubbedProvider(self.mod, {})

        for config in ({}, {"username": "u"}, {"password": "p"}, {"username": " ", "password": "p"}):
            with self.subTest(config=config), self.assertRaises(self.mod.ConfigurationError):
                stub.provider.search(INTERSTELLAR, [GREEK], config)

    def test_hearing_impaired_rows_are_flagged_and_alone_answer_an_hi_only_request(self):
        html = (
            b'<div class="episode-card" id="episode-2">'
            b'<div class="subtitle-item" data-subtitle-id="1"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">dig.s01e02.web.h264-cakes.Hi.el.srt</p></div>'
            b'<div class="subtitle-item" data-subtitle-id="2"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">dig.s01e02.web.h264-cakes.el.srt</p></div></div>'
        )
        url = "https://greeksubs.pro/season_details.php?show_id=290826&season=1"
        stub = _StubbedProvider(self.mod, {("GET", url): _Route(body=html)})
        video = {"kind": "episode", "series": "DIG", "season": 1, "episode": 2, "series_tmdb_id": 290826}

        found = stub.provider.search(video, [GREEK], CONFIG)
        normal = {item["provider_payload"]["subtitle_id"]: item for item in found}
        hi_only = stub.provider.search(video, [GREEK_HI], CONFIG)

        self.assertEqual(sorted(normal), ["1", "2"])
        self.assertTrue(normal["1"]["hearing_impaired"])
        self.assertTrue(normal["1"]["language"]["hi"])
        self.assertFalse(normal["2"]["hearing_impaired"])
        self.assertFalse(normal["2"]["language"]["hi"])
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in hi_only], ["1"])


class GreekSubsProDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.payload = {
            "provider": "greeksubspro",
            "subtitle_id": "5374",
            "page_url": SEASON_URL,
            "season": 1,
            "episode": 3,
        }

    def test_download_logs_in_then_returns_the_served_subtitle(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _subtitle_route()
        stub = _StubbedProvider(self.mod, routes)

        payload = stub.provider.download(self.payload, {"alpha3": "eng"}, dict(CONFIG))

        self.assertEqual(
            stub.urls(), [("GET", LOGIN_URL), ("POST", LOGIN_URL), ("GET", _download_url(5374))]
        )
        form = urllib.parse.parse_qs(stub.calls[1]["data"].decode("utf-8"))
        self.assertEqual(form["csrf_token"], ["0" * 64])
        self.assertEqual(form["username"], [CONFIG["username"]])
        self.assertEqual(form["password"], [CONFIG["password"]])
        self.assertEqual(stub.calls[2]["referer"], SEASON_URL)
        self.assertEqual(base64.b64decode(payload["content_b64"]), SRT)
        self.assertEqual(payload["format"], "srt")
        self.assertNotIn(CONFIG["password"], json.dumps(payload))

    def test_download_reuses_the_session_for_later_downloads(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _subtitle_route()
        routes[("GET", _download_url(5372))] = _subtitle_route(filename="x.vtt", content_type="text/vtt")
        stub = _StubbedProvider(self.mod, routes)

        stub.provider.download(self.payload, GREEK, dict(CONFIG))
        second = stub.provider.download(dict(self.payload, subtitle_id="5372"), GREEK, dict(CONFIG))

        self.assertEqual([url for method, url in stub.urls() if url == LOGIN_URL], [LOGIN_URL, LOGIN_URL])
        self.assertEqual(second["format"], "vtt")

    def test_changed_credentials_force_a_fresh_login(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _subtitle_route()
        stub = _StubbedProvider(self.mod, routes)

        stub.provider.download(self.payload, GREEK, dict(CONFIG))
        stub.provider.download(self.payload, GREEK, dict(CONFIG, password="changed"))

        self.assertEqual(sum(1 for method, url in stub.urls() if method == "POST"), 2)

    def test_download_logs_in_again_once_when_the_session_expired(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = [
            _Route(status=302, headers={"Location": "login.php?redirect=%2Fdownload.php%3Fid%3D5374"}),
            _subtitle_route(),
        ]
        stub = _StubbedProvider(self.mod, routes)
        stub.provider._login_key = self.mod._login_key(CONFIG)

        payload = stub.provider.download(self.payload, GREEK, dict(CONFIG))

        self.assertEqual(
            stub.urls(),
            [
                ("GET", _download_url(5374)),
                ("GET", LOGIN_URL),
                ("POST", LOGIN_URL),
                ("GET", _download_url(5374)),
            ],
        )
        self.assertEqual(base64.b64decode(payload["content_b64"]), SRT)

    def test_a_session_another_call_renewed_is_not_renewed_again(self):
        stub = _StubbedProvider(self.mod, _login_routes())
        provider = stub.provider

        first = provider._ensure_logged_in(dict(CONFIG))
        renewed = provider._ensure_logged_in(dict(CONFIG), expired_generation=first)
        again = provider._ensure_logged_in(dict(CONFIG), expired_generation=first)

        self.assertEqual((first, renewed, again), (1, 2, 2))
        self.assertEqual(sum(1 for method, url in stub.urls() if method == "POST"), 2)

    def test_concurrent_downloads_refused_together_renew_the_session_once(self):
        expired = _Route(status=302, headers={"Location": "login.php"})
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = [expired, expired, _subtitle_route()]
        stub = _StubbedProvider(self.mod, routes)
        stub.provider._ensure_logged_in(dict(CONFIG))
        fetch = stub.provider._http_fetch
        route_lock = threading.Lock()
        both_refused = threading.Barrier(2, timeout=5)

        def fetch_then_wait(url, *args, **kwargs):
            with route_lock:
                response = fetch(url, *args, **kwargs)
            if url == _download_url(5374) and response.status == 302:
                both_refused.wait()
            return response

        stub.provider._http_fetch = fetch_then_wait
        payloads = []

        def download():
            payloads.append(stub.provider.download(self.payload, GREEK, dict(CONFIG)))

        workers = [threading.Thread(target=download) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)

        self.assertEqual([payload["format"] for payload in payloads], ["srt", "srt"])
        # The first login, then one renewal for both refused downloads.
        self.assertEqual(sum(1 for method, url in stub.urls() if method == "POST"), 2)

    def test_download_gives_up_when_a_fresh_login_is_refused_too(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _Route(status=302, headers={"Location": "login.php"})
        stub = _StubbedProvider(self.mod, routes)

        with self.assertRaises(self.mod.AuthenticationError):
            stub.provider.download(self.payload, GREEK, dict(CONFIG))
        self.assertEqual(sum(1 for method, url in stub.urls() if method == "POST"), 2)

    def test_download_reports_rejected_credentials(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", LOGIN_URL): _Route(body=LOGIN_HTML),
                ("POST", LOGIN_URL): _Route(body=LOGIN_FAILED_HTML),
            },
        )

        with self.assertRaises(self.mod.AuthenticationError) as ctx:
            stub.provider.download(self.payload, GREEK, dict(CONFIG))
        self.assertNotIn(CONFIG["password"], str(ctx.exception))
        self.assertIsNone(stub.provider._login_key)

    def test_login_without_csrf_token_fails_loudly(self):
        stub = _StubbedProvider(self.mod, {("GET", LOGIN_URL): _Route(body=b"<html></html>")})

        with self.assertRaises(RuntimeError):
            stub.provider.download(self.payload, GREEK, dict(CONFIG))

    def test_download_rejects_a_missing_subtitle(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _Route(
            body=b"Subtitle not found in database", headers={"Content-Type": "text/html; charset=UTF-8"}
        )
        stub = _StubbedProvider(self.mod, routes)

        with self.assertRaises(ValueError):
            stub.provider.download(self.payload, GREEK, dict(CONFIG))

    def test_download_validates_payload_and_credentials_before_any_request(self):
        stub = _StubbedProvider(self.mod, {})

        for payload in ({}, {"subtitle_id": "../x"}, {"subtitle_id": "12a"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                stub.provider.download(payload, GREEK, dict(CONFIG))
        with self.assertRaises(self.mod.ConfigurationError):
            stub.provider.download(self.payload, GREEK, {})
        self.assertEqual(stub.calls, [])

    def test_download_ignores_a_foreign_page_url_as_referer(self):
        routes = _login_routes()
        routes[("GET", _download_url(5374))] = _subtitle_route()
        stub = _StubbedProvider(self.mod, routes)

        stub.provider.download(dict(self.payload, page_url="https://evil.example/x"), GREEK, dict(CONFIG))

        self.assertEqual(stub.calls[-1]["referer"], "https://greeksubs.pro/")


class _FakeResponse:
    def __init__(self, body, headers=None, url="https://greeksubs.pro/x"):
        self._body = body
        self.headers = _Headers(headers or {})
        self._url = url

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]

    def getcode(self):
        return 200

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Headers(dict):
    pass


class GreekSubsProHttpTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.slept = []
        self.closed = 0
        self._real_sleep = self.mod.time.sleep
        self.mod.time.sleep = lambda seconds: self.slept.append(seconds)

    def tearDown(self):
        self.mod.time.sleep = self._real_sleep

    def _http_error(self, code, headers=None):
        error = urllib.error.HTTPError("https://greeksubs.pro/x", code, "boom", headers or {}, io.BytesIO())
        original_close = error.close

        def close():
            self.closed += 1
            original_close()

        error.close = close
        return error

    def test_retries_on_url_error_503_and_timeout_then_succeeds(self):
        provider = self.mod.GreekSubsProProvider()
        failures = [urllib.error.URLError("reset"), self._http_error(503), TimeoutError("slow")]

        def fake_open(request, timeout=None):
            if failures:
                raise failures.pop(0)
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open
        provider_attempts = self.mod.HTTP_MAX_ATTEMPTS
        self.mod.HTTP_MAX_ATTEMPTS = 4
        try:
            self.assertEqual(provider._http_request("https://greeksubs.pro/x"), b"ok")
        finally:
            self.mod.HTTP_MAX_ATTEMPTS = provider_attempts
        self.assertEqual(len(self.slept), 3)

    def test_honors_retry_after_on_429(self):
        provider = self.mod.GreekSubsProProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(1)
            if len(attempts) == 1:
                raise self._http_error(429, {"Retry-After": "5"})
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        self.assertEqual(provider._http_request("https://greeksubs.pro/x"), b"ok")
        self.assertEqual(self.slept, [5.0])

    def test_does_not_retry_on_404_and_gives_up_after_max_attempts(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda request, timeout=None: (_ for _ in ()).throw(self._http_error(404))
        with self.assertRaises(urllib.error.HTTPError) as http_ctx:
            provider._http_request("https://greeksubs.pro/x")
        http_ctx.exception.close()
        self.assertEqual(self.slept, [])

        attempts = []

        def failing(request, timeout=None):
            attempts.append(1)
            raise urllib.error.URLError("dns")

        provider._opener.open = failing
        with self.assertRaises(self.mod.ServiceUnavailable) as ctx:
            provider._http_request("https://greeksubs.pro/x")
        self.assertEqual(len(attempts), self.mod.HTTP_MAX_ATTEMPTS)
        self.assertIsNone(ctx.exception.__cause__)

    def test_exhausted_429_is_throttling_and_exhausted_5xx_is_unavailability(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda request, timeout=None: (_ for _ in ()).throw(self._http_error(429))
        with self.assertRaises(self.mod.APIThrottled):
            provider._http_request("https://greeksubs.pro/x")

        provider._opener.open = lambda request, timeout=None: (_ for _ in ()).throw(self._http_error(502))
        with self.assertRaises(self.mod.ServiceUnavailable):
            provider._http_request("https://greeksubs.pro/x")

    def test_a_call_past_its_budget_raises_instead_of_waiting(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda request, timeout=None: _FakeResponse(b"ok")

    def test_http_fetch_rejects_oversized_response(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda request, timeout=None: _FakeResponse(b"x" * 64)
        orig_max = self.mod.MAX_RESPONSE_BYTES
        try:
            self.mod.MAX_RESPONSE_BYTES = 16
            with self.assertRaisesRegex(ValueError, "exceeded"):
                provider._http_fetch("https://greeksubs.pro/x")
        finally:
            self.mod.MAX_RESPONSE_BYTES = orig_max

        with provider._call():
            self.mod._DEADLINE.set(self.mod.time.monotonic() - 1)
            with self.assertRaises(self.mod.ServiceUnavailable):
                provider._http_request("https://greeksubs.pro/x")
        self.assertIsNone(provider._remaining())

    def test_each_thread_keeps_its_own_call_deadline(self):
        provider = self.mod.GreekSubsProProvider()
        seen = []

        with provider._call():
            worker = threading.Thread(target=lambda: seen.append(provider._remaining()))
            worker.start()
            worker.join()
            self.assertIsNotNone(provider._remaining())
        self.assertEqual(seen, [None])

    def test_request_timeout_is_capped_by_the_remaining_budget(self):
        provider = self.mod.GreekSubsProProvider()
        timeouts = []

        def fake_open(request, timeout=None):
            timeouts.append(timeout)
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open
        with provider._call():
            self.mod._DEADLINE.set(self.mod.time.monotonic() + 3)
            provider._http_request("https://greeksubs.pro/x")

        self.assertLessEqual(timeouts[0], 3)

    def test_retry_wait_longer_than_the_budget_raises(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda request, timeout=None: (_ for _ in ()).throw(
            self._http_error(429, {"Retry-After": "30"})
        )

        with provider._call():
            self.mod._DEADLINE.set(self.mod.time.monotonic() + 5)
            with self.assertRaises(self.mod.ServiceUnavailable):
                provider._http_request("https://greeksubs.pro/x")
        self.assertEqual(self.slept, [])

    def test_no_redirect_fetch_returns_the_redirect_without_following_or_retrying(self):
        provider = self.mod.GreekSubsProProvider()
        attempts = []

        def fake_open(request, timeout=None):
            attempts.append(request.full_url)
            raise self._http_error(302, {"Location": "login.php"})

        provider._no_redirect_opener.open = fake_open

        response = provider._http_fetch(_download_url(1), allow_redirects=False)

        self.assertEqual((response.status, response.header("location"), response.body), (302, "login.php", b""))
        self.assertEqual(self.closed, 1)
        self.assertTrue(self.mod._redirects_to_login(response))
        self.assertEqual(len(attempts), 1)
        handler = next(
            h for h in provider._no_redirect_opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://greeksubs.pro/"))

    def test_post_sends_form_headers_and_the_one_browser_identity(self):
        provider = self.mod.GreekSubsProProvider()
        seen = []

        def fake_open(request, timeout=None):
            seen.append(request)
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open

        provider._http_request(LOGIN_URL, b"a=1", referer=LOGIN_URL)

        headers = {key.lower(): value for key, value in seen[0].header_items()}
        self.assertEqual(headers["content-type"], "application/x-www-form-urlencoded")
        self.assertEqual(headers["origin"], "https://greeksubs.pro")
        self.assertEqual(headers["referer"], LOGIN_URL)
        self.assertEqual(headers["user-agent"], provider._user_agent)


class GreekSubsProTitleAndEpisodeTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_season_episode_markers_read_double_episodes_and_ranges(self):
        markers = self.mod._season_episode_markers

        self.assertEqual(markers("Terra_Nova_S01E01-E02__2011__1080p"), {(1, 1), (1, 2)})
        self.assertEqual(markers("show.S01E01-03.1080p"), {(1, 1), (1, 2), (1, 3)})
        self.assertEqual(markers("show.S01E05-720p.web"), {(1, 5)})
        self.assertEqual(markers("show.1x01-1x02.hdtv"), {(1, 1), (1, 2)})
        self.assertEqual(markers("show.1x01-02.hdtv"), {(1, 1), (1, 2)})
        self.assertEqual(markers("show.S01E01-E99"), {(1, 1), (1, 99)})

    def test_row_covers_episode_handles_double_episodes_and_misfiled_rows(self):
        covers = self.mod.row_covers_episode
        double = {"episode": 1, "original_name": "Terra_Nova_S01E01-E02.srt"}

        self.assertTrue(covers(double, 1, [1]))
        self.assertTrue(covers(double, 1, [2]))
        self.assertFalse(covers(double, 1, [3]))
        self.assertFalse(covers({"episode": 3, "original_name": "show.s01e02.srt"}, 1, [3]))
        self.assertTrue(covers({"episode": 3, "original_name": "show.web.srt"}, 1, [3]))
        self.assertFalse(covers({"episode": 3, "original_name": "show.web.srt"}, 1, [4]))
        self.assertTrue(covers({"episode": 1, "original_name": "show.s01e01.srt"}, 1, [1, 2]))

    def test_search_returns_a_double_episode_for_its_second_episode_and_multi_episode_videos(self):
        html = (
            b'<div class="episode-card" id="episode-1">'
            b'<div class="subtitle-item" data-subtitle-id="1"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">Terra_Nova_S01E01-E02__2011__1080p.srt</p></div></div>'
            b'<div class="episode-card" id="episode-2"></div>'
            b'<div class="episode-card" id="episode-3">'
            b'<div class="subtitle-item" data-subtitle-id="3"><span class="lang-flag" data-lang="el"></span>'
            b'<p class="original-name">Terra_Nova_S01E03.srt</p></div></div>'
        )
        url = "https://greeksubs.pro/season_details.php?show_id=32754&season=1"
        stub = _StubbedProvider(self.mod, {("GET", url): _Route(body=html)})
        base = {"kind": "episode", "series": "Terra Nova", "season": 1, "series_tmdb_id": 32754}

        second = stub.provider.search(dict(base, episode=2), [GREEK], CONFIG)
        both = stub.provider.search(dict(base, episode=[1, 2]), [GREEK], CONFIG)

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in second], ["1"])
        self.assertEqual(second[0]["provider_payload"]["episode"], 2)
        self.assertIn("episode", second[0]["matches"])
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in both], ["1"])
        self.assertEqual(stub.provider.search(dict(base, episode=[1, "x"]), [GREEK], CONFIG), [])

    def test_names_drop_trailing_year_and_country_qualifiers(self):
        self.assertEqual(self.mod._strip_qualifiers("Shameless (US) (2011)"), "Shameless")
        self.assertEqual(self.mod._strip_qualifiers("(500) Days of Summer"), "(500) Days of Summer")
        self.assertEqual(self.mod._normalize_name("The Office (US)"), "the office")
        self.assertEqual(self.mod._normalize_name("Superman & Lois"), "superman and lois")
        self.assertEqual(
            self.mod._search_names(
                {"kind": "episode", "series": "Doctor Who (2023)", "alternative_series": ["Doctor Who"]}
            ),
            ["Doctor Who"],
        )

    def test_video_year_falls_back_to_the_name_suffix(self):
        year = self.mod._video_year

        self.assertEqual(year({"kind": "episode", "series": "Doctor Who (2023)"}), 2023)
        self.assertEqual(year({"kind": "episode", "series": "Doctor Who (2023)", "year": 2024}), 2024)
        self.assertIsNone(year({"kind": "movie", "title": "Tron"}))

    def test_parse_search_page_reads_every_card(self):
        results = self.mod.parse_search_page(SEARCH_PAGE_TRON)

        self.assertEqual(len(results), 11)
        self.assertEqual(results[-1], {"id": 97, "type": "movie", "title": "Tron", "title_el": "", "year": 1982})
        self.assertIn(
            {
                "id": 2900,
                "type": "movie",
                "title": "The Astronaut's Wife",
                "title_el": "Η Γυναίκα του Αστροναύτη",
                "year": 1999,
            },
            results,
        )

    def test_a_title_past_the_live_search_limit_is_found_on_the_search_page(self):
        search_url = "https://greeksubs.pro/search.php?q=Tron"
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Tron")): _Route(body=LIVE_TRON),
                ("GET", search_url): _Route(body=SEARCH_PAGE_TRON),
                ("GET", "https://greeksubs.pro/movie_details.php?id=97"): _Route(body=MISSING_MOVIE_HTML),
            },
        )

        stub.provider.search({"kind": "movie", "title": "Tron", "year": 1982}, [GREEK], CONFIG)

        self.assertEqual(
            stub.urls(),
            [
                ("GET", _live_url("Tron")),
                ("GET", search_url),
                ("GET", "https://greeksubs.pro/movie_details.php?id=97"),
            ],
        )

    def test_search_page_is_skipped_when_the_live_search_was_not_full(self):
        stub = _StubbedProvider(self.mod, {("GET", _live_url("Gladiator")): _Route(body=LIVE_GLADIATOR)})

        video = {"kind": "movie", "title": "Gladiator", "year": 1984}
        self.assertEqual(stub.provider.search(video, [GREEK], CONFIG), [])
        self.assertEqual(stub.urls(), [("GET", _live_url("Gladiator"))])

    def test_search_pages_stop_once_their_years_are_older_than_the_video(self):
        def page(year, first_id):
            cards = "".join(
                f'<a href="movie_details.php?id={first_id + n}" class="card-link"><h3>Love {n}</h3>'
                f'<span class="year">{year}</span></a>'
                for n in range(25)
            )
            return cards.encode("utf-8")

        full_live = json.dumps(
            {
                "success": True,
                "results": [
                    {"id": n, "type": "movie", "title": f"Love {n}", "date": "2026-01-01"} for n in range(1, 11)
                ],
            }
        ).encode("utf-8")
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", _live_url("Love")): _Route(body=full_live),
                ("GET", "https://greeksubs.pro/search.php?q=Love"): _Route(body=page(2025, 100)),
                ("GET", "https://greeksubs.pro/search.php?q=Love&page=2"): _Route(body=page(2019, 200)),
            },
        )

        self.assertEqual(stub.provider.search({"kind": "movie", "title": "Love", "year": 2022}, [GREEK], CONFIG), [])
        self.assertEqual(len(stub.calls), 3)

    def test_rejected_credentials_raise_the_mapped_authentication_error(self):
        stub = _StubbedProvider(
            self.mod,
            {
                ("GET", LOGIN_URL): _Route(body=LOGIN_HTML),
                ("POST", LOGIN_URL): _Route(body=LOGIN_FAILED_HTML),
            },
        )

        with self.assertRaises(self.mod.AuthenticationError):
            stub.provider.download({"subtitle_id": "1"}, GREEK, dict(CONFIG))

    def test_http_fetch_rejects_non_greeksubspro_urls(self):
        provider = self.mod.GreekSubsProProvider()
        provider._opener.open = lambda req, timeout=None: self.fail("unexpected network call")
        for bad_url in (
            "http://greeksubs.pro/search.php?q=test",
            "https://evil.example/search.php?q=test",
            "https://sub.greeksubs.pro/search.php?q=test",
            "https://greeksubs.pro:8443/search.php?q=test",
            "https://user:pass@greeksubs.pro/login.php",
            "file:///etc/passwd",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaisesRegex(ValueError, "https://greeksubs.pro"):
                    provider._http_fetch(bad_url)

    def test_opener_rejects_cross_host_and_http_redirects(self):
        provider = self.mod.GreekSubsProProvider()
        handler = next(
            h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        self.assertIsInstance(handler, self.mod._GreekSubsProRedirectHandler)
        req = urllib.request.Request("https://greeksubs.pro/login.php")
        for bad_target in (
            "https://evil.example/steal",
            "http://greeksubs.pro/login.php",
            "file:///etc/passwd",
            "//evil.example/path",
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaisesRegex(ValueError, "https://greeksubs.pro"):
                    handler.redirect_request(req, None, 302, "Found", {}, bad_target)
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "/movie_details.php?id=42")
        self.assertEqual(redirected.full_url, "https://greeksubs.pro/movie_details.php?id=42")


if __name__ == "__main__":
    unittest.main()
