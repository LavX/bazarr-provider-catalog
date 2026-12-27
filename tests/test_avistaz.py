import base64
import hashlib
import importlib.util
import io
import json
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "avistaz"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("avistaz_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release_page():
    return b"""
    <html>
      <body>
        <section id="content-area">
          <div class="block">
            <div class="table-responsive">
              <table>
                <tbody>
                  <tr><td>Title</td><td>Decision to Leave 2022 1080p BluRay x264-GROUP</td></tr>
                  <tr>
                    <td>Subtitles</td>
                    <td>
                      <table>
                        <thead>
                          <tr><th>Language</th><th>Download</th><th>Uploader</th></tr>
                        </thead>
                        <tbody>
                          <tr>
                            <td>English</td>
                            <td><a href="https://avistaz.to/subtitles/12345/download">English ZIP</a></td>
                            <td>alice</td>
                          </tr>
                          <tr>
                            <td>Korean</td>
                            <td><a href="/subtitles/23456/download">Korean SRT</a></td>
                            <td>bob</td>
                          </tr>
                          <tr>
                            <td>French</td>
                            <td><a href="/subtitles/34567/download">French SRT</a></td>
                            <td>charlie</td>
                          </tr>
                        </tbody>
                      </table>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </body>
    </html>
    """


def _variant_release_page():
    return b"""
    <html>
      <body>
        <section id="content-area">
          <div class="block">
            <div class="table-responsive">
              <table>
                <tbody>
                  <tr><td>Title</td><td>Decision to Leave 2022 1080p BluRay x264-GROUP</td></tr>
                  <tr>
                    <td>Subtitles</td>
                    <td>
                      <table>
                        <thead>
                          <tr><th>Language</th><th>Download</th><th>Uploader</th></tr>
                        </thead>
                        <tbody>
                          <tr>
                            <td>Brazilian Portuguese</td>
                            <td><a href="/subtitles/45678/download">Decision.to.Leave.pt-BR.ass</a></td>
                            <td>dana</td>
                          </tr>
                        </tbody>
                      </table>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </body>
    </html>
    """


def _duplicate_language_release_page():
    return b"""
    <html>
      <body>
        <section id="content-area">
          <div class="block">
            <div class="table-responsive">
              <table>
                <tbody>
                  <tr><td>Title</td><td>Decision to Leave 2022 1080p BluRay x264-GROUP</td></tr>
                  <tr>
                    <td>Subtitles</td>
                    <td>
                      <table>
                        <thead>
                          <tr><th>Language</th><th>Download</th><th>Uploader</th></tr>
                        </thead>
                        <tbody>
                          <tr>
                            <td>English</td>
                            <td><a href="/subtitles/12345/download">English ZIP</a></td>
                            <td>alice</td>
                          </tr>
                          <tr>
                            <td>English</td>
                            <td><a href="/subtitles/23456/download">English ZIP</a></td>
                            <td>bob</td>
                          </tr>
                        </tbody>
                      </table>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </body>
    </html>
    """


def _zip_body(name="Decision.to.Leave.2022.English.srt"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, "1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n")
        archive.writestr("readme.txt", "ignored")
    return stream.getvalue()


def _rar_body():
    return (ROOT / "tests" / "fixtures" / "subcentral_blue_lights_ion10.rar").read_bytes()


class AvistazManifestTests(unittest.TestCase):
    def test_manifest_does_not_bundle_an_archive_extractor(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        requirements = manifest["dependencies"]["requirements"]
        names = {item["name"].lower() for item in requirements}

        self.assertEqual(manifest["version"], "0.1.8")
        self.assertTrue(names.isdisjoint({"py7zz", "py7zr", "rarfile"}))

    def test_manifest_declares_every_language_the_parser_maps(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        mod = _load_provider_module()
        self.assertNotIn("bih", mod.LANGUAGE_NAME_TO_ALPHA3.values())
        self.assertIsNone(mod.language_alpha3("Bihari languages"))
        # por-BR is a country variant of the declared por.
        parsed = {code.split("-")[0] for code in mod.LANGUAGE_NAME_TO_ALPHA3.values()}

        self.assertEqual(sorted(parsed - set(manifest["languages"])), [])


class AvistazSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_cookies(self):
        provider = self.mod.AvistazProvider()

        with self.assertRaisesRegex(ValueError, "cookies"):
            provider.search(
                {"kind": "movie", "info_url": "https://avistaz.to/torrent/123-decision-to-leave"},
                [{"alpha3": "eng"}],
                {},
            )

    def test_search_returns_empty_when_video_did_not_come_from_avistaz(self):
        provider = self.mod.AvistazProvider()

        self.assertEqual(
            provider.search(
                {"kind": "movie", "info_url": "https://example.com/torrent/123"},
                [{"alpha3": "eng"}],
                {"cookies": "avistazx_session=valid", "user_agent": "UnitTest/1.0"},
            ),
            [],
        )

    def test_search_validates_cookies_and_parses_release_subtitle_table(self):
        provider = self.mod.AvistazProvider()
        calls = []

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del timeout
            calls.append((url, headers, cookies, allow_redirects))
            if url.endswith("/rules"):
                return self.mod.HttpResponse(200, b"<html>rules</html>", {})
            return self.mod.HttpResponse(200, _release_page(), {})

        provider._http_get = get_bytes
        results = provider.search(
            {
                "kind": "movie",
                "title": "Decision to Leave",
                "year": 2022,
                "release_group": "GROUP",
                "info_url": "https://avistaz.to/torrent/123-decision-to-leave",
            },
            [{"alpha3": "eng"}, {"alpha3": "kor"}],
            {"cookies": "avistazx_session=valid; XSRF-TOKEN=token", "user_agent": "UnitTest/1.0"},
        )

        self.assertEqual(calls[0][0], "https://avistaz.to/rules")
        self.assertEqual(calls[0][1]["Referer"], "https://avistaz.to/")
        self.assertEqual(calls[0][1]["User-Agent"], "UnitTest/1.0")
        self.assertEqual(calls[0][2]["avistazx_session"], "valid")
        self.assertFalse(calls[0][3])
        self.assertEqual([item["language"]["alpha3"] for item in results], ["eng", "kor"])
        self.assertEqual(results[0]["provider"], "avistaz")
        self.assertEqual(results[0]["release_info"], "Decision to Leave 2022 1080p BluRay x264-GROUP")
        self.assertEqual(results[0]["provider_payload"]["download_url"], "https://avistaz.to/subtitles/12345/download")
        self.assertEqual(results[1]["provider_payload"]["download_url"], "https://avistaz.to/subtitles/23456/download")
        self.assertEqual(results[0]["display"]["uploader"], "alice")
        self.assertEqual(results[0]["matches"], ["title", "year", "release_group"])
        self.assertNotIn("hash", results[0]["matches"])
        self.assertFalse(results[0]["hash_verifiable"])
        self.assertFalse(results[0]["hearing_impaired_verifiable"])
        self.assertFalse(results[0]["hearing_impaired"])

    def test_search_honors_country_alpha2_and_preserves_row_filename(self):
        provider = self.mod.AvistazProvider()

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/rules"):
                return self.mod.HttpResponse(200, b"<html>rules</html>", {})
            return self.mod.HttpResponse(200, _variant_release_page(), {})

        provider._http_get = get_bytes
        results = provider.search(
            {
                "kind": "movie",
                "title": "Decision to Leave",
                "year": 2022,
                "info_url": "https://avistaz.to/torrent/123-decision-to-leave",
            },
            [{"alpha3": "por", "country_alpha2": "BR"}],
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"], {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False})
        self.assertEqual(results[0]["filename"], "Decision.to.Leave.pt-BR.ass")
        self.assertEqual(results[0]["provider_payload"]["filename"], "Decision.to.Leave.pt-BR.ass")
        self.assertNotIn("hash", results[0]["matches"])
        self.assertFalse(results[0]["hash_verifiable"])
        self.assertEqual(results[0]["score"], results[0]["score_without_hash"])

    def test_search_rejects_expired_cookies_on_rules_redirect(self):
        provider = self.mod.AvistazProvider()
        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            302, b"", {"location": "https://avistaz.to/auth/login"}
        )

        with self.assertRaisesRegex(PermissionError, "cookies"):
            provider.search(
                {"kind": "movie", "info_url": "https://avistaz.to/torrent/123-decision-to-leave"},
                [{"alpha3": "eng"}],
                {"cookies": "avistazx_session=expired"},
            )

    def test_search_rejects_forced_language_requests(self):
        provider = self.mod.AvistazProvider()

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/rules"):
                return self.mod.HttpResponse(200, b"<html>rules</html>", {})
            return self.mod.HttpResponse(200, _release_page(), {})

        provider._http_get = get_bytes
        results = provider.search(
            {
                "kind": "movie",
                "title": "Decision to Leave",
                "year": 2022,
                "info_url": "https://avistaz.to/torrent/123-decision-to-leave",
            },
            [{"alpha3": "eng", "forced": True}],
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(results, [])

    def test_search_gives_same_language_rows_distinct_ids(self):
        provider = self.mod.AvistazProvider()

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/rules"):
                return self.mod.HttpResponse(200, b"<html>rules</html>", {})
            return self.mod.HttpResponse(200, _duplicate_language_release_page(), {})

        provider._http_get = get_bytes
        results = provider.search(
            {
                "kind": "movie",
                "title": "Decision to Leave",
                "year": 2022,
                "info_url": "https://avistaz.to/torrent/123-decision-to-leave",
            },
            [{"alpha3": "eng"}],
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(len(results), 2)
        ids = [item["id"] for item in results]
        self.assertEqual(len(set(ids)), 2)
        self.assertIn("12345", ids[0])
        self.assertIn("23456", ids[1])


class AvistazDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_fetches_direct_subtitle_payload(self):
        provider = self.mod.AvistazProvider()
        body = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n"
        calls = []

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del timeout
            calls.append((url, headers, cookies, allow_redirects))
            return self.mod.HttpResponse(200, body, {"content-type": "application/x-subrip"})

        provider._http_get = get_bytes
        result = provider.download(
            {
                "download_url": "https://avistaz.to/subtitles/23456/download",
                "filename": "decision-to-leave.en.srt",
                "release_info": "Decision to Leave 2022",
            },
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid", "user_agent": "UnitTest/1.0"},
        )

        payload = base64.b64decode(result["content_b64"])
        self.assertEqual(payload, b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        self.assertEqual(result["content_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertNotIn("encoding", result)
        self.assertEqual(calls[0][0], "https://avistaz.to/subtitles/23456/download")
        self.assertFalse(calls[0][3])

    def test_download_rejects_login_redirects_and_html(self):
        provider = self.mod.AvistazProvider()
        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            302, b"", {"location": "https://avistaz.to/login"}
        )

        with self.assertRaises(PermissionError):
            provider.download(
                {
                    "download_url": "https://avistaz.to/subtitles/23456/download",
                    "filename": "decision-to-leave.en.srt",
                },
                {"alpha3": "eng"},
                {"cookies": "avistazx_session=expired"},
            )

        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            200, b"<html><form action='/login'>login</form></html>", {"content-type": "text/html"}
        )

        with self.assertRaises(PermissionError):
            provider.download(
                {
                    "download_url": "https://avistaz.to/subtitles/23456/download",
                    "filename": "decision-to-leave.en.srt",
                },
                {"alpha3": "eng"},
                {"cookies": "avistazx_session=expired"},
            )

    def test_download_uses_content_disposition_filename_for_direct_payload(self):
        provider = self.mod.AvistazProvider()
        body = b"[Script Info]\nTitle: Decision to Leave\n"

        def get_bytes(url, headers, cookies, timeout=30, allow_redirects=True):
            del url, headers, cookies, timeout
            self.assertFalse(allow_redirects)
            return self.mod.HttpResponse(
                200,
                body,
                {
                    "content-type": "application/octet-stream",
                    "content-disposition": 'attachment; filename="decision-to-leave.en.ass"',
                },
            )

        provider._http_get = get_bytes
        result = provider.download(
            {
                "download_url": "https://avistaz.to/subtitles/23456/download",
                "filename": "download",
                "release_info": "Decision to Leave 2022",
            },
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertEqual(result["format"], "ass")
        self.assertEqual(result["content_type"], "text/x-ssa")

    def test_download_returns_zip_archive_for_host_extraction(self):
        provider = self.mod.AvistazProvider()
        archive = _zip_body()
        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            200, archive, {"content-type": "application/zip"}
        )

        result = provider.download(
            {
                "download_url": "https://avistaz.to/subtitles/12345/download",
                "filename": "decision-to-leave.en.zip",
                "release_info": "Decision to Leave 2022",
                "season": 2,
                "episode": 5,
            },
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["season"], 2)
        self.assertEqual(result["episode"], 5)
        self.assertNotIn("encoding", result)

    def test_download_returns_rar_archive_for_host_extraction(self):
        provider = self.mod.AvistazProvider()
        archive = _rar_body()
        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            200, archive, {"content-type": "application/vnd.rar"}
        )

        result = provider.download(
            {
                "download_url": "https://avistaz.to/subtitles/12345/download",
                "filename": "decision-to-leave.en.rar",
                "release_info": "Decision to Leave 2022",
            },
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertIsNone(result["season"])
        self.assertIsNone(result["episode"])

    def test_archive_detection_uses_bytes_instead_of_filename(self):
        provider = self.mod.AvistazProvider()
        body = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nSubtitle\r\n"

        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            200, body, {"content-type": "application/octet-stream"}
        )

        result = provider.download(
            {
                "download_url": "https://avistaz.to/subtitles/12345/download",
                "filename": "subtitle.rar",
            },
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid"},
        )

        self.assertEqual(base64.b64decode(result["content_b64"]), body.replace(b"\r\n", b"\n"))
        self.assertNotIn("archive_b64", result)


class AvistazRequestSecurityTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_rejects_unsafe_urls_before_cookie_parsing_or_io(self):
        provider = self.mod.AvistazProvider()
        unsafe_urls = (
            "http://avistaz.to/subtitles/123/download",
            "https://user:secret@avistaz.to/subtitles/123/download",
            "https://@avistaz.to/subtitles/123/download",
            "https://avistaz.to:444/subtitles/123/download",
            "https://evil.invalid/subtitles/123/download",
        )

        for url in unsafe_urls:
            with self.subTest(url=url):
                with patch.object(self.mod, "_parse_cookies", side_effect=AssertionError("cookies parsed")) as parse_cookies:
                    with patch.object(self.mod.urllib.request, "build_opener") as build_opener:
                        with self.assertRaisesRegex(ValueError, "HTTPS"):
                            provider.download({"download_url": url}, {"alpha3": "eng"}, {})
                parse_cookies.assert_not_called()
                build_opener.assert_not_called()

    def test_parser_discards_unsafe_download_links(self):
        unsafe_links = (
            b"http://avistaz.to/subtitles/23456/download",
            b"https://user:secret@avistaz.to/subtitles/23456/download",
            b"https://avistaz.to:444/subtitles/23456/download",
            b"https://evil.invalid/subtitles/23456/download",
        )

        for link in unsafe_links:
            with self.subTest(link=link):
                page = _release_page().replace(b"/subtitles/23456/download", link)
                parsed = self.mod.parse_release_page(page, "https://avistaz.to/torrent/123")
                urls = [subtitle["download_url"] for subtitle in parsed["subtitles"]]
                self.assertNotIn(link.decode("ascii"), urls)
                self.assertIn("https://avistaz.to/subtitles/12345/download", urls)

    def test_http_get_blocks_unsafe_redirects_before_forwarding_cookies(self):
        class FakeResponse:
            def __init__(self, status, body=b"", headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return self._body if size is None or size < 0 else self._body[:size]

        class FakeOpener:
            def __init__(self, redirect_handler, location):
                self.redirect_handler = redirect_handler
                self.location = location
                self.requests = []

            def open(self, request, timeout):
                del timeout
                self.requests.append(request)
                if len(self.requests) == 1:
                    redirected = self.redirect_handler.redirect_request(
                        request, None, 302, "Found", {"Location": self.location}, self.location
                    )
                    if redirected is None:
                        return FakeResponse(302, headers={"Location": self.location})
                    return self.open(redirected, 30)
                return FakeResponse(200, b"subtitle")

        unsafe_locations = (
            "https://evil.invalid/subtitles/123/download",
            "http://avistaz.to/subtitles/123/download",
            "https://avistaz.to:444/subtitles/123/download",
            "https://user:secret@avistaz.to/subtitles/123/download",
        )

        for location in unsafe_locations:
            with self.subTest(location=location):
                provider = self.mod.AvistazProvider()
                openers = []

                def make_opener(*handlers):
                    handler = handlers[0] if handlers else self.mod.urllib.request.HTTPRedirectHandler()
                    opener = FakeOpener(handler, location)
                    openers.append(opener)
                    return opener

                with patch.object(self.mod.urllib.request, "build_opener", side_effect=make_opener):
                    response = provider._http_get(
                        "https://avistaz.to/subtitles/start/download",
                        {"User-Agent": "UnitTest/1.0"},
                        {"avistazx_session": "secret"},
                    )

                opener = openers[0]
                self.assertEqual(
                    len(opener.requests),
                    1,
                    [(request.full_url, request.get_header("Cookie")) for request in opener.requests],
                )
                self.assertEqual(response.status, 302)
                self.assertEqual(opener.requests[0].get_header("Cookie"), "avistazx_session=secret")

    def test_http_get_preserves_same_origin_redirects_and_cookie(self):
        class FakeResponse:
            def __init__(self, status, body=b"", headers=None):
                self.status = status
                self._body = body
                self.headers = headers or {}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return self._body if size is None or size < 0 else self._body[:size]

        class FakeOpener:
            def __init__(self, redirect_handler):
                self.redirect_handler = redirect_handler
                self.requests = []

            def open(self, request, timeout):
                del timeout
                self.requests.append(request)
                if len(self.requests) == 1:
                    redirected = self.redirect_handler.redirect_request(
                        request,
                        None,
                        302,
                        "Found",
                        {"Location": "https://avistaz.to:443/subtitles/123/download"},
                        "https://avistaz.to:443/subtitles/123/download",
                    )
                    return self.open(redirected, 30)
                return FakeResponse(200, b"subtitle")

        provider = self.mod.AvistazProvider()
        openers = []

        def make_opener(*handlers):
            handler = handlers[0] if handlers else self.mod.urllib.request.HTTPRedirectHandler()
            opener = FakeOpener(handler)
            openers.append(opener)
            return opener

        with patch.object(self.mod.urllib.request, "build_opener", side_effect=make_opener):
            response = provider._http_get(
                "https://avistaz.to/subtitles/start/download",
                {"User-Agent": "UnitTest/1.0"},
                {"avistazx_session": "secret"},
            )

        opener = openers[0]
        self.assertEqual(response.status, 200)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(opener.requests[1].full_url, "https://avistaz.to:443/subtitles/123/download")
        self.assertEqual(opener.requests[1].get_header("Cookie"), "avistazx_session=secret")


class AvistazScoreTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_score_is_monotonic_for_zero_through_six_matches(self):
        scores = [self.mod._score(["match"] * count) for count in range(7)]

        self.assertEqual(scores, [0, 20, 40, 60, 80, 95, 95])
        self.assertTrue(all(left <= right for left, right in zip(scores, scores[1:])))
        self.assertLess(scores[0], min(scores[1:]))


class AvistazHtmlParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_release_page_survives_self_closing_void_and_stray_end_tags(self):
        html = b"""<!DOCTYPE html>
        <html>
          <head><meta charset="utf-8" /><link rel="stylesheet" href="/app.css" /></head>
          <body>
            <section id="content-area">
              <div class="block">
                <div class="table-responsive">
                  <table>
                    <tbody>
                      <tr><td>Title<br /></td><td>Decision to Leave 2022 1080p BluRay x264-GROUP</td></tr>
                      <tr>
                        <td>Subtitles</td>
                        <td>
                          <table>
                            <thead><tr><th>Language</th><th>Download</th><th>Uploader</th></tr></thead>
                            <tbody>
                              <tr>
                                <td><img src="/flags/en.png" />English<br /></span></td>
                                <td><a href="https://avistaz.to/subtitles/12345/download">English ZIP</a></td>
                                <td>alice</td>
                              </tr>
                            </tbody>
                          </table>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </section>
          </body>
        </html>"""

        parsed = self.mod.parse_release_page(html, "https://avistaz.to/torrent/1")

        self.assertEqual(parsed["title"], "Decision to Leave 2022 1080p BluRay x264-GROUP")
        self.assertEqual(len(parsed["subtitles"]), 1)
        self.assertEqual(parsed["subtitles"][0]["language"], "English")
        self.assertEqual(parsed["subtitles"][0]["download_url"], "https://avistaz.to/subtitles/12345/download")

    def test_download_returns_7z_archive_for_host_extraction(self):
        provider = self.mod.AvistazProvider()
        archive = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 24
        provider._http_get = lambda url, headers, cookies, timeout=30, allow_redirects=True: self.mod.HttpResponse(
            200, archive, {"content-type": "application/x-7z-compressed"}
        )
        result = provider.download(
            {"download_url": "https://avistaz.to/subtitles/12345/download", "filename": "sub.7z"},
            {"alpha3": "eng"},
            {"cookies": "avistazx_session=valid"},
        )
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())

    def test_http_get_bounds_read_and_closes_http_error(self):
        provider = self.mod.AvistazProvider()

        class BigResp:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"x" * (size if size and size > 0 else 64)

        class StubOpener:
            def __init__(self, result):
                self._result = result

            def open(self, req, timeout=None):
                del req, timeout
                if isinstance(self._result, Exception):
                    raise self._result
                return self._result

        with patch.object(self.mod, "MAX_RESPONSE_BYTES", 16):
            with patch.object(self.mod.urllib.request, "build_opener", return_value=StubOpener(BigResp())):
                with self.assertRaisesRegex(ValueError, "exceeded"):
                    provider._http_get("https://avistaz.to/rules", {}, {"avistazx_session": "s"})

            fp = io.BytesIO(b"error payload longer than sixteen bytes")
            err = self.mod.urllib.error.HTTPError("https://avistaz.to/rules", 403, "Forbidden", {}, fp)
            with patch.object(self.mod.urllib.request, "build_opener", return_value=StubOpener(err)):
                resp = provider._http_get("https://avistaz.to/rules", {}, {"avistazx_session": "s"})
            self.assertEqual(resp.status, 403)
            self.assertEqual(len(resp.body), 16)
            self.assertTrue(fp.closed)


if __name__ == "__main__":
    unittest.main()
