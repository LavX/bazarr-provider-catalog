"""Unit tests for the Legendei catalog provider."""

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
    path = ROOT / "providers" / "legendei" / "provider.py"
    spec = importlib.util.spec_from_file_location("legendei_provider", path)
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


class LegendeiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider()
        cls.inception_posts = json.loads((FIXTURES / "legendei_search_inception.json").read_text(encoding="utf-8"))
        cls.bb_posts = json.loads((FIXTURES / "legendei_search_breaking_bad_s01e01.json").read_text(encoding="utf-8"))
        cls.sherlock_posts = json.loads((FIXTURES / "legendei_search_sherlock_s01.json").read_text(encoding="utf-8"))

    def test_build_queries(self):
        self.assertEqual(
            self.mod._build_queries({"kind": "movie", "title": "Inception", "original_title": "A Origem"}),
            ["Inception", "A Origem"],
        )
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1}),
            ["Breaking Bad S01E01", "Breaking Bad S01"],
        )
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Show", "season": 0, "episode": 2}),
            ["Show S00E02", "Show S00"],
        )
        self.assertEqual(self.mod._build_queries({"kind": "movie"}), [])
        self.assertEqual(self.mod._build_queries({"kind": "episode", "series": "Show", "season": 1}), [])
        self.assertEqual(self.mod._build_queries({"kind": "other", "title": "X"}), [])

    def test_parse_captured_movie_and_episode_fixtures(self):
        movie_rows = self.mod.parse_search_posts(self.inception_posts)
        self.assertGreaterEqual(len(movie_rows), 2)
        self.assertEqual(movie_rows[0]["original_title"], "Inception")
        self.assertEqual(movie_rows[0]["year"], 2010)
        self.assertIn("?download=", movie_rows[0]["download_url"])
        self.assertTrue(movie_rows[0]["download_url"].startswith("https://legendei.net/"))

        ep_rows = self.mod.parse_search_posts(self.bb_posts)
        bb = next(row for row in ep_rows if "breaking bad" in row["title"].lower())
        self.assertEqual(bb["season"], 1)
        self.assertEqual(bb["episode"], 1)
        self.assertEqual(bb["original_title"], "Breaking Bad")

        pack_rows = self.mod.parse_search_posts(self.sherlock_posts)
        sherlock = next(row for row in pack_rows if "sherlock" in row["title"].lower())
        self.assertEqual(sherlock["season"], 1)
        self.assertIsNone(sherlock["episode"])
        self.assertTrue(sherlock["is_pack"])

    def test_excludes_non_pt_br_categories(self):
        posts = [
            {
                "id": 1,
                "slug": "test-pt-pt",
                "link": "https://legendei.net/test-pt-pt/",
                "title": {"rendered": "Inception 2010"},
                "content": {"rendered": '<a href="https://legendei.net/test-pt-pt/?download=11">DL</a>'},
                "categories": [3, 8261],  # PT-PT
            },
            {
                "id": 2,
                "slug": "test-eng",
                "link": "https://legendei.net/test-eng/",
                "title": {"rendered": "Inception 2010"},
                "content": {"rendered": '<a href="https://legendei.net/test-eng/?download=12">DL</a>'},
                "categories": [3, 25526],  # English
            },
            {
                "id": 3,
                "slug": "test-app",
                "link": "https://legendei.net/test-app/",
                "title": {"rendered": "Inception 2010"},
                "content": {"rendered": '<a href="https://legendei.net/test-app/?download=13">DL</a>'},
                "categories": [8112],  # Aplicativos
            },
        ]
        self.assertEqual(self.mod.parse_search_posts(posts), [])

    def test_language_strictly_pt_br_only(self):
        self.assertEqual(self.mod._requested_languages([{"alpha3": "por"}]), [])
        self.assertEqual(self.mod._requested_languages([{"alpha3": "por", "country_alpha2": "PT"}]), [])
        self.assertEqual(self.mod._requested_languages([{"alpha3": "eng"}]), [])

        br = self.mod._requested_languages([{"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False}])
        self.assertEqual(len(br), 1)
        self.assertEqual(br[0]["alpha3"], "por")
        self.assertEqual(br[0]["country_alpha2"], "BR")
        self.assertEqual(br[0]["alpha2"], "pt")

        # Also accepts por-BR shorthand from sdk smoke-test, normalized to alpha3=por, country_alpha2=BR
        shorthand = self.mod._requested_languages([{"alpha3": "por-BR"}])
        self.assertEqual(len(shorthand), 1)
        self.assertEqual(shorthand[0]["alpha3"], "por")
        self.assertEqual(shorthand[0]["country_alpha2"], "BR")

    def test_search_movie_and_forced_hi_filtering(self):
        provider = self.mod.LegendeiProvider()
        raw = json.dumps(self.inception_posts).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=raw):
            results = provider.search(
                {"kind": "movie", "title": "Inception", "year": 2010, "resolution": "2160p", "source": "BluRay"},
                [{"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False}],
                {},
            )
            self.assertEqual(len(results), 3)
            top = results[0]
            self.assertEqual(
                top["language"],
                {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False},
            )
            self.assertEqual(top["provider_payload"]["language"], "por")
            self.assertEqual(top["provider_payload"]["country_alpha2"], "BR")
            self.assertIn("title", top["matches"])
            self.assertIn("year", top["matches"])
            self.assertIn("resolution", top["matches"])
            self.assertFalse(top["hash_verifiable"])
            self.assertFalse(top["hearing_impaired"])

            # Forced-only and HI-only must not match normal subtitles
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Inception", "year": 2010},
                    [{"alpha3": "por", "country_alpha2": "BR", "forced": True}],
                    {},
                ),
                [],
            )
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Inception", "year": 2010},
                    [{"alpha3": "por", "country_alpha2": "BR", "hi": True}],
                    {},
                ),
                [],
            )

    def test_search_episode_and_season_pack(self):
        provider = self.mod.LegendeiProvider()
        bb_raw = json.dumps(self.bb_posts).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=bb_raw):
            res = provider.search(
                {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1},
                [{"alpha3": "por", "country_alpha2": "BR"}],
                {},
            )
            self.assertEqual(len(res), 1)
            self.assertIn("series", res[0]["matches"])
            self.assertIn("season", res[0]["matches"])
            self.assertIn("episode", res[0]["matches"])
            # Wrong episode rejected
            self.assertEqual(
                provider.search(
                    {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 2},
                    [{"alpha3": "por", "country_alpha2": "BR"}],
                    {},
                ),
                [],
            )

        pack_raw = json.dumps(self.sherlock_posts).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=pack_raw):
            res_pack = provider.search(
                {"kind": "episode", "series": "Sherlock", "season": 1, "episode": 3},
                [{"alpha3": "por", "country_alpha2": "BR"}],
                {},
            )
            self.assertGreaterEqual(len(res_pack), 1)
            self.assertIn("season", res_pack[0]["matches"])
            self.assertNotIn("episode", res_pack[0]["matches"])
            self.assertEqual(res_pack[0]["provider_payload"]["episode"], 3)

    def test_download_zip_rar_direct_and_error_bodies(self):
        provider = self.mod.LegendeiProvider()

        # Multi-member episode zip pins unique matching member
        pack_zip = _zip_bytes(
            {
                "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp1\n",
                "Show.S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nEp2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=pack_zip):
            dl = provider.download(
                {"download_url": "https://legendei.net/show/?download=1", "season": 1, "episode": 2},
                {"alpha3": "por", "country_alpha2": "BR"},
                {},
            )
        self.assertEqual(dl["archive_sha256"], hashlib.sha256(pack_zip).hexdigest())
        self.assertEqual(base64.b64decode(dl["archive_b64"]), pack_zip)
        self.assertEqual(dl["member"], "Show.S01E02.srt")
        self.assertNotIn("encoding", dl)

        # Multi-member episode zip missing requested episode rejects
        with mock.patch.object(provider, "_http_get", return_value=pack_zip):
            with self.assertRaises(ValueError):
                provider.download(
                    {"download_url": "https://legendei.net/show/?download=1", "season": 1, "episode": 9},
                    {"alpha3": "por", "country_alpha2": "BR"},
                    {},
                )

        # RAR passthrough defers to host episode selection
        rar_bytes = b"Rar!\x1a\x07\x01\x00" + b"payload"
        with mock.patch.object(provider, "_http_get", return_value=rar_bytes):
            dl_rar = provider.download(
                {"download_url": "https://legendei.net/show/?download=2", "season": 1, "episode": 4},
                {"alpha3": "por", "country_alpha2": "BR"},
                {},
            )
        self.assertEqual(dl_rar["episode"], 4)
        self.assertEqual(dl_rar["archive_sha256"], hashlib.sha256(rar_bytes).hexdigest())

        # Direct SRT has no encoding key and normalizes CRLF
        srt_bytes = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nOla\r\n"
        with mock.patch.object(provider, "_http_get", return_value=srt_bytes):
            dl_srt = provider.download(
                {"download_url": "https://legendei.net/sub.srt", "filename": "sub.srt"},
                {"alpha3": "por", "country_alpha2": "BR"},
                {},
            )
        self.assertEqual(dl_srt["format"], "srt")
        self.assertNotIn("encoding", dl_srt)
        self.assertEqual(base64.b64decode(dl_srt["content_b64"]), srt_bytes.replace(b"\r\n", b"\n"))

        # Empty, HTML, and Cloudflare challenge rejected
        for bad in (b"", b"   ", b"<!doctype html><html><body>404</body></html>", b"<html><title>Just a moment...</title></html>"):
            with mock.patch.object(provider, "_http_get", return_value=bad):
                with self.assertRaises(ValueError):
                    provider.download(
                        {"download_url": "https://legendei.net/show/?download=3"},
                        {"alpha3": "por", "country_alpha2": "BR"},
                        {},
                    )

    def test_security_url_allowlist_and_redirect_guard(self):
        provider = self.mod.LegendeiProvider()
        for bad_url in (
            "",
            " https://legendei.net/inception/",
            "https://legendei.net/inception/ ",
            "https://legendei.net/a\r\nb",
            "https://legendei.net/a\x00b",
            "https://evil.example\\.legendei.net/a.zip",
            "https://.legendei.net/a.zip",
            "https://a..legendei.net/a.zip",
            "http://legendei.net/inception/",
            "https://legendei.tv/inception/",
            "https://evil.example/sub.zip",
            "https://user:pass@legendei.net/sub.zip",
            "https://legendei.net:8443/sub.zip",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.mod._verify_legendei_url(bad_url)
                with self.assertRaises(ValueError):
                    provider.download({"download_url": bad_url}, {"alpha3": "por", "country_alpha2": "BR"}, {})

        guard = next(h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://legendei.net/inception/?download=1")
        ok = guard.redirect_request(req, None, 302, "Found", {}, "https://legendei.net/wp-content/uploads/a.zip")
        self.assertEqual(ok.full_url, "https://legendei.net/wp-content/uploads/a.zip")

        closed = []

        class _FP:
            def close(self):
                closed.append(True)

        with self.assertRaises(ValueError):
            guard.redirect_request(req, _FP(), 302, "Found", {}, "https://legendei.tv/evil.zip")
        self.assertEqual(closed, [True])

    def test_oversized_response_rejected_and_linear_parsing(self):
        provider = self.mod.LegendeiProvider()
        with mock.patch.object(provider._opener, "open", return_value=_FakeHTTPResponse(b"x" * 20)):
            with self.assertRaises(ValueError):
                provider._http_get("https://legendei.net/a.zip", max_bytes=10)

        adversarial = [{"id": 1, "slug": "a", "link": "https://legendei.net/a/", "title": {"rendered": "Show " + ("0" * 40000)}, "content": {"rendered": '<a href="x" ' * 4000}, "categories": [3]}]
        start = time.perf_counter()
        self.mod.parse_search_posts(adversarial)
        self.mod._extract_season_episode("1" + (" " * 25000) + "x")
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_forced_only_zip_rejected_for_normal_request(self):
        provider = self.mod.LegendeiProvider()
        forced_only_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced1\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=forced_only_zip):
            with self.assertRaises(ValueError):
                provider.download(
                    {"download_url": "https://legendei.net/show/?download=1", "season": 1, "episode": 1, "forced": False},
                    {"alpha3": "por", "country_alpha2": "BR", "forced": False},
                    {},
                )
        mixed_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nForced1\n",
                "Show.S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nNormal1\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=mixed_zip):
            dl = provider.download(
                {"download_url": "https://legendei.net/show/?download=1", "season": 1, "episode": 1, "forced": False},
                {"alpha3": "por", "country_alpha2": "BR", "forced": False},
                {},
            )
        self.assertEqual(dl["member"], "Show.S01E01.srt")

    def test_direct_non_srt_subtitle_link_preserves_format(self):
        provider = self.mod.LegendeiProvider()
        vtt_body = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOi\n"
        posts = [
            {
                "id": 777,
                "slug": "inception-2010",
                "link": "https://legendei.net/inception-2010/",
                "title": {"rendered": "Inception (2010)"},
                "content": {
                    "rendered": '<p>Legenda do filme Inception (2010)</p>'
                    '<a href="https://legendei.net/wp-content/uploads/inception.vtt">Download</a>'
                },
                "categories": [3],
            }
        ]
        with mock.patch.object(provider, "_http_get", return_value=json.dumps(posts).encode("utf-8")):
            results = provider.search(
                {"kind": "movie", "title": "Inception", "year": 2010},
                [{"alpha3": "por", "country_alpha2": "BR"}],
                {},
            )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["filename"].endswith(".vtt"))
        with mock.patch.object(provider, "_http_get", return_value=vtt_body):
            dl = provider.download(results[0]["provider_payload"], {"alpha3": "por", "country_alpha2": "BR"}, {})
        self.assertEqual(dl["format"], "vtt")


if __name__ == "__main__":
    unittest.main()
