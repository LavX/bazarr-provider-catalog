"""Unit tests for the BanglaSubtitle catalog provider."""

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
    path = ROOT / "providers" / "banglasubtitle" / "provider.py"
    spec = importlib.util.spec_from_file_location("banglasubtitle_provider", path)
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


class BanglaSubtitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider()
        cls.movies_inception = json.loads((FIXTURES / "banglasubtitle_movies_inception.json").read_text(encoding="utf-8"))
        cls.tvshows_bb = json.loads((FIXTURES / "banglasubtitle_tvshows_breaking_bad.json").read_text(encoding="utf-8"))
        cls.wpdmpro_inception = json.loads((FIXTURES / "banglasubtitle_wpdmpro_inception.json").read_text(encoding="utf-8"))

    def test_build_queries(self):
        self.assertEqual(self.mod._build_queries({"kind": "movie", "title": "Inception"}), ["Inception"])
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 1}),
            ["Breaking Bad"],
        )
        self.assertEqual(
            self.mod._build_queries({"kind": "episode", "series": "Show", "season": 0, "episode": 1}),
            ["Show"],
        )
        self.assertEqual(self.mod._build_queries({"kind": "movie"}), [])
        self.assertEqual(self.mod._build_queries({"kind": "episode", "series": "Show", "season": 1}), [])

    def test_parse_captured_movies_tvshows_and_wpdmpro(self):
        movie_rows = self.mod.parse_media_posts(self.movies_inception, "movie")
        inception = next(r for r in movie_rows if "inception" in r["title"].lower())
        self.assertEqual(inception["year"], 2010)
        self.assertEqual(inception["wpdmdl_id"], 33415)
        self.assertEqual(
            inception["download_url"],
            "https://banglasubtitle.com/download/inception-2010-bangla-subtitle/?wpdmdl=33415",
        )
        self.assertNotIn("refresh=", inception["download_url"])

        tv_rows = self.mod.parse_media_posts(self.tvshows_bb, "episode")
        s01_pack = next(r for r in tv_rows if "breaking bad" in r["title"].lower() and r["season"] == 1)
        self.assertIsNone(s01_pack["episode"])
        self.assertEqual(s01_pack["wpdmdl_id"], 36654)
        s03_e01 = next(r for r in tv_rows if "breaking bad" in r["title"].lower() and r["season"] == 3 and r["episode"] == 1)
        self.assertEqual(s03_e01["wpdmdl_id"], 38334)

        wpdm_rows = self.mod.parse_wpdmpro_posts(self.wpdmpro_inception)
        self.assertEqual(len(wpdm_rows), 1)
        self.assertEqual(wpdm_rows[0]["wpdmdl_id"], 33415)
        self.assertEqual(wpdm_rows[0]["year"], 2010)

    def test_language_bengali_only(self):
        self.assertEqual(self.mod._requested_languages([{"alpha3": "eng"}]), [])
        ben = self.mod._requested_languages([{"alpha3": "ben"}])
        self.assertEqual(ben, [{"alpha3": "ben", "alpha2": "bn", "hi": False, "forced": False}])
        bn = self.mod._requested_languages([{"alpha2": "bn"}])
        self.assertEqual(bn[0]["alpha3"], "ben")

    def test_search_movie_episode_fallback_and_forced_hi(self):
        provider = self.mod.BanglaSubtitleProvider()

        movie_bytes = json.dumps(self.movies_inception).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=movie_bytes):
            res = provider.search(
                {"kind": "movie", "title": "Inception", "year": 2010},
                [{"alpha3": "ben", "hi": False, "forced": False}],
                {},
            )
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["language"], {"alpha3": "ben", "alpha2": "bn", "hi": False, "forced": False})
            self.assertIn("title", res[0]["matches"])
            self.assertIn("year", res[0]["matches"])

            # Forced-only and HI-only rejected on normal sub
            self.assertEqual(
                provider.search({"kind": "movie", "title": "Inception", "year": 2010}, [{"alpha3": "ben", "forced": True}], {}),
                [],
            )
            self.assertEqual(
                provider.search({"kind": "movie", "title": "Inception", "year": 2010}, [{"alpha3": "ben", "hi": True}], {}),
                [],
            )

        # Fallback to wpdmpro when primary endpoint returns empty list
        wpdm_bytes = json.dumps(self.wpdmpro_inception).encode("utf-8")

        def fake_fallback(url, **_kwargs):
            if "/movies?" in url:
                return b"[]"
            return wpdm_bytes

        with mock.patch.object(provider, "_http_get", side_effect=fake_fallback):
            res_fb = provider.search(
                {"kind": "movie", "title": "Inception", "year": 2010},
                [{"alpha3": "ben"}],
                {},
            )
            self.assertEqual(len(res_fb), 1)
            self.assertEqual(res_fb[0]["provider_payload"]["wpdmdl_id"], 33415)

        # Episode search matches exact episode in S03 and season pack in S01
        tv_bytes = json.dumps(self.tvshows_bb).encode("utf-8")
        with mock.patch.object(provider, "_http_get", return_value=tv_bytes):
            res_s3 = provider.search(
                {"kind": "episode", "series": "Breaking Bad", "season": 3, "episode": 1},
                [{"alpha3": "ben"}],
                {},
            )
            self.assertEqual(len(res_s3), 1)
            self.assertIn("episode", res_s3[0]["matches"])
            self.assertEqual(res_s3[0]["provider_payload"]["wpdmdl_id"], 38334)

            res_s1 = provider.search(
                {"kind": "episode", "series": "Breaking Bad", "season": 1, "episode": 2},
                [{"alpha3": "ben"}],
                {},
            )
            self.assertEqual(len(res_s1), 1)
            self.assertIn("season", res_s1[0]["matches"])
            self.assertNotIn("episode", res_s1[0]["matches"])

    def test_download_nested_season_pack_zip_and_refresh_fallback(self):
        provider = self.mod.BanglaSubtitleProvider()

        # Nested ZIP-of-ZIPs (real Breaking Bad S01 E All layout)
        inner_e01 = _zip_bytes({"Breaking Bad S01E01.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBangla E1\n"})
        inner_e02 = _zip_bytes({"Breaking Bad S01E02.srt": b"1\n00:00:01,000 --> 00:00:02,000\nBangla E2\n"})
        outer_pack = _zip_bytes(
            {
                "Breaking Bad S01/Breaking Bad S01 E01.zip": inner_e01,
                "Breaking Bad S01/Breaking Bad S01 E02.zip": inner_e02,
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=outer_pack):
            dl = provider.download(
                {
                    "download_url": "https://banglasubtitle.com/download/breaking-bad-bangla-subtitle-s01-e-all/?wpdmdl=36654",
                    "wpdmdl_id": 36654,
                    "season": 1,
                    "episode": 2,
                },
                {"alpha3": "ben"},
                {},
            )
        self.assertEqual(base64.b64decode(dl["archive_b64"]), inner_e02)
        self.assertEqual(dl["archive_sha256"], hashlib.sha256(inner_e02).hexdigest())
        self.assertNotIn("encoding", dl)

        # Nested season pack missing requested episode raises ValueError
        with mock.patch.object(provider, "_http_get", return_value=outer_pack):
            with self.assertRaises(ValueError):
                provider.download(
                    {
                        "download_url": "https://banglasubtitle.com/download/breaking-bad-bangla-subtitle-s01-e-all/?wpdmdl=36654",
                        "wpdmdl_id": 36654,
                        "season": 1,
                        "episode": 9,
                    },
                    {"alpha3": "ben"},
                    {},
                )

        # WPDM HTML refresh token fallback
        refreshed_html = b'<html><body><a data-downloadurl="https://banglasubtitle.com/download/inception/?wpdmdl=33415&refresh=abc123">DL</a></body></html>'
        real_zip = _zip_bytes({"Inception.srt": b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"})
        calls = []

        def fake_refresh(url, **_kwargs):
            calls.append(url)
            if "refresh=abc123" in url:
                return real_zip
            return refreshed_html

        with mock.patch.object(provider, "_http_get", side_effect=fake_refresh):
            dl_ref = provider.download(
                {"download_url": "https://banglasubtitle.com/download/inception/?wpdmdl=33415", "wpdmdl_id": 33415},
                {"alpha3": "ben"},
                {},
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(base64.b64decode(dl_ref["archive_b64"]), real_zip)

        # Empty and error HTML rejected
        for bad in (b"", b"<!doctype html><html><body>Not found</body></html>"):
            with mock.patch.object(provider, "_http_get", return_value=bad):
                with self.assertRaises(ValueError):
                    provider.download(
                        {"download_url": "https://banglasubtitle.com/download/inception/?wpdmdl=33415"},
                        {"alpha3": "ben"},
                        {},
                    )

    def test_security_allowlist_redirect_and_linear_parsing(self):
        provider = self.mod.BanglaSubtitleProvider()
        for bad_url in (
            "",
            " https://banglasubtitle.com/download/a/?wpdmdl=1",
            "https://banglasubtitle.com/download/a/?wpdmdl=1\r\n",
            "https://banglasubtitle.com/download/a/?wpdmdl=1\x00",
            "https://evil.example\\.banglasubtitle.com/download/a/?wpdmdl=1",
            "https://.banglasubtitle.com/download/a/?wpdmdl=1",
            "https://a..banglasubtitle.com/download/a/?wpdmdl=1",
            "http://banglasubtitle.com/download/a/?wpdmdl=1",
            "https://evil.example/download/a/?wpdmdl=1",
            "https://user:pass@banglasubtitle.com/download/a/?wpdmdl=1",
            "https://banglasubtitle.com:8080/download/a/?wpdmdl=1",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.mod._verify_banglasubtitle_url(bad_url)

        guard = next(h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://banglasubtitle.com/download/a/?wpdmdl=1")
        ok = guard.redirect_request(req, None, 302, "Found", {}, "https://www.banglasubtitle.com/files/a.zip")
        self.assertEqual(ok.full_url, "https://www.banglasubtitle.com/files/a.zip")
        with self.assertRaises(ValueError):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/a.zip")

        with mock.patch.object(provider._opener, "open", return_value=_FakeHTTPResponse(b"x" * 20)):
            with self.assertRaises(ValueError):
                provider._http_get("https://banglasubtitle.com/download/a/?wpdmdl=1", max_bytes=10)

        adversarial = [
            {
                "id": 1,
                "link": "https://banglasubtitle.com/movies/a/",
                "title": {"rendered": "Title " + ("0" * 30000)},
                "content": {
                    "rendered": ('<div class="link-template-default">' * 2000)
                    + ('<h3 class="x" ' * 3000)
                    + ('href="' + ("a" * 25000))
                },
            }
        ]
        start = time.perf_counter()
        self.mod.parse_media_posts(adversarial, "movie")
        self.mod._extract_refreshed_wpdmdl_url(('href="' + ("wpdmdl=1&" * 3000)).encode("utf-8"), "https://banglasubtitle.com/", 1)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_forced_only_zip_rejected_for_normal_request(self):
        provider = self.mod.BanglaSubtitleProvider()
        forced_only_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF1\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=forced_only_zip):
            with self.assertRaises(ValueError):
                provider.download(
                    {
                        "download_url": "https://banglasubtitle.com/download/show/?wpdmdl=33415",
                        "season": 1,
                        "episode": 1,
                        "forced": False,
                    },
                    {"alpha3": "ben", "forced": False},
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
                {
                    "download_url": "https://banglasubtitle.com/download/show/?wpdmdl=33415",
                    "season": 1,
                    "episode": 1,
                    "forced": False,
                },
                {"alpha3": "ben", "forced": False},
                {},
            )
        self.assertEqual(dl["member"], "Show.S01E01.srt")


if __name__ == "__main__":
    unittest.main()
