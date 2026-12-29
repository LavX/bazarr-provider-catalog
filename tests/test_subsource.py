import base64
import datetime
import hashlib
import importlib.util
import io
import json
import logging
import math
import socket
import struct
import threading
import unittest
from unittest import mock
import urllib.error
import zipfile
import zlib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subsource"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "subsource_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zip_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return output.getvalue()


def _rar4_bytes(filename, content, file_flags=0x8000, main_flags=0x0000):
    main_body = struct.pack("<BHHHI", 0x73, main_flags, 13, 0, 0)
    main_crc = zlib.crc32(main_body) & 0xFFFF
    main_head = struct.pack("<H", main_crc) + main_body

    name_bytes = filename.encode("utf-8")
    file_crc = zlib.crc32(content) & 0xFFFFFFFF
    head_size = 32 + len(name_bytes)
    file_body = (
        struct.pack(
            "<BHHIIBIIBBHI",
            0x74,
            file_flags,
            head_size,
            len(content),
            len(content),
            2,
            file_crc,
            0x58210000,
            20,
            0x30,
            len(name_bytes),
            0,
        )
        + name_bytes
    )
    file_head_crc = zlib.crc32(file_body) & 0xFFFF
    file_head = struct.pack("<H", file_head_crc) + file_body + content

    end_body = struct.pack("<BHH", 0x7B, 0x4000, 7)
    end_crc = zlib.crc32(end_body) & 0xFFFF
    end_head = struct.pack("<H", end_crc) + end_body
    return b"Rar!\x1a\x07\x00" + main_head + file_head + end_head


def _encode_rar5_vint(value):
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _rar5_block(head_type, head_flags, body_fields, data=b"", extra=b""):
    payload = _encode_rar5_vint(head_type) + _encode_rar5_vint(head_flags)
    if head_flags & 0x0001:
        payload += _encode_rar5_vint(len(extra))
    if head_flags & 0x0002:
        payload += _encode_rar5_vint(len(data))
    payload += body_fields + extra
    head_size_vint = _encode_rar5_vint(len(payload))
    crc = zlib.crc32(head_size_vint + payload) & 0xFFFFFFFF
    return struct.pack("<I", crc) + head_size_vint + payload + data


def _rar5_bytes(filename, content, file_head_flags=0x0002, extra=b""):
    name_bytes = filename.encode("utf-8")
    file_crc = zlib.crc32(content) & 0xFFFFFFFF
    main = _rar5_block(1, 0, _encode_rar5_vint(0))
    file_fields = (
        _encode_rar5_vint(0x0004)
        + _encode_rar5_vint(len(content))
        + _encode_rar5_vint(0)
        + struct.pack("<I", file_crc)
        + _encode_rar5_vint(0)
        + _encode_rar5_vint(0)
        + _encode_rar5_vint(len(name_bytes))
        + name_bytes
    )
    file_block = _rar5_block(2, file_head_flags, file_fields, content, extra=extra)
    end = _rar5_block(5, 0, _encode_rar5_vint(0))
    return b"Rar!\x1a\x07\x01\x00" + main + file_block + end


def _subtitle_item(subtitle_id, language, release, commentary="", forced=False, hi=False):
    return {
        "subtitleId": subtitle_id,
        "language": language,
        "link": f"/subtitles/title/{language}/{subtitle_id}",
        "releaseInfo": [release],
        "commentary": commentary,
        "hearingImpaired": hi,
        "foreignParts": forced,
        "contributors": _contributors(),
        "uploaderId": 20,
    }


def _contributors():
    return [
        {"id": 10, "displayname": "Other User"},
        {"id": 20, "displayname": "SubSource User"},
    ]


class SubSourceLanguageTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_language_names_include_regional_and_legacy_spellings(self):
        names = self.mod.language_names(
            [
                {"alpha3": "eng"},
                {"alpha3": "por", "country": "BR"},
                {"alpha3": "fas"},
            ]
        )

        self.assertEqual(names, ["Brazillian Portuguese", "English", "Farsi_persian"])

    def test_auth_headers_use_current_api_key_header(self):
        self.assertEqual(
            self.mod.auth_headers("test-key")["X-API-Key"],
            "test-key",
        )

    def test_persian_slash_display_name_is_normalized(self):
        # SubSource returns "Farsi/Persian" for some Persian subtitles; a fas
        # request must not be silently dropped.
        language = self.mod._language_dict("Farsi/Persian")
        self.assertIsNotNone(language)
        self.assertEqual(language["alpha3"], "fas")

    def test_brazilian_portuguese_result_carries_country_alpha2(self):
        # The country must survive into the result language so Bazarr keeps
        # pt-BR distinct from generic Portuguese, regardless of API casing.
        for label in ("Brazillian Portuguese", "brazillian portuguese"):
            language = self.mod._language_dict(label)
            self.assertEqual(language["alpha3"], "por")
            self.assertEqual(language.get("country_alpha2"), "BR")


class SubSourceSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_api_key(self):
        provider = self.mod.SubSourceProvider()

        with self.assertRaisesRegex(ValueError, "api_key"):
            provider.search(
                {"kind": "movie", "title": "Inception"},
                [{"alpha3": "eng"}],
                {},
            )

    def test_movie_search_falls_back_from_imdb_to_text_and_returns_subtitles(self):
        provider = self.mod.SubSourceProvider()
        calls = []
        subtitle_item = {
            "subtitleId": 501,
            "language": "English",
            "link": "/subtitles/inception/english/501",
            "releaseInfo": ["Inception.2010.1080p.BluRay.x264"],
            "commentary": "clean sync",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search" and params["searchType"] == "imdb":
                return {"data": []}
            if path == "movies/search" and params["searchType"] == "text":
                return {
                    "data": [
                        {
                            "movieId": 1001,
                            "title": "Origami Dream",
                            "alternateTitle": "Inception",
                            "releaseYear": 2010,
                        }
                    ]
                }
            if path == "subtitles":
                self.assertEqual(params["movieId"], 1001)
                self.assertEqual(params["language"], "english")
                return {"success": True, "data": [subtitle_item]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Inception",
                "year": 2010,
                "imdb_id": "tt1375666",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(
            calls[:2],
            [
                ("movies/search", {"searchType": "imdb", "imdb": "tt1375666"}),
                ("movies/search", {"searchType": "text", "q": "inception"}),
            ],
        )
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider"], "subsource")
        self.assertEqual(first["language"]["alpha3"], "eng")
        self.assertEqual(first["release_info"], "Inception.2010.1080p.BluRay.x264")
        self.assertEqual(first["display"]["uploader"], "SubSource User")
        self.assertEqual(first["provider_payload"]["subtitle_id"], 501)
        self.assertIn("title", first["matches"])
        # IMDb lookup returned no result, so the text fallback selected this
        # title; it must not claim an unverified imdb_id match.
        self.assertNotIn("imdb_id", first["matches"])

    def test_episode_search_uses_season_and_episode_params(self):
        provider = self.mod.SubSourceProvider()
        calls = []
        subtitle_item = {
            "subtitleId": 601,
            "language": "English",
            "link": "/subtitles/game-of-thrones/english/601",
            "releaseInfo": ["Game.of.Thrones.S01E01.1080p.BluRay"],
            "commentary": "",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search":
                self.assertEqual(params["searchType"], "imdb")
                self.assertEqual(params["season"], 1)
                return {
                    "data": [
                        {
                            "movieId": 2002,
                            "title": "Game of Thrones",
                            "releaseYear": 2011,
                        }
                    ]
                }
            if path == "subtitles":
                self.assertEqual(params["movieId"], 2002)
                self.assertEqual(params["seasonNumber"], 1)
                self.assertEqual(params["episodeNumber"], 1)
                return {"success": True, "data": [subtitle_item]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Game of Thrones",
                "season": 1,
                "episode": 1,
                "year": 2011,
                "series_imdb_id": "tt0944947",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(calls[1][0], "subtitles")
        self.assertEqual(len(results), 1)
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_filters_forced_and_hearing_impaired_variants(self):
        provider = self.mod.SubSourceProvider()
        forced_item = {
            "subtitleId": 701,
            "language": "English",
            "link": "/subtitles/movie/english/701",
            "releaseInfo": ["Movie.2020.1080p.WEB"],
            "commentary": "forced foreign parts",
            "hearingImpaired": False,
            "foreignParts": True,
            "contributors": _contributors(),
            "uploaderId": 20,
        }
        normal_item = dict(forced_item, subtitleId=702, foreignParts=False, commentary="")
        hi_item = dict(forced_item, subtitleId=703, foreignParts=False, commentary="SDH closed caption")

        provider._http_get_json = lambda path, params, config: (
            {
                "data": [
                    {"movieId": 3003, "title": "Movie", "releaseYear": 2020}
                ]
            }
            if path == "movies/search"
            else {"success": True, "data": [forced_item, normal_item, hi_item]}
        )

        normal_results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )
        forced_results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng", "forced": True}],
            {"api_key": "test-key"},
        )
        hi_results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng", "hi": True}],
            {"api_key": "test-key"},
        )

        self.assertEqual([item["id"] for item in normal_results], [702, 703])
        self.assertEqual([item["id"] for item in forced_results], [701])
        self.assertEqual([item["id"] for item in hi_results], [703])

    def test_episode_pack_without_episode_is_accepted(self):
        provider = self.mod.SubSourceProvider()
        pack_item = {
            "subtitleId": 801,
            "language": "English",
            "link": "/subtitles/show/english/801",
            "releaseInfo": ["Show.S01.1080p.BluRay"],
            "commentary": "season pack",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        provider._http_get_json = lambda path, params, config: (
            {
                "data": [
                    {"movieId": 4004, "title": "Show", "releaseYear": 2020}
                ]
            }
            if path == "movies/search"
            else {"success": True, "data": [pack_item]}
        )
        results = provider.search(
            {
                "kind": "episode",
                "series": "Show",
                "season": 1,
                "episode": 3,
                "year": 2020,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["provider_payload"]["is_pack"])
        self.assertIn("episode", results[0]["matches"])

    def test_episode_without_season_episode_token_is_accepted(self):
        # The subtitles request already filters by seasonNumber/episodeNumber,
        # so a release whose name lacks an SxxEyy token (miniseries/DVD) must
        # still reach Bazarr instead of being dropped as a mismatch.
        provider = self.mod.SubSourceProvider()
        item = {
            "subtitleId": 901,
            "language": "English",
            "link": "/subtitles/show/english/901",
            "releaseInfo": ["Show.DVDRip.XviD"],
            "commentary": "",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        provider._http_get_json = lambda path, params, config: (
            {"data": [{"movieId": 5005, "title": "Show", "releaseYear": 2020}]}
            if path == "movies/search"
            else {"success": True, "data": [item]}
        )
        results = provider.search(
            {
                "kind": "episode",
                "series": "Show",
                "season": 2,
                "episode": 4,
                "year": 2020,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], 901)
        self.assertTrue(results[0]["provider_payload"]["is_pack"])

    def test_episode_with_mismatching_season_token_is_rejected(self):
        # A present-but-wrong season token must still be dropped.
        provider = self.mod.SubSourceProvider()
        item = {
            "subtitleId": 902,
            "language": "English",
            "link": "/subtitles/show/english/902",
            "releaseInfo": ["Show.S03E01.1080p.WEB"],
            "commentary": "",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        provider._http_get_json = lambda path, params, config: (
            {"data": [{"movieId": 5006, "title": "Show", "releaseYear": 2020}]}
            if path == "movies/search"
            else {"success": True, "data": [item]}
        )
        results = provider.search(
            {
                "kind": "episode",
                "series": "Show",
                "season": 2,
                "episode": 1,
                "year": 2020,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])

    def test_movie_imdb_match_only_claimed_when_result_selected_by_imdb(self):
        # When the IMDb search itself returns the selected title, imdb_id is a
        # real match; the text-fallback case is covered separately and must not
        # claim it.
        provider = self.mod.SubSourceProvider()
        subtitle_item = {
            "subtitleId": 1001,
            "language": "English",
            "link": "/subtitles/inception/english/1001",
            "releaseInfo": ["Inception.2010.1080p.BluRay.x264"],
            "commentary": "",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

        def stub(path, params, config):
            del config
            if path == "movies/search" and params["searchType"] == "imdb":
                return {
                    "data": [
                        {"movieId": 7007, "title": "Inception", "releaseYear": 2010}
                    ]
                }
            if path == "subtitles":
                return {"success": True, "data": [subtitle_item]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Inception",
                "year": 2010,
                "imdb_id": "tt1375666",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(results), 1)
        self.assertIn("imdb_id", results[0]["matches"])

    def test_search_requests_all_languages_in_single_call(self):
        provider = self.mod.SubSourceProvider()
        requested = []
        items_by_lang = {
            "english": [
                _subtitle_item(1, "english", "Movie.2020.1080p.BluRay"),
                _subtitle_item(2, "english", "Movie.2020.1080p.WEB", commentary="SDH"),
            ],
            "spanish": [
                _subtitle_item(10, "spanish", "Movie.2020.1080p.BluRay"),
            ],
        }

        def stub(path, params, config):
            del config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Movie", "releaseYear": 2020}]}
            if path == "subtitles":
                requested.append((params["language"], params.get("page")))
                items = [
                    item
                    for name in params["language"].split(",")
                    for item in items_by_lang.get(name, [])
                ]
                return {"success": True, "data": items, "pagination": {"page": 1, "pages": 1}}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020, "imdb_id": "tt1234567"},
            [{"alpha3": "spa"}, {"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(requested, [("english,spanish", 1)])
        self.assertEqual({item["id"] for item in results}, {1, 2, 10})
        by_id = {item["id"]: item["language"]["alpha3"] for item in results}
        self.assertEqual(by_id, {1: "eng", 2: "eng", 10: "spa"})

    def test_search_deduplicates_language_variants_and_preserves_forced_only(self):
        provider = self.mod.SubSourceProvider()
        requested = []
        items = [
            _subtitle_item(1, "english", "Movie.2020.1080p.BluRay"),
            _subtitle_item(2, "english", "Movie.2020.1080p.WEB", commentary="SDH"),
            _subtitle_item(3, "english", "Movie.2020.1080p.WEB", forced=True, commentary="forced"),
        ]

        def stub(path, params, config):
            del config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Movie", "releaseYear": 2020}]}
            if path == "subtitles":
                requested.append((params["language"], params.get("page")))
                return {"success": True, "data": items, "pagination": {"page": 1, "pages": 1}}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng"}, {"alpha3": "eng", "hi": True}],
            {"api_key": "test-key"},
        )

        self.assertEqual(requested, [("english", 1)])
        # Forced subtitle is excluded because no forced variant was requested, and each kept subtitle appears once.
        self.assertEqual(sorted(item["id"] for item in results), [1, 2])

    def test_search_keeps_portuguese_and_brazilian_portuguese_distinct(self):
        provider = self.mod.SubSourceProvider()
        requested = []
        items = [
            _subtitle_item(11, "brazillian portuguese", "Movie.2020.1080p.BluRay"),
            _subtitle_item(12, "portuguese", "Movie.2020.1080p.BluRay"),
        ]

        def stub(path, params, config):
            del config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Movie", "releaseYear": 2020}]}
            if path == "subtitles":
                requested.append(params["language"])
                return {"success": True, "data": items, "pagination": {"page": 1, "pages": 1}}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "por", "country": "BR"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(requested, ["brazillian portuguese"])
        self.assertEqual([item["id"] for item in results], [11])
        self.assertEqual(results[0]["language"].get("country_alpha2"), "BR")

    def test_search_follows_pagination_until_last_page(self):
        provider = self.mod.SubSourceProvider()
        requested = []
        all_items = [_subtitle_item(i, "english", "Movie.2020.1080p.BluRay") for i in range(1, 151)]

        def stub(path, params, config):
            del config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Movie", "releaseYear": 2020}]}
            if path == "subtitles":
                page = params["page"]
                limit = params["limit"]
                requested.append((params["language"], page))
                chunk = all_items[(page - 1) * limit : page * limit]
                pages = max(1, math.ceil(len(all_items) / limit))
                return {
                    "success": True,
                    "data": chunk,
                    "pagination": {"page": page, "limit": limit, "total": len(all_items), "pages": pages},
                }
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "Movie", "year": 2020},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(requested, [("english", 1), ("english", 2)])
        self.assertEqual(len(results), 150)

    def test_unsuccessful_payload_raises_and_logs_message_at_debug(self):
        with self.assertLogs(self.mod.logger, level=logging.DEBUG) as logs:
            with self.assertRaisesRegex(RuntimeError, "unsuccessfully"):
                self.mod._validate_payload(
                    {"success": False, "message": "upstream busy"},
                    "a subtitles search",
                )
        self.assertTrue(any("upstream busy" in message for message in logs.output))

    def test_unsuccessful_query_is_not_cached(self):
        provider = self.mod.SubSourceProvider()
        subtitles_answers = [
            {"success": False, "message": "busy"},
            {"success": True, "data": [], "pagination": {"pages": 1}},
        ]

        def stub(path, params, config):
            del params, config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Probe", "releaseYear": 2011}]}
            if path == "subtitles":
                return subtitles_answers.pop(0)
            raise AssertionError(f"unexpected call: {path}")

        provider._http_get_json = stub
        video = {"kind": "movie", "title": "Probe", "year": 2011, "imdb_id": "tt0000001"}

        with self.assertRaisesRegex(RuntimeError, "unsuccessfully"):
            provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"})

        # Failure was not cached, so the next search queries the API again.
        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"}), [])
        self.assertEqual(subtitles_answers, [])

    def test_empty_query_is_not_cached_while_non_empty_query_is_cached(self):
        provider = self.mod.SubSourceProvider()
        subtitles_calls = 0
        subtitles_answers = [
            {"success": True, "data": [], "pagination": {"pages": 1}},
            {"success": True, "data": [_subtitle_item(5, "english", "Movie.2012.BluRay")], "pagination": {"pages": 1}},
        ]

        def stub(path, params, config):
            nonlocal subtitles_calls
            del params, config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Empty Probe", "releaseYear": 2012}]}
            if path == "subtitles":
                subtitles_calls += 1
                return subtitles_answers.pop(0)
            raise AssertionError(f"unexpected call: {path}")

        provider._http_get_json = stub
        video = {"kind": "movie", "title": "Empty Probe", "year": 2012, "imdb_id": "tt0000002"}

        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"}), [])
        found = provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"})
        self.assertEqual([item["id"] for item in found], [5])
        self.assertEqual(subtitles_calls, 2)
        self.assertEqual(subtitles_answers, [])

        # Non-empty result is cached so an immediate repeat avoids another API call.
        found[0]["id"] = 9999
        cached = provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"})
        self.assertEqual([item["id"] for item in cached], [5])
        self.assertEqual(subtitles_calls, 2)

    def test_title_not_found_and_failed_title_search_are_not_cached(self):
        provider = self.mod.SubSourceProvider()
        title_calls = 0
        answers = [
            {"success": False, "message": "temporary failure"},
            {"success": True, "data": []},
            {"success": True, "data": []},
            {"success": True, "data": [{"title": "Title Not Found Probe", "releaseYear": 2013, "movieId": 42}]},
        ]

        def stub(path, params, config):
            nonlocal title_calls
            del params, config
            self.assertEqual(path, "movies/search")
            title_calls += 1
            return answers.pop(0)

        provider._http_get_json = stub
        video = {"kind": "movie", "title": "Title Not Found Probe", "year": 2013, "imdb_id": "tt0000003"}

        with self.assertRaisesRegex(RuntimeError, "unsuccessfully"):
            provider._search_title_id(video, {"api_key": "test-key"})

        self.assertEqual(provider._search_title_id(video, {"api_key": "test-key"}), (None, False))
        self.assertEqual(provider._search_title_id(video, {"api_key": "test-key"}), (42, True))
        self.assertEqual(answers, [])
        self.assertEqual(title_calls, 4)

        # Found title id is cached for subsequent lookups.
        self.assertEqual(provider._search_title_id(video, {"api_key": "test-key"}), (42, True))
        self.assertEqual(title_calls, 4)

    def test_search_page_two_failure_raises_and_does_not_cache_partial_results(self):
        provider = self.mod.SubSourceProvider()
        page_one_items = [_subtitle_item(i, "english", "Movie.2020.1080p.BluRay") for i in range(1, 101)]
        page_two_items = [_subtitle_item(i, "english", "Movie.2020.1080p.BluRay") for i in range(101, 111)]
        subtitles_answers = [
            {"success": True, "data": page_one_items, "pagination": {"page": 1, "pages": 2}},
            {"success": False, "message": "upstream hiccup"},
            {"success": True, "data": page_one_items, "pagination": {"page": 1, "pages": 2}},
            {"success": True, "data": page_two_items, "pagination": {"page": 2, "pages": 2}},
        ]

        def stub(path, params, config):
            del params, config
            if path == "movies/search":
                return {"success": True, "data": [{"movieId": 99, "title": "Paged", "releaseYear": 2020}]}
            if path == "subtitles":
                return subtitles_answers.pop(0)
            raise AssertionError(f"unexpected call: {path}")

        provider._http_get_json = stub
        video = {"kind": "movie", "title": "Paged", "year": 2020}

        with self.assertRaisesRegex(RuntimeError, "page 2"):
            provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"})

        results = provider.search(video, [{"alpha3": "eng"}], {"api_key": "test-key"})
        self.assertEqual(len(results), 110)
        self.assertEqual(subtitles_answers, [])


class SubSourceDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_returns_archive_and_pins_selected_member(self):
        provider = self.mod.SubSourceProvider()
        body = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        archive = _zip_bytes({"Movie.2020.srt": body})
        called = []

        def stub(path, config):
            called.append((path, dict(config)))
            return archive

        provider._http_get_bytes = stub
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 501,
                "format": "zip",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(called[0][0], "subtitles/501/download")
        # Host-side extraction: hand back the raw archive bytes plus the selected member.
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["member"], "Movie.2020.srt")
        # No inline extraction, no encoding pinning.
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_pins_requested_episode_member_from_pack(self):
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Show.S01E02.srt": b"episode two",
                "Show.S01E03.srt": b"episode three",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 801,
                "is_pack": True,
                "kind": "episode",
                "season": 1,
                "episode": 3,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["member"], "Show.S01E03.srt")

    def test_download_pack_without_matching_member_lets_host_pick_by_episode(self):
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Show.S01E01.srt": b"episode one",
                "Show.S01E02.srt": b"episode two",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 802,
                "is_pack": True,
                "kind": "episode",
                "season": 1,
                "episode": 5,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        # No confident member match, so the host picks by episode via guessit.
        self.assertNotIn("member", result)
        self.assertEqual(result["episode"], 5)

    def test_download_pins_episode_member_with_separated_token(self):
        # A pack whose member spells the episode with a separator (S01.E03) must
        # still be pinned; the old contiguous-only matcher would have missed it
        # and deferred unnecessarily.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Show.S01.E02.1080p.WEB.srt": b"episode two",
                "Show.S01.E03.1080p.WEB.srt": b"episode three",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 810,
                "is_pack": True,
                "kind": "episode",
                "season": 1,
                "episode": 3,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(result["member"], "Show.S01.E03.1080p.WEB.srt")

    def test_download_pack_ignores_apple_double_and_macosx_sidecars(self):
        # The requested episode's real member must be pinned even when AppleDouble
        # / __MACOSX sidecars share the episode token; pinning a "._" resource
        # fork would hand the host a garbage member that fails the exact match.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "__MACOSX/._Show.S02E05.srt": b"garbage resource fork",
                "._Show.S02E05.srt": b"garbage apple double",
                "Show.S02E05.1080p.WEB.srt": b"real episode five",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 820,
                "is_pack": True,
                "kind": "episode",
                "season": 2,
                "episode": 5,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(result["member"], "Show.S02E05.1080p.WEB.srt")

    def test_download_cross_season_pack_narrows_by_season(self):
        # A pack repeating episode 5 across seasons must pin the requested season,
        # not the other season's S01E05; episode alone would be ambiguous.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Show.S01E05.srt": b"season one episode five",
                "Show.S02E05.srt": b"season two episode five",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 830,
                "is_pack": True,
                "kind": "episode",
                "season": 2,
                "episode": 5,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(result["member"], "Show.S02E05.srt")

    def test_download_does_not_mispick_resolution_token_as_episode(self):
        # "720p" must not be read as S07E20: with no real episode member the pack
        # defers to host episode selection rather than pinning the wrong file.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Show.S01E01.720p.WEB.x264.srt": b"episode one",
                "Show.S01E02.720p.WEB.x264.srt": b"episode two",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 840,
                "is_pack": True,
                "kind": "episode",
                "season": 7,
                "episode": 20,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertNotIn("member", result)
        self.assertEqual(result["episode"], 20)

    def test_download_movie_multi_member_defers_to_host(self):
        # A movie archive with several release members has nothing to
        # disambiguate worker-side, so we defer instead of blindly pinning the
        # alphabetically first member.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "Movie.2020.1080p.BluRay.srt": b"bluray",
                "Movie.2020.1080p.WEB.srt": b"web",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 850,
                "kind": "movie",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertNotIn("member", result)
        # Movies carry no episode, so the host falls back to guessit on the archive.
        self.assertIsNone(result["episode"])

    def test_download_movie_skips_apple_double_to_pin_lone_member(self):
        # A single real subtitle alongside an AppleDouble sidecar must still pin
        # the real member, not the "._" file that sorts first.
        provider = self.mod.SubSourceProvider()
        archive = _zip_bytes(
            {
                "._Movie.2020.srt": b"garbage apple double",
                "Movie.2020.1080p.BluRay.srt": b"real subtitle",
            }
        )

        provider._http_get_bytes = lambda path, config: archive
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 860,
                "kind": "movie",
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        self.assertEqual(result["member"], "Movie.2020.1080p.BluRay.srt")

    def test_download_returns_rar_archive_for_host_picking(self):
        provider = self.mod.SubSourceProvider()
        body = _rar4_bytes("Show.S02E04.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")

        provider._http_get_bytes = lambda path, config: body
        result = provider.download(
            {
                "provider": "subsource",
                "schema": 1,
                "subtitle_id": 901,
                "kind": "episode",
                "season": 2,
                "episode": 4,
            },
            {"alpha3": "eng"},
            {"api_key": "test-key"},
        )

        # stdlib cannot list a rar, so the worker hands valid RAR bytes to the host with episode.
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertNotIn("member", result)
        self.assertEqual(result["episode"], 4)

    def test_download_accepts_real_rar4_and_valid_rar5_archives(self):
        provider = self.mod.SubSourceProvider()
        real_rar4 = (FIXTURE_DIR / "subcentral_blue_lights_ion10.rar").read_bytes()
        valid_rar5 = _rar5_bytes("Movie.2020.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHi\n")

        for subtitle_id, body in ((902, real_rar4), (903, valid_rar5)):
            provider._http_get_bytes = lambda path, config, data=body: data
            result = provider.download(
                {
                    "provider": "subsource",
                    "schema": 1,
                    "subtitle_id": subtitle_id,
                    "kind": "movie",
                },
                {"alpha3": "eng"},
                {"api_key": "test-key"},
            )
            self.assertIsNotNone(result)
            self.assertEqual(base64.b64decode(result["archive_b64"]), body)
            self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())

    def test_download_corrupt_or_unreadable_rar_fails_per_subtitle_without_raising(self):
        provider = self.mod.SubSourceProvider()
        valid_rar4 = _rar4_bytes("Show.S02E04.srt", b"subtitle bytes")
        corrupt_crc_rar4 = bytearray(valid_rar4)
        corrupt_crc_rar4[7] ^= 0xFF
        truncated_rar4 = valid_rar4[:-5]
        encrypted_header_rar4 = _rar4_bytes("Show.S02E04.srt", b"subtitle bytes", main_flags=0x0080)
        encrypted_file_rar4 = _rar4_bytes("Show.S02E04.srt", b"subtitle bytes", file_flags=0x8004)
        split_volume_rar4 = _rar4_bytes("Show.S02E04.srt", b"subtitle bytes", file_flags=0x8001)

        valid_rar5 = _rar5_bytes("Show.S02E04.srt", b"subtitle bytes")
        corrupt_crc_rar5 = bytearray(valid_rar5)
        corrupt_crc_rar5[8] ^= 0xFF
        truncated_rar5 = valid_rar5[:-4]
        crypt_extra_rec = _encode_rar5_vint(1) + _encode_rar5_vint(1)
        encrypted_file_rar5 = _rar5_bytes(
            "Show.S02E04.srt",
            b"subtitle bytes",
            file_head_flags=0x0003,
            extra=crypt_extra_rec,
        )

        bad_payloads = [
            b"Rar!\x1a\x07\x01\x00",
            b"Rar!\x1a\x07\x00not-a-valid-rar",
            bytes(corrupt_crc_rar4),
            truncated_rar4,
            encrypted_header_rar4,
            encrypted_file_rar4,
            split_volume_rar4,
            bytes(corrupt_crc_rar5),
            truncated_rar5,
            encrypted_file_rar5,
        ]

        for idx, bad_body in enumerate(bad_payloads, start=1):
            provider._http_get_bytes = lambda path, config, data=bad_body: data
            with self.assertLogs(self.mod.logger, level=logging.ERROR) as logs:
                result = provider.download(
                    {
                        "provider": "subsource",
                        "schema": 1,
                        "subtitle_id": 910 + idx,
                        "kind": "movie",
                    },
                    {"alpha3": "eng"},
                    {"api_key": "test-key"},
                )
            self.assertIsNone(result, f"corrupt RAR payload #{idx} should fail per subtitle")
            self.assertTrue(any("Could not read RAR subtitle" in msg for msg in logs.output))

    def test_download_corrupt_zip_and_unknown_binary_fail_per_subtitle(self):
        provider = self.mod.SubSourceProvider()
        for bad_body in (b"PK\x03\x04truncated-zip-bytes", b"\x00\x01\x02not-an-archive"):
            provider._http_get_bytes = lambda path, config, data=bad_body: data
            with self.assertLogs(self.mod.logger, level=logging.ERROR):
                result = provider.download(
                    {
                        "provider": "subsource",
                        "schema": 1,
                        "subtitle_id": 950,
                        "kind": "movie",
                    },
                    {"alpha3": "eng"},
                    {"api_key": "test-key"},
                )
            self.assertIsNone(result)

    def test_download_rejects_empty_body(self):
        provider = self.mod.SubSourceProvider()
        provider._http_get_bytes = lambda path, config: b"   "

        with self.assertRaisesRegex(ValueError, "empty"):
            provider.download(
                {"provider": "subsource", "schema": 1, "subtitle_id": 501},
                {"alpha3": "eng"},
                {"api_key": "test-key"},
            )

    def test_download_rejects_html_error_page(self):
        provider = self.mod.SubSourceProvider()
        provider._http_get_bytes = lambda path, config: b"<!DOCTYPE html><html><body>error</body></html>"

        with self.assertRaisesRegex(ValueError, "HTML"):
            provider.download(
                {"provider": "subsource", "schema": 1, "subtitle_id": 501},
                {"alpha3": "eng"},
                {"api_key": "test-key"},
            )


class _FakeResponse:
    def __init__(self, body, headers=None):
        self._body = body
        self.headers = headers or {}

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(code, body=b"", headers=None):
    return urllib.error.HTTPError(
        url="https://api.subsource.net/api/v1/test",
        code=code,
        msg="error",
        hdrs=headers or {},
        fp=io.BytesIO(body),
    )


def _ratelimit_headers(remaining, reset_in):
    reset_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=reset_in)
    return {
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": reset_at.isoformat().replace("+00:00", "Z"),
    }


class SubSourceTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.sleeps = []
        self._http_errors = []
        # Make the backoff sleep mockable and a no-op so the test does not wait.
        sleep_patcher = mock.patch.object(
            self.mod.time, "sleep", side_effect=lambda seconds: self.sleeps.append(seconds)
        )
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def tearDown(self):
        # The fixture builds real HTTPError objects backed by a temp file; close
        # them so the discarded intermediate retries do not emit ResourceWarning.
        for error in self._http_errors:
            error.close()

    def _install_urlopen(self, outcomes):
        # Each entry is either an exception, a _FakeResponse, or raw response bytes.
        for outcome in outcomes:
            if isinstance(outcome, urllib.error.HTTPError):
                self._http_errors.append(outcome)
        calls = []

        def fake_urlopen(opener_or_req, request=None, timeout=None):
            del timeout
            req = request if request is not None else opener_or_req
            calls.append(req)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, _FakeResponse):
                return outcome
            return _FakeResponse(outcome)

        urlopen_patcher = mock.patch.object(
            self.mod.urllib.request.OpenerDirector, "open", autospec=True, side_effect=fake_urlopen
        )
        urlopen_patcher.start()
        self.addCleanup(urlopen_patcher.stop)
        return calls

    def test_json_get_retries_urlerror_then_succeeds(self):
        provider = self.mod.SubSourceProvider()
        success = json.dumps({"success": True, "data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [urllib.error.URLError("connection reset"), success]
        )

        result = provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(result, {"success": True, "data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_bytes_get_retries_503_twice_then_succeeds(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen(
            [_http_error(503), _http_error(503), b"archive-bytes"]
        )

        result = provider._http_get_bytes("subtitles/1/download", {"api_key": "k"})

        self.assertEqual(result, b"archive-bytes")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_timeout_is_retried(self):
        provider = self.mod.SubSourceProvider()
        success = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen([socket.timeout("timed out"), success])

        result = provider._http_get_json("movies/search", {"q": "x"}, {"api_key": "k"})

        self.assertEqual(result, {"data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)

    def test_retry_gives_up_after_three_attempts(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen(
            [_http_error(500), _http_error(500), _http_error(500)]
        )

        # After exhausting retries the final HTTPError is re-raised and mapped by
        # the existing handler to a RuntimeError, exactly as before.
        with self.assertRaisesRegex(RuntimeError, "SubSource API error 500"):
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.sleeps), 2)

    def test_404_is_not_retried_and_propagates(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen([_http_error(404, b"not found")])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            provider._http_get_bytes("subtitles/1/download", {"api_key": "k"})

        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        ctx.exception.close()

    def test_400_is_not_retried_and_maps_to_runtimeerror(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen([_http_error(400, b"bad")])

        with self.assertRaisesRegex(RuntimeError, "request parameters are invalid") as ctx:
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        cause = ctx.exception.__cause__
        if cause is not None:
            cause.close()

    def test_429_honors_retry_after_header(self):
        provider = self.mod.SubSourceProvider()
        success = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [_http_error(429, headers={"Retry-After": "2"}), success]
        )

        result = provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(result, {"data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 2.0, delta=0.2)

    def test_429_prefers_short_rate_limit_reset_and_retries_once(self):
        provider = self.mod.SubSourceProvider()
        reset_at = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=12))
        reset_value = reset_at.isoformat().replace("+00:00", "Z")
        success = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [_http_error(429, headers={"X-RateLimit-Reset": reset_value}), success]
        )

        result = provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(result, {"data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreater(self.sleeps[0], 1)
        self.assertLessEqual(self.sleeps[0], 12)

    def test_429_reads_short_retry_after_from_response_body(self):
        provider = self.mod.SubSourceProvider()
        success = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [_http_error(429, b'{"retryAfter": 7}'), success]
        )

        result = provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(result, {"data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 7.0, delta=0.2)

    def test_429_with_long_reset_is_not_retried_or_shortened(self):
        provider = self.mod.SubSourceProvider()
        reset_at = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=20))
        reset_value = reset_at.isoformat().replace("+00:00", "Z")
        calls = self._install_urlopen(
            [_http_error(429, headers={"X-RateLimit-Reset": reset_value})]
        )

        with self.assertRaisesRegex(self.mod.TooManyRequests, "rate limit exceeded") as ctx:
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertGreater(ctx.exception.retry_after, 60)
        ctx.exception.__cause__.close()

    def test_429_without_delay_retries_with_exponential_backoff_and_succeeds(self):
        provider = self.mod.SubSourceProvider()
        success = json.dumps({"data": []}).encode("utf-8")
        err1 = _http_error(429, b"<html>too many requests</html>")
        err2 = _http_error(429, b"<html>too many requests</html>")
        calls = self._install_urlopen([err1, err2, success])

        result = provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(result, {"data": []})
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        err1.close()
        err2.close()

    def test_429_without_delay_raises_after_retry_attempts_exhausted(self):
        provider = self.mod.SubSourceProvider()
        err1 = _http_error(429, b"<html>too many requests</html>")
        err2 = _http_error(429, b"<html>too many requests</html>")
        err3 = _http_error(429, b"<html>too many requests</html>")
        calls = self._install_urlopen([err1, err2, err3])

        with self.assertRaisesRegex(self.mod.TooManyRequests, "rate limit exceeded") as ctx:
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        self.assertIsNone(ctx.exception.retry_after)
        err1.close()
        err2.close()
        err3.close()

    def test_429_retries_only_once_when_server_keeps_throttling(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen(
            [
                _http_error(429, headers={"Retry-After": "2"}),
                _http_error(429, headers={"Retry-After": "2"}),
            ]
        )

        with self.assertRaisesRegex(self.mod.TooManyRequests, "rate limit exceeded") as ctx:
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 2.0, delta=0.2)
        ctx.exception.__cause__.close()

    def test_shared_schedule_spreads_remaining_quota_across_provider_instances(self):
        first = self.mod.SubSourceProvider()
        second = self.mod.SubSourceProvider()
        body = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [
                _FakeResponse(body, headers=_ratelimit_headers(30, 30)),
                _FakeResponse(body),
            ]
        )

        first._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})
        second._http_get_json("subtitles", {"movieId": 2}, {"api_key": "k"})

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 1.0, delta=0.2)
        # API key stays in header, never in the URL query string.
        self.assertNotIn("api_key=", calls[0].full_url)
        self.assertEqual(calls[0].get_header("X-api-key"), "k")

    def test_refused_request_blocks_other_provider_instances(self):
        refused = self.mod.SubSourceProvider()
        other = self.mod.SubSourceProvider()
        reset_at = (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=self.mod.MAX_INLINE_RATE_LIMIT_WAIT_SECONDS + 15)
        )
        reset_value = reset_at.isoformat().replace("+00:00", "Z")
        calls = self._install_urlopen(
            [_http_error(429, headers={"X-RateLimit-Reset": reset_value})]
        )

        with self.assertRaises(self.mod.TooManyRequests) as first_ctx:
            refused._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})
        first_ctx.exception.__cause__.close()

        with self.assertRaises(self.mod.TooManyRequests) as second_ctx:
            other._http_get_json("subtitles", {"movieId": 2}, {"api_key": "k"})

        # Second provider is blocked before issuing any HTTP request.
        self.assertEqual(len(calls), 1)
        self.assertGreater(second_ctx.exception.retry_after, self.mod.MAX_INLINE_RATE_LIMIT_WAIT_SECONDS)

    def test_short_block_waits_inline_on_other_provider_instances(self):
        provider = self.mod.SubSourceProvider()
        body = json.dumps({"data": []}).encode("utf-8")
        self._install_urlopen([_FakeResponse(body)])

        self.mod._block_for(20)
        provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 20.0, delta=0.5)

    def test_shared_schedule_is_thread_safe(self):
        now = 1_700_000_000.0
        self.mod._rate_state.update({"blocked_until": 0.0, "last_sent": now, "interval": 1.0})

        barrier = threading.Barrier(4)
        errors = []

        def worker():
            try:
                barrier.wait()
                self.mod._throttle()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(self.mod.time, "time", return_value=now):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(sorted(self.sleeps), [1.0, 2.0, 3.0, 4.0])

    def test_pacing_interval_exceeding_inline_limit_raises_without_sleeping_or_advancing_last_sent(self):
        provider = self.mod.SubSourceProvider()
        body = json.dumps({"data": []}).encode("utf-8")
        calls = self._install_urlopen(
            [
                _FakeResponse(body, headers=_ratelimit_headers(1, 1200)),
                _FakeResponse(body),
            ]
        )

        provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})
        last_sent_after_first = self.mod._rate_state["last_sent"]

        with self.assertRaisesRegex(self.mod.TooManyRequests, "rate limit exceeded") as ctx:
            provider._http_get_json("subtitles", {"movieId": 2}, {"api_key": "k"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertGreater(ctx.exception.retry_after, self.mod.MAX_INLINE_RATE_LIMIT_WAIT_SECONDS)
        self.assertEqual(self.mod._rate_state["last_sent"], last_sent_after_first)

    def test_pacing_reservations_exceeding_inline_limit_do_not_mutate_last_sent(self):
        now = 1_700_000_000.0
        self.mod._rate_state.update({"blocked_until": 0.0, "last_sent": now, "interval": 25.0})

        with mock.patch.object(self.mod.time, "time", return_value=now):
            self.mod._throttle()
            self.mod._throttle()
            with self.assertRaises(self.mod.TooManyRequests) as ctx:
                self.mod._throttle()

        self.assertEqual(self.sleeps, [25.0, 50.0])
        self.assertEqual(ctx.exception.retry_after, 75)
        self.assertEqual(self.mod._rate_state["last_sent"], now + 50.0)

    def test_401_is_not_retried(self):
        provider = self.mod.SubSourceProvider()
        calls = self._install_urlopen([_http_error(401, b"invalid key")])

        with self.assertRaisesRegex(ValueError, "api_key is invalid") as ctx:
            provider._http_get_json("subtitles", {"movieId": 1}, {"api_key": "k"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])
        ctx.exception.__cause__.close()


class SubSourceAlternativeTitleAndImdbTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    @staticmethod
    def _subtitle(sub_id=8801, release="Infernal.Affairs.2002.1080p.BluRay.x264", lang="English"):
        return {
            "subtitleId": sub_id,
            "language": lang,
            "link": f"/subtitles/infernal-affairs/{lang.lower()}/{sub_id}",
            "releaseInfo": [release],
            "commentary": "",
            "hearingImpaired": False,
            "foreignParts": False,
            "contributors": _contributors(),
            "uploaderId": 20,
        }

    def test_imdb_lookup_accepts_localized_title_with_matching_imdb_id(self):
        provider = self.mod.SubSourceProvider()
        calls = []

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search" and params["searchType"] == "imdb":
                return {
                    "data": [
                        {
                            "movieId": 338564,
                            "title": "Infernal Affairs",
                            "releaseYear": 2002,
                            "imdbId": "tt0338564",
                        }
                    ]
                }
            if path == "subtitles":
                self.assertEqual(params["movieId"], 338564)
                return {"success": True, "data": [self._subtitle()]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "imdb_id": "tt0338564",
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ("movies/search", {"searchType": "imdb", "imdb": "tt0338564"}))
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("imdb_id", results[0]["matches"])

    def test_imdb_lookup_accepts_single_result_without_echoed_imdb_for_localized_title(self):
        provider = self.mod.SubSourceProvider()
        calls = []

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search" and params["searchType"] == "imdb":
                return {
                    "data": [
                        {"movieId": 338564, "title": "Infernal Affairs", "releaseYear": 2002}
                    ]
                }
            if path == "subtitles":
                return {"success": True, "data": [self._subtitle()]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {"kind": "movie", "title": "无间道", "year": 2002, "imdb_id": "tt0338564"},
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(len(results), 1)
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertIn("title", results[0]["matches"])

    def test_imdb_lookup_rejects_mismatched_returned_imdb_id_and_falls_back_to_alt_title(self):
        provider = self.mod.SubSourceProvider()
        calls = []

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search" and params["searchType"] == "imdb":
                return {
                    "data": [
                        {
                            "movieId": 999999,
                            "title": "Infernal Affairs",
                            "releaseYear": 2002,
                            "imdbId": "tt9999999",
                        }
                    ]
                }
            if path == "movies/search" and params.get("q") == "无间道":
                return {"data": []}
            if path == "movies/search" and params.get("q") == "infernal affairs":
                return {
                    "data": [
                        {
                            "movieId": 338564,
                            "title": "Infernal Affairs",
                            "releaseYear": 2002,
                            "imdbId": "tt0338564",
                        }
                    ]
                }
            if path == "subtitles":
                self.assertEqual(params["movieId"], 338564)
                return {"success": True, "data": [self._subtitle()]}
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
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
            {"api_key": "test-key"},
        )

        self.assertEqual(
            [params for path, params in calls if path == "movies/search"],
            [
                {"searchType": "imdb", "imdb": "tt0338564"},
                {"searchType": "text", "q": "无间道"},
                {"searchType": "text", "q": "infernal affairs"},
            ],
        )
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertNotIn("imdb_id", results[0]["matches"])

    def test_episode_alternative_series_fallback_is_bounded_and_stops_on_hit(self):
        provider = self.mod.SubSourceProvider()
        calls = []

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search":
                if params.get("q") == "infernal affairs":
                    return {
                        "data": [
                            {"movieId": 4401, "title": "Infernal Affairs", "releaseYear": 2016}
                        ]
                    }
                return {"data": []}
            if path == "subtitles":
                return {
                    "success": True,
                    "data": [self._subtitle(sub_id=8802, release="Infernal.Affairs.S01E02.1080p")],
                }
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "无间道",
                "alternative_series": ["無間道", "Infernal Affairs", "Unused Alias", "Extra 4", "Extra 5"],
                "year": 2016,
                "season": 1,
                "episode": 2,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        search_queries = [params["q"] for path, params in calls if path == "movies/search"]
        self.assertEqual(search_queries, ["无间道", "infernal affairs"])
        self.assertEqual(len(results), 1)
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_text_fallback_rejects_wrong_year_and_bounds_queries(self):
        provider = self.mod.SubSourceProvider()
        calls = []

        def stub(path, params, config):
            del config
            calls.append((path, dict(params)))
            if path == "movies/search":
                return {
                    "data": [
                        {"movieId": 555, "title": "Infernal Affairs", "releaseYear": 2020}
                    ]
                }
            raise AssertionError(f"unexpected call: {path} {params}")

        provider._http_get_json = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs", "Alias 2", "Alias 3", "Alias 4", "Alias 5"],
                "year": 2002,
            },
            [{"alpha3": "eng"}],
            {"api_key": "test-key"},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), self.mod.MAX_TITLE_SEARCH_QUERIES)


class SubSourceHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_empty_or_invalid_subtitle_id_guarded(self):
        video = {"kind": "movie", "title": "Dune", "year": 2021}
        langs = [{"alpha3": "eng"}]
        for bad_id in (None, "", "   ", "../etc", "12/34", True):
            item = {"subtitleId": bad_id, "language": "English", "releaseInfo": ["Dune.2021"]}
            self.assertIsNone(self.mod._candidate_from_item(video, langs, item))
        provider = self.mod.SubSourceProvider()
        for bad_id in (None, "", "../secret", "123?foo=1", False):
            with self.assertRaises(ValueError):
                provider.download(
                    {"provider": "subsource", "subtitle_id": bad_id},
                    {"alpha3": "eng"},
                    {"api_key": "k"},
                )

    def test_string_release_info_parsed_not_iterated_as_chars(self):
        self.assertEqual(self.mod.parse_release_season_episode("Show.S02E09.1080p"), (2, 9))

    def test_redirect_handler_blocks_off_domain_and_strips_api_key(self):
        handler = self.mod._SubSourceRedirectHandler()
        req = self.mod.urllib.request.Request(
            "https://api.subsource.net/api/v1/subtitles",
            headers={"X-API-Key": "secret", "Authorization": "Bearer x"},
        )
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/leak")
        same_site = handler.redirect_request(req, None, 302, "Found", {}, "https://subsource.net/other")
        hdrs = {k.lower() for k in same_site.headers} | {k.lower() for k in same_site.unredirected_hdrs}
        self.assertNotIn("x-api-key", hdrs)
        self.assertNotIn("authorization", hdrs)

    def test_zip_filters_backslash_hidden_and_forced_and_defer_includes_season(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("__MACOSX\\._Show.S01E01.srt", "mac")
            zf.writestr("dir\\.hidden.srt", "hid")
            zf.writestr("Show.S01E01.Forced.srt", "forced")
            zf.writestr("Show.S01E01.srt", "real")
        self.assertEqual(
            self.mod._select_zip_member(buf.getvalue(), {"kind": "episode", "season": 1, "episode": 1, "is_pack": True}),
            "Show.S01E01.srt",
        )
        seven_z = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 16
        res = self.mod._archive_payload(seven_z, {"season": 3, "episode": [4, 5]}, is_zip=False)
        self.assertEqual(res["season"], 3)
        self.assertEqual(res["episode"], 4)


if __name__ == "__main__":
    unittest.main()
