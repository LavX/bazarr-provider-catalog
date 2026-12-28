import base64
import hashlib
import importlib.util
import io
import json
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "gestdown"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

SHOW_LOOKUP = (FIXTURE_DIR / "gestdown_show_breaking_bad.json").read_bytes()
SUBTITLES_ENGLISH = (
    FIXTURE_DIR / "gestdown_subtitles_breaking_bad_s01e01_english.json"
).read_bytes()
SUBTITLE_BODY = (
    FIXTURE_DIR / "gestdown_download_breaking_bad_s01e01_english.srt"
).read_bytes()


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "gestdown_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GestdownParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_show_lookup_returns_public_show_ids(self):
        shows = self.mod.parse_show_lookup(SHOW_LOOKUP)

        self.assertEqual(len(shows), 1)
        self.assertEqual(shows[0]["id"], "31ffb6ce-c000-4079-8912-b3f72057baed")
        self.assertEqual(shows[0]["name"], "Breaking Bad")
        self.assertEqual(shows[0]["tvdb_id"], 81189)

    def test_parse_show_lookup_handles_missing_show(self):
        self.assertEqual(self.mod.parse_show_lookup(b'{"shows": []}'), [])

    def test_parse_subtitles_filters_incomplete_and_keeps_metadata(self):
        payload = json.loads(SUBTITLES_ENGLISH)
        payload["matchingSubtitles"].append(
            {
                "subtitleId": "draft-id",
                "version": "draft",
                "completed": False,
                "hearingImpaired": False,
                "downloadUri": "/subtitles/download/draft-id",
                "qualities": [],
                "downloadCount": 0,
                "source": "Subvault",
            }
        )

        entries = self.mod.parse_subtitle_results(json.dumps(payload).encode("utf-8"))

        self.assertGreaterEqual(len(entries), 1)
        ids = {entry["subtitle_id"] for entry in entries}
        self.assertIn("69cf7d79-052c-4f12-a57d-995d77de43ad", ids)
        self.assertNotIn("draft-id", ids)
        first = entries[0]
        # `version` keeps the raw API value; `release_info` is the scene-style
        # name built from it plus the response's own episode object, which this
        # fixture carries as Breaking Bad S01E01. Before that formatting the bare
        # tag "0tv" gave guessit nothing to work with.
        self.assertEqual(first["version"], "0tv")
        self.assertEqual(first["release_info"], "Breaking.Bad.S01E01.0tv")
        self.assertEqual(first["download_count"], 418)
        self.assertFalse(first["hearing_impaired"])
        self.assertEqual(
            first["download_url"],
            "https://api.subvault.tv/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad",
        )

    def test_release_list_splits_comma_versions(self):
        payload = {
            "matchingSubtitles": [
                {
                    "subtitleId": "multi",
                    "version": "WEB-DL, HDTV, BluRay",
                    "completed": True,
                    "hearingImpaired": True,
                    "downloadUri": "/subtitles/download/multi",
                    "qualities": ["720p", "1080p"],
                    "downloadCount": 7,
                    "source": "Subvault",
                }
            ]
        }

        entries = self.mod.parse_subtitle_results(json.dumps(payload).encode("utf-8"))

        self.assertEqual(entries[0]["releases"], ["WEB-DL", "HDTV", "BluRay"])
        self.assertEqual(entries[0]["release_info"], "WEB-DL\nHDTV\nBluRay")
        self.assertTrue(entries[0]["hearing_impaired"])
        self.assertEqual(entries[0]["qualities"], ["720p", "1080p"])

    def test_parse_subtitles_defaults_missing_source_to_subvault(self):
        payload = {
            "matchingSubtitles": [
                {
                    "subtitleId": "3Df15bUM1njyzL2GHv0PaX",
                    "version": "0tv",
                    "completed": True,
                    "hearingImpaired": False,
                    "downloadUri": "/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
                    "qualities": [],
                    "downloadCount": 12,
                }
            ]
        }

        entries = self.mod.parse_subtitle_results(json.dumps(payload).encode("utf-8"))

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "Subvault")
        self.assertEqual(
            entries[0]["download_url"],
            "https://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
        )

    def test_parse_subtitles_drops_external_download_uris(self):
        payload = {
            "matchingSubtitles": [
                {
                    "subtitleId": "foreign",
                    "version": "0tv",
                    "completed": True,
                    "hearingImpaired": False,
                    "downloadUri": "https://evil.example/subtitles/download/foreign",
                },
                {
                    "subtitleId": "retired",
                    "version": "0tv",
                    "completed": True,
                    "hearingImpaired": False,
                    "downloadUri": "https://api.gestdown.info/subtitles/download/retired",
                },
                {
                    "subtitleId": "valid",
                    "version": "0tv",
                    "completed": True,
                    "hearingImpaired": False,
                    "downloadUri": "/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
                },
            ]
        }

        entries = self.mod.parse_subtitle_results(json.dumps(payload).encode("utf-8"))

        self.assertEqual([entry["subtitle_id"] for entry in entries], ["valid"])


class GestdownLanguageTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_manifest_preserves_provider_id_and_updates_subvault_branding(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))

        self.assertEqual(manifest["provider_id"], "gestdown")
        self.assertEqual(manifest["name"], "Subvault")
        self.assertEqual(manifest["entry_class"], "SubvaultProvider")
        self.assertIn("subvault.tv", manifest["description"].lower())
        self.assertIn("gestdown", manifest["description"].lower())
        self.assertIn("locked_retry_delay_ms", manifest["config_schema"]["properties"])
        self.assertIn("request_timeout_seconds", manifest["config_schema"]["properties"])
        self.assertIs(self.mod.GestdownProvider, self.mod.SubvaultProvider)
        self.assertIs(self.mod.gestdown_language_name, self.mod.subvault_language_name)

    def test_manifest_declares_built_in_region_and_script_variants(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))

        self.assertIn("pt-BR", manifest["languages"])
        self.assertIn("sr-Latn", manifest["languages"])
        self.assertIn("sr-Cyrl", manifest["languages"])

    def test_maps_common_worker_language_payloads(self):
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "eng", "alpha2": "en"}),
            "English",
        )
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "fra", "alpha2": "fr"}),
            "French",
        )
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "cat", "alpha2": "ca"}),
            "Català",
        )
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "eus", "alpha2": "eu"}),
            "Euskera",
        )
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "glg", "alpha2": "gl"}),
            "Galego",
        )
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "zho", "alpha2": "zh"}),
            "Chinese (Simplified)",
        )

    def test_maps_brazilian_portuguese_to_addic7ed_label(self):
        self.assertEqual(
            self.mod.subvault_language_name(
                {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"}
            ),
            "Portuguese (Brazilian)",
        )

    def test_plain_portuguese_keeps_base_label(self):
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "por", "alpha2": "pt"}),
            "Portuguese",
        )

    def test_maps_serbian_script_variants_to_addic7ed_labels(self):
        self.assertEqual(
            self.mod.subvault_language_name(
                {"alpha3": "srp", "alpha2": "sr", "script": "Latn"}
            ),
            "Serbian (Latin)",
        )
        self.assertEqual(
            self.mod.subvault_language_name(
                {"alpha3": "srp", "alpha2": "sr", "script": "Cyrl"}
            ),
            "Serbian (Cyrillic)",
        )

    def test_plain_serbian_keeps_base_label(self):
        self.assertEqual(
            self.mod.subvault_language_name({"alpha3": "srp", "alpha2": "sr"}),
            "Serbian",
        )

    def test_unsupported_language_returns_none(self):
        self.assertIsNone(self.mod.subvault_language_name({"alpha3": "zzz"}))


class SubvaultProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_uses_tvdb_show_then_episode_language_endpoint(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_json(url, timeout=30):
            calls.append((url, timeout))
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return SHOW_LOOKUP
            if url == (
                "https://api.subvault.tv/subtitles/get/"
                "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/English"
            ):
                return SUBTITLES_ENGLISH
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_tvdb_id": 81189,
                "season": 1,
                "episode": 1,
                "title": "Pilot",
                "release_group": "0TV",
            },
            [{"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False}],
            {"locked_retry_delay_ms": 0},
        )

        self.assertEqual(calls[0][0], "https://api.subvault.tv/shows/external/tvdb/81189")
        self.assertEqual(calls[1][0], (
            "https://api.subvault.tv/subtitles/get/"
            "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/English"
        ))
        self.assertGreaterEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider"], "gestdown")
        self.assertEqual(first["id"], "gestdown-69cf7d79-052c-4f12-a57d-995d77de43ad-eng")
        self.assertEqual(first["language"]["alpha3"], "eng")
        self.assertIn("title", first["matches"])
        self.assertIn("series", first["matches"])
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])
        self.assertNotIn("tvdb_id", first["matches"])
        self.assertIn("release_group", first["matches"])
        self.assertFalse(first["hash_verifiable"])
        self.assertTrue(first["hearing_impaired_verifiable"])
        self.assertEqual(first["display"]["source"], "Addic7ed")
        self.assertEqual(first["display"]["downloads"], 418)
        self.assertEqual(
            first["provider_payload"]["download_url"],
            "https://api.subvault.tv/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad",
        )

    def test_search_and_download_support_subvault_base62_identifiers(self):
        provider = self.mod.SubvaultProvider()
        show_body = json.dumps(
            {
                "shows": [
                    {
                        "id": "1WLU6zJky4nlJQa5oojv5R",
                        "name": "Breaking Bad",
                        "nbSeasons": 5,
                        "seasons": [1, 2, 3, 4, 5],
                        "tvDbId": 81189,
                        "tmdbId": 1396,
                        "slug": "breaking-bad",
                    }
                ]
            }
        ).encode("utf-8")
        subtitles_body = json.dumps(
            {
                "matchingSubtitles": [
                    {
                        "subtitleId": "3Df15bUM1njyzL2GHv0PaX",
                        "version": "0tv",
                        "completed": True,
                        "hearingImpaired": False,
                        "corrected": True,
                        "hd": False,
                        "downloadUri": "/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
                        "language": "English",
                        "discovered": "2022-05-17T02:28:20.084012Z",
                        "downloadCount": 442,
                        "source": "Addic7ed",
                        "qualities": [],
                    }
                ],
                "episode": {
                    "season": 1,
                    "number": 1,
                    "title": "Pilot",
                    "show": "Breaking Bad",
                },
            }
        ).encode("utf-8")
        calls = []

        def get_bytes(url, timeout=30):
            calls.append(url)
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return show_body
            if url == "https://api.subvault.tv/subtitles/get/1WLU6zJky4nlJQa5oojv5R/1/1/English":
                return subtitles_body
            if url == "https://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX":
                return SUBTITLE_BODY
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = get_bytes
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_tvdb_id": 81189,
                "season": 1,
                "episode": 1,
                "title": "Pilot",
                "release_group": "0TV",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"locked_retry_delay_ms": 0},
        )

        self.assertEqual(len(results), 1)
        candidate = results[0]
        self.assertEqual(candidate["provider"], "gestdown")
        self.assertEqual(candidate["id"], "gestdown-3Df15bUM1njyzL2GHv0PaX-eng")
        self.assertEqual(candidate["release_info"], "Breaking.Bad.S01E01.0tv")
        self.assertEqual(
            candidate["provider_payload"]["download_url"],
            "https://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
        )

        downloaded = provider.download(
            candidate["provider_payload"],
            candidate["language"],
            {"locked_retry_delay_ms": 0},
        )
        self.assertEqual(
            base64.b64decode(downloaded["content_b64"].encode("ascii"), validate=True),
            SUBTITLE_BODY,
        )
        self.assertEqual(
            calls,
            [
                "https://api.subvault.tv/shows/external/tvdb/81189",
                "https://api.subvault.tv/subtitles/get/1WLU6zJky4nlJQa5oojv5R/1/1/English",
                "https://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
            ],
        )

    def test_subtitles_url_percent_encodes_show_id_and_language(self):
        self.assertEqual(
            self.mod.subtitles_url("../evil/id", 1, 2, "Portuguese (Brazilian)"),
            "https://api.subvault.tv/subtitles/get/..%2Fevil%2Fid/1/2/Portuguese%20%28Brazilian%29",
        )

    def test_year_match_requires_the_returned_show_tvdb_id_to_match(self):
        def first_result(returned_tvdb_id):
            show_lookup = json.loads(SHOW_LOOKUP)
            if returned_tvdb_id is None:
                show_lookup["shows"][0].pop("tvDbId", None)
            else:
                show_lookup["shows"][0]["tvDbId"] = returned_tvdb_id
            show_body = json.dumps(show_lookup).encode("utf-8")
            provider = self.mod.SubvaultProvider()

            def get_json(url, timeout=30):
                del timeout
                if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                    return show_body
                if url.startswith("https://api.subvault.tv/subtitles/get/"):
                    return SUBTITLES_ENGLISH
                raise AssertionError(f"unexpected URL: {url}")

            provider._http_get = get_json
            results = provider.search(
                {
                    "kind": "episode",
                    "series": "Breaking Bad",
                    "series_tvdb_id": 81189,
                    "year": 2008,
                    "season": 1,
                    "episode": 1,
                    "title": "Pilot",
                    "release_group": "0TV",
                },
                [{"alpha3": "eng", "alpha2": "en"}],
                {"locked_retry_delay_ms": 0},
            )
            self.assertTrue(results)
            return results[0]

        exact = first_result(81189)
        wrong = first_result(81190)
        missing = first_result(None)

        self.assertIn("year", exact["matches"])
        self.assertNotIn("year", wrong["matches"])
        self.assertNotIn("year", missing["matches"])
        self.assertEqual(exact["score"], wrong["score"] + 10)
        self.assertEqual(exact["score"], missing["score"] + 10)

    def test_search_skips_movies_and_missing_tvdb_id(self):
        provider = self.mod.SubvaultProvider()

        def unexpected_get(url, timeout=30):
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = unexpected_get

        self.assertEqual(
            provider.search({"kind": "movie", "title": "Breaking Bad"}, [{"alpha3": "eng"}], {}),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1},
                [{"alpha3": "eng"}],
                {},
            ),
            [],
        )

    def test_search_allows_season_zero_specials(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_json(url, timeout=30):
            calls.append(url)
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return SHOW_LOOKUP
            if url == (
                "https://api.subvault.tv/subtitles/get/"
                "31ffb6ce-c000-4079-8912-b3f72057baed/0/1/English"
            ):
                return SUBTITLES_ENGLISH
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_tvdb_id": 81189,
                "season": 0,
                "episode": 1,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"locked_retry_delay_ms": 0},
        )

        self.assertIn(
            "https://api.subvault.tv/subtitles/get/"
            "31ffb6ce-c000-4079-8912-b3f72057baed/0/1/English",
            calls,
        )
        self.assertGreaterEqual(len(results), 1)

    def test_search_uses_variant_labels_and_preserves_country_and_script(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_json(url, timeout=30):
            calls.append(url)
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return SHOW_LOOKUP
            if url.startswith(
                "https://api.subvault.tv/subtitles/get/"
                "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/"
            ):
                return SUBTITLES_ENGLISH
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_tvdb_id": 81189,
                "season": 1,
                "episode": 1,
            },
            [
                {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"},
                {"alpha3": "srp", "alpha2": "sr", "script": "Cyrl"},
            ],
            {"locked_retry_delay_ms": 0},
        )

        base = (
            "https://api.subvault.tv/subtitles/get/"
            "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/"
        )
        self.assertIn(base + "Portuguese%20%28Brazilian%29", calls)
        self.assertIn(base + "Serbian%20%28Cyrillic%29", calls)

        by_id = {result["id"]: result for result in results}
        pt_br = by_id[
            "gestdown-69cf7d79-052c-4f12-a57d-995d77de43ad-por-BR"
        ]
        self.assertEqual(pt_br["language"]["alpha3"], "por")
        self.assertEqual(pt_br["language"]["country_alpha2"], "BR")

        sr_cyrl = by_id[
            "gestdown-69cf7d79-052c-4f12-a57d-995d77de43ad-srp-Cyrl"
        ]
        self.assertEqual(sr_cyrl["language"]["alpha3"], "srp")
        self.assertEqual(sr_cyrl["language"]["script"], "Cyrl")
        self.assertIsNone(sr_cyrl["language"].get("country_alpha2"))

    def test_search_returns_no_results_after_repeated_423s(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_json(url, timeout=30):
            calls.append(url)
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return SHOW_LOOKUP
            raise urllib.error.HTTPError(url, 423, "Locked", hdrs=None, fp=io.BytesIO())

        provider._http_get = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_tvdb_id": 81189,
                "season": 1,
                "episode": 1,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"locked_retry_delay_ms": 0},
        )

        self.assertEqual(results, [])
        self.assertEqual(calls.count(
            "https://api.subvault.tv/subtitles/get/"
            "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/English"
        ), 3)


class SubvaultProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_fetches_payload_url_and_returns_srt_bytes(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_bytes(url, timeout=30):
            calls.append((url, timeout))
            self.assertEqual(
                url,
                "https://api.subvault.tv/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad",
            )
            return SUBTITLE_BODY

        provider._http_get = get_bytes
        result = provider.download(
            {
                "provider": "gestdown",
                "schema": 1,
                "subtitle_id": "69cf7d79-052c-4f12-a57d-995d77de43ad",
                "download_url": "https://api.subvault.tv/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {},
        )

        data = base64.b64decode(result["content_b64"].encode("ascii"), validate=True)
        self.assertEqual(calls[0][0], "https://api.subvault.tv/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad")
        self.assertEqual(data, SUBTITLE_BODY)
        self.assertEqual(result["content_sha256"], hashlib.sha256(SUBTITLE_BODY).hexdigest())
        self.assertEqual(result["content_type"], "application/x-subrip")
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])

    def test_download_requires_download_url(self):
        provider = self.mod.SubvaultProvider()

        with self.assertRaisesRegex(ValueError, "download_url"):
            provider.download({"subtitle_id": "missing-url"}, {"alpha3": "eng"}, {})

    def test_download_rejects_retired_and_foreign_urls(self):
        provider = self.mod.SubvaultProvider()

        def unexpected_get(url, timeout=30):
            raise AssertionError(f"unexpected network call for {url}")

        provider._http_get = unexpected_get
        for bad_url in (
            "https://api.gestdown.info/subtitles/download/69cf7d79-052c-4f12-a57d-995d77de43ad",
            "http://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
            "https://api.subvault.tv:8443/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
            "https://user@api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
            "https://api.subvault.tv/subtitles/download/3Df15bUM1njyzL2GHv0PaX#frag",
            "http://127.0.0.1/secret",
            "https://evil.example/subtitles/download/3Df15bUM1njyzL2GHv0PaX",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaisesRegex(ValueError, "outside the provider endpoints"):
                    provider.download(
                        {"subtitle_id": "3Df15bUM1njyzL2GHv0PaX", "download_url": bad_url},
                        {"alpha3": "eng"},
                        {},
                    )

    def test_http_get_enforces_response_size_limit(self):
        provider = self.mod.SubvaultProvider()
        reads = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size):
                reads.append(size)
                return b"x" * size

        class Opener:
            def open(self, request, timeout=None):
                del request, timeout
                return Response()

        with patch.object(self.mod.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaisesRegex(ValueError, "size limit"):
                provider._http_get(
                    "https://api.subvault.tv/shows/external/tvdb/81189",
                    max_bytes=64,
                )

        self.assertEqual(reads, [65])

    def test_redirect_handler_blocks_cross_origin_and_allows_same_origin(self):
        handler = self.mod._SameOriginRedirectHandler()
        request = urllib.request.Request("https://api.subvault.tv/subtitles/download/abc")

        for blocked in (
            "https://api.gestdown.info/subtitles/download/abc",
            "http://api.subvault.tv/subtitles/download/abc",
            "http://127.0.0.1/private",
            "https://evil.example/subtitles/download/abc",
            "https://api.subvault.tv:8443/subtitles/download/abc",
        ):
            with self.subTest(blocked=blocked):
                self.assertIsNone(
                    handler.redirect_request(request, None, 302, "Found", {}, blocked)
                )

        allowed = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://api.subvault.tv/subtitles/download/xyz",
        )
        self.assertIsNotNone(allowed)
        self.assertEqual(
            allowed.full_url, "https://api.subvault.tv/subtitles/download/xyz"
        )


class GestdownReleaseFormattingTests(unittest.TestCase):
    """The API returns bare Addic7ed version tags with no series or episode
    marker, which starves guessit and costs score accuracy: the Provider Hub
    host re-parses release_info when computing matches for hub candidates.

    `releases` deliberately keeps the RAW tags. Provider-side release-group
    matching searches that list, and injecting the series name into it would let
    a group name that occurs in the show's title score a false match."""

    def setUp(self):
        self.mod = _load_provider_module()

    def _parse(self, version, payload_extra=None, **kwargs):
        payload = {
            "matchingSubtitles": [
                {
                    "subtitleId": "s1",
                    "version": version,
                    "completed": True,
                    "hearingImpaired": False,
                    "downloadUri": "/subtitles/download/s1",
                    "qualities": [],
                    "downloadCount": 0,
                    "source": "Subvault",
                }
            ]
        }
        payload.update(payload_extra or {})
        entries = self.mod.parse_subtitle_results(
            json.dumps(payload).encode(), **kwargs
        )
        return entries[0]

    def _info(self, version, **kwargs):
        return self._parse(version, **kwargs)["release_info"]

    def test_bare_tag_gains_series_and_episode(self):
        self.assertEqual(
            self._info("LOL", series="Breaking Bad", season=1, episode=4),
            "Breaking.Bad.S01E04.LOL",
        )

    def test_a_season_pack_tag_is_left_alone(self):
        """A pack covers the requested episode without naming it.

        Prefixing "Show.S01E02." onto "S01.COMPLETE.1080p" produces a name with
        two conflicting season markers, which is worse for guessit than the
        proper pack name it already had.
        """
        self.assertEqual(
            self._info("S01.COMPLETE.1080p", series="Breaking Bad", season=1, episode=2),
            "S01.COMPLETE.1080p",
        )

    def test_a_complete_season_pack_in_words_is_left_alone(self):
        self.assertEqual(
            self._info("Season 1 COMPLETE BluRay", series="Breaking Bad", season=1,
                       episode=2),
            "Season 1 COMPLETE BluRay",
        )

    def test_a_zero_padded_pack_is_left_alone(self):
        """Subvault returns both spellings; only the unpadded one was recognised."""
        self.assertEqual(
            self._info("Season 01 COMPLETE", series="Breaking Bad", season=1, episode=2),
            "Season 01 COMPLETE",
        )

    def test_a_complete_season_pack_named_the_other_way_round_is_left_alone(self):
        self.assertEqual(
            self._info("COMPLETE.SEASON.01.1080p", series="Breaking Bad", season=1,
                       episode=2),
            "COMPLETE.SEASON.01.1080p",
        )

    def test_naming_the_season_is_not_on_its_own_a_pack(self):
        """`season` cannot be its own whole-season qualifier.

        An ordinary episode tag that happens to say which season it belongs to
        still needs the episode marker, or the formatter is defeated by the most
        common tag shape there is.
        """
        self.assertEqual(
            self._info("Season 1 WEB-DL", series="Breaking Bad", season=1, episode=2),
            "Breaking.Bad.S01E02.Season.1.WEB-DL",
        )

    def test_full_describing_the_resolution_is_not_a_pack(self):
        """`Full HD` is a resolution. Only `full season` says whole season."""
        self.assertEqual(
            self._info("S01.Full.HD.WEB-DL", series="Breaking Bad", season=1, episode=2),
            "Breaking.Bad.S01E02.S01.Full.HD.WEB-DL",
        )

    def test_a_multi_season_pack_covering_this_season_is_left_alone(self):
        """S01-S03 covers a season 2 episode as surely as S02 would."""
        self.assertEqual(
            self._info("S01-S03.COMPLETE", series="Breaking Bad", season=2, episode=2),
            "S01-S03.COMPLETE",
        )

    def test_a_plural_word_form_range_is_left_alone(self):
        self.assertEqual(
            self._info("Seasons 1-3 COMPLETE", series="Breaking Bad", season=2,
                       episode=2),
            "Seasons 1-3 COMPLETE",
        )

    def test_a_range_that_excludes_this_season_is_still_formatted(self):
        self.assertEqual(
            self._info("S03-S05.COMPLETE", series="Breaking Bad", season=1, episode=2),
            "Breaking.Bad.S01E02.S03-S05.COMPLETE",
        )

    def test_a_repeated_word_form_range_is_left_alone(self):
        self.assertEqual(
            self._info("Season 1-Season 3 COMPLETE", series="Breaking Bad", season=2,
                       episode=2),
            "Season 1-Season 3 COMPLETE",
        )

    def test_a_complete_series_pack_needs_no_season_number(self):
        """A series-wide pack covers every season, so it covers this one."""
        self.assertEqual(
            self._info("Complete Series BluRay", series="Breaking Bad", season=2,
                       episode=2),
            "Complete Series BluRay",
        )

    def test_a_series_pack_in_the_other_word_order_is_left_alone(self):
        self.assertEqual(
            self._info("Series.COMPLETE.1080p", series="Breaking Bad", season=2,
                       episode=2),
            "Series.COMPLETE.1080p",
        )

    def test_a_bare_complete_with_no_season_or_series_is_still_formatted(self):
        """`COMPLETE` alone says nothing about scope. Do not guess."""
        self.assertEqual(
            self._info("COMPLETE.1080p", series="Breaking Bad", season=2, episode=2),
            "Breaking.Bad.S02E02.COMPLETE.1080p",
        )

    def test_the_word_series_alone_is_not_a_pack(self):
        self.assertEqual(
            self._info("Series.Finale.1080p", series="Breaking Bad", season=2, episode=2),
            "Breaking.Bad.S02E02.Series.Finale.1080p",
        )

    def test_a_show_pack_is_left_alone(self):
        self.assertEqual(
            self._info("Show.Pack.720p", series="Breaking Bad", season=2, episode=2),
            "Show.Pack.720p",
        )

    def test_a_higher_season_is_not_matched_by_its_leading_digit(self):
        """S10 must not read as season 1 through the zero-padding allowance."""
        self.assertEqual(
            self._info("S10.COMPLETE", series="Breaking Bad", season=1, episode=2),
            "Breaking.Bad.S01E02.S10.COMPLETE",
        )

    def test_a_complete_tv_series_pack_is_left_alone(self):
        """`TV` sits between the two words that matter."""
        for tag in ("Complete TV Series BluRay", "Complete.TV.Show",
                    "The.Complete.Series.1080p", "TV.Series.COMPLETE"):
            with self.subTest(tag=tag):
                self.assertEqual(
                    self._info(tag, series="Breaking Bad", season=2, episode=2), tag)

    def test_a_pack_for_another_season_is_still_formatted(self):
        """Season 3 says nothing about the season 1 episode being requested."""
        self.assertEqual(
            self._info("S03.COMPLETE.1080p", series="Breaking Bad", season=1, episode=2),
            "Breaking.Bad.S01E02.S03.COMPLETE.1080p",
        )

    def test_each_comma_separated_tag_formatted_independently(self):
        self.assertEqual(
            self._info("LOL, DVDRip ORPHEUS", series="Breaking Bad", season=1, episode=4),
            "Breaking.Bad.S01E04.LOL" + chr(10) + "Breaking.Bad.S01E04.DVDRip.ORPHEUS",
        )

    def test_raw_tags_are_preserved_for_release_group_matching(self):
        entry = self._parse("NTb", series="LOL: Last One Laughing", season=1, episode=4)
        self.assertEqual(entry["releases"], ["NTb"])
        self.assertEqual(entry["release_info"], "LOL:.Last.One.Laughing.S01E04.NTb")

    def test_series_title_does_not_leak_into_release_group_matching(self):
        """A group name occurring in the show's title must not score a match."""
        entry = self._parse("NTb", series="LOL: Last One Laughing", season=1, episode=4)
        video = {"kind": "episode", "release_group": "LOL"}
        self.assertNotIn("release_group", self.mod.derive_matches(video, entry))

    def test_version_already_carrying_episode_marker_is_untouched(self):
        self.assertEqual(
            self._info("Breaking.Bad.S01E04.WEB", series="Breaking Bad", season=1, episode=4),
            "Breaking.Bad.S01E04.WEB",
        )

    def test_version_in_nxm_notation_is_untouched(self):
        self.assertEqual(
            self._info("1x04 HDTV", series="Breaking Bad", season=1, episode=4),
            "1x04 HDTV",
        )

    def test_resolution_is_not_mistaken_for_an_episode_marker(self):
        """A resolution like 1280x720 contains 0x and must not read as season 0."""
        self.assertEqual(
            self._info("1280x720 WEB", series="Specials", season=0, episode=5),
            "Specials.S00E05.1280x720.WEB",
        )

    def test_codec_string_is_not_mistaken_for_an_episode_marker(self):
        """A codec string like MAX1x264 contains 1x and must not read as season 1."""
        self.assertEqual(
            self._info("MAX1x264", series="Breaking Bad", season=1, episode=4),
            "Breaking.Bad.S01E04.MAX1x264",
        )

    def test_group_name_is_not_mistaken_for_a_season_marker(self):
        """A group name like 2HDS014U contains s01 and must not read as season 1."""
        self.assertEqual(
            self._info("HDTV.x264-2HDS014U", series="Breaking Bad", season=1, episode=4),
            "Breaking.Bad.S01E04.HDTV.x264-2HDS014U",
        )

    def test_version_already_carrying_series_name_is_untouched(self):
        self.assertEqual(
            self._info("Breaking Bad WEB", series="Breaking Bad", season=1, episode=4),
            "Breaking Bad WEB",
        )

    def test_single_letter_series_is_not_matched_inside_a_word(self):
        """A show named V must not consider DVDRip to carry its title."""
        self.assertEqual(
            self._info("DVDRip ORPHEUS", series="V", season=1, episode=4),
            "V.S01E04.DVDRip.ORPHEUS",
        )

    def test_falls_back_to_episode_marker_without_series_name(self):
        self.assertEqual(self._info("LOL", series=None, season=1, episode=4), "S01E04.LOL")

    def test_api_episode_object_wins_over_passed_values(self):
        self.assertEqual(
            self._info(
                "LOL",
                series="Wrong Show",
                season=9,
                episode=9,
                payload_extra={"episode": {"show": "Breaking Bad", "season": 1, "number": 4}},
            ),
            "Breaking.Bad.S01E04.LOL",
        )

    def test_unformatted_when_no_episode_context_available(self):
        self.assertEqual(self._info("LOL"), "LOL")

    def test_string_season_and_episode_are_coerced(self):
        self.assertEqual(
            self._info("LOL", series="Breaking Bad", season="1", episode="4"),
            "Breaking.Bad.S01E04.LOL",
        )

    def test_non_numeric_season_leaves_the_tag_unformatted(self):
        """A malformed value must degrade one entry, not abort the listing."""
        self.assertEqual(
            self._info("LOL", series="Breaking Bad", season="TBA", episode=4), "LOL"
        )

    def test_http_get_sends_provider_hub_user_agent(self):
        self.assertEqual(self.mod.USER_AGENT, "BazarrProviderHub/1.0")
        provider = self.mod.SubvaultProvider()
        seen = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _limit=-1):
                return b"{}"

        class _FakeOpener:
            def open(self, request, timeout=None):
                del timeout
                seen.append(request.get_header("User-agent"))
                return _FakeResp()

        with patch.object(self.mod.urllib.request, "build_opener", return_value=_FakeOpener()):
            provider._http_get("https://api.subvault.tv/shows/external/tvdb/81189")

        self.assertEqual(seen, ["BazarrProviderHub/1.0"])

    def test_search_skips_forced_requests_and_always_emits_forced_false(self):
        provider = self.mod.SubvaultProvider()
        calls = []

        def get_json(url, timeout=30):
            calls.append(url)
            if url == "https://api.subvault.tv/shows/external/tvdb/81189":
                return SHOW_LOOKUP
            if url == (
                "https://api.subvault.tv/subtitles/get/"
                "31ffb6ce-c000-4079-8912-b3f72057baed/1/1/English"
            ):
                return SUBTITLES_ENGLISH
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = get_json
        video = {
            "kind": "episode",
            "series": "Breaking Bad",
            "series_tvdb_id": 81189,
            "season": 1,
            "episode": 1,
        }
        self.assertEqual(
            provider.search(video, [{"alpha3": "eng", "forced": True}], {"locked_retry_delay_ms": 0}),
            [],
        )
        self.assertEqual(calls, [])

        results = provider.search(
            video,
            [{"alpha3": "eng", "forced": True}, {"alpha3": "eng", "forced": False}],
            {"locked_retry_delay_ms": 0},
        )
        self.assertTrue(results)
        self.assertTrue(all(item["language"]["forced"] is False for item in results))

    def test_search_closes_404_http_errors(self):
        provider = self.mod.SubvaultProvider()
        show_404 = urllib.error.HTTPError(
            "https://api.subvault.tv/shows/external/tvdb/81189",
            404,
            "Not Found",
            hdrs=None,
            fp=io.BytesIO(b""),
        )
        provider._http_get = lambda url, timeout=30: (_ for _ in ()).throw(show_404)
        video = {
            "kind": "episode",
            "series": "Breaking Bad",
            "series_tvdb_id": 81189,
            "season": 1,
            "episode": 1,
        }
        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {"locked_retry_delay_ms": 0}), [])
        self.assertTrue(show_404.fp.closed)

        sub_404 = urllib.error.HTTPError(
            "https://api.subvault.tv/subtitles/get/31ffb6ce-c000-4079-8912-b3f72057baed/1/1/English",
            404,
            "Not Found",
            hdrs=None,
            fp=io.BytesIO(b""),
        )

        def show_then_404(url, timeout=30):
            del timeout
            if url.endswith("/81189"):
                return SHOW_LOOKUP
            raise sub_404

        provider._http_get = show_then_404
        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {"locked_retry_delay_ms": 0}), [])
        self.assertTrue(sub_404.fp.closed)

    def test_season_range_regex_stays_linear_on_adversarial_input(self):
        import time

        for adversarial in ("s1" + ("-" * 50000) + "x", "season 1" + (" " * 50000) + "x"):
            start = time.perf_counter()
            self.assertIsNone(self.mod._SEASON_RANGE.search(adversarial))
            self.assertFalse(self.mod._names_season(adversarial, 2))
            self.assertLess(time.perf_counter() - start, 0.1)


class SubvaultEpisodeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _search_with_episode(self, episode_obj, version="NF, WEB-DL", video_overrides=None):
        show_id = "032V1sqscMHvOecw7NGcQf"
        show_body = json.dumps(
            {
                "shows": [
                    {
                        "id": show_id,
                        "name": "Black Clover",
                        "nbSeasons": 4,
                        "seasons": [1, 2, 3, 4],
                        "tvDbId": 331753,
                        "tmdbId": 73223,
                        "slug": "black-clover",
                    }
                ]
            }
        ).encode("utf-8")
        sub_payload = {
            "matchingSubtitles": [
                {
                    "subtitleId": "sp_entry_1",
                    "version": version,
                    "completed": True,
                    "hearingImpaired": False,
                    "corrected": False,
                    "hd": False,
                    "downloadUri": "/subtitles/download/sp_entry_1",
                    "language": "English",
                    "downloadCount": 477,
                    "source": "SuperSubtitles",
                    "qualities": ["1080p"],
                }
            ]
        }
        if episode_obj is not None:
            sub_payload["episode"] = episode_obj
        sub_body = json.dumps(sub_payload).encode("utf-8")

        provider = self.mod.SubvaultProvider()

        def fake_get(url, timeout=30):
            del timeout
            if url == "https://api.subvault.tv/shows/external/tvdb/331753":
                return show_body
            if url == f"https://api.subvault.tv/subtitles/get/{show_id}/2/11/English":
                return sub_body
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = fake_get
        video = {
            "kind": "episode",
            "series": "Black Clover",
            "season": 2,
            "episode": 11,
            "title": "Partner",
            "year": 2017,
            "tvdb_id": 12006285,
            "series_tvdb_id": 331753,
            "resolution": "1080p",
            "release_group": "GROUP",
        }
        if video_overrides:
            video.update(video_overrides)
        return provider.search(video, [{"alpha3": "eng", "alpha2": "en"}], {"locked_retry_delay_ms": 0})

    def test_placeholder_or_missing_episode_titles_are_unresolved_without_identity_matches(self):
        full_release = "Black.Clover.S02E11.1080p.WEB-DL.AAC2.0.H.264-GROUP"
        for bad_title in ("", "N/A", "n/a", "NA", "unknown", "TBD", "tba", "-", None):
            with self.subTest(title=bad_title):
                results = self._search_with_episode(
                    {"season": 2, "number": 11, "title": bad_title, "show": "Black Clover"},
                    version=full_release,
                )
                self.assertEqual(len(results), 1)
                cand = results[0]
                matches = set(cand["matches"])
                self.assertIn("series", matches)
                self.assertEqual(matches & self.mod._IDENTITY_FIELDS, set())
                self.assertEqual(cand["release_info"], "")
                self.assertEqual(cand["display"]["release"], full_release)
                self.assertLess(cand["score"], 90)

        missing_ep = self._search_with_episode(None, version=full_release)
        self.assertEqual(set(missing_ep[0]["matches"]) & self.mod._IDENTITY_FIELDS, set())
        self.assertEqual(missing_ep[0]["release_info"], "")

    def test_conflicting_title_or_slot_returns_empty_matches_and_zero_score(self):
        full_release = "Black.Clover.S02E11.1080p.WEB-DL.AAC2.0.H.264-GROUP"
        cases = [
            ({"season": 2, "number": 11, "title": "Bettering One Another", "show": "Black Clover"}, {}),
            ({"season": 2, "number": 12, "title": "Partner", "show": "Black Clover"}, {}),
            ({"season": 3, "number": 11, "title": "Partner", "show": "Black Clover"}, {}),
            ({"season": 2, "number": 11, "title": "Partner", "show": "Black Clover"}, {"title": ""}),
        ]
        for ep_obj, overrides in cases:
            with self.subTest(ep=ep_obj, overrides=overrides):
                results = self._search_with_episode(ep_obj, version=full_release, video_overrides=overrides)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["matches"], [])
                self.assertEqual(results[0]["score"], 0)
                self.assertEqual(results[0]["release_info"], "")

    def test_confirmed_title_awards_episode_identity_never_tvdb_id(self):
        results = self._search_with_episode(
            {"season": 2, "number": 11, "title": "Partner", "show": "Black Clover"},
            version="NF, WEB-DL",
        )
        self.assertEqual(len(results), 1)
        cand = results[0]
        matches = set(cand["matches"])
        self.assertTrue({"title", "series", "season", "episode"} <= matches)
        self.assertNotIn("tvdb_id", matches)
        self.assertNotIn("imdb_id", matches)
        self.assertIn("year", matches)
        self.assertGreaterEqual(cand["score"], 90)
        self.assertIn("Black.Clover.S02E11.", cand["release_info"])

    def test_title_normalization_preserves_scripts_voicing_indic_and_nfc_equivalence(self):
        norm = self.mod._normalize_title
        self.assertTrue(norm("パートナー"))
        self.assertTrue(norm("仲間"))
        self.assertNotEqual(norm("パートナー"), norm("仲間"))
        self.assertNotEqual(norm("かき"), norm("かぎ"))
        self.assertNotEqual(norm("パートナー"), norm("ハートナー"))
        self.assertNotEqual(norm("दिन"), norm("देन"))
        self.assertEqual(norm("Café"), norm("Cafe\u0301"))

        results = self._search_with_episode(
            {"season": 2, "number": 11, "title": "パートナー", "show": "Black Clover"},
            video_overrides={"title": "パートナー"},
        )
        self.assertTrue({"title", "series", "season", "episode"} <= set(results[0]["matches"]))

    def test_episode_title_key_fallback_confirms_identity(self):
        results = self._search_with_episode(
            {"season": 2, "number": 11, "title": "Partner", "show": "Black Clover"},
            video_overrides={"title": None, "episode_title": "Partner"},
        )
        self.assertTrue({"title", "series", "season", "episode"} <= set(results[0]["matches"]))


if __name__ == "__main__":
    unittest.main()
