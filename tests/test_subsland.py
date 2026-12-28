"""Unit tests for the Subsland Provider Hub plugin."""

import base64
import hashlib
import importlib.util
import io
import json
import logging
import stat
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import warnings
import zipfile
from email.message import Message
from pathlib import Path
from unittest import mock

from sdk import cli as sdk_cli

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subsland"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

SRT_BODY = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"
BROWSER_COOKIES = (
    "sl_consent=1.f; sl_hv=1797856310.0123456789abcdef01234567; "
    "37039=Frisco.King.S01E02.1080p.HEVC.x265-MeGusta.%28subsland.com%29.zip; "
    "cf_clearance=Abc_Def-123.456-7890; uid=27; "
    "pass=0123456789abcdef0123456789abcdef; sl_prev=0; sl_last=1797859045"
)
VALID_CONFIG = {"cookies": "uid=1; pass=abc", "request_delay_ms": 0}


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("subsland_provider_test", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _read_fixture(name):
    return (FIXTURE_DIR / name).read_bytes()


def _make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        if isinstance(entries, dict):
            for name, data in entries.items():
                archive.writestr(name, data)
        else:
            for name in entries:
                archive.writestr(name, SRT_BODY)
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(self, url, body=b"", status=200, headers=None, set_cookies=None):
        self.url = url
        self._body = body
        self._status = status
        self.headers = Message()
        for key, value in (headers or {"Content-Type": "text/html; charset=windows-1251"}).items():
            self.headers.add_header(key, value)
        for cookie_header in set_cookies or []:
            self.headers.add_header("Set-Cookie", cookie_header)
        self.closed = False

    def getcode(self):
        return self._status

    def geturl(self):
        return self.url

    def info(self):
        return self.headers

    def read(self, amt=None):
        if amt is None or amt < 0:
            return self._body
        return self._body[:amt]

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class _ClosableFP:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _TrackableHTTPError(urllib.error.HTTPError):
    def __init__(self, url, code, msg, hdrs, body=b""):
        super().__init__(url, code, msg, hdrs, io.BytesIO(body))
        self.was_closed = False

    def close(self):
        self.was_closed = True
        super().close()


class SubslandManifestTests(unittest.TestCase):
    def test_manifest_contract(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_id"], "subsland")
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(manifest["api_version"], "bazarr.provider-hub.v1")
        self.assertEqual(manifest["entry_module"], "provider")
        self.assertEqual(manifest["entry_class"], "SubslandProvider")
        self.assertEqual(manifest["supported_media"], ["movie", "episode"])
        self.assertEqual(manifest["languages"], ["bul", "eng", "rus"])
        self.assertEqual(manifest["secret_fields"], ["cookies"])
        self.assertFalse(manifest["config_schema"]["additionalProperties"])
        self.assertEqual(manifest["config_schema"]["required"], ["cookies"])
        self.assertTrue(manifest["config_schema"]["properties"]["cookies"]["secret"])


class SubslandCookieTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider_module()

    def test_cookies_are_required(self):
        for raw in ("", "   ", None):
            with self.subTest(raw=raw):
                with self.assertRaises(self.mod.ConfigurationError):
                    self.mod.parse_cookies(raw)

    def test_invalid_cookies_rejected_without_leaking_values(self):
        bad_cases = (
            "uid=1; pass=a b; PHPSESSID=x",
            "uid=1; pass=abc\ndef",
            "uid=1; pass=",
            "uid=x1; pass=abc",
            "uid=\u00b2; pass=abc",
            "just some text",
            "uid=1; garbage",
            "sl_consent=1.f; sl_hv=1.abc; cf_clearance=xyz",
            "pass=abc",
            " ; ; ",
        )
        for raw in bad_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(self.mod.ConfigurationError):
                    self.mod.parse_cookies(raw)

        with self.assertRaises(self.mod.ConfigurationError) as ctx:
            self.mod.parse_cookies("uid=1; pass=secret value123")
        self.assertNotIn("secret", str(ctx.exception))
        self.assertIn("pass", str(ctx.exception))

    def test_valid_cookies_and_browser_header(self):
        for raw in (
            "uid=1; pass=abc",
            "Cookie: uid=1; pass=abc",
            "  cookie : uid=1; pass=abc  ",
            "  uid=1;pass=abc  ",
            'uid="1"; pass="abc"',
            'consent={"ads": false}; uid=1; ba[d=2; pass=abc; garbage',
        ):
            with self.subTest(raw=raw):
                self.assertEqual(self.mod.parse_cookies(raw), {"uid": "1", "pass": "abc"})

        self.assertEqual(
            self.mod.parse_cookies(BROWSER_COOKIES),
            {"uid": "27", "pass": "0123456789abcdef0123456789abcdef"},
        )

    def _wire_cookie_opener(self, provider, responder):
        cookie_proc = next(
            h for h in provider._opener.handlers if isinstance(h, urllib.request.HTTPCookieProcessor)
        )
        seen = []

        def fake_open(request, timeout=None):
            del timeout
            request = cookie_proc.http_request(request)
            seen.append(request)
            response = responder(request)
            cookie_proc.http_response(request, response)
            return response

        provider._opener.open = fake_open
        return seen

    def test_cookie_verification_rejects_expired_and_accepts_logged_in(self):
        provider = self.mod.SubslandProvider()
        self._wire_cookie_opener(
            provider,
            lambda req: _FakeHTTPResponse(req.full_url, b'<a href="/login">Login</a>'),
        )
        with self.assertRaises(self.mod.AuthenticationError):
            provider.search(
                {"kind": "movie", "title": "Dune", "year": 2021},
                [{"alpha3": "bul", "hi": False, "forced": False}],
                VALID_CONFIG,
            )

        provider2 = self.mod.SubslandProvider()
        seen = self._wire_cookie_opener(
            provider2,
            lambda req: _FakeHTTPResponse(req.full_url, b'<a href="/logout">Logout</a>'),
        )
        provider2.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [{"alpha3": "bul", "hi": False, "forced": False}],
            VALID_CONFIG,
        )
        self.assertEqual(seen[0].full_url, "https://subsland.com/")
        cookie_hdr = seen[0].get_header("Cookie") or ""
        self.assertIn("uid=1", cookie_hdr)
        self.assertIn("pass=abc", cookie_hdr)

    def test_invalid_response_cookie_dropped_and_restored_without_leaking(self):
        for name, bad_value, domain in (
            ("uid", "12a", ".subsland.com"),
            ("uid", "", ".subsland.com"),
            ("pass", "abc def", ".subsland.com"),
            ("pass", "", ".subsland.com"),
            ("pass", "bad value", "subsland.com"),
        ):
            with self.subTest(name=name, bad_value=bad_value, domain=domain):
                provider = self.mod.SubslandProvider()
                archive = _make_zip(["Tulsa.King.S04E08.1080p.WEB.H264-CAKES.srt"])
                self._wire_cookie_opener(
                    provider,
                    lambda req, n=name, v=bad_value, d=domain, body=archive: _FakeHTTPResponse(
                        req.full_url,
                        body,
                        headers={"Content-Type": "application/zip"},
                        set_cookies=[f"{n}={v}; Domain={d}; Path=/"],
                    ),
                )
                with self.assertLogs(self.mod.logger, level=logging.DEBUG) as logs:
                    provider.download(
                        {
                            "provider": "subsland",
                            "download_link": "https://subsland.com/downloadsubtitles/x.zip",
                            "page_link": "https://subsland.com/subtitles/x-1.html",
                            "kind": "episode",
                            "season": 4,
                            "episode": 8,
                        },
                        {"alpha3": "bul"},
                        VALID_CONFIG,
                    )
                self.assertEqual(provider._active_cookies, {"uid": "1", "pass": "abc"})
                jar_map = {c.name: c.value for c in provider._cookie_jar}
                self.assertEqual(jar_map["uid"], "1")
                self.assertEqual(jar_map["pass"], "abc")
                joined = "\n".join(logs.output)
                self.assertIn(name, joined)
                if bad_value:
                    self.assertNotIn(bad_value, joined)

    def test_valid_response_cookie_rotation_kept_across_domains(self):
        for domain in ("subsland.com", ".subsland.com"):
            with self.subTest(domain=domain):
                provider = self.mod.SubslandProvider()
                archive = _make_zip(["Tulsa.King.S04E08.srt"])
                call_count = {"n": 0}

                def responder(req, d=domain, body=archive):
                    call_count["n"] += 1
                    set_c = [f"pass=fedcba9876543210; Domain={d}; Path=/"] if call_count["n"] == 1 else []
                    return _FakeHTTPResponse(
                        req.full_url,
                        body,
                        headers={"Content-Type": "application/zip"},
                        set_cookies=set_c,
                    )

                seen = self._wire_cookie_opener(provider, responder)
                payload = {
                    "provider": "subsland",
                    "download_link": "https://subsland.com/downloadsubtitles/x.zip",
                    "page_link": "https://subsland.com/subtitles/x-1.html",
                    "kind": "episode",
                    "season": 4,
                    "episode": 8,
                }
                provider.download(payload, {"alpha3": "bul"}, VALID_CONFIG)
                self.assertEqual(provider._active_cookies, {"uid": "1", "pass": "fedcba9876543210"})
                provider.download(payload, {"alpha3": "bul"}, VALID_CONFIG)
                self.assertIn("pass=fedcba9876543210", seen[1].get_header("Cookie") or "")


class SubslandSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider_module()

    def _provider_with_pages(self, pages, home_body=b'<a href="/logout">Logout</a>'):
        provider = self.mod.SubslandProvider()
        calls = []

        def fake_fetch(url, timeout=20, max_bytes=8 * 1024 * 1024, referer=None, return_http_errors=False):
            del timeout, max_bytes, return_http_errors
            parsed = urllib.parse.urlsplit(url)
            params = dict(urllib.parse.parse_qsl(parsed.query))
            calls.append((url, params, referer))
            if not params:
                return self.mod.HttpResponse(200, home_body, {"Content-Type": "text/html; charset=windows-1251"})
            page_no = int(params.get("page", "0"))
            body = pages[page_no]
            return self.mod.HttpResponse(200, body, {"Content-Type": "text/html; charset=windows-1251"})

        provider._http_fetch = fake_fetch
        return provider, calls

    def test_search_movie_filters_title_year_and_follows_pager(self):
        provider, calls = self._provider_with_pages(
            {
                0: _read_fixture("subsland_search_dune.html"),
                1: _read_fixture("subsland_search_tulsa_king.html"),
            }
        )
        video = {
            "kind": "movie",
            "title": "Dune",
            "year": 2021,
            "source": "Blu-ray",
            "video_codec": "H.265",
            "release_group": "Teemo",
        }
        results = provider.search(video, [{"alpha3": "bul", "hi": False, "forced": False}], VALID_CONFIG)

        search_params = [params for _url, params, _ref in calls if params]
        self.assertEqual(
            search_params,
            [
                {"s": "Dune", "w": "name", "category": "0"},
                {"s": "Dune", "w": "name", "category": "0", "page": "1"},
            ],
        )
        ids = {item["provider_payload"]["subtitle_id"] for item in results}
        self.assertTrue({"34866", "32715", "7858", "7857"} <= ids)
        self.assertFalse(ids & {"35103", "35421", "35420", "28531", "5599"})

        sub_32715 = next(item for item in results if item["provider_payload"]["subtitle_id"] == "32715")
        self.assertEqual(sub_32715["display"]["fps"], 25.0)
        self.assertEqual(sub_32715["display"]["year"], 2021)
        self.assertTrue(sub_32715["page_link"].startswith("https://subsland.com/subtitles/"))
        self.assertTrue(sub_32715["provider_payload"]["download_link"].startswith("https://subsland.com/downloadsubtitles/"))

        sub_34866 = next(item for item in results if item["provider_payload"]["subtitle_id"] == "34866")
        self.assertTrue({"title", "year", "source", "video_codec", "release_group"} <= set(sub_34866["matches"]))
        self.assertGreater(sub_34866["score"], sub_32715["score"])

        # Never leak cookies anywhere in candidate dicts.
        dumped = json.dumps(results, sort_keys=True)
        self.assertNotIn("pass=abc", dumped)
        self.assertNotIn("uid=1", dumped)

    def test_search_filters_languages_and_supports_english_and_russian(self):
        provider, _calls = self._provider_with_pages({0: _read_fixture("subsland_search_tulsa_king.html")})
        self.assertEqual(
            provider.search({"kind": "movie", "title": "Dune", "year": 2021}, [{"alpha3": "eng"}], VALID_CONFIG),
            [],
        )
        self.assertEqual(
            provider.search(
                {"kind": "movie", "title": "Dune", "year": 2021},
                [{"alpha3": "bul", "hi": True, "forced": False}, {"alpha3": "bul", "hi": False, "forced": True}],
                VALID_CONFIG,
            ),
            [],
        )

        provider_en, _calls = self._provider_with_pages(
            {
                0: _read_fixture("subsland_search_dune.html"),
                1: _read_fixture("subsland_search_tulsa_king.html"),
            }
        )
        en_results = provider_en.search(
            {"kind": "movie", "title": "Jodorowsky's Dune", "year": 2013},
            [{"alpha3": "eng", "hi": False, "forced": False}],
            VALID_CONFIG,
        )
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in en_results], ["28531"])
        self.assertEqual(en_results[0]["language"]["alpha3"], "eng")

        ru_html = (
            '<article class="sub">'
            '<a class="sub-title" href="/subtitles/Solaris-999.html"><span class="t-en">Solaris</span></a>'
            '<span class="mut sub-year">1972</span>'
            '<a class="badge b-ru" href="/?category=3">RU</a>'
            '<div class="mono sub-rel">Solaris.1972.1080p.BluRay</div>'
            '<a class="btn soft sub-dl" href="/downloadsubtitles/Solaris.1972.zip">Download</a>'
            "</article>"
        ).encode("cp1251")
        provider_ru, _calls = self._provider_with_pages({0: ru_html})
        ru_results = provider_ru.search(
            {"kind": "movie", "title": "Solaris", "year": 1972},
            [{"alpha3": "rus", "hi": False, "forced": False}],
            VALID_CONFIG,
        )
        self.assertEqual(len(ru_results), 1)
        self.assertEqual(ru_results[0]["language"], {"alpha3": "rus", "alpha2": "ru", "hi": False, "forced": False})

    def test_search_episode_cyrillic_referer_and_matches(self):
        provider, calls = self._provider_with_pages({0: _read_fixture("subsland_search_tulsa_king.html")})
        video = {
            "kind": "episode",
            "series": "Tulsa King",
            "season": 4,
            "episode": 8,
            "year": 2022,
            "source": "Web",
            "release_group": "CAKES",
            "resolution": "1080p",
            "video_codec": "H.264",
        }
        results = provider.search(video, [{"alpha3": "bul", "hi": False, "forced": False}], VALID_CONFIG)

        self.assertEqual(calls[1][1]["s"], "Tulsa King")
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["36989"])
        sub = results[0]
        self.assertTrue(sub["page_link"].isascii())
        self.assertTrue(sub["page_link"].endswith("-36989.html"))
        sub["page_link"].encode("latin-1")
        self.assertEqual(
            sub["release_info"].splitlines(),
            [
                "Tulsa.King.S04E08.1080p.WEB.H264-CAKES",
                "Tulsa.King.S04E08.1080p.HEVC.x265-MeGusta",
            ],
        )
        self.assertTrue({"series", "season", "episode", "release_group", "resolution", "source", "video_codec"} <= set(sub["matches"]))

    def test_search_episode_includes_season_pack(self):
        provider, _calls = self._provider_with_pages(
            {
                0: _read_fixture("subsland_search_dune.html"),
                1: _read_fixture("subsland_search_tulsa_king.html"),
            }
        )
        video = {
            "kind": "episode",
            "series": "Dune: Prophecy",
            "season": 1,
            "episode": 3,
            "year": 2024,
            "release_group": "JAX",
            "resolution": "1080p",
        }
        results = provider.search(video, [{"alpha3": "bul", "hi": False, "forced": False}], VALID_CONFIG)
        self.assertEqual({item["provider_payload"]["subtitle_id"] for item in results}, {"35421", "35392"})
        pack = next(item for item in results if item["provider_payload"]["subtitle_id"] == "35421")
        single = next(item for item in results if item["provider_payload"]["subtitle_id"] == "35392")
        self.assertTrue(pack["provider_payload"]["is_season_pack"])
        self.assertEqual(pack["provider_payload"]["season"], 1)
        self.assertEqual(pack["provider_payload"]["episode"], 3)
        self.assertGreater(single["score"], pack["score"])

    def test_search_caps_pagination_at_max_pages_and_skips_unsafe_article_links(self):
        injected_page = (
            '<article class="sub">'
            '<a class="sub-title" href="https://evil.example/sub-1.html"><span class="t-en">Dune</span></a>'
            '<a class="badge b-bg" href="/?category=1">BG</a>'
            '<a class="sub-dl" href="/downloadsubtitles/a.zip">DL</a>'
            "</article>"
            '<article class="sub">'
            '<a class="sub-title" href="/subtitles/Dune-2.html"><span class="t-en">Dune</span></a>'
            '<a class="badge b-bg" href="/?category=1">BG</a>'
            '<a class="sub-dl" href="javascript:alert(1)">DL</a>'
            "</article>"
            '<nav class="pager"><a href="/?s=Dune&page=1" rel="next">Next</a></nav>'
        ).encode("cp1251")
        provider, calls = self._provider_with_pages({0: injected_page, 1: injected_page, 2: injected_page})
        results = provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "bul"}], VALID_CONFIG)
        self.assertEqual(results, [])
        self.assertEqual(len([c for c in calls if c[1]]), 3)


class SubslandDownloadAndArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider_module()

    def _provider_with_download(self, response):
        provider = self.mod.SubslandProvider()
        seen = []

        def fake_fetch(url, timeout=30, max_bytes=32 * 1024 * 1024, referer=None, return_http_errors=False):
            del timeout, max_bytes, return_http_errors
            seen.append((url, referer))
            return response

        provider._http_fetch = fake_fetch
        return provider, seen

    def _episode_payload(self, season=4, episode=8, release_info=""):
        return {
            "provider": "subsland",
            "schema": 1,
            "download_link": "https://subsland.com/downloadsubtitles/Tulsa.King.zip",
            "page_link": "https://subsland.com/subtitles/Tulsa_King-36989.html",
            "kind": "episode",
            "season": season,
            "episode": episode,
            "release_info": release_info,
        }

    def _movie_payload(self, release_info=""):
        return {
            "provider": "subsland",
            "schema": 1,
            "download_link": "https://subsland.com/downloadsubtitles/Dune.zip",
            "page_link": "https://subsland.com/subtitles/Dune-34866.html",
            "kind": "movie",
            "season": None,
            "episode": None,
            "release_info": release_info,
        }

    def test_download_picks_episode_from_season_pack_and_sends_referer(self):
        raw_zip = _make_zip(
            [
                "Tulsa.King.S04E07.1080p.WEB.H264-CAKES.srt",
                "Tulsa.King.S04E08.1080p.WEB.H264-CAKES.srt",
            ]
        )
        provider, seen = self._provider_with_download(
            self.mod.HttpResponse(200, raw_zip, {"Content-Type": "application/zip"})
        )
        payload = self._episode_payload(season=4, episode=8)
        result = provider.download(payload, {"alpha3": "bul"}, VALID_CONFIG)

        self.assertEqual(result["member"], "Tulsa.King.S04E08.1080p.WEB.H264-CAKES.srt")
        self.assertEqual(seen[0][1], payload["page_link"])
        sdk_cli._validate_archive_download("subsland", result)

    def test_download_bot_check_and_html_error_pages(self):
        for status, ctype, body in (
            (403, "text/html; charset=windows-1251", b'<div class="cf-turnstile"></div>'),
            (403, "application/octet-stream", b"Forbidden"),
            (200, "text/html; charset=windows-1251", b"<html><body>Verification</body></html>"),
            (200, "application/octet-stream", b'<div class="cf-turnstile"></div>'),
        ):
            with self.subTest(status=status, ctype=ctype):
                provider, _ = self._provider_with_download(
                    self.mod.HttpResponse(status, body, {"Content-Type": ctype})
                )
                with self.assertRaises(self.mod.AuthenticationError):
                    provider.download(self._episode_payload(), {"alpha3": "bul"}, VALID_CONFIG)

        # Generic HTML error page with non-HTML content type is rejected as ValueError.
        provider_html, _ = self._provider_with_download(
            self.mod.HttpResponse(200, b"<!DOCTYPE html><html><body>Error</body></html>", {"Content-Type": "application/octet-stream"})
        )
        with self.assertRaisesRegex(ValueError, "HTML error page"):
            provider_html.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

    def test_download_error_logs_never_leak_headers_or_cookies(self):
        secret = "s3cr3tvalue0123456789"
        for label, body in (
            ("not_archive", b"not an archive"),
            ("no_subtitle", _make_zip(["readme.txt"])),
        ):
            with self.subTest(case=label):
                resp = self.mod.HttpResponse(
                    200,
                    body,
                    {
                        "Content-Type": "application/octet-stream",
                        "Set-Cookie": f"pass={secret}; path=/",
                    },
                )
                provider, _ = self._provider_with_download(resp)
                with self.assertLogs(self.mod.logger, level=logging.ERROR) as logs:
                    with self.assertRaises(ValueError):
                        provider.download(self._episode_payload(), {"alpha3": "bul"}, VALID_CONFIG)
                joined = "\n".join(logs.output)
                self.assertIn("status 200", joined)
                self.assertIn("application/octet-stream", joined)
                self.assertNotIn(secret, joined)
                self.assertNotIn("Set-Cookie", joined)

    def test_zip_excludes_macosx_dotfiles_backslash_hidden_and_forced(self):
        raw_zip = _make_zip(
            [
                "__MACOSX/._Dune.2021.srt",
                "._Dune.2021.srt",
                ".hidden/Dune.2021.srt",
                "sub\\.Dune.2021.srt",
                "sub\\._Dune.2021.srt",
                "Dune.2021.forced.srt",
                "Dune.2021.srt",
            ]
        )
        provider, _ = self._provider_with_download(
            self.mod.HttpResponse(200, raw_zip, {"Content-Type": "application/zip"})
        )
        result = provider.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(result["member"], "Dune.2021.srt")
        sdk_cli._validate_archive_download("subsland", result)

        forced_only = _make_zip(["Dune.2021.forced.srt", "__MACOSX/._Dune.2021.srt"])
        provider2, _ = self._provider_with_download(
            self.mod.HttpResponse(200, forced_only, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "only forced"):
            provider2.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

        # Directory-level forced markers (including backslash separators) are excluded too.
        dir_forced = _make_zip(
            [
                "Forced/Dune.2021.srt",
                "Subs\\Forced_BG\\Dune.2021.srt",
                "Full/Dune.2021.srt",
            ]
        )
        provider3, _ = self._provider_with_download(
            self.mod.HttpResponse(200, dir_forced, {"Content-Type": "application/zip"})
        )
        res3 = provider3.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(res3["member"], "Full/Dune.2021.srt")
        sdk_cli._validate_archive_download("subsland", res3)

        dir_forced_only = _make_zip(["Forced/Dune.2021.srt"])
        provider4, _ = self._provider_with_download(
            self.mod.HttpResponse(200, dir_forced_only, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "only forced"):
            provider4.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

        # Non-forced words containing "forced" (e.g. "Enforced") are not false-matched.
        self.assertFalse(self.mod._is_forced_member("Enforced/Dune.2021.srt"))

    def test_episode_validated_before_sole_member_pinning(self):
        # Forced filtering leaves only S01E01 while S01E02 was requested: must NOT pin S01E01!
        mismatched = _make_zip(
            {
                "Show.S01E01.srt": b"wrong episode",
                "Show.S01E02.forced.srt": b"forced s01e02",
            }
        )
        provider, _ = self._provider_with_download(
            self.mod.HttpResponse(200, mismatched, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "no non-forced subtitle for requested episode"):
            provider.download(self._episode_payload(season=1, episode=2), {"alpha3": "bul"}, VALID_CONFIG)

        # Single wrong episode without forced sidecar: must NOT pin wrong episode!
        wrong_only = _make_zip({"Show.S01E01.srt": SRT_BODY})
        provider2, _ = self._provider_with_download(
            self.mod.HttpResponse(200, wrong_only, {"Content-Type": "application/zip"})
        )
        res = provider2.download(self._episode_payload(season=1, episode=2), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertNotIn("member", res)
        self.assertEqual(res["season"], 1)
        self.assertEqual(res["episode"], 2)

        # Unnumbered episode archive with forced sidecar pins the normal subtitle.
        unnumbered = _make_zip({"Show.srt": SRT_BODY, "Show.forced.srt": b"forced"})
        provider3, _ = self._provider_with_download(
            self.mod.HttpResponse(200, unnumbered, {"Content-Type": "application/zip"})
        )
        res3 = provider3.download(self._episode_payload(season=1, episode=2), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(res3["member"], "Show.srt")

        # Basename episode tags take precedence over directory names.
        dir_clash = _make_zip(
            {
                "Season1_S01E02/Show.S01E01.srt": SRT_BODY,
                "Season1_S01E02/Show.S01E02.srt": SRT_BODY,
            }
        )
        provider4, _ = self._provider_with_download(
            self.mod.HttpResponse(200, dir_clash, {"Content-Type": "application/zip"})
        )
        res4 = provider4.download(self._episode_payload(season=1, episode=2), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(res4["member"], "Season1_S01E02/Show.S01E02.srt")

        # Forced-requested mismatch reports "no forced subtitle" accurately.
        forced_mismatch = _make_zip(
            {
                "Show.S01E01.forced.srt": b"wrong ep forced",
                "Show.S01E02.srt": SRT_BODY,
            }
        )
        provider5, _ = self._provider_with_download(
            self.mod.HttpResponse(200, forced_mismatch, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "no forced subtitle for requested episode"):
            provider5.download(
                self._episode_payload(season=1, episode=2),
                {"alpha3": "bul", "forced": True},
                VALID_CONFIG,
            )

    def test_zip_excludes_paired_vobsub_sub_idx_but_allows_standalone_text_sub(self):
        # Paired .sub + .idx is binary VobSub and must be skipped in favor of .srt.
        paired_with_srt = _make_zip(
            {
                "Dune.2021.idx": b"# VobSub index file, v7\n",
                "Dune.2021.sub": b"\x00\x00\x01\xba\x44\x00",
                "Dune.2021.srt": SRT_BODY,
            }
        )
        provider, _ = self._provider_with_download(
            self.mod.HttpResponse(200, paired_with_srt, {"Content-Type": "application/zip"})
        )
        res = provider.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(res["member"], "Dune.2021.srt")
        sdk_cli._validate_archive_download("subsland", res)

        # Case-insensitive paired VobSub only (with subdirectories / backslashes) is rejected.
        vobsub_only = _make_zip(
            {
                "Subs\\Dune.2021.IDX": b"# VobSub index file, v7\n",
                "Subs/Dune.2021.sub": b"\x00\x00\x01\xba\x44\x00",
            }
        )
        provider2, _ = self._provider_with_download(
            self.mod.HttpResponse(200, vobsub_only, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "no supported subtitle files"):
            provider2.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

        # Standalone text MicroDVD .sub without a matching .idx is still accepted.
        microdvd = _make_zip({"Dune.2021.sub": b"{1}{50}Hello\r\n"})
        provider3, _ = self._provider_with_download(
            self.mod.HttpResponse(200, microdvd, {"Content-Type": "application/zip"})
        )
        res3 = provider3.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertEqual(res3["member"], "Dune.2021.sub")
        sdk_cli._validate_archive_download("subsland", res3)

    def test_rar_and_7z_and_non_negative_season_episode(self):
        for label, raw in (
            ("rar4", b"Rar!\x1a\x07\x00" + b"\x00" * 32),
            ("rar5", b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32),
            ("7z", b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32),
        ):
            with self.subTest(archive=label):
                provider, _ = self._provider_with_download(
                    self.mod.HttpResponse(200, raw, {"Content-Type": "application/octet-stream"})
                )
                ep_res = provider.download(self._episode_payload(season=2, episode=5), {"alpha3": "bul"}, VALID_CONFIG)
                self.assertEqual(base64.b64decode(ep_res["archive_b64"]), raw)
                self.assertEqual(ep_res["archive_sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(ep_res["season"], 2)
                self.assertEqual(ep_res["episode"], 5)
                sdk_cli._validate_archive_download("subsland", ep_res)

                bad_ep = provider.download(self._episode_payload(season=-1, episode=True), {"alpha3": "bul"}, VALID_CONFIG)
                self.assertNotIn("season", bad_ep)
                self.assertNotIn("episode", bad_ep)

                movie_res = provider.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
                self.assertTrue(movie_res["first_subtitle"])

    def test_zip_rejects_symlinks_and_path_traversal(self):
        # Path traversal member
        traversal_zip = _make_zip({"../evil.srt": SRT_BODY, "good.srt": SRT_BODY})
        provider, _ = self._provider_with_download(
            self.mod.HttpResponse(200, traversal_zip, {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "unsafe member path"):
            provider.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

        # Symlink member
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("link.srt")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")
        provider2, _ = self._provider_with_download(
            self.mod.HttpResponse(200, buf.getvalue(), {"Content-Type": "application/zip"})
        )
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            provider2.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)

    def test_direct_subtitle_has_no_forced_latin1_encoding(self):
        cp1251_srt = "1\r\n00:00:01,000 --> 00:00:02,000\r\nЗдравей\r\n".encode("cp1251")
        provider, _ = self._provider_with_download(
            self.mod.HttpResponse(200, cp1251_srt, {"Content-Type": "text/plain"})
        )
        result = provider.download(self._movie_payload(), {"alpha3": "bul"}, VALID_CONFIG)
        self.assertNotIn("encoding", result)
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])
        raw = base64.b64decode(result["content_b64"])
        self.assertEqual(raw, cp1251_srt.replace(b"\r\n", b"\n"))


class SubslandSecurityAndHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider_module()

    def test_rejects_disallowed_urls_and_redirects_closing_fp(self):
        provider = self.mod.SubslandProvider()
        bad_urls = (
            "file:///etc/passwd",
            "ftp://subsland.com/a.zip",
            "http://subsland.com/a.zip",
            "https://evil.example/a.zip",
            "https://user:pass@subsland.com/a.zip",
            "https://subsland.com:8443/a.zip",
            "https://subsland.com/../etc/passwd",
            "https://subsland.com/subtitles/a\r\nX-Injected: 1",
        )
        for bad_url in bad_urls:
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)
                with self.assertRaises(ValueError):
                    provider.download(
                        {"provider": "subsland", "download_link": bad_url},
                        {"alpha3": "bul"},
                        VALID_CONFIG,
                    )

        handler = self.mod._SubslandRedirectHandler()
        req = urllib.request.Request("https://subsland.com/downloadsubtitles/a.zip")
        for target in ("file:///etc/passwd", "http://subsland.com/a.zip", "https://evil.example/steal"):
            fp = _ClosableFP()
            with self.assertRaises(ValueError):
                handler.redirect_request(req, fp, 302, "Found", {}, target)
            self.assertTrue(fp.closed, f"fp was not closed for rejected redirect {target}")

        fp_ok = _ClosableFP()
        redirected = handler.redirect_request(req, fp_ok, 302, "Found", {}, "/downloadsubtitles/b.zip")
        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.full_url, "https://subsland.com/downloadsubtitles/b.zip")

    def test_bounded_reads_httperror_close_and_fresh_request_per_retry(self):
        provider = self.mod.SubslandProvider()
        oversized = b"x" * (self.mod.MAX_PAGE_BYTES + 16)
        provider._opener.open = lambda req, timeout=None: _FakeHTTPResponse(req.full_url, oversized)
        with self.assertRaisesRegex(ValueError, "exceeded"):
            provider._http_get("https://subsland.com/")

        # Retry on 503: HTTPError is closed and a fresh Request object is constructed per attempt.
        seen_requests = []
        created_errors = []

        def flaky_open(request, timeout=None):
            del timeout
            seen_requests.append(request)
            if len(seen_requests) == 1:
                err = _TrackableHTTPError(
                    request.full_url,
                    503,
                    "Service Unavailable",
                    Message(),
                    b"temporary error",
                )
                created_errors.append(err)
                raise err
            return _FakeHTTPResponse(request.full_url, b"ok")

        provider._opener.open = flaky_open
        with warnings.catch_warnings():
            warnings.simplefilter("error", ResourceWarning)
            with mock.patch.object(self.mod.time, "sleep"):
                body = provider._http_get("https://subsland.com/")

        self.assertEqual(body, b"ok")
        self.assertEqual(len(seen_requests), 2)
        self.assertIsNot(seen_requests[0], seen_requests[1])
        self.assertTrue(created_errors[0].was_closed)

    def test_linear_time_on_adversarial_inputs(self):
        budget = 0.05
        cases = [
            (
                "unclosed_tags",
                self.mod.parse_search_page,
                ('<article class="sub">' + ("<span>" * 8000) + ("</div>" * 8000) + "</article>").encode("cp1251"),
            ),
            ("parse_code", self.mod._parse_code, "S" + ("0" * 40000) + "E" + ("9" * 40000)),
            ("parse_fps", self.mod._parse_fps, ("9" * 40000) + " " * 1000 + "fps"),
            ("parse_page_id", self.mod._parse_page_id, "-" + ("1" * 40000) + ".htm"),
            ("parse_cookies_bad", lambda s: self.mod._is_valid_cookie("pass", s), ("a" * 40000) + " "),
        ]
        for label, fn, payload in cases:
            with self.subTest(case=label):
                start = time.perf_counter()
                fn(payload)
                elapsed = time.perf_counter() - start
                self.assertLess(elapsed, budget, f"{label} took {elapsed:.4f}s")


if __name__ == "__main__":
    unittest.main()
