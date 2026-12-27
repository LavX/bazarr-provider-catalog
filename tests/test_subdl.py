import base64
import hashlib
import http.client
import importlib.util
import io
import json
import threading
import time
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import call, patch


ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subdl"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "subdl_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _route_downloads_through_urlopen(testcase, module):
    # Byte downloads and API calls use their own openers so redirects can be checked.
    # Tests stub urllib.request.urlopen, so send those openers' requests there as well.
    opener = type("Opener", (), {})()
    opener.open = lambda request, timeout=None: module.urllib.request.urlopen(request, timeout=timeout)
    for attr in ("_download_opener", "_api_opener"):
        patcher = patch.object(module, attr, lambda: opener)
        patcher.start()
        testcase.addCleanup(patcher.stop)


def _subdl_response(*items):
    return {
        "status": True,
        "results": [
            {
                "imdb_id": "tt0944947",
                "tmdb_id": 1399,
                "type": "tv",
                "name": "Game of Thrones",
                "sd_id": 12345,
                "year": 2011,
            }
        ],
        "subtitles": list(items),
    }


def _zip_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return output.getvalue()


class SubDLLanguageTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_language_codes_include_regional_and_script_variants(self):
        codes = self.mod.language_codes(
            [
                {"alpha3": "eng"},
                {"alpha3": "por", "country": "BR"},
                {"alpha3": "zho", "script": "Hant"},
            ]
        )

        self.assertEqual(codes, ["BR_PT", "EN", "ZH_BG"])

    def test_unsupported_language_is_ignored(self):
        codes = self.mod.language_codes([{"alpha3": "eng"}, {"alpha3": "xxx"}])

        self.assertEqual(codes, ["EN"])

    def test_regional_request_uses_country_alpha2(self):
        # Bazarr carries Brazilian Portuguese as alpha3 "por" + country_alpha2 "BR".
        # The mapper must read country_alpha2 so SubDL is queried with BR_PT, not generic PT.
        codes = self.mod.language_codes([{"alpha3": "por", "country_alpha2": "BR"}])

        self.assertEqual(codes, ["BR_PT"])

    def test_new_subdl_language_codes_are_searchable(self):
        languages = [
            {"alpha3": code}
            for code in ("hye", "kaz", "kir", "khm", "kan", "mon", "eus", "glg", "gle", "jav", "sun")
        ]

        self.assertEqual(
            self.mod.language_codes(languages),
            ["EU", "GA", "GL", "HY", "JV", "KK", "KM", "KN", "KY", "MN", "SU"],
        )

    def test_traditional_chinese_country_and_script_aliases_use_big5_code(self):
        self.assertEqual(
            self.mod.language_codes(
                [
                    {"alpha3": "zho", "country_alpha2": "TW"},
                    {"alpha3": "zho", "script": "Hant"},
                ]
            ),
            ["ZH_BG"],
        )


class SubDLQueryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_episode_request_prefers_imdb_and_keeps_api_flags(self):
        requests = self.mod.build_search_requests(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "season": 1,
                "episode": 1,
                "series_imdb_id": "tt0944947",
            },
            [{"alpha3": "eng"}],
            "test-key",
            anime_mode=False,
        )

        self.assertEqual([item[0] for item in requests], ["primary"])
        params = requests[0][1]
        self.assertEqual(params["api_key"], "test-key")
        self.assertEqual(params["imdb_id"], "tt0944947")
        self.assertNotIn("film_name", params)
        self.assertEqual(params["season_number"], 1)
        self.assertEqual(params["episode_number"], 1)
        self.assertEqual(params["type"], "tv")
        self.assertEqual(params["languages"], "EN")
        self.assertEqual(params["subs_per_page"], 30)
        self.assertEqual(params["comment"], 1)
        self.assertEqual(params["releases"], 1)
        self.assertEqual(params["bazarr"], 1)
        self.assertEqual(params["client"], "bazarr")
        self.assertEqual(params["unpack"], 1)

    def test_anime_mode_adds_absolute_episode_and_season_only_requests(self):
        requests = self.mod.build_search_requests(
            {
                "kind": "episode",
                "series": "One Piece",
                "season": 11,
                "episode": 1,
                "absolute_episode": 264,
            },
            [{"alpha3": "eng"}],
            "test-key",
            anime_mode=True,
        )

        labels = [item[0] for item in requests]
        self.assertEqual(labels, ["primary", "absolute", "season"])
        absolute = requests[1][1]
        self.assertEqual(absolute["episode_number"], 264)
        self.assertNotIn("season_number", absolute)
        season = requests[2][1]
        self.assertEqual(season["season_number"], 11)
        self.assertNotIn("episode_number", season)


class SubDLProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_api_key(self):
        provider = self.mod.SubDLProvider()

        with self.assertRaisesRegex(ValueError, "api_key"):
            provider.search(
                {"kind": "movie", "title": "Inception"},
                [{"alpha3": "eng"}],
                {},
            )

    def test_movie_search_retries_with_tmdb_when_primary_is_empty(self):
        provider = self.mod.SubDLProvider()
        calls = []
        movie_item = {
            "language": "EN",
            "name": "inception.2010.1080p.bluray.zip",
            "url": "/subtitle/3197651-3213944.zip",
            "subtitlePage": "/en/subtitle/sd123/inception",
            "release_name": "Inception 2010 1080p BluRay",
            "releases": ["Inception.2010.1080p.BluRay.x264"],
            "author": "subdl-user",
            "comment": "clean sync",
            "hi": False,
        }
        responses = [
            {"status": False, "error": "can't find movie or tv"},
            _subdl_response(movie_item),
        ]

        def stub(params):
            calls.append(dict(params))
            return responses.pop(0)

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Inception",
                "year": 2010,
                "imdb_id": "tt1375666",
                "tmdb_id": 27205,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(calls[0]["imdb_id"], "tt1375666")
        self.assertNotIn("tmdb_id", calls[0])
        self.assertEqual(calls[1]["tmdb_id"], 27205)
        self.assertNotIn("imdb_id", calls[1])
        self.assertNotIn("film_name", calls[1])
        first = results[0]
        self.assertEqual(first["provider"], "subdl")
        self.assertEqual(first["language"]["alpha3"], "eng")
        self.assertEqual(first["provider_payload"]["download_url"], "/subtitle/3197651-3213944.zip")
        self.assertIn("imdb_id", first["matches"])
        self.assertIn("title", first["matches"])

    def test_episode_search_accepts_packs_outside_anime_mode(self):
        provider = self.mod.SubDLProvider()
        pack_item = {
            "language": "EN",
            "name": "game.of.thrones.s01.pack.zip",
            "url": "/subtitle/pack.zip",
            "subtitlePage": "/en/subtitle/sd999/game-of-thrones",
            "release_name": "Game of Thrones S01 Pack",
            "releases": ["Game.of.Thrones.S01.1080p.BluRay"],
            "season": 1,
            "episode": 1,
            "episode_from": 1,
            "episode_end": 10,
            "hi": False,
        }

        provider._http_get_json = lambda params: _subdl_response(pack_item)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "season": 1,
                "episode": 5,
                "series_imdb_id": "tt0944947",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key", "anime_mode": False},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 5)
        self.assertTrue(results[0]["provider_payload"]["is_pack"])

    def test_empty_unpack_files_falls_back_to_pack_range(self):
        provider = self.mod.SubDLProvider()
        pack = {
            "language": "EN",
            "name": "show.s01.zip",
            "url": "/subtitle/season-1.zip",
            "season": 1,
            "full_season": True,
            "episode_from": 1,
            "episode_end": 10,
            "unpack_files": [],
            "hi": False,
        }
        provider._http_get_json = lambda params: _subdl_response(pack)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 5},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual([item["id"] for item in results], ["show.s01.zip"])

    def test_episode_search_rejects_pack_from_another_season(self):
        provider = self.mod.SubDLProvider()
        pack_item = {
            "language": "EN",
            "name": "show.s02.pack.zip",
            "url": "/subtitle/pack.zip",
            "release_name": "Show S02 Pack",
            "season": 2,
            "episode_from": 1,
            "episode_end": 10,
            "hi": False,
        }
        provider._http_get_json = lambda params: _subdl_response(pack_item)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 5},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])

    def test_full_season_pack_requires_matching_child_when_unpack_files_are_listed(self):
        provider = self.mod.SubDLProvider()
        pack_item = {
            "language": "EN",
            "name": "show.s01.full.season.zip",
            "url": "/subtitle/season-pack.zip",
            "release_name": "Show S01 Full Season",
            "season": 1,
            "full_season": True,
            "unpack_files": [
                {
                    "file_n_id": "episode-2",
                    "name": "Show.S01E02.srt",
                    "season": 1,
                    "episode": 2,
                    "language": "EN",
                    "hi": False,
                    "url": "/subtitle/episode-2.srt",
                }
            ],
            "hi": False,
        }
        provider._http_get_json = lambda params: _subdl_response(pack_item)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 5},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])

    def test_pack_child_from_another_season_does_not_match_same_episode_number(self):
        provider = self.mod.SubDLProvider()
        pack_item = {
            "language": "EN",
            "name": "show.s02.full.season.zip",
            "url": "/subtitle/season-2-pack.zip",
            "release_name": "Show S02 Full Season",
            "season": 2,
            "full_season": True,
            "unpack_files": [
                {
                    "file_n_id": "season-2-episode-5",
                    "name": "Show.S02E05.srt",
                    "season": 2,
                    "episode": 5,
                    "language": "EN",
                    "hi": False,
                    "url": "/subtitle/season-2-episode-5.srt",
                }
            ],
            "hi": False,
        }
        provider._http_get_json = lambda params: _subdl_response(pack_item)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 5},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])

    def test_stylized_sdh_marker_marks_result_hearing_impaired(self):
        item = {
            "language": "EN",
            "name": "movie-en.zip",
            "release_name": "Movie.2026.1080p.𝓢𝓓𝓗",
        }

        self.assertTrue(self.mod.is_hearing_impaired(item))

    def test_subdl_runtime_policy_bounds_pagination_and_controls_unpack(self):
        provider = self.mod.SubDLProvider()
        calls = []
        full_page = [
            {"name": f"unsupported-{index}", "language": "unsupported", "url": f"/subtitle/{index}.zip"}
            for index in range(30)
        ]

        def get_json(params):
            calls.append(dict(params))
            if params.get("page", 1) == 1:
                return {
                    "status": True,
                    "subtitles": full_page,
                    "bazarr_policy": {"max_pages": 99, "unpack_enabled": False},
                }
            return {"status": True, "subtitles": full_page}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["page"], 2)
        self.assertNotIn("unpack", calls[1])

    def test_subdl_runtime_policy_can_disable_the_provider(self):
        provider = self.mod.SubDLProvider()
        item = {"name": "movie-en.zip", "language": "EN", "url": "/movie.zip"}
        calls = []

        def get_json(params):
            calls.append(dict(params))
            return {
                "status": True,
                "subtitles": [item],
                "bazarr_policy": {"enabled": False},
            }

        provider._http_get_json = get_json
        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), 1)

    def test_subdl_runtime_policy_can_disable_season_and_title_fallbacks(self):
        provider = self.mod.SubDLProvider()
        calls = []

        def get_json(params):
            calls.append(dict(params))
            if len(calls) == 1:
                return {
                    "status": True,
                    "subtitles": [],
                    "bazarr_policy": {
                        "season_fallback_enabled": False,
                        "title_fallback_enabled": False,
                    },
                }
            return {"status": True, "subtitles": []}

        provider._http_get_json = get_json
        provider.search(
            {
                "kind": "episode",
                "series": "Show",
                "season": 2,
                "episode": 3,
                "absolute_episode": 40,
                "series_imdb_id": "tt1234567",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key", "anime_mode": True},
        )

        self.assertEqual([call.get("episode_number") for call in calls], [3, 40])

    def test_tmdb_episode_series_name_fallback_honors_title_fallback_policy(self):
        provider = self.mod.SubDLProvider()
        calls = []

        def get_json(params):
            calls.append(dict(params))
            return {
                "status": True,
                "subtitles": [],
                "bazarr_policy": {
                    "title_fallback_enabled": False,
                },
            }

        provider._http_get_json = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Series",
                "season": 1,
                "episode": 2,
                "series_tmdb_id": 998877,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get("tmdb_id"), 998877)
        self.assertNotIn("film_name", calls[0])

    def test_anime_mode_accepts_matching_pack_unpack_file(self):
        provider = self.mod.SubDLProvider()
        calls = []
        pack_item = {
            "language": "EN",
            "name": "one.piece.e0264-0336.pack.zip",
            "url": "/subtitle/one-piece-pack.zip",
            "subtitlePage": "/en/subtitle/sd777/one-piece",
            "release_name": "One Piece EP0264-0336 Pack",
            "releases": ["One.Piece.EP0264-0336.1080p.WEB"],
            "season": 9,
            "episode": 1,
            "episode_from": 264,
            "episode_end": 336,
            "hi": False,
            "unpack_files": [
                {
                    "file_n_id": "file263",
                    "name": "One.Piece.E263.srt",
                    "release_name": "One Piece E263",
                    "season": 9,
                    "episode": 263,
                    "language": "EN",
                    "hi": False,
                    "format": "srt",
                    "url": "/subtitle/parent/file263",
                },
                {
                    "file_n_id": "file264",
                    "name": "One.Piece.E264.srt",
                    "release_name": "One Piece E264",
                    "season": 9,
                    "episode": 264,
                    "language": "EN",
                    "hi": False,
                    "format": "srt",
                    "url": "/subtitle/parent/file264",
                },
            ],
        }

        def stub(params):
            calls.append(dict(params))
            if params.get("episode_number") == 264:
                return _subdl_response(pack_item)
            return {"status": False, "error": "can't find movie or tv", "subtitles": []}

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "One Piece",
                "season": 11,
                "episode": 1,
                "absolute_episode": 264,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key", "anime_mode": True},
        )

        self.assertEqual([call.get("episode_number") for call in calls[:2]], [1, 264])
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider_payload"]["download_url"], "/subtitle/parent/file264")
        self.assertEqual(first["provider_payload"]["archive_download_url"], "/subtitle/one-piece-pack.zip")
        self.assertTrue(first["provider_payload"]["is_pack"])
        self.assertEqual(first["provider_payload"]["absolute_episode"], 264)
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])

    def test_brazilian_portuguese_request_returns_regional_result(self):
        provider = self.mod.SubDLProvider()
        calls = []
        item = {
            "language": "BR_PT",
            "name": "filme.2020.1080p.zip",
            "url": "/subtitle/br-pt.zip",
            "subtitlePage": "/pt/subtitle/sd321/filme",
            "release_name": "Filme 2020 1080p",
            "releases": ["Filme.2020.1080p.WEB"],
            "author": "subdl-user",
            "comment": "sincronizado",
            "hi": False,
        }

        def stub(params):
            calls.append(dict(params))
            return _subdl_response(item)

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "Filme", "year": 2020},
            [{"alpha3": "por", "country_alpha2": "BR"}],
            {"api_key": "test-key"},
        )

        # The query must ask SubDL for the regional code rather than generic PT.
        self.assertEqual(calls[0]["languages"], "BR_PT")
        self.assertEqual(len(results), 1)
        language = results[0]["language"]
        self.assertEqual(language["alpha3"], "por")
        self.assertEqual(language["country_alpha2"], "BR")

    def test_hi_and_forced_flags_are_detected_from_metadata(self):
        provider = self.mod.SubDLProvider()
        item = {
            "language": "EN",
            "name": "foreign.parts_hi_.zip",
            "url": "/subtitle/forced-hi.zip",
            "subtitlePage": "/en/subtitle/sd456/movie",
            "release_name": "Foreign Parts",
            "releases": ["Movie.2020.SDH"],
            "author": "subdl-user",
            "comment": "forced foreign SDH",
            "hi": False,
        }

        provider._http_get_json = lambda params: _subdl_response(item)
        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng", "hi": True, "forced": True}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["language"]["hi"])
        self.assertTrue(results[0]["language"]["forced"])
        self.assertTrue(results[0]["hearing_impaired"])


class SubDLProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_fetches_direct_unpacked_subtitle(self):
        provider = self.mod.SubDLProvider()
        body = b"1\n00:00:01,000 --> 00:00:02,000\nDirect file\n"
        called = []

        def stub(url, timeout=30, api_key=None):
            del timeout, api_key
            called.append(url)
            return body

        provider._http_get_bytes = stub
        result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "download_url": "/subtitle/parent/file264",
                "format": "srt",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(called, ["https://dl.subdl.com/subtitle/parent/file264"])
        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])

    def test_signed_row_urls_keep_the_key_out_of_candidates_and_errors(self):
        provider = self.mod.SubDLProvider()
        key = "sentinel-signing-key-0123456789"
        movie_row = {
            "language": "EN",
            "name": "Movie.en.zip",
            "url": f"/subtitle/3520378-8443030.zip?api_key={key}",
            "subtitlePage": f"/subtitle/sd3520378/movie?api_key={key}",
            "hi": False,
        }
        unnamed_row = dict(movie_row, name="", url=f"/subtitle/9-9.zip?api_key={key}")
        pack = {
            "language": "EN",
            "name": "show.s01.zip",
            "url": f"/subtitle/pack.zip?api_key={key}",
            "season": 1,
            "full_season": True,
            "hi": False,
            "unpack_files": [{
                "file_n_id": "child-3",
                "name": "Show.S01E03.srt",
                "season": 1,
                "episode": 3,
                "language": "EN",
                "hi": False,
                "url": f"/subtitle/child-3.srt?api_key={key}&lang=en",
            }],
        }
        provider._http_get_json = lambda params: _subdl_response(movie_row, unnamed_row)
        movies = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "eng"}], {"api_key": key},
        )
        provider._http_get_json = lambda params: _subdl_response(pack)
        episodes = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 3},
            [{"alpha3": "eng"}], {"api_key": key},
        )

        self.assertEqual(len(movies), 2)
        self.assertEqual(len(episodes), 1)
        self.assertNotIn(key, repr(movies + episodes))
        self.assertEqual(movies[0]["provider_payload"]["download_url"], "/subtitle/3520378-8443030.zip")
        self.assertIs(movies[0]["provider_payload"]["download_url_signed"], True)
        self.assertEqual(movies[1]["id"], "/subtitle/9-9.zip")
        self.assertEqual(episodes[0]["provider_payload"]["download_url"], "/subtitle/child-3.srt?lang=en")
        self.assertEqual(episodes[0]["provider_payload"]["archive_download_url"], "/subtitle/pack.zip")

        requested = []

        def empty(url, timeout=30, api_key=None):
            del timeout, api_key
            requested.append(url)
            return b""

        provider._http_get_bytes = empty
        other_key = "rotated-signing-key-9876543210"
        with self.assertRaises(ValueError) as raised:
            provider.download(movies[0]["provider_payload"], {"alpha3": "eng"}, {"api_key": other_key})
        self.assertEqual(
            requested,
            [f"https://dl.subdl.com/subtitle/3520378-8443030.zip?api_key={other_key}"],
        )
        self.assertNotIn(other_key, str(raised.exception))

        requested.clear()
        legacy = {"provider": "subdl", "schema": 1, "download_url": f"/subtitle/1-1.zip?api_key={key}"}
        with self.assertRaises(ValueError) as raised:
            provider.download(legacy, {"alpha3": "eng"}, {"api_key": key})
        self.assertEqual(requested, [f"https://dl.subdl.com/subtitle/1-1.zip?api_key={key}"])
        self.assertNotIn(key, str(raised.exception))

    def test_download_rejects_urls_outside_subdl_before_any_request(self):
        provider = self.mod.SubDLProvider()
        key = "origin-check-secret-key"
        requested = []
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: requested.append(url) or b"subtitle"
        for url in (
            "https://attacker.example/file.srt",
            "https://dl.subdl.com.attacker.example/file.srt",
            "https://dl.subdl.com@attacker.example/file.srt",
            "https://dl.subdl.com:8443/file.srt",
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "ftp://dl.subdl.com/file.srt",
            f"https://attacker.example/file.srt?api_key={key}",
        ):
            for signed in (True, False):
                with self.subTest(url=url, signed=signed):
                    with self.assertRaisesRegex(ValueError, "subdl.com host") as raised:
                        provider.download(
                            {"provider": "subdl", "schema": 1, "download_url": url,
                             "download_url_signed": signed, "format": "srt"},
                            {"alpha3": "eng"}, {"api_key": key},
                        )
                    self.assertNotIn(key, str(raised.exception))
        self.assertEqual(requested, [])

    def test_download_upgrades_http_subdl_links_and_signs_only_dl_subdl_com(self):
        provider = self.mod.SubDLProvider()
        key = "origin-check-secret-key"
        requested = []
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: requested.append(url) or b"subtitle"
        for url, signed in (
            ("http://dl.subdl.com/file.srt", True),
            ("https://dl.subdl.com/file.srt", True),
            ("https://subdl.com/file.srt", True),
            ("https://cdn.subdl.com/file.srt", False),
        ):
            provider.download(
                {"provider": "subdl", "schema": 1, "download_url": url,
                 "download_url_signed": signed, "format": "srt"},
                {"alpha3": "eng"}, {"api_key": key},
            )

        self.assertEqual(
            requested,
            [
                f"https://dl.subdl.com/file.srt?api_key={key}",
                f"https://dl.subdl.com/file.srt?api_key={key}",
                "https://subdl.com/file.srt",
                "https://cdn.subdl.com/file.srt",
            ],
        )

    def test_download_redirects_stay_on_https_subdl_hosts(self):
        handler = self.mod._DownloadRedirectHandler()
        request = self.mod.urllib.request.Request("https://dl.subdl.com/subtitle/1-1.zip")

        for target in (
            "http://127.0.0.1/admin",
            "http://dl.subdl.com/subtitle/1-1.zip",
            "https://attacker.example/x.zip",
            "https://dl.subdl.com.attacker.example/x.zip",
        ):
            with self.subTest(target=target):
                self.assertIsNone(handler.redirect_request(request, None, 302, "Found", {}, target))
        followed = handler.redirect_request(request, None, 302, "Found", {}, "https://dl.subdl.com/subtitle/2-2.zip")
        self.assertEqual(followed.full_url, "https://dl.subdl.com/subtitle/2-2.zip")

    def test_bytes_helper_refuses_non_subdl_urls_and_uses_the_redirect_checking_opener(self):
        provider = self.mod.SubDLProvider()
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=AssertionError("no request")):
            for url in ("http://127.0.0.1/admin", "http://dl.subdl.com/file.srt", "https://example.com/x.srt"):
                with self.subTest(url=url):
                    with self.assertRaisesRegex(ValueError, "subdl.com host"):
                        provider._http_get_bytes(url)

        opened = []

        class Opener:
            def open(self, request, timeout=None):
                opened.append((request.full_url, timeout))
                return _FakeResponse(b"subtitle")

        with patch.object(self.mod, "_download_opener", lambda: Opener()):
            self.assertEqual(provider._http_get_bytes("https://dl.subdl.com/file.srt", timeout=7), b"subtitle")
        self.assertEqual(opened, [("https://dl.subdl.com/file.srt", 7)])
        self.assertIsInstance(
            next(h for h in self.mod._download_opener().handlers if isinstance(h, self.mod.urllib.request.HTTPRedirectHandler)),
            self.mod._DownloadRedirectHandler,
        )

    def test_unsigned_download_url_is_fetched_without_a_key(self):
        provider = self.mod.SubDLProvider()
        requested = []
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: requested.append(url) or b"subtitle"
        provider.download(
            {"provider": "subdl", "schema": 1, "download_url": "/subtitle/2-2.srt", "format": "srt"},
            {"alpha3": "eng"}, {"api_key": "unused-key"},
        )
        self.assertEqual(requested, ["https://dl.subdl.com/subtitle/2-2.srt"])

    def test_download_preserves_explicit_direct_format_without_extension(self):
        provider = self.mod.SubDLProvider()
        body = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nDirect file\n"

        provider._http_get_bytes = lambda url, timeout=30, api_key=None: body
        result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "download_url": "/subtitle/parent/file-vtt",
                "format": "vtt",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertEqual(result["format"], "vtt")
        self.assertEqual(result["content_type"], "text/vtt")

    def test_download_returns_archive_with_selected_pack_member(self):
        provider = self.mod.SubDLProvider()
        wanted = b"1\n00:00:01,000 --> 00:00:02,000\nEpisode three\n"
        archive = _zip_bytes(
            {
                "Show.S01E02.srt": b"episode two",
                "Show.S01E03.srt": wanted,
                "readme.txt": b"not a subtitle",
            }
        )

        provider._http_get_bytes = lambda url, timeout=30, api_key=None: archive
        result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "download_url": "/subtitle/show-pack.zip",
                "archive_download_url": "/subtitle/show-pack.zip",
                "format": "zip",
                "is_pack": True,
                "kind": "episode",
                "season": 1,
                "episode": 3,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["member"], "Show.S01E03.srt")
        self.assertNotIn("episode", result)
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_returns_first_member_for_non_pack_zip(self):
        provider = self.mod.SubDLProvider()
        archive = _zip_bytes(
            {
                "B.movie.srt": b"second alphabetically",
                "A.movie.srt": b"first alphabetically",
                "notes.txt": b"not a subtitle",
            }
        )

        provider._http_get_bytes = lambda url, timeout=30, api_key=None: archive
        result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "download_url": "/subtitle/movie.zip",
                "format": "zip",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["member"], "A.movie.srt")
        self.assertNotIn("encoding", result)

    def test_download_lets_host_pick_when_pack_zip_has_no_requested_episode(self):
        provider = self.mod.SubDLProvider()
        archive = _zip_bytes({"Show.S01E02.srt": b"episode two"})

        provider._http_get_bytes = lambda url, timeout=30, api_key=None: archive
        result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "download_url": "/subtitle/show-pack.zip",
                "archive_download_url": "/subtitle/show-pack.zip",
                "format": "zip",
                "is_pack": True,
                "kind": "episode",
                "season": 1,
                "episode": 3,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["episode"], 3)
        self.assertNotIn("member", result)

    def test_download_rejects_empty_body(self):
        provider = self.mod.SubDLProvider()
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: b"   "

        with self.assertRaisesRegex(ValueError, "empty"):
            provider.download(
                {
                    "provider": "subdl",
                    "schema": 1,
                    "download_url": "/subtitle/empty.srt",
                    "format": "srt",
                },
                {"alpha3": "eng"},
                {"api_key": "test-key"},
            )

    def test_download_rejects_html_error_page(self):
        provider = self.mod.SubDLProvider()
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: b"<!DOCTYPE html><html><body>Not found</body></html>"

        with self.assertRaisesRegex(ValueError, "HTML"):
            provider.download(
                {
                    "provider": "subdl",
                    "schema": 1,
                    "download_url": "/subtitle/broken.srt",
                    "format": "srt",
                },
                {"alpha3": "eng"},
                {"api_key": "test-key"},
            )


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(code, body=b"", headers=None):
    import urllib.error

    return urllib.error.HTTPError(
        url="https://api.subdl.com/api/v1/subtitles",
        code=code,
        msg="error",
        hdrs=headers or {},
        fp=io.BytesIO(body),
    )


class SubDLTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.sleeps = []
        sleep_patch = patch.object(self.mod.time, "sleep", self.sleeps.append)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _patch_urlopen(self, sequence):
        calls = {"count": 0}

        def fake_urlopen(request, timeout=None):
            del request, timeout
            index = calls["count"]
            calls["count"] += 1
            outcome = sequence[index]
            if isinstance(outcome, Exception):
                raise outcome
            return _FakeResponse(outcome)

        urlopen_patch = patch.object(self.mod.urllib.request, "urlopen", fake_urlopen)
        urlopen_patch.start()
        self.addCleanup(urlopen_patch.stop)
        return calls

    def test_json_helper_retries_on_url_error_then_succeeds(self):
        import urllib.error

        body = json.dumps(_subdl_response()).encode("utf-8")
        calls = self._patch_urlopen(
            [urllib.error.URLError("connection reset"), body]
        )

        provider = self.mod.SubDLProvider()
        data = provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertTrue(data.get("status"))

    def test_json_helper_retries_on_503_then_succeeds(self):
        body = json.dumps(_subdl_response()).encode("utf-8")
        calls = self._patch_urlopen(
            [_http_error(503), _http_error(503), body]
        )

        provider = self.mod.SubDLProvider()
        data = provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(data.get("status"))

    def test_json_helper_honors_retry_after_on_429(self):
        body = json.dumps(_subdl_response()).encode("utf-8")
        self._patch_urlopen(
            [_http_error(429, headers={"Retry-After": "4"}), body]
        )

        provider = self.mod.SubDLProvider()
        data = provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(self.sleeps, [4.0])
        self.assertTrue(data.get("status"))

    def test_json_helper_does_not_retry_404(self):
        calls = self._patch_urlopen([_http_error(404, body=b"missing")])

        provider = self.mod.SubDLProvider()
        with self.assertRaises(RuntimeError):
            provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.sleeps, [])

    def test_json_helper_does_not_retry_403(self):
        calls = self._patch_urlopen([_http_error(403, body=b"forbidden")])

        provider = self.mod.SubDLProvider()
        with self.assertRaises(ValueError):
            provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.sleeps, [])

    def test_json_helper_raises_after_exhausting_transient_retries(self):
        calls = self._patch_urlopen(
            [_http_error(503), _http_error(503), _http_error(503)]
        )

        provider = self.mod.SubDLProvider()
        with self.assertRaises(RuntimeError):
            provider._http_get_json({"api_key": "test-key"})

        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_bytes_helper_retries_on_timeout_then_succeeds(self):
        calls = self._patch_urlopen([TimeoutError("read timed out"), b"OK"])

        provider = self.mod.SubDLProvider()
        body = provider._http_get_bytes("https://dl.subdl.com/file.srt")

        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertEqual(body, b"OK")

    def test_bytes_helper_does_not_retry_404(self):
        calls = self._patch_urlopen([_http_error(404)])

        provider = self.mod.SubDLProvider()
        with self.assertRaises(self.mod.urllib.error.HTTPError):
            provider._http_get_bytes("https://dl.subdl.com/missing.srt")

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.sleeps, [])


class SubDLSemanticHTTPErrorTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.provider = self.mod.SubDLProvider()

    def _invoke(self, helper):
        if helper == "json":
            return self.provider._http_get_json({"api_key": "synthetic-private-key"})
        return self.provider._http_get_bytes("https://dl.subdl.com/synthetic-private-url.srt")

    def _errors(self, codes, bodies, headers=None):
        errors = [_http_error(code, body, headers) for code, body in zip(codes, bodies)]
        for error in errors:
            self.addCleanup(error.close)
        return errors

    def _assert_failure(self, helper, code, body, expected):
        errors = self._errors([code] * 3, [body] * 3)
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors) as request:
            with patch.object(self.mod.time, "sleep") as sleep:
                with self.assertRaises(Exception) as raised:
                    self._invoke(helper)
        self.assertEqual(type(raised.exception).__name__, expected)
        self.assertIs(type(raised.exception), getattr(self.mod, expected))
        self.assertIs(raised.exception.__cause__, errors[-1])
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(0.5), call(1.0)])
        for private_text in ("synthetic-private", "api.subdl.com", "dl.subdl.com", "api_key", "diagnostic-marker"):
            self.assertNotIn(private_text, str(raised.exception))
        if expected != "DownloadLimitExceeded":
            self.assertNotIn("https://", str(raised.exception))

    def test_known_429_tokens_keep_distinct_semantics(self):
        for helper in ("json", "bytes"):
            for token, expected in (
                ("daily_limit", "DownloadLimitExceeded"),
                ("api_download_limit_exceeded", "DownloadLimitExceeded"),
                ("service_busy", "ServiceUnavailable"),
                ("rate_limit", "TooManyRequests"),
            ):
                with self.subTest(helper=helper, token=token):
                    body = json.dumps({"error": token, "message": "diagnostic-marker"}).encode()
                    self._assert_failure(helper, 429, body, expected)

    def test_unrecognized_429_bodies_remain_rate_limited(self):
        bodies = (
            b"", b"<html>daily_limit diagnostic-marker</html>", b"\xff",
            b"{", b"null", b"42", b'"daily_limit"', b"[]", b"{}",
            b'{"error":null}', b'{"error":["daily_limit"]}',
            b'{"error":{"code":"daily_limit"}}', b'{"code":"daily_limit"}',
            b'{"error":"unknown"}', b'{"error":"DAILY_LIMIT"}',
            b'{"error":" daily_limit "}',
            b'{"error":"daily_limit","padding":"' + b"x" * (64 * 1024) + b'"}',
        )
        for helper in ("json", "bytes"):
            for index, body in enumerate(bodies):
                with self.subTest(helper=helper, body_index=index):
                    self._assert_failure(helper, 429, body, "TooManyRequests")

    def test_all_server_errors_are_service_failures_even_with_quota_body(self):
        for helper in ("json", "bytes"):
            for code in (500, 502, 503, 599):
                for body in (b"<html>diagnostic-marker</html>", b'{"error":"daily_limit"}'):
                    with self.subTest(helper=helper, code=code, body=body):
                        self._assert_failure(helper, code, body, "ServiceUnavailable")

    def test_excessively_nested_429_json_remains_rate_limited(self):
        body = b"[" * 30000 + b"0" + b"]" * 30000
        for helper in ("json", "bytes"):
            with self.subTest(helper=helper):
                self._assert_failure(helper, 429, body, "TooManyRequests")

    def test_error_body_read_is_bounded_and_only_final_response_is_read(self):
        for helper in ("json", "bytes"):
            with self.subTest(helper=helper):
                errors = self._errors([429] * 3, [b"x" * (70 * 1024)] * 3)
                with patch.object(errors[0], "read", wraps=errors[0].read) as first_read:
                    with patch.object(errors[-1], "read", wraps=errors[-1].read) as final_read:
                        with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors):
                            with patch.object(self.mod.time, "sleep"):
                                with self.assertRaises(Exception) as raised:
                                    self._invoke(helper)
                self.assertEqual(type(raised.exception).__name__, "TooManyRequests")
                first_read.assert_not_called()
                final_read.assert_called_once_with(64 * 1024 + 1)

    def test_exhausted_semantic_error_closes_final_http_response(self):
        class FakeSocket:
            def __init__(self, code, body):
                self.stream = io.BytesIO(
                    f"HTTP/1.1 {code} Error\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                )

            def makefile(self, *args):
                return self.stream

        for helper in ("json", "bytes"):
            for code, body in ((429, b'{"error":"daily_limit"}'), (429, b"x" * (70 * 1024)),
                               (500, b"service unavailable"), (503, b"x" * (70 * 1024))):
                with self.subTest(helper=helper, code=code, body_size=len(body)):
                    responses = []
                    errors = []
                    for _ in range(3):
                        response = http.client.HTTPResponse(FakeSocket(code, body))
                        response.begin()
                        error = self.mod.urllib.error.HTTPError(
                            "https://fixture.invalid", code, "Error", response.headers, response
                        )
                        responses.append(response)
                        errors.append(error)
                        self.addCleanup(error.close)
                    with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors):
                        with patch.object(self.mod.time, "sleep"):
                            with self.assertRaises(RuntimeError) as raised:
                                self._invoke(helper)
                    self.assertIs(raised.exception.__cause__, errors[-1])
                    self.assertTrue(responses[-1].isclosed())

    def test_failed_error_body_read_remains_rate_limited(self):
        for helper in ("json", "bytes"):
            for read_failure in (OSError("diagnostic-marker"), ValueError("closed response")):
                with self.subTest(helper=helper, read_failure=type(read_failure).__name__):
                    errors = self._errors([429] * 3, [b""] * 3)
                    with patch.object(errors[-1], "read", side_effect=read_failure):
                        with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors):
                            with patch.object(self.mod.time, "sleep"):
                                with self.assertRaises(Exception) as raised:
                                    self._invoke(helper)
                    self.assertEqual(type(raised.exception).__name__, "TooManyRequests")
                    self.assertNotIn("diagnostic-marker", str(raised.exception))

    def test_final_exhausted_response_determines_category(self):
        for helper in ("json", "bytes"):
            for bodies, expected in (
                ([b'{"error":"daily_limit"}', b"", b'{"error":"rate_limit"}'], "TooManyRequests"),
                ([b'{"error":"rate_limit"}', b"", b'{"error":"daily_limit"}'], "DownloadLimitExceeded"),
            ):
                with self.subTest(helper=helper, expected=expected):
                    errors = self._errors([429] * 3, bodies)
                    with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors):
                        with patch.object(self.mod.time, "sleep"):
                            with self.assertRaises(Exception) as raised:
                                self._invoke(helper)
                    self.assertEqual(type(raised.exception).__name__, expected)
                    self.assertIs(raised.exception.__cause__, errors[-1])

    def test_transient_failures_can_recover_before_exhaustion(self):
        for helper in ("json", "bytes"):
            with self.subTest(helper=helper):
                body = b'{"status":true,"subtitles":[]}' if helper == "json" else b"subtitle bytes"
                errors = self._errors([429, 500], [b'{"error":"daily_limit"}', b""])
                with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors + [_FakeResponse(body)]):
                    with patch.object(self.mod.time, "sleep") as sleep:
                        result = self._invoke(helper)
                self.assertEqual(result, json.loads(body) if helper == "json" else body)
                self.assertEqual(sleep.call_args_list, [call(0.5), call(1.0)])

    def test_retry_after_clamps_integer_and_preserves_invalid_backoff(self):
        for helper in ("json", "bytes"):
            for header, expected_delay in (("999", 8.0), ("-1", 0.5), ("later", 0.5),
                                           ("Wed, 21 Oct 2015 07:28:00 GMT", 0.5), ("0", None)):
                with self.subTest(helper=helper, header=header):
                    error = self._errors([429], [b""], {"Retry-After": header})[0]
                    body = b"{}" if helper == "json" else b"subtitle"
                    with patch.object(self.mod.urllib.request, "urlopen", side_effect=[error, _FakeResponse(body)]):
                        with patch.object(self.mod.time, "sleep") as sleep:
                            self._invoke(helper)
                    self.assertEqual(sleep.call_args_list, [] if expected_delay is None else [call(expected_delay)])

    def test_permanent_statuses_keep_existing_behavior_and_single_attempt(self):
        for helper in ("json", "bytes"):
            for code in (403, 404):
                with self.subTest(helper=helper, code=code):
                    error = self._errors([code], [b"missing"])[0]
                    expected = ValueError if code == 403 else (RuntimeError if helper == "json" else self.mod.urllib.error.HTTPError)
                    with patch.object(self.mod.urllib.request, "urlopen", side_effect=error) as request:
                        with patch.object(self.mod.time, "sleep") as sleep:
                            with self.assertRaises(Exception) as raised:
                                self._invoke(helper)
                    self.assertIs(type(raised.exception), expected)
                    self.assertEqual(request.call_count, 1)
                    sleep.assert_not_called()

    def test_quota_failure_does_not_start_movie_or_anime_fallback(self):
        videos = (
            {"kind": "movie", "title": "Example", "imdb_id": "tt1234567", "tmdb_id": 123},
            {"kind": "episode", "series": "Example", "season": 2, "episode": 1, "absolute_episode": 13},
        )
        for video in videos:
            with self.subTest(kind=video["kind"]):
                errors = self._errors([429] * 3, [b'{"error":"daily_limit"}'] * 3)
                with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors) as request:
                    with patch.object(self.mod.time, "sleep"):
                        with self.assertRaises(Exception) as raised:
                            self.provider.search(video, [{"alpha3": "eng"}], {"api_key": "synthetic-key", "anime_mode": True})
                self.assertEqual(type(raised.exception).__name__, "DownloadLimitExceeded")
                self.assertEqual(request.call_count, 3)


class SubDLAITranslationSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)

    def test_manifest_exposes_opt_in_settings_and_worker_timeout(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text())
        schema = manifest["config_schema"]["properties"]

        self.assertEqual(manifest["version"], "0.2.10")
        self.assertIs(schema["ai_translate"]["default"], False)
        self.assertIn("SubDL publishes each translation as a regular subtitle", schema["ai_translate"]["title"])
        self.assertIs(schema["include_ai_translated"]["default"], False)
        timeout_schema = schema["ai_translate_timeout_seconds"]
        self.assertEqual(timeout_schema["default"], "240")
        self.assertEqual(timeout_schema["enum"], ["60", "120", "240", "360", "480", "600"])
        self.assertEqual(timeout_schema["title"], "AI translation wait in seconds")
        self.assertEqual(
            [self.mod._translation_timeout_seconds({"ai_translate_timeout_seconds": value})
             for value in (60, "60", -1, "-1", 100000, "100000", "abc", "", None)],
            [60, 60, 60, 60, 600, 600, 240, 240, 240],
        )

    def test_entitled_missing_language_returns_candidate_and_quota_event(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False,
                         "releases": ["Movie.2024.1080p.BluRay"]}],
            "quota_reset_at": "2026-10-01T00:00:00Z",
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2024, "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "secret-test-key", "ai_translate": True},
        )

        self.assertEqual(len(results), 1)
        candidate = results[0]
        self.assertEqual(candidate["id"], "ai:771:FR:plain")
        self.assertEqual(candidate["language"], {"alpha3": "fra", "hi": False, "forced": False})
        self.assertEqual(candidate["display"]["uploader"], "SubDL AI translation from EN")
        self.assertTrue(candidate["ai_translated"])
        self.assertEqual(candidate["provider_payload"]["kind"], "ai_translation")
        self.assertEqual(candidate["provider_payload"]["target_language"], "FR")
        self.assertNotIn("secret-test-key", repr(candidate))
        self.assertEqual(provider.drain_events()[0], {"type": "translation_quota", "entitled": True,
            "exhausted": False, "remaining": None, "limit": None,
            "reset_at": "2026-10-01T00:00:00Z"})
        self.assertEqual(provider.drain_events(), [])

    def test_candidate_carries_a_short_account_marker_without_the_key(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response
        api_key = "marker-source-key"

        candidates = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": api_key, "ai_translate": True},
        )

        payload = candidates[0]["provider_payload"]
        digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        marker = payload["account_marker"]
        self.assertEqual(marker, digest[:16])
        self.assertNotEqual(marker, digest)
        self.assertNotIn(api_key, marker)
        self.assertNotIn(api_key, repr(payload))

    def test_absent_translation_block_reports_cached_live_account_ineligibility(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["bazarr_policy"] = {"ai_translation_enabled": True}
        provider._http_get_json = lambda params: response
        account_calls = []

        def account_status(api_key):
            account_calls.append(api_key)
            return {
                "status": True,
                "pro": {
                    "isTranslationEligible": False,
                    "translationQuota": {
                        "limit": 0,
                        "remaining": 0,
                        "periodEnd": None,
                    },
                },
            }

        provider._http_get_account_json = account_status
        expected = {
            "type": "translation_quota",
            "entitled": False,
            "exhausted": True,
            "remaining": 0,
            "limit": 0,
            "reset_at": None,
        }

        with self.assertLogs("subdl", level="INFO") as logs:
            for title in ("Movie A", "Movie B"):
                results = provider.search(
                    {"kind": "movie", "title": title, "imdb_id": "tt1234567"},
                    [{"alpha3": "fra"}],
                    {"api_key": "secret-test-key", "ai_translate": True},
                )
                self.assertEqual(results, [])
                self.assertEqual(provider.drain_events(), [expected])

        self.assertEqual(account_calls, ["secret-test-key"])
        self.assertEqual(sum("requires Plus or Pro" in line for line in logs.output), 1)
        self.assertNotIn("secret-test-key", "\n".join(logs.output))

    def test_absent_translation_block_with_unknown_account_shape_stays_unknown(self):
        provider = self.mod.SubDLProvider()
        regular = {
            "language": "FR",
            "name": "Movie.fr.srt",
            "url": "/subtitle/movie.srt",
            "subtitlePage": "/en/subtitle/movie",
            "hi": False,
        }
        response = _subdl_response(regular)
        response["bazarr_policy"] = {"ai_translation_enabled": True}
        provider._http_get_json = lambda params: response
        provider._http_get_account_json = lambda api_key: {
            "pro": {
                "isTranslationEligible": "false",
                "translationQuota": {"remaining": "0", "limit": True},
            },
        }

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "secret-test-key", "ai_translate": True},
        )

        self.assertEqual([item["id"] for item in results], ["Movie.fr.srt"])
        self.assertEqual(provider.drain_events(), [])

    def test_account_shape_reports_eligible_quota_without_inventing_candidates(self):
        status = self.mod._account_translation_status({
            "pro": {
                "isTranslationEligible": True,
                "translationQuota": {
                    "limit": 50,
                    "remaining": 37,
                    "periodEnd": "2026-10-01T00:00:00Z",
                },
            },
        })

        self.assertEqual(status, {
            "entitled": True,
            "exhausted": False,
            "remaining": 37,
            "limit": 50,
            "reset_at": "2026-10-01T00:00:00Z",
        })

    def test_account_status_never_caches_or_emits_an_echoed_api_key(self):
        provider = self.mod.SubDLProvider()
        sentinel = "SENTINEL-SUBDL-ACCOUNT-KEY"
        response = _subdl_response()
        response["bazarr_policy"] = {"ai_translation_enabled": True}
        provider._http_get_json = lambda params: response
        provider._http_get_account_json = lambda api_key: {
            "pro": {
                "isTranslationEligible": True,
                "translationQuota": {
                    "limit": 50,
                    "remaining": 37,
                    "periodEnd": sentinel,
                },
            },
        }

        provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": sentinel, "ai_translate": True},
        )

        self.assertNotIn(sentinel, repr(provider.__dict__))
        self.assertNotIn(sentinel, repr(provider.drain_events()))

    def test_account_status_body_uses_absolute_deadline_reader(self):
        provider = self.mod.SubDLProvider()
        now = [0.0]

        class TricklingResponse:
            def __enter__(inner_self):
                return inner_self

            def __exit__(inner_self, exc_type, exc, tb):
                return False

            def read(inner_self, amount=-1):
                raise AssertionError("production HTTP responses must use read1")

            def read1(inner_self, amount=-1):
                del amount
                now[0] += 4.0
                return b"x"

        calls = []

        def urlopen(request, timeout=None):
            calls.append((request, timeout))
            return TricklingResponse()

        with patch.object(self.mod, "ACCOUNT_STATUS_TIMEOUT_SECONDS", 10):
            with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
                with patch.object(self.mod.urllib.request, "urlopen", side_effect=urlopen):
                    with self.assertRaises(TimeoutError):
                        provider._http_get_account_json("secret-test-key")

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], 10)
        self.assertEqual(now[0], 12.0)

    def test_account_status_header_wait_cannot_block_the_worker_past_deadline(self):
        provider = self.mod.SubDLProvider()
        release = threading.Event()
        entered = threading.Event()

        class Response:
            def __enter__(inner_self):
                return inner_self

            def __exit__(inner_self, exc_type, exc, tb):
                return False

            def read1(inner_self, amount=-1):
                del amount
                return b'{"pro":{"isTranslationEligible":false}}'

        def slow_headers(request, timeout=None):
            del request, timeout
            entered.set()
            release.wait(0.3)
            return Response()

        started = time.perf_counter()
        try:
            with patch.object(self.mod, "ACCOUNT_STATUS_TIMEOUT_SECONDS", 0.05):
                with patch.object(self.mod.urllib.request, "urlopen", side_effect=slow_headers):
                    with self.assertRaises(TimeoutError):
                        provider._http_get_account_json("secret-test-key")
        finally:
            release.set()
            active = getattr(provider, "_account_request_thread", None)
            if active is not None:
                active.join(1)

        self.assertTrue(entered.is_set())
        self.assertLess(time.perf_counter() - started, 0.25)

    def test_private_translation_block_does_not_call_account_endpoint(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["bazarr_policy"] = {"ai_translation_enabled": True}
        response["translation"] = {
            "entitled": False,
            "missing_languages": [],
            "sources": [],
        }
        provider._http_get_json = lambda params: response
        provider._http_get_account_json = lambda api_key: self.fail("unexpected account request")

        provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "secret-test-key", "ai_translate": True},
        )

        self.assertEqual(provider.drain_events()[0]["entitled"], False)

    def test_hi_and_non_hi_candidates_from_same_source_have_unique_ids(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [
                {"n_id": 882, "language": "EN", "hi": False, "releases": ["Movie BluRay"]},
                {"n_id": 882, "language": "EN", "hi": True, "releases": ["Movie SDH"]},
            ],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra", "hi": False}, {"alpha3": "fra", "hi": True}],
            {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual({item["id"] for item in results},
                         {"ai:882:FR:plain", "ai:882:FR:hi"})
        self.assertEqual({item["language"]["hi"] for item in results}, {False, True})

    def test_episode_candidates_keep_variant_ids_and_context_in_payload(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 882, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response
        candidates = []
        for episode in (3, 4):
            candidates.append(provider.search(
                {"kind": "episode", "series": "Show", "season": 2, "episode": episode,
                 "series_imdb_id": "tt0944947"},
                [{"alpha3": "fra"}],
                {"api_key": "test-key", "ai_translate": True},
            )[0])

        self.assertEqual([item["id"] for item in candidates],
                         ["ai:882:FR:plain", "ai:882:FR:plain"])
        self.assertEqual([item["provider_payload"]["episode"] for item in candidates], [3, 4])
        self.assertEqual([item["provider_payload"]["season"] for item in candidates], [2, 2])

    def test_string_source_id_is_interpolated_literally(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": "opaque:source", "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        result = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": "test-key", "ai_translate": True},
        )[0]

        self.assertEqual(result["id"], "ai:opaque:source:FR:plain")

    def test_s02e04_regular_row_without_episode_metadata_does_not_suppress_s02e03_ai(self):
        provider = self.mod.SubDLProvider()
        row = {
            "language": "FR",
            "name": "Show.S02E04.fr.srt",
            "url": "/subtitle/s02e04.srt",
            "subtitlePage": "/en/subtitle/s02e04",
            "hi": False,
        }
        response = _subdl_response(row)
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {
                "kind": "episode",
                "series": "Show",
                "season": 2,
                "episode": 3,
                "series_imdb_id": "tt0944947",
            },
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

        regular = next(item for item in results if item["id"] == row["name"])
        translated = next(item for item in results if item["id"] == "ai:771:FR:plain")
        self.assertNotIn("episode", regular["matches"])
        self.assertEqual(translated["provider_payload"]["episode"], 3)

    def test_reported_zero_quota_is_exhausted_even_with_sources(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "remaining": 0, "limit": 50,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual(results, [])
        self.assertIs(provider.drain_events()[0]["exhausted"], True)

    def test_unsupported_source_language_does_not_win_the_ranking(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [
                {"n_id": 1, "language": "XX", "hi": False, "releases": ["Movie GROUPA BluRay"]},
                {"n_id": 2, "language": "EN", "hi": False, "releases": ["Movie WEB"]},
            ],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567",
             "release_group": "GROUPA", "source": "BluRay"},
            [{"alpha3": "fra"}], {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual([item["id"] for item in results], ["ai:2:FR:plain"])

    def test_pack_of_hidden_ai_files_does_not_shadow_human_pack(self):
        provider = self.mod.SubDLProvider()

        def pack(url, ai):
            child = {
                "file_n_id": f"{url}-e03", "name": "Show.S01E03.srt", "season": 1, "episode": 3,
                "language": "EN", "hi": False, "url": f"/subtitle/{url}-e03.srt",
            }
            if ai:
                child["ai_translated"] = True
            return {
                "language": "EN", "name": "show.s01.zip", "url": f"/subtitle/{url}.zip",
                "season": 1, "full_season": True, "hi": False, "unpack_files": [child],
            }

        provider._http_get_json = lambda params: _subdl_response(pack("ai-pack", True), pack("human-pack", False))
        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 3},
            [{"alpha3": "eng"}], {"api_key": "test-key"},
        )

        self.assertEqual([item["id"] for item in results], ["human-pack-e03"])

    def test_regular_row_from_another_season_does_not_suppress_ai(self):
        provider = self.mod.SubDLProvider()
        translation = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        video = {
            "kind": "episode",
            "series": "Show",
            "season": 2,
            "episode": 4,
            "series_imdb_id": "tt0944947",
        }
        config = {"api_key": "test-key", "ai_translate": True}

        def search_with_row(season):
            row = {
                "language": "FR",
                "name": f"Show.S0{season}E04.fr.srt",
                "url": f"/subtitle/s0{season}e04.srt",
                "subtitlePage": f"/en/subtitle/s0{season}e04",
                "hi": False,
                "season": season,
                "episode": 4,
            }
            response = _subdl_response(row)
            response["translation"] = translation
            provider._http_get_json = lambda params: response
            return [item["id"] for item in provider.search(video, [{"alpha3": "fra"}], config)]

        self.assertEqual(search_with_row(3), ["Show.S03E04.fr.srt", "ai:771:FR:plain"])
        self.assertEqual(search_with_row(2), ["Show.S02E04.fr.srt"])

    def test_hidden_ai_row_does_not_shadow_human_row_with_same_name(self):
        provider = self.mod.SubDLProvider()
        ai_row = {
            "language": "FR",
            "name": "Movie.fr.srt",
            "url": "/subtitle/translated.srt",
            "subtitlePage": "/en/subtitle/translated",
            "hi": False,
            "ai_translated": True,
        }
        human_row = dict(ai_row, url="/subtitle/human.srt", subtitlePage="/en/subtitle/human")
        del human_row["ai_translated"]
        provider._http_get_json = lambda params: _subdl_response(ai_row, human_row)

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertNotIn("ai_translated", results[0])
        self.assertEqual(results[0]["provider_payload"]["download_url"], "/subtitle/human.srt")

    def test_ai_translation_is_opt_in_and_does_not_emit_quota_event_when_off(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])
        self.assertEqual(provider.drain_events(), [])

    def test_published_ai_rows_are_hidden_unless_include_switch_is_enabled(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response({
            "language": "FR",
            "name": "Movie.fr.srt",
            "url": "/subtitle/translated.srt",
            "subtitlePage": "/en/subtitle/translated",
            "author": "SubDL AI",
            "hi": False,
            "ai_translated": True,
        })
        provider._http_get_json = lambda params: response
        video = {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"}
        language = [{"alpha3": "fra"}]

        self.assertEqual(provider.search(video, language, {"api_key": "test-key"}), [])
        included = provider.search(
            video,
            language,
            {"api_key": "test-key", "include_ai_translated": True},
        )
        enabled = provider.search(video, language, {"api_key": "test-key", "ai_translate": True})
        self.assertEqual(len(enabled), 1)
        self.assertIs(enabled[0]["ai_translated"], True)

        self.assertEqual(len(included), 1)
        self.assertIs(included[0]["ai_translated"], True)
        self.assertIn("AI translated", included[0]["display"]["uploader"])

    def test_source_selection_ranks_release_overlap_then_preserves_server_ties(self):
        provider = self.mod.SubDLProvider()
        video = {
            "kind": "movie",
            "title": "Movie",
            "imdb_id": "tt1234567",
            "release_group": "GROUPA",
            "source": "BluRay",
        }
        sources = [
            {"n_id": 1, "language": "EN", "hi": False, "releases": ["Movie GROUPA"]},
            {"n_id": 2, "language": "EN", "hi": False, "releases": ["Movie BluRay GROUPA"]},
            {"n_id": 3, "language": "EN", "hi": False, "releases": ["Movie GROUPA BluRay"]},
        ]
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "sources": sources,
        }
        provider._http_get_json = lambda params: response
        translated = provider.search(
            video,
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual(len(translated), 1)
        self.assertEqual(translated[0]["id"], "ai:2:FR:plain")
        self.assertEqual(translated[0]["release_info"], "Movie BluRay GROUPA")

        response["translation"]["sources"] = sources[1:]
        tied = provider.search(
            video,
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(tied[0]["id"], "ai:2:FR:plain")


    def test_unknown_quota_fields_stay_null_and_remote_policy_disables_candidates(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["bazarr_policy"] = {"ai_translation_enabled": False}
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [{"n_id": 12, "language": "EN", "hi": False}],
            "remaining": True,
            "limit": "100",
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual(results, [])
        self.assertEqual(provider.drain_events(), [{
            "type": "translation_quota", "entitled": True, "exhausted": False,
            "remaining": None, "limit": None, "reset_at": None,
        }])

    def test_missing_quota_counts_keep_counters_unknown(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": [], "sources": [],
        }
        provider._http_get_json = lambda params: response

        provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(provider.drain_events(), [{
            "type": "translation_quota", "entitled": True, "exhausted": True,
            "remaining": None, "limit": None, "reset_at": None,
        }])

    def test_forced_targets_are_skipped_and_regional_code_is_preserved(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["BR_PT"],
            "sources": [{"n_id": 55, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response
        video = {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"}
        forced = provider.search(
            video, [{"alpha3": "por", "country_alpha2": "BR", "forced": True}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(forced, [])
        regional = provider.search(
            video, [{"alpha3": "por", "country_alpha2": "BR"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(regional[0]["id"], "ai:55:BR_PT:plain")
        self.assertEqual(regional[0]["language"]["country_alpha2"], "BR")

    def test_tmdb_fallback_translation_block_is_used_when_primary_has_none(self):
        provider = self.mod.SubDLProvider()
        fallback = _subdl_response()
        fallback["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 77, "language": "EN", "hi": False}],
        }
        responses = [{"status": False, "error": "can't find movie or tv"}, fallback]
        calls = []

        def stub(params):
            calls.append(dict(params))
            return responses.pop(0)

        provider._http_get_json = stub
        candidates = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567", "tmdb_id": 27205},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(candidates[0]["id"], "ai:77:FR:plain")


class SubDLAITranslationAmendedSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _search(self, provider, response):
        provider._http_get_json = lambda params: response
        return provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

    def test_malformed_translation_blocks_are_rejected_and_warn_once(self):
        malformed = (
            [],
            {"missing_languages": ["FR"], "sources": [{"n_id": 1, "language": "EN", "hi": False}]},
            {"entitled": "true", "missing_languages": ["FR"], "sources": [{"n_id": 1, "language": "EN", "hi": False}]},
            {"entitled": True, "missing_languages": ["FR", 4], "sources": [{"n_id": 1, "language": "EN", "hi": False}]},
            {"entitled": True, "missing_languages": ["FR"], "sources": {}},
        )
        provider = self.mod.SubDLProvider()
        with self.assertLogs("subdl", level="WARNING") as logs:
            for block in malformed:
                response = _subdl_response({
                    "language": "FR", "name": "Movie.fr.srt", "url": "/movie.srt",
                    "subtitlePage": "/en/subtitle/1", "hi": False,
                })
                response["translation"] = block
                results = self._search(provider, response)
                self.assertEqual([item["id"] for item in results], ["Movie.fr.srt"])
                self.assertEqual(provider.drain_events(), [])
        self.assertEqual(len(logs.output), 1)

    def test_malformed_source_entries_are_skipped_and_bad_releases_are_ignored(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "sources": [
                {"n_id": True, "language": "EN", "hi": False},
                {"n_id": 2, "language": "EN", "hi": "false"},
                {"n_id": 3, "language": "EN", "hi": False, "releases": "not-a-list"},
            ],
        }

        results = self._search(provider, response)

        self.assertEqual([item["id"] for item in results], ["ai:3:FR:plain"])
        self.assertEqual(results[0]["release_info"], "")

    def test_ai_candidate_exception_does_not_discard_regular_subtitles(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response({
            "language": "FR", "name": "Movie.fr.srt", "url": "/movie.srt",
            "subtitlePage": "/en/subtitle/1", "hi": False,
        })
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 1, "language": "EN", "hi": False}],
        }
        with patch.object(self.mod, "_build_ai_candidates", side_effect=RuntimeError("private")):
            with self.assertLogs("subdl", level="WARNING") as logs:
                results = self._search(provider, response)

        self.assertEqual([item["id"] for item in results], ["Movie.fr.srt"])
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("private", "\n".join(logs.output))


class SubDLAITranslationLoggingTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _search(self, provider, response, title):
        provider._http_get_json = lambda params: response
        return provider.search(
            {"kind": "movie", "title": title, "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

    def test_not_entitled_log_is_once_per_instance_and_rearmed_by_entitled(self):
        provider = self.mod.SubDLProvider()
        not_entitled = _subdl_response()
        not_entitled["translation"] = {
            "entitled": False, "missing_languages": [], "sources": [],
            "upgrade_url": "https://subdl.com/pro?ref=bazarr",
        }
        entitled = _subdl_response()
        entitled["translation"] = {"entitled": True, "missing_languages": [], "sources": []}

        with self.assertLogs("subdl", level="INFO") as logs:
            self._search(provider, not_entitled, "Movie A")
            self._search(provider, not_entitled, "Movie B")
            self._search(provider, entitled, "Movie C")
            self._search(provider, not_entitled, "Movie D")

        self.assertEqual(sum("requires Plus or Pro" in line for line in logs.output), 2)

    def test_not_entitled_empty_sources_logs_safe_upgrade_only_once(self):
        provider = self.mod.SubDLProvider()
        upgrade_url = "https://www.subdl.com/pro/upgrade?from=account"
        response = _subdl_response()
        response["translation"] = {
            "entitled": False,
            "missing_languages": [],
            "sources": [],
            "upgrade_url": upgrade_url,
        }

        with self.assertLogs("subdl", level="INFO") as logs:
            self._search(provider, response, "Movie A")
            self._search(provider, response, "Movie B")

        self.assertEqual(len(logs.output), 1)
        self.assertIn("requires Plus or Pro", logs.output[0])
        self.assertIn(upgrade_url, logs.output[0])
        self.assertNotIn("quota is exhausted", "\n".join(logs.output))

    def test_empty_sources_log_once_for_each_distinct_reset_date(self):
        provider = self.mod.SubDLProvider()
        responses = []
        for reset in ("2030-01-01", "2030-01-01", "2030-02-01"):
            response = _subdl_response()
            response["translation"] = {
                "entitled": True, "missing_languages": ["FR"], "sources": [],
                "quota_reset_at": reset,
            }
            responses.append(response)

        with self.assertLogs("subdl", level="INFO") as logs:
            for index, response in enumerate(responses):
                self._search(provider, response, f"Movie {index}")

        reset_lines = [line for line in logs.output if "quota is exhausted" in line]
        self.assertEqual(len(reset_lines), 2)
        self.assertIn("2030-01-01", reset_lines[0])
        self.assertIn("2030-02-01", reset_lines[1])

class _FakeTranslationHTTPResponse:
    def __init__(self, body, status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self, amount=-1):
        return self._body if amount < 0 else self._body[:amount]

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class SubDLAITranslationDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.provider = self.mod.SubDLProvider()
        self.api_key = "translation-test-secret"
        self.config = {"api_key": self.api_key, "ai_translate": True,
                       "ai_translate_timeout_seconds": 60}
        self.payload = {
            "provider": "subdl", "schema": 1, "kind": "ai_translation", "n_id": 771,
            "target_language": "FR", "source_language": "EN", "hi": False,
            "season": None, "episode": None, "absolute_episode": None,
            # The short account marker the search path stamps into every AI candidate.
            "account_marker": hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:16],
        }

    def _response(self, body, status=200, headers=None):
        return _FakeTranslationHTTPResponse(body, status=status, headers=headers)

    def _patch_urlopen(self, outcomes):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        patcher = patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_post_202_already_ready_fetches_file_once_and_uses_filename_format(self):
        post = self._response(json.dumps({
            "request_id": "job-1", "job": {"status": "published", "download_ready": True},
        }).encode(), status=202)
        file_body = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
        file_response = self._response(
            file_body, headers={"Content-Disposition": 'attachment; filename="translated.vtt"'}
        )
        calls = self._patch_urlopen([post, file_response])

        result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertEqual(len(calls), 2)
        post_request, post_timeout = calls[0]
        self.assertEqual(post_request.get_method(), "POST")
        self.assertTrue(urllib.parse.urlparse(post_request.full_url).path.endswith("/pro/translate/subtitles"))
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(post_request.full_url).query),
                         {"api_key": [self.api_key]})
        self.assertEqual(json.loads(post_request.data), {"n_id": 771, "target_language": "FR"})
        self.assertGreater(post_timeout, 0)
        self.assertLessEqual(post_timeout, 30)
        self.assertTrue(urllib.parse.urlparse(calls[1][0].full_url).path.endswith("/jobs/job-1/download"))
        self.assertEqual(result["format"], "vtt")
        self.assertEqual(base64.b64decode(result["content_b64"]), file_body)
        self.assertNotIn(self.api_key, repr(result))

    def test_episode_post_includes_season_and_episode_and_queued_job_polls_until_reused(self):
        self.payload.update({"season": 2, "episode": 3, "absolute_episode": 15})
        outcomes = [
            self._response(json.dumps({"request_id": "episode-job", "job": {
                "status": "queued", "download_ready": False, "estimated_duration_ms": 4000,
            }}).encode(), status=202),
            self._response(json.dumps({"job": {"status": "running", "download_ready": False}}).encode()),
            self._response(json.dumps({"job": {"status": "publishing", "download_ready": False}}).encode()),
            self._response(json.dumps({"job": {"status": "translated", "download_ready": False}}).encode()),
            self._response(json.dumps({"job": {"status": "reused", "download_ready": True}}).encode()),
            self._response(b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"),
        ]
        calls = self._patch_urlopen(outcomes)
        now = [10.0]
        sleeps = []
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: (sleeps.append(delay), now.__setitem__(0, now[0] + delay))):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertEqual(len(calls), 6)
        self.assertEqual(json.loads(calls[0][0].data), {
            "n_id": 771, "target_language": "FR", "season": 2, "episode": 3,
        })
        self.assertEqual([urllib.parse.urlparse(item[0].full_url).path.rsplit("/", 1)[-1]
                          for item in calls[1:5]], ["episode-job"] * 4)
        self.assertEqual(sleeps, [4, 4, 4, 4])
        self.assertEqual(result["format"], "srt")

    def test_post_status_tokens_are_single_attempt_local_failures(self):
        import urllib.error

        cases = (
            (402, "translation_not_entitled", False, None),
            (429, "translation_quota_exhausted", None, True),
            (503, "provider_busy", None, None),
        )
        for status, token, entitled, exhausted in cases:
            with self.subTest(status=status):
                provider = self.mod.SubDLProvider()
                body = json.dumps({"error": token}).encode()
                error = urllib.error.HTTPError(
                    "https://api.subdl.com/api/v1/pro/translate/subtitles", status, "error", {}, io.BytesIO(body)
                )
                calls = []

                def fail_once(request, timeout=None):
                    calls.append((request, timeout))
                    raise error

                with patch.object(self.mod.urllib.request, "urlopen", side_effect=fail_once):
                    result = provider.download(self.payload, {"alpha3": "fra"}, self.config)

                self.assertIsNone(result)
                self.assertEqual(len(calls), 1)
                event = provider.drain_events()
                if entitled is not None or exhausted is not None:
                    self.assertEqual(len(event), 1)
                    self.assertIs(event[0]["entitled"], entitled)
                    self.assertIs(event[0]["exhausted"], exhausted)
                    self.assertNotIn(self.api_key, repr(event))
                else:
                    self.assertEqual(event, [])

    def test_trickling_quota_http_error_body_stays_within_deadline_and_blocks_locally(self):
        import urllib.error

        now = [0.0]
        body_parts = (b'{"error":', b'"translation_quota_exhausted"}')

        class TricklingQuotaHTTPError(urllib.error.HTTPError):
            def __init__(inner_self):
                super().__init__(
                    "https://api.subdl.com/api/v1/pro/translate/subtitles",
                    429,
                    "quota",
                    {},
                    io.BytesIO(),
                )
                inner_self.read1_calls = 0
                inner_self.unbounded_read_calls = 0

            def read1(inner_self, amount=-1):
                del amount
                inner_self.read1_calls += 1
                if inner_self.read1_calls <= len(body_parts):
                    now[0] += 29.99
                    return body_parts[inner_self.read1_calls - 1]
                return b""

            def read(inner_self, amount=-1):
                inner_self.unbounded_read_calls += 1
                now[0] = 61.0
                body = b'{"error":"translation_quota_exhausted"}'
                return body if amount < 0 else body[:amount]

        error = TricklingQuotaHTTPError()
        calls = []

        def submit_once(request, timeout=None):
            calls.append((request, timeout))
            raise error

        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.urllib.request, "urlopen", side_effect=submit_once):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

            self.assertIsNone(result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0].get_method(), "POST")
            self.assertLess(now[0], 60.0)
            self.assertEqual(error.read1_calls, 3)
            self.assertEqual(error.unbounded_read_calls, 0)
            self.assertTrue(error.fp.closed)
            self.assertEqual(self.provider._quota_blocked_until, now[0] + 900.0)
            event = self.provider.drain_events()
            self.assertEqual(len(event), 1)
            self.assertIs(event[0]["exhausted"], True)

            response = _subdl_response()
            response["translation"] = {
                "entitled": True,
                "missing_languages": ["FR"],
                "sources": [{"n_id": 771, "language": "EN", "hi": False}],
            }
            self.provider._http_get_json = lambda params: response
            results = self.provider.search(
                {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
                [{"alpha3": "fra"}],
                {"api_key": self.api_key, "ai_translate": True},
            )
            self.assertEqual(results, [])
            self.assertIs(self.provider.drain_events()[0]["exhausted"], True)

    def test_wrapped_http_error_tightens_socket_timeout_and_classifies_quota(self):
        import urllib.error

        now = [0.0]
        timeouts = []
        body_parts = (b'{"error":', b'"translation_quota_exhausted"}')

        class RecordingSocket:
            def settimeout(inner_self, timeout):
                timeouts.append(timeout)

        class RawReader:
            def __init__(inner_self):
                inner_self._sock = RecordingSocket()

        class BufferedReader:
            def __init__(inner_self):
                inner_self.raw = RawReader()

        class WrappedHTTPResponse:
            def __init__(inner_self):
                inner_self.fp = BufferedReader()
                inner_self.closed = False

            def close(inner_self):
                inner_self.closed = True

        class TricklingQuotaHTTPError(urllib.error.HTTPError):
            def __init__(inner_self):
                super().__init__(
                    "https://api.subdl.com/api/v1/pro/translate/subtitles",
                    429,
                    "quota",
                    {},
                    WrappedHTTPResponse(),
                )
                inner_self.read1_calls = 0
                inner_self.unbounded_read_calls = 0

            def read1(inner_self, amount=-1):
                del amount
                inner_self.read1_calls += 1
                if inner_self.read1_calls <= len(body_parts):
                    now[0] += 29.0
                    return body_parts[inner_self.read1_calls - 1]
                if timeouts and timeouts[-1] <= 2.0:
                    return b""
                now[0] += 29.0
                return b""

            def read(inner_self, amount=-1):
                inner_self.unbounded_read_calls += 1
                now[0] = 87.0
                body = b'{"error":"translation_quota_exhausted"}'
                return body if amount < 0 else body[:amount]

        error = TricklingQuotaHTTPError()
        calls = []

        def submit_once(request, timeout=None):
            calls.append((request, timeout))
            raise error

        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.urllib.request, "urlopen", side_effect=submit_once):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

            self.assertIsNone(result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0].get_method(), "POST")
            self.assertLess(now[0], 60.0)
            self.assertEqual(timeouts, [60.0, 31.0, 2.0])
            self.assertEqual(error.read1_calls, 3)
            self.assertEqual(error.unbounded_read_calls, 0)
            self.assertTrue(error.fp.closed)
            self.assertEqual(self.provider._quota_blocked_until, now[0] + 900.0)
            self.assertEqual(self.provider._translation_uncertainty, {})
            self.assertIs(self.provider.drain_events()[0]["exhausted"], True)

            response = _subdl_response()
            response["translation"] = {
                "entitled": True,
                "missing_languages": ["FR"],
                "sources": [{"n_id": 771, "language": "EN", "hi": False}],
            }
            self.provider._http_get_json = lambda params: response
            results = self.provider.search(
                {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
                [{"alpha3": "fra"}],
                {"api_key": self.api_key, "ai_translate": True},
            )
            self.assertEqual(results, [])
            self.assertIs(self.provider.drain_events()[0]["exhausted"], True)

    def test_real_httpresponse_wrapped_error_tightens_timeout_and_classifies_quota(self):
        import http.client
        import socket
        import urllib.error

        now = [0.0]
        timeouts = []
        body_parts = (b'{"error":', b'"translation_quota_exhausted"}')
        client_socket, peer_socket = socket.socketpair()
        self.addCleanup(client_socket.close)
        self.addCleanup(peer_socket.close)
        wrapped_response = http.client.HTTPResponse(client_socket)

        class TricklingQuotaHTTPError(urllib.error.HTTPError):
            def __init__(inner_self):
                super().__init__(
                    "https://api.subdl.com/api/v1/pro/translate/subtitles",
                    429,
                    "quota",
                    {},
                    wrapped_response,
                )
                inner_self.read1_calls = 0
                inner_self.unbounded_read_calls = 0

            def read1(inner_self, amount=-1):
                del amount
                inner_self.read1_calls += 1
                remaining_timeout = client_socket.gettimeout()
                timeouts.append(remaining_timeout)
                if remaining_timeout is not None and remaining_timeout <= 2.0:
                    return b""
                if inner_self.read1_calls <= len(body_parts):
                    now[0] += 29.0
                    return body_parts[inner_self.read1_calls - 1]
                now[0] += 29.0
                return b""

            def read(inner_self, amount=-1):
                inner_self.unbounded_read_calls += 1
                now[0] = 87.0
                body = b'{"error":"translation_quota_exhausted"}'
                return body if amount < 0 else body[:amount]

        error = TricklingQuotaHTTPError()
        calls = []

        def submit_once(request, timeout=None):
            calls.append((request, timeout))
            raise error

        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.urllib.request, "urlopen", side_effect=submit_once):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

            self.assertIsNone(result)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0].get_method(), "POST")
            self.assertLess(now[0], 60.0)
            self.assertEqual(timeouts, [60.0, 31.0, 2.0])
            self.assertEqual(error.read1_calls, 3)
            self.assertEqual(error.unbounded_read_calls, 0)
            self.assertIsNone(wrapped_response.fp)
            self.assertEqual(self.provider._quota_blocked_until, now[0] + 900.0)
            self.assertEqual(self.provider._translation_uncertainty, {})
            self.assertIs(self.provider.drain_events()[0]["exhausted"], True)

            response = _subdl_response()
            response["translation"] = {
                "entitled": True,
                "missing_languages": ["FR"],
                "sources": [{"n_id": 771, "language": "EN", "hi": False}],
            }
            self.provider._http_get_json = lambda params: response
            results = self.provider.search(
                {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
                [{"alpha3": "fra"}],
                {"api_key": self.api_key, "ai_translate": True},
            )
            self.assertEqual(results, [])
            self.assertIs(self.provider.drain_events()[0]["exhausted"], True)

    def test_post_connection_error_is_not_retried_and_never_raises(self):
        import urllib.error

        calls = self._patch_urlopen([urllib.error.URLError("private connection detail")])
        with self.assertLogs("subdl", level="WARNING") as captured:
            result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(self.api_key, "\n".join(captured.output))
        self.assertNotIn("private connection detail", "\n".join(captured.output))

    def test_five_poll_failures_stop_and_failed_job_returns_none(self):
        import urllib.error

        queued = self._response(json.dumps({"request_id": "poll-job", "job": {
            "status": "queued", "download_ready": False, "estimated_seconds": 1,
        }}).encode(), status=202)
        failures = [urllib.error.URLError("hidden") for _ in range(5)]
        calls = self._patch_urlopen([queued, *failures])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)
        self.assertIsNone(result)
        self.assertEqual(len(calls), 6)
        self.assertEqual(sum(request.get_method() == "POST" for request, _ in calls), 1)

        failed = self._response(json.dumps({"request_id": "failed-job", "job": {
            "status": "failed", "download_ready": False,
        }}).encode(), status=200)
        calls = self._patch_urlopen([failed])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(len(calls), 1)

    def test_deadline_and_invalid_download_bodies_return_none_without_exceeding_budget(self):
        queued = self._response(json.dumps({"request_id": "slow-job", "job": {
            "status": "running", "download_ready": False, "estimated_seconds": 1000,
        }}).encode(), status=202)
        running = self._response(json.dumps({"job": {
            "status": "running", "download_ready": False,
        }}).encode())
        calls = self._patch_urlopen([queued, *([running] * 8)])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)
        self.assertIsNone(result)
        self.assertLessEqual(now[0], 60)
        self.assertEqual(len(calls), 8)

        for body in (b"", b"<!doctype html><html><body>error</body></html>"):
            with self.subTest(body=body[:8]):
                ready = self._response(json.dumps({"request_id": "bad-file", "job": {
                    "status": "published", "download_ready": True,
                }}).encode(), status=200)
                file_response = self._response(body)
                calls = self._patch_urlopen([ready, file_response])
                self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
                self.assertEqual(len(calls), 2)

    def test_ai_download_switch_off_returns_before_any_request(self):
        calls = self._patch_urlopen([])
        config = {**self.config, "ai_translate": False}

        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, config))
        self.assertEqual(calls, [])

    def test_payload_without_account_marker_is_dropped_before_any_request(self):
        ready = self._response(json.dumps({"request_id": "no-marker", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
        payload = {key: value for key, value in self.payload.items() if key != "account_marker"}

        self.assertIsNone(self.provider.download(payload, {"alpha3": "fra"}, self.config))

        self.assertEqual(calls, [])

    def test_stale_marker_from_another_key_is_dropped_before_any_request(self):
        ready = self._response(json.dumps({"request_id": "other-key", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
        other_config = {**self.config, "api_key": "another-test-secret"}

        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, other_config))

        self.assertEqual(calls, [])

    def test_download_retries_idempotent_file_fetch_and_uses_content_type_fallback(self):
        import urllib.error

        ready = self._response(json.dumps({"request_id": "retry-file", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        retryable = urllib.error.HTTPError(
            "https://api.subdl.com/jobs/retry-file/download", 503, "busy", {}, io.BytesIO(b"busy"),
        )
        body = b"1\\n00:00:01,000 --> 00:00:02,000\\nHello\\n"
        file_response = self._response(body, headers={"Content-Type": "application/x-subrip; charset=utf-8"})
        calls = self._patch_urlopen([ready, retryable, file_response])
        with patch.object(self.mod.time, "sleep"):
            result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertEqual([request.get_method() for request, _ in calls], ["POST", "GET", "GET"])
        self.assertEqual(calls[1][0].full_url, calls[2][0].full_url)
        self.assertEqual(result["format"], "srt")
        self.assertEqual(base64.b64decode(result["content_b64"]), body)

    def test_application_json_error_download_body_is_rejected(self):
        ready = self._response(json.dumps({"request_id": "json-error", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        error_file = self._response(
            b'{"error":"translation_quota_exhausted"}',
            headers={"Content-Type": "application/json"},
        )
        calls = self._patch_urlopen([ready, error_file])

        result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNone(result)
        self.assertEqual(len(calls), 2)

    def test_trickling_file_read_stops_at_operation_deadline(self):
        now = [0.0]

        class TricklingResponse(_FakeTranslationHTTPResponse):
            def read(inner_self, amount=-1):
                raise AssertionError("production HTTP responses must use read1")

            def read1(inner_self, amount=-1):
                del amount
                now[0] += 10.0
                return b"subtitle chunk"

        ready = self._response(json.dumps({"request_id": "slow-read", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        file_response = TricklingResponse(b"")
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            return ready if len(calls) == 1 else file_response

        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNone(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(now[0], 60.0)
        self.assertEqual(calls[-1][1], 30)

    def test_translation_file_larger_than_bound_is_rejected(self):
        ready = self._response(json.dumps({"request_id": "too-large", "job": {
            "status": "published", "download_ready": True,
        }}).encode())
        file_response = self._response(
            b"123456789",
            headers={"Content-Type": "application/x-subrip"},
        )
        calls = self._patch_urlopen([ready, file_response])

        with patch.object(self.mod, "TRANSLATION_FILE_MAX_BYTES", 8):
            result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNone(result)
        self.assertEqual(len(calls), 2)

    def test_job_ready_at_sixty_second_poll_boundary_downloads_with_full_file_timeout(self):
        queued = self._response(json.dumps({"request_id": "boundary-60", "job": {
            "status": "queued", "download_ready": False, "estimated_seconds": 1,
        }}).encode(), status=202)
        running = self._response(json.dumps({"job": {
            "status": "running", "download_ready": False,
        }}).encode())
        ready = self._response(json.dumps({"job": {
            "status": "published", "download_ready": True,
        }}).encode())
        file_response = self._response(b"1\n00:00:01,000 --> 00:00:02,000\nSubtitle\n")
        outcomes = [queued, *([running] * 6), ready, file_response]
        now = [0.0]
        poll_count = [0]
        calls = []

        def fake_urlopen(request, timeout=None):
            path = urllib.parse.urlparse(request.full_url).path
            calls.append((request, timeout, now[0]))
            outcome = outcomes.pop(0)
            if request.get_method() == "GET" and not path.endswith("/download"):
                poll_count[0] += 1
                if poll_count[0] == 7:
                    now[0] = 30.0
            return outcome

        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                with patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen):
                    result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        polls = calls[1:-1]
        self.assertEqual(len(polls), 7)
        self.assertEqual(polls[-1][2], 25.0)
        self.assertEqual(polls[-1][1], 5)
        self.assertEqual(calls[-1][2], 30.0)
        self.assertEqual(calls[-1][1], 30)

    def test_poll_reserves_at_least_thirty_seconds_for_file_download(self):
        self.config["ai_translate_timeout_seconds"] = 120
        queued = self._response(json.dumps({"request_id": "boundary", "estimated_duration_ms": 999999,
            "job": {"status": "queued", "download_ready": False}}).encode(), status=202)
        running = self._response(json.dumps({"job": {"status": "running", "download_ready": False}}).encode())
        ready = self._response(json.dumps({"job": {"status": "published", "download_ready": True}}).encode())
        file_response = self._response(b"subtitle")
        calls = self._patch_urlopen([queued, *([running] * 21), ready, file_response])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        poll_calls = calls[1:-1]
        self.assertEqual(len(poll_calls), 22)
        self.assertEqual(poll_calls[-1][1], 5)
        self.assertEqual(calls[-1][1], 30)

class SubDLAITranslationLifecycleTests(unittest.TestCase):

    def test_translation_quota_failure_does_not_throttle_ordinary_subdl_search(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 429, "quota", {},
            io.BytesIO(b'{"error":"translation_quota_exhausted"}'),
        )
        self._patch_urlopen([error])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))

        item = {
            "language": "FR", "name": "Movie.fr.srt", "url": "/subtitle/movie.srt",
            "subtitlePage": "/en/subtitle/movie", "hi": False,
        }
        self.provider._http_get_json = lambda params: _subdl_response(item)
        results = self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": self.key, "ai_translate": False},
        )

        self.assertEqual([item["id"] for item in results], ["Movie.fr.srt"])
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.provider = self.mod.SubDLProvider()
        self.key = "lifecycle-secret-key"
        self.config = {"api_key": self.key, "ai_translate": True,
                       "ai_translate_timeout_seconds": "60"}
        self.payload = {
            "provider": "subdl", "schema": 1, "kind": "ai_translation", "n_id": 771,
            "target_language": "FR", "hi": False, "season": None, "episode": None,
            # The short account marker the search path stamps into every AI candidate.
            "account_marker": hashlib.sha256(self.key.encode("utf-8")).hexdigest()[:16],
        }

    def _response(self, data, status=200):
        return _FakeTranslationHTTPResponse(json.dumps(data).encode(), status=status)

    def _patch_urlopen(self, outcomes):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append((request, timeout))
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        patcher = patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def _search(self):
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        return self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {**self.config, "ai_translate": True},
        )

    def test_deadline_then_repeat_download_polls_remembered_job_without_post(self):
        queued = self._response({"request_id": "remember-me", "estimated_duration_ms": 120000,
                                 "job": {"status": "queued", "download_ready": False}}, status=202)
        running = self._response({"job": {"status": "running", "download_ready": False}})
        first_calls = self._patch_urlopen([queued, *([running] * 8)])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
                self.assertLessEqual(now[0], 60)
                self.assertEqual(sum(request.get_method() == "POST" for request, _ in first_calls), 1)

                second_calls = self._patch_urlopen([
                    self._response({"job": {"status": "published", "download_ready": True}}),
                    _FakeTranslationHTTPResponse(b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"),
                ])
                result = self.provider.download(self.payload, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        self.assertTrue(all(request.get_method() == "GET" for request, _ in second_calls))
        self.assertTrue(all("remember-me" in request.full_url for request, _ in second_calls))

    def test_poll_404_marks_uncertainty_and_blocks_resubmit_until_ttl(self):
        import urllib.error

        queued = self._response({"request_id": "gone", "job": {"status": "queued"}}, status=202)
        missing = urllib.error.HTTPError("https://api.subdl.com/job/gone", 404, "missing", {}, io.BytesIO(b""))
        first_calls = self._patch_urlopen([queued, missing])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
                self.assertEqual(len(first_calls), 2)
                self.assertEqual(self.provider._translation_jobs, {})
                self.assertEqual(len(self.provider._translation_uncertainty), 1)

                second_calls = self._patch_urlopen([])
                self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
                self.assertEqual(second_calls, [])

                now[0] = 86410.0
                third_calls = self._patch_urlopen([
                    self._response({"request_id": "new-job", "job": {
                        "status": "published", "download_ready": True,
                    }}),
                    _FakeTranslationHTTPResponse(b"subtitle"),
                ])
                self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(third_calls[0][0].get_method(), "POST")

    def test_uncertain_submit_suppresses_candidate_and_download_until_ttl(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 503, "busy", {},
            io.BytesIO(b'{"error":"provider_busy"}'),
        )
        calls = self._patch_urlopen([error])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
            self.assertEqual(len(calls), 1)
            self.assertEqual(self._search(), [])
            later_calls = self._patch_urlopen([])
            self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
            self.assertEqual(later_calls, [])
            now[0] = 86401.0
            self.assertEqual(len(self._search()), 1)

    def test_refused_before_send_does_not_mark_job_uncertain(self):
        import urllib.error

        first_calls = self._patch_urlopen([urllib.error.URLError(ConnectionRefusedError("refused"))])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(len(first_calls), 1)
        self.assertEqual(len(self._search()), 1)

        second_calls = self._patch_urlopen([
            self._response({"request_id": "accepted", "job": {"status": "published", "download_ready": True}}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])
        self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(second_calls[0][0].get_method(), "POST")

    def test_successful_submit_decrements_known_quota_after_drain_and_switch_off_clears(self):
        search_response = _subdl_response()
        search_response["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "remaining": 1, "limit": 2,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: search_response
        self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "ai_translate": True},
        )
        self.assertEqual(self.provider.drain_events()[0]["remaining"], 1)

        calls = self._patch_urlopen([
            self._response({"request_id": "spent", "job": {"status": "published", "download_ready": True}}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])
        self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(sum(request.get_method() == "POST" for request, _ in calls), 1)
        event = self.provider.drain_events()[0]
        self.assertEqual(event["remaining"], 0)
        self.assertIs(event["exhausted"], True)
        self.assertEqual(self.provider.drain_events(), [])

        self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "ai_translate": False},
        )
        self.assertIsNone(self.provider._quota_status)
        self.assertEqual(self.provider.drain_events(), [])

    def test_quota_pause_applies_only_to_the_refused_account(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 429, "quota", {},
            io.BytesIO(b'{"error":"translation_quota_exhausted"}'),
        )
        self._patch_urlopen([error])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.provider.drain_events()
        self.assertEqual(self._search(), [])

        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        other = self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "api_key": "another-account-key"},
        )

        self.assertEqual([item["id"] for item in other], ["ai:771:FR:plain"])
        self.assertIs(self.provider.drain_events()[0]["exhausted"], False)

    def test_polling_honors_the_configured_wait(self):
        queued = self._response({"request_id": "long-job", "job": {
            "status": "queued", "download_ready": False,
        }}, status=202)
        running = self._response({"job": {"status": "running", "download_ready": False}})
        ready = self._response({"job": {"status": "published", "download_ready": True}})
        calls = self._patch_urlopen([
            queued, *([running] * 80), ready,
            _FakeTranslationHTTPResponse(b"1\n00:00:01,000 --> 00:00:02,000\nLate\n"),
        ])
        now = [0.0]
        config = {**self.config, "ai_translate_timeout_seconds": "600"}
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                result = self.provider.download(self.payload, {"alpha3": "fra"}, config)

        self.assertIsNotNone(result)
        self.assertGreater(now[0], 300)
        self.assertLessEqual(now[0], 600)
        self.assertEqual(sum(request.get_method() == "POST" for request, _ in calls), 1)

    def test_translation_state_is_kept_per_api_key(self):
        import urllib.error

        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 503, "busy", {},
            io.BytesIO(b'{"error":"provider_busy"}'),
        )
        self._patch_urlopen([error])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(self._search(), [])

        other_config = {**self.config, "api_key": "another-account-key"}
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        offered = self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], other_config,
        )
        self.assertEqual([item["id"] for item in offered], ["ai:771:FR:plain"])

        queued = self._response({"request_id": "other-account-job", "job": {
            "status": "published", "download_ready": True,
        }}, status=202)
        calls = self._patch_urlopen([queued, _FakeTranslationHTTPResponse(b"subtitle")])
        self.assertIsNotNone(self.provider.download(
            offered[0]["provider_payload"], {"alpha3": "fra"}, other_config,
        ))
        self.assertEqual(calls[0][0].get_method(), "POST")

        # The first account keeps its own marker; the second account's job is not
        # polled with the first account's key.
        self.assertEqual(self._search(), [])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        for mapping in (self.provider._translation_jobs, self.provider._translation_uncertainty):
            self.assertNotIn(self.key, repr(mapping))
            self.assertNotIn("another-account-key", repr(mapping))

    def test_uncertainty_suppresses_same_episode_but_not_another_episode(self):
        import urllib.error

        self.payload.update({"season": 2, "episode": 3})
        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 503, "busy", {}, io.BytesIO(b'{"error":"busy"}'),
        )
        self._patch_urlopen([error])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))

        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response

        def search_episode(episode):
            return self.provider.search(
                {"kind": "episode", "series": "Show", "season": 2, "episode": episode,
                 "series_imdb_id": "tt0944947"},
                [{"alpha3": "fra"}], {**self.config, "ai_translate": True},
            )

        self.assertEqual(search_episode(3), [])
        other_episode = search_episode(4)
        self.assertEqual(other_episode[0]["id"], "ai:771:FR:plain")
        self.assertEqual(other_episode[0]["provider_payload"]["episode"], 4)

    def _candidate_payload_from_search(self, api_key):
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        candidates = self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": api_key, "ai_translate": True},
        )
        return candidates[0]["provider_payload"]

    def _episode_payload(self, n_id, **overrides):
        payload = dict(self.payload)
        payload.update({"n_id": n_id, "season": 2, "episode": 3})
        payload.update(overrides)
        return payload

    def _leave_source_job_running(self, request_id):
        payload = self._episode_payload(1001)
        queued = self._response({"request_id": request_id, "job": {
            "status": "queued", "download_ready": False,
        }}, status=202)
        running = self._response({"job": {"status": "running", "download_ready": False}})
        calls = self._patch_urlopen([queued, *([running] * 12)])
        self.assertIsNone(self.provider.download(payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(calls[0][0].get_method(), "POST")
        return payload

    def _movie_payload(self, n_id, media_identity, **overrides):
        payload = dict(self.payload)
        payload.update({"n_id": n_id, "media_identity": media_identity})
        payload.update(overrides)
        return payload

    def _leave_job_running(self, payload, request_id):
        queued = self._response({"request_id": request_id, "job": {
            "status": "queued", "download_ready": False,
        }}, status=202)
        running = self._response({"job": {"status": "running", "download_ready": False}})
        calls = self._patch_urlopen([queued, *([running] * 12)])
        # The virtual clock stays patched for the rest of the test, exactly as
        # the callers of _leave_source_job_running keep theirs: the job state
        # this leaves behind carries virtual timestamps, and un-patching here
        # would let the real clock prune it before the assertions below.
        now = [0.0]
        clock = patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0])
        sleeper = patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay))
        clock.start()
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.addCleanup(clock.stop)
        self.assertIsNone(self.provider.download(payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_media_identity_names_imdb_else_normalized_title(self):
        self.assertEqual(
            self.mod._media_identity({"kind": "movie", "imdb_id": "TT0133093"}),
            "imdb:tt0133093",
        )
        self.assertEqual(
            self.mod._media_identity({"kind": "movie", "title": "  Some   Movie "}),
            "title:some movie",
        )
        self.assertEqual(
            self.mod._media_identity(
                {"kind": "episode", "series": "Show", "series_imdb_id": "TT0944947"}
            ),
            "imdb:tt0944947",
        )
        self.assertEqual(
            self.mod._media_identity({"kind": "episode", "series": "  Another   Show "}),
            "title:another show",
        )
        self.assertIsNone(self.mod._media_identity({"kind": "movie"}))
        self.assertIsNone(self.mod._media_identity(None))

    def test_search_stamps_media_identity_into_candidate_payload(self):
        payload = self._candidate_payload_from_search(self.key)
        self.assertEqual(payload["media_identity"], "imdb:tt1234567")

    def test_scope_key_separates_unrelated_media_and_coalesces_sources(self):
        first = self._movie_payload(1001, "imdb:tt1111111")
        second = self._movie_payload(1002, "imdb:tt2222222")
        another_source = self._movie_payload(1003, "imdb:tt1111111")

        self.assertNotEqual(
            self.provider._translation_scope_key(first, self.key),
            self.provider._translation_scope_key(second, self.key),
        )
        # Two sources for the same title still share one translation budget.
        self.assertEqual(
            self.provider._translation_scope_key(first, self.key),
            self.provider._translation_scope_key(another_source, self.key),
        )
        # Two series separate by identity, not by their season and episode numbers.
        episode_one = self._episode_payload(1001, media_identity="imdb:tt1111111")
        episode_two = self._episode_payload(1002, media_identity="imdb:tt2222222")
        self.assertNotEqual(
            self.provider._translation_scope_key(episode_one, self.key),
            self.provider._translation_scope_key(episode_two, self.key),
        )
        # Payloads minted before the identity field keep a None slot, so they
        # collide with no identity-carrying payload.
        legacy = dict(self.payload)
        legacy_scope = self.provider._translation_scope_key(legacy, self.key)
        for payload in (first, second, episode_one, episode_two):
            self.assertNotEqual(
                self.provider._translation_scope_key(payload, self.key), legacy_scope
            )

    def test_running_job_for_one_movie_does_not_block_another_movie(self):
        first = self._movie_payload(1001, "imdb:tt1111111")
        self._leave_job_running(first, "first-movie-job")

        second = self._movie_payload(1002, "imdb:tt2222222")
        calls = self._patch_urlopen([
            self._response({"request_id": "second-movie-job", "job": {
                "status": "published", "download_ready": True,
            }}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])

        result = self.provider.download(second, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_running_job_for_one_series_does_not_block_same_numbered_episode_of_another_series(self):
        first = self._episode_payload(1001, media_identity="imdb:tt1111111")
        self._leave_job_running(first, "first-series-job")

        second = self._episode_payload(1002, media_identity="imdb:tt2222222")
        calls = self._patch_urlopen([
            self._response({"request_id": "second-series-job", "job": {
                "status": "published", "download_ready": True,
            }}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])

        result = self.provider.download(second, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_running_job_for_one_movie_still_blocks_another_source_for_the_same_movie(self):
        first = self._movie_payload(1001, "imdb:tt1111111")
        self._leave_job_running(first, "first-source-job")

        same_movie_other_source = self._movie_payload(1002, "imdb:tt1111111")
        calls = self._patch_urlopen([
            self._response({"request_id": "unused-job", "job": {
                "status": "published", "download_ready": True,
            }}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])

        self.assertIsNone(
            self.provider.download(same_movie_other_source, {"alpha3": "fra"}, self.config)
        )
        self.assertEqual(calls, [])

    def test_legacy_payload_without_identity_stops_blocking_identity_payloads(self):
        legacy = dict(self.payload)
        self._leave_job_running(legacy, "legacy-job")

        fresh = self._movie_payload(1002, "imdb:tt1234567")
        calls = self._patch_urlopen([
            self._response({"request_id": "fresh-job", "job": {
                "status": "published", "download_ready": True,
            }}),
            _FakeTranslationHTTPResponse(b"subtitle"),
        ])

        result = self.provider.download(fresh, {"alpha3": "fra"}, self.config)

        self.assertIsNotNone(result)
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_candidate_found_under_one_key_sends_no_request_under_another_key(self):
        payload = self._candidate_payload_from_search("first-account-key")
        ready = self._response({"request_id": "second-key-job", "job": {
            "status": "published", "download_ready": True,
        }})
        calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
        other_config = {**self.config, "api_key": "second-account-key"}

        self.assertIsNone(self.provider.download(payload, {"alpha3": "fra"}, other_config))

        self.assertEqual(calls, [])

    def test_candidate_downloaded_under_its_own_key_submits_once(self):
        payload = self._candidate_payload_from_search("first-account-key")
        ready = self._response({"request_id": "own-key-job", "job": {
            "status": "published", "download_ready": True,
        }})
        calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])

        result = self.provider.download(
            payload, {"alpha3": "fra"}, {"api_key": "first-account-key", "ai_translate": True},
        )

        self.assertIsNotNone(result)
        self.assertEqual([request.get_method() for request, _ in calls], ["POST", "GET"])

    def test_running_job_for_one_source_blocks_a_submit_for_another_source(self):
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self._leave_source_job_running("source-a-job")

                ready = self._response({"request_id": "source-b-job", "job": {
                    "status": "published", "download_ready": True,
                }})
                calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])

                self.assertIsNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
        self.assertEqual(calls, [])

    def test_running_job_still_submits_another_target_language_or_hi_class(self):
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self._leave_source_job_running("source-a-job")

                for payload in (
                    self._episode_payload(1002, target_language="ES"),
                    self._episode_payload(1003, hi=True),
                ):
                    with self.subTest(n_id=payload["n_id"]):
                        ready = self._response({"request_id": "source-b-job", "job": {
                            "status": "published", "download_ready": True,
                        }})
                        calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])

                        self.assertIsNotNone(self.provider.download(payload, {"alpha3": "fra"}, self.config))
                        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_job_block_lifts_once_the_job_is_published(self):
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                first = self._leave_source_job_running("source-a-job")

                blocked_calls = self._patch_urlopen([])
                self.assertIsNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
                self.assertEqual(blocked_calls, [])

                published = self._response({"job": {"status": "published", "download_ready": True}})
                first_calls = self._patch_urlopen([published, _FakeTranslationHTTPResponse(b"subtitle")])
                self.assertIsNotNone(self.provider.download(first, {"alpha3": "fra"}, self.config))
                self.assertTrue(all(request.get_method() == "GET" for request, _ in first_calls))

                ready = self._response({"request_id": "source-b-job", "job": {
                    "status": "published", "download_ready": True,
                }})
                calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
                self.assertIsNotNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_job_block_lifts_when_the_job_fails(self):
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                first = self._leave_source_job_running("source-a-job")

                failed = self._response({"job": {"status": "failed", "download_ready": False}})
                calls = self._patch_urlopen([failed])
                self.assertIsNone(self.provider.download(first, {"alpha3": "fra"}, self.config))
                self.assertEqual(self.provider._translation_jobs, {})
                self.assertEqual(self.provider._translation_uncertainty, {})

                ready = self._response({"request_id": "source-b-job", "job": {
                    "status": "published", "download_ready": True,
                }})
                other_calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
                self.assertIsNotNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
        self.assertEqual(other_calls[0][0].get_method(), "POST")

    def test_job_block_lifts_when_the_remembered_job_expires(self):
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self._leave_source_job_running("source-a-job")

                blocked_calls = self._patch_urlopen([])
                self.assertIsNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
                self.assertEqual(blocked_calls, [])

                now[0] = 86401.0
                ready = self._response({"request_id": "source-b-job", "job": {
                    "status": "published", "download_ready": True,
                }})
                calls = self._patch_urlopen([ready, _FakeTranslationHTTPResponse(b"subtitle")])
                self.assertIsNotNone(self.provider.download(
                    self._episode_payload(1002), {"alpha3": "fra"}, self.config,
                ))
        self.assertEqual(calls[0][0].get_method(), "POST")

    def test_failed_job_status_clears_the_job_without_leaving_a_marker(self):
        queued = self._response({"request_id": "doomed-job", "job": {
            "status": "queued", "download_ready": False,
        }}, status=202)
        failed = self._response({"job": {"status": "failed", "download_ready": False}})
        calls = self._patch_urlopen([queued, failed])
        with patch.object(self.mod.time, "sleep"):
            self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.provider._translation_jobs, {})
        self.assertEqual(self.provider._translation_uncertainty, {})

    def test_uncertain_submit_clears_untrusted_quota_counts(self):
        import urllib.error

        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "remaining": 4, "limit": 8,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "ai_translate": True},
        )
        self.provider.drain_events()

        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 503, "busy", {}, io.BytesIO(b'{"error":"busy"}'),
        )
        self._patch_urlopen([error])
        self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(self.provider.drain_events(), [{
            "type": "translation_quota", "entitled": True, "exhausted": None,
            "remaining": None, "limit": 8, "reset_at": None,
        }])

    def test_unknown_count_reports_unknown_exhaustion_and_reused_emits_nothing(self):
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"],
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: response
        self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "ai_translate": True},
        )
        self.provider.drain_events()
        successful = self._response({"request_id": "unknown-count", "job": {
            "status": "published", "download_ready": True,
        }})
        self._patch_urlopen([successful, _FakeTranslationHTTPResponse(b"subtitle")])
        self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(self.provider.drain_events(), [{
            "type": "translation_quota", "entitled": True, "exhausted": None,
            "remaining": None, "limit": None, "reset_at": None,
        }])

        known = _subdl_response()
        known["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "remaining": 3,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        self.provider._http_get_json = lambda params: known
        self.provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {**self.config, "ai_translate": True},
        )
        self.provider.drain_events()
        reused = self._response({"request_id": "reused", "reused": True, "job": {
            "status": "reused", "download_ready": True,
        }})
        self._patch_urlopen([reused, _FakeTranslationHTTPResponse(b"subtitle")])
        self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
        self.assertEqual(self.provider._quota_status["remaining"], 3)
        self.assertEqual(self.provider.drain_events(), [])

    def test_secret_sentinel_is_absent_from_candidates_events_state_and_logs(self):
        import urllib.error

        sentinel = "SENTINEL-SUBDL-API-KEY-DO-NOT-LEAK"
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True, "missing_languages": ["FR"], "quota_reset_at": sentinel,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response
        candidates = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}], {"api_key": sentinel, "ai_translate": True},
        )
        events = provider.drain_events()
        error = urllib.error.HTTPError(
            "https://api.subdl.com/translation", 429, "error", {},
            io.BytesIO(json.dumps({"error": sentinel}).encode()),
        )
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=error):
            with self.assertLogs("subdl", level="WARNING") as logs:
                provider.download(candidates[0]["provider_payload"], {"alpha3": "fra"},
                                  {"api_key": sentinel, "ai_translate": True})
        for value in (candidates, events, provider.__dict__, logs.output):
            self.assertNotIn(sentinel, repr(value))

    def test_legacy_candidate_shape_retains_host_fields_and_exact_ai_flag(self):
        candidate = self._search()[0]
        for field in (
            "provider", "id", "language", "release_info", "filename", "matches", "score",
            "score_without_hash", "score_out_of", "hash_verifiable",
            "hearing_impaired_verifiable", "hearing_impaired", "display", "provider_payload",
        ):
            self.assertIn(field, candidate)
        self.assertIs(candidate["ai_translated"], True)
        self.assertNotIn("machine_translated", candidate)
    def test_timeout_unreadable_success_and_unknown_error_mark_uncertainty_without_retry(self):
        import urllib.error

        ambiguous = (
            self.mod.socket.timeout("submission timed out"),
            _FakeTranslationHTTPResponse(b"not-json", status=202),
            urllib.error.HTTPError(
                "https://api.subdl.com/translation", 418, "unknown", {},
                io.BytesIO(b'{"error":"new_error_token"}'),
            ),
        )
        for index, outcome in enumerate(ambiguous):
            with self.subTest(index=index):
                provider = self.mod.SubDLProvider()
                payload = dict(self.payload)
                calls = []

                def submit_once(request, timeout=None):
                    calls.append((request, timeout))
                    raise outcome if isinstance(outcome, Exception) else AssertionError("unexpected response")

                if not isinstance(outcome, Exception):
                    def submit_once(request, timeout=None):
                        calls.append((request, timeout))
                        return outcome

                with patch.object(self.mod.urllib.request, "urlopen", side_effect=submit_once):
                    result = provider.download(payload, {"alpha3": "fra"}, self.config)
                self.assertIsNone(result)
                self.assertEqual(len(calls), 1)

                retry_calls = []
                def unexpected_retry(request, timeout=None):
                    retry_calls.append((request, timeout))
                    raise AssertionError("uncertain submit must not be repeated")

                with patch.object(self.mod.urllib.request, "urlopen", side_effect=unexpected_retry):
                    self.assertIsNone(provider.download(payload, {"alpha3": "fra"}, self.config))
                self.assertEqual(retry_calls, [])

    def test_remembered_job_expires_after_24_hours_and_state_stays_bounded(self):
        queued = self._response({"request_id": "old-job", "job": {
            "status": "queued", "download_ready": False,
        }}, status=202)
        running = self._response({"job": {"status": "running", "download_ready": False}})
        first_calls = self._patch_urlopen([queued, *([running] * 8)])
        now = [0.0]
        with patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with patch.object(self.mod.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)):
                self.assertIsNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))
                self.assertEqual(first_calls[0][0].get_method(), "POST")
                now[0] = 86401.0
                second_calls = self._patch_urlopen([
                    self._response({"request_id": "new-job", "job": {
                        "status": "published", "download_ready": True,
                    }}),
                    _FakeTranslationHTTPResponse(b"subtitle"),
                ])
                self.assertIsNotNone(self.provider.download(self.payload, {"alpha3": "fra"}, self.config))

        self.assertEqual(second_calls[0][0].get_method(), "POST")
        self.assertEqual(len(self.provider._translation_jobs), 1)
        for index in range(300):
            self.provider._remember_translation_job((str(index), "FR", None, None), f"job-{index}", 90000)
        self.assertLessEqual(len(self.provider._translation_jobs), self.mod.TRANSLATION_STATE_MAX_ITEMS)
        self.assertNotIn(("0", "FR", None, None), self.provider._translation_jobs)


class SubDLDownloadHeaderAndRefusalTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.provider = self.mod.SubDLProvider()

    def test_download_sends_api_key_header_for_signed_and_unsigned_subdl_urls(self):
        srt = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        cases = (
            ("/subtitle/1234567-890123.zip", True, "https://dl.subdl.com/subtitle/1234567-890123.zip?api_key=fake-key"),
            ("/subtitle/abc123/file1", True, "https://dl.subdl.com/subtitle/abc123/file1?api_key=fake-key"),
            ("/subtitle/abc123/file1", False, "https://dl.subdl.com/subtitle/abc123/file1"),
            ("https://cdn.subdl.com/subtitle/abc123/file1.srt", False, "https://cdn.subdl.com/subtitle/abc123/file1.srt"),
        )
        for download_url, signed, expected_url in cases:
            with self.subTest(download_url=download_url, signed=signed):
                captured = []

                def fake_urlopen(request, timeout=None):
                    del timeout
                    captured.append(request)
                    return _FakeResponse(srt)

                with patch.object(self.mod.urllib.request, "urlopen", side_effect=fake_urlopen):
                    result = self.provider.download(
                        {
                            "provider": "subdl",
                            "schema": 1,
                            "download_url": download_url,
                            "download_url_signed": signed,
                            "format": "srt",
                        },
                        {"alpha3": "eng"},
                        {"api_key": "fake-key"},
                    )

                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0].full_url, expected_url)
                self.assertEqual(captured[0].get_header("X-api-key"), "fake-key")
                self.assertEqual(base64.b64decode(result["content_b64"]), srt)

    def test_download_keeps_api_key_header_on_https_subdl_redirect_and_blocks_other_hosts(self):
        handler = self.mod._DownloadRedirectHandler()
        request = self.mod.urllib.request.Request(
            "https://dl.subdl.com/subtitle/abc123/file1",
            headers={"User-Agent": "UA", "x-api-key": "fake-key"},
        )

        same_domain = handler.redirect_request(
            request, None, 302, "Found", {}, "https://files.subdl.com/abc123/file1.srt",
        )
        self.assertIsNotNone(same_domain)
        self.assertEqual(same_domain.full_url, "https://files.subdl.com/abc123/file1.srt")
        self.assertEqual(same_domain.get_header("X-api-key"), "fake-key")

        for disallowed in (
            "https://example.com/files/file1.srt",
            "https://dl.subdl.com.example.com/file1.srt",
            "http://dl.subdl.com/subtitle/abc123/file1",
            "http://127.0.0.1/file1.srt",
        ):
            with self.subTest(disallowed=disallowed):
                self.assertIsNone(
                    handler.redirect_request(request, None, 302, "Found", {}, disallowed)
                )

        with patch.object(self.mod.urllib.request, "urlopen", side_effect=AssertionError("must not fetch")):
            for url in ("https://example.com/sub.srt", "http://dl.subdl.com/sub.srt"):
                with self.assertRaisesRegex(ValueError, "subdl.com host"):
                    self.provider._http_get_bytes(url, api_key="fake-key")

    def test_download_redirect_error_raises_service_unavailable(self):
        error = _http_error(302, b"", headers={"Location": "https://dl.subdl.com/subtitle/loop"})
        self.addCleanup(error.close)
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(self.mod.ServiceUnavailable):
                self.provider._http_get_bytes("https://dl.subdl.com/subtitle/loop", api_key="fake-key")

    def test_download_token_required_raises_authentication_error_with_guidance(self):
        secret = "deleted-secret-key-999"
        payload = {
            "status": False,
            "error": "download_token_required",
            "message": f"Download this subtitle from its page, or with an API key ({secret}).",
            "page": "https://subdl.com/s/info/abc123",
        }
        error = _http_error(403, json.dumps(payload).encode("utf-8"))
        self.addCleanup(error.close)

        with patch.object(self.mod.urllib.request, "urlopen", side_effect=error) as mock_open:
            with patch.object(self.mod.time, "sleep") as sleep:
                with self.assertRaises(self.mod.AuthenticationError) as raised:
                    self.provider.download(
                        {
                            "provider": "subdl",
                            "schema": 1,
                            "download_url": "/subtitle/abc123/file1",
                            "download_url_signed": True,
                            "format": "srt",
                        },
                        {"alpha3": "eng"},
                        {"api_key": secret},
                    )

        self.assertEqual(mock_open.call_count, 1)
        sleep.assert_not_called()
        message = str(raised.exception)
        self.assertEqual(type(raised.exception).__name__, "AuthenticationError")
        self.assertIsInstance(raised.exception, ValueError)
        self.assertIn("check the SubDL API key in the provider settings", message)
        self.assertIn("Download this subtitle from its page", message)
        self.assertNotIn(secret, message)

    def test_download_token_required_without_message_uses_clear_guidance(self):
        error = _http_error(
            403, json.dumps({"status": False, "error": "download_token_required"}).encode("utf-8")
        )
        self.addCleanup(error.close)

        with patch.object(self.mod.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(self.mod.AuthenticationError) as raised:
                self.provider.download(
                    {
                        "provider": "subdl",
                        "schema": 1,
                        "download_url": "/subtitle/abc123/file1",
                        "format": "srt",
                    },
                    {"alpha3": "eng"},
                    {"api_key": "fake-key"},
                )

        self.assertTrue(
            str(raised.exception).endswith("check the SubDL API key in the provider settings")
        )

    def test_json_403_auth_verdict_raises_authentication_error(self):
        error = _http_error(
            403,
            json.dumps({"status": False, "error": "invalid_api_key", "message": "Invalid API key"}).encode("utf-8"),
        )
        self.addCleanup(error.close)
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(self.mod.AuthenticationError) as raised:
                self.provider._http_get_json({"api_key": "bad-key"})
        self.assertEqual(str(raised.exception), "Invalid API key")

    def test_anonymous_download_limit_exceeded_maps_to_download_limit_exceeded(self):
        payload = {
            "error": "download_limit_exceeded",
            "limit": 300,
            "message": "This network has used today's 300 free downloads. The limit resets in about 2 hours.",
        }
        errors = [_http_error(429, json.dumps(payload).encode("utf-8")) for _ in range(3)]
        for err in errors:
            self.addCleanup(err.close)

        with patch.object(self.mod.urllib.request, "urlopen", side_effect=errors):
            with patch.object(self.mod.time, "sleep"):
                with self.assertRaises(self.mod.DownloadLimitExceeded) as raised:
                    self.provider.download(
                        {
                            "provider": "subdl",
                            "schema": 1,
                            "download_url": "/subtitle/abc123/file1",
                            "format": "srt",
                        },
                        {"alpha3": "eng"},
                        {"api_key": "fake-key"},
                    )

        self.assertIn("SubDL daily limit for downloads without a usable API key reached", str(raised.exception))
        self.assertIn(payload["message"], str(raised.exception))


class SubDLSeriesTmdbKeyAndLimitTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)
        self.provider = self.mod.SubDLProvider()

    def _episode_item(self):
        return {
            "name": "SUBDL::some-show-s01e02.zip",
            "url": "/subtitle/1-2.zip",
            "subtitlePage": "/s/info/a/b",
            "language": "EN",
            "author": "someone",
            "releases": ["Some.Show.S01E02.720p.WEB.H264-GRP"],
            "season": 1,
            "episode": 2,
            "episode_from": 2,
            "episode_end": 2,
        }

    def test_api_key_is_trimmed_and_blank_raises_configuration_error(self):
        calls = []
        self.provider._http_get_json = lambda params: calls.append(dict(params)) or _subdl_response()
        self.provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "eng"}],
            {"api_key": "  fake-key\n"},
        )
        self.assertEqual(calls[0]["api_key"], "fake-key")

        download_requests = []
        with patch.object(
            self.mod.urllib.request,
            "urlopen",
            side_effect=lambda req, timeout=None: download_requests.append(req) or _FakeResponse(b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"),
        ):
            self.provider.download(
                {"provider": "subdl", "schema": 1, "download_url": "/subtitle/1.srt", "format": "srt"},
                {"alpha3": "eng"},
                {"api_key": "\t fake-key \r\n"},
            )
        self.assertEqual(download_requests[0].get_header("X-api-key"), "fake-key")

        for bad_config in ({}, {"api_key": ""}, {"api_key": "   \n\t "}):
            with self.subTest(bad_config=bad_config):
                with self.assertRaises(self.mod.ConfigurationError):
                    self.provider.search(
                        {"kind": "movie", "title": "Dune"},
                        [{"alpha3": "eng"}],
                        bad_config,
                    )

    def test_series_without_imdb_id_searches_by_tmdb_id(self):
        calls = []
        self.provider._http_get_json = lambda params: calls.append(dict(params)) or _subdl_response(self._episode_item())

        results = self.provider.search(
            {
                "kind": "episode",
                "series": "Some Show",
                "series_tmdb_id": 4242,
                "season": 1,
                "episode": 2,
                "year": 2020,
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tmdb_id"], 4242)
        self.assertEqual(calls[0]["type"], "tv")
        self.assertNotIn("film_name", calls[0])
        self.assertNotIn("imdb_id", calls[0])
        self.assertEqual(len(results), 1)
        self.assertTrue({"series", "season", "episode", "year"} <= set(results[0]["matches"]))
        self.assertNotIn("series_imdb_id", results[0]["matches"])

    def test_series_imdb_id_wins_over_tmdb_id(self):
        calls = []
        self.provider._http_get_json = lambda params: calls.append(dict(params)) or _subdl_response()

        self.provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "series_imdb_id": "tt0944947",
                "series_tmdb_id": 1399,
                "season": 3,
                "episode": 10,
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["imdb_id"], "tt0944947")
        self.assertNotIn("tmdb_id", calls[0])
        self.assertNotIn("film_name", calls[0])

    def test_unknown_series_tmdb_id_falls_back_to_series_name(self):
        for empty_reply in (
            {"status": False, "error": "can't find movie or tv"},
            {"status": True, "subtitles": []},
        ):
            with self.subTest(empty_reply=empty_reply):
                calls = []

                def stub(params):
                    calls.append(dict(params))
                    if "tmdb_id" in params:
                        return empty_reply
                    return _subdl_response(self._episode_item())

                self.provider._http_get_json = stub
                results = self.provider.search(
                    {
                        "kind": "episode",
                        "series": "Some Show",
                        "series_tmdb_id": 4242,
                        "season": 1,
                        "episode": 2,
                        "year": 2020,
                    },
                    [{"alpha3": "eng"}],
                    {"api_key": "fake-key"},
                )

                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0]["tmdb_id"], 4242)
                self.assertEqual(calls[1]["film_name"], "Some Show")
                self.assertEqual(calls[1]["season_number"], 1)
                self.assertEqual(calls[1]["episode_number"], 2)
                self.assertNotIn("tmdb_id", calls[1])
                self.assertEqual(len(results), 1)
                self.assertTrue({"series", "season", "episode"} <= set(results[0]["matches"]))
                self.assertNotIn("series_imdb_id", results[0]["matches"])
                self.assertNotIn("year", results[0]["matches"])

    def test_series_without_any_id_searches_by_name_only(self):
        calls = []
        self.provider._http_get_json = lambda params: calls.append(dict(params)) or _subdl_response()

        self.provider.search(
            {
                "kind": "episode",
                "series": "Some Show",
                "season": 1,
                "episode": 2,
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["film_name"], "Some Show")
        self.assertNotIn("tmdb_id", calls[0])
        self.assertNotIn("imdb_id", calls[0])

    def test_limit_messages_name_limit_reset_time_and_deduplicate_plan_url(self):
        search_errors = [
            _http_error(429, json.dumps({"status": False, "error": "daily_limit", "message": "Daily Limit"}).encode())
            for _ in range(3)
        ]
        for err in search_errors:
            self.addCleanup(err.close)
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=search_errors):
            with patch.object(self.mod.time, "sleep"):
                with self.assertRaises(self.mod.DownloadLimitExceeded) as raised:
                    self.provider.search(
                        {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
                        [{"alpha3": "eng"}],
                        {"api_key": "fake-key"},
                    )
        self.assertEqual(
            str(raised.exception),
            "SubDL daily request limit reached for this API key. "
            "Limits per plan: https://subdl.com/pro?ref=bazarr",
        )

        dl_payload = {
            "error": "api_download_limit_exceeded",
            "message": "Daily API download limit exceeded",
            "resetAt": "2026-12-07T00:00:00.000Z",
        }
        dl_errors = [_http_error(429, json.dumps(dl_payload).encode()) for _ in range(3)]
        for err in dl_errors:
            self.addCleanup(err.close)
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=dl_errors):
            with patch.object(self.mod.time, "sleep"):
                with self.assertRaises(self.mod.DownloadLimitExceeded) as raised:
                    self.provider.download(
                        {"provider": "subdl", "schema": 1, "download_url": "/subtitle/1-2.zip", "format": "zip"},
                        {"alpha3": "eng"},
                        {"api_key": "fake-key"},
                    )
        self.assertEqual(
            str(raised.exception),
            "Daily API download limit exceeded; resets at 2026-12-07T00:00:00.000Z. "
            "Limits per plan: https://subdl.com/pro?ref=bazarr",
        )

        deduped = self.mod._limit_message(
            "unused",
            {
                "message": "Free daily download limit reached (100/day). Upgrade to "
                           "SubDL Pro to remove this limit: https://subdl.com/pro",
            },
        )
        self.assertEqual(deduped.count("subdl.com/"), 1)


class SubDLForcedReleaseMarkerTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_forced_marker_in_release_name_only_is_detected_without_marking_hi(self):
        item = {
            "release_name": "ForAllMankindS04E01-Glasnost(EngForced)",
            "name": "SUBDL::for-all-mankind-fourth-season-english-3218569.zip",
            "comment": "",
            "releases": None,
        }
        self.assertTrue(self.mod.is_forced(item))
        self.assertFalse(self.mod.is_hearing_impaired(item))

    def test_glued_and_separated_iso3_forced_markers(self):
        positives = (
            "ForAllMankindS04E01-Glasnost(EngForced)",
            "For All Mankind (Eng Forced)",
            "Show.S01E02.Eng.Forced",
            "Show.S01E02EngForced",
            "Show.S01E02SpaForced",
            "Movie.2020.FRAForced",
            "Movie.2020.por.forced",
            "Movie.2020.Forced",
            "Movie.2020.Foreign.Parts",
            "Movie.2020.Foreign_Part",
        )
        for text in positives:
            with self.subTest(positive=text):
                self.assertTrue(self.mod._text_has_forced_marker(text))

        negatives = (
            "reinforced",
            "EnhancedForced",
            "foreign dialogue",
            "Dune.2021.1080p.WEBRip.SDH",
            "Movie.2020.xyzForced",
        )
        for text in negatives:
            with self.subTest(negative=text):
                self.assertFalse(self.mod._text_has_forced_marker(text))

    def test_search_matches_forced_release_name_and_skips_false_positives(self):
        provider = self.mod.SubDLProvider()
        forced_item = {
            "language": "EN",
            "name": "SUBDL::for-all-mankind-s04e01.zip",
            "url": "/subtitle/forced-1.zip",
            "subtitlePage": "/s/info/1",
            "release_name": "ForAllMankindS04E01-Glasnost(EngForced)",
            "comment": "",
            "season": 4,
            "episode": 1,
            "hi": False,
        }
        regular_item = {
            "language": "EN",
            "name": "SUBDL::for-all-mankind-s04e01-full.zip",
            "url": "/subtitle/full-2.zip",
            "subtitlePage": "/s/info/2",
            "release_name": "ForAllMankindS04E01-Reinforced",
            "comment": "foreign dialogue included",
            "season": 4,
            "episode": 1,
            "hi": False,
        }
        provider._http_get_json = lambda params: _subdl_response(forced_item, regular_item)

        results = provider.search(
            {"kind": "episode", "series": "For All Mankind", "series_imdb_id": "tt7772588", "season": 4, "episode": 1},
            [{"alpha3": "eng", "forced": True}],
            {"api_key": "fake-key"},
        )

        self.assertEqual([item["id"] for item in results], ["SUBDL::for-all-mankind-s04e01.zip"])
        self.assertTrue(results[0]["language"]["forced"])
        self.assertFalse(results[0]["hearing_impaired"])


class SubDLAITranslationEnglishSourcePreferenceTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_english_source_beats_better_matching_non_english_source(self):
        provider = self.mod.SubDLProvider()
        video = {
            "kind": "movie",
            "title": "Dune",
            "imdb_id": "tt1160419",
            "release_group": "GROUPA",
            "source": "BluRay",
        }
        en_source = {"n_id": "srcEN", "language": "EN", "hi": False, "releases": ["Dune.2021.WEB-DL"]}
        fa_source = {"n_id": "srcFA", "language": "FA", "hi": False, "releases": ["Dune.2021.BluRay.GROUPA"]}

        for sources in ([en_source, fa_source], [fa_source, en_source]):
            with self.subTest(order=[src["n_id"] for src in sources]):
                response = _subdl_response()
                response["translation"] = {
                    "entitled": True,
                    "missing_languages": ["NL"],
                    "sources": sources,
                }
                provider._http_get_json = lambda params, resp=response: resp
                results = provider.search(
                    video,
                    [{"alpha3": "nld"}],
                    {"api_key": "fake-key", "ai_translate": True},
                )
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["id"], "ai:srcEN:NL:plain")
                self.assertEqual(results[0]["provider_payload"]["source_language"], "EN")

    def test_non_english_source_uses_release_match_when_no_english_source_exists(self):
        provider = self.mod.SubDLProvider()
        video = {
            "kind": "movie",
            "title": "Dune",
            "imdb_id": "tt1160419",
            "release_group": "GROUPA",
            "source": "BluRay",
        }
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["NL"],
            "sources": [
                {"n_id": "srcAR", "language": "AR", "hi": False, "releases": ["Dune.2021.WEB-DL"]},
                {"n_id": "srcFA", "language": "FA", "hi": False, "releases": ["Dune.2021.BluRay.GROUPA"]},
            ],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            video,
            [{"alpha3": "nld"}],
            {"api_key": "fake-key", "ai_translate": True},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "ai:srcFA:NL:plain")
        self.assertEqual(results[0]["provider_payload"]["source_language"], "FA")

    def test_english_preference_respects_hi_class(self):
        provider = self.mod.SubDLProvider()
        video = {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"}
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["NL"],
            "sources": [
                {"n_id": "srcEN_HI", "language": "EN", "hi": True, "releases": ["Dune.2021.WEB-DL"]},
                {"n_id": "srcFA_PLAIN", "language": "FA", "hi": False, "releases": ["Dune.2021.WEB-DL"]},
            ],
        }
        provider._http_get_json = lambda params: response

        plain = provider.search(video, [{"alpha3": "nld", "hi": False}], {"api_key": "fake-key", "ai_translate": True})
        hi = provider.search(video, [{"alpha3": "nld", "hi": True}], {"api_key": "fake-key", "ai_translate": True})

        self.assertEqual([item["id"] for item in plain], ["ai:srcFA_PLAIN:NL:plain"])
        self.assertEqual([item["id"] for item in hi], ["ai:srcEN_HI:NL:hi"])


class SubDLAlternativeTitleTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    @staticmethod
    def _movie_item():
        return {
            "language": "EN",
            "name": "infernal.affairs.2002.1080p.bluray.zip",
            "url": "/subtitle/338564-1.zip",
            "subtitlePage": "/en/subtitle/sd338564/infernal-affairs",
            "release_name": "Infernal Affairs 2002 1080p BluRay",
            "releases": ["Infernal.Affairs.2002.1080p.BluRay.x264"],
            "author": "subdl-user",
            "comment": "",
            "hi": False,
        }

    def test_movie_falls_back_from_missing_ids_to_primary_and_alternative_titles(self):
        provider = self.mod.SubDLProvider()
        calls = []

        def stub(params):
            calls.append(dict(params))
            if params.get("imdb_id") or params.get("tmdb_id"):
                return {"status": False, "error": "can't find movie or tv"}
            if params.get("film_name") == "Infernal Affairs":
                return {
                    "status": True,
                    "results": [
                        {
                            "imdb_id": "tt0338564",
                            "tmdb_id": 10775,
                            "type": "movie",
                            "name": "Infernal Affairs",
                            "sd_id": 338564,
                            "year": 2002,
                        }
                    ],
                    "subtitles": [self._movie_item()],
                }
            return {"status": True, "results": [], "subtitles": []}

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["無間道", "Infernal Affairs", "Unused Alias"],
                "year": 2002,
                "imdb_id": "tt0338564",
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0].get("imdb_id"), "tt0338564")
        self.assertEqual(calls[1].get("tmdb_id"), "10775")
        self.assertEqual(calls[2].get("film_name"), "无间道")
        self.assertEqual(calls[3].get("film_name"), "Infernal Affairs")
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertNotIn("imdb_id", results[0]["matches"])
        self.assertNotIn("tmdb_id", results[0]["matches"])

    def test_no_extra_calls_when_primary_id_succeeds(self):
        provider = self.mod.SubDLProvider()
        calls = []
        provider._http_get_json = lambda params: calls.append(dict(params)) or _subdl_response(self._movie_item())

        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs"],
                "year": 2002,
                "imdb_id": "tt0338564",
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get("imdb_id"), "tt0338564")
        self.assertEqual(len(results), 1)
        self.assertTrue({"title", "imdb_id", "tmdb_id", "year"} <= set(results[0]["matches"]))

    def test_episode_falls_back_to_alternative_series_when_primary_title_empty(self):
        provider = self.mod.SubDLProvider()
        calls = []
        ep_item = {
            "language": "EN",
            "name": "infernal.affairs.s01e02.zip",
            "url": "/subtitle/4401-2.zip",
            "subtitlePage": "/en/subtitle/sd4401/infernal-affairs",
            "release_name": "Infernal.Affairs.S01E02.1080p",
            "season": 1,
            "episode": 2,
            "author": "subdl-user",
            "hi": False,
        }

        def stub(params):
            calls.append(dict(params))
            if params.get("film_name") == "Infernal Affairs":
                return _subdl_response(ep_item)
            return _subdl_response()

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "无间道",
                "alternative_series": ["Infernal Affairs", "Unused 2", "Unused 3", "Unused 4"],
                "year": 2016,
                "season": 1,
                "episode": 2,
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual([call.get("film_name") for call in calls], ["无间道", "Infernal Affairs"])
        self.assertEqual(len(results), 1)
        self.assertTrue({"series", "season", "episode"} <= set(results[0]["matches"]))

    def test_title_fallback_rejects_conflicting_year_or_imdb_and_honors_policy(self):
        provider = self.mod.SubDLProvider()
        calls = []

        def conflict_stub(params):
            calls.append(dict(params))
            if params.get("film_name") == "Infernal Affairs":
                return {
                    "status": True,
                    "results": [{"sd_id": 99, "name": "Infernal Affairs", "year": 2020, "imdb_id": "tt9999999"}],
                    "subtitles": [self._movie_item()],
                }
            return _subdl_response()

        provider._http_get_json = conflict_stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs", "Alias 2", "Alias 3", "Alias 4", "Alias 5"],
                "year": 2002,
            },
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), 1 + self.mod.MAX_TITLE_FALLBACK_QUERIES)

        policy_calls = []

        def disabled_stub(params):
            policy_calls.append(dict(params))
            return {
                "status": True,
                "subtitles": [],
                "bazarr_policy": {"title_fallback_enabled": False},
            }

        provider._http_get_json = disabled_stub
        provider.search(
            {"kind": "movie", "title": "无间道", "alternative_titles": ["Infernal Affairs"], "year": 2002},
            [{"alpha3": "eng"}],
            {"api_key": "fake-key"},
        )
        self.assertEqual(len(policy_calls), 1)

    def test_title_fallback_conflict_does_not_retain_ai_translation_sources(self):
        provider = self.mod.SubDLProvider()

        def stub(params):
            if params.get("film_name") == "Infernal Affairs":
                return {
                    "status": True,
                    "results": [{"sd_id": 99, "name": "Infernal Affairs", "year": 2020, "imdb_id": "tt9999999"}],
                    "subtitles": [self._movie_item()],
                    "translation": {
                        "entitled": True,
                        "missing_languages": ["FR"],
                        "sources": [{"n_id": 999, "language": "EN", "hi": False}],
                    },
                }
            return _subdl_response()

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs"],
                "year": 2002,
            },
            [{"alpha3": "fra"}],
            {"api_key": "fake-key", "ai_translate": True},
        )

        self.assertEqual(results, [])


class SubDLProtocolAndProRegressionTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        _route_downloads_through_urlopen(self, self.mod)

    def _assert_valid_candidate(self, candidate, secret=None):
        self.assertIsInstance(candidate, dict)
        self.assertEqual(candidate.get("provider"), "subdl")
        candidate_id = candidate.get("id")
        self.assertIsInstance(candidate_id, str)
        self.assertTrue(candidate_id.strip(), f"candidate.id must be non-empty: {candidate!r}")
        language = candidate.get("language")
        self.assertIsInstance(language, dict)
        alpha3 = language.get("alpha3")
        self.assertIsInstance(alpha3, str)
        self.assertEqual(len(alpha3), 3)
        self.assertIsInstance(language.get("hi"), bool)
        self.assertIsInstance(language.get("forced"), bool)
        payload = candidate.get("provider_payload")
        self.assertIsInstance(payload, dict)
        if payload.get("kind") != "ai_translation":
            download_url = payload.get("download_url")
            self.assertIsInstance(download_url, str)
            self.assertTrue(download_url.strip())
        if secret is not None:
            self.assertNotIn(secret, repr(candidate))

    def test_sparse_unpack_child_falls_back_to_parent_id_and_url(self):
        provider = self.mod.SubDLProvider()
        pack = {
            "language": "EN",
            "name": "show.s01.zip",
            "url": "/subtitle/show-s01.zip",
            "season": 1,
            "full_season": True,
            "hi": False,
            "unpack_files": [
                {
                    "file_n_id": None,
                    "name": "",
                    "url": "",
                    "season": 1,
                    "episode": 3,
                    "language": "EN",
                    "hi": False,
                }
            ],
        }
        provider._http_get_json = lambda params: _subdl_response(pack)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 3},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self._assert_valid_candidate(results[0], secret="test-key")
        self.assertEqual(results[0]["id"], "show.s01.zip#child-0")
        self.assertEqual(results[0]["provider_payload"]["subtitle_id"], "show.s01.zip#child-0")
        self.assertEqual(results[0]["provider_payload"]["download_url"], "/subtitle/show-s01.zip")
        self.assertEqual(results[0]["provider_payload"]["archive_download_url"], "/subtitle/show-s01.zip")

    def test_multiple_sparse_unpack_children_get_distinct_deterministic_ids(self):
        provider = self.mod.SubDLProvider()
        pack = {
            "language": "EN",
            "name": "show.s01.zip",
            "url": "/subtitle/show-s01.zip",
            "season": 1,
            "full_season": True,
            "hi": False,
            "unpack_files": [
                {"season": 1, "episode": 2, "language": "EN", "hi": False},
                {"season": 1, "episode": 3, "language": "EN", "hi": False},
                {"file_n_id": "   ", "name": "   ", "url": None, "season": 1, "episode": 3, "language": "EN", "hi": False},
            ],
        }
        provider._http_get_json = lambda params: _subdl_response(pack)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 3},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 2)
        for candidate in results:
            self._assert_valid_candidate(candidate, secret="test-key")
        self.assertEqual([item["id"] for item in results], ["show.s01.zip#child-1", "show.s01.zip#child-2"])

        id_plain = self.mod._result_id(pack, {"season": 1, "episode": 3, "language": "EN", "hi": False})
        id_hi = self.mod._result_id(pack, {"season": 1, "episode": 3, "language": "EN", "hi": True})
        id_rel = self.mod._result_id(pack, {"season": 1, "episode": 3, "language": "EN", "release_name": "Show.S01E03.WEB"})
        self.assertTrue(id_plain.startswith("show.s01.zip#child-"))
        self.assertEqual(len({id_plain, id_hi, id_rel}), 3)

    def test_unpack_child_with_api_key_only_url_falls_back_without_leaking_key(self):
        provider = self.mod.SubDLProvider()
        secret = "sentinel-unpack-api-key-999"
        pack = {
            "language": "EN",
            "name": "",
            "url": f"/subtitle/pack-signed.zip?api_key={secret}",
            "season": 1,
            "full_season": True,
            "hi": False,
            "unpack_files": [
                {
                    "file_n_id": "",
                    "name": "  ",
                    "url": f"?api_key={secret}",
                    "season": 1,
                    "episode": 4,
                    "language": "EN",
                    "hi": False,
                }
            ],
        }
        provider._http_get_json = lambda params: _subdl_response(pack)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 4},
            [{"alpha3": "eng"}],
            {"api_key": secret},
        )

        self.assertEqual(len(results), 1)
        self._assert_valid_candidate(results[0], secret=secret)
        self.assertEqual(results[0]["id"], "/subtitle/pack-signed.zip#child-0")
        self.assertEqual(results[0]["filename"], "subdl-subtitle")
        self.assertEqual(results[0]["provider_payload"]["download_url"], "/subtitle/pack-signed.zip")
        self.assertIs(results[0]["provider_payload"]["download_url_signed"], True)

    def test_unusable_items_are_skipped_cleanly_without_empty_ids(self):
        provider = self.mod.SubDLProvider()
        secret = "sentinel-skip-key"
        valid_movie = {
            "language": "EN",
            "name": "valid.movie.2024.zip",
            "url": "/subtitle/valid-2024.zip",
            "hi": False,
        }
        malformed_rows = [
            {"language": "EN", "name": "", "url": "", "hi": False},
            {"language": "EN", "name": "", "url": f"?api_key={secret}", "hi": False},
            {"language": "EN", "name": "", "url": "?lang=en", "hi": False},
            {"language": "EN", "name": "no-url.zip", "url": "", "hi": False},
            {"language": "EN", "name": valid_movie["name"], "url": "", "hi": False},
            {"language": "EN", "name": "foreign.zip", "url": "https://attacker.example/evil.zip", "hi": False},
            valid_movie,
        ]
        provider._http_get_json = lambda params: _subdl_response(*malformed_rows)

        results = provider.search(
            {"kind": "movie", "title": "Valid Movie", "year": 2024, "imdb_id": "tt1234567"},
            [{"alpha3": "eng"}],
            {"api_key": secret},
        )

        self.assertEqual(len(results), 1)
        self._assert_valid_candidate(results[0], secret=secret)
        self.assertEqual(results[0]["id"], "valid.movie.2024.zip")

        with self.assertLogs("subdl", level="DEBUG") as logs:
            skipped = self.mod._candidate_from_item(
                {"kind": "movie", "title": "Valid Movie"},
                [{"alpha3": "eng"}],
                {"language": "EN", "name": "no-url.zip", "url": "", "hi": False},
            )
        self.assertIsNone(skipped)
        self.assertTrue(any("without usable id or download_url" in line for line in logs.output))

    def test_pack_without_parent_id_still_emits_valid_unpack_child(self):
        provider = self.mod.SubDLProvider()
        pack = {
            "language": "EN",
            "name": "",
            "url": "",
            "season": 1,
            "full_season": True,
            "hi": False,
            "unpack_files": [
                {
                    "file_n_id": "ep-3-valid",
                    "name": "Show.S01E03.srt",
                    "season": 1,
                    "episode": 3,
                    "language": "EN",
                    "hi": False,
                    "url": "/subtitle/ep-3-valid.srt",
                }
            ],
        }
        provider._http_get_json = lambda params: _subdl_response(pack)

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 3},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self._assert_valid_candidate(results[0], secret="test-key")
        self.assertEqual(results[0]["id"], "ep-3-valid")
        self.assertEqual(results[0]["provider_payload"]["download_url"], "/subtitle/ep-3-valid.srt")

    def test_search_translation_reads_quota_remaining_and_quota_limit(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "quota_remaining": 42,
            "quota_limit": 100,
            "quota_reset_at": "2026-10-01T00:00:00Z",
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )

        self.assertEqual(len(results), 1)
        self._assert_valid_candidate(results[0], secret="test-key")
        self.assertEqual(
            provider.drain_events(),
            [{
                "type": "translation_quota",
                "entitled": True,
                "exhausted": False,
                "remaining": 42,
                "limit": 100,
                "reset_at": "2026-10-01T00:00:00Z",
            }],
        )

    def test_search_translation_preserves_zero_quota_remaining(self):
        for translation in (
            {
                "entitled": True,
                "missing_languages": ["FR"],
                "quota_remaining": 0,
                "quota_limit": 50,
                "sources": [{"n_id": 771, "language": "EN", "hi": False}],
            },
            {
                "entitled": True,
                "missing_languages": ["FR"],
                "quota_remaining": 0,
                "remaining": 10,
                "quota_limit": 0,
                "limit": 50,
                "sources": [{"n_id": 771, "language": "EN", "hi": False}],
            },
        ):
            with self.subTest(translation=translation):
                provider = self.mod.SubDLProvider()
                response = _subdl_response()
                response["translation"] = translation
                provider._http_get_json = lambda params, resp=response: resp

                results = provider.search(
                    {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
                    [{"alpha3": "fra"}],
                    {"api_key": "test-key", "ai_translate": True},
                )

                self.assertEqual(results, [])
                event = provider.drain_events()[0]
                self.assertEqual(event["remaining"], 0)
                self.assertIs(event["exhausted"], True)
                self.assertEqual(event["limit"], translation["quota_limit"])

    def test_search_translation_falls_back_to_remaining_and_rejects_bool_quota_remaining(self):
        provider = self.mod.SubDLProvider()
        response = _subdl_response()
        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "quota_remaining": None,
            "remaining": 7,
            "limit": 20,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: response

        results = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(provider.drain_events()[0]["remaining"], 7)

        response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "quota_remaining": True,
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertIsNone(provider.drain_events()[0]["remaining"])

    def test_submission_response_accepts_quota_remaining_zero_and_preserves_reset_at(self):
        provider = self.mod.SubDLProvider()
        search_response = _subdl_response()
        search_response["translation"] = {
            "entitled": True,
            "missing_languages": ["FR"],
            "quota_remaining": 1,
            "quota_limit": 50,
            "quota_reset_at": "2026-10-01T00:00:00Z",
            "sources": [{"n_id": 771, "language": "EN", "hi": False}],
        }
        provider._http_get_json = lambda params: search_response
        candidates = provider.search(
            {"kind": "movie", "title": "Movie", "imdb_id": "tt1234567"},
            [{"alpha3": "fra"}],
            {"api_key": "test-key", "ai_translate": True},
        )
        self.assertEqual(provider.drain_events()[0]["remaining"], 1)

        responses = [
            _FakeTranslationHTTPResponse(json.dumps({
                "request_id": "job-zero",
                "quota_remaining": 0,
                "job": {"status": "published", "download_ready": True},
            }).encode("utf-8")),
            _FakeTranslationHTTPResponse(b"1\n00:00:01,000 --> 00:00:02,000\nBonjour\n"),
        ]
        with patch.object(self.mod.urllib.request, "urlopen", side_effect=lambda req, timeout=None: responses.pop(0)):
            downloaded = provider.download(
                candidates[0]["provider_payload"],
                {"alpha3": "fra"},
                {"api_key": "test-key", "ai_translate": True},
            )

        self.assertIsNotNone(downloaded)
        self.assertEqual(
            provider.drain_events(),
            [{
                "type": "translation_quota",
                "entitled": True,
                "exhausted": True,
                "remaining": 0,
                "limit": 50,
                "reset_at": "2026-10-01T00:00:00Z",
            }],
        )

    def test_download_routes_rar4_rar5_and_7z_under_zip_filename_to_archive_b64(self):
        from sdk import cli as sdk_cli

        cases = [
            ("rar4-movie", b"Rar!\x1a\x07\x00" + b"\x01\x02\x03rar4-payload", "rar", {"kind": "movie"}),
            (
                "rar5-episode",
                b"Rar!\x1a\x07\x01\x00" + b"\x01\x02\x03rar5-payload",
                "rar",
                {"kind": "episode", "season": 1, "episode": 3, "is_pack": True},
            ),
            (
                "7z-episode",
                b"7z\xbc\xaf\x27\x1c" + b"\x00\x047z-payload",
                "7z",
                {"kind": "episode", "season": 2, "episode": 5, "is_pack": True},
            ),
        ]
        for label, raw_body, expected_type, extra in cases:
            with self.subTest(label=label):
                provider = self.mod.SubDLProvider()
                provider._http_get_bytes = lambda url, timeout=30, api_key=None, body=raw_body: body
                payload = {
                    "provider": "subdl",
                    "schema": 1,
                    "download_url": "/subtitle/legacy-upload.zip",
                    "format": "zip",
                    **extra,
                }
                result = provider.download(payload, {"alpha3": "eng"}, {"api_key": "test-key"})

                self.assertEqual(base64.b64decode(result["archive_b64"]), raw_body)
                self.assertEqual(result["archive_sha256"], hashlib.sha256(raw_body).hexdigest())
                self.assertEqual(result["archive_type"], expected_type)
                self.assertNotIn("content_b64", result)
                self.assertNotIn("member", result)
                if extra.get("kind") == "episode":
                    self.assertEqual(result["season"], extra["season"])
                    self.assertEqual(result["episode"], extra["episode"])
                else:
                    self.assertNotIn("season", result)
                    self.assertNotIn("episode", result)
                sdk_cli._validate_archive_download("subdl", result)

    def test_download_valid_zip_reports_archive_type_and_plain_srt_under_zip_url_uses_srt(self):
        provider = self.mod.SubDLProvider()
        archive = _zip_bytes({"Movie.2024.srt": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"})
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: archive
        zip_result = provider.download(
            {"provider": "subdl", "schema": 1, "download_url": "/subtitle/movie.zip", "format": "zip"},
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )
        self.assertEqual(zip_result["archive_type"], "zip")
        self.assertEqual(zip_result["member"], "Movie.2024.srt")

        raw_srt = b"1\n00:00:01,000 --> 00:00:02,000\nPlain subtitle\n"
        provider._http_get_bytes = lambda url, timeout=30, api_key=None: raw_srt
        srt_result = provider.download(
            {
                "provider": "subdl",
                "schema": 1,
                "subtitle_id": "movie.zip",
                "download_url": "/subtitle/movie.zip",
                "format": "zip",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )
        self.assertEqual(base64.b64decode(srt_result["content_b64"]), raw_srt)
        self.assertEqual(srt_result["format"], "srt")


class SubDLHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_language_matches_checks_country_alpha2_for_por_and_zho(self):
        self.assertFalse(
            self.mod._language_matches([{"alpha3": "por"}], "por", country_alpha2="BR")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "por", "country_alpha2": "BR"}], "por", country_alpha2="BR")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "por", "country_alpha2": "PT"}], "por")
        )
        self.assertFalse(
            self.mod._language_matches([{"alpha3": "por", "country_alpha2": "PT"}], "por", country_alpha2="BR")
        )
        self.assertFalse(
            self.mod._language_matches([{"alpha3": "zho"}], "zho", country_alpha2="TW")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "zho", "country_alpha2": "CN"}], "zho")
        )
        self.assertFalse(
            self.mod._language_matches([{"alpha3": "zho", "country_alpha2": "CN"}], "zho", country_alpha2="TW")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "zho", "script": "Hans"}], "zho")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "zho", "script": "Hant"}], "zho", country_alpha2="TW")
        )
        self.assertFalse(
            self.mod._language_matches([{"alpha3": "zho", "script": "Hant"}], "zho")
        )
        self.assertTrue(
            self.mod._language_matches([{"alpha3": "eng", "country_alpha2": "US"}], "eng")
        )

    def test_api_redirect_handler_blocks_off_host_redirects(self):
        handler = self.mod._ApiRedirectHandler()
        req = self.mod.urllib.request.Request("https://api.subdl.com/api/v1/subtitles?api_key=secret")
        self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/leak"))
        self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "http://api.subdl.com/api/v1/subtitles"))
        ok = handler.redirect_request(req, None, 302, "Found", {}, "https://api.subdl.com/api/v2/subtitles")
        self.assertIsNotNone(ok)

    def test_zip_excludes_macosx_hidden_forced_and_handles_multi_episode_list(self):
        archive = _zip_bytes({
            "__MACOSX/._Movie.srt": b"mac",
            "dir\\.hidden.srt": b"hid",
            "Movie.Forced.srt": b"forced",
            "Movie.srt": b"main",
        })
        self.assertEqual(self.mod._select_zip_member(archive, {"kind": "movie"}), "Movie.srt")
        reqs = self.mod.build_search_requests(
            {"kind": "episode", "series": "Show", "series_imdb_id": "tt0944947", "season": 1, "episode": [3, 4]},
            [{"alpha3": "eng"}],
            "key",
        )
        self.assertEqual(reqs[0][1]["episode_number"], 3)


if __name__ == "__main__":
    unittest.main()
