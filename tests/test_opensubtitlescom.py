import base64
import hashlib
import importlib.util
import io
import json
import socket
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path

from sdk.cli import _language_matches_requested

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "opensubtitlescom"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "opensubtitlescom_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _subtitle_item(
    subtitle_id="10139516",
    file_id=11047023,
    language="en",
    foreign_parts_only=False,
    hearing_impaired=False,
    ai_translated=False,
    machine_translated=False,
    moviehash_match=False,
    feature_type="Episode",
):
    return {
        "id": subtitle_id,
        "type": "subtitle",
        "attributes": {
            "subtitle_id": subtitle_id,
            "language": language,
            "download_count": 1250,
            "ratings": 8.5,
            "hearing_impaired": hearing_impaired,
            "fps": 23.976,
            "from_trusted": True,
            "foreign_parts_only": foreign_parts_only,
            "ai_translated": ai_translated,
            "machine_translated": machine_translated,
            "moviehash_match": moviehash_match,
            "upload_date": "2025-05-02T19:54:42Z",
            "release": "Breaking.Bad.S03E13.1080p.WEB-DL-GROUP",
            "uploader": {"name": "uploader"},
            "feature_details": {
                "feature_type": feature_type,
                "year": 2010,
                "movie_name": "Breaking Bad - S03E13 Full Measure",
                "imdb_id": 1628687,
                "season_number": 3,
                "episode_number": 13,
                "parent_imdb_id": 903747,
                "parent_title": "Breaking Bad",
            },
            "url": "https://www.opensubtitles.com/en/subtitles/10139516",
            "files": [
                {
                    "file_id": file_id,
                    "cd_number": 1,
                    "file_name": "Breaking.Bad.S03E13.1080p.WEB-DL-GROUP.srt",
                }
            ],
        },
    }


class OpenSubtitlesComHelperTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_sanitize_external_id_removes_tt_and_leading_zeroes(self):
        self.assertEqual(self.mod.sanitize_external_id("tt0903747"), 903747)
        self.assertEqual(self.mod.sanitize_external_id("000539911"), 539911)

    def test_api_language_code_preserves_legacy_custom_languages(self):
        self.assertEqual(self.mod.api_language_code({"alpha3": "por", "alpha2": "pt"}), "pt-PT")
        self.assertEqual(
            self.mod.api_language_code({"alpha3": "por", "alpha2": "pt", "country": "BR"}),
            "pt-BR",
        )
        self.assertEqual(self.mod.api_language_code({"alpha3": "zho", "alpha2": "zh"}), "zh-CN")
        self.assertEqual(
            self.mod.api_language_code({"alpha3": "spa", "alpha2": "es", "country": "MX"}),
            "ea",
        )
        self.assertEqual(
            self.mod.api_language_code({"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"}),
            "pt-BR",
        )

    def test_api_language_code_accepts_legacy_regional_aliases(self):
        cases = [
            ("por", "BR", "pt-BR"),
            ("spa", "MX", "ea"),
            ("srp", "ME", "me"),
            ("zho", "CN", "zh-CN"),
            ("zho", "TW", "zh-TW"),
        ]
        for alpha3, country, api_code in cases:
            for language in (
                {"alpha3": f"{alpha3}-{country}"},
                {"alpha3": alpha3, "country": country},
                {"alpha3": alpha3, "country_alpha2": country},
            ):
                with self.subTest(language=language):
                    self.assertEqual(self.mod.api_language_code(language), api_code)

    def test_api_language_code_matches_current_official_language_table(self):
        cases = {
            "abk": "ab",
            "amh": "am",
            "asm": "as",
            "aze": "az-az",
            "cym": "cy",
            "cnr": "me",
            "gle": "ga",
            "gla": "gd",
            "ibo": "ig",
            "ina": "ia",
            "kan": "kn",
            "kur": "ku",
            "mar": "mr",
            "nav": "nv",
            "nep": "ne",
            "ori": "or",
            "pus": "ps",
            "sat": "sx",
            "snd": "sd",
            "som": "so",
            "tat": "tt",
            "tet": "tm-td",
            "tuk": "tk",
        }
        for alpha3, api_code in cases.items():
            with self.subTest(alpha3=alpha3):
                self.assertEqual(self.mod.api_language_code({"alpha3": alpha3}), api_code)

    def test_language_payload_from_api_code_restores_custom_language(self):
        cases = [
            ("ea", "spa", "es", "MX"),
            ("pt-BR", "por", "pt", "BR"),
            ("zh-TW", "zho", "zh", "TW"),
        ]
        for api_code, alpha3, alpha2, country in cases:
            with self.subTest(api_code=api_code):
                self.assertEqual(
                    self.mod.language_payload_from_api_code(api_code),
                    {
                        "alpha3": alpha3,
                        "alpha2": alpha2,
                        "country_alpha2": country,
                        "hi": False,
                        "forced": False,
                    },
                )
        self.assertEqual(self.mod.language_payload_from_api_code("en")["alpha3"], "eng")
        self.assertEqual(self.mod.language_payload_from_api_code("az-az")["alpha3"], "aze")
        self.assertEqual(self.mod.language_payload_from_api_code("tm-td")["alpha3"], "tet")

    def test_manifest_languages_are_limited_to_api_supported_codes(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))

        profile_variants = {"cnr", "por-BR", "spa-MX", "zho-TW"}
        self.assertEqual(
            manifest["languages"], sorted(set(self.mod.ALPHA3_TO_API) | profile_variants)
        )

    def test_custom_api_codes_use_host_language_codes(self):
        mexican = self.mod.language_payload_from_api_code("ea")
        self.assertEqual(mexican["alpha3"], "spa")
        self.assertEqual(mexican["alpha2"], "es")

        montenegrin = self.mod.language_payload_from_api_code("me")
        self.assertEqual(montenegrin, {
            "alpha3": "cnr", "alpha2": None, "hi": False, "forced": False,
        })

        bilingual_chinese = self.mod.language_payload_from_api_code("ze")
        self.assertEqual(bilingual_chinese["alpha3"], "zho")
        self.assertEqual(bilingual_chinese["alpha2"], "zh")

    def test_legacy_opensubtitles_hash_key_is_used(self):
        self.assertEqual(
            self.mod._moviehash({"hashes": {"opensubtitles": "8e245d9679d31e12"}}),
            "8e245d9679d31e12",
        )

    def test_year_match_requires_a_real_year(self):
        matches = self.mod.derive_matches(
            {"kind": "movie", "title": "Inception"},
            {},
            {"movie_name": "Inception"},
        )
        self.assertNotIn("year", matches)

        matched = self.mod.derive_matches(
            {"kind": "movie", "title": "Inception", "year": 2010},
            {},
            {"movie_name": "Inception", "year": 2010},
        )
        self.assertIn("year", matched)

    def test_year_is_awarded_for_a_genuine_returned_imdb_match(self):
        movie_matches = self.mod.derive_matches(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666", "year": 2000},
            {},
            {"imdb_id": 1375666, "year": 2010},
        )
        series_matches = self.mod.derive_matches(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "series_imdb_id": "tt0903747",
                "year": 2000,
                "season": 3,
                "episode": 13,
            },
            {},
            {"parent_imdb_id": 903747, "year": 2010},
        )
        episode_matches = self.mod.derive_matches(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "imdb_id": "tt1628687",
                "year": 2000,
                "season": 3,
                "episode": 13,
            },
            {},
            {"imdb_id": 1628687, "year": 2010},
        )

        self.assertIn("year", movie_matches)
        self.assertIn("year", series_matches)
        self.assertIn("year", episode_matches)

    def test_missing_or_conflicting_imdb_ids_do_not_create_year_credit(self):
        cases = [
            (
                {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666", "year": 2000},
                {"imdb_id": None, "year": 2010},
            ),
            (
                {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666", "year": 2000},
                {"imdb_id": 9999999, "year": 2010},
            ),
            (
                {"kind": "movie", "title": "Inception"},
                {"movie_name": "Inception"},
            ),
            (
                {
                    "kind": "episode",
                    "series": "Breaking Bad",
                    "series_imdb_id": "tt0903747",
                    "year": 2000,
                    "season": 3,
                    "episode": 13,
                },
                {"parent_imdb_id": None, "year": 2010},
            ),
        ]

        for video, feature in cases:
            with self.subTest(video=video, feature=feature):
                matches = self.mod.derive_matches(video, {}, feature)
                self.assertNotIn("year", matches)

    def test_episode_imdb_id_match_is_scored(self):
        video = {
            "kind": "episode",
            "series": "Breaking Bad",
            "season": 3,
            "episode": 13,
            "imdb_id": "tt1628687",
        }
        feature = {
            "feature_type": "Episode",
            "imdb_id": 1628687,
            "season_number": 3,
            "episode_number": 13,
        }
        matches = self.mod.derive_matches(video, {}, feature)
        self.assertIn("imdb_id", matches)
        self.assertEqual(
            self.mod.compute_score(matches),
            self.mod.compute_score([m for m in matches if m != "imdb_id"]) + 30,
        )


class OpenSubtitlesComSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_montenegrin_search_preserves_requested_contract_identity(self):
        cases = (
            ([{"alpha3": "srp-ME"}], "srp"),
            ([{"alpha3": "srp", "country_alpha2": "ME"}], "srp"),
            ([{"alpha3": "srp", "country": "ME"}], "srp"),
            ([{"alpha3": "cnr"}], "cnr"),
            ([{"alpha3": "srp-ME"}, {"alpha3": "cnr"}], "cnr"),
            ([{"alpha3": "cnr"}, {"alpha3": "srp", "country_alpha2": "ME"}], "cnr"),
            ([{"alpha3": "srp"}, {"alpha3": "cnr"}], "cnr"),
        )
        for identities, expected_alpha3 in cases:
            for hi, forced in ((False, False), (True, False), (False, True)):
                with self.subTest(identities=identities, hi=hi, forced=forced):
                    languages = [dict(identity, hi=hi, forced=forced) for identity in identities]
                    provider = self.mod.OpenSubtitlesComProvider()
                    provider._http_post_json = lambda *args, **kwargs: {
                        "token": "test-token", "base_url": "api.opensubtitles.com", "status": 200,
                    }

                    def get_json(path, params, headers, timeout=30):
                        self.assertIn("me", dict(params)["languages"].split(","))
                        return {"data": [_subtitle_item(
                            language="me", hearing_impaired=hi,
                            foreign_parts_only=forced, feature_type="Movie",
                        )]}

                    provider._http_get_json = get_json
                    results = provider.search(
                        {"kind": "movie", "imdb_id": "tt1375666"}, languages,
                        {"username": "user", "password": "pass", "use_hash": False},
                    )
                    self.assertEqual(len(results), 1)
                    result = results[0]
                    self.assertTrue(_language_matches_requested(result["language"], languages))
                    expected = {"alpha3": expected_alpha3, "alpha2": "sr" if expected_alpha3 == "srp" else None,
                                "hi": hi, "forced": forced}
                    if expected_alpha3 == "srp":
                        expected["country_alpha2"] = "ME"
                    self.assertEqual(result["language"], expected)
                    self.assertEqual(result["provider_payload"]["language"], expected)

    def test_montenegrin_identity_uses_request_with_matching_flags(self):
        languages = [{"alpha3": "cnr", "hi": False}, {"alpha3": "srp-ME", "hi": True}]
        provider = self.mod.OpenSubtitlesComProvider()
        results = provider._results_from_response(
            {"kind": "movie"}, languages,
            {"data": [
                _subtitle_item(file_id=1, language="me", hearing_impaired=False, feature_type="Movie"),
                _subtitle_item(file_id=2, language="me", hearing_impaired=True, feature_type="Movie"),
            ]}, {},
        )
        self.assertEqual(len(results), 2)
        for result in results:
            language = result["language"]
            self.assertEqual(language["alpha3"], "srp" if language["hi"] else "cnr")
            self.assertTrue(_language_matches_requested(language, languages))

    def test_search_preserves_profile_language_variants_and_flags(self):
        cases = [
            ("pt-BR", "por", "pt", "BR"),
            ("ea", "spa", "es", "MX"),
            ("me", "cnr", None, None),
            ("zh-CN", "zho", "zh", None),
            ("zh-TW", "zho", "zh", "TW"),
        ]
        for api_code, alpha3, alpha2, country in cases:
            for hi, forced in ((False, False), (True, False), (False, True)):
                with self.subTest(api_code=api_code, hi=hi, forced=forced):
                    provider = self.mod.OpenSubtitlesComProvider()
                    provider._http_post_json = lambda *args, **kwargs: {
                        "token": "test-token",
                        "base_url": "api.opensubtitles.com",
                        "status": 200,
                    }

                    def get_json(path, params, headers, timeout=30):
                        self.assertIn(("languages", api_code), params)
                        return {"data": [_subtitle_item(
                            language=api_code,
                            hearing_impaired=hi,
                            foreign_parts_only=forced,
                            feature_type="Movie",
                        )]}

                    provider._http_get_json = get_json
                    expected = {
                        "alpha3": alpha3,
                        "alpha2": alpha2,
                        "hi": hi,
                        "forced": forced,
                    }
                    if country:
                        expected["country_alpha2"] = country
                    results = provider.search(
                        {"kind": "movie", "imdb_id": "tt1375666"},
                        [expected],
                        {"username": "user", "password": "pass", "use_hash": False},
                    )

                    self.assertEqual(len(results), 1)
                    self.assertEqual(results[0]["language"], expected)
                    self.assertEqual(results[0]["provider_payload"]["language"], expected)
                    self.assertTrue(_language_matches_requested(results[0]["language"], [expected]))

    def test_portuguese_search_keeps_brazilian_and_portugal_results_separate(self):
        cases = [
            (
                {"alpha3": "por", "alpha2": "pt", "hi": False, "forced": False},
                "pt-PT",
                "portugal",
            ),
            (
                {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False},
                "pt-BR",
                "brazil",
            ),
        ]
        for language, api_code, subtitle_id in cases:
            with self.subTest(api_code=api_code):
                provider = self.mod.OpenSubtitlesComProvider()
                provider._http_post_json = lambda *args, **kwargs: {
                    "token": "test-token",
                    "base_url": "api.opensubtitles.com",
                    "status": 200,
                }

                def get_json(path, params, headers, timeout=30):
                    self.assertIn(("languages", api_code), params)
                    return {"data": [
                        _subtitle_item(subtitle_id="portugal", file_id=1, language="pt-PT", feature_type="Movie"),
                        _subtitle_item(subtitle_id="brazil", file_id=2, language="pt-BR", feature_type="Movie"),
                    ]}

                provider._http_get_json = get_json
                results = provider.search(
                    {"kind": "movie", "imdb_id": "tt1375666"},
                    [language],
                    {"username": "user", "password": "pass", "use_hash": False},
                )

                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["provider_payload"]["subtitle_id"], subtitle_id)
                self.assertEqual(results[0]["language"], language)

    def test_search_requires_credentials(self):
        provider = self.mod.OpenSubtitlesComProvider()

        with self.assertRaisesRegex(ValueError, "username"):
            provider.search(
                {"kind": "movie", "title": "Inception"},
                [{"alpha3": "eng", "alpha2": "en"}],
                {"api_key": "api-key", "password": "pass"},
            )

    def test_login_uses_returned_base_url_and_vip_token_on_search(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []

        def post_json(path, payload, headers, timeout=30):
            del timeout
            calls.append(("POST", path, payload, headers))
            return {"token": "jwt-token", "base_url": "vip-api.opensubtitles.com", "status": 200}

        def get_json(path, params, headers, timeout=30):
            del timeout
            calls.append(("GET", path, params, headers))
            self.assertEqual(headers["Authorization"], "Bearer jwt-token")
            self.assertEqual(path, "https://vip-api.opensubtitles.com/api/v1/subtitles")
            return {"data": []}

        provider._http_post_json = post_json
        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(calls[0][1], "https://api.opensubtitles.com/api/v1/login")
        self.assertEqual(calls[0][2], {"username": "user", "password": "pass"})

    def test_episode_search_uses_parent_imdb_id_hash_and_translation_filters(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []

        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            if any(key == "moviehash" for key, _value in params):
                return {"data": []}
            return {
                "data": [
                    _subtitle_item(moviehash_match=False),
                    _subtitle_item(subtitle_id="ai", file_id=2, ai_translated=True),
                    _subtitle_item(subtitle_id="machine", file_id=3, machine_translated=True),
                ]
            }

        provider._http_get_json = get_json
        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "season": 3,
                "episode": 13,
                "series_imdb_id": "tt0903747",
                "year": 2008,
                "hashes": {"opensubtitlescom": "8e245d9679d31e12"},
            },
            [{"alpha3": "eng", "alpha2": "en", "forced": False}],
            {
                "username": "user",
                "password": "pass",
                "api_key": "api-key",
                "use_hash": True,
                "include_ai_translated": False,
                "include_machine_translated": False,
            },
        )

        self.assertIn(("moviehash", "8e245d9679d31e12"), calls[0])
        self.assertNotIn(("moviehash", "8e245d9679d31e12"), calls[1])
        self.assertEqual(
            calls[1],
            [
                ("ai_translated", "exclude"),
                ("episode_number", 13),
                ("hearing_impaired", "exclude"),
                ("languages", "en"),
                ("parent_imdb_id", 903747),
                ("season_number", 3),
            ],
        )
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertEqual(first["provider"], "opensubtitlescom")
        self.assertEqual(first["provider_payload"]["file_id"], 11047023)
        self.assertIn("series", first["matches"])
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])
        self.assertIn("series_imdb_id", first["matches"])

    def test_search_retries_once_after_expired_token(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider.token = "old-token"
        provider.base_host = "vip-api.opensubtitles.com"
        provider.token_started = time.time()
        logins = []
        calls = []

        def post_json(path, payload, headers, timeout=30):
            del path, payload, headers, timeout
            logins.append("login")
            return {"token": "new-token", "base_url": "vip-api.opensubtitles.com", "status": 200}

        def get_json(path, params, headers, timeout=30):
            del path, params, timeout
            calls.append(headers["Authorization"])
            if len(calls) == 1:
                raise self.mod.AuthenticationRequired("expired token")
            return {"data": []}

        provider._http_post_json = post_json
        provider._http_get_json = get_json
        results = provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(results, [])
        self.assertEqual(logins, ["login"])
        self.assertEqual(calls, ["Bearer old-token", "Bearer new-token"])

    def test_feature_lookup_retries_after_expired_token(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider.token = "old-token"
        provider.base_host = "vip-api.opensubtitles.com"
        provider.token_started = time.time()
        logins = []
        calls = []

        def post_json(path, payload, headers, timeout=30):
            del path, payload, headers, timeout
            logins.append("login")
            return {"token": "new-token", "base_url": "vip-api.opensubtitles.com", "status": 200}

        def get_json(path, params, headers, timeout=30):
            del params, timeout
            calls.append((path, headers["Authorization"]))
            if len(calls) == 1:
                raise self.mod.AuthenticationRequired("expired token")
            if path.endswith("/features"):
                return {
                    "data": [
                        {"id": "514811", "attributes": {"title": "inception", "year": "2010", "feature_type": "Movie"}}
                    ]
                }
            return {"data": []}

        provider._http_post_json = post_json
        provider._http_get_json = get_json
        results = provider.search(
            {"kind": "movie", "title": "Inception", "year": 2010},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(results, [])
        self.assertEqual(logins, ["login"])
        self.assertEqual(calls[0][1], "Bearer old-token")
        self.assertEqual(calls[1][1], "Bearer new-token")

    def test_hash_only_movie_search_reaches_subtitles_api(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "hashes": {"opensubtitlescom": "8e245d9679d31e12"}},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": True},
        )

        self.assertIn(("moviehash", "8e245d9679d31e12"), calls[0])
        self.assertNotIn("id", {key for key, _value in calls[0]})

    def test_movie_search_uses_title_feature_fallback_when_no_imdb_id_exists(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []

        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            if path.endswith("/features"):
                return {
                    "data": [
                        {
                            "id": "514811",
                            "attributes": {
                                "title": "inception",
                                "year": "2010",
                            },
                        }
                    ]
                }
            return {"data": [_subtitle_item(language="pt-BR", feature_type="Movie")]}

        provider._http_get_json = get_json
        results = provider.search(
            {"kind": "movie", "title": "Inception", "year": 2010},
            [{"alpha3": "por", "alpha2": "pt", "country": "BR"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(calls[0][0], "https://api.opensubtitles.com/api/v1/features")
        self.assertEqual(calls[0][1], [("query", "inception")])
        self.assertIn(("id", 514811), calls[1][1])
        self.assertIn(("languages", "pt-BR"), calls[1][1])
        self.assertEqual(results[0]["language"].get("country_alpha2"), "BR")

    def test_feature_fallback_filters_to_requested_media_type(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            if path.endswith("/features"):
                return {
                    "data": [
                        {"id": "1", "attributes": {"title": "dark", "year": "2017", "feature_type": "Movie"}},
                        {"id": "2", "attributes": {"title": "dark", "year": "2017", "feature_type": "Tvshow"}},
                    ]
                }
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "episode", "series": "Dark", "year": 2017, "season": 1, "episode": 1},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertIn(("parent_feature_id", 2), calls[1][1])

    def test_episode_search_accepts_list_valued_episode(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 3, "episode": [13, 14]},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertIn(("episode_number", 13), calls[0])

    def test_forced_request_returns_only_real_forced_subtitles(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = lambda path, params, headers, timeout=30: {
            "data": [
                _subtitle_item(subtitle_id="regular", feature_type="Movie"),
                _subtitle_item(subtitle_id="forced", file_id=2, foreign_parts_only=True, feature_type="Movie"),
                _subtitle_item(
                    subtitle_id="hi",
                    file_id=3,
                    foreign_parts_only=True,
                    hearing_impaired=True,
                    feature_type="Movie",
                ),
            ]
        }

        results = provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [{"alpha3": "eng", "alpha2": "en", "forced": True}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["forced"])
        self.assertTrue(results[0]["language"]["forced"])

    def test_mixed_forced_request_preserves_per_language_preferences(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = lambda path, params, headers, timeout=30: {
            "data": [
                _subtitle_item(subtitle_id="regular-en", language="en", feature_type="Movie"),
                _subtitle_item(
                    subtitle_id="forced-en", file_id=2, language="en", foreign_parts_only=True, feature_type="Movie"
                ),
                _subtitle_item(subtitle_id="regular-es", file_id=3, language="es", feature_type="Movie"),
                _subtitle_item(
                    subtitle_id="forced-es", file_id=4, language="es", foreign_parts_only=True, feature_type="Movie"
                ),
            ]
        }

        results = provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [
                {"alpha3": "eng", "alpha2": "en", "forced": True},
                {"alpha3": "spa", "alpha2": "es", "forced": False},
            ],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(
            {item["provider_payload"]["subtitle_id"] for item in results},
            {"forced-en", "regular-es"},
        )

    def test_hash_only_miss_does_not_run_unscoped_fallback(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "hashes": {"opensubtitlescom": "8e245d9679d31e12"}},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": True},
        )

        self.assertEqual(len(calls), 1)
        self.assertIn(("moviehash", "8e245d9679d31e12"), calls[0])

    def test_hash_miss_with_imdb_id_still_runs_fallback(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {
                "kind": "movie",
                "imdb_id": "tt1375666",
                "hashes": {"opensubtitlescom": "8e245d9679d31e12"},
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": True},
        )

        self.assertEqual(len(calls), 2)
        self.assertIn(("moviehash", "8e245d9679d31e12"), calls[0])
        self.assertNotIn(("moviehash", "8e245d9679d31e12"), calls[1])
        self.assertIn(("imdb_id", 1375666), calls[1])

    def test_all_forced_request_pushes_foreign_parts_only_filter(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [{"alpha3": "eng", "alpha2": "en", "forced": True}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertIn(("foreign_parts_only", "only"), calls[0])

    def test_regular_only_request_excludes_hi_upstream(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider._http_get_json = get_json
        provider.search(
            {"kind": "movie", "title": "Inception", "imdb_id": "tt1375666"},
            [{"alpha3": "eng", "alpha2": "en", "hi": False}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertIn(("hearing_impaired", "exclude"), calls[0])

    def test_episode_search_drops_movie_typed_rows(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = lambda path, params, headers, timeout=30: {
            "data": [
                _subtitle_item(subtitle_id="movie-row", file_id=2, feature_type="Movie"),
                _subtitle_item(subtitle_id="episode-row", file_id=3, feature_type="Episode"),
            ]
        }

        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "season": 3,
                "episode": 13,
                "series_imdb_id": "tt0903747",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(
            [item["provider_payload"]["subtitle_id"] for item in results],
            ["episode-row"],
        )

    def test_hash_verifiable_flag_tracks_moviehash_match(self):
        provider = self.mod.OpenSubtitlesComProvider()
        hashed = provider._result(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 3, "episode": 13},
            _subtitle_item(moviehash_match=True),
            _subtitle_item(moviehash_match=True)["attributes"],
            _subtitle_item(moviehash_match=True)["attributes"]["files"][0],
            forced=False,
        )
        plain = provider._result(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 3, "episode": 13},
            _subtitle_item(moviehash_match=False),
            _subtitle_item(moviehash_match=False)["attributes"],
            _subtitle_item(moviehash_match=False)["attributes"]["files"][0],
            forced=False,
        )

        self.assertTrue(hashed["hash_verifiable"])
        self.assertFalse(plain["hash_verifiable"])

    def _result_for(self, provider, item):
        return provider._result(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 3, "episode": 13},
            item,
            item["attributes"],
            item["attributes"]["files"][0],
            forced=False,
        )

    def test_ai_translated_row_sets_top_level_flag_to_literal_true(self):
        provider = self.mod.OpenSubtitlesComProvider()
        result = self._result_for(provider, _subtitle_item(ai_translated=True))

        # The host reads only the top-level field, and only the literal true.
        self.assertIs(result.get("ai_translated"), True)
        # Older hosts still read the display copy.
        self.assertIs(result["display"]["ai_translated"], True)
        self.assertIs(result["display"]["machine_translated"], False)

    def test_machine_translated_row_is_not_marked_ai_translated(self):
        provider = self.mod.OpenSubtitlesComProvider()
        result = self._result_for(provider, _subtitle_item(machine_translated=True))

        self.assertIsNot(result.get("ai_translated"), True)
        self.assertIs(result.get("machine_translated"), True)
        self.assertIs(result["display"]["ai_translated"], False)
        self.assertIs(result["display"]["machine_translated"], True)

    def test_human_row_is_not_marked_ai_translated(self):
        provider = self.mod.OpenSubtitlesComProvider()
        result = self._result_for(provider, _subtitle_item())

        self.assertIsNot(result.get("ai_translated"), True)
        self.assertIs(result.get("machine_translated"), False)
        self.assertIs(result["display"]["ai_translated"], False)

    def test_search_marks_included_ai_rows_at_the_top_level(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = lambda path, params, headers, timeout=30: {
            "data": [
                _subtitle_item(subtitle_id="human", file_id=1),
                _subtitle_item(subtitle_id="ai", file_id=2, ai_translated=True),
                _subtitle_item(subtitle_id="machine", file_id=3, machine_translated=True),
            ]
        }

        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "season": 3,
                "episode": 13,
                "series_imdb_id": "tt0903747",
            },
            [{"alpha3": "eng", "alpha2": "en", "forced": False}],
            {
                "username": "user",
                "password": "pass",
                "use_hash": False,
                "include_ai_translated": True,
                "include_machine_translated": True,
            },
        )

        flags = {item["provider_payload"]["file_id"]: item.get("ai_translated") for item in results}
        self.assertEqual(set(flags), {1, 2, 3})
        self.assertIs(flags[2], True)
        self.assertIsNot(flags[1], True)
        self.assertIsNot(flags[3], True)

    def test_score_without_hash_excludes_hash_points(self):
        provider = self.mod.OpenSubtitlesComProvider()
        result = provider._result(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 3, "episode": 13},
            _subtitle_item(moviehash_match=True),
            _subtitle_item(moviehash_match=True)["attributes"],
            _subtitle_item(moviehash_match=True)["attributes"]["files"][0],
            forced=False,
        )

        self.assertIn("hash", result["matches"])
        self.assertLess(result["score_without_hash"], result["score"])


class OpenSubtitlesComAbsoluteEpisodeTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _provider(self, get_json):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = get_json
        return provider

    @staticmethod
    def _reborn_item(season_number=1, episode_number=102, subtitle_id="1332740", file_id=5101010):
        item = _subtitle_item(subtitle_id=subtitle_id, file_id=file_id, feature_type="Episode")
        item["attributes"]["release"] = "Episode 102 - Mission Start"
        item["attributes"]["feature_details"] = {
            "feature_id": 1332740,
            "feature_type": "Episode",
            "year": None,
            "title": '"Reborn!" Mission Start',
            "movie_name": 'REBORN! - S01E102 "Reborn!" Mission Start',
            "imdb_id": 5101010,
            "season_number": season_number,
            "episode_number": episode_number,
            "parent_imdb_id": 1224144,
            "parent_title": "REBORN!",
            "parent_feature_id": 9669,
        }
        item["attributes"]["files"][0]["file_name"] = "Reborn.S01E102.en.srt"
        return item

    def test_normal_season_episode_results_do_not_trigger_absolute_fallback(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": [self._reborn_item(season_number=5, episode_number=1)]}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Katekyo Hitman Reborn!",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "series_imdb_id": "tt1224144",
                "year": 2006,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(dict(calls[0])["season_number"], 5)
        self.assertEqual(dict(calls[0])["episode_number"], 1)
        self.assertEqual(len(results), 1)
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_empty_season_episode_falls_back_to_season_one_absolute_episode(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            param_map = dict(params)
            if param_map.get("season_number") == 1 and param_map.get("episode_number") == 102:
                return {"data": [self._reborn_item(season_number=1, episode_number=102)]}
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Katekyo Hitman Reborn!",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "series_imdb_id": "tt1224144",
                "year": 2006,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0],
            [
                ("ai_translated", "exclude"),
                ("episode_number", 1),
                ("hearing_impaired", "exclude"),
                ("languages", "en"),
                ("parent_imdb_id", 1224144),
                ("season_number", 5),
            ],
        )
        self.assertEqual(
            calls[1],
            [
                ("ai_translated", "exclude"),
                ("episode_number", 102),
                ("hearing_impaired", "exclude"),
                ("languages", "en"),
                ("parent_imdb_id", 1224144),
                ("season_number", 1),
            ],
        )
        self.assertEqual(len(results), 1)
        first = results[0]
        self.assertIn("series", first["matches"])
        self.assertIn("season", first["matches"])
        self.assertIn("episode", first["matches"])
        self.assertIn("series_imdb_id", first["matches"])
        self.assertIn("year", first["matches"])
        self.assertEqual(first["score"], 95)

    def test_hash_miss_falls_back_to_no_hash_then_absolute_without_hash(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            param_map = dict(params)
            if param_map.get("season_number") == 1 and param_map.get("episode_number") == 102:
                return {"data": [self._reborn_item(season_number=1, episode_number=102)]}
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Katekyo Hitman Reborn!",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "series_imdb_id": "tt1224144",
                "hashes": {"opensubtitlescom": "8e245d9679d31e12"},
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": True},
        )

        self.assertEqual(len(calls), 3)
        self.assertIn("moviehash", dict(calls[0]))
        self.assertNotIn("moviehash", dict(calls[1]))
        self.assertEqual(dict(calls[1])["season_number"], 5)
        self.assertNotIn("moviehash", dict(calls[2]))
        self.assertEqual(dict(calls[2])["season_number"], 1)
        self.assertEqual(dict(calls[2])["episode_number"], 102)
        self.assertEqual(len(results), 1)

    def test_title_feature_search_reuses_parent_feature_id_for_absolute_fallback(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            if path.endswith("/features"):
                return {
                    "data": [
                        {
                            "id": "9669",
                            "attributes": {
                                "title": "katekyo hitman reborn!",
                                "year": "2006",
                                "feature_type": "Tvshow",
                            },
                        }
                    ]
                }
            param_map = dict(params)
            if param_map.get("season_number") == 1 and param_map.get("episode_number") == 102:
                return {"data": [self._reborn_item(season_number=1, episode_number=102)]}
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Katekyo Hitman Reborn!",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "year": 2006,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual([path.rsplit("/", 1)[-1] for path, _ in calls], ["features", "subtitles", "subtitles"])
        self.assertEqual(dict(calls[2][1])["parent_feature_id"], 9669)
        self.assertEqual(dict(calls[2][1])["season_number"], 1)
        self.assertEqual(dict(calls[2][1])["episode_number"], 102)
        self.assertEqual(len(results), 1)

    def test_already_searched_season_one_absolute_episode_skips_redundant_fallback(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Katekyo Hitman Reborn!",
                "season": 1,
                "episode": 102,
                "absolute_episode": 102,
                "series_imdb_id": "tt1224144",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), 1)

    def test_missing_or_invalid_absolute_episode_skips_fallback(self):
        for absolute_value in (None, 0, -5, "", False, "invalid"):
            with self.subTest(absolute_episode=absolute_value):
                calls = []

                def get_json(path, params, headers, timeout=30):
                    del path, headers, timeout
                    calls.append(params)
                    return {"data": []}

                provider = self._provider(get_json)
                video = {
                    "kind": "episode",
                    "series": "Katekyo Hitman Reborn!",
                    "season": 5,
                    "episode": 1,
                    "series_imdb_id": "tt1224144",
                }
                if absolute_value is not None:
                    video["absolute_episode"] = absolute_value
                results = provider.search(
                    video,
                    [{"alpha3": "eng", "alpha2": "en"}],
                    {"username": "user", "password": "pass", "use_hash": False},
                )

                self.assertEqual(results, [])
                self.assertEqual(len(calls), 1)

    def test_hash_only_episode_without_title_or_imdb_does_not_run_unscoped_absolute_fallback(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del path, headers, timeout
            calls.append(params)
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "hashes": {"opensubtitlescom": "8e245d9679d31e12"},
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": True},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), 1)

    def test_derive_matches_absolute_episode_avoids_false_matches(self):
        video = {
            "kind": "episode",
            "series": "Example Anime",
            "season": 2,
            "episode": 1,
            "absolute_episode": 13,
            "series_imdb_id": "tt1224144",
        }

        s01e13 = self.mod.derive_matches(
            video, {}, {"season_number": 1, "episode_number": 13, "parent_imdb_id": 1224144}
        )
        self.assertIn("season", s01e13)
        self.assertIn("episode", s01e13)

        unseasoned_e13 = self.mod.derive_matches(
            video, {}, {"season_number": None, "episode_number": 13, "parent_imdb_id": 1224144}
        )
        self.assertIn("season", unseasoned_e13)
        self.assertIn("episode", unseasoned_e13)

        # S02E13 must never match episode via absolute_episode=13.
        s02e13 = self.mod.derive_matches(
            video, {}, {"season_number": 2, "episode_number": 13, "parent_imdb_id": 1224144}
        )
        self.assertIn("season", s02e13)
        self.assertNotIn("episode", s02e13)

        # Season 0 specials and neighboring episodes must not match.
        s00e13 = self.mod.derive_matches(
            video, {}, {"season_number": 0, "episode_number": 13, "parent_imdb_id": 1224144}
        )
        self.assertNotIn("season", s00e13)
        self.assertNotIn("episode", s00e13)

        s01e14 = self.mod.derive_matches(
            video, {}, {"season_number": 1, "episode_number": 14, "parent_imdb_id": 1224144}
        )
        self.assertNotIn("season", s01e14)
        self.assertNotIn("episode", s01e14)

        no_abs = dict(video)
        no_abs.pop("absolute_episode")
        without_abs = self.mod.derive_matches(
            no_abs, {}, {"season_number": 1, "episode_number": 13, "parent_imdb_id": 1224144}
        )
        self.assertNotIn("season", without_abs)
        self.assertNotIn("episode", without_abs)


class OpenSubtitlesComDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_posts_file_id_then_fetches_returned_link(self):
        provider = self.mod.OpenSubtitlesComProvider()
        calls = []
        content = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"

        def post_json(path, payload, headers, timeout=30):
            del timeout
            calls.append(("POST", path, payload, headers))
            if path.endswith("/login"):
                return {"token": "jwt-token", "base_url": "api.opensubtitles.com", "status": 200}
            self.assertEqual(payload, {"file_id": 11047023, "sub_format": "srt"})
            self.assertEqual(headers["Authorization"], "Bearer jwt-token")
            return {"link": "https://dl.opensubtitles.com/download/subtitle.srt"}

        def get_bytes(url, headers, timeout=30):
            del timeout
            calls.append(("GET", url, headers))
            return content

        provider._http_post_json = post_json
        provider._http_get_bytes = get_bytes
        result = provider.download(
            {
                "provider": "opensubtitlescom",
                "schema": 1,
                "subtitle_id": "10139516",
                "file_id": 11047023,
                "filename": "subtitle.srt",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {"username": "user", "password": "pass", "api_key": "api-key"},
        )

        body = base64.b64decode(result["content_b64"])
        self.assertEqual(body, b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertEqual(calls[1][1], "https://api.opensubtitles.com/api/v1/download")
        self.assertEqual(calls[2][2]["User-Agent"], self.mod.USER_AGENT)

    def test_download_reports_srt_format_for_converted_ass_payload(self):
        provider = self.mod.OpenSubtitlesComProvider()
        content = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"

        def post_json(path, payload, headers, timeout=30):
            del headers, timeout
            if path.endswith("/login"):
                return {"token": "jwt-token", "base_url": "api.opensubtitles.com", "status": 200}
            self.assertEqual(payload, {"file_id": 11047023, "sub_format": "srt"})
            return {"link": "https://dl.opensubtitles.com/download/subtitle.srt"}

        provider._http_post_json = post_json
        provider._http_get_bytes = lambda url, headers, timeout=30: content
        result = provider.download(
            {
                "provider": "opensubtitlescom",
                "schema": 1,
                "subtitle_id": "10139516",
                "file_id": 11047023,
                "filename": "Breaking.Bad.S03E13.ass",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {"username": "user", "password": "pass", "api_key": "api-key"},
        )

        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_type"], "application/x-subrip")

    def _download_with_body(self, body, payload=None):
        provider = self.mod.OpenSubtitlesComProvider()

        def post_json(path, params, headers, timeout=30):
            del params, headers, timeout
            if path.endswith("/login"):
                return {"token": "jwt-token", "base_url": "api.opensubtitles.com", "status": 200}
            return {"link": "https://dl.opensubtitles.com/download/subtitle.srt"}

        provider._http_post_json = post_json
        provider._http_get_bytes = lambda url, headers, timeout=30: body
        return provider.download(
            payload
            or {
                "provider": "opensubtitlescom",
                "schema": 1,
                "subtitle_id": "10139516",
                "file_id": 11047023,
                "filename": "subtitle.srt",
            },
            {"alpha3": "eng", "alpha2": "en"},
            {"username": "user", "password": "pass", "api_key": "api-key"},
        )

    def test_download_returns_zip_archive_bytes_with_selected_member(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "ignore me")
            archive.writestr("Breaking.Bad.S03E13.srt", "1\n00:00:01,000 --> 00:00:02,000\nHi\n")
        body = buffer.getvalue()

        result = self._download_with_body(body)

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["member"], "Breaking.Bad.S03E13.srt")
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_returns_rar_archive_with_episode_for_host_selection(self):
        body = b"Rar!\x1a\x07\x00" + b"\x00" * 64

        result = self._download_with_body(
            body,
            payload={
                "provider": "opensubtitlescom",
                "schema": 1,
                "file_id": 11047023,
                "filename": "pack.rar",
                "episode": 13,
            },
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["episode"], 13)
        self.assertNotIn("member", result)
        self.assertNotIn("encoding", result)

    def test_download_returns_7z_archive_with_episode_for_host_selection(self):
        body = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64

        result = self._download_with_body(
            body,
            payload={"provider": "opensubtitlescom", "file_id": 11047023, "episode": 7},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["episode"], 7)
        self.assertNotIn("member", result)

    def test_download_rejects_empty_body(self):
        with self.assertRaisesRegex(ValueError, "empty"):
            self._download_with_body(b"")

    def test_download_rejects_html_error_page(self):
        with self.assertRaisesRegex(ValueError, "HTML"):
            self._download_with_body(b"<!DOCTYPE html><html><body>error</body></html>")

    def test_download_does_not_pin_encoding_on_direct_content(self):
        result = self._download_with_body(b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHallo\r\n")

        self.assertIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_search_stores_episode_in_provider_payload(self):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = lambda path, params, headers, timeout=30: {
            "data": [_subtitle_item(feature_type="Episode")]
        }

        results = provider.search(
            {
                "kind": "episode",
                "series": "Breaking Bad",
                "season": 3,
                "episode": 13,
                "series_imdb_id": "tt0903747",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "api_key": "api-key", "use_hash": False},
        )

        self.assertEqual(results[0]["provider_payload"]["season"], 3)
        self.assertEqual(results[0]["provider_payload"]["episode"], 13)


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self._body if size is None or size < 0 else self._body[:size]


def _http_error(code, body=b"", headers=None):
    return urllib.error.HTTPError(
        url="https://api.opensubtitles.com/api/v1/subtitles",
        code=code,
        msg=f"status {code}",
        hdrs=headers,
        fp=io.BytesIO(body),
    )


class OpenSubtitlesComTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.OpenSubtitlesComProvider()
        self.slept = []
        self.mod.time.sleep = lambda seconds: self.slept.append(seconds)

    def _patch_urlopen(self, behaviors):
        # behaviors: list of either an exception (raised) or bytes (returned).
        calls = {"count": 0}

        class _FakeOpener:
            def open(self, request, timeout=None):
                del request, timeout
                index = calls["count"]
                calls["count"] += 1
                outcome = behaviors[index]
                if isinstance(outcome, Exception):
                    raise outcome
                return _FakeResponse(outcome)

        self.provider._opener = _FakeOpener()
        return calls

    def test_retries_transient_urlerror_then_succeeds(self):
        calls = self._patch_urlopen(
            [urllib.error.URLError("connection reset"), b"ok-body"]
        )

        body = self.provider._http_request(
            "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
        )

        self.assertEqual(body, b"ok-body")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.slept), 1)

    def test_retries_socket_timeout_then_succeeds(self):
        calls = self._patch_urlopen([socket.timeout("timed out"), b"late-body"])

        body = self.provider._http_request(
            "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
        )

        self.assertEqual(body, b"late-body")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.slept), 1)

    def test_retries_503_twice_then_succeeds(self):
        calls = self._patch_urlopen(
            [_http_error(503), _http_error(503), b"recovered-body"]
        )

        body = self.provider._http_request(
            "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
        )

        self.assertEqual(body, b"recovered-body")
        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.slept), 2)

    def test_honors_retry_after_header_on_429(self):
        calls = self._patch_urlopen(
            [_http_error(429, headers={"Retry-After": "3"}), b"after-throttle"]
        )

        body = self.provider._http_request(
            "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
        )

        self.assertEqual(body, b"after-throttle")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(self.slept, [3])

    def test_404_is_not_retried_and_propagates_on_first_call(self):
        calls = self._patch_urlopen([_http_error(404, body=b'{"message":"nope"}')])

        with self.assertRaises(RuntimeError):
            self.provider._http_request(
                "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
            )

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.slept, [])

    def test_401_is_not_retried_and_maps_to_auth_required(self):
        calls = self._patch_urlopen([_http_error(401, body=b'{"message":"bad token"}')])

        with self.assertRaises(self.mod.AuthenticationRequired):
            self.provider._http_request(
                "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
            )

        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.slept, [])

    def test_exhausted_503_retries_raise_mapped_server_error(self):
        calls = self._patch_urlopen(
            [_http_error(503), _http_error(503), _http_error(503)]
        )

        with self.assertRaisesRegex(RuntimeError, "server error 503"):
            self.provider._http_request(
                "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
            )

        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.slept), 2)

    def test_exhausted_urlerror_retries_raise_runtime_error(self):
        calls = self._patch_urlopen(
            [
                urllib.error.URLError("reset"),
                urllib.error.URLError("reset"),
                urllib.error.URLError("reset"),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "request failed"):
            self.provider._http_request(
                "GET", "https://api.opensubtitles.com/api/v1/subtitles", {}
            )

        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.slept), 2)


class OpenSubtitlesComTmdbAndAlternativeTitleTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _provider(self, get_json):
        provider = self.mod.OpenSubtitlesComProvider()
        provider._http_post_json = lambda path, payload, headers, timeout=30: {
            "token": "jwt-token",
            "base_url": "api.opensubtitles.com",
            "status": 200,
        }
        provider._http_get_json = get_json
        return provider

    @staticmethod
    def _item(language="en", feature_type="Movie", feature_details=None):
        item = _subtitle_item(language=language, feature_type=feature_type)
        if feature_details is not None:
            item["attributes"]["feature_details"] = dict(feature_details)
        return item

    def test_movie_uses_tmdb_id_when_imdb_missing_and_awards_matches(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            return {
                "data": [
                    self._item(
                        language="en",
                        feature_type="Movie",
                        feature_details={
                            "feature_type": "Movie",
                            "movie_name": "Infernal Affairs",
                            "year": 2002,
                            "tmdb_id": 10775,
                        },
                    )
                ]
            }

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs"],
                "year": 2002,
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(calls), 1)
        self.assertIn(("tmdb_id", 10775), calls[0][1])
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("tmdb_id", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_episode_uses_parent_tmdb_id_when_imdb_missing(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            return {
                "data": [
                    self._item(
                        language="en",
                        feature_type="Episode",
                        feature_details={
                            "feature_type": "Episode",
                            "movie_name": "Infernal Affairs S01E02",
                            "season_number": 1,
                            "episode_number": 2,
                            "parent_tmdb_id": 68123,
                            "year": 2016,
                        },
                    )
                ]
            }

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "无间道",
                "alternative_series": ["Infernal Affairs"],
                "year": 2016,
                "season": 1,
                "episode": 2,
                "series_tmdb_id": "68123",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(calls), 1)
        self.assertIn(("parent_tmdb_id", 68123), calls[0][1])
        self.assertIn(("season_number", 1), calls[0][1])
        self.assertIn(("episode_number", 2), calls[0][1])
        self.assertEqual(len(results), 1)
        self.assertIn("series", results[0]["matches"])
        self.assertIn("series_tmdb_id", results[0]["matches"])

    def test_movie_falls_back_from_imdb_to_tmdb_then_alternative_title_feature_lookup(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            if path.endswith("/features"):
                if params == [("query", "infernal affairs")]:
                    return {
                        "data": [
                            {
                                "id": "338564",
                                "attributes": {
                                    "title": "Infernal Affairs",
                                    "year": 2002,
                                    "feature_type": "Movie",
                                },
                            }
                        ]
                    }
                return {"data": []}
            if ("id", 338564) in params:
                return {
                    "data": [
                        self._item(
                            language="en",
                            feature_type="Movie",
                            feature_details={
                                "feature_type": "Movie",
                                "movie_name": "Infernal Affairs",
                                "year": 2002,
                            },
                        )
                    ]
                }
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["無間道", "Infernal Affairs", "Unused Alias"],
                "year": 2002,
                "imdb_id": "tt0338564",
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(
            [(path.rsplit("/", 1)[-1], dict(params)) for path, params in calls],
            [
                ("subtitles", {"ai_translated": "exclude", "hearing_impaired": "exclude", "imdb_id": 338564, "languages": "en"}),
                ("subtitles", {"ai_translated": "exclude", "hearing_impaired": "exclude", "languages": "en", "tmdb_id": 10775}),
                ("features", {"query": "无间道"}),
                ("features", {"query": "infernal affairs"}),
                ("subtitles", {"ai_translated": "exclude", "hearing_impaired": "exclude", "id": 338564, "languages": "en"}),
            ],
        )
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_no_extra_calls_when_imdb_succeeds(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            return {
                "data": [
                    self._item(
                        language="en",
                        feature_type="Movie",
                        feature_details={
                            "feature_type": "Movie",
                            "movie_name": "Infernal Affairs",
                            "imdb_id": 338564,
                            "year": 2002,
                        },
                    )
                ]
            }

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs"],
                "year": 2002,
                "imdb_id": "tt0338564",
                "tmdb_id": "10775",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(calls), 1)
        self.assertIn(("imdb_id", 338564), calls[0][1])
        self.assertEqual(len(results), 1)
        self.assertIn("imdb_id", results[0]["matches"])

    def test_feature_lookup_rejects_wrong_year_or_conflicting_imdb_and_bounds_queries(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, params))
            return {
                "data": [
                    {
                        "id": "999",
                        "attributes": {
                            "title": "Infernal Affairs",
                            "year": 2020,
                            "feature_type": "Movie",
                            "imdb_id": 9999999,
                        },
                    }
                ]
            }

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": ["Infernal Affairs", "Alias 2", "Alias 3", "Alias 4", "Alias 5"],
                "year": 2002,
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(calls), self.mod.MAX_FEATURE_QUERIES)

    def test_episode_absolute_fallback_preserves_imdb_scope_after_empty_tmdb_fallback(self):
        calls = []

        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            calls.append((path, dict(params)))
            if path.endswith("/features"):
                return {"data": []}
            param_map = dict(params)
            if (
                param_map.get("parent_imdb_id") == 1224144
                and param_map.get("season_number") == 1
                and param_map.get("episode_number") == 64
            ):
                return {
                    "data": [
                        self._item(
                            language="en",
                            feature_type="Episode",
                            feature_details={
                                "feature_type": "Episode",
                                "parent_title": "Reborn",
                                "parent_imdb_id": 1224144,
                                "season_number": 1,
                                "episode_number": 64,
                                "year": 2006,
                            },
                        )
                    ]
                }
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Reborn",
                "season": 2,
                "episode": 13,
                "absolute_episode": 64,
                "year": 2006,
                "series_imdb_id": "tt1224144",
                "series_tmdb_id": "26614",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(results), 1)
        self.assertIn("series_imdb_id", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])
        subtitle_calls = [p for path, p in calls if path.endswith("/subtitles")]
        self.assertTrue(
            any(
                p.get("parent_imdb_id") == 1224144
                and p.get("season_number") == 1
                and p.get("episode_number") == 64
                for p in subtitle_calls
            )
        )

    def test_absolute_episode_fallback_preserves_resolved_numbering_for_archive_downloads(self):
        def get_json(path, params, headers, timeout=30):
            del headers, timeout
            if path.endswith("/features"):
                return {"data": []}
            param_map = dict(params)
            if (
                param_map.get("parent_imdb_id") == 1224144
                and param_map.get("season_number") == 1
                and param_map.get("episode_number") == 102
            ):
                return {
                    "data": [
                        self._item(
                            language="en",
                            feature_type="Episode",
                            feature_details={
                                "feature_type": "Episode",
                                "parent_title": "Reborn",
                                "parent_imdb_id": 1224144,
                                "season_number": 1,
                                "episode_number": 102,
                                "year": 2006,
                            },
                        )
                    ]
                }
            return {"data": []}

        provider = self._provider(get_json)
        results = provider.search(
            {
                "kind": "episode",
                "series": "Reborn",
                "season": 5,
                "episode": 1,
                "absolute_episode": 102,
                "year": 2006,
                "series_imdb_id": "tt1224144",
            },
            [{"alpha3": "eng", "alpha2": "en"}],
            {"username": "user", "password": "pass", "use_hash": False},
        )

        self.assertEqual(len(results), 1)
        payload = results[0]["provider_payload"]
        self.assertEqual(payload["season"], 5)
        self.assertEqual(payload["episode"], 1)
        self.assertEqual(payload["resolved_season"], 1)
        self.assertEqual(payload["resolved_episode"], 102)

        abs_zip = io.BytesIO()
        with zipfile.ZipFile(abs_zip, "w") as zf:
            zf.writestr("Reborn.S01E101.en.srt", b"ep101")
            zf.writestr("Reborn.S01E102.en.srt", b"ep102")
        self.assertEqual(
            self.mod._select_zip_member(abs_zip.getvalue(), payload),
            "Reborn.S01E102.en.srt",
        )

        seasonal_zip = io.BytesIO()
        with zipfile.ZipFile(seasonal_zip, "w") as zf:
            zf.writestr("Reborn.S05E01.en.srt", b"s05e01")
            zf.writestr("Reborn.S05E02.en.srt", b"s05e02")
        self.assertEqual(
            self.mod._select_zip_member(seasonal_zip.getvalue(), payload),
            "Reborn.S05E01.en.srt",
        )

        wrong_zip = io.BytesIO()
        with zipfile.ZipFile(wrong_zip, "w") as zf:
            zf.writestr("Reborn.S01E01.en.srt", b"wrong-ep")
            zf.writestr("Reborn.S01E103.en.srt", b"wrong-ep-2")
        with self.assertRaisesRegex(ValueError, "does not match requested episode"):
            self.mod._select_zip_member(wrong_zip.getvalue(), payload)

        rar_res = self.mod._download_payload(
            b"Rar!\x1a\x07\x00x",
            payload,
            "https://dl.opensubtitles.com/reborn.rar",
        )
        self.assertTrue(rar_res["select_member"])
        self.assertEqual(rar_res["season"], 5)
        self.assertEqual(rar_res["episode"], 1)

        seven_z_res = self.mod._download_payload(
            b"7z\xbc\xaf\x27\x1c\x00\x04x",
            payload,
            "https://dl.opensubtitles.com/reborn.7z",
        )
        self.assertTrue(seven_z_res["select_member"])
        self.assertEqual(seven_z_res["season"], 5)
        self.assertEqual(seven_z_res["episode"], 1)

        # Host select_archive_member callback matches either resolved (S01E102) or seasonal (S05E01).
        self.assertEqual(
            provider.select_archive_member(
                payload,
                {"alpha3": "eng", "forced": False},
                ["Reborn.S01E101.en.srt", "Reborn.S01E102.en.srt"],
                {},
            ),
            {"member": "Reborn.S01E102.en.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                payload,
                {"alpha3": "eng", "forced": False},
                ["Reborn.S05E01.en.srt", "Reborn.S05E02.en.srt"],
                {},
            ),
            {"member": "Reborn.S05E01.en.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                payload,
                {"alpha3": "eng", "forced": False},
                ["Reborn.S01E01.en.srt", "Reborn.S01E103.en.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                payload,
                {"alpha3": "eng", "forced": False},
                ["Reborn.S01E102.forced.en.srt"],
                {},
            ),
            {"member": None, "decision": "reject"},
        )
        self.assertEqual(
            provider.select_archive_member(
                {"season": 5, "episode": 1, "absolute_episode": 102},
                {"alpha3": "eng", "forced": True},
                ["Reborn.S01E102.forced.en.srt"],
                {},
            ),
            {"member": "Reborn.S01E102.forced.en.srt", "decision": "pin"},
        )

        negative_resolved = self.mod._download_payload(
            b"Rar!\x1a\x07\x00x",
            {"season": 5, "episode": 1, "resolved_season": -1, "resolved_episode": -2},
            "https://dl.opensubtitles.com/reborn.rar",
        )
        self.assertTrue(negative_resolved["select_member"])
        self.assertEqual(negative_resolved["season"], 5)
        self.assertEqual(negative_resolved["episode"], 1)

    def test_hardening_guards_redirects_urls_archives_and_malformed_json(self):
        # Redirect guard blocks credential leaks off opensubtitles.com and closes fp on malformed port
        guard = self.mod._OpenSubtitlesRedirectGuard()
        auth_req = self.mod.urllib.request.Request(
            "https://api.opensubtitles.com/api/v1/subtitles",
            headers={"Api-Key": "secret", "Authorization": "Bearer tok"},
        )
        with self.assertRaises(ValueError):
            guard.redirect_request(auth_req, None, 302, "Found", {}, "https://evil.example/steal")
        bad_port_fp = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            guard.redirect_request(auth_req, bad_port_fp, 302, "Found", {}, "https://api.opensubtitles.com:bad/x")
        self.assertTrue(bad_port_fp.closed)
        dl_req = self.mod.urllib.request.Request("https://dl.opensubtitles.com/sub.srt")
        redirected = guard.redirect_request(dl_req, None, 302, "Found", {}, "https://cdn.example.com/sub.srt")
        self.assertEqual(redirected.full_url, "https://cdn.example.com/sub.srt")
        bad_dl_fp = io.BytesIO(b"redirect")
        with self.assertRaises(ValueError):
            guard.redirect_request(dl_req, bad_dl_fp, 302, "Found", {}, "https://dl.opensubtitles.com:bad/sub.srt")
        self.assertTrue(bad_dl_fp.closed)
        with self.assertRaises(ValueError):
            self.mod._host_from_base_url("http://api.opensubtitles.com")
        with self.assertRaises(ValueError):
            self.mod._host_from_base_url("https://evil.example")
        with self.assertRaises(ValueError):
            self.mod._validate_download_link("file:///etc/passwd")

        # ZIP member selection excludes __MACOSX, hidden, forced, wrong episode; RAR/7z carry season
        rar_res = self.mod._download_payload(b"Rar!\x1a\x07\x00x", {"season": 3, "episode": 4}, "https://dl.opensubtitles.com/a.rar")
        self.assertEqual(rar_res["season"], 3)
        self.assertEqual(rar_res["episode"], 4)

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("__MACOSX/Show.S01E02.srt", b"x")
            zf.writestr("Show.S01E02.forced.srt", b"x")
            zf.writestr("Show.S01E01-E10/Show.S01E01.srt", b"x")
            zf.writestr("Show.S01E01-E10/Show.S01E02.srt", b"x")
        self.assertEqual(
            self.mod._select_zip_member(buf.getvalue(), {"season": 1, "episode": 2}),
            "Show.S01E01-E10/Show.S01E02.srt",
        )
        forced_only = io.BytesIO()
        with zipfile.ZipFile(forced_only, "w") as zf:
            zf.writestr("Show.S01E02.forced.srt", b"x")
        with self.assertRaises(ValueError):
            self.mod._select_zip_member(forced_only.getvalue(), {"season": 1, "episode": 2})

        # Malformed JSON / non-numeric feature_id / missing file_id do not crash
        with self.assertRaises(ValueError):
            self.mod._decode_json(b"[]")
        provider = self._provider(
            lambda path, params, headers, timeout=30: {
                "data": ["bad", {"id": "not-a-num", "attributes": {"title": "Dune", "year": 2021, "feature_type": "Movie"}}]
            }
        )
        self.assertIsNone(provider._search_title_id({"kind": "movie", "title": "Dune", "year": 2021}, {"username": "u", "password": "p"}))
        self.assertEqual(
            provider._results_from_response(
                {"kind": "movie", "title": "Dune"},
                [{"alpha3": "eng"}],
                {"data": ["bad", {"id": "1", "attributes": {"language": "en", "files": [{"file_name": "no-id.srt"}]}}]},
                {},
            ),
            [],
        )

    def test_imdb_matching_skips_episode_only_series_id_for_movies_and_handles_missing_ids(self):
        movie = {"kind": "movie", "title": "April", "year": 2025, "imdb_id": "tt31350080"}
        episode = {
            "kind": "episode",
            "series": "Show",
            "season": 1,
            "episode": 2,
            "series_imdb_id": "tt2560140",
            "imdb_id": "tt0000001",
        }

        self.assertTrue(self.mod.imdb_ids_match({"imdb_id": 31350080, "parent_imdb_id": None}, movie))
        self.assertTrue(self.mod.imdb_ids_match({"imdb_id": "tt31350080"}, movie))
        self.assertFalse(self.mod.imdb_ids_match({"imdb_id": 1234567, "parent_imdb_id": None}, movie))
        self.assertFalse(
            self.mod.imdb_ids_match(
                {"imdb_id": 1234567, "parent_imdb_id": 31350080},
                {**movie, "series_imdb_id": "tt31350080"},
            )
        )
        movie_no_id = {"kind": "movie", "title": "April", "year": 2025}
        self.assertFalse(self.mod.imdb_ids_match({"imdb_id": 31350080, "parent_imdb_id": 31350080}, movie_no_id))
        self.assertFalse(self.mod.imdb_ids_match({}, movie_no_id))

        # Movies must never match against parent_imdb_id / series_imdb_id in derive_matches either.
        movie_matches = self.mod.derive_matches(
            {**movie, "series_imdb_id": "tt2560140"},
            {},
            {"imdb_id": 9999999, "parent_imdb_id": 2560140, "year": 2020},
        )
        self.assertNotIn("imdb_id", movie_matches)
        self.assertNotIn("series_imdb_id", movie_matches)
        self.assertNotIn("year", movie_matches)
        # String tt-prefixed feature imdb_id also matches cleanly for movies.
        movie_tt_matches = self.mod.derive_matches(movie, {}, {"imdb_id": "tt31350080"})
        self.assertIn("imdb_id", movie_tt_matches)

        # Episodes match on parent series ID or own episode ID, never on missing/zero IDs.
        self.assertTrue(self.mod.imdb_ids_match({"parent_imdb_id": 2560140, "imdb_id": 9999999}, episode))
        self.assertTrue(self.mod.imdb_ids_match({"parent_imdb_id": "tt2560140", "imdb_id": 9999999}, episode))
        self.assertTrue(self.mod.imdb_ids_match({"parent_imdb_id": 1111111, "imdb_id": 1}, episode))
        ep_own_only = {"kind": "episode", "series": "Show", "season": 1, "episode": 2, "imdb_id": "tt0000001"}
        self.assertTrue(self.mod.imdb_ids_match({"parent_imdb_id": None, "imdb_id": 1}, ep_own_only))
        ep_no_ids = {"kind": "episode", "series": "Show", "season": 1, "episode": 2}
        self.assertFalse(self.mod.imdb_ids_match({"parent_imdb_id": None, "imdb_id": None}, ep_no_ids))
        self.assertFalse(self.mod.imdb_ids_match({}, ep_no_ids))
        self.assertFalse(self.mod.imdb_ids_match({"parent_imdb_id": 0, "imdb_id": 0}, {**ep_no_ids, "imdb_id": "0"}))
        ep_tt_matches = self.mod.derive_matches(episode, {}, {"parent_imdb_id": "tt2560140", "season_number": 1, "episode_number": 2})
        self.assertIn("series_imdb_id", ep_tt_matches)


if __name__ == "__main__":
    unittest.main()
