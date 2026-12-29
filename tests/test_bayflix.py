import base64
import hashlib
import importlib.util
import io
import json
import stat
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "bayflix"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "bayflix_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_bytes(name):
    return (FIXTURE_DIR / name).read_bytes()


def _movie_video(**overrides):
    video = {"kind": "movie", "title": "Dune", "year": 2021}
    video.update(overrides)
    return video


def _episode_video(**overrides):
    video = {
        "kind": "episode",
        "series": "Breaking Bad",
        "title": "Pilot",
        "season": 1,
        "episode": 1,
        "year": 2008,
    }
    video.update(overrides)
    return video


def _zip_bytes(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return output.getvalue()


class BayflixTestCase(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _provider_with_stub(self, responses):
        provider = self.mod.BayflixProvider()
        calls = []

        def stub(url, timeout=20, max_bytes=4 * 1024 * 1024):
            calls.append((url, timeout, max_bytes))
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            value = responses[url]
            if isinstance(value, Exception):
                raise value
            return value

        provider._http_get = stub
        return provider, calls


class SearchQueryTests(BayflixTestCase):
    def test_movie_title_query(self):
        self.assertEqual(self.mod._search_title(_movie_video()), "Dune")

    def test_movie_missing_title_returns_none(self):
        self.assertIsNone(self.mod._search_title({"kind": "movie", "title": "   "}))

    def test_episode_series_query(self):
        self.assertEqual(self.mod._search_title(_episode_video()), "Breaking Bad")

    def test_episode_missing_season_or_episode_returns_none(self):
        self.assertIsNone(self.mod._search_title({"kind": "episode", "series": "Breaking Bad", "season": 1}))
        self.assertIsNone(self.mod._search_title({"kind": "episode", "series": "Breaking Bad", "episode": 1}))
        self.assertIsNone(
            self.mod._search_title({"kind": "episode", "series": "Breaking Bad", "season": True, "episode": 1})
        )

    def test_unknown_kind_returns_none(self):
        self.assertIsNone(self.mod._search_title({"kind": "other"}))
        self.assertIsNone(self.mod._search_title(None))


class LanguageAndMetadataTests(BayflixTestCase):
    def test_accepts_plain_bulgarian(self):
        expected = {"alpha3": "bul", "alpha2": "bg", "hi": False, "forced": False}
        self.assertEqual(self.mod._requested_language([{"alpha3": "bul"}]), expected)
        self.assertEqual(self.mod._requested_language([{"alpha2": "bg"}]), expected)

    def test_rejects_other_languages_and_variants(self):
        self.assertIsNone(self.mod._requested_language([{"alpha3": "eng"}]))
        self.assertIsNone(self.mod._requested_language([{"alpha3": "bul", "hi": True}]))
        self.assertIsNone(self.mod._requested_language([{"alpha3": "bul", "forced": True}]))
        self.assertIsNone(self.mod._requested_language([]))

    def test_extracts_fps_and_cds(self):
        desc = "Dune.2021.1080p.WEBRip.x264-SHITBOX\n\nFPS: 23.976 | CDs: 1"
        self.assertEqual(self.mod._extract_fps(desc), 23.976)
        self.assertEqual(self.mod._extract_cds(desc), 1)
        self.assertEqual(self.mod._extract_cds("CD: 2"), 2)
        self.assertIsNone(self.mod._extract_fps("FPS: 0"))
        self.assertIsNone(self.mod._extract_fps("no fps here"))
        self.assertIsNone(self.mod._extract_cds("CDs: 0"))

    def test_episode_tuple_parsing(self):
        self.assertEqual(self.mod._episode_tuple("Breaking.Bad.S01E01.720p"), (1, 1))
        self.assertEqual(self.mod._episode_tuple("Breaking_Bad_s1e02_web"), (1, 2))
        self.assertEqual(self.mod._episode_tuple("Show.1x05.HDTV"), (1, 5))
        self.assertEqual(self.mod._episode_tuple("Anime.S01E105.1080p"), (1, 105))
        self.assertIsNone(self.mod._episode_tuple("Movie.1080x720.x264"))
        self.assertIsNone(self.mod._episode_tuple("Show.E01"))


class IdAndUrlValidationTests(BayflixTestCase):
    def test_valid_file_ids(self):
        for value in ("dune-2021", "65f1a2b3c4d5e6f7a8b9c0d1", "bb_s01e01.v2", 12345):
            self.assertTrue(self.mod._valid_file_id(value), value)

    def test_invalid_file_ids_are_rejected(self):
        for value in (
            None,
            "",
            "   ",
            True,
            0,
            -5,
            ".",
            "..",
            "../secret",
            "abc/def",
            "abc\\def",
            "id?foo=bar",
            "id#frag",
            "id with spaces",
            "a..b",
        ):
            self.assertFalse(self.mod._valid_file_id(value), repr(value))

    def test_normalize_download_url_allows_only_same_origin_https(self):
        self.assertEqual(
            self.mod._normalize_download_url("/api/subtitles/download/dune-2021"),
            "https://bayflix.sb/api/subtitles/download/dune-2021",
        )
        self.assertEqual(
            self.mod._normalize_download_url("https://bayflix.sb/api/subtitles/download/dune-2021"),
            "https://bayflix.sb/api/subtitles/download/dune-2021",
        )
        for bad in (
            "",
            None,
            "http://bayflix.sb/api/subtitles/download/dune-2021",
            "https://evil.example/api/subtitles/download/dune-2021",
            "https://bayflix.sb.evil.example/api/subtitles/download/dune-2021",
            "https://user:pass@bayflix.sb/api/subtitles/download/dune-2021",
            "https://bayflix.sb:8443/api/subtitles/download/dune-2021",
            "javascript:alert(1)",
            "https://bayflix.sb/",
        ):
            self.assertIsNone(self.mod._normalize_download_url(bad), repr(bad))


class ParseSearchResultsTests(BayflixTestCase):
    def test_parses_fixtures(self):
        movies = self.mod._parse_search_results(_fixture_bytes("bayflix_search_dune.json"))
        self.assertEqual(len(movies), 4)
        episodes = self.mod._parse_search_results(_fixture_bytes("bayflix_search_breaking_bad.json"))
        self.assertEqual(len(episodes), 4)

    def test_null_or_empty_list_returns_empty(self):
        self.assertEqual(self.mod._parse_search_results(b"null"), [])
        self.assertEqual(self.mod._parse_search_results(b"[]"), [])

    def test_drops_malformed_items_and_bad_ids(self):
        body = json.dumps(
            [
                {"_id": "ok-1", "title": "Dune"},
                {"_id": "../escape", "title": "Bad"},
                {"title": "Missing ID"},
                "not-a-dict",
            ]
        ).encode("utf-8")
        items = self.mod._parse_search_results(body)
        self.assertEqual([item["_id"] for item in items], ["ok-1"])

    def test_rejects_non_list_or_invalid_json(self):
        with self.assertRaises(ValueError):
            self.mod._parse_search_results(b'{"error": 522}')
        with self.assertRaises(ValueError):
            self.mod._parse_search_results(b"<html>error</html>")


class FilteringAndMatchingTests(BayflixTestCase):
    def test_movie_filter_respects_year_tolerance_and_media_type(self):
        items = {
            item["_id"]: item
            for item in self.mod._parse_search_results(_fixture_bytes("bayflix_search_dune.json"))
        }
        video = _movie_video(year=2021)
        self.assertTrue(self.mod._matches_movie(items["dune-2021"], video))
        self.assertTrue(self.mod._matches_movie(items["dune-2022-alt"], video))
        self.assertFalse(self.mod._matches_movie(items["dune-1964"], video))
        self.assertFalse(self.mod._matches_movie(items["dune-prophecy-tv"], video))

    def test_episode_filter_checks_release_name_and_description(self):
        items = {
            item["_id"]: item
            for item in self.mod._parse_search_results(
                _fixture_bytes("bayflix_search_breaking_bad.json")
            )
        }
        video = _episode_video(season=1, episode=1)
        self.assertTrue(self.mod._matches_episode(items["bb-s01e01"], video))
        self.assertTrue(self.mod._matches_episode(items["bb-s01e01-desc"], video))
        self.assertFalse(self.mod._matches_episode(items["bb-s01e02"], video))
        self.assertFalse(self.mod._matches_episode(items["bb-movie"], video))

    def test_derive_matches_for_movie_and_episode(self):
        items = {
            item["_id"]: item
            for item in self.mod._parse_search_results(_fixture_bytes("bayflix_search_dune.json"))
        }
        movie = _movie_video(
            source="WEBRip",
            resolution="1080p",
            video_codec="H.264",
            release_group="SHITBOX",
        )
        matches = self.mod._derive_matches(movie, items["dune-2021"])
        for key in ("title", "year", "source", "resolution", "video_codec", "release_group"):
            self.assertIn(key, matches)

        ep_items = {
            item["_id"]: item
            for item in self.mod._parse_search_results(
                _fixture_bytes("bayflix_search_breaking_bad.json")
            )
        }
        episode = _episode_video(
            source="Blu-ray",
            resolution="720p",
            video_codec="H.264",
            release_group="REWARD",
        )
        ep_matches = self.mod._derive_matches(episode, ep_items["bb-s01e01"])
        for key in ("series", "season", "episode", "year", "source", "resolution", "video_codec", "release_group"):
            self.assertIn(key, ep_matches)

    def test_derive_matches_coerces_list_metadata_and_avoids_source_leakage(self):
        video = _movie_video(
            title="The Web",
            year=2024,
            source=["Web"],
            audio_codec=["EAC3"],
            release_group="BD",
        )
        item = {
            "_id": "the-web-2024",
            "title": "The Web",
            "release_name": ["The.Web.2024.1080p.BluRay.DDP5.1.x264-BD"],
            "release_date": "2024-05-01",
            "media_type": "movie",
        }
        matches = self.mod._derive_matches(video, item)
        self.assertNotIn("source", matches)
        self.assertIn("audio_codec", matches)
        self.assertIn("release_group", matches)


class SearchIntegrationTests(BayflixTestCase):
    def test_movie_search_filters_and_builds_candidates(self):
        provider, calls = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/search?title=Dune": _fixture_bytes(
                    "bayflix_search_dune.json"
                )
            }
        )
        results = provider.search(
            _movie_video(release_group="SHITBOX"),
            [{"alpha3": "bul", "hi": False, "forced": False}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["id"] for r in results], ["bayflix-dune-2021", "bayflix-dune-2022-alt"])
        first = results[0]
        self.assertEqual(first["provider"], "bayflix")
        self.assertEqual(first["page_link"], "https://bayflix.sb/api/subtitles/download/dune-2021")
        self.assertEqual(first["display"]["fps"], 23.976)
        self.assertEqual(first["display"]["num_cds"], 1)
        self.assertEqual(first["score"], 100)
        self.assertIn("release_group", first["matches"])
        self.assertEqual(
            results[1]["page_link"],
            "https://bayflix.sb/api/subtitles/download/dune-2022-alt",
        )

    def test_episode_search_filters_and_uses_description_fallback(self):
        provider, calls = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/search?title=Breaking+Bad": _fixture_bytes(
                    "bayflix_search_breaking_bad.json"
                )
            }
        )
        results = provider.search(
            _episode_video(
                season=1,
                episode=1,
                source="WEB-DL",
                audio_codec="EAC3",
                release_group="NTb",
            ),
            [{"alpha3": "bul"}],
            {},
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["id"] for r in results], ["bayflix-bb-s01e01", "bayflix-bb-s01e01-desc"])
        desc_result = results[1]
        self.assertIn("1x01", desc_result["release_info"])
        self.assertIn("audio_codec", desc_result["matches"])
        self.assertIn("release_group", desc_result["matches"])
        self.assertEqual(desc_result["provider_payload"]["season"], 1)
        self.assertEqual(desc_result["provider_payload"]["episode"], 1)

    def test_search_ignores_foreign_subtitle_link_and_falls_back_to_canonical_url(self):
        body = json.dumps(
            [
                {
                    "_id": "dune-2021",
                    "title": "Dune",
                    "release_name": ["Dune.2021.1080p.BluRay.x264-BGG"],
                    "release_date": "2021-09-15",
                    "media_type": "movie",
                    "subtitle_link": "https://evil.example/payload.zip",
                }
            ]
        ).encode("utf-8")
        provider, _ = self._provider_with_stub(
            {"https://bayflix.sb/api/subtitles/search?title=Dune": body}
        )
        results = provider.search(_movie_video(), [{"alpha3": "bul"}], {})
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0]["page_link"],
            "https://bayflix.sb/api/subtitles/download/dune-2021",
        )

    def test_search_propagates_http_errors(self):
        error = urllib.error.HTTPError(
            "https://bayflix.sb/api/subtitles/search?title=Dune",
            522,
            "Origin Connection Time-out",
            {},
            None,
        )
        provider, _ = self._provider_with_stub(
            {"https://bayflix.sb/api/subtitles/search?title=Dune": error}
        )
        try:
            with self.assertRaises(urllib.error.HTTPError):
                provider.search(_movie_video(), [{"alpha3": "bul"}], {})
        finally:
            error.close()

    def test_search_returns_empty_for_unsupported_language_or_media(self):
        provider, calls = self._provider_with_stub({})
        self.assertEqual(provider.search(_movie_video(), [{"alpha3": "eng"}], {}), [])
        self.assertEqual(provider.search({"kind": "other", "title": "Dune"}, [{"alpha3": "bul"}], {}), [])
        self.assertEqual(calls, [])


class DownloadTests(BayflixTestCase):
    def test_zip_movie_download_selects_matching_release_member(self):
        archive = _zip_bytes(
            {
                "Dune.2021.1080p.BluRay.x264-BGG.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBluray\n",
                "Dune.2021.1080p.WEBRip.x264-SHITBOX.srt": b"1\n00:00:01,000 --> 00:00:02,000\nWeb\n",
                "Dune.2021.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            }
        )
        url = "https://bayflix.sb/api/subtitles/download/dune-2021"
        provider, _ = self._provider_with_stub({url: archive})
        result = provider.download(
            {
                "provider": "bayflix",
                "file_id": "dune-2021",
                "download_url": url,
                "kind": "movie",
                "title": "Dune",
                "video": {"source": "WEBRip", "release_group": "SHITBOX"},
            },
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(result["member"], "Dune.2021.1080p.WEBRip.x264-SHITBOX.srt")
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)

    def test_zip_episode_download_pins_matching_episode_or_defers_to_host(self):
        archive = _zip_bytes(
            {
                "Breaking.Bad.S01E01.720p.BluRay.x264-REWARD.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
                "Breaking.Bad.S01E02.720p.BluRay.x264-REWARD.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
            }
        )
        url = "https://bayflix.sb/api/subtitles/download/bb-pack"
        provider, _ = self._provider_with_stub({url: archive})
        pinned = provider.download(
            {"provider": "bayflix", "file_id": "bb-pack", "kind": "episode", "season": 1, "episode": 2},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(pinned["member"], "Breaking.Bad.S01E02.720p.BluRay.x264-REWARD.srt")

        deferred = provider.download(
            {"provider": "bayflix", "file_id": "bb-pack", "kind": "episode", "season": 1, "episode": 3},
            {"alpha3": "bul"},
            {},
        )
        self.assertNotIn("member", deferred)
        self.assertEqual(deferred["season"], 1)
        self.assertEqual(deferred["episode"], 3)

    def test_zip_episode_download_rejects_when_requested_episode_is_only_forced(self):
        archive = _zip_bytes(
            {
                "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2 forced\n",
            }
        )
        nested_archive = _zip_bytes(
            {
                "Subs/Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
                "Subs/Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2 forced\n",
            }
        )
        url = "https://bayflix.sb/api/subtitles/download/forced-ep2"
        nested_url = "https://bayflix.sb/api/subtitles/download/forced-ep2-nested"
        provider, _ = self._provider_with_stub({url: archive, nested_url: nested_archive})

        with self.assertRaisesRegex(ValueError, "S01E02"):
            provider.download(
                {"provider": "bayflix", "file_id": "forced-ep2", "kind": "episode", "season": 1, "episode": 2},
                {"alpha3": "bul"},
                {},
            )

        with self.assertRaisesRegex(ValueError, "S01E02"):
            provider.download(
                {"provider": "bayflix", "file_id": "forced-ep2-nested", "kind": "episode", "season": 1, "episode": 2},
                {"alpha3": "bul"},
                {},
            )

        ep1 = provider.download(
            {"provider": "bayflix", "file_id": "forced-ep2", "kind": "episode", "season": 1, "episode": 1},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(ep1["member"], "Show.S01E01.srt")
        self.assertEqual(ep1["archive_sha256"], hashlib.sha256(archive).hexdigest())

    def test_zip_episode_download_pins_best_eligible_member_when_forced_also_present(self):
        archive = _zip_bytes(
            {
                "Show.S01E02.1080p.BluRay.x264-BGG.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBluray\n",
                "Show.S01E02.1080p.WEBRip.x264-NTb.srt": b"1\n00:00:01,000 --> 00:00:02,000\nWeb\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            }
        )
        url = "https://bayflix.sb/api/subtitles/download/multi-ep2"
        provider, _ = self._provider_with_stub({url: archive})
        result = provider.download(
            {
                "provider": "bayflix",
                "file_id": "multi-ep2",
                "kind": "episode",
                "season": 1,
                "episode": 2,
                "title": "Show",
                "video": {"source": "WEBRip", "release_group": "NTb"},
            },
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(result["member"], "Show.S01E02.1080p.WEBRip.x264-NTb.srt")
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())

    def test_zip_episode_download_strips_forced_members_when_deferring_to_host(self):
        ep1_body = b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n"
        ep2_body = b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n"
        non_sxe_archive = _zip_bytes(
            {
                "Show.Episode.01.srt": ep1_body,
                "Show.Episode.02.srt": ep2_body,
                "Show.Episode.02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2 forced\n",
            }
        )
        sxe_mixed_archive = _zip_bytes(
            {
                "Show.S01E01.srt": ep1_body,
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2 forced\n",
            }
        )
        url_non_sxe = "https://bayflix.sb/api/subtitles/download/defer-non-sxe"
        url_mixed = "https://bayflix.sb/api/subtitles/download/defer-mixed"
        provider, _ = self._provider_with_stub(
            {url_non_sxe: non_sxe_archive, url_mixed: sxe_mixed_archive}
        )

        deferred = provider.download(
            {"provider": "bayflix", "file_id": "defer-non-sxe", "kind": "episode", "season": 1, "episode": 2},
            {"alpha3": "bul"},
            {},
        )
        self.assertNotIn("member", deferred)
        self.assertEqual(deferred["season"], 1)
        self.assertEqual(deferred["episode"], 2)
        repacked_bytes = base64.b64decode(deferred["archive_b64"])
        self.assertEqual(deferred["archive_sha256"], hashlib.sha256(repacked_bytes).hexdigest())
        with zipfile.ZipFile(io.BytesIO(repacked_bytes)) as bundle:
            self.assertEqual(bundle.namelist(), ["Show.Episode.01.srt", "Show.Episode.02.srt"])
            self.assertEqual(bundle.read("Show.Episode.01.srt"), ep1_body)
            self.assertEqual(bundle.read("Show.Episode.02.srt"), ep2_body)

        # Missing season or unmatched episode still drops excluded forced members before deferring.
        seasonless = provider.download(
            {"provider": "bayflix", "file_id": "defer-mixed", "kind": "episode", "episode": 2},
            {"alpha3": "bul"},
            {},
        )
        self.assertNotIn("member", seasonless)
        self.assertNotIn("season", seasonless)
        self.assertEqual(seasonless["episode"], 2)
        seasonless_bytes = base64.b64decode(seasonless["archive_b64"])
        self.assertEqual(seasonless["archive_sha256"], hashlib.sha256(seasonless_bytes).hexdigest())
        with zipfile.ZipFile(io.BytesIO(seasonless_bytes)) as bundle:
            self.assertEqual(bundle.namelist(), ["Show.S01E01.srt"])

        ep3 = provider.download(
            {"provider": "bayflix", "file_id": "defer-mixed", "kind": "episode", "season": 1, "episode": 3},
            {"alpha3": "bul"},
            {},
        )
        self.assertNotIn("member", ep3)
        self.assertEqual(ep3["season"], 1)
        self.assertEqual(ep3["episode"], 3)
        ep3_bytes = base64.b64decode(ep3["archive_b64"])
        self.assertEqual(ep3["archive_sha256"], hashlib.sha256(ep3_bytes).hexdigest())
        with zipfile.ZipFile(io.BytesIO(ep3_bytes)) as bundle:
            self.assertEqual(bundle.namelist(), ["Show.S01E01.srt"])

    def test_zip_repack_rejects_symlinks_unsafe_paths_and_size_bombs(self):
        symlink_buf = io.BytesIO()
        with zipfile.ZipFile(symlink_buf, "w") as zf:
            info = zipfile.ZipInfo("Show.Episode.01.srt")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"/etc/passwd")
            zf.writestr("Show.Episode.02.forced.srt", b"1\n00:00:01,000 --> 00:00:02,000\nForced\n")
        symlink_zip = symlink_buf.getvalue()

        unsafe_path_zip = _zip_bytes(
            {
                "../escape.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBad\n",
                "Show.Episode.02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            }
        )
        big_member_zip = _zip_bytes(
            {
                "Show.Episode.01.srt": b"1\n00:00:01,000 --> 00:00:02,000\n" + (b"A" * 64) + b"\n",
                "Show.Episode.02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced\n",
            }
        )
        provider, _ = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/download/symlink": symlink_zip,
                "https://bayflix.sb/api/subtitles/download/unsafe": unsafe_path_zip,
                "https://bayflix.sb/api/subtitles/download/big": big_member_zip,
            }
        )
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            provider.download(
                {"provider": "bayflix", "file_id": "symlink", "kind": "episode", "season": 1, "episode": 2},
                {"alpha3": "bul"},
                {},
            )
        with self.assertRaisesRegex(ValueError, "unsafe archive member path"):
            provider.download(
                {"provider": "bayflix", "file_id": "unsafe", "kind": "episode", "season": 1, "episode": 2},
                {"alpha3": "bul"},
                {},
            )
        with patch.object(self.mod, "MAX_ARCHIVE_MEMBER_BYTES", 32):
            with self.assertRaisesRegex(ValueError, "size limit"):
                provider.download(
                    {"provider": "bayflix", "file_id": "big", "kind": "episode", "season": 1, "episode": 2},
                    {"alpha3": "bul"},
                    {},
                )
        with patch.object(self.mod, "MAX_ARCHIVE_TOTAL_BYTES", 32):
            with self.assertRaisesRegex(ValueError, "size limit"):
                provider.download(
                    {"provider": "bayflix", "file_id": "big", "kind": "episode", "season": 1, "episode": 2},
                    {"alpha3": "bul"},
                    {},
                )

    def test_rar_and_7z_downloads_hand_archive_bytes_to_host(self):
        rar = b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32
        seven_z = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32
        url_rar = "https://bayflix.sb/api/subtitles/download/rar-id"
        url_7z = "https://bayflix.sb/api/subtitles/download/7z-id"
        provider, _ = self._provider_with_stub({url_rar: rar, url_7z: seven_z})

        movie_res = provider.download(
            {"provider": "bayflix", "file_id": "rar-id", "kind": "movie"},
            {"alpha3": "bul"},
            {},
        )
        self.assertTrue(movie_res["select_member"])
        self.assertNotIn("first_subtitle", movie_res)
        self.assertEqual(movie_res["archive_sha256"], hashlib.sha256(rar).hexdigest())

        ep_res = provider.download(
            {"provider": "bayflix", "file_id": "7z-id", "kind": "episode", "season": 2, "episode": 5},
            {"alpha3": "bul"},
            {},
        )
        self.assertTrue(ep_res["select_member"])
        self.assertEqual(ep_res["season"], 2)
        self.assertEqual(ep_res["episode"], 5)
        self.assertEqual(ep_res["archive_sha256"], hashlib.sha256(seven_z).hexdigest())

    def test_select_archive_member_filters_forced_and_multipart_in_rar_and_7z(self):
        provider = self.mod.BayflixProvider()
        lang = {"alpha3": "bul", "alpha2": "bg", "hi": False, "forced": False}

        # Movie RAR/7z with forced track listed before full subtitle pins the full track.
        self.assertEqual(
            provider.select_archive_member(
                {"provider": "bayflix", "kind": "movie"},
                lang,
                ["Movie.forced.srt", "Movie.srt"],
                {},
            ),
            {"member": "Movie.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                {"provider": "bayflix", "kind": "movie"},
                lang,
                ["Forced/Movie.srt", "Movie.forced.bg.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        # Movie RAR/7z multipart disc sets are rejected rather than pinning disc 1.
        self.assertEqual(
            provider.select_archive_member(
                {"provider": "bayflix", "kind": "movie"},
                lang,
                ["Movie.CD1.srt", "Movie.CD2.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                {"provider": "bayflix", "kind": "movie"},
                lang,
                ["Movie.DVDRip.CD1.srt", "Movie.DVDRip.CD2.srt", "Movie.1080p.BluRay.srt"],
                {},
            ),
            {"member": "Movie.1080p.BluRay.srt", "decision": "pin"},
        )
        # Non-forced Enforced/ directory and single-file sequel remain eligible.
        self.assertEqual(
            provider.select_archive_member(
                {"provider": "bayflix", "kind": "movie"},
                lang,
                ["Enforced/Movie.srt"],
                {},
            ),
            {"member": "Enforced/Movie.srt", "decision": "pin"},
        )

        # Episode RAR/7z excludes forced members, rejects wrong/forced-only episodes, and pins matches.
        ep_payload = {"provider": "bayflix", "kind": "episode", "season": 1, "episode": 2}
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E02.forced.bg.srt", "Show.S01E02.bg.srt"],
                {},
            ),
            {"member": "Show.S01E02.bg.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt", "Show.S01E02.forced.bg.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.Episode.01.srt", "Show.Episode.02.forced.bg.srt", "Show.Episode.02.srt"],
                {},
            ),
            {"member": "Show.Episode.02.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.Episode.01.srt", "Show.Episode.02.forced.bg.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.Episode.01.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.forced.srt", "Show.srt"],
                {},
            ),
            {"member": "Show.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["one.srt", "two.srt"],
                {},
            ),
            {"member": None, "decision": "defer"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["one.srt", "two.srt", "Forced/three.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        # Mixed naming (S01E01 + Episode.02) exhausts standalone episode matching before rejecting.
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt", "Show.Episode.02.srt"],
                {},
            ),
            {"member": "Show.Episode.02.srt", "decision": "pin"},
        )
        # Standalone episode matching still excludes explicitly conflicting seasons.
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt", "Season 2/Show.Episode.02.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt", "Show.S02.Episode.02.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                ep_payload,
                lang,
                ["Show.S01E01.srt", "Season 01/Show.Episode.02.srt"],
                {},
            ),
            {"member": "Season 01/Show.Episode.02.srt", "decision": "pin"},
        )

        # Directory entries whose name ends in a subtitle extension are never treated as subtitle files.
        self.assertFalse(self.mod._is_subtitle_member("Movie.srt/"))
        self.assertFalse(self.mod._is_subtitle_member("Movie.srt\\"))
        self.assertTrue(self.mod._is_subtitle_member("Movie.srt/Movie.srt"))
        dir_named_zip = _zip_bytes(
            {
                "Movie.srt/": b"",
                "Movie.srt/Movie.srt": b"1\n00:00:01,000 --> 00:00:02,000\nReal\n",
            }
        )
        dir_provider, _ = self._provider_with_stub(
            {"https://bayflix.sb/api/subtitles/download/dir-named": dir_named_zip}
        )
        dir_res = dir_provider.download(
            {"provider": "bayflix", "file_id": "dir-named", "kind": "movie"},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(dir_res["member"], "Movie.srt/Movie.srt")

    def test_direct_srt_download_normalizes_line_endings(self):
        raw = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nZdravei\r\n"
        url = "https://bayflix.sb/api/subtitles/download/direct-1"
        provider, _ = self._provider_with_stub({url: raw})
        result = provider.download(
            {"provider": "bayflix", "file_id": "direct-1", "kind": "movie"},
            {"alpha3": "bul"},
            {},
        )
        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:02,000\nZdravei\n")
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])

    def test_direct_ass_download_without_bom_and_json_array_rejection(self):
        plain_ass = (
            b"[Script Info]\r\nTitle: Example\r\nScriptType: v4.00+\r\n\r\n"
            b"[Events]\r\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Zdravei\r\n"
        )
        bom_v4_ass = b"\xef\xbb\xbf  [V4+ Styles]\r\nFormat: Name\r\n"
        v4_ass = b"  \n[v4 styles]\nFormat: Name\n"
        json_array = b'[{"error": "[Script Info]"}]'
        bom_json_array = b"\xef\xbb\xbf[1, 2, 3]"
        provider, _ = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/download/ass-nobom": plain_ass,
                "https://bayflix.sb/api/subtitles/download/ass-bom-v4plus": bom_v4_ass,
                "https://bayflix.sb/api/subtitles/download/ass-v4": v4_ass,
                "https://bayflix.sb/api/subtitles/download/json-arr": json_array,
                "https://bayflix.sb/api/subtitles/download/bom-json-arr": bom_json_array,
            }
        )

        for file_id in ("ass-nobom", "ass-bom-v4plus", "ass-v4"):
            with self.subTest(file_id=file_id):
                result = provider.download(
                    {"provider": "bayflix", "file_id": file_id, "kind": "movie"},
                    {"alpha3": "bul"},
                    {},
                )
                self.assertEqual(result["format"], "ass")
                self.assertFalse(result["empty"])
                self.assertNotIn(b"\r", base64.b64decode(result["content_b64"]))

        for file_id in ("json-arr", "bom-json-arr"):
            with self.subTest(rejected=file_id):
                with self.assertRaises(ValueError):
                    provider.download(
                        {"provider": "bayflix", "file_id": file_id, "kind": "movie"},
                        {"alpha3": "bul"},
                        {},
                    )

    def test_forced_member_detection_covers_stem_tokens_and_directories(self):
        for forced_name in (
            "Show.S01E01.forced.srt",
            "Show.S01E01.forced.bg.srt",
            "Show.S01E01.FORCED.BG.SRT",
            "Forced/Show.S01E01.srt",
            "Subs\\Forced_BG\\Show.S01E01.srt",
            "Subs/ForcedSubs/Show.S01E01.srt",
        ):
            with self.subTest(forced_name=forced_name):
                self.assertTrue(self.mod._is_forced_member(forced_name))

        for normal_name in (
            "Enforced/Show.S01E01.srt",
            "Show.S01E01.Enforced.srt",
            "Subs\\Reinforced_BG\\Show.S01E01.srt",
            "Show.S01E01.bg.srt",
        ):
            with self.subTest(normal_name=normal_name):
                self.assertFalse(self.mod._is_forced_member(normal_name))

        srt = b"1\n00:00:01,000 --> 00:00:02,000\nFull\n"
        forced_srt = b"1\n00:00:01,000 --> 00:00:02,000\nForced\n"
        stem_zip = _zip_bytes(
            {
                "Show.S01E01.forced.bg.srt": forced_srt,
                "Show.S01E01.bg.srt": srt,
            }
        )
        dir_zip = _zip_bytes(
            {
                "Forced/Show.S01E01.srt": forced_srt,
                "Subs\\Forced_BG\\Show.S01E01.srt": forced_srt,
                "Show.S01E01.srt": srt,
            }
        )
        only_dir_forced = _zip_bytes({"Subs\\Forced_BG\\Show.S01E01.srt": forced_srt})
        enforced_zip = _zip_bytes({"Enforced/Show.S01E01.srt": srt})
        provider, _ = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/download/stem-forced": stem_zip,
                "https://bayflix.sb/api/subtitles/download/dir-forced": dir_zip,
                "https://bayflix.sb/api/subtitles/download/only-dir-forced": only_dir_forced,
                "https://bayflix.sb/api/subtitles/download/enforced": enforced_zip,
            }
        )

        stem_res = provider.download(
            {"provider": "bayflix", "file_id": "stem-forced", "kind": "episode", "season": 1, "episode": 1},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(stem_res["member"], "Show.S01E01.bg.srt")

        dir_res = provider.download(
            {"provider": "bayflix", "file_id": "dir-forced", "kind": "episode", "season": 1, "episode": 1},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(dir_res["member"], "Show.S01E01.srt")

        with self.assertRaisesRegex(ValueError, "non-forced"):
            provider.download(
                {"provider": "bayflix", "file_id": "only-dir-forced", "kind": "episode", "season": 1, "episode": 1},
                {"alpha3": "bul"},
                {},
            )

        enforced_res = provider.download(
            {"provider": "bayflix", "file_id": "enforced", "kind": "episode", "season": 1, "episode": 1},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(enforced_res["member"], "Enforced/Show.S01E01.srt")

    def test_movie_zip_rejects_multipart_disc_sets_and_keeps_single_releases(self):
        srt = b"1\n00:00:01,000 --> 00:00:02,000\nLine\n"
        cd_pair = _zip_bytes({"Movie.CD1.srt": srt, "Movie.CD2.srt": srt})
        disc_pair = _zip_bytes({"Movie.Disc1.srt": srt, "Movie.Disc2.srt": srt})
        part_pair = _zip_bytes({"Movie.Part.1.srt": srt, "Movie.Part.2.srt": srt})
        dir_cd_pair = _zip_bytes({"CD1/Movie.srt": srt, "CD2/Movie.srt": srt})
        mixed_zip = _zip_bytes(
            {
                "Movie.DVDRip.CD1.srt": srt,
                "Movie.DVDRip.CD2.srt": srt,
                "Movie.1080p.BluRay.srt": srt,
            }
        )
        sequel_part_two = _zip_bytes(
            {
                "Dune.Part.2.2024.1080p.WEB-DL.srt": srt,
                "Dune.Part.2.2024.1080p.BluRay.srt": srt,
            }
        )
        provider, _ = self._provider_with_stub(
            {
                "https://bayflix.sb/api/subtitles/download/cd-pair": cd_pair,
                "https://bayflix.sb/api/subtitles/download/disc-pair": disc_pair,
                "https://bayflix.sb/api/subtitles/download/part-pair": part_pair,
                "https://bayflix.sb/api/subtitles/download/dir-cd-pair": dir_cd_pair,
                "https://bayflix.sb/api/subtitles/download/mixed": mixed_zip,
                "https://bayflix.sb/api/subtitles/download/part-two": sequel_part_two,
            }
        )

        for file_id in ("cd-pair", "disc-pair", "part-pair", "dir-cd-pair"):
            with self.subTest(rejected=file_id):
                with self.assertRaisesRegex(ValueError, "multipart"):
                    provider.download(
                        {"provider": "bayflix", "file_id": file_id, "kind": "movie"},
                        {"alpha3": "bul"},
                        {},
                    )

        mixed_res = provider.download(
            {"provider": "bayflix", "file_id": "mixed", "kind": "movie"},
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(mixed_res["member"], "Movie.1080p.BluRay.srt")

        sequel_res = provider.download(
            {
                "provider": "bayflix",
                "file_id": "part-two",
                "kind": "movie",
                "video": {"source": "Blu-ray"},
            },
            {"alpha3": "bul"},
            {},
        )
        self.assertEqual(sequel_res["member"], "Dune.Part.2.2024.1080p.BluRay.srt")

    def test_rejects_bad_payloads_and_invalid_responses(self):
        url = "https://bayflix.sb/api/subtitles/download/bad-1"
        forced_only_zip = _zip_bytes({"Dune.2021.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"})
        no_subs_zip = _zip_bytes({"readme.txt": b"hello"})
        provider, _ = self._provider_with_stub(
            {
                url: b"<html>522 error</html>",
                "https://bayflix.sb/api/subtitles/download/forced": forced_only_zip,
                "https://bayflix.sb/api/subtitles/download/nosubs": no_subs_zip,
                "https://bayflix.sb/api/subtitles/download/empty": b"",
            }
        )
        with self.assertRaises(ValueError):
            provider.download({"provider": "other", "file_id": "bad-1"}, {"alpha3": "bul"}, {})
        with self.assertRaises(ValueError):
            provider.download(
                {"provider": "bayflix", "download_url": "https://evil.example/x.zip"},
                {"alpha3": "bul"},
                {},
            )
        with self.assertRaises(ValueError):
            provider.download({"provider": "bayflix", "file_id": "bad-1"}, {"alpha3": "bul"}, {})
        with self.assertRaises(ValueError):
            provider.download({"provider": "bayflix", "file_id": "forced"}, {"alpha3": "bul"}, {})
        with self.assertRaises(ValueError):
            provider.download({"provider": "bayflix", "file_id": "nosubs"}, {"alpha3": "bul"}, {})
        with self.assertRaises(ValueError):
            provider.download({"provider": "bayflix", "file_id": "empty"}, {"alpha3": "bul"}, {})

    def test_rejects_oversized_response_and_too_many_zip_members(self):
        provider = self.mod.BayflixProvider()

        class BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, n=-1):
                return b"x" * (n if n > 0 else 10)

        class StubOpener:
            def open(self, request, timeout=None):
                del request, timeout
                return BigResp()

        provider._opener = StubOpener()
        with self.assertRaises(ValueError):
            provider._http_get("https://bayflix.sb/api/subtitles/search?title=Dune", max_bytes=16)

        many_files = {f"ep{i}.srt": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n" for i in range(5)}
        big_zip = _zip_bytes(many_files)
        url = "https://bayflix.sb/api/subtitles/download/many"
        stub_provider, _ = self._provider_with_stub({url: big_zip})
        with patch.object(self.mod, "MAX_ARCHIVE_MEMBERS", 3):
            with self.assertRaises(ValueError):
                stub_provider.download({"provider": "bayflix", "file_id": "many"}, {"alpha3": "bul"}, {})

    def test_adversarial_inputs_stay_linear(self):
        start = time.perf_counter()
        self.assertIsNone(self.mod._extract_fps("FPS: " + (" " * 40000) + "x"))
        self.assertIsNone(self.mod._episode_tuple("s" + ("0" * 40000) + "e" + ("1" * 40000)))
        self.assertLess(time.perf_counter() - start, 0.05)

    def test_redirect_handler_enforces_bayflix_https_allowlist(self):
        handler = self.mod._BayflixRedirectHandler()
        req = self.mod.urllib.request.Request("https://bayflix.sb/api/subtitles/download/123")
        for bad in (
            "https://evil.example/sub.zip",
            "http://bayflix.sb/api/subtitles/download/123",
            "file:///etc/passwd",
            "//evil.example/sub.zip",
            "https://bayflix.sb:8443/api/subtitles/download/123",
        ):
            with self.subTest(target=bad):
                with self.assertRaisesRegex(ValueError, "bayflix.sb"):
                    handler.redirect_request(req, None, 302, "Found", {}, bad)
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "/api/subtitles/download/456")
        self.assertEqual(redirected.full_url, "https://bayflix.sb/api/subtitles/download/456")

        provider = self.mod.BayflixProvider()
        with self.assertRaisesRegex(ValueError, "bayflix.sb"):
            provider._http_get("http://evil.example/x")


if __name__ == "__main__":
    unittest.main()
