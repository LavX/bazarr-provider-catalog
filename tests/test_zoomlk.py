"""Unit tests for the Zoom.lk catalog provider."""

import base64
import hashlib
import importlib.util
import io
import json
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def _load_provider():
    path = ROOT / "providers" / "zoomlk" / "provider.py"
    spec = importlib.util.spec_from_file_location("zoomlk_provider", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(self, body):
        self._body = body

    def read(self, limit=-1):
        if limit is None or limit < 0:
            return self._body
        return self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ZoomLkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider()
        cls.dunkirk_posts = json.loads((FIXTURES / "zoomlk_search_dunkirk.json").read_text(encoding="utf-8"))
        cls.jinx_posts = json.loads((FIXTURES / "zoomlk_post_jinx_imdb.json").read_text(encoding="utf-8"))
        cls.citadel_posts = json.loads((FIXTURES / "zoomlk_search_citadel_s02e07.json").read_text(encoding="utf-8"))

    def test_build_queries(self):
        self.assertEqual(self.mod._build_queries({"kind": "movie", "title": "Dunkirk"}), ["Dunkirk"])
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Citadel", "season": 2, "episode": 7}),
            ["Citadel S02 E07", "Citadel S02E07", "Citadel S02"],
        )
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Show", "season": 0, "episode": 1}),
            ["Show S00 E01", "Show S00E01", "Show S00"],
        )
        self.assertEqual(self.mod._build_queries({"kind": "movie"}), [])
        self.assertEqual(self.mod._build_queries({"kind": "episode", "series": "Citadel", "season": 2}), [])

    def test_parse_captured_fixtures(self):
        dunkirk_rows = self.mod.parse_search_posts(self.dunkirk_posts)
        self.assertGreaterEqual(len(dunkirk_rows), 1)
        row = next(r for r in dunkirk_rows if "dunkirk" in r["title"].lower())
        self.assertEqual(row["year"], 2017)
        self.assertEqual(row["download_url"], "https://zoom.lk/sub-download/5422")
        self.assertEqual(row["download_id"], "5422")

        jinx_rows = self.mod.parse_search_posts(self.jinx_posts)
        self.assertEqual(len(jinx_rows), 1)
        self.assertEqual(jinx_rows[0]["imdb_id"], "tt36398784")
        self.assertEqual(jinx_rows[0]["download_url"], "https://zoom.lk/sub-download/33858")

        citadel_rows = self.mod.parse_search_posts(self.citadel_posts)
        ep = next(r for r in citadel_rows if r["season"] == 2 and r["episode"] == 7)
        self.assertEqual(ep["download_url"], "https://zoom.lk/sub-download/31555")

    def test_language_sinhala_only(self):
        self.assertEqual(self.mod._requested_languages([{"alpha3": "eng"}]), [])
        sin = self.mod._requested_languages([{"alpha3": "sin"}])
        self.assertEqual(len(sin), 1)
        self.assertEqual(sin[0], {"alpha3": "sin", "alpha2": "si", "hi": False, "forced": False})
        si = self.mod._requested_languages([{"alpha2": "si"}])
        self.assertEqual(si[0]["alpha3"], "sin")

    def test_search_movie_imdb_episode_and_forced_hi(self):
        provider = self.mod.ZoomLkProvider()

        jinx_raw = json.dumps(self.jinx_posts).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=jinx_raw):
            res = provider.search(
                {"kind": "movie", "title": "Jinx", "year": 2026, "imdb_id": "tt36398784"},
                [{"alpha3": "sin", "hi": False, "forced": False}],
                {},
            )
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["language"], {"alpha3": "sin", "alpha2": "si", "hi": False, "forced": False})
            self.assertIn("imdb_id", res[0]["matches"])
            self.assertIn("title", res[0]["matches"])
            self.assertIn("year", res[0]["matches"])

            # IMDb mismatch rejected
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Jinx", "year": 2026, "imdb_id": "tt0000001"},
                    [{"alpha3": "sin"}],
                    {},
                ),
                [],
            )

            # Forced-only and HI-only rejected on normal sub
            self.assertEqual(
                provider.search({"kind": "movie", "title": "Jinx", "year": 2026}, [{"alpha3": "sin", "forced": True}], {}),
                [],
            )
            self.assertEqual(
                provider.search({"kind": "movie", "title": "Jinx", "year": 2026}, [{"alpha3": "sin", "hi": True}], {}),
                [],
            )

        citadel_raw = json.dumps(self.citadel_posts).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=citadel_raw):
            ep_res = provider.search(
                {"kind": "episode", "series": "Citadel", "season": 2, "episode": 7},
                [{"alpha3": "sin"}],
                {},
            )
            self.assertEqual(len(ep_res), 1)
            self.assertIn("series", ep_res[0]["matches"])
            self.assertIn("season", ep_res[0]["matches"])
            self.assertIn("episode", ep_res[0]["matches"])

            # Wrong episode rejected
            self.assertEqual(
                provider.search(
                    {"kind": "episode", "series": "Citadel", "season": 2, "episode": 8},
                    [{"alpha3": "sin"}],
                    {},
                ),
                [],
            )

    def test_download_rar_zip_and_errors(self):
        provider = self.mod.ZoomLkProvider()

        rar_bytes = b"Rar!\x1a\x07\x00" + b"sinhala-rar-data"
        with mock.patch.object(provider, "_http_get", return_value=rar_bytes):
            dl = provider.download(
                {"download_url": "https://zoom.lk/sub-download/5422"},
                {"alpha3": "sin"},
                {},
            )
        self.assertEqual(base64.b64decode(dl["archive_b64"]), rar_bytes)
        self.assertEqual(dl["archive_sha256"], hashlib.sha256(rar_bytes).hexdigest())
        self.assertIsNone(dl["episode"])
        self.assertNotIn("encoding", dl)

        ep_zip = _zip_bytes(
            {
                "Citadel.S02E06.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp6\n",
                "Citadel.S02E07.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp7\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=ep_zip):
            dl_zip = provider.download(
                {"download_url": "https://zoom.lk/sub-download/31555", "season": 2, "episode": 7},
                {"alpha3": "sin"},
                {},
            )
        self.assertEqual(dl_zip["member"], "Citadel.S02E07.srt")

        for bad in (b"", b"<!doctype html><html><body>Error</body></html>"):
            with mock.patch.object(provider, "_http_get", return_value=bad):
                with self.assertRaises(ValueError):
                    provider.download({"download_url": "https://zoom.lk/sub-download/5422"}, {"alpha3": "sin"}, {})

    def test_security_allowlist_redirect_and_linear_parsing(self):
        provider = self.mod.ZoomLkProvider()
        for bad_url in (
            "",
            " https://zoom.lk/sub-download/1",
            "https://zoom.lk/sub-download/1\r\n",
            "https://zoom.lk/sub-download/1\x00",
            "https://evil.example\\.zoom.lk/sub-download/1",
            "https://.zoom.lk/sub-download/1",
            "https://a..zoom.lk/sub-download/1",
            "http://zoom.lk/sub-download/1",
            "https://evil.example/sub-download/1",
            "https://user:pass@zoom.lk/sub-download/1",
            "https://zoom.lk:8080/sub-download/1",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.mod._verify_zoomlk_url(bad_url)

        guard = next(h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://zoom.lk/sub-download/5422")
        ok = guard.redirect_request(req, None, 302, "Found", {}, "https://www.zoom.lk/files/5422.rar")
        self.assertEqual(ok.full_url, "https://www.zoom.lk/files/5422.rar")
        with self.assertRaises(ValueError):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/5422.rar")

        with mock.patch.object(provider._opener, "open", return_value=_FakeHTTPResponse(b"x" * 20)):
            with self.assertRaises(ValueError):
                provider._http_get("https://zoom.lk/sub-download/5422", max_bytes=10)

        adversarial = [
            {
                "id": 1,
                "link": "https://zoom.lk/a/",
                "title": {"rendered": "Title " + ("0" * 30000)},
                "content": {"rendered": '<a href="/sub-download/1">' * 5000},
                "categories": [13],
            }
        ]
        start = time.perf_counter()
        self.mod.parse_search_posts(adversarial)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_forced_only_zip_rejected_for_normal_request(self):
        provider = self.mod.ZoomLkProvider()
        forced_only_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF1\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=forced_only_zip):
            with self.assertRaises(ValueError):
                provider.download(
                    {"download_url": "https://zoom.lk/sub-download/31555", "season": 1, "episode": 1, "forced": False},
                    {"alpha3": "sin", "forced": False},
                    {},
                )
        mixed_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF1\n",
                "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nN1\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=mixed_zip):
            dl = provider.download(
                {"download_url": "https://zoom.lk/sub-download/31555", "season": 1, "episode": 1, "forced": False},
                {"alpha3": "sin", "forced": False},
                {},
            )
        self.assertEqual(dl["member"], "Show.S01E01.srt")

    def test_direct_non_srt_subtitle_link_preserves_format(self):
        provider = self.mod.ZoomLkProvider()
        ass_body = b"[Script Info]\nTitle: Test\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hi\n"
        posts = [
            {
                "id": 999,
                "link": "https://zoom.lk/dunkirk-2017-sinhala-subtitles/",
                "title": {"rendered": "Dunkirk (2017) Sinhala Subtitles"},
                "content": {
                    "rendered": '<p>https://www.imdb.com/title/tt5013056/</p>'
                    '<a href="https://zoom.lk/wp-content/uploads/dunkirk.ass">Download</a>'
                },
            }
        ]
        with mock.patch.object(provider, "_http_get", return_value=json.dumps(posts).encode("utf-8")):
            results = provider.search(
                {"kind": "movie", "title": "Dunkirk", "year": 2017, "imdb_id": "tt5013056"},
                [{"alpha3": "sin"}],
                {},
            )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["filename"].endswith(".ass"))
        with mock.patch.object(provider, "_http_get", return_value=ass_body):
            dl = provider.download(results[0]["provider_payload"], {"alpha3": "sin"}, {})
        self.assertEqual(dl["format"], "ass")


if __name__ == "__main__":
    unittest.main()
