import base64
import hashlib
import importlib.util
import io
import json
import os
import unittest
from unittest.mock import patch
import urllib.error
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "animesubinfo"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "animesubinfo_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zip_body(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for filename, content in files.items():
            archive.writestr(filename, content)
    return buffer.getvalue()


KIMETSU_API = json.dumps(
    {
        "data": [
            {
                "id": 68055,
                "anime_id": 4659,
                "mal_id": 38000,
                "title": "Demon Slayer",
                "episode": 1,
                "is_special": False,
                "author": "Askara",
                "is_ai": False,
                "url": "https://animesub.info/anime/demon-slayer-tv/napisy/odc-1-askara",
                "download_url": "https://animesub.info/api/v1/subtitles/68055/download",
                "files": [
                    {
                        "id": 77001,
                        "filename": "[HorribleSubs] Kimetsu no Yaiba - 01.ass",
                        "release": "HorribleSubs",
                        "format": "ass",
                        "size": 11200,
                        "download_url": "https://animesub.info/api/v1/files/77001/download",
                    }
                ],
            },
            {
                "id": 68056,
                "anime_id": 4659,
                "mal_id": 38000,
                "title": "Demon Slayer",
                "episode": 1,
                "is_special": False,
                "author": "BotSubs",
                "is_ai": True,
                "url": "https://animesub.info/anime/demon-slayer-tv/napisy/odc-1-botsubs",
                "download_url": "https://animesub.info/api/v1/subtitles/68056/download",
                "files": [
                    {
                        "id": 77002,
                        "filename": "[SubsPlease] Kimetsu no Yaiba - 01.srt",
                        "release": "SubsPlease",
                        "format": "srt",
                        "size": 9800,
                        "download_url": "https://animesub.info/api/v1/files/77002/download",
                    },
                    {
                        "id": 77003,
                        "filename": "[Erai-raws] Kimetsu no Yaiba - 01.srt",
                        "release": "Erai-raws",
                        "format": "srt",
                        "size": 9900,
                        "download_url": "https://animesub.info/api/v1/files/77003/download",
                    },
                ],
            },
        ],
        "next_cursor": None,
        "truncated": False,
    }
).encode("utf-8")

AKIRA_API = json.dumps(
    {
        "data": [
            {
                "id": 2034,
                "anime_id": 153,
                "mal_id": 47,
                "title": "AKIRA (1988)",
                "episode": None,
                "is_special": True,
                "author": "Aleksander",
                "is_ai": False,
                "url": "https://animesub.info/anime/akira-film/napisy/special-aleksander",
                "download_url": "https://animesub.info/api/v1/subtitles/2034/download",
                "files": [
                    {
                        "id": 3001,
                        "filename": "Akira.1988.PL.srt",
                        "release": "BluRay",
                        "format": "srt",
                        "size": 45000,
                        "download_url": "https://animesub.info/api/v1/files/3001/download",
                    }
                ],
            }
        ],
        "next_cursor": None,
        "truncated": False,
    }
).encode("utf-8")


class AnimeSubInfoParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_extracts_json_api_metadata(self):
        rows = self.mod.parse_search_results(KIMETSU_API)

        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["subtitle_id"], "68055")
        self.assertEqual(first["title"], "Demon Slayer")
        self.assertEqual(first["episode"], 1)
        self.assertEqual(first["author"], "Askara")
        self.assertEqual(first["format"], "ass")
        self.assertFalse(first["is_ai"])
        self.assertEqual(first["download_url"], "https://animesub.info/api/v1/subtitles/68055/download")
        self.assertEqual(first["release_groups"], ["HorribleSubs"])
        self.assertEqual(rows[1]["release_groups"], ["SubsPlease", "Erai-raws"])
        self.assertTrue(rows[1]["is_ai"])

    def test_build_search_queries_handles_episodes_and_movies(self):
        episode = {
            "kind": "episode",
            "series": "Kimetsu no Yaiba",
            "season": 1,
            "episode": 1,
            "alternative_series": ["Demon Slayer", "Blade of Demon Destruction", "Ignored"],
        }
        movie = {"kind": "movie", "title": "Akira", "alternative_titles": ["AKIRA"]}

        ep_queries = self.mod.build_search_queries(episode)
        self.assertEqual(
            ep_queries,
            [
                {"q": "Kimetsu no Yaiba", "episode": 1, "limit": 50},
                {"q": "Demon Slayer", "episode": 1, "limit": 50},
                {"q": "Blade of Demon Destruction", "episode": 1, "limit": 50},
            ],
        )
        self.assertEqual(
            self.mod.build_search_queries(movie),
            [
                {"q": "Akira", "limit": 50},
                {"q": "AKIRA", "limit": 50},
            ],
        )

        later_season = {
            "kind": "episode",
            "series": "Shingeki no Kyojin",
            "season": 2,
            "episode": 1,
            "absolute_episode": 26,
            "alternative_series": ["Attack on Titan"],
        }
        self.assertEqual(
            self.mod.build_search_queries(later_season),
            [
                {"q": "Shingeki no Kyojin", "episode": 26, "limit": 50},
                {"q": "Attack on Titan", "episode": 26, "limit": 50},
                {"q": "Shingeki no Kyojin", "episode": 1, "limit": 50},
                {"q": "Attack on Titan", "episode": 1, "limit": 50},
            ],
        )


class AnimeSubInfoSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_uses_https_json_api_and_returns_candidates(self):
        provider = self.mod.AnimeSubInfoProvider()
        called = []

        def stub(url, timeout=15, accept="application/json", max_bytes=16 * 1024 * 1024):
            del timeout, accept, max_bytes
            called.append(url)
            parsed = urlsplit(url)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.hostname, "animesub.info")
            self.assertEqual(parsed.path, "/api/v1/subtitles")
            query = parse_qs(parsed.query)
            self.assertEqual(query["q"], ["Kimetsu no Yaiba"])
            self.assertEqual(query["episode"], ["1"])
            return KIMETSU_API

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Kimetsu no Yaiba",
                "season": 1,
                "episode": 1,
                "release_group": "HorribleSubs",
            },
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(len(called), 1)
        self.assertEqual(len(results), 2)
        first = results[0]
        self.assertEqual(first["provider"], "animesubinfo")
        self.assertEqual(first["language"], {"alpha3": "pol", "alpha2": "pl", "hi": False, "forced": False})
        self.assertIn("series", first["matches"])
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])
        self.assertIn("release_group", first["matches"])
        self.assertFalse(first["ai_translated"])
        self.assertTrue(results[1]["ai_translated"])
        self.assertEqual(first["provider_payload"]["subtitle_id"], "68055")
        self.assertEqual(
            first["provider_payload"]["download_url"],
            "https://animesub.info/api/v1/subtitles/68055/download",
        )

    def test_search_returns_movie_candidate_with_year_match(self):
        provider = self.mod.AnimeSubInfoProvider()
        provider._http_get = lambda url, **_k: AKIRA_API

        results = provider.search(
            {"kind": "movie", "title": "Akira", "year": 1988},
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertIn("movie", results[0]["matches"])
        self.assertEqual(results[0]["provider_payload"]["subtitle_id"], "2034")

    def test_search_rejects_unsupported_language_forced_only_or_media(self):
        provider = self.mod.AnimeSubInfoProvider()

        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Kimetsu no Yaiba", "season": 1, "episode": 1},
                [{"alpha3": "eng", "alpha2": "en"}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Kimetsu no Yaiba", "season": 1, "episode": 1},
                [{"alpha3": "pol", "alpha2": "pl", "forced": True}],
                {},
            ),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "series", "series": "Kimetsu no Yaiba"},
                [{"alpha3": "pol", "alpha2": "pl"}],
                {},
            ),
            [],
        )

    def test_search_prefers_absolute_episode_and_rejects_mismatched_season(self):
        provider = self.mod.AnimeSubInfoProvider()
        queried_episodes = []

        def stub_abs(url, **_k):
            ep = parse_qs(urlsplit(url).query).get("episode", [""])[0]
            queried_episodes.append(ep)
            if ep == "13":
                return json.dumps(
                    {
                        "data": [
                            {
                                "id": 90013,
                                "title": "Some Anime",
                                "episode": 13,
                                "is_special": False,
                                "author": "fansub",
                                "is_ai": False,
                                "download_url": "https://animesub.info/api/v1/subtitles/90013/download",
                                "files": [{"filename": "Some.Anime.13.ass", "format": "ass", "size": 2000}],
                            }
                        ]
                    }
                ).encode("utf-8")
            return json.dumps(
                {
                    "data": [
                        {
                            "id": 90001,
                            "title": "Some Anime",
                            "episode": 1,
                            "is_special": False,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/90001/download",
                            "files": [{"filename": "Some.Anime.01.ass", "format": "ass", "size": 2000}],
                        }
                    ]
                }
            ).encode("utf-8")

        provider._http_get = stub_abs
        results = provider.search(
            {"kind": "episode", "series": "Some Anime", "season": 2, "episode": 1, "absolute_episode": 13},
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(queried_episodes, ["13"])
        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in results], ["90013"])

        # When absolute_episode returns nothing, fall back to seasonal episode while excluding explicit Season 1 rows.
        queried_episodes.clear()

        def stub_fallback(url, **_k):
            ep = parse_qs(urlsplit(url).query).get("episode", [""])[0]
            queried_episodes.append(ep)
            if ep == "13":
                return b'{"data": []}'
            return json.dumps(
                {
                    "data": [
                        {
                            "id": 91001,
                            "title": "Some Anime Season 1",
                            "episode": 1,
                            "is_special": False,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/91001/download",
                            "files": [{"filename": "Some.Anime.S01E01.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 92001,
                            "title": "Some Anime 2nd Season",
                            "episode": 1,
                            "is_special": False,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/92001/download",
                            "files": [{"filename": "Some.Anime.S02E01.ass", "format": "ass", "size": 2000}],
                        },
                    ]
                }
            ).encode("utf-8")

        provider._http_get = stub_fallback
        fallback = provider.search(
            {"kind": "episode", "series": "Some Anime", "season": 2, "episode": 1, "absolute_episode": 13},
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(queried_episodes, ["13", "1"])
        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in fallback], ["92001"])

    def test_special_search_rejects_conflicting_episode_numbers_and_keeps_unnumbered_fallback(self):
        provider = self.mod.AnimeSubInfoProvider()
        queries = []

        def stub_conflicting_only(url, **_k):
            query = parse_qs(urlsplit(url).query)
            queries.append(query)
            if "episode" in query:
                return b'{"data": []}'
            return json.dumps(
                {
                    "data": [
                        {
                            "id": 80002,
                            "title": "Some Anime OVA",
                            "episode": 2,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80002/download",
                            "files": [{"filename": "Some.Anime.OVA.02.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 80003,
                            "title": "Some Anime Special",
                            "episode": None,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80003/download",
                            "files": [{"filename": "Some.Anime.S00E03.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 80006,
                            "title": "Some Anime OVA 2",
                            "episode": None,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80006/download",
                            "files": [{"filename": "Some.Anime.OVA.02.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 80004,
                            "title": "Some Anime Season 1",
                            "episode": 5,
                            "is_special": False,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80004/download",
                            "files": [{"filename": "Some.Anime.S01E05.ass", "format": "ass", "size": 2000}],
                        },
                    ]
                }
            ).encode("utf-8")

        provider._http_get = stub_conflicting_only
        video = {"kind": "episode", "series": "Some Anime", "season": 0, "episode": 5}
        rejected = provider.search(video, [{"alpha3": "pol", "alpha2": "pl"}], {"request_delay_ms": 0})
        self.assertEqual(rejected, [])
        self.assertEqual(len(queries), 2)

        def stub_with_unnumbered_and_matching(url, **_k):
            query = parse_qs(urlsplit(url).query)
            if "episode" in query:
                return b'{"data": []}'
            return json.dumps(
                {
                    "data": [
                        {
                            "id": 80002,
                            "title": "Some Anime OVA",
                            "episode": 2,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80002/download",
                            "files": [{"filename": "Some.Anime.OVA.02.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 80099,
                            "title": "Some Anime Special",
                            "episode": None,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80099/download",
                            "files": [{"filename": "Some.Anime.Special.ass", "format": "ass", "size": 2000}],
                        },
                        {
                            "id": 80005,
                            "title": "Some Anime OVA",
                            "episode": 5,
                            "is_special": True,
                            "author": "fansub",
                            "is_ai": False,
                            "download_url": "https://animesub.info/api/v1/subtitles/80005/download",
                            "files": [{"filename": "Some.Anime.OVA.05.ass", "format": "ass", "size": 2000}],
                        },
                    ]
                }
            ).encode("utf-8")

        provider._http_get = stub_with_unnumbered_and_matching
        matched = provider.search(video, [{"alpha3": "pol", "alpha2": "pl"}], {"request_delay_ms": 0})
        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in matched], ["80005", "80099"])
        self.assertEqual([r["provider_payload"]["episode"] for r in matched], [5, 5])

    def test_episode_pack_without_api_episode_matches_requested_episode_and_retains_payload(self):
        provider = self.mod.AnimeSubInfoProvider()
        pack_response = json.dumps(
            {
                "data": [
                    {
                        "id": 88001,
                        "title": "Some Anime",
                        "episode": None,
                        "is_special": False,
                        "author": "fansub",
                        "is_ai": False,
                        "download_url": "https://animesub.info/api/v1/subtitles/88001/download",
                        "files": [
                            {"filename": "Some.Anime.S01E01.ass", "format": "ass", "size": 2000},
                            {"filename": "Some.Anime.S01E02.ass", "format": "ass", "size": 2100},
                        ],
                    }
                ]
            }
        ).encode("utf-8")
        provider._http_get = lambda url, **_k: pack_response

        results_ep2 = provider.search(
            {"kind": "episode", "series": "Some Anime", "season": 1, "episode": 2},
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(len(results_ep2), 1)
        self.assertEqual(results_ep2[0]["provider_payload"]["subtitle_id"], "88001")
        self.assertEqual(results_ep2[0]["provider_payload"]["season"], 1)
        self.assertEqual(results_ep2[0]["provider_payload"]["episode"], 2)
        self.assertIn("episode", results_ep2[0]["matches"])

        selected = self.mod.select_subtitle_file(
            ["Some.Anime.S01E01.ass", "Some.Anime.S01E02.ass"],
            results_ep2[0]["provider_payload"],
        )
        self.assertEqual(selected, "Some.Anime.S01E02.ass")

        # Pack containing only S01E01 and S01E02 is still rejected when requesting S01E05.
        results_ep5 = provider.search(
            {"kind": "episode", "series": "Some Anime", "season": 1, "episode": 5},
            [{"alpha3": "pol", "alpha2": "pl"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(results_ep5, [])


class AnimeSubInfoDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_gets_api_url_and_returns_raw_zip_with_selected_member(self):
        provider = self.mod.AnimeSubInfoProvider()
        urls = []
        body = _zip_body(
            {
                "__MACOSX/._ep01.ass": b"junk",
                "[HorribleSubs] Kimetsu no Yaiba - 01.forced.ass": b"forced",
                "[HorribleSubs] Kimetsu no Yaiba - 01 [1080p].ass": b"[Script Info]\r\nTitle: ok\r\n",
            }
        )
        provider._http_get = lambda url, **_k: urls.append(url) or body

        result = provider.download(
            {
                "provider": "animesubinfo",
                "schema": 1,
                "subtitle_id": "68055",
                "download_url": "https://animesub.info/api/v1/subtitles/68055/download",
                "filename": "animesubinfo.68055.zip",
                "episode": 1,
            },
            {"alpha3": "pol", "alpha2": "pl"},
            {},
        )

        self.assertEqual(urls, ["https://animesub.info/api/v1/subtitles/68055/download"])
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["member"], "[HorribleSubs] Kimetsu no Yaiba - 01 [1080p].ass")
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_migrates_legacy_payload_to_https_api_endpoint(self):
        provider = self.mod.AnimeSubInfoProvider()
        urls = []
        provider._http_get = lambda url, **_k: urls.append(url) or b"1\r\n00:00:01,000 --> 00:00:02,000\r\nOK\r\n"

        result = provider.download(
            {
                "provider": "animesubinfo",
                "subtitle_id": "68055",
                "download_url": "http://animesub.info/sciagnij.php",
                "filename": "raw.srt",
            },
            {"alpha3": "pol", "alpha2": "pl"},
            {},
        )

        self.assertEqual(urls, ["https://animesub.info/api/v1/subtitles/68055/download"])
        self.assertEqual(base64.b64decode(result["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nOK\n")
        self.assertEqual(result["format"], "srt")
        self.assertNotIn("encoding", result)

    def test_download_rejects_empty_html_json_error_and_forced_only_zip(self):
        provider = self.mod.AnimeSubInfoProvider()
        payload = {
            "provider": "animesubinfo",
            "subtitle_id": "raw",
            "download_url": "https://animesub.info/api/v1/subtitles/raw/download",
            "filename": "raw.srt",
        }
        for bad in (
            b"   ",
            b"<html><body>Error</body></html>",
            b'{"message": "Not found"}',
            _zip_body({"Show.S01E01.forced.srt": b"forced"}),
        ):
            provider._http_get = lambda url, _b=bad, **_k: _b
            with self.assertRaises(ValueError):
                provider.download(payload, {"alpha3": "pol"}, {})

    def test_archive_rejects_wrong_episode_and_filters_forced_and_macosx(self):
        with self.assertRaises(ValueError):
            self.mod.select_subtitle_file(["Show.S01E02.srt"], {"episode": 1})
        with self.assertRaises(ValueError):
            self.mod.select_subtitle_file(["__MACOSX/._Show.S01E01.srt", "Show.S01E01.forced.srt"], {"episode": 1})
        selected = self.mod.select_subtitle_file(
            ["Show.S01E02.srt", "Show.S01E01.ass"],
            {"episode": 1},
        )
        self.assertEqual(selected, "Show.S01E01.ass")

    def test_parse_release_groups_extracts_synchro_groups_linearly(self):
        self.assertEqual(
            self.mod.parse_release_groups("Synchro do: [SubsPlease], [Erai-raws] (1080p)\nNotes"),
            ["SubsPlease", "Erai-raws"],
        )
        self.assertEqual(self.mod.parse_release_groups("Synchro" + (" " * 40000) + "\n"), [])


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


class _RecordingOpener:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = 0

    def open(self, request, timeout=None):
        del request, timeout
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResponse(outcome)


class AnimeSubInfoTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.sleeps = []
        self._orig_sleep = self.mod.time.sleep
        self.mod.time.sleep = lambda seconds: self.sleeps.append(seconds)
        self.addCleanup(self._restore_sleep)

    def _restore_sleep(self):
        self.mod.time.sleep = self._orig_sleep

    def _http_error(self, code, headers=None):
        error = urllib.error.HTTPError(
            "https://animesub.info/api/v1/subtitles", code, "boom", headers or {}, io.BytesIO(b"")
        )
        self.addCleanup(error.close)
        return error

    def test_get_retries_url_error_and_503_and_closes_http_errors(self):
        provider = self.mod.AnimeSubInfoProvider()
        err503 = self._http_error(503, {"Retry-After": "2"})
        provider._opener = _RecordingOpener(
            [urllib.error.URLError("reset"), err503, b'{"data": []}']
        )

        body = provider._http_get("https://animesub.info/api/v1/subtitles?q=akira")

        self.assertEqual(body, b'{"data": []}')
        self.assertEqual(provider._opener.calls, 3)
        self.assertEqual(self.sleeps, [0.5, 2.0])
        self.assertTrue(err503.fp.closed)

    def test_429_honors_retry_after_and_closes_error(self):
        provider = self.mod.AnimeSubInfoProvider()
        err429 = self._http_error(429, {"Retry-After": "3"})
        provider._opener = _RecordingOpener([err429, b'{"data": []}'])

        body = provider._http_get("https://animesub.info/api/v1/subtitles?q=akira")

        self.assertEqual(body, b'{"data": []}')
        self.assertEqual(self.sleeps, [3.0])
        self.assertTrue(err429.fp.closed)

    def test_404_is_not_retried_and_url_allowlist_and_max_bytes_enforced(self):
        provider = self.mod.AnimeSubInfoProvider()
        provider._opener = _RecordingOpener([self._http_error(404)])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_get("https://animesub.info/api/v1/subtitles")
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(provider._opener.calls, 1)

        with self.assertRaises(ValueError):
            provider._http_get("http://animesub.info/api/v1/subtitles")
        with self.assertRaises(ValueError):
            provider._http_get("https://evil.example/api/v1/subtitles")

        handler = self.mod._AnimeSubRedirectHandler()
        req = self.mod.urllib.request.Request("https://animesub.info/api/v1/subtitles")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

        provider._opener = _RecordingOpener([b"x" * 100])
        with self.assertRaisesRegex(ValueError, "size limit"):
            provider._http_get("https://animesub.info/api/v1/subtitles", max_bytes=32)

    def test_user_agent_defaults_to_provider_hub_and_honors_sz_env(self):
        self.assertEqual(self.mod.USER_AGENT, "BazarrProviderHub/1.0")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SZ_USER_AGENT", None)
            self.assertEqual(self.mod._headers()["User-Agent"], "BazarrProviderHub/1.0")
        with patch.dict(os.environ, {"SZ_USER_AGENT": ""}):
            self.assertEqual(self.mod._headers()["User-Agent"], "BazarrProviderHub/1.0")
        with patch.dict(os.environ, {"SZ_USER_AGENT": "Bazarr+/2.8.2"}):
            self.assertEqual(self.mod._headers()["User-Agent"], "Bazarr+/2.8.2")


if __name__ == "__main__":
    unittest.main()
