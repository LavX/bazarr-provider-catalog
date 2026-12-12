import base64
import hashlib
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "autotranslate"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "autotranslate_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeHostCallError(RuntimeError):
    def __init__(self, message, code="failed"):
        super().__init__(message)
        self.code = code


class _FakeHost:
    def __init__(self, granted=("host.translation.v1",), handler=None):
        self._granted = tuple(granted)
        self._handler = handler
        self.calls = []
        self.HostCallError = _FakeHostCallError

    def granted(self):
        return self._granted

    def call(self, capability, payload=None):
        self.calls.append((capability, dict(payload or {})))
        if self._handler is None:
            raise AssertionError("unexpected host.call")
        return self._handler(capability, dict(payload or {}))


MOVIE_VIDEO = {
    "kind": "movie",
    "original_path": "/media/movies/Inception (2010)/Inception.2010.mkv",
    "title": "Inception",
    "year": 2010,
    "imdb_id": "tt1375666",
    "tmdb_id": 27205,
}

EPISODE_VIDEO = {
    "kind": "episode",
    "original_path": "/media/tv/Example Show/Season 01/Example.Show.S01E02.mkv",
    "title": "Second Episode",
    "series": "Example Show",
    "year": 2024,
    "season": 1,
    "episode": 2,
    "imdb_id": "tt9999002",
    "series_imdb_id": "tt9999000",
    "tmdb_id": 12345,
    "tvdb_id": 67890,
}

BASE_CONFIG = {
    "source_priority": "external_first",
    "preferred_source_languages": "en",
    "allow_any_source_language": True,
    "verify_source_language": True,
    "hi_fallback": True,
    "included_codecs": "",
    "timeout": 600,
}


class AutoTranslateManifestTests(unittest.TestCase):
    def test_manifest_matches_schema_1_host_translation_contract(self):
        from sdk import cli as sdk_cli
        from sdk import released_hosts

        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["api_version"], "bazarr.provider-hub.v1")
        self.assertEqual(manifest["provider_id"], "autotranslate")
        self.assertEqual(manifest["entry_module"], "provider")
        self.assertEqual(manifest["entry_class"], "AutoTranslateProvider")
        self.assertTrue(manifest["host_translation"])
        self.assertEqual(manifest["supported_media"], ["movie", "episode"])
        self.assertEqual(manifest["dependencies"], {"requirements": []})
        self.assertEqual(manifest["secret_fields"], [])
        self.assertFalse(sdk_cli.SCHEMA_2_ONLY_FIELDS & set(manifest))
        self.assertFalse((PROVIDER_DIR / "wheels").exists())
        self.assertIn("por-BR", manifest["languages"])
        self.assertIn("spa-MX", manifest["languages"])
        self.assertIn("zho-TW", manifest["languages"])
        self.assertIn("hun", manifest["languages"])

        props = manifest["config_schema"]["properties"]
        self.assertEqual(
            set(props.keys()),
            {
                "source_priority",
                "preferred_source_languages",
                "allow_any_source_language",
                "verify_source_language",
                "hi_fallback",
                "included_codecs",
                "timeout",
            },
        )
        self.assertNotIn("ffprobe_path", props)
        self.assertNotIn("ffmpeg_path", props)
        self.assertEqual(
            props["source_priority"]["enum"],
            ["external_first", "embedded_first", "external_only", "embedded_only"],
        )
        self.assertEqual(props["source_priority"]["default"], "external_first")
        self.assertEqual(props["preferred_source_languages"]["default"], "en")
        self.assertTrue(props["allow_any_source_language"]["default"])
        self.assertTrue(props["verify_source_language"]["default"])
        self.assertTrue(props["hi_fallback"]["default"])
        self.assertEqual(props["included_codecs"]["default"], "")
        self.assertEqual(props["timeout"]["default"], 600)
        self.assertEqual(props["timeout"]["minimum"], 1)
        self.assertEqual(props["timeout"]["maximum"], 86400)

        self.assertEqual(released_hosts.released_host_errors([manifest]), [])

        catalog = sdk_cli.validate_catalog(ROOT)
        entry = next(
            item["manifest"]
            for item in catalog["providers"]
            if item["manifest"]["provider_id"] == "autotranslate"
        )
        self.assertEqual(entry["bundle_sha256"], manifest["bundle_sha256"])
        self.assertEqual(entry["files"], manifest["files"])


class AutoTranslateCapabilityAndAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_missing_bazarr_host_module_raises_configuration_error(self):
        provider = self.mod.AutoTranslateProvider()
        with mock.patch.dict(sys.modules, {"bazarr_host": None}):
            with self.assertRaises(self.mod.ConfigurationError):
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

    def test_incomplete_host_bridge_raises_configuration_error(self):
        broken_host = types.SimpleNamespace(granted=lambda: ("host.translation.v1",))
        provider = self.mod.AutoTranslateProvider(host_module=broken_host)
        with self.assertRaises(self.mod.ConfigurationError):
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

    def test_missing_host_translation_grant_raises_configuration_error(self):
        host = _FakeHost(granted=("host.captcha.v1",))
        provider = self.mod.AutoTranslateProvider(host_module=host)

        with self.assertRaises(self.mod.ConfigurationError) as search_ctx:
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
        self.assertIsInstance(search_ctx.exception, self.mod.ProviderError)

        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {
                        "kind": "external",
                        "video_path": MOVIE_VIDEO["original_path"],
                        "source_path": "/media/movies/Inception (2010)/Inception.2010.en.srt",
                    },
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )
        self.assertEqual(host.calls, [])

    def test_unavailable_host_call_errors_map_to_configuration_error(self):
        for code in ("denied", "refused", "unauthorized", "unavailable"):
            with self.subTest(code=code):
                host = _FakeHost(
                    handler=lambda _cap, _payload, c=code: (_ for _ in ()).throw(
                        _FakeHostCallError("capability not available", code=c)
                    )
                )
                provider = self.mod.AutoTranslateProvider(host_module=host)
                with self.assertRaises(self.mod.ConfigurationError):
                    provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

    def test_failed_and_timeout_host_call_errors_map_to_provider_error(self):
        for code in ("failed", "timeout", "unsupported"):
            with self.subTest(code=code):
                host = _FakeHost(
                    handler=lambda _cap, _payload, c=code: (_ for _ in ()).throw(
                        _FakeHostCallError("host call failed", code=c)
                    )
                )
                provider = self.mod.AutoTranslateProvider(host_module=host)
                with self.assertRaises(self.mod.ProviderError) as ctx:
                    provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
                self.assertNotIsInstance(ctx.exception, self.mod.ConfigurationError)

    def test_non_dict_host_response_raises_provider_error(self):
        host = _FakeHost(handler=lambda _cap, _payload: ["unexpected"])
        provider = self.mod.AutoTranslateProvider(host_module=host)
        with self.assertRaises(self.mod.ProviderError):
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

    def test_availability_false_returns_empty_without_discovering_sources(self):
        host = _FakeHost(
            handler=lambda _cap, _payload: {
                "available": False,
                "reason": "No translator configured",
            }
        )
        provider = self.mod.AutoTranslateProvider(host_module=host)

        results = provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

        self.assertEqual(results, [])
        self.assertEqual(host.calls, [("host.translation.v1", {"op": "availability"})])

    def test_sys_modules_bazarr_host_bridge_works_when_injected(self):
        def handler(cap, payload):
            if payload["op"] == "availability":
                return {"available": True, "reason": None}
            if payload["op"] == "discover_sources":
                return {"candidates": []}
            raise AssertionError(f"unexpected op {payload['op']} on {cap}")

        fake_mod = types.ModuleType("bazarr_host")
        fake_mod.HostCallError = _FakeHostCallError
        fake_mod.granted = lambda: ("host.translation.v1",)
        fake_mod.call = handler

        provider = self.mod.AutoTranslateProvider()
        with mock.patch.dict(sys.modules, {"bazarr_host": fake_mod}):
            results = provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
        self.assertEqual(results, [])


class AutoTranslateSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_discovers_external_and_embedded_candidates_with_exact_ids_and_flags(self):
        def handler(_cap, payload):
            op = payload["op"]
            if op == "availability":
                return {"available": True, "reason": None}
            if op == "discover_sources":
                return {
                    "candidates": [
                        {
                            "kind": "external",
                            "video_path": EPISODE_VIDEO["original_path"],
                            "source_path": "/media/tv/Example Show/Season 01/Example.Show.S01E02.en.srt",
                            "stream_index": None,
                            "codec": None,
                            "declared_lang": "en",
                            "detected_lang": "en",
                            "effective_lang": "en",
                            "hi": False,
                            "ext_or_codec": ".srt",
                            "display_name": "Example.Show.S01E02.en.srt",
                        },
                        {
                            "kind": "embedded",
                            "video_path": EPISODE_VIDEO["original_path"],
                            "source_path": None,
                            "stream_index": 2,
                            "codec": "subrip",
                            "declared_lang": "eng",
                            "detected_lang": None,
                            "effective_lang": None,
                            "hi": False,
                            "ext_or_codec": "subrip",
                            "display_name": "Example.Show.S01E02.mkv (embedded #2: eng, subrip)",
                        },
                    ]
                }
            raise AssertionError(f"unexpected op: {op}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        results = provider.search(
            EPISODE_VIDEO,
            [{"alpha3": "hun", "alpha2": "hu", "basename": "hu", "hi": False, "forced": False}],
            {
                **BASE_CONFIG,
                "source_priority": "embedded_first",
                "preferred_source_languages": "en, de",
                "allow_any_source_language": False,
                "verify_source_language": True,
                "hi_fallback": False,
                "included_codecs": "subrip, ass",
            },
        )

        self.assertEqual(len(results), 2)
        self.assertEqual(len(host.calls), 2)
        discover_req = host.calls[1][1]
        self.assertEqual(discover_req["op"], "discover_sources")
        self.assertEqual(discover_req["video_path"], EPISODE_VIDEO["original_path"])
        self.assertEqual(
            discover_req["target_language"],
            {"alpha3": "hun", "hi": False, "forced": False},
        )
        self.assertEqual(discover_req["source_priority"], "embedded_first")
        self.assertEqual(discover_req["preferred_source_languages"], ["en", "de"])
        self.assertFalse(discover_req["allow_any_source_language"])
        self.assertTrue(discover_req["verify_source_language"])
        self.assertFalse(discover_req["hi_fallback"])
        self.assertEqual(discover_req["included_codecs"], ["subrip", "ass"])
        self.assertNotIn("ffprobe_path", discover_req)

        ext_sub, emb_sub = results
        self.assertEqual(ext_sub["provider"], "autotranslate")
        self.assertEqual(
            ext_sub["id"],
            "file:/media/tv/Example Show/Season 01/Example.Show.S01E02.en.srt:hu",
        )
        self.assertEqual(
            f"{ext_sub['provider']}:{ext_sub['id']}",
            "autotranslate:file:/media/tv/Example Show/Season 01/Example.Show.S01E02.en.srt:hu",
        )
        self.assertTrue(ext_sub["ai_translated"])
        self.assertTrue(ext_sub["hearing_impaired_verifiable"])
        self.assertFalse(ext_sub["hash_verifiable"])
        self.assertFalse(ext_sub["hearing_impaired"])
        self.assertEqual(ext_sub["matches"], ["hash"])
        self.assertEqual(ext_sub["uploader"], "Bazarr+ Auto Translate")
        self.assertEqual(ext_sub["page_link"], EPISODE_VIDEO["original_path"])
        self.assertEqual(
            ext_sub["release_info"],
            "Auto-translated from en: Example.Show.S01E02.en.srt",
        )
        self.assertEqual(ext_sub["filename"], "Example.Show.S01E02.hun.srt")
        self.assertEqual(ext_sub["provider_payload"]["video"]["series"], "Example Show")
        self.assertEqual(ext_sub["provider_payload"]["video"]["season"], 1)
        self.assertEqual(ext_sub["provider_payload"]["video"]["episode"], 2)

        self.assertEqual(
            emb_sub["id"],
            f"embedded:{EPISODE_VIDEO['original_path']}:2:hu",
        )
        self.assertEqual(
            f"{emb_sub['provider']}:{emb_sub['id']}",
            f"autotranslate:embedded:{EPISODE_VIDEO['original_path']}:2:hu",
        )
        self.assertEqual(
            emb_sub["release_info"],
            "Auto-translated from und: Example.Show.S01E02.mkv (embedded #2: eng, subrip)",
        )
        self.assertEqual(emb_sub["provider_payload"]["candidate"]["stream_index"], 2)

    def test_search_sets_hearing_impaired_match_and_regional_language_id(self):
        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                return {
                    "candidates": [
                        {
                            "kind": "external",
                            "video_path": MOVIE_VIDEO["original_path"],
                            "source_path": "/media/movies/Inception (2010)/Inception.2010.en.srt",
                            "effective_lang": "en",
                            "display_name": "Inception.2010.en.srt",
                        }
                    ]
                }
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        results = provider.search(
            MOVIE_VIDEO,
            [{"alpha3": "por", "country_alpha2": "BR", "hi": True, "forced": False}],
            BASE_CONFIG,
        )

        self.assertEqual(len(results), 1)
        sub = results[0]
        self.assertTrue(sub["hearing_impaired"])
        self.assertTrue(sub["hearing_impaired_verifiable"])
        self.assertFalse(sub["hash_verifiable"])
        self.assertTrue(sub["ai_translated"])
        self.assertEqual(sub["matches"], ["hash", "hearing_impaired"])
        self.assertEqual(
            sub["id"],
            "file:/media/movies/Inception (2010)/Inception.2010.en.srt:pt-BR",
        )
        self.assertEqual(sub["filename"], "Inception.2010.por-BR.hi.srt")
        self.assertEqual(
            host.calls[1][1]["target_language"],
            {"alpha3": "por", "country_alpha2": "BR", "hi": True, "forced": False},
        )

    def test_search_skips_forced_languages_and_deduplicates_targets(self):
        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                return {"candidates": []}
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        # Forced-only search makes zero host calls
        self.assertEqual(
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun", "forced": True}], BASE_CONFIG),
            [],
        )
        self.assertEqual(host.calls, [])

        # Duplicate languages (including bibliographic alias fre == fra) collapse into one discover call
        provider.search(
            MOVIE_VIDEO,
            [
                {"alpha3": "hun", "forced": True},
                {"alpha3": "fre", "hi": False, "forced": False},
                {"alpha3": "fra", "hi": False, "forced": False},
                {"alpha3": "srp", "script": "cyrl", "hi": False, "forced": False},
            ],
            BASE_CONFIG,
        )
        discover_calls = [payload for _cap, payload in host.calls if payload["op"] == "discover_sources"]
        self.assertEqual(len(discover_calls), 2)
        self.assertEqual(discover_calls[0]["target_language"], {"alpha3": "fra", "hi": False, "forced": False})
        self.assertEqual(
            discover_calls[1]["target_language"],
            {"alpha3": "srp", "script": "Cyrl", "hi": False, "forced": False},
        )

    def test_search_returns_empty_for_unsupported_kind_or_missing_path(self):
        host = _FakeHost()
        provider = self.mod.AutoTranslateProvider(host_module=host)

        self.assertEqual(
            provider.search({"kind": "music", "original_path": "/a.mp3"}, [{"alpha3": "hun"}], BASE_CONFIG),
            [],
        )
        self.assertEqual(
            provider.search({"kind": "movie", "title": "No Path"}, [{"alpha3": "hun"}], BASE_CONFIG),
            [],
        )
        self.assertEqual(host.calls, [])

    def test_search_returns_empty_when_host_reports_missing_video_file(self):
        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                raise _FakeHostCallError(
                    "video_path must point to an existing file.",
                    code="invalid",
                )
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        self.assertEqual(provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG), [])

    def test_search_still_raises_provider_error_on_other_invalid_discover_errors(self):
        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                raise _FakeHostCallError("source_priority is invalid.", code="invalid")
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        with self.assertRaises(self.mod.ProviderError) as ctx:
            provider.search(
                MOVIE_VIDEO,
                [{"alpha3": "hun"}],
                {**BASE_CONFIG, "source_priority": "bogus"},
            )
        self.assertNotIsInstance(ctx.exception, self.mod.ConfigurationError)

    def test_search_preserves_explicit_empty_preferred_languages_and_episode_title_fallback(self):
        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                return {
                    "candidates": [
                        {
                            "kind": "external",
                            "video_path": "/media/tv/Show/S01E01.mkv",
                            "source_path": "/media/tv/Show/S01E01.en.srt",
                            "effective_lang": "en",
                            "display_name": "S01E01.en.srt",
                        }
                    ]
                }
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider = self.mod.AutoTranslateProvider(host_module=host)

        video = {
            "kind": "episode",
            "original_path": "/media/tv/Show/S01E01.mkv",
            "series": "Show",
            "season": 1,
            "episode": 1,
            "episode_title": "Pilot",
        }
        results = provider.search(
            video,
            [{"alpha3": "hun"}],
            {"preferred_source_languages": "", "allow_any_source_language": "false"},
        )
        self.assertEqual(host.calls[1][1]["preferred_source_languages"], [])
        self.assertFalse(host.calls[1][1]["allow_any_source_language"])
        self.assertEqual(results[0]["provider_payload"]["video"]["title"], "Pilot")


class AutoTranslateDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _search_one(self, host, video=EPISODE_VIDEO, lang=None):
        provider = self.mod.AutoTranslateProvider(host_module=host)
        results = provider.search(
            video,
            [lang or {"alpha3": "hun", "alpha2": "hu", "basename": "hu", "hi": False, "forced": False}],
            BASE_CONFIG,
        )
        self.assertEqual(len(results), 1)
        return provider, results[0]

    def test_download_translates_external_candidate_and_returns_valid_srt_payload(self):
        large_srt = (
            "1\n00:00:01,000 --> 00:00:03,000\n" + ("Hosszu magyar sor " * 4000) + "\n"
        ).encode("utf-8")
        self.assertGreater(len(large_srt), 64 * 1024)

        def handler(_cap, payload):
            op = payload["op"]
            if op == "availability":
                return {"available": True}
            if op == "discover_sources":
                return {
                    "candidates": [
                        {
                            "kind": "external",
                            "video_path": EPISODE_VIDEO["original_path"],
                            "source_path": "/media/tv/Example Show/Season 01/Example.Show.S01E02.en.srt",
                            "stream_index": None,
                            "codec": None,
                            "declared_lang": "en",
                            "detected_lang": "en",
                            "effective_lang": "en",
                            "hi": False,
                            "ext_or_codec": ".srt",
                            "display_name": "Example.Show.S01E02.en.srt",
                        }
                    ]
                }
            if op == "translate_candidate":
                return {
                    "srt_b64": base64.b64encode(large_srt).decode("ascii"),
                    "engine_name": "OpenRouter",
                }
            raise AssertionError(f"unexpected op: {op}")

        host = _FakeHost(handler=handler)
        provider, candidate = self._search_one(host)

        download_config = {
            **BASE_CONFIG,
            "preferred_source_languages": ["en", "de"],
            "allow_any_source_language": False,
            "verify_source_language": False,
            "timeout": 900,
        }
        content = provider.download(
            candidate["provider_payload"],
            {"alpha3": "hun", "hi": False, "forced": False},
            download_config,
        )

        translate_req = host.calls[-1][1]
        self.assertEqual(translate_req["op"], "translate_candidate")
        self.assertEqual(
            translate_req["candidate"]["source_path"],
            "/media/tv/Example Show/Season 01/Example.Show.S01E02.en.srt",
        )
        self.assertEqual(translate_req["video"]["series"], EPISODE_VIDEO["series"])
        self.assertEqual(translate_req["video"]["season"], 1)
        self.assertEqual(translate_req["video"]["episode"], 2)
        self.assertEqual(translate_req["video"]["series_imdb_id"], "tt9999000")
        self.assertEqual(
            translate_req["target_language"],
            {"alpha3": "hun", "hi": False, "forced": False},
        )
        self.assertEqual(translate_req["preferred_source_languages"], ["en", "de"])
        self.assertFalse(translate_req["allow_any_source_language"])
        self.assertFalse(translate_req["verify_source_language"])
        self.assertEqual(translate_req["timeout"], 900)
        self.assertNotIn("ffmpeg_path", translate_req)

        self.assertFalse(content["empty"])
        self.assertEqual(content["format"], "srt")
        self.assertEqual(content["encoding"], "utf-8")
        self.assertEqual(content["content_type"], "application/x-subrip")
        decoded = base64.b64decode(content["content_b64"].encode("ascii"), validate=True)
        self.assertEqual(decoded, large_srt)
        self.assertEqual(hashlib.sha256(decoded).hexdigest(), content["content_sha256"])

    def test_download_handles_embedded_candidate_fallback_language_and_timeout_clamping(self):
        srt_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nSzia vilag\n"

        def handler(_cap, payload):
            if payload["op"] == "availability":
                return {"available": True}
            if payload["op"] == "discover_sources":
                return {
                    "candidates": [
                        {
                            "kind": "embedded",
                            "video_path": MOVIE_VIDEO["original_path"],
                            "source_path": None,
                            "stream_index": 0,
                            "codec": "subrip",
                            "declared_lang": "en",
                            "effective_lang": "en",
                            "hi": False,
                            "ext_or_codec": "subrip",
                            "display_name": "Inception.2010.mkv (embedded #0: en, subrip)",
                        }
                    ]
                }
            if payload["op"] == "translate_candidate":
                return {
                    "srt_b64": base64.b64encode(srt_bytes).decode("ascii"),
                    "engine_name": "Gemini",
                }
            raise AssertionError(f"unexpected op: {payload['op']}")

        host = _FakeHost(handler=handler)
        provider, candidate = self._search_one(host, video=MOVIE_VIDEO)

        # Empty language dict falls back to provider_payload["target_language"], timeout > 86400 clamps to 86400
        result = provider.download(
            candidate["provider_payload"],
            {},
            {**BASE_CONFIG, "timeout": 999999},
        )
        self.assertFalse(result["empty"])
        translate_req = host.calls[-1][1]
        self.assertEqual(translate_req["candidate"]["stream_index"], 0)
        self.assertEqual(translate_req["target_language"], {"alpha3": "hun", "hi": False, "forced": False})
        self.assertEqual(translate_req["timeout"], 86400)

        # Boolean timeout falls back to default 600
        provider.download(candidate["provider_payload"], {}, {**BASE_CONFIG, "timeout": True})
        self.assertEqual(host.calls[-1][1]["timeout"], 600)

    def test_download_returns_empty_payload_when_host_returns_empty_or_blank(self):
        responses = [
            {"empty": True},
            {"srt_b64": ""},
            {"srt_b64": base64.b64encode(b"").decode("ascii")},
        ]
        for host_reply in responses:
            with self.subTest(host_reply=host_reply):
                host = _FakeHost(handler=lambda _cap, _payload, r=host_reply: r)
                provider = self.mod.AutoTranslateProvider(host_module=host)
                result = provider.download(
                    {
                        "provider": "autotranslate",
                        "candidate": {
                            "kind": "embedded",
                            "video_path": MOVIE_VIDEO["original_path"],
                            "stream_index": 1,
                        },
                    },
                    {"alpha3": "hun"},
                    BASE_CONFIG,
                )
                self.assertEqual(result, {"empty": True})

    def test_download_rejects_invalid_payloads_and_malformed_host_b64(self):
        host = _FakeHost(handler=lambda _cap, _payload: {"srt_b64": "not!valid!base64"})
        provider = self.mod.AutoTranslateProvider(host_module=host)

        with self.assertRaises(ValueError):
            provider.download({"provider": "other", "candidate": {}}, {"alpha3": "hun"}, BASE_CONFIG)

        with self.assertRaises(ValueError):
            provider.download({"provider": "autotranslate"}, {"alpha3": "hun"}, BASE_CONFIG)

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {"kind": "external", "video_path": "/a.mkv"},
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {"kind": "embedded", "video_path": "/a.mkv", "stream_index": -1},
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {"kind": "embedded", "video_path": "/a.mkv", "stream_index": True},
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {
                        "kind": "external",
                        "video_path": "/a.mkv",
                        "source_path": "/a.en.srt",
                    },
                },
                {},
                BASE_CONFIG,
            )

        with self.assertRaises(self.mod.ProviderError):
            provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {
                        "kind": "external",
                        "video_path": "/a.mkv",
                        "source_path": "/a.en.srt",
                    },
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )

        non_str_host = _FakeHost(handler=lambda _cap, _payload: {"srt_b64": 12345})
        non_str_provider = self.mod.AutoTranslateProvider(host_module=non_str_host)
        with self.assertRaises(self.mod.ProviderError):
            non_str_provider.download(
                {
                    "provider": "autotranslate",
                    "candidate": {
                        "kind": "external",
                        "video_path": "/a.mkv",
                        "source_path": "/a.en.srt",
                    },
                },
                {"alpha3": "hun"},
                BASE_CONFIG,
            )

    def test_download_maps_host_call_errors(self):
        denied_host = _FakeHost(
            handler=lambda _cap, _payload: (_ for _ in ()).throw(
                _FakeHostCallError("trust revoked", code="denied")
            )
        )
        provider = self.mod.AutoTranslateProvider(host_module=denied_host)
        payload = {
            "provider": "autotranslate",
            "candidate": {
                "kind": "external",
                "video_path": "/a.mkv",
                "source_path": "/a.en.srt",
            },
        }
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(payload, {"alpha3": "hun"}, BASE_CONFIG)

        timeout_host = _FakeHost(
            handler=lambda _cap, _payload: (_ for _ in ()).throw(
                _FakeHostCallError("The request ran out of time.", code="timeout")
            )
        )
        timeout_provider = self.mod.AutoTranslateProvider(host_module=timeout_host)
        with self.assertRaises(self.mod.ProviderError) as ctx:
            timeout_provider.download(payload, {"alpha3": "hun"}, BASE_CONFIG)
        self.assertNotIsInstance(ctx.exception, self.mod.ConfigurationError)


if __name__ == "__main__":
    unittest.main()
