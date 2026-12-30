"""Tests for the generic Custom HTTP/JSON REST subtitle provider (customapi)."""

import base64
import hashlib
import importlib.util
import io
import json
import threading
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "customapi"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("customapi_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class _FakeApiServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                entry = {
                    "path": parsed.path,
                    "query": dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                }
                outer.requests.append(entry)
                status, headers, body = outer.handler_fn(entry)
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = _QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CustomApiTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.provider = self.mod.CustomApiProvider()

    def test_manifest_schema_and_secrets(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_id"], "customapi")
        self.assertEqual(manifest["entry_class"], "CustomApiProvider")
        self.assertEqual(manifest["dependencies"]["requirements"], [])
        self.assertEqual(manifest["secret_fields"], ["api_key", "auth_headers_json"])
        props = manifest["config_schema"]["properties"]
        self.assertTrue(props["api_key"]["secret"])
        self.assertTrue(props["auth_headers_json"]["secret"])
        self.assertEqual(manifest["config_schema"]["required"], ["search_url"])

    def test_ssrf_and_url_validation_rejects_unsafe_targets(self):
        for bad in (
            "",
            "file:///etc/passwd",
            "ftp://subs.example/api",
            "gopher://subs.example/1",
            "http://user:pass@subs.example/api",
            "https://subs.example/api#frag",
            "http://127.0.0.1:8080/search",
            "http://localhost:8080/search",
            "http://sub.localhost/search",
            "http://[::1]:8080/search",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://0.0.0.0:8080/search",
            "http://[::ffff:127.0.0.1]/search",
            "http://[::ffff:169.254.169.254]/search",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(self.mod.ConfigurationError):
                    self.mod.validate_url(bad)

        # DNS rebinding to loopback or metadata IP is blocked at resolution time.
        with mock.patch.object(
            self.mod.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("169.254.169.254", 80))],
        ):
            with self.assertRaises(self.mod.ConfigurationError):
                self.mod._resolve_and_validate_addresses("rebind.example", 80)

        with mock.patch.object(
            self.mod.socket,
            "getaddrinfo",
            return_value=[(10, 1, 6, "", ("::ffff:127.0.0.1", 80, 0, 0))],
        ):
            with self.assertRaises(self.mod.ConfigurationError):
                self.mod._resolve_and_validate_addresses("rebind6.example", 80)

    def test_traverse_path_and_custom_field_map(self):
        nested = {
            "data": {
                "items": [
                    {
                        "uid": "42",
                        "meta": {
                            "lang": "pt-BR",
                            "release_name": "Severance.S01E02.1080p.WEB-DL",
                            "hi": True,
                            "forced": False,
                            "mt": True,
                        },
                        "files": [{"name": "sev.s01e02.srt", "href": "/dl/42.srt"}],
                    },
                    {
                        "uid": "43",
                        "meta": {"lang": "fr", "release_name": "Severance.S01E02", "hi": False, "forced": False},
                        "files": [{"name": "sev.fr.srt", "href": "/dl/43.srt"}],
                    },
                ]
            }
        }
        payload_bytes = json.dumps(nested).encode("utf-8")
        captured = {}

        def fake_get(url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return payload_bytes

        self.provider._http_get = fake_get
        results = self.provider.search(
            video={
                "kind": "episode",
                "series": "Severance",
                "season": [1],
                "episode": [2, 3],
                "series_imdb_id": "tt11280740",
            },
            languages=[{"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": True, "forced": False}],
            config={
                "search_url": "https://subs.example/api/search",
                "api_key": "tok-999",
                "auth_header": "Authorization",
                "auth_prefix": "Bearer ",
                "auth_headers_json": json.dumps({"X-Tenant": "home"}),
                "extra_params": json.dumps({"imdb": "{imdb_id}", "ep": "{episode}", "fmt": "srt"}),
                "results_path": "data.items",
                "field_map": json.dumps(
                    {
                        "id": "uid",
                        "language": "meta.lang",
                        "download_url": "files.0.href",
                        "filename": "files.0.name",
                        "release": "meta.release_name",
                        "hearing_impaired": "meta.hi",
                        "forced": "meta.forced",
                        "machine_translated": "meta.mt",
                    }
                ),
            },
        )
        self.assertEqual(len(results), 1)
        cand = results[0]
        self.assertEqual(cand["id"], "customapi-42-por-br")
        self.assertEqual(cand["language"]["alpha3"], "por")
        self.assertEqual(cand["language"]["country_alpha2"], "BR")
        self.assertTrue(cand["hearing_impaired"])
        self.assertTrue(cand["hearing_impaired_verifiable"])
        self.assertIs(cand["machine_translated"], True)
        self.assertIs(cand["ai_translated"], False)
        self.assertEqual(cand["provider_payload"]["download_url"], "https://subs.example/dl/42.srt")
        self.assertEqual(cand["provider_payload"]["episode"], 2)
        self.assertEqual(captured["headers"]["Authorization"], "Bearer tok-999")
        self.assertEqual(captured["headers"]["X-Tenant"], "home")
        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(captured["url"]).query))
        self.assertEqual(qs["imdb"], "tt11280740")
        self.assertEqual(qs["ep"], "2")
        self.assertEqual(qs["fmt"], "srt")

    def test_root_array_and_url_placeholder_interpolation(self):
        root_array = [
            {
                "id": "9",
                "language": "eng",
                "download_url": "https://subs.example/get/9.srt",
                "filename": "Dune.2021.en.srt",
                "release": "Dune.2021.2160p.BluRay",
            }
        ]
        captured = {}

        def fake_get(url, **kwargs):
            captured["url"] = url
            return json.dumps(root_array).encode("utf-8")

        self.provider._http_get = fake_get
        results = self.provider.search(
            video={"kind": "movie", "title": "Dune", "year": 2021, "imdb_id": "tt1160419"},
            languages=[{"alpha3": "eng", "alpha2": "en"}],
            config={
                "search_url": "https://subs.example/v1/imdb/{imdb_id}?lang={language}",
                "results_path": "",
            },
        )
        self.assertEqual(captured["url"], "https://subs.example/v1/imdb/tt1160419?lang=en")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["matches"], ["title", "year"])

    def test_download_direct_srt_zip_archive_and_html_rejection(self):
        srt_bytes = b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n"
        self.provider._http_get = lambda url, **kwargs: srt_bytes
        res = self.provider.download(
            {"download_url": "https://subs.example/dl/1.srt", "filename": "movie.srt"},
            {"alpha3": "eng"},
            {"search_url": "https://subs.example/api"},
        )
        self.assertFalse(res["empty"])
        self.assertEqual(res["format"], "srt")
        self.assertEqual(res["encoding"], "utf-8")
        self.assertEqual(base64.b64decode(res["content_b64"]), srt_bytes)
        self.assertEqual(res["content_sha256"], hashlib.sha256(srt_bytes).hexdigest())

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ep02.srt", srt_bytes)
        zip_bytes = buf.getvalue()
        self.provider._http_get = lambda url, **kwargs: zip_bytes
        zip_res = self.provider.download(
            {"download_url": "https://subs.example/dl/pack.zip", "filename": "pack.zip", "episode": 2},
            {"alpha3": "eng"},
            {"search_url": "https://subs.example/api"},
        )
        self.assertEqual(base64.b64decode(zip_res["archive_b64"]), zip_bytes)
        self.assertEqual(zip_res["episode"], 2)

        self.provider._http_get = lambda url, **kwargs: b"<!DOCTYPE html><html><body>Not found</body></html>"
        with self.assertRaises(ValueError):
            self.provider.download(
                {"download_url": "https://subs.example/dl/missing.srt", "filename": "missing.srt"},
                {"alpha3": "eng"},
                {"search_url": "https://subs.example/api"},
            )

    def test_download_never_sends_auth_headers_off_origin(self):
        seen_headers = []

        def fake_get(url, **kwargs):
            seen_headers.append((url, dict(kwargs.get("headers") or {})))
            return b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"

        self.provider._http_get = fake_get
        cfg = {"search_url": "https://api.subs.example/search", "api_key": "top-secret"}
        self.provider.download({"download_url": "https://api.subs.example/files/1.srt"}, {}, cfg)
        self.provider.download({"download_url": "https://cdn.other.example/files/1.srt"}, {}, cfg)
        self.assertEqual(seen_headers[0][1].get("X-Api-Key"), "top-secret")
        self.assertEqual(seen_headers[1][1], {})

    def test_live_http_roundtrip_and_cross_origin_redirect_strips_auth(self):
        def target_handler(entry):
            return (200, {"Content-Type": "text/plain"}, b"1\n00:00:01,000 --> 00:00:02,000\nRedirected\n")

        cdn = _FakeApiServer(target_handler)
        self.addCleanup(cdn.close)

        def api_handler(entry):
            if entry["path"] == "/search":
                return (
                    200,
                    {"Content-Type": "application/json"},
                    {
                        "results": [
                            {
                                "id": "1",
                                "language": "en",
                                "download_url": "/dl/1",
                                "filename": "film.srt",
                                "release": "Film.2024",
                            }
                        ]
                    },
                )
            if entry["path"] == "/dl/1":
                return (302, {"Location": f"{cdn.url}/file.srt"}, b"")
            return (404, {}, b"")

        api = _FakeApiServer(api_handler)
        self.addCleanup(api.close)

        # Temporarily allow loopback only inside this live localhost roundtrip test.
        with mock.patch.object(self.mod, "_is_blocked_ip", return_value=False), mock.patch.object(
            self.mod, "_BLOCKED_HOSTNAMES", frozenset()
        ):
            cfg = {"search_url": f"{api.url}/search", "api_key": "live-secret"}
            results = self.provider.search(
                {"kind": "movie", "title": "Film", "year": 2024},
                [{"alpha3": "eng", "alpha2": "en"}],
                cfg,
            )
            self.assertEqual(len(results), 1)
            self.assertEqual(api.requests[0]["headers"].get("x-api-key"), "live-secret")
            dl = self.provider.download(results[0]["provider_payload"], {"alpha3": "eng"}, cfg)
            self.assertEqual(base64.b64decode(dl["content_b64"]), b"1\n00:00:01,000 --> 00:00:02,000\nRedirected\n")
            # Origin server received auth header, cross-origin CDN redirect did NOT.
            self.assertEqual(api.requests[1]["headers"].get("x-api-key"), "live-secret")
            self.assertNotIn("x-api-key", cdn.requests[0]["headers"])

    def test_honest_hi_forced_and_regional_filtering(self):
        self.assertIsNone(
            self.mod._match_requested_language("en", None, None, [("eng", "en", None, False, True)])
        )
        self.assertIsNone(
            self.mod._match_requested_language("en", None, None, [("eng", "en", None, True, False)])
        )
        self.assertIsNone(
            self.mod._match_requested_language("pt", False, False, [("por", "pt", "BR", False, False)])
        )
        matched = self.mod._match_requested_language("pt-BR", False, False, [("por", "pt", "BR", False, False)])
        self.assertEqual(matched, {"alpha3": "por", "alpha2": "pt", "hi": False, "forced": False, "country_alpha2": "BR"})


if __name__ == "__main__":
    unittest.main()
