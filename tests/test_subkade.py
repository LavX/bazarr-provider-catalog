"""Unit tests for the Subkade catalog provider."""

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
    path = ROOT / "providers" / "subkade" / "provider.py"
    spec = importlib.util.spec_from_file_location("subkade_provider", path)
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


class SubkadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider()
        cls.inception_search = json.loads((FIXTURES / "subkade_search_inception.json").read_text(encoding="utf-8"))
        cls.inception_html = (FIXTURES / "subkade_post_inception.html").read_bytes()
        cls.knight_search = json.loads((FIXTURES / "subkade_search_knight.json").read_text(encoding="utf-8"))
        cls.knight_html = (FIXTURES / "subkade_post_knight.html").read_bytes()

    def test_build_queries(self):
        self.assertEqual(
            self.mod._build_queries({"kind": "movie", "title": "Inception", "original_title": "Inception"}),
            ["Inception"],
        )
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

    def test_parse_captured_search_and_post_html(self):
        posts = self.mod.parse_search_posts(self.inception_search)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["title"], "Inception")
        self.assertEqual(posts[0]["year"], 2010)
        self.assertEqual(posts[0]["post_media"], "movie")

        parsed = self.mod.parse_post_page(self.inception_html, posts[0])
        self.assertEqual(parsed["imdb_id"], "tt1375666")
        self.assertEqual(len(parsed["items"]), 1)
        self.assertEqual(parsed["items"][0]["language"], "fas")
        self.assertIn("subkade.ir/", parsed["items"][0]["download_url"])
        # VIP-locked english/arabic entries must NOT be emitted
        self.assertTrue(all("/account/vip" not in item["download_url"] for item in parsed["items"]))

        s_posts = self.mod.parse_search_posts(self.knight_search)
        self.assertEqual(s_posts[0]["post_media"], "episode")
        s_parsed = self.mod.parse_post_page(self.knight_html, s_posts[0])
        self.assertEqual(len(s_parsed["items"]), 1)
        self.assertEqual(s_parsed["items"][0]["season"], 1)
        self.assertIsNone(s_parsed["items"][0]["episode"])

    def test_parse_multilang_sections_and_persian_digits(self):
        sample_html = """
        <a href="https://www.imdb.com/title/tt0816692/">IMDb</a>
        <div class="sk-download-list farsi">
          <div class="body"><ul>
            <li><p class="season">فصل ۲</p><p class="description">زیرنویس فارسی قسمت ۱ تا ۵</p>
                <a href="https://dl2.subkade.ir/wp-content/uploads/2026/Show-S02-fa.zip">دانلود</a></li>
          </ul></div>
        </div>
        <div class="sk-download-list english">
          <div class="body"><ul>
            <li><p class="season">فصل 2</p><p class="description">English</p>
                <a href="https://dl2.subkade.ir/wp-content/uploads/2026/Show-S02E03-en.zip">Download</a></li>
          </ul></div>
        </div>
        <div class="sk-download-list arabic">
          <div class="body"><ul>
            <li><p class="lock">VIP only</p><a href="https://subkade.ir/account/vip/">VIP</a></li>
            <li><p class="season">فصل 2</p><p class="description">Arabic</p>
                <a href="https://dl2.subkade.ir/wp-content/uploads/2026/Show-S02E03-ar.rar">Download</a></li>
          </ul></div>
        </div>
        """
        parsed = self.mod.parse_post_page(sample_html, {"page_url": "https://subkade.ir/show/"})
        self.assertEqual(parsed["imdb_id"], "tt0816692")
        by_lang = {item["language"]: item for item in parsed["items"]}
        self.assertEqual(set(by_lang.keys()), {"fas", "eng", "ara"})
        self.assertEqual(by_lang["fas"]["season"], 2)
        self.assertEqual(by_lang["fas"]["episode_start"], 1)
        self.assertEqual(by_lang["fas"]["episode_end"], 5)
        self.assertEqual(by_lang["eng"]["season"], 2)
        self.assertEqual(by_lang["eng"]["episode"], 3)
        self.assertEqual(by_lang["ara"]["season"], 2)
        self.assertEqual(by_lang["ara"]["episode"], 3)

    def test_search_movie_imdb_check_and_forced_hi(self):
        provider = self.mod.SubkadeProvider()
        search_bytes = json.dumps(self.inception_search).encode("utf-8")

        def fake_get(url, **_kwargs):
            if "wp-json" in url:
                return search_bytes
            return self.inception_html

        with mock.patch.object(provider, "_http_get", side_effect=fake_get):
            res = provider.search(
                {"kind": "movie", "title": "Inception", "year": 2010, "imdb_id": "tt1375666"},
                [{"alpha3": "fas", "hi": False, "forced": False}],
                {},
            )
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["language"], {"alpha3": "fas", "alpha2": "fa", "hi": False, "forced": False})
            self.assertIn("imdb_id", res[0]["matches"])
            self.assertIn("title", res[0]["matches"])
            self.assertIn("year", res[0]["matches"])

            # IMDb mismatch rejects candidate
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Inception", "year": 2010, "imdb_id": "tt9999999"},
                    [{"alpha3": "fas"}],
                    {},
                ),
                [],
            )

            # Forced-only and HI-only return empty on normal sub
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Inception", "year": 2010},
                    [{"alpha3": "fas", "forced": True}],
                    {},
                ),
                [],
            )
            self.assertEqual(
                provider.search(
                    {"kind": "movie", "title": "Inception", "year": 2010},
                    [{"alpha3": "fas", "hi": True}],
                    {},
                ),
                [],
            )

    def test_search_episode_and_range_filter(self):
        provider = self.mod.SubkadeProvider()
        search_bytes = json.dumps(self.knight_search).encode("utf-8")

        def fake_get(url, **_kwargs):
            if "wp-json" in url:
                return search_bytes
            return self.knight_html

        with mock.patch.object(provider, "_http_get", side_effect=fake_get):
            res = provider.search(
                {"kind": "episode", "series": "A Knight of the Seven Kingdoms", "season": 1, "episode": 2},
                [{"alpha3": "per"}],  # per alias maps to fas
                {},
            )
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0]["language"]["alpha3"], "fas")
            self.assertIn("season", res[0]["matches"])
            self.assertEqual(res[0]["provider_payload"]["episode"], 2)

            # Wrong season rejected
            self.assertEqual(
                provider.search(
                    {"kind": "episode", "series": "A Knight of the Seven Kingdoms", "season": 2, "episode": 1},
                    [{"alpha3": "fas"}],
                    {},
                ),
                [],
            )

    def test_download_zip_rar_and_errors(self):
        provider = self.mod.SubkadeProvider()
        pack_zip = _zip_bytes(
            {
                "Show.S01E01.fa.srt": b"1\n00:00:01,000 --> 00:00:02,000\nSalam\n",
                "Show.S01E02.fa.srt": b"1\n00:00:01,000 --> 00:00:02,000\nSalam 2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=pack_zip):
            dl = provider.download(
                {"download_url": "https://dl2.subkade.ir/wp-content/uploads/show.zip", "season": 1, "episode": 1},
                {"alpha3": "fas"},
                {},
            )
        self.assertEqual(dl["member"], "Show.S01E01.fa.srt")
        self.assertEqual(dl["archive_sha256"], hashlib.sha256(pack_zip).hexdigest())
        self.assertNotIn("encoding", dl)

        rar_bytes = b"Rar!\x1a\x07\x00" + b"body"
        with mock.patch.object(provider, "_http_get", return_value=rar_bytes):
            dl_rar = provider.download(
                {"download_url": "https://dl1.subkade.ir/wp-content/uploads/show.rar", "season": 1, "episode": 3},
                {"alpha3": "fas"},
                {},
            )
        self.assertEqual(dl_rar["episode"], 3)
        self.assertEqual(base64.b64decode(dl_rar["archive_b64"]), rar_bytes)

        for bad in (b"", b"<!doctype html><html><body>VIP</body></html>"):
            with mock.patch.object(provider, "_http_get", return_value=bad):
                with self.assertRaises(ValueError):
                    provider.download(
                        {"download_url": "https://dl2.subkade.ir/wp-content/uploads/show.zip"},
                        {"alpha3": "fas"},
                        {},
                    )

    def test_security_allowlist_subdomains_and_linear_parsing(self):
        provider = self.mod.SubkadeProvider()
        for ok_url in (
            "https://subkade.ir/post/",
            "https://dl1.subkade.ir/a.zip",
            "https://dl2.subkade.ir/b.rar",
        ):
            self.assertEqual(self.mod._verify_subkade_url(ok_url), ok_url)

        for bad_url in (
            "",
            " https://dl2.subkade.ir/a.zip",
            "https://dl2.subkade.ir/a\r\nb",
            "https://dl2.subkade.ir/a\x00b",
            "https://evil.example\\.subkade.ir/a.zip",
            "https://.subkade.ir/a.zip",
            "https://a..subkade.ir/a.zip",
            "http://dl2.subkade.ir/a.zip",
            "https://subkade.ir.evil.example/a.zip",
            "https://evilsubkade.ir/a.zip",
            "https://user:pass@dl2.subkade.ir/a.zip",
            "https://dl2.subkade.ir:8080/a.zip",
            "file:///etc/passwd",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    self.mod._verify_subkade_url(bad_url)

        guard = next(h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        req = urllib.request.Request("https://subkade.ir/post/")
        ok = guard.redirect_request(req, None, 302, "Found", {}, "https://dl2.subkade.ir/sub.zip")
        self.assertEqual(ok.full_url, "https://dl2.subkade.ir/sub.zip")
        with self.assertRaises(ValueError):
            guard.redirect_request(req, None, 302, "Found", {}, "https://evil.example/sub.zip")

        with mock.patch.object(provider._opener, "open", return_value=_FakeHTTPResponse(b"x" * 20)):
            with self.assertRaises(ValueError):
                provider._http_get("https://dl2.subkade.ir/a.zip", max_bytes=10)

        adversarial = ('<div class="sk-download-list farsi"><div class="body">' + ("<li>" * 5000)).encode("utf-8")
        start = time.perf_counter()
        self.mod.parse_post_page(adversarial, {"page_url": "https://subkade.ir/x/"})
        self.mod._extract_season_episode("s" + ("0" * 30000) + "e")
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_forced_only_zip_rejected_for_normal_request(self):
        provider = self.mod.SubkadeProvider()
        forced_only_zip = _zip_bytes(
            {
                "Show.S01E01.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF1\n",
                "Show.S01E02.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nF2\n",
            }
        )
        with mock.patch.object(provider, "_http_get", return_value=forced_only_zip):
            with self.assertRaises(ValueError):
                provider.download(
                    {"download_url": "https://dl2.subkade.ir/show.zip", "season": 1, "episode": 1, "forced": False},
                    {"alpha3": "fas", "forced": False},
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
                {"download_url": "https://dl2.subkade.ir/show.zip", "season": 1, "episode": 1, "forced": False},
                {"alpha3": "fas", "forced": False},
                {},
            )
        self.assertEqual(dl["member"], "Show.S01E01.srt")


if __name__ == "__main__":
    unittest.main()
