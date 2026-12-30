"""Unit tests for the Xunlei Oracle Subtitle API catalog provider."""

import base64
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "xunlei"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

SRT_BYTES = b"1\r\n00:00:01,000 --> 00:00:02,500\r\n\xc5\xc9\xc0\xad\xc3\xc9\r\n"
ASS_BYTES = b"[Script Info]\r\nTitle: Test\r\n[Events]\r\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\r\n"


def load_provider_module():
    spec = importlib.util.spec_from_file_location("xunlei_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _encode_body(body):
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


class FakeHttpClient:
    def __init__(self, responses=None):
        self.timeout = 15
        self.download_timeout = 30
        self.responses = list(responses or [])
        self.calls = []

    def get(self, url, *, timeout=None, max_bytes=None, accept=None):
        self.calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes, "accept": accept})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, content_type, body = item
        return status, content_type, _encode_body(body)


class XunleiProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_provider_module()
        cls.movie_fixture = (FIXTURE_DIR / "xunlei_search_interstellar.json").read_bytes()
        cls.episode_fixture = (FIXTURE_DIR / "xunlei_search_breaking_bad_s01e01.json").read_bytes()

    def make_provider(self, responses=None):
        return self.module.XunleiProvider(http_client=FakeHttpClient(responses))

    def test_compute_xunlei_cid_small_and_large_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            small_path = os.path.join(tmpdir, "small.mkv")
            small_data = b"A" * 1024
            Path(small_path).write_bytes(small_data)
            self.assertEqual(
                self.module.compute_xunlei_cid(small_path),
                hashlib.sha1(small_data).hexdigest().upper(),
            )

            large_path = os.path.join(tmpdir, "large.mkv")
            # 120 KB (> 0xF000 = 61440 bytes)
            size = 120_000
            head = b"H" * 0x5000
            mid_start = size // 3
            tail_start = size - 0x5000
            buf = bytearray(b"X" * size)
            buf[0:0x5000] = head
            buf[mid_start : mid_start + 0x5000] = b"M" * 0x5000
            buf[tail_start : tail_start + 0x5000] = b"T" * 0x5000
            Path(large_path).write_bytes(bytes(buf))

            expected = hashlib.sha1(head + (b"M" * 0x5000) + (b"T" * 0x5000)).hexdigest().upper()
            self.assertEqual(self.module.compute_xunlei_cid(large_path), expected)

            empty_path = os.path.join(tmpdir, "empty.mkv")
            Path(empty_path).write_bytes(b"")
            self.assertIsNone(self.module.compute_xunlei_cid(empty_path))
            self.assertIsNone(self.module.compute_xunlei_cid(os.path.join(tmpdir, "missing.mkv")))

    def test_extract_video_cid_prefers_hashes_then_local_file(self):
        cid = "0123456789abcdef0123456789abcdef01234567"
        self.assertEqual(
            self.module.extract_video_cid({"hashes": {"xunlei": cid}}),
            cid.upper(),
        )
        # Invalid CID string falls back to None when no file exists.
        self.assertIsNone(self.module.extract_video_cid({"hashes": {"xunlei": "not-a-cid"}}))

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "movie.mkv")
            Path(path).write_bytes(b"hello world")
            self.assertEqual(
                self.module.extract_video_cid({"name": path}),
                hashlib.sha1(b"hello world").hexdigest().upper(),
            )

    def test_build_name_queries_for_movie_and_episode_including_season_zero(self):
        self.assertEqual(
            self.module.build_name_queries(
                {
                    "kind": "movie",
                    "name": "/movies/Interstellar.2014.1080p.BluRay.x264.mkv",
                    "title": "Interstellar",
                    "year": 2014,
                }
            ),
            ["Interstellar.2014.1080p.BluRay.x264.mkv", "Interstellar.2014"],
        )
        self.assertEqual(
            self.module.build_name_queries(
                {
                    "kind": "episode",
                    "series": "Breaking Bad",
                    "season": 0,
                    "episode": 2,
                }
            ),
            ["Breaking Bad.S00E02"],
        )

    def test_parse_item_languages_handles_monolingual_bilingual_and_fallback(self):
        self.assertEqual(self.module.parse_item_languages({"languages": ["简体"]}), (["chs"], False))
        self.assertEqual(self.module.parse_item_languages({"languages": ["繁体"]}), (["cht"], False))
        self.assertEqual(self.module.parse_item_languages({"languages": ["英语"]}), (["eng"], False))
        self.assertEqual(
            self.module.parse_item_languages({"languages": ["English, 英文"]}),
            (["eng"], False),
        )
        self.assertEqual(
            self.module.parse_item_languages({"languages": ["简体&英语"]}),
            (["chs", "eng"], True),
        )
        self.assertEqual(
            self.module.parse_item_languages({"languages": ["英语&繁体"]}),
            (["eng", "cht"], True),
        )
        self.assertEqual(
            self.module.parse_item_languages(
                {"languages": [""], "name": "Movie.2014.chs&eng.srt", "simple_name": "中英[SRT]"}
            ),
            (["chs", "eng"], True),
        )
        self.assertEqual(
            self.module.parse_item_languages({"languages": ["其他"], "name": "unknown.srt", "simple_name": ""}),
            ([], False),
        )

    def test_parse_search_response_filters_unsupported_formats_and_disallowed_hosts(self):
        payload = {
            "code": 0,
            "data": [
                {
                    "cid": "A" * 40,
                    "url": "https://subtitle.v.geilijiasu.com/AA/AA/valid.srt",
                    "ext": "srt",
                    "name": "valid.srt",
                    "languages": ["简体"],
                },
                {
                    "cid": "B" * 40,
                    "url": "https://sub.xmp.sandai.net/dead/sub.srt",
                    "ext": "srt",
                    "name": "dead_host.srt",
                    "languages": ["简体"],
                },
                {
                    "cid": "C" * 40,
                    "url": "https://subtitle.v.geilijiasu.com/CC/CC/legacy.smi",
                    "ext": "smi",
                    "name": "legacy.smi",
                    "languages": ["简体"],
                },
                {
                    "cid": "D" * 40,
                    "url": "https://evil.example/sub.srt",
                    "ext": "srt",
                    "name": "evil.srt",
                    "languages": ["简体"],
                },
            ],
        }
        items = self.module.parse_search_response(_encode_body(payload))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["cid"], "A" * 40)

        with self.assertRaises(self.module.ServiceUnavailable):
            self.module.parse_search_response(b"not json")
        with self.assertRaises(self.module.ServiceUnavailable):
            self.module.parse_search_response(b'{"code": 500, "data": []}')

    def test_search_movie_fixture_returns_chs_cht_eng_and_bilingual(self):
        provider = self.make_provider([(200, "application/json", self.movie_fixture)])
        video = {
            "kind": "movie",
            "name": "Interstellar.2014.1080p.BluRay.x264.mkv",
            "title": "Interstellar",
            "year": 2014,
            "resolution": "1080p",
            "source": "Blu-ray",
            "video_codec": "H.264",
        }
        langs = [
            {"alpha3": "zho", "alpha2": "zh"},
            {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"},
            {"alpha3": "eng", "alpha2": "en"},
        ]
        results = provider.search(video, langs, {})
        self.assertGreaterEqual(len(results), 6)

        returned_langs = {(r["language"]["alpha3"], r["language"].get("country_alpha2")) for r in results}
        self.assertEqual(returned_langs, {("zho", None), ("zho", "TW"), ("eng", None)})
        self.assertTrue(any(r["display"]["bilingual"] for r in results))
        self.assertTrue(any(r["provider_payload"]["format"] == "ass" for r in results))
        self.assertTrue(any(r["provider_payload"]["format"] == "srt" for r in results))

        for item in results:
            self.assertEqual(item["provider"], "xunlei")
            self.assertFalse(item["language"]["hi"])
            self.assertFalse(item["language"]["forced"])
            self.assertFalse(item["hearing_impaired"])
            self.assertFalse(item["hearing_impaired_verifiable"])
            self.assertFalse(item["hash_verifiable"])
            self.assertTrue(item["provider_payload"]["download_url"].startswith("https://subtitle.v.geilijiasu.com/"))

    def test_search_cid_hit_marks_hash_verifiable_and_falls_back_when_empty(self):
        cid = "A" * 40
        video = {
            "kind": "movie",
            "title": "Interstellar",
            "year": 2014,
            "hashes": {"xunlei": cid},
        }
        # 1. CID returns results directly -> no name query made
        p_hit = self.make_provider([(200, "application/json", self.movie_fixture)])
        results = p_hit.search(video, [{"alpha3": "zho"}], {})
        self.assertTrue(results)
        self.assertEqual(len(p_hit.http_client.calls), 1)
        self.assertIn(f"cid={cid}", p_hit.http_client.calls[0]["url"])
        self.assertTrue(all(r["hash_verifiable"] for r in results))
        self.assertTrue(all("hash" in r["matches"] for r in results))
        self.assertTrue(all(r["score"] == 100 for r in results))

        # 2. CID returns empty -> falls back to name query
        p_fallback = self.make_provider(
            [
                (200, "application/json", {"code": 0, "data": []}),
                (200, "application/json", self.movie_fixture),
            ]
        )
        results_fb = p_fallback.search(video, [{"alpha3": "zho"}], {})
        self.assertTrue(results_fb)
        self.assertEqual(len(p_fallback.http_client.calls), 2)
        self.assertIn(f"cid={cid}", p_fallback.http_client.calls[0]["url"])
        self.assertIn("name=Interstellar.2014", p_fallback.http_client.calls[1]["url"])
        self.assertTrue(all(not r["hash_verifiable"] for r in results_fb))

    def test_search_episode_fixture_matches_and_filters_wrong_episodes(self):
        # Inject one wrong-episode row alongside the real Breaking Bad S01E01 fixture.
        parsed = json.loads(self.episode_fixture.decode("utf-8"))
        parsed["data"].insert(
            0,
            {
                "cid": "F" * 40,
                "url": "https://subtitle.v.geilijiasu.com/FF/FF/wrong.srt",
                "ext": "srt",
                "name": "Breaking.Bad.S01E02.1080p.BluRay.x264.srt",
                "simple_name": "简体[SRT]绝命毒师S01E02",
                "languages": ["简体"],
            },
        )
        provider = self.make_provider([(200, "application/json", parsed)])
        video = {
            "kind": "episode",
            "name": "Breaking.Bad.S01E01.1080p.BluRay.x264.mkv",
            "series": "Breaking Bad",
            "season": 1,
            "episode": 1,
        }
        results = provider.search(video, [{"alpha3": "zho"}], {})
        self.assertTrue(results)
        self.assertFalse(any(r["provider_payload"]["cid"] == "F" * 40 for r in results))
        self.assertTrue(any({"series", "season", "episode"} <= set(r["matches"]) for r in results))
        self.assertTrue(all(r["provider_payload"]["season"] == 1 for r in results))
        self.assertTrue(all(r["provider_payload"]["episode"] == 1 for r in results))

    def test_search_skips_forced_hi_unsupported_languages_and_media(self):
        provider = self.make_provider()
        movie = {"kind": "movie", "title": "Interstellar", "year": 2014}
        self.assertEqual(provider.search(movie, [{"alpha3": "zho", "hi": True}], {}), [])
        self.assertEqual(provider.search(movie, [{"alpha3": "zho", "forced": True}], {}), [])
        self.assertEqual(provider.search(movie, [{"alpha3": "fra"}], {}), [])
        self.assertEqual(provider.search({"kind": "series", "title": "Show"}, [{"alpha3": "zho"}], {}), [])
        self.assertEqual(provider.http_client.calls, [])

    def test_download_direct_subtitle_preserves_raw_bytes_and_leaves_encoding_none(self):
        url = "https://subtitle.v.geilijiasu.com/00/78/00780928222DF7A57CCF1598B70671A87D51A615.srt"
        provider = self.make_provider([(200, "application/octet-stream", SRT_BYTES)])
        res = provider.download({"provider": "xunlei", "schema": 1, "download_url": url, "format": "srt"}, {}, {})
        self.assertFalse(res["empty"])
        self.assertIsNone(res["encoding"])
        self.assertEqual(res["format"], "srt")
        self.assertEqual(res["content_type"], "application/x-subrip")
        self.assertEqual(base64.b64decode(res["content_b64"].encode("ascii")), SRT_BYTES)
        self.assertEqual(res["content_sha256"], hashlib.sha256(SRT_BYTES).hexdigest())

        ass_url = "https://subtitle.v.geilijiasu.com/00/B6/00B61E47A0C5F3752C6E8786BEF39C8E5481B21B.ass"
        p_ass = self.make_provider([(200, "application/octet-stream", ASS_BYTES)])
        res_ass = p_ass.download({"provider": "xunlei", "schema": 1, "download_url": ass_url, "format": "ass"}, {}, {})
        self.assertEqual(res_ass["format"], "ass")
        self.assertEqual(res_ass["content_type"], "text/x-ssa")
        self.assertIsNone(res_ass["encoding"])

    def test_download_archive_passthrough_and_error_rejection(self):
        url = "https://subtitle.v.geilijiasu.com/00/78/sub.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("sub.srt", SRT_BYTES)
        for archive in (buf.getvalue(), b"Rar!\x1a\x07\x00rarbody", b"7z\xbc\xaf\x27\x1c7zbody"):
            p = self.make_provider([(200, "application/octet-stream", archive)])
            res = p.download({"provider": "xunlei", "schema": 1, "download_url": url, "episode": 3}, {}, {})
            self.assertEqual(base64.b64decode(res["archive_b64"]), archive)
            self.assertEqual(res["archive_sha256"], hashlib.sha256(archive).hexdigest())
            self.assertEqual(res["episode"], 3)
            self.assertNotIn("content_b64", res)

        # 404 returns empty payload
        p404 = self.make_provider([(404, "text/plain", b"Not Found")])
        gone = p404.download({"provider": "xunlei", "schema": 1, "download_url": url, "format": "srt"}, {}, {})
        self.assertTrue(gone["empty"])
        self.assertEqual(gone["content_b64"], "")

        # Empty 200, HTML, JSON error, 502 raise ServiceUnavailable
        for bad in (
            (200, "application/octet-stream", b""),
            (200, "text/html", b"<!DOCTYPE html><html><body>Error</body></html>"),
            (200, "application/json", b'{"code": -1, "message": "expired"}'),
            (502, "text/html", b"<html>Bad Gateway</html>"),
        ):
            with self.subTest(bad=bad):
                p_bad = self.make_provider([bad])
                with self.assertRaises(self.module.ServiceUnavailable):
                    p_bad.download({"provider": "xunlei", "schema": 1, "download_url": url}, {}, {})

    def test_url_allowlist_and_redirect_guard_hardening(self):
        client = self.module.XunleiHttpClient()
        for bad_url in (
            "file:///etc/passwd",
            "http://api-shoulei-ssl.xunlei.com/oracle/subtitle?name=test",
            "http://subtitle.v.geilijiasu.com/00/78/test.srt",
            "https://sub.xmp.sandai.net/test.srt",
            "https://evil.example/sub.srt",
            "https://subtitle.v.geilijiasu.com:8443/sub.srt",
            "https://user:pass@subtitle.v.geilijiasu.com/sub.srt",
            "https://subtitle.v.geilijiasu.com/sub.srt\n",
            "https://.geilijiasu.com/sub.srt",
            "https://a..geilijiasu.com/sub.srt",
            "https://subtitle.v.geilijiasu.com./sub.srt",
            "https://evil.example\\.geilijiasu.com/sub.srt",
            "https://sub_bad.geilijiasu.com/sub.srt",
            "https://subtitle.v.geilijiasu.com/sub\r\n.srt",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    client.get(bad_url)

        guard = self.module._XunleiRedirectGuard()
        req = urllib.request.Request("https://subtitle.v.geilijiasu.com/00/78/a.srt")
        allowed = guard.redirect_request(
            req, None, 302, "Found", {}, "https://cdn2.geilijiasu.com/00/78/a.srt"
        )
        self.assertIsNotNone(allowed)
        fake_fp = mock.Mock()
        with self.assertRaises(ValueError):
            guard.redirect_request(req, fake_fp, 302, "Found", {}, "https://evil.example/steal")
        fake_fp.close.assert_called_once()

        # Max bytes enforced
        class _TooLargeResponse:
            status = 200
            headers = {"Content-Type": "application/octet-stream"}

            def read(self, n=-1):
                return b"x" * n

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with mock.patch.object(client._opener, "open", return_value=_TooLargeResponse()):
            with self.assertRaisesRegex(ValueError, "size limit"):
                client.get("https://subtitle.v.geilijiasu.com/00/78/big.srt", max_bytes=16)

    def test_regex_parsers_stay_linear_on_adversarial_inputs(self):
        adversarial = "s" + ("0" * 40000) + "e" + ("1" * 40000) + "x"
        start = time.perf_counter()
        self.assertFalse(
            self.module._names_other_episode(
                {"kind": "episode", "season": 1, "episode": 1},
                adversarial,
            )
        )
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.05)

    def test_manifest_matches_provider_py_hashes(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_id"], "xunlei")
        self.assertEqual(manifest["secret_fields"], [])
        self.assertEqual(manifest["dependencies"]["requirements"], [])
        actual_sha = hashlib.sha256((PROVIDER_DIR / "provider.py").read_bytes()).hexdigest()
        self.assertEqual(manifest["files"]["provider.py"], actual_sha)


if __name__ == "__main__":
    unittest.main()
