import base64
import hashlib
import importlib.util
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subtis"
FIXTURES = ROOT / "tests" / "fixtures"


def load_provider_module():
    spec = importlib.util.spec_from_file_location("subtis_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeHttpClient:
    def __init__(self, json_by_url=None, bytes_by_url=None):
        self.json_by_url = dict(json_by_url or {})
        self.bytes_by_url = dict(bytes_by_url or {})
        self.json_gets = []
        self.bytes_gets = []

    def get_json(self, url):
        self.json_gets.append(url)
        value = self.json_by_url.get(url)
        if isinstance(value, Exception):
            raise value
        return value

    def get_bytes(self, url):
        self.bytes_gets.append(url)
        value = self.bytes_by_url.get(url)
        if isinstance(value, Exception):
            raise value
        return value


class SubtisProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_provider_module()

    def load_response(self):
        return json.loads((FIXTURES / "subtis_search_response.json").read_text(encoding="utf-8"))

    def load_video(self):
        return json.loads((FIXTURES / "subtis_video_man_of_steel.json").read_text(encoding="utf-8"))

    def make_provider(self, json_by_url=None, bytes_by_url=None):
        return self.module.SubtisProvider(http_client=FakeHttpClient(json_by_url, bytes_by_url))

    def test_search_uses_hash_first_and_returns_worker_candidate(self):
        video = self.load_video()
        hash_url = "https://api.subt.is/v1/subtitle/find/file/hash/5b8f8f4e41ccb21e"
        provider = self.make_provider({hash_url: self.load_response()})

        results = provider.search(video, [{"alpha3": "spa", "alpha2": "es"}], {})

        self.assertEqual(provider.http_client.json_gets, [hash_url])
        self.assertEqual(len(results), 1)
        candidate = results[0]
        self.assertEqual(candidate["provider"], "subtis")
        self.assertEqual(candidate["language"]["alpha3"], "spa")
        self.assertEqual(candidate["matches"], ["hash"])
        self.assertEqual(candidate["release_info"], "Man of Steel 2013 720p BluRay x264-FELONY")
        self.assertTrue(candidate["hash_verifiable"])
        self.assertEqual(candidate["provider_payload"]["method"], "hash")
        self.assertEqual(
            candidate["provider_payload"]["download_url"],
            self.load_response()["subtitle"]["subtitle_link"],
        )

    def test_search_falls_back_to_alternative_and_marks_fuzzy(self):
        video = self.load_video()
        video["hashes"] = {}
        video["size"] = 0
        name_url = "https://api.subt.is/v1/subtitle/find/file/name/man.of.steel.2013.720p.bluray.x264-felony.mkv"
        alternative_url = "https://api.subt.is/v1/subtitle/file/alternative/man.of.steel.2013.720p.bluray.x264-felony.mkv"
        provider = self.make_provider(
            {
                name_url: None,
                alternative_url: self.load_response(),
            }
        )

        results = provider.search(video, [{"alpha3": "spa"}], {})

        self.assertEqual(provider.http_client.json_gets, [name_url, alternative_url])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["method"], "alternative")
        self.assertEqual(results[0]["release_info"], "Man of Steel 2013 720p BluRay x264-FELONY [fuzzy match]")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertEqual(results[0]["score"], 40)
        self.assertEqual(results[0]["score_without_hash"], 40)

    def test_search_uses_size_between_hash_and_filename(self):
        video = self.load_video()
        video["hashes"] = {}
        bytes_url = "https://api.subt.is/v1/subtitle/find/file/bytes/7033732714"
        provider = self.make_provider({bytes_url: self.load_response()})

        results = provider.search(video, [{"alpha3": "spa"}], {})

        self.assertEqual(provider.http_client.json_gets, [bytes_url])
        self.assertEqual(results[0]["provider_payload"]["method"], "bytes")
        self.assertEqual(results[0]["score"], 60)
        self.assertEqual(results[0]["score_without_hash"], 60)

    def test_search_normalizes_alpha2_only_spanish_to_spa(self):
        video = self.load_video()
        hash_url = "https://api.subt.is/v1/subtitle/find/file/hash/5b8f8f4e41ccb21e"
        provider = self.make_provider({hash_url: self.load_response()})

        results = provider.search(video, [{"alpha2": "es"}], {})

        self.assertEqual(results[0]["language"]["alpha3"], "spa")
        self.assertEqual(results[0]["language"]["alpha2"], "es")

    def test_search_returns_empty_for_episode_or_non_spanish_language(self):
        provider = self.make_provider()
        video = self.load_video()

        self.assertEqual(provider.search({**video, "kind": "episode"}, [{"alpha3": "spa"}], {}), [])
        self.assertEqual(provider.search(video, [{"alpha3": "eng"}], {}), [])
        self.assertEqual(provider.http_client.json_gets, [])

    def test_search_skips_forced_or_hearing_impaired_spanish_requests(self):
        provider = self.make_provider()
        video = self.load_video()

        self.assertEqual(
            provider.search(video, [{"alpha3": "spa", "alpha2": "es", "hi": True}], {}),
            [],
        )
        self.assertEqual(
            provider.search(video, [{"alpha3": "spa", "alpha2": "es", "forced": True}], {}),
            [],
        )
        self.assertEqual(provider.http_client.json_gets, [])

    def test_search_continues_cascade_after_not_found(self):
        video = self.load_video()
        hash_url = "https://api.subt.is/v1/subtitle/find/file/hash/5b8f8f4e41ccb21e"
        bytes_url = "https://api.subt.is/v1/subtitle/find/file/bytes/7033732714"
        provider = self.make_provider(
            {
                hash_url: self.module.SubtisNotFound("missing"),
                bytes_url: self.load_response(),
            }
        )

        results = provider.search(video, [{"alpha3": "spa"}], {})

        self.assertEqual(provider.http_client.json_gets, [hash_url, bytes_url])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["method"], "bytes")

    def test_search_surfaces_transient_authoritative_lookup_failures(self):
        video = self.load_video()
        hash_url = "https://api.subt.is/v1/subtitle/find/file/hash/5b8f8f4e41ccb21e"
        provider = self.make_provider({hash_url: ValueError("invalid json")})

        with self.assertRaisesRegex(ValueError, "invalid json"):
            provider.search(video, [{"alpha3": "spa"}], {})

    def test_search_ignores_payload_without_subtitle_link(self):
        video = self.load_video()
        hash_url = "https://api.subt.is/v1/subtitle/find/file/hash/5b8f8f4e41ccb21e"
        bytes_url = "https://api.subt.is/v1/subtitle/find/file/bytes/7033732714"
        name_url = "https://api.subt.is/v1/subtitle/find/file/name/man.of.steel.2013.720p.bluray.x264-felony.mkv"
        alternative_url = "https://api.subt.is/v1/subtitle/file/alternative/man.of.steel.2013.720p.bluray.x264-felony.mkv"
        provider = self.make_provider(
            {
                hash_url: {"subtitle": {}, "title": {"title_name": "Man of Steel"}},
                bytes_url: None,
                name_url: None,
                alternative_url: None,
            }
        )

        self.assertEqual(provider.search(video, [{"alpha3": "spa"}], {}), [])

    def test_download_returns_direct_subtitle_bytes(self):
        body = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHola\r\n"
        url = "https://api.subt.is/v1/subtitle/download/man-of-steel-es.srt"
        provider = self.make_provider(bytes_by_url={url: body})

        result = provider.download({"provider": "subtis", "schema": 1, "download_url": url, "format": "srt"}, {}, {})
        decoded = base64.b64decode(result["content_b64"].encode("ascii"), validate=True)

        self.assertEqual(provider.http_client.bytes_gets, [url])
        self.assertEqual(decoded, body)
        self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])

    def test_download_requires_subtis_payload(self):
        provider = self.make_provider()

        with self.assertRaisesRegex(ValueError, "download_url"):
            provider.download({"provider": "subtis", "schema": 1}, {}, {})
        with self.assertRaisesRegex(ValueError, "provider"):
            provider.download({"provider": "other", "schema": 1, "download_url": "https://example.test/a.srt"}, {}, {})

    def test_download_rejects_html_and_returns_archives_as_archive_b64(self):
        import io
        import zipfile

        url = "https://api.subt.is/v1/subtitle/download/man-of-steel-es.srt"
        html_provider = self.make_provider(bytes_by_url={url: b"<!doctype html><html><body>err</body></html>"})
        with self.assertRaisesRegex(ValueError, "HTML"):
            html_provider.download({"provider": "subtis", "schema": 1, "download_url": url}, {}, {})

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("movie.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHola\n")
        for archive in (buf.getvalue(), b"Rar!\x1a\x07\x00rarbody", b"7z\xbc\xaf\x27\x1c7zbody"):
            p = self.make_provider(bytes_by_url={url: archive})
            res = p.download({"provider": "subtis", "schema": 1, "download_url": url}, {}, {})
            self.assertEqual(base64.b64decode(res["archive_b64"]), archive)
            self.assertEqual(res["archive_sha256"], hashlib.sha256(archive).hexdigest())
            self.assertNotIn("content_b64", res)

    def test_http_client_closes_http_error_enforces_allowlist_and_read_cap(self):
        import io
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        client = self.module.SubtisHttpClient()
        for bad in ("file:///etc/passwd", "http://api.subt.is/v1/x", "https://evil.example/sub.srt"):
            with self.assertRaises(ValueError):
                client.get_bytes(bad)
            with self.assertRaises(ValueError):
                client.get_json(bad)

        # Supabase storage HTTPS URLs are allowed for downloads/redirects, not for API JSON.
        with self.assertRaises(ValueError):
            client.get_json("https://proj.supabase.co/storage/v1/object/public/subtitles/a.srt")

        dl_handler = next(
            h for h in client._download_opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        req = urllib.request.Request("https://api.subt.is/v1/subtitle/link/1")
        redirected = dl_handler.redirect_request(
            req, None, 302, "Found", {}, "https://proj.supabase.co/storage/v1/object/public/subtitles/a.srt"
        )
        self.assertIsNotNone(redirected)
        with self.assertRaises(ValueError):
            dl_handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/a.srt")

        closed = []

        class FakeFP(io.BytesIO):
            def close(self):
                closed.append(True)
                super().close()

        err = urllib.error.HTTPError("https://api.subt.is/v1/x", 404, "Not Found", {}, FakeFP(b""))
        with patch.object(client._json_opener, "open", side_effect=err):
            with self.assertRaises(self.module.SubtisNotFound):
                client.get_json("https://api.subt.is/v1/subtitle/find/file/name/a.mkv")
        self.assertTrue(closed)

        class BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                return b"z" * (n if n > 0 else 100)

        with patch.object(self.module, "_MAX_DOWNLOAD_BYTES", 16), patch.object(
            client._download_opener, "open", return_value=BigResp()
        ):
            with self.assertRaisesRegex(ValueError, "size limit"):
                client.get_bytes("https://api.subt.is/v1/subtitle/link/1")


if __name__ == "__main__":
    unittest.main()
