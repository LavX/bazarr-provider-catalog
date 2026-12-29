import base64
import hashlib
import importlib.util
import io
import json
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "jimaku"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "jimaku_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_json(name):
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


ENTRY_ANILIST = _fixture_json("jimaku_entries_anilist_154587.json")
ENTRY_MOVIE = _fixture_json("jimaku_entries_movie_query.json")
EMPTY = _fixture_json("jimaku_entries_empty.json")
FILES_EPISODE_05 = _fixture_json("jimaku_files_episode_05.json")
FILES_EPISODE_17 = _fixture_json("jimaku_files_episode_17.json")
FILES_ARCHIVES_ONLY = _fixture_json("jimaku_files_archives_only.json")
VIDEO_EPISODE = _fixture_json("jimaku_video_frieren_s01e05.json")
VIDEO_OFFSET = _fixture_json("jimaku_video_frieren_s02e05_offset.json")
VIDEO_MOVIE = _fixture_json("jimaku_video_godzilla_minus_one.json")
SRT_BODY = b"1\n00:00:01,000 --> 00:00:02,000\nJimaku fixture.\n"


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


class JimakuSearchParamTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_episode_prefers_anilist_id(self):
        params = self.mod.build_entry_search_params(
            VIDEO_EPISODE,
            enable_name_search_fallback=False,
        )

        self.assertEqual(params, {"anilist_id": 154587})

    def test_movie_uses_tmdb_id_when_available(self):
        params = self.mod.build_entry_search_params(
            VIDEO_MOVIE,
            enable_name_search_fallback=False,
        )

        self.assertEqual(params, {"tmdb_id": "movie:940721"})

    def test_episode_uses_series_tmdb_id_when_anilist_missing(self):
        params = self.mod.build_entry_search_params(
            {"kind": "episode", "series": "Frieren", "series_tmdb_id": 209867, "tmdb_id": 999999},
            enable_name_search_fallback=False,
        )

        self.assertEqual(params, {"tmdb_id": "tv:209867"})

    def test_name_fallback_appends_season_number_after_season_one(self):
        params = self.mod.build_entry_search_params(
            {"kind": "episode", "series": "Show", "season": 2},
            enable_name_search_fallback=True,
        )

        self.assertEqual(params, {"query": "show 2"})

    def test_episode_without_ids_and_disabled_fallback_returns_none(self):
        params = self.mod.build_entry_search_params(
            {"kind": "episode", "series": "Show", "season": 1},
            enable_name_search_fallback=False,
        )

        self.assertIsNone(params)


class JimakuFilterTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_language_detection_rejects_likely_multilingual_subtitles(self):
        self.assertEqual(self.mod.detect_subtitle_languages("Episode.JA.srt"), ["jpn"])
        self.assertEqual(
            self.mod.detect_subtitle_languages("Episode.JPSC.ass"),
            ["jpn", "srd"],
        )
        self.assertEqual(
            self.mod.detect_subtitle_languages("Episode.1080p.ass"),
            ["jpn"],
        )

    def test_filter_files_respects_ai_archive_corrupt_and_multilingual_rules(self):
        rows = self.mod.filter_file_entries(
            FILES_EPISODE_05,
            enable_archives_download=False,
            enable_ai_subs=False,
            only_archives=False,
        )

        self.assertEqual([row["name"] for row in rows], ["Sousou.no.Frieren.S01E05.JA.srt"])

    def test_filter_files_keeps_archive_when_archives_are_only_option(self):
        rows = self.mod.filter_file_entries(
            FILES_ARCHIVES_ONLY,
            enable_archives_download=False,
            enable_ai_subs=False,
            only_archives=False,
        )

        self.assertEqual([row["name"] for row in rows], ["Sousou.no.Frieren.S01.JP.zip"])

    def test_single_non_japanese_language_is_rejected(self):
        # An English-only file must not be exposed as a Japanese result.
        self.assertEqual(
            self.mod.detect_subtitle_languages("Episode.EN.srt"),
            ["eng"],
        )
        rows = self.mod.filter_file_entries(
            [
                {
                    "name": "Sousou.no.Frieren.S01E05.EN.srt",
                    "size": 12345,
                    "url": "https://jimaku.cc/files/frieren-s01e05-en.srt",
                }
            ],
            enable_archives_download=False,
            enable_ai_subs=False,
            only_archives=False,
        )

        self.assertEqual(rows, [])

    def test_plain_whisper_filename_is_filtered_as_ai_subtitle(self):
        rows = self.mod.filter_file_entries(
            [
                {
                    "name": "Show.S01E05.Whisper.JA.srt",
                    "size": 12345,
                    "url": "https://jimaku.cc/files/show-s01e05-whisper.srt",
                }
            ],
            enable_archives_download=False,
            enable_ai_subs=False,
            only_archives=False,
        )

        self.assertEqual(rows, [])

    def test_unsupported_companion_does_not_suppress_archive_only_entry(self):
        rows = self.mod.filter_file_entries(
            [
                {
                    "name": "Sousou.no.Frieren.S01.JP.zip",
                    "size": 50000,
                    "url": "https://jimaku.cc/files/frieren-pack.zip",
                },
                {
                    "name": "readme.txt",
                    "size": 1024,
                    "url": "https://jimaku.cc/files/readme.txt",
                },
            ],
            enable_archives_download=False,
            enable_ai_subs=False,
            only_archives=False,
        )

        self.assertEqual([row["name"] for row in rows], ["Sousou.no.Frieren.S01.JP.zip"])


class JimakuProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_api_key(self):
        provider = self.mod.JimakuProvider()

        with self.assertRaisesRegex(ValueError, "api_key"):
            provider.search(VIDEO_EPISODE, [{"alpha3": "jpn"}], {})

    def test_search_uses_anilist_entry_and_episode_files(self):
        provider = self.mod.JimakuProvider()
        calls = []
        responses = {
            "entries/search?anilist_id=154587": ENTRY_ANILIST,
            "entries/123/files?episode=5": FILES_EPISODE_05,
        }

        def get_json(path, params=None, config=None):
            key = self.mod.api_path(path, params)
            calls.append(key)
            if key not in responses:
                raise AssertionError(f"unexpected API call: {key}")
            return responses[key]

        provider._get_json = get_json
        results = provider.search(
            VIDEO_EPISODE,
            [{"alpha3": "jpn", "alpha2": "ja"}],
            {
                "api_key": "secret",
                "enable_name_search_fallback": False,
                "enable_archives_download": False,
                "enable_ai_subs": False,
            },
        )

        self.assertEqual(calls, ["entries/search?anilist_id=154587", "entries/123/files?episode=5"])
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider"], "jimaku")
        self.assertEqual(first["language"]["alpha3"], "jpn")
        self.assertEqual(first["provider_payload"]["url"], "https://jimaku.cc/files/frieren-s01e05.srt")
        self.assertEqual(first["provider_payload"]["episode"], 5)
        self.assertNotIn("api_key", first["provider_payload"])
        self.assertIn("episode", first["matches"])
        self.assertIn("audio_codec", first["matches"])

    def test_name_search_retries_live_action_without_anime_filter(self):
        provider = self.mod.JimakuProvider()
        calls = []
        responses = {
            "entries/search?anime=true&query=godzilla+minus+one": EMPTY,
            "entries/search?anime=false&query=godzilla+minus+one": ENTRY_MOVIE,
            "entries/456/files": [
                {
                    "last_modified": "2026-05-20T12:00:00Z",
                    "name": "Godzilla.Minus.One.2023.JA.srt",
                    "size": 12345,
                    "url": "https://jimaku.cc/files/godzilla-minus-one.srt",
                }
            ],
        }

        def get_json(path, params=None, config=None):
            key = self.mod.api_path(path, params)
            calls.append(key)
            if key not in responses:
                raise AssertionError(f"unexpected API call: {key}")
            return responses[key]

        provider._get_json = get_json
        results = provider.search(
            {"kind": "movie", "title": "Godzilla Minus One", "year": 2023},
            [{"alpha3": "jpn", "alpha2": "ja"}],
            {"api_key": "secret", "enable_name_search_fallback": True},
        )

        self.assertEqual(
            calls,
            [
                "entries/search?anime=true&query=godzilla+minus+one",
                "entries/search?anime=false&query=godzilla+minus+one",
                "entries/456/files",
            ],
        )
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])

    def test_episode_offset_tries_adjusted_episode_first(self):
        provider = self.mod.JimakuProvider()
        calls = []
        responses = {
            "entries/search?anilist_id=154587": ENTRY_ANILIST,
            "entries/123/files?episode=17": FILES_EPISODE_17,
        }

        def get_json(path, params=None, config=None):
            key = self.mod.api_path(path, params)
            calls.append(key)
            if key not in responses:
                raise AssertionError(f"unexpected API call: {key}")
            return responses[key]

        provider._get_json = get_json
        results = provider.search(
            VIDEO_OFFSET,
            [{"alpha3": "jpn", "alpha2": "ja"}],
            {"api_key": "secret", "enable_name_search_fallback": False},
        )

        self.assertEqual(calls, ["entries/search?anilist_id=154587", "entries/123/files?episode=17"])
        self.assertEqual(results[0]["provider_payload"]["episode"], 17)
        self.assertIn("episode", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        # Wrong episode or conflicting season still does not match offset translation.
        wrong_ep = self.mod.derive_matches(VIDEO_OFFSET, ENTRY_ANILIST[0], "Sousou.no.Frieren.S01E18.JA.srt", 17)
        wrong_season = self.mod.derive_matches(VIDEO_OFFSET, ENTRY_ANILIST[0], "Sousou.no.Frieren.S03E17.JA.srt", 17)
        self.assertNotIn("episode", wrong_ep)
        self.assertNotIn("episode", wrong_season)

    def test_episode_file_retry_without_episode_only_returns_archives(self):
        provider = self.mod.JimakuProvider()
        calls = []
        responses = {
            "entries/search?anilist_id=154587": ENTRY_ANILIST,
            "entries/123/files?episode=5": EMPTY,
            "entries/123/files": FILES_ARCHIVES_ONLY,
        }

        def get_json(path, params=None, config=None):
            key = self.mod.api_path(path, params)
            calls.append(key)
            if key not in responses:
                raise AssertionError(f"unexpected API call: {key}")
            return responses[key]

        provider._get_json = get_json
        results = provider.search(
            VIDEO_EPISODE,
            [{"alpha3": "jpn", "alpha2": "ja"}],
            {
                "api_key": "secret",
                "enable_name_search_fallback": False,
                "enable_archives_download": False,
            },
        )

        self.assertEqual(calls, ["entries/search?anilist_id=154587", "entries/123/files?episode=5", "entries/123/files"])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["provider_payload"]["is_archive"])


def _rar_body(payload=b""):
    # A minimal RAR4 signature is enough for byte-based archive detection; the host,
    # not the worker, extracts members.
    return b"Rar!\x1a\x07\x00" + payload


class JimakuDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_returns_direct_subtitle_payload(self):
        provider = self.mod.JimakuProvider()
        provider._http_get = lambda url, config=None: SRT_BODY

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-s01e05.srt",
                "filename": "Sousou.no.Frieren.S01E05.JA.srt",
                "is_archive": False,
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)
        self.assertEqual(result["content_sha256"], hashlib.sha256(SRT_BODY).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertNotIn("encoding", result)
        self.assertNotIn("archive_b64", result)

    def test_download_pins_season_episode_member_from_pack(self):
        # A season pack carries every episode; pin the unique S01E05 member so the host
        # reads it by name instead of guessing among all the members.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "Sousou.no.Frieren.S01E04.JA.srt": b"wrong",
                "Sousou.no.Frieren.S01E05.JA.srt": SRT_BODY,
                "Sousou.no.Frieren.S01E06.JA.srt": b"wrong",
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.zip",
                "filename": "Sousou.no.Frieren.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["member"], "Sousou.no.Frieren.S01E05.JA.srt")
        self.assertNotIn("episode", result)
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_pins_bare_episode_member(self):
        # Single-season packs often label members with a bare E05 and no season token.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "[Group] Frieren - E04 [JA].ass": b"wrong",
                "[Group] Frieren - E05 [JA].ass": SRT_BODY,
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.zip",
                "filename": "Frieren.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["member"], "[Group] Frieren - E05 [JA].ass")
        self.assertNotIn("episode", result)

    def test_download_narrows_by_season_across_repeated_episode(self):
        # A pack that repeats episode 05 across seasons must pin by BOTH season and episode.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "Show.S01E05.JA.srt": b"wrong",
                "Show.S02E05.JA.srt": SRT_BODY,
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/show-pack.zip",
                "filename": "Show.Complete.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 2, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["member"], "Show.S02E05.JA.srt")

    def test_download_defers_when_requested_episode_absent(self):
        # The pack carries episode markers but not episode 5: pinning a wrong member would
        # hard-fail the host download, so defer to host episode selection.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "Show.S01E04.JA.srt": b"e04",
                "Show.S01E06.JA.srt": b"e06",
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/show-pack.zip",
                "filename": "Show.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["episode"], 5)
        self.assertNotIn("member", result)
        self.assertNotIn("content_b64", result)

    def test_download_defers_when_only_other_season_carries_episode(self):
        # season=2 episode=5 against a single-season-1 pack. _normalize turns "Show.S01.E05"
        # into "show s01 e05", so the bare-E branch must NOT pin the S01E05 member: that would
        # silently deliver a wrong-season subtitle through the host's exact namelist match.
        # The member carries an S01 token that disagrees with the request, so defer instead.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "Show.S01.E05.JA.srt": b"wrong-season",
                "Show.S01.E04.JA.srt": b"e04",
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/show-pack.zip",
                "filename": "Show.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 2, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["episode"], 5)
        self.assertNotIn("member", result)
        self.assertNotIn("content_b64", result)

    def test_download_defers_when_multiple_members_claim_episode(self):
        # Two members claim S01E05 (different release groups); without a release signal the
        # worker cannot disambiguate, so defer rather than pin the wrong one.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "Show.S01E05.GroupA.JA.srt": b"a",
                "Show.S01E05.GroupB.JA.srt": b"b",
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/show-pack.zip",
                "filename": "Show.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["episode"], 5)
        self.assertNotIn("member", result)

    def test_download_ignores_sidecars_and_substring_episode_collisions(self):
        # __MACOSX/dot sidecars must never be pinned, and "720p"/"x264" must not be read as
        # episode 720/264. Only the real delimited S01E05 token may match.
        provider = self.mod.JimakuProvider()
        archive = _zip_body(
            {
                "__MACOSX/._Show.S01E05.JA.srt": b"junk",
                ".DS_Store": b"junk",
                "Show.S01E05.1080p.x264.JA.srt": SRT_BODY,
                "Show.S01E20.720p.JA.srt": b"wrong",
            }
        )
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/show-pack.zip",
                "filename": "Show.S01.JP.zip",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(result["member"], "Show.S01E05.1080p.x264.JA.srt")

    def test_download_returns_raw_rar_archive_with_episode(self):
        provider = self.mod.JimakuProvider()
        archive = _rar_body(b"\x01\x02\x03payload")
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.rar",
                "filename": "Sousou.no.Frieren.S01.JP.rar",
                "is_archive": True,
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["episode"], 5)
        self.assertNotIn("content_b64", result)

    def test_download_archive_carries_none_episode_for_movie(self):
        provider = self.mod.JimakuProvider()
        archive = _zip_body({"Godzilla.Minus.One.2023.JA.srt": SRT_BODY})
        provider._http_get = lambda url, config=None: archive

        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/godzilla-pack.zip",
                "filename": "Godzilla.Minus.One.2023.JP.zip",
                "is_archive": True,
                "episode": None,
                "video": {"kind": "movie", "title": "Godzilla Minus One"},
            },
            {"alpha3": "jpn", "alpha2": "ja"},
            {"api_key": "secret"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertIsNone(result["episode"])

    def test_download_rejects_empty_body(self):
        provider = self.mod.JimakuProvider()
        provider._http_get = lambda url, config=None: b"   "

        with self.assertRaisesRegex(ValueError, "empty"):
            provider.download(
                {
                    "provider": "jimaku",
                    "schema": 1,
                    "url": "https://jimaku.cc/files/frieren-s01e05.srt",
                    "filename": "Sousou.no.Frieren.S01E05.JA.srt",
                    "is_archive": False,
                },
                {"alpha3": "jpn", "alpha2": "ja"},
                {"api_key": "secret"},
            )

    def test_download_rejects_html_error_page(self):
        provider = self.mod.JimakuProvider()
        provider._http_get = lambda url, config=None: b"<!DOCTYPE html><html><body>Not found</body></html>"

        with self.assertRaisesRegex(ValueError, "HTML"):
            provider.download(
                {
                    "provider": "jimaku",
                    "schema": 1,
                    "url": "https://jimaku.cc/files/frieren-s01e05.srt",
                    "filename": "Sousou.no.Frieren.S01E05.JA.srt",
                    "is_archive": False,
                },
                {"alpha3": "jpn", "alpha2": "ja"},
                {"api_key": "secret"},
            )

    def test_7z_archive_accepted_and_passed_through_with_coerced_episode(self):
        rows = self.mod.filter_file_entries(
            [
                {
                    "name": "Sousou.no.Frieren.S01.JP.7z",
                    "size": 50000,
                    "url": "https://jimaku.cc/files/frieren-pack.7z",
                }
            ],
            enable_archives_download=True,
            enable_ai_subs=False,
            only_archives=False,
        )
        self.assertEqual([r["name"] for r in rows], ["Sousou.no.Frieren.S01.JP.7z"])

        provider = self.mod.JimakuProvider()
        raw_7z = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 16
        provider._http_get = lambda url, config=None: raw_7z
        result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.7z",
                "filename": "Sousou.no.Frieren.S01.JP.7z",
                "episode": "5",
            },
            {"alpha3": "jpn"},
            {"api_key": "secret"},
        )
        self.assertEqual(base64.b64decode(result["archive_b64"]), raw_7z)
        self.assertEqual(result["episode"], 5)

        neg_result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.7z",
                "filename": "Sousou.no.Frieren.S01.JP.7z",
                "episode": -1,
                "video": {"episode": -5},
            },
            {"alpha3": "jpn"},
            {"api_key": "secret"},
        )
        self.assertIsNone(neg_result["episode"])

        fallback_result = provider.download(
            {
                "provider": "jimaku",
                "schema": 1,
                "url": "https://jimaku.cc/files/frieren-pack.7z",
                "filename": "Sousou.no.Frieren.S01.JP.7z",
                "episode": -2,
                "video": {"episode": 0},
            },
            {"alpha3": "jpn"},
            {"api_key": "secret"},
        )
        self.assertEqual(fallback_result["episode"], 0)

    def test_download_excludes_forced_zip_members(self):
        provider = self.mod.JimakuProvider()
        mixed = _zip_body(
            {
                "Show.S01E05.JA.srt": SRT_BODY,
                "Show.S01E05.JA.forced.srt": b"signs",
            }
        )
        provider._http_get = lambda url, config=None: mixed
        result = provider.download(
            {
                "provider": "jimaku",
                "url": "https://jimaku.cc/files/show.zip",
                "episode": 5,
                "video": {"kind": "episode", "season": 1, "episode": 5},
            },
            {"alpha3": "jpn"},
            {"api_key": "secret"},
        )
        self.assertEqual(result["member"], "Show.S01E05.JA.srt")

        forced_only = _zip_body({"Show.S01E05.JA.forced.srt": b"signs"})
        provider._http_get = lambda url, config=None: forced_only
        with self.assertRaisesRegex(ValueError, "forced"):
            provider.download(
                {
                    "provider": "jimaku",
                    "url": "https://jimaku.cc/files/show.zip",
                    "episode": 5,
                    "video": {"kind": "episode", "season": 1, "episode": 5},
                },
                {"alpha3": "jpn"},
                {"api_key": "secret"},
            )

    def test_http_get_caps_response_size_and_closes_http_errors(self):
        import urllib.error
        from unittest.mock import patch

        provider = self.mod.JimakuProvider()

        class _BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"x" * (size if size > 0 else 200)

        class _Opener:
            def __init__(self, outcomes):
                self._outcomes = list(outcomes)

            def open(self, req, timeout=None):
                del req, timeout
                item = self._outcomes.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        with patch.object(self.mod.urllib.request, "build_opener", return_value=_Opener([_BigResp()])):
            with self.assertRaisesRegex(ValueError, "size limit"):
                provider._http_get("https://jimaku.cc/files/a.srt", config={"api_key": "k"}, max_bytes=32)

        err401 = urllib.error.HTTPError("https://jimaku.cc/api/entries", 401, "Unauthorized", {}, io.BytesIO(b""))
        with patch.object(self.mod.urllib.request, "build_opener", return_value=_Opener([err401])):
            with self.assertRaises(PermissionError):
                provider._http_get("entries/search", config={"api_key": "bad"}, api=True)
        self.assertTrue(err401.fp.closed)

        err429 = urllib.error.HTTPError(
            "https://jimaku.cc/api/entries", 429, "Too Many", {"x-ratelimit-reset-after": "0"}, io.BytesIO(b"")
        )
        ok_resp = type("_Ok", (), {"__enter__": lambda s: s, "__exit__": lambda s, *a: False, "read": lambda s, n=-1: b"[]"})()
        with patch.object(self.mod.time, "sleep"), patch.object(
            self.mod.urllib.request, "build_opener", return_value=_Opener([err429, ok_resp])
        ):
            self.assertEqual(provider._http_get("entries/search", config={"api_key": "k"}, api=True), b"[]")
        self.assertTrue(err429.fp.closed)


class JimakuMatchAndScoreTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.entry = {
            "id": 42,
            "name": "Usagi Drop",
            "english_name": "Bunny Drop",
            "japanese_name": "うさぎドロップ",
        }

    def _episode(self, **overrides):
        video = {
            "kind": "episode",
            "series": "Usagi Drop",
            "season": 1,
            "episode": 1,
            "year": 2011,
        }
        video.update(overrides)
        return video

    def test_absolute_episode_matches_when_filename_uses_absolute_numbering(self):
        video = self._episode(season=2, episode=1, absolute_episode=13)
        matches = self.mod.derive_matches(video, self.entry, "[Group] Usagi Drop - 13 [1080p].srt")

        self.assertIn("episode", matches)
        self.assertIn("season", matches)

    def test_standard_episode_match_does_not_infer_season(self):
        video = self._episode(season=1, episode=1)
        matches = self.mod.derive_matches(video, self.entry, "Usagi Drop - E01 [TV].srt")

        self.assertIn("episode", matches)
        self.assertNotIn("season", matches)

    def test_absolute_episode_ignored_when_guessed_season_conflicts(self):
        video = self._episode(season=2, episode=1, absolute_episode=13)
        matches = self.mod.derive_matches(video, self.entry, "Usagi Drop S01E13.srt")

        self.assertNotIn("episode", matches)
        self.assertNotIn("season", matches)

    def test_absolute_episode_ignored_when_video_has_no_absolute_episode(self):
        video = self._episode(season=2, episode=1, absolute_episode=None)
        matches = self.mod.derive_matches(video, self.entry, "[Group] Usagi Drop - 13 [1080p].srt")

        self.assertNotIn("episode", matches)

    def test_standard_episode_still_matches(self):
        video = self._episode(season=1, episode=1)
        matches = self.mod.derive_matches(video, self.entry, "Usagi Drop - S01E01.srt")

        self.assertIn("series", matches)
        self.assertIn("season", matches)
        self.assertIn("episode", matches)

    def test_source_and_release_attributes_differentiate_scores(self):
        video = self._episode(
            season=1,
            episode=1,
            source="Blu-ray",
            resolution="1080p",
            video_codec="H.264",
            release_group="Pog42",
        )
        bd_exact = self.mod.derive_matches(
            video,
            self.entry,
            "[Pog42][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
        )
        bd_other_group = self.mod.derive_matches(
            video,
            self.entry,
            "[A.I.R.nesSub][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
        )
        tv = self.mod.derive_matches(video, self.entry, "Usagi Drop - E01 [TV].srt")

        self.assertIn("source", bd_other_group)
        self.assertIn("resolution", bd_other_group)
        self.assertIn("video_codec", bd_other_group)
        self.assertNotIn("release_group", bd_other_group)
        self.assertIn("release_group", bd_exact)
        self.assertNotIn("source", tv)
        self.assertGreater(self.mod.compute_score(bd_exact), self.mod.compute_score(bd_other_group))
        self.assertGreater(self.mod.compute_score(bd_other_group), self.mod.compute_score(tv))

    def test_srt_files_keep_audio_codec_priority_over_ass(self):
        video = self._episode(season=1, episode=1)
        srt_matches = self.mod.derive_matches(video, self.entry, "Usagi Drop - E01.srt")
        ass_matches = self.mod.derive_matches(video, self.entry, "Usagi Drop - E01.ass")

        self.assertIn("audio_codec", srt_matches)
        self.assertNotIn("audio_codec", ass_matches)
        self.assertGreater(self.mod.compute_score(srt_matches), self.mod.compute_score(ass_matches))

    def test_search_sorts_differentiated_candidates_by_release_match(self):
        provider = self.mod.JimakuProvider()
        responses = {
            "entries/search?anilist_id=10162": [self.entry],
            "entries/42/files?episode=1": [
                {
                    "name": "Usagi Drop - E01 [TV].ass",
                    "size": 12000,
                    "url": "https://jimaku.cc/files/tv.ass",
                },
                {
                    "name": "[A.I.R.nesSub][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
                    "size": 15000,
                    "url": "https://jimaku.cc/files/bd.srt",
                },
                {
                    "name": "[Pog42][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
                    "size": 15000,
                    "url": "https://jimaku.cc/files/pog42.srt",
                },
            ],
        }
        provider._get_json = lambda path, params=None, config=None: responses[self.mod.api_path(path, params)]
        video = self._episode(
            anilist_id=10162,
            source="Blu-ray",
            resolution="1080p",
            video_codec="H.264",
            release_group="Pog42",
        )
        results = provider.search(video, [{"alpha3": "jpn"}], {"api_key": "secret"})

        self.assertEqual(
            [row["filename"] for row in results],
            [
                "[Pog42][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
                "[A.I.R.nesSub][Usagi_Drop][01][BDRIP][1920x1080_10bpp][AVC_FLAC].jp.srt",
                "Usagi Drop - E01 [TV].ass",
            ],
        )
        scores = [row["score"] for row in results]
        self.assertEqual(len(set(scores)), 3)
