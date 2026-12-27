import base64
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "napisy24"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "napisy24_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _video(name):
    return json.loads((FIXTURE_DIR / name).read_text())


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


class Napisy24ProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_posts_hash_lookup_without_embedding_zip_payload(self):
        provider = self.mod.Napisy24Provider()
        archive_body = _zip_body(
            {
                "Dune.Part.One.2021.pl.srt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nLinia\r\n",
            }
        )
        metadata = "OK-2|napisId:987|imdb:1160419".encode("ascii")
        response_body = metadata + b"||" + archive_body
        calls = []

        def post(url, data, headers=None, timeout=10):
            calls.append((url, dict(data), dict(headers or {}), timeout))
            return self.mod.HttpResponse(200, response_body, {})

        provider._http_post = post
        results = provider.search(
            _video("napisy24_video_dune_2021.json"),
            [{"alpha3": "pol", "alpha2": "pl"}],
            {},
        )

        self.assertEqual(calls[0][0], "https://napisy24.pl/run/CheckSubAgent.php")
        self.assertEqual(
            calls[0][1],
            {
                "postAction": "CheckSub",
                "ua": "subliminal",
                "ap": "lanimilbus",
                "fs": "1234567890",
                "fh": "0123456789abcdef",
                "fn": "Dune.Part.One.2021.1080p.WEB-DL-NTb.mkv",
                "n24pref": "1",
            },
        )
        self.assertEqual(results[0]["provider"], "napisy24")
        self.assertEqual(results[0]["language"], {"alpha3": "pol", "alpha2": "pl", "hi": False, "forced": False})
        self.assertEqual(results[0]["provider_payload"]["napis_id"], "987")
        self.assertIn("hash", results[0]["matches"])
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertNotIn("archive_b64", results[0]["provider_payload"])
        self.assertEqual(results[0]["provider_payload"]["size"], "1234567890")
        self.assertEqual(results[0]["provider_payload"]["name"], "Dune.Part.One.2021.1080p.WEB-DL-NTb.mkv")
        self.assertNotIn("subliminal", json.dumps(results[0]))
        self.assertNotIn("lanimilbus", json.dumps(results[0]))

    def test_search_accepts_shared_opensubtitles_hashes(self):
        provider = self.mod.Napisy24Provider()
        calls = []

        def post(url, data, headers=None, timeout=10):
            del url, headers, timeout
            calls.append(dict(data))
            return self.mod.HttpResponse(200, b"OK-0", {})

        provider._http_post = post
        video = _video("napisy24_video_dune_2021.json")
        video["hashes"] = {"opensubtitles": "feedfacecafebeef"}

        provider.search(video, [{"alpha3": "pol"}], {})

        self.assertEqual(calls[0]["fh"], "feedfacecafebeef")

    def test_search_uses_configured_credentials_only_when_both_are_present(self):
        provider = self.mod.Napisy24Provider()
        archive_body = _zip_body({"movie.srt": b"line\n"})
        seen = []

        def post(url, data, headers=None, timeout=10):
            del url, headers, timeout
            seen.append((data["ua"], data["ap"]))
            return self.mod.HttpResponse(200, b"OK-2|napisId:1|imdb:1160419||" + archive_body, {})

        provider._http_post = post
        video = _video("napisy24_video_dune_2021.json")

        provider.search(video, [{"alpha3": "pol"}], {"username": "user"})
        provider.search(video, [{"alpha3": "pol"}], {"username": "user", "password": "pass"})

        self.assertEqual(seen, [("subliminal", "lanimilbus"), ("user", "pass")])

    def test_search_returns_empty_for_statuses_without_database_subtitle(self):
        provider = self.mod.Napisy24Provider()
        responses = [
            b"OK-0",
            b"OK-1|imdb:1160419",
            b"OK-3|napisId:1|imdb:1160419||" + _zip_body({"movie.srt": b"line\n"}),
        ]

        def post(url, data, headers=None, timeout=10):
            del url, data, headers, timeout
            return self.mod.HttpResponse(200, responses.pop(0), {})

        provider._http_post = post
        video = _video("napisy24_video_dune_2021.json")

        self.assertEqual(provider.search(video, [{"alpha3": "pol"}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "pol"}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "pol"}], {}), [])

    def test_search_reports_login_error(self):
        provider = self.mod.Napisy24Provider()
        provider._http_post = lambda url, data, headers=None, timeout=10: self.mod.HttpResponse(
            200,
            b"login error",
            {},
        )

        with self.assertRaisesRegex(PermissionError, "Login failed"):
            provider.search(
                _video("napisy24_video_dune_2021.json"),
                [{"alpha3": "pol"}],
                {"username": "bad", "password": "bad"},
            )

    def test_search_skips_when_hash_or_language_is_missing(self):
        provider = self.mod.Napisy24Provider()
        provider._http_post = lambda url, data, headers=None, timeout=10: (_ for _ in ()).throw(
            AssertionError("network should not be called")
        )
        video = _video("napisy24_video_dune_2021.json")

        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "pol", "forced": True}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "pol", "hi": True}], {}), [])
        video["hashes"] = {}
        self.assertEqual(provider.search(video, [{"alpha3": "pol"}], {}), [])

    def test_search_computes_hash_from_existing_video_path(self):
        provider = self.mod.Napisy24Provider()
        body = bytes((index % 251 for index in range(150000)))
        calls = []

        def post(url, data, headers=None, timeout=10):
            del url, headers, timeout
            calls.append(dict(data))
            return self.mod.HttpResponse(200, b"OK-0", {})

        provider._http_post = post
        with tempfile.NamedTemporaryFile(suffix=".mkv") as handle:
            handle.write(body)
            handle.flush()
            results = provider.search(
                {
                    "kind": "movie",
                    "title": "Example",
                    "year": 2024,
                    "name": handle.name,
                    "hashes": {},
                },
                [{"alpha3": "pol"}],
                {},
            )

        self.assertEqual(results, [])
        self.assertEqual(calls[0]["fh"], "661cd19248ffe906")
        self.assertEqual(calls[0]["fs"], "150000")

    def test_computed_hash_hit_is_marked_as_hash_match(self):
        provider = self.mod.Napisy24Provider()
        body = bytes((index % 251 for index in range(150000)))
        archive_body = _zip_body({"movie.srt": b"line\n"})

        def post(url, data, headers=None, timeout=10):
            del url, data, headers, timeout
            return self.mod.HttpResponse(200, b"OK-2|napisId:1|imdb:1160419||" + archive_body, {})

        provider._http_post = post
        with tempfile.NamedTemporaryFile(suffix=".mkv") as handle:
            handle.write(body)
            handle.flush()
            results = provider.search(
                {
                    "kind": "movie",
                    "title": "Example",
                    "year": 2024,
                    "imdb_id": "tt1160419",
                    "name": handle.name,
                    "hashes": {},
                },
                [{"alpha3": "pol"}],
                {},
            )

        self.assertIn("hash", results[0]["matches"])

    def test_download_extracts_embedded_zip_content(self):
        archive_body = _zip_body(
            {
                "readme.txt": b"ignore\n",
                "Dune.Part.One.2021.pl.srt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nLinia\r\n",
            }
        )
        payload = {
            "archive_b64": base64.b64encode(archive_body).decode("ascii"),
            "filename": "napisy24.987.zip",
        }
        result = self.mod.Napisy24Provider().download(payload, {"alpha3": "pol"}, {})

        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:02,000\nLinia\n")
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_download_refetches_archive_from_lookup_payload(self):
        provider = self.mod.Napisy24Provider()
        archive_body = _zip_body({"movie.txt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nLinia\r\n"})
        calls = []

        def post(url, data, headers=None, timeout=10):
            calls.append((url, dict(data), dict(headers or {}), timeout))
            return self.mod.HttpResponse(200, b"OK-2|napisId:987|imdb:1160419||" + archive_body, {})

        provider._http_post = post
        result = provider.download(
            {
                "provider": "napisy24",
                "schema": 1,
                "napis_id": "987",
                "hash": "0123456789abcdef",
                "size": "1234567890",
                "name": "Dune.Part.One.2021.1080p.WEB-DL-NTb.mkv",
                "filename": "napisy24.987.zip",
            },
            {"alpha3": "pol"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(calls[0][0], "https://napisy24.pl/run/CheckSubAgent.php")
        self.assertEqual(calls[0][1]["ua"], "user")
        self.assertEqual(calls[0][1]["ap"], "pass")
        self.assertEqual(result["format"], "txt")
        self.assertIn(b"Linia", base64.b64decode(result["content_b64"]))

    def test_content_payload_prefers_cp1250_for_legacy_polish_subtitles(self):
        polish = "1\n00:00:01,000 --> 00:00:02,000\nZabażółć gęślą jaźń\n".encode("cp1250")
        # The Polish diacritics are valid cp1250 but invalid UTF-8.
        with self.assertRaises(UnicodeDecodeError):
            polish.decode("utf-8")

        payload = self.mod._content_payload(polish, "srt")

        self.assertEqual(payload["encoding"], "cp1250")
        self.assertEqual(base64.b64decode(payload["content_b64"]), polish)

    def test_content_payload_falls_back_to_latin1_for_non_cp1250_bytes(self):
        # 0x81 is undefined in cp1250, so the fallback must drop to latin-1.
        content = b"1\n00:00:01,000 --> 00:00:02,000\n\x81 line\n"
        with self.assertRaises(UnicodeDecodeError):
            content.decode("cp1250")

        payload = self.mod._content_payload(content, "srt")

        self.assertEqual(payload["encoding"], "latin-1")

    def test_user_agent_defaults_to_provider_hub_and_allows_override(self):
        self.assertEqual(self.mod.USER_AGENT, "BazarrProviderHub/1.0")
        provider = self.mod.Napisy24Provider()
        seen = []

        def post(url, data, headers=None, timeout=10):
            del url, data, timeout
            seen.append((headers or {}).get("User-Agent"))
            return self.mod.HttpResponse(200, b"OK-0", {})

        provider._http_post = post
        video = _video("napisy24_video_dune_2021.json")
        video["hashes"] = {"opensubtitles": "feedfacecafebeef"}

        provider.search(video, [{"alpha3": "pol"}], {})
        provider.search(video, [{"alpha3": "pol"}], {"user_agent": "CustomUA/2.0"})

        self.assertEqual(seen, ["BazarrProviderHub/1.0", "CustomUA/2.0"])

    def test_http_post_closes_http_error_and_guards_redirects_and_size(self):
        provider = self.mod.Napisy24Provider()
        closed = []

        class _TrackedError(self.mod.urllib.error.HTTPError):
            def close(self):
                closed.append(True)
                super().close()

        class _ErrOpener:
            def open(self, request, timeout=None):
                del request, timeout
                raise _TrackedError(self.mod_url, 503, "Down", {}, io.BytesIO(b"err"))

        _ErrOpener.mod_url = self.mod.API_URL
        provider._opener = _ErrOpener()
        resp = provider._http_post(self.mod.API_URL, {"a": "1"})
        self.assertEqual(resp.status, 503)
        self.assertTrue(closed)

        guard = self.mod._Napisy24RedirectGuard()
        req = self.mod.urllib.request.Request(self.mod.API_URL, method="POST")
        with self.assertRaises(ValueError):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            provider._http_post("file:///etc/passwd", {})

        class _BigResponse:
            status = 200
            headers = {}
            def read(self, size=-1):
                return b"x" * (self.limit + 1)
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        _BigResponse.limit = self.mod.MAX_RESPONSE_BYTES

        class _BigOpener:
            def open(self, request, timeout=None):
                del request, timeout
                return _BigResponse()

        provider._opener = _BigOpener()
        with self.assertRaisesRegex(ValueError, "size limit"):
            provider._http_post(self.mod.API_URL, {})

    def test_extract_download_passes_rar_and_7z_and_guards_zip_members(self):
        for magic in (b"Rar!\x1a\x07\x00body", b"7z\xbc\xaf\x27\x1cbody"):
            with self.subTest(magic=magic[:4]):
                res = self.mod.extract_download(magic, "sub.zip")
                self.assertEqual(base64.b64decode(res["archive_b64"]), magic)
                self.assertNotIn("content_b64", res)

        forced_only = _zip_body({"__MACOSX/a.srt": b"x", "movie.forced.srt": b"y", "readme.nfo": b"z"})
        with self.assertRaisesRegex(ValueError, "no subtitle files"):
            self.mod.extract_download(forced_only, "sub.zip")

        symlink_buf = io.BytesIO()
        with zipfile.ZipFile(symlink_buf, "w") as zf:
            info = zipfile.ZipInfo("movie.srt")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"/etc/passwd")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.mod.extract_download(symlink_buf.getvalue(), "sub.zip")


if __name__ == "__main__":
    unittest.main()
