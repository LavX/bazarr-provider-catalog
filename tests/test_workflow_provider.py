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
PROVIDER_DIR = ROOT / "providers" / "workflow_provider"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "workflow_provider_module", PROVIDER_DIR / "provider.py"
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
    """Strict two-argument stand-in matching Provider Hub's bazarr_host bridge."""

    def __init__(self, granted=("host.plugins.v1",), handler=None):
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
    "audio_languages": [{"alpha3": "eng"}],
    "subtitle_languages": [],
    "media_ids": {"radarrId": 42, "sonarrSeriesId": None, "sonarrEpisodeId": None},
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
    "audio_languages": [{"alpha3": "eng"}],
    "subtitle_languages": [{"alpha3": "eng", "hi": False, "forced": False}],
    "media_ids": {"radarrId": None, "sonarrSeriesId": 7, "sonarrEpisodeId": 99},
}

BASE_CONFIG = {
    "workflow_ids": "",
    "timeout": 1800,
    "allow_upgrades": False,
}


class WorkflowProviderManifestTests(unittest.TestCase):
    def test_manifest_matches_schema_1_fallback_contract(self):
        from sdk import cli as sdk_cli
        from sdk import released_hosts

        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        autotranslate = json.loads(
            (ROOT / "providers" / "autotranslate" / "provider.json").read_text(encoding="utf-8")
        )

        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["api_version"], "bazarr.provider-hub.v1")
        self.assertEqual(manifest["provider_id"], "workflow_provider")
        self.assertEqual(manifest["name"], "Workflow Provider")
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(manifest["entry_module"], "provider")
        self.assertEqual(manifest["entry_class"], "WorkflowProvider")
        self.assertTrue(manifest["host_workflow"])
        self.assertTrue(manifest["generated_subtitle"])
        self.assertTrue(manifest["skip_auto_translate"])
        self.assertEqual(manifest["provider_tier"], "fallback")
        self.assertEqual(manifest["default_priority_offset"], 1400)
        self.assertEqual(manifest["supported_media"], ["movie", "episode"])
        self.assertEqual(manifest["secret_fields"], [])
        self.assertEqual(manifest["dependencies"], {"requirements": []})
        self.assertFalse(sdk_cli.SCHEMA_2_ONLY_FIELDS & set(manifest))
        self.assertNotIn("requires", manifest)
        self.assertEqual(manifest["requires_provides"], ["workflow.v1"])
        self.assertEqual(manifest["requires_option_slot"], "fallback_workflow")
        self.assertFalse((PROVIDER_DIR / "wheels").exists())
        self.assertEqual(manifest["languages"], autotranslate["languages"])

        props = manifest["config_schema"]["properties"]
        self.assertEqual(set(props.keys()), {"workflow_ids", "timeout", "allow_upgrades"})
        self.assertEqual(manifest["config_schema"]["required"], [])
        self.assertEqual(props["workflow_ids"]["type"], "string")
        self.assertEqual(props["workflow_ids"]["default"], "")
        self.assertEqual(props["timeout"]["type"], "integer")
        self.assertEqual(props["timeout"]["default"], 1800)
        self.assertEqual(props["timeout"]["minimum"], 60)
        self.assertEqual(props["timeout"]["maximum"], 86400)
        self.assertEqual(props["allow_upgrades"]["type"], "boolean")
        self.assertFalse(props["allow_upgrades"]["default"])

        self.assertEqual(released_hosts.released_host_errors([manifest]), [])

        catalog = sdk_cli.validate_catalog(ROOT)
        entry = next(
            item["manifest"]
            for item in catalog["providers"]
            if item["manifest"]["provider_id"] == "workflow_provider"
        )
        self.assertEqual(entry["bundle_sha256"], manifest["bundle_sha256"])
        self.assertEqual(entry["files"], manifest["files"])


class WorkflowProviderCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.payload = {
            "provider": "workflow_provider",
            "workflow_plugin_id": "workflow",
            "workflow_id": "transcribe_repair",
            "target_language": {"alpha3": "hun", "hi": False, "forced": False},
        }

    def test_missing_bazarr_host_returns_empty_on_search_and_raises_on_download(self):
        provider = self.mod.WorkflowProvider()
        with mock.patch.dict(sys.modules, {"bazarr_host": None}):
            with self.assertLogs(self.mod.logger, level="WARNING"):
                self.assertEqual(
                    provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                    [],
                )
            with self.assertRaises(self.mod.ConfigurationError):
                provider.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)

    def test_incomplete_host_bridge_returns_empty_on_search_and_raises_on_download(self):
        broken = types.SimpleNamespace(granted=lambda: ("host.plugins.v1",))
        provider = self.mod.WorkflowProvider(host_module=broken)
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)

    def test_missing_host_plugins_grant_returns_empty_without_calling_host(self):
        host = _FakeHost(granted=("host.translation.v1",))
        provider = self.mod.WorkflowProvider(host_module=host)
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)
        self.assertEqual(host.calls, [])

    def test_unavailable_or_denied_list_call_returns_empty_and_logs(self):
        for code in ("denied", "refused", "unauthorized", "unavailable"):
            with self.subTest(code=code):
                host = _FakeHost(
                    handler=lambda _cap, _payload, c=code: (_ for _ in ()).throw(
                        _FakeHostCallError("blocked", code=c)
                    )
                )
                provider = self.mod.WorkflowProvider(host_module=host)
                with self.assertLogs(self.mod.logger, level="WARNING"):
                    self.assertEqual(
                        provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                        [],
                    )

    def test_skippable_match_error_skips_only_affected_plugin(self):
        for code in ("denied", "unavailable", "not_found"):
            with self.subTest(code=code):
                def handler(_cap, payload, c=code):
                    if payload["op"] == "list":
                        return {"plugins": [{"id": "wf_bad"}, {"id": "wf_good"}]}
                    if payload["plugin_id"] == "wf_bad":
                        raise _FakeHostCallError("not active", code=c)
                    return {
                        "candidates": [
                            {"workflow_id": "clean", "language": "hun"}
                        ]
                    }

                host = _FakeHost(handler=handler)
                provider = self.mod.WorkflowProvider(host_module=host)
                with self.assertLogs(self.mod.logger, level="WARNING"):
                    results = provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["provider_payload"]["workflow_plugin_id"], "wf_good")

    def test_failed_and_timeout_errors_raise_provider_error_on_search(self):
        for code in ("failed", "timeout", "cancelled"):
            with self.subTest(code=code):
                host = _FakeHost(
                    handler=lambda _cap, _payload, c=code: (_ for _ in ()).throw(
                        _FakeHostCallError("boom", code=c)
                    )
                )
                provider = self.mod.WorkflowProvider(host_module=host)
                with self.assertRaises(self.mod.ProviderError) as ctx:
                    provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
                self.assertNotIsInstance(ctx.exception, self.mod.ConfigurationError)

    def test_non_dict_host_response_raises_provider_error(self):
        host = _FakeHost(handler=lambda _cap, _payload: ["bad"])
        provider = self.mod.WorkflowProvider(host_module=host)
        with self.assertRaises(self.mod.ProviderError):
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)

    def test_sys_modules_bazarr_host_bridge_works(self):
        fake_mod = types.ModuleType("bazarr_host")
        fake_mod.HostCallError = _FakeHostCallError
        fake_mod.granted = lambda: ("host.plugins.v1",)
        fake_mod.call = lambda _cap, _payload: {"plugins": []}
        provider = self.mod.WorkflowProvider()
        with mock.patch.dict(sys.modules, {"bazarr_host": fake_mod}):
            self.assertEqual(
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )


class WorkflowProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_metadata_only_search_never_calls_run_or_leaks_paths(self):
        def handler(_cap, payload):
            if payload["op"] == "list":
                self.assertEqual(payload, {"op": "list", "provides": "workflow.v1"})
                return {"plugins": [{"id": "workflow", "provides": ["workflow.v1"]}]}
            self.assertEqual(payload["op"], "call")
            self.assertEqual(payload["plugin_id"], "workflow")
            self.assertEqual(payload["target_op"], "match")
            self.assertEqual(payload["timeout"], 15)
            req = payload["request"]
            self.assertNotIn("video_path", req)
            self.assertNotIn("target", req)
            self.assertNotIn("original_path", req["video"])
            self.assertNotIn("path", req["video"])
            self.assertNotIn("name", req["video"])
            self.assertEqual(req["video"]["kind"], "episode")
            self.assertEqual(req["video"]["series"], "Example Show")
            self.assertEqual(req["video"]["media_ids"], {"sonarrSeriesId": 7, "sonarrEpisodeId": 99})
            self.assertEqual(req["config"], {"workflow_ids": [], "allow_upgrades": False})
            self.assertEqual(req["provider_config"], {"workflow_ids": [], "allow_upgrades": False})
            return {
                "candidates": [
                    {
                        "workflow_id": "workflow:transcribe_repair_translate",
                        "name": "Transcribe and Translate",
                        "steps_summary": "Transcribe (auto) -> AI Repair -> Translate (hun)",
                        "language": {"alpha3": "hun", "hi": False, "forced": False},
                        "ai_translated": True,
                    },
                    {
                        "workflow_id": "clean_hi",
                        "name": "Clean HI",
                        "language": "eng",
                        "hi": True,
                        "forced": False,
                        "ai_translated": False,
                        "format": "ass",
                    },
                    {
                        "workflow_id": "forced_only",
                        "language": "hun:forced",
                        "release_info": "Workflow: Forced cleanup",
                    },
                    {
                        "workflow_id": "unrequested",
                        "language": "fra",
                    },
                ]
            }

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        results = provider.search(
            EPISODE_VIDEO,
            [
                {"alpha3": "hun", "alpha2": "hu", "hi": False, "forced": False},
                {"alpha3": "hun", "alpha2": "hu", "hi": False, "forced": False},
                {"alpha3": "eng", "alpha2": "en", "hi": True, "forced": False},
                {"alpha3": "hun", "alpha2": "hu", "hi": False, "forced": True},
            ],
            BASE_CONFIG,
        )

        self.assertEqual(len(host.calls), 2)
        self.assertTrue(
            all(call[1].get("target_op") != "run" for call in host.calls)
        )
        self.assertEqual(len(results), 3)

        expected_hash = hashlib.sha256(
            EPISODE_VIDEO["original_path"].encode("utf-8")
        ).hexdigest()[:16]

        first, second, third = results
        self.assertEqual(first["provider"], "workflow_provider")
        self.assertEqual(
            first["id"], f"workflow:transcribe_repair_translate:{expected_hash}:hu"
        )
        self.assertEqual(
            first["release_info"],
            "Workflow: Transcribe (auto) -> AI Repair -> Translate (hun)",
        )
        self.assertEqual(first["filename"], "Example.Show.S01E02.hun.srt")
        self.assertEqual(first["matches"], ["hash"])
        self.assertTrue(first["ai_translated"])
        self.assertFalse(first["hearing_impaired"])
        self.assertTrue(first["hearing_impaired_verifiable"])
        self.assertFalse(first["hash_verifiable"])
        self.assertEqual(first["uploader"], "Bazarr+ Workflow Provider")
        self.assertNotIn("video_path", first["provider_payload"])
        self.assertEqual(
            first["provider_payload"],
            {
                "provider": "workflow_provider",
                "schema": 1,
                "workflow_plugin_id": "workflow",
                "workflow_id": "transcribe_repair_translate",
                "target_language": {"alpha3": "hun", "alpha2": "hu", "hi": False, "forced": False},
                "hi": False,
                "forced": False,
            },
        )

        self.assertEqual(second["id"], f"workflow:clean_hi:{expected_hash}:en:hi")
        self.assertEqual(second["release_info"], "Workflow: Clean HI")
        self.assertEqual(second["filename"], "Example.Show.S01E02.eng.hi.ass")
        self.assertEqual(second["matches"], ["hash", "hearing_impaired"])
        self.assertTrue(second["hearing_impaired"])
        self.assertFalse(second["ai_translated"])

        self.assertEqual(third["id"], f"workflow:forced_only:{expected_hash}:hu:forced")
        self.assertEqual(third["release_info"], "Workflow: Forced cleanup")
        self.assertEqual(third["filename"], "Example.Show.S01E02.hun.forced.srt")
        self.assertTrue(third["language"]["forced"])
        self.assertTrue(third["provider_payload"]["forced"])

    def test_search_handles_unsupported_media_empty_languages_and_pathless_video(self):
        host = _FakeHost(
            handler=lambda _cap, payload: (
                {"plugins": [{"id": "workflow"}]}
                if payload["op"] == "list"
                else {"candidates": [{"workflow_id": "wf1"}]}
            )
        )
        provider = self.mod.WorkflowProvider(host_module=host)

        self.assertEqual(
            provider.search({"kind": "music"}, [{"alpha3": "eng"}], BASE_CONFIG),
            [],
        )
        self.assertEqual(provider.search(MOVIE_VIDEO, [], BASE_CONFIG), [])
        self.assertEqual(host.calls, [])

        results = provider.search(
            {"kind": "movie", "title": "Mr. Nobody", "year": 2009},
            [{"alpha3": "eng"}],
            BASE_CONFIG,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["filename"], "Mr. Nobody.eng.srt")
        self.assertEqual(results[0]["release_info"], "Workflow: wf1")

    def test_search_supports_languages_list_and_skips_self_and_duplicates(self):
        def handler(_cap, payload):
            if payload["op"] == "list":
                return {
                    "plugins": [
                        {"id": "workflow_provider"},
                        {"id": ""},
                        "invalid",
                        {"id": "workflow"},
                        {"id": "workflow"},
                    ]
                }
            return {
                "candidates": [
                    {"workflow_id": "multi", "languages": ["hun", "pt-BR"]},
                    {"workflow_id": "multi", "language": "hun"},
                ]
            }

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        results = provider.search(
            MOVIE_VIDEO,
            [{"alpha3": "hun"}, {"alpha3": "por-BR"}],
            BASE_CONFIG,
        )
        self.assertEqual(len(host.calls), 2)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[1]["filename"], "Inception.2010.por-BR.srt")

    def test_search_caps_plugins_at_host_call_limit(self):
        def handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": f"wf_{i:02d}"} for i in range(20)]}
            return {"candidates": []}

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )
        self.assertEqual(len(host.calls), 16)

    def test_search_filters_qualified_allowlist_before_capping_plugins(self):
        plugins = [{"id": f"plugin{i:02d}"} for i in range(1, 21)]
        queried = []

        def handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": list(plugins)}
            queried.append(payload["plugin_id"])
            if payload["plugin_id"] == "plugin16":
                return {"candidates": [{"workflow_id": "foo", "language": "hun"}]}
            return {"candidates": []}

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        results = provider.search(
            MOVIE_VIDEO,
            [{"alpha3": "hun"}],
            {"workflow_ids": "plugin16:foo", "allow_upgrades": False},
        )
        self.assertEqual(queried, ["plugin16"])
        self.assertEqual(len(host.calls), 2)
        self.assertEqual(host.calls[1][1]["request"]["provider_config"]["workflow_ids"], ["foo"])
        self.assertEqual(
            [(r["provider_payload"]["workflow_plugin_id"], r["provider_payload"]["workflow_id"]) for r in results],
            [("plugin16", "foo")],
        )

        # Qualified allowlist naming no active plugin (or malformed empty workflow) makes zero match calls.
        for raw_ids in ("plugin99:foo", "plugin16:", ":foo"):
            with self.subTest(workflow_ids=raw_ids):
                queried.clear()
                self.assertEqual(
                    provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], {"workflow_ids": raw_ids}),
                    [],
                )
                self.assertEqual(queried, [])

        # Presence of any bare slug keeps all plugins before slicing to MAX_WORKFLOW_PLUGINS.
        queried.clear()
        with self.assertLogs(self.mod.logger, level="WARNING"):
            provider.search(
                MOVIE_VIDEO,
                [{"alpha3": "hun"}],
                {"workflow_ids": "plugin16:foo, shared"},
            )
        self.assertEqual(len(queried), 15)
        self.assertNotIn("plugin16", queried)

    def test_workflow_ids_allowlist_forwards_and_filters_bare_and_qualified(self):
        seen_requests = {}

        def handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            seen_requests[payload["plugin_id"]] = payload["request"]
            if payload["plugin_id"] == "wf_a":
                return {
                    "candidates": [
                        {"workflow_id": "clean", "language": "hun"},
                        {"workflow_id": "shared", "language": "hun"},
                        {"workflow_id": "ignored", "language": "hun"},
                    ]
                }
            return {
                "candidates": [
                    {"workflow_id": "clean", "language": "hun"},
                    {"workflow_id": "shared", "language": "hun"},
                ]
            }

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        results = provider.search(
            MOVIE_VIDEO,
            [{"alpha3": "hun"}],
            {"workflow_ids": " wf_a:clean , shared , shared ", "allow_upgrades": False},
        )

        self.assertEqual(seen_requests["wf_a"]["config"]["workflow_ids"], ["clean", "shared"])
        self.assertEqual(seen_requests["wf_a"]["provider_config"]["workflow_ids"], ["clean", "shared"])
        self.assertEqual(seen_requests["wf_b"]["config"]["workflow_ids"], ["shared"])
        self.assertEqual(seen_requests["wf_b"]["provider_config"]["workflow_ids"], ["shared"])

        # Qualified-only allowlist targeting wf_a skips wf_b entirely.
        seen_requests.clear()
        only_a = provider.search(
            MOVIE_VIDEO,
            [{"alpha3": "hun"}],
            {"workflow_ids": "wf_a:clean"},
        )
        self.assertEqual(set(seen_requests.keys()), {"wf_a"})
        self.assertEqual(seen_requests["wf_a"]["provider_config"]["workflow_ids"], ["clean"])
        self.assertEqual(
            [(r["provider_payload"]["workflow_plugin_id"], r["provider_payload"]["workflow_id"]) for r in only_a],
            [("wf_a", "clean")],
        )
        picked = [
            (r["provider_payload"]["workflow_plugin_id"], r["provider_payload"]["workflow_id"])
            for r in results
        ]
        self.assertEqual(picked, [("wf_a", "clean"), ("wf_a", "shared"), ("wf_b", "shared")])

    def test_allow_upgrades_forwarding_and_client_side_guard(self):
        def handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "workflow"}]}
            return {
                "search_context": {"is_upgrade": True},
                "candidates": [
                    {"workflow_id": "upgrade_ok", "language": "hun", "allow_upgrades": True},
                    {"workflow_id": "upgrade_no", "language": "hun", "allow_upgrades": False},
                ],
            }

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)

        self.assertEqual(
            provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], {"allow_upgrades": False}),
            [],
        )
        self.assertFalse(host.calls[-1][1]["request"]["config"]["allow_upgrades"])
        self.assertFalse(host.calls[-1][1]["request"]["provider_config"]["allow_upgrades"])

        allowed = provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], {"allow_upgrades": True})
        self.assertTrue(host.calls[-1][1]["request"]["config"]["allow_upgrades"])
        self.assertTrue(host.calls[-1][1]["request"]["provider_config"]["allow_upgrades"])
        self.assertEqual(
            [r["provider_payload"]["workflow_id"] for r in allowed],
            ["upgrade_ok"],
        )
        self.assertTrue(allowed[0]["provider_payload"]["is_upgrade"])

        # Top-level is_upgrade flag (outside search_context) is also honored.
        top_level_host = _FakeHost(
            handler=lambda _cap, payload: (
                {"plugins": [{"id": "workflow"}]}
                if payload["op"] == "list"
                else {
                    "is_upgrade": True,
                    "candidates": [{"workflow_id": "upgrade_ok", "language": "hun", "allow_upgrades": True}],
                }
            )
        )
        self.assertEqual(
            self.mod.WorkflowProvider(host_module=top_level_host).search(
                MOVIE_VIDEO, [{"alpha3": "hun"}], {"allow_upgrades": False}
            ),
            [],
        )

    def test_ambiguous_bare_pinned_workflow_fails_closed_across_plugins(self):
        def handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            if payload["plugin_id"] == "wf_a":
                return {
                    "search_context": {"profile_options": {"fallback_workflow": "clean"}},
                    "candidates": [{"workflow_id": "clean", "language": "hun"}],
                }
            return {
                "candidates": [{"workflow_id": "clean", "language": "eng"}],
            }

        host = _FakeHost(handler=handler)
        provider = self.mod.WorkflowProvider(host_module=host)
        with self.assertLogs(self.mod.logger, level="WARNING"):
            results = provider.search(
                MOVIE_VIDEO,
                [{"alpha3": "hun"}, {"alpha3": "eng"}],
                BASE_CONFIG,
            )
        self.assertEqual(results, [])

        # Bare allowlist still queries both plugins and fails closed on ambiguous bare pin.
        with self.assertLogs(self.mod.logger, level="WARNING"):
            bare_narrowed = provider.search(
                MOVIE_VIDEO,
                [{"alpha3": "hun"}],
                {"workflow_ids": "clean"},
            )
        self.assertEqual(bare_narrowed, [])

        # Legacy pinned_workflow_id is ignored when profile_options.fallback_workflow is absent.
        legacy_host = _FakeHost(
            handler=lambda _cap, payload: (
                {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
                if payload["op"] == "list"
                else {
                    "pinned_workflow_id": "clean",
                    "search_context": {"pinned_workflow_id": "clean"},
                    "candidates": [{"workflow_id": "clean", "language": "hun"}],
                }
            )
        )
        self.assertEqual(
            len(
                self.mod.WorkflowProvider(host_module=legacy_host).search(
                    MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG
                )
            ),
            2,
        )

        # Candidate-level search_context.profile_options.fallback_workflow also applies.
        item_ctx_host = _FakeHost(
            handler=lambda _cap, payload: (
                {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
                if payload["op"] == "list"
                else {
                    "candidates": [
                        {
                            "workflow_id": "clean",
                            "language": "hun",
                            "search_context": {"profile_options": {"fallback_workflow": "  clean  "}},
                        }
                    ],
                }
            )
        )
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                self.mod.WorkflowProvider(host_module=item_ctx_host).search(
                    MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG
                ),
                [],
            )

        # Qualified allowlist skips wf_b; host-reported ambiguous: True on wf_a fails closed immediately.
        queried_ambig = []

        def host_ambig_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            queried_ambig.append(payload["plugin_id"])
            return {
                "candidates": [],
                "ambiguous": True,
                "search_context": {"profile_options": {"fallback_workflow": "clean"}},
            }

        with self.assertLogs(self.mod.logger, level="WARNING"):
            narrowed = self.mod.WorkflowProvider(host_module=_FakeHost(handler=host_ambig_handler)).search(
                MOVIE_VIDEO,
                [{"alpha3": "hun"}],
                {"workflow_ids": "wf_a:clean"},
            )
        self.assertEqual(narrowed, [])
        self.assertEqual(queried_ambig, ["wf_a"])

    def test_ambiguity_metadata_fails_closed_and_falsy_metadata_does_not(self):
        def ambiguous_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}]}
            return {
                "ambiguity": {"reason": "multiple matching plugins"},
                "candidates": [{"workflow_id": "clean", "language": "hun"}],
            }

        provider = self.mod.WorkflowProvider(host_module=_FakeHost(handler=ambiguous_handler))
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )

        # ambiguous: True on a later plugin drops earlier plugin candidates and stops immediately.
        seen_plugins = []

        def later_ambiguous_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}, {"id": "wf_c"}]}
            seen_plugins.append(payload["plugin_id"])
            if payload["plugin_id"] == "wf_a":
                return {"candidates": [{"workflow_id": "clean", "language": "hun"}]}
            if payload["plugin_id"] == "wf_b":
                return {
                    "candidates": [],
                    "ambiguous": True,
                    "search_context": {"profile_options": {"fallback_workflow": "clean"}},
                }
            raise AssertionError("wf_c should not be queried after wf_b returns ambiguous")

        later_provider = self.mod.WorkflowProvider(host_module=_FakeHost(handler=later_ambiguous_handler))
        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                later_provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG),
                [],
            )
        self.assertEqual(seen_plugins, ["wf_a", "wf_b"])

        def benign_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}]}
            return {
                "ambiguous": False,
                "ambiguity": {"ambiguous": False},
                "candidates": [
                    {"workflow_id": "clean", "language": "hun", "ambiguity": None},
                    {"workflow_id": "clean", "language": "eng", "ambiguity": {}},
                ],
                "search_context": {"profile_options": {"fallback_workflow": "clean"}},
            }

        benign_provider = self.mod.WorkflowProvider(host_module=_FakeHost(handler=benign_handler))
        results = benign_provider.search(
            MOVIE_VIDEO, [{"alpha3": "hun"}, {"alpha3": "eng"}], BASE_CONFIG
        )
        self.assertEqual(len(results), 2)

    def test_qualified_pin_missing_pin_and_unpinned_duplicate_slugs(self):
        def qualified_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            return {
                "search_context": {"profile_options": {"fallback_workflow": "wf_b:clean"}},
                "candidates": [{"workflow_id": "clean", "language": "hun"}],
            }

        provider = self.mod.WorkflowProvider(host_module=_FakeHost(handler=qualified_handler))
        results = provider.search(MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG)
        self.assertEqual(
            [r["provider_payload"]["workflow_plugin_id"] for r in results],
            ["wf_b"],
        )

        def missing_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}]}
            return {
                "search_context": {"profile_options": {"fallback_workflow": "missing_slug"}},
                "candidates": [{"workflow_id": "clean", "language": "hun"}],
            }

        self.assertEqual(
            self.mod.WorkflowProvider(host_module=_FakeHost(handler=missing_handler)).search(
                MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG
            ),
            [],
        )

        def conflicting_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            pin = "pin_a" if payload["plugin_id"] == "wf_a" else "pin_b"
            return {
                "search_context": {"profile_options": {"fallback_workflow": pin}},
                "candidates": [{"workflow_id": pin, "language": "hun"}],
            }

        with self.assertLogs(self.mod.logger, level="WARNING"):
            self.assertEqual(
                self.mod.WorkflowProvider(host_module=_FakeHost(handler=conflicting_handler)).search(
                    MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG
                ),
                [],
            )

        def unpinned_handler(_cap, payload):
            if payload["op"] == "list":
                return {"plugins": [{"id": "wf_a"}, {"id": "wf_b"}]}
            return {"candidates": [{"workflow_id": "clean", "language": "hun"}]}

        unpinned = self.mod.WorkflowProvider(host_module=_FakeHost(handler=unpinned_handler)).search(
            MOVIE_VIDEO, [{"alpha3": "hun"}], BASE_CONFIG
        )
        self.assertEqual(len(unpinned), 2)
        self.assertNotEqual(unpinned[0]["id"], unpinned[1]["id"])


class WorkflowProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.payload = {
            "provider": "workflow_provider",
            "schema": 1,
            "workflow_plugin_id": "workflow",
            "workflow_id": "transcribe_repair",
            "target_language": {"alpha3": "hun", "hi": False, "forced": False},
            "hi": False,
            "forced": False,
        }

    def test_download_decodes_srt_b64_and_content_b64_and_sends_expected_request(self):
        srt_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nSzia vilag!\n"
        ass_bytes = b"[Script Info]\nTitle: Test\n"

        cases = [
            ("srt_b64", {"srt_b64": base64.b64encode(srt_bytes).decode("ascii")}, srt_bytes, "srt", "application/x-subrip"),
            (
                "content_b64",
                {"content_b64": base64.b64encode(ass_bytes).decode("ascii"), "format": "ASS"},
                ass_bytes,
                "ass",
                "text/x-ssa",
            ),
            (
                "empty_srt_falls_back_to_content_b64",
                {"srt_b64": "", "content_b64": base64.b64encode(srt_bytes).decode("ascii"), "format": "vtt"},
                srt_bytes,
                "vtt",
                "text/vtt",
            ),
        ]
        for label, reply, expected_bytes, expected_fmt, expected_ct in cases:
            with self.subTest(label=label):
                host = _FakeHost(handler=lambda _cap, _payload, r=reply: r)
                provider = self.mod.WorkflowProvider(host_module=host)
                result = provider.download(
                    self.payload,
                    {"alpha3": "hun", "hi": True, "forced": False},
                    {**BASE_CONFIG, "timeout": 900},
                )
                self.assertEqual(
                    host.calls,
                    [
                        (
                            "host.plugins.v1",
                            {
                                "op": "call",
                                "plugin_id": "workflow",
                                "target_op": "run",
                                "request": {
                                    "action_id": "transcribe_repair",
                                    "mode": "provider",
                                    "write": False,
                                    "target_language": "hun",
                                    "hi": True,
                                    "forced": False,
                                    "provider_config": {
                                        "workflow_ids": [],
                                        "allow_upgrades": False,
                                    },
                                },
                                "timeout": 900,
                            },
                        )
                    ],
                )
                self.assertFalse(result["empty"])
                self.assertEqual(result["format"], expected_fmt)
                self.assertEqual(result["content_type"], expected_ct)
                self.assertEqual(result["encoding"], "utf-8")
                decoded = base64.b64decode(result["content_b64"].encode("ascii"), validate=True)
                self.assertEqual(decoded, expected_bytes)
                self.assertEqual(result["content_sha256"], hashlib.sha256(expected_bytes).hexdigest())

    def test_download_timeout_clamping_and_language_fallbacks(self):
        srt_b64 = base64.b64encode(b"1\n00:00:01,000 --> 00:00:02,000\nHi\n").decode("ascii")
        host = _FakeHost(handler=lambda _cap, _payload: {"content_b64": srt_b64})
        provider = self.mod.WorkflowProvider(host_module=host)

        provider.download(
            {
                **self.payload,
                "target_language": {"alpha3": "por", "country_alpha2": "BR", "hi": True, "forced": True},
                "hi": True,
                "forced": True,
            },
            {},
            {"timeout": 5},
        )
        req_low = host.calls[-1][1]
        self.assertEqual(req_low["timeout"], 60)
        self.assertEqual(req_low["request"]["target_language"], "por")
        self.assertEqual(req_low["request"]["country_alpha2"], "BR")
        self.assertTrue(req_low["request"]["hi"])
        self.assertTrue(req_low["request"]["forced"])

        provider.download(self.payload, "hun:hi", {"timeout": 999999})
        req_high = host.calls[-1][1]
        self.assertEqual(req_high["timeout"], 86400)
        self.assertTrue(req_high["request"]["hi"])
        self.assertFalse(req_high["request"]["forced"])

        unknown_fmt = self.mod.WorkflowProvider(
            host_module=_FakeHost(
                handler=lambda _cap, _payload: {"content_b64": srt_b64, "format": "exe"}
            )
        ).download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)
        self.assertEqual(unknown_fmt["format"], "srt")
        self.assertEqual(unknown_fmt["content_type"], "application/x-subrip")

        provider.download(self.payload, {"alpha3": "hun"}, {"timeout": True})
        self.assertEqual(host.calls[-1][1]["timeout"], 1800)

    def test_download_forwards_provider_config_and_guards_is_upgrade(self):
        srt_b64 = base64.b64encode(b"1\n00:00:01,000 --> 00:00:02,000\nUpgraded\n").decode("ascii")
        host = _FakeHost(handler=lambda _cap, _payload: {"content_b64": srt_b64})
        provider = self.mod.WorkflowProvider(host_module=host)

        upgrade_payload = {**self.payload, "is_upgrade": True}
        self.assertEqual(
            provider.download(
                upgrade_payload,
                {"alpha3": "hun"},
                {"workflow_ids": "workflow:transcribe_repair", "allow_upgrades": False},
            ),
            {"empty": True},
        )
        self.assertEqual(host.calls, [])

        result = provider.download(
            upgrade_payload,
            {"alpha3": "hun"},
            {"workflow_ids": "workflow:transcribe_repair, other:foo", "allow_upgrades": True},
        )
        self.assertFalse(result["empty"])
        self.assertEqual(len(host.calls), 1)
        self.assertEqual(
            host.calls[0][1]["request"]["provider_config"],
            {"workflow_ids": ["transcribe_repair"], "allow_upgrades": True},
        )

    def test_download_returns_empty_and_rejects_invalid_inputs_or_base64(self):
        for reply in ({"empty": True}, {}, {"srt_b64": ""}, {"content_b64": base64.b64encode(b"").decode("ascii")}):
            with self.subTest(reply=reply):
                provider = self.mod.WorkflowProvider(
                    host_module=_FakeHost(handler=lambda _cap, _payload, r=reply: r)
                )
                self.assertEqual(
                    provider.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG),
                    {"empty": True},
                )

        provider = self.mod.WorkflowProvider(host_module=_FakeHost())
        with self.assertRaises(ValueError):
            provider.download({**self.payload, "provider": "other"}, {"alpha3": "hun"}, BASE_CONFIG)
        with self.assertRaises(ValueError):
            provider.download({**self.payload, "workflow_plugin_id": ""}, {"alpha3": "hun"}, BASE_CONFIG)
        with self.assertRaises(ValueError):
            provider.download({**self.payload, "workflow_id": ""}, {"alpha3": "hun"}, BASE_CONFIG)
        with self.assertRaises(ValueError):
            provider.download({**self.payload, "target_language": None}, {}, BASE_CONFIG)
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(self.payload, {"alpha3": "hun"}, {"workflow_ids": "other_wf"})
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(self.payload, {"alpha3": "hun"}, {"workflow_ids": "other_plugin:transcribe_repair"})

        for bad_reply in (
            {"srt_b64": "not!valid!base64"},
            {"srt_b64": "\u00e9\u00e9\u00e9\u00e9"},
            {"content_b64": 12345},
            {"srt_b64": False},
            ["not-a-dict"],
        ):
            with self.subTest(bad_reply=bad_reply):
                bad_provider = self.mod.WorkflowProvider(
                    host_module=_FakeHost(handler=lambda _cap, _payload, r=bad_reply: r)
                )
                with self.assertRaises(self.mod.ProviderError):
                    bad_provider.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)

    def test_download_maps_host_call_errors(self):
        denied = self.mod.WorkflowProvider(
            host_module=_FakeHost(
                handler=lambda _cap, _payload: (_ for _ in ()).throw(
                    _FakeHostCallError("denied", code="denied")
                )
            )
        )
        with self.assertRaises(self.mod.ConfigurationError):
            denied.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)

        timed_out = self.mod.WorkflowProvider(
            host_module=_FakeHost(
                handler=lambda _cap, _payload: (_ for _ in ()).throw(
                    _FakeHostCallError("timeout", code="timeout")
                )
            )
        )
        with self.assertRaises(self.mod.ProviderError) as ctx:
            timed_out.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG)
        self.assertNotIsInstance(ctx.exception, self.mod.ConfigurationError)

        not_found = self.mod.WorkflowProvider(
            host_module=_FakeHost(
                handler=lambda _cap, _payload: (_ for _ in ()).throw(
                    _FakeHostCallError("no matching track", code="not_found")
                )
            )
        )
        self.assertEqual(
            not_found.download(self.payload, {"alpha3": "hun"}, BASE_CONFIG),
            {"empty": True},
        )


if __name__ == "__main__":
    unittest.main()
