import base64
import hashlib
import importlib.util
import io
import socket
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "addic7ed"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("addic7ed_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shows_page():
    return b"""
    <html>
      <body>
        <table>
          <tr><td class="version"><h3><a href="/show/123">Example Show (2020)</a></h3></td></tr>
          <tr><td class="version"><h3><a href="/show/321">Other Show</a></h3></td></tr>
        </table>
      </body>
    </html>
    """


def _episode_page():
    return b"""
    <html>
      <body>
        <table>
          <tr class="epeven">
            <td>1</td>
            <td>2</td>
            <td><a href="/serie/Example_Show/1/2/Pilot">Pilot</a></td>
            <td>English</td>
            <td>WEB-DL+GROUP</td>
            <td>Completed</td>
            <td>HI</td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/2/123">Download</a></td>
          </tr>
          <tr class="epeven">
            <td>1</td>
            <td>2</td>
            <td><a href="/serie/Example_Show/1/2/Pilot">Pilot</a></td>
            <td>English</td>
            <td>WEB-DL+GROUP</td>
            <td>95%</td>
            <td></td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/2/incomplete">Download</a></td>
          </tr>
          <tr class="epeven">
            <td>1</td>
            <td>3</td>
            <td><a href="/serie/Example_Show/1/3/Next">Next</a></td>
            <td>English</td>
            <td>HDTV</td>
            <td>Completed</td>
            <td></td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/3/124">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """


def _episode_page_with_brazilian_portuguese():
    return b"""
    <html>
      <body>
        <table>
          <tr class="epeven">
            <td>1</td>
            <td>2</td>
            <td><a href="/serie/Example_Show/1/2/Pilot">Pilot</a></td>
            <td>Portuguese (Brazilian)</td>
            <td>WEB-DL+GROUP</td>
            <td>Completed</td>
            <td></td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/2/porbr">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """


def _episode_page_with_odd_row():
    return b"""
    <html>
      <body>
        <table>
          <tr class="epodd">
            <td>1</td>
            <td>2</td>
            <td><a href="/serie/Example_Show/1/2/Pilot">Pilot</a></td>
            <td>English</td>
            <td>HDTV.GROUP</td>
            <td>Completed</td>
            <td></td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/2/odd">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """


def _episode_page_with_language_variant(language_name, episode="2", marker="variant"):
    return (
        b"""
    <html>
      <body>
        <table>
          <tr class="epeven">
            <td>1</td>
            <td>"""
        + str(episode).encode()
        + b"""</td>
            <td><a href="/serie/Example_Show/1/"""
        + str(episode).encode()
        + b"""/Pilot">Pilot</a></td>
            <td>"""
        + language_name.encode("utf-8")
        + b"""</td>
            <td>WEB-DL+GROUP</td>
            <td>Completed</td>
            <td></td>
            <td></td>
            <td></td>
            <td><a href="/updated/1/"""
        + str(episode).encode()
        + b"/"
        + marker.encode()
        + b"""">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """
    )


def _movie_search_page():
    return b"""
    <html>
      <body>
        <table class="tabel">
          <tr><td><a href="movie/55">Dune (2021)</a></td></tr>
          <tr><td><a href="movie/66">Dune (1984)</a></td></tr>
        </table>
      </body>
    </html>
    """


def _movie_page():
    return b"""
    <html>
      <body>
        <table align="center" border="0" class="tabel95" width="100%">
          <tr><td class="NewsTitle">Version WEB-DL.GROUP, 0.00</td><td class="uploader">movie-uploader</td></tr>
          <tr>
            <td>English</td>
            <td>Completed</td>
            <td><a href="/download/movie/55/eng">Download</a></td>
          </tr>
          <tr><td><img src="/images/hi.jpg"></td></tr>
        </table>
      </body>
    </html>
    """


def _multi_language_movie_page():
    return b"""
    <html>
      <body>
        <table align="center" border="0" class="tabel95" width="100%">
          <tr><td class="NewsTitle">Version WEB-DL.GROUP, 0.00</td><td class="uploader">movie-uploader</td></tr>
          <tr>
            <td>English</td>
            <td>Completed</td>
            <td><a href="/download/movie/55/eng">Download</a></td>
          </tr>
          <tr>
            <td>Spanish</td>
            <td>Completed</td>
            <td><a href="/download/movie/55/spa">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """


def _partial_movie_page():
    return b"""
    <html>
      <body>
        <table align="center" border="0" class="tabel95" width="100%">
          <tr><td class="NewsTitle">Version WEB-DL.GROUP, 0.00</td><td class="uploader">movie-uploader</td></tr>
          <tr>
            <td>English</td>
            <td>99.86% Completed</td>
            <td><a href="/download/movie/55/eng-partial">Download</a></td>
          </tr>
        </table>
      </body>
    </html>
    """


class Addic7edSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_credentials_or_cookies(self):
        provider = self.mod.Addic7edProvider()

        with self.assertRaisesRegex(PermissionError, "credentials or cookies"):
            provider.search({"kind": "episode", "series": "Example Show"}, [{"alpha3": "eng"}], {})

    def test_episode_search_uses_cookies_and_parses_rows(self):
        provider = self.mod.Addic7edProvider()
        calls = []

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del timeout, allow_redirects
            calls.append((url, headers, cookies, params))
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/shows.php"):
                return self.mod.HttpResponse(200, _shows_page(), {})
            if url.endswith("/ajax_loadShow.php"):
                self.assertEqual(params, {"show": "123", "season": 1, "langs": "|"})
                self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
                return self.mod.HttpResponse(200, _episode_page(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "year": 2020,
                "season": 1,
                "episode": 2,
                "release_group": "GROUP",
            },
            [{"alpha3": "eng"}],
            {"cookies": "PHPSESSID=session; wikisubtitlesuser=user", "user_agent": "UnitTest/1.0"},
        )

        self.assertEqual(calls[0][0], "https://www.addic7ed.com/panel.php")
        self.assertEqual(calls[0][1]["User-Agent"], "UnitTest/1.0")
        self.assertEqual(calls[0][2]["PHPSESSID"], "session")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider"], "addic7ed")
        self.assertEqual(results[0]["language"], {"alpha3": "eng", "hi": True, "forced": False})
        self.assertEqual(results[0]["release_info"], "WEB-DL,GROUP")
        self.assertEqual(results[0]["provider_payload"]["download_link"], "updated/1/2/123")
        # Addic7ed lists the HI flag per row but has no hash lookup.
        self.assertIs(results[0]["hash_verifiable"], False)
        self.assertIs(results[0]["hearing_impaired_verifiable"], True)
        self.assertIs(results[0]["hearing_impaired"], True)
        self.assertIn("series", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertIn("source", results[0]["matches"])

    def test_episode_search_matches_requested_multi_episode_list(self):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/shows.php"):
                return self.mod.HttpResponse(200, _shows_page(), {})
            if url.endswith("/ajax_loadShow.php"):
                self.assertEqual(params, {"show": "123", "season": 1, "langs": "|"})
                return self.mod.HttpResponse(200, _episode_page(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "year": 2020,
                "season": 1,
                "episode": [2, 3],
            },
            [{"alpha3": "eng"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual([item["provider_payload"]["episode"] for item in results], [2, 3])

    def test_episode_search_preserves_brazilian_portuguese_country(self):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/shows.php"):
                return self.mod.HttpResponse(200, _shows_page(), {})
            if url.endswith("/ajax_loadShow.php"):
                return self.mod.HttpResponse(200, _episode_page_with_brazilian_portuguese(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "year": 2020,
                "season": 1,
                "episode": 2,
            },
            [{"alpha3": "por", "country_alpha2": "BR"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"], {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False})

    def test_episode_search_includes_odd_rows(self):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del headers, cookies, timeout, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/shows.php"):
                return self.mod.HttpResponse(200, _shows_page(), {})
            if url.endswith("/ajax_loadShow.php"):
                return self.mod.HttpResponse(200, _episode_page_with_odd_row(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "year": 2020,
                "season": 1,
                "episode": 2,
            },
            [{"alpha3": "eng"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["download_link"], "updated/1/2/odd")

    def test_movie_search_logs_in_and_parses_movie_page(self):
        provider = self.mod.Addic7edProvider()
        calls = []

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del timeout, cookies, allow_redirects
            calls.append(("GET", url, headers, params))
            if url.endswith("/login.php"):
                return self.mod.HttpResponse(200, b"<html>login</html>", {})
            if url.endswith("/search.php"):
                self.assertEqual(params, {"Submit": "Search", "search": "Dune"})
                self.assertEqual(headers["Referer"], "https://www.addic7ed.com/srch.php")
                return self.mod.HttpResponse(200, _movie_search_page(), {})
            if url.endswith("/movie/55"):
                return self.mod.HttpResponse(200, _movie_page(), {})
            raise AssertionError(url)

        def post_response(url, data, headers, cookies, timeout=30, allow_redirects=True):
            del timeout, cookies
            calls.append(("POST", url, data, headers, allow_redirects))
            self.assertEqual(data["username"], "user")
            self.assertEqual(data["password"], "pass")
            return self.mod.HttpResponse(302, b"", {"location": "/"})

        provider._http_get = get_response
        provider._http_post = post_response
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021, "release_group": "GROUP"},
            [{"alpha3": "eng"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(calls[0][1], "https://www.addic7ed.com/login.php")
        self.assertEqual(calls[1][0], "POST")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["download_link"], "download/movie/55/eng")
        self.assertEqual(results[0]["display"]["uploader"], "movie-uploader")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])

    def test_movie_search_returns_later_language_from_same_version_table(self):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del timeout, headers, cookies, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/search.php"):
                return self.mod.HttpResponse(200, _movie_search_page(), {})
            if url.endswith("/movie/55"):
                return self.mod.HttpResponse(200, _multi_language_movie_page(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021, "release_group": "GROUP"},
            [{"alpha3": "spa"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"], {"alpha3": "spa", "hi": False, "forced": False})
        self.assertEqual(results[0]["provider_payload"]["download_link"], "download/movie/55/spa")

    def test_movie_search_rejects_partial_completed_rows(self):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del timeout, headers, cookies, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/search.php"):
                return self.mod.HttpResponse(200, _movie_search_page(), {})
            if url.endswith("/movie/55"):
                return self.mod.HttpResponse(200, _partial_movie_page(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021, "release_group": "GROUP"},
            [{"alpha3": "eng"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual(results, [])


    def test_movie_lookup_uses_search_php_with_referer(self):
        # Regression: upstream get_movie_id() queries search.php (with a Referer),
        # not the front-page srch.php which can return an interstitial with no
        # movie table. Hitting srch.php must be treated as a bug.
        provider = self.mod.Addic7edProvider()
        seen = {}

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del cookies, timeout, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/srch.php"):
                raise AssertionError("movie lookup must not use srch.php")
            if url.endswith("/search.php"):
                seen["referer"] = headers.get("Referer")
                seen["params"] = params
                return self.mod.HttpResponse(200, _movie_search_page(), {})
            if url.endswith("/movie/55"):
                return self.mod.HttpResponse(200, _movie_page(), {})
            raise AssertionError(url)

        provider._http_get = get_response
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [{"alpha3": "eng"}],
            {"cookies": "PHPSESSID=session"},
        )

        self.assertEqual(seen["params"], {"Submit": "Search", "search": "Dune"})
        self.assertEqual(seen["referer"], "https://www.addic7ed.com/srch.php")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["download_link"], "download/movie/55/eng")


class Addic7edLanguageVariantTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _search_with_language(self, page, requested):
        provider = self.mod.Addic7edProvider()

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del headers, cookies, timeout, params, allow_redirects
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/shows.php"):
                return self.mod.HttpResponse(200, _shows_page(), {})
            if url.endswith("/ajax_loadShow.php"):
                return self.mod.HttpResponse(200, page, {})
            raise AssertionError(url)

        provider._http_get = get_response
        return provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "year": 2020,
                "season": 1,
                "episode": 2,
            },
            requested,
            {"cookies": "PHPSESSID=session"},
        )

    def test_language_from_name_resolves_addic7ed_variants(self):
        # Regression: these real Addic7ed row labels previously fell through to
        # None and the rows were silently dropped.
        cases = {
            "Chinese (Simplified)": {"alpha3": "zho"},
            "Chinese (Traditional)": {"alpha3": "zho", "script": "Hant"},
            "Spanish (Spain)": {"alpha3": "spa"},
            "Spanish (Latin America)": {"alpha3": "spa"},
            "French (Canadian)": {"alpha3": "fra", "country_alpha2": "CA"},
            "Galego": {"alpha3": "glg"},
            "Català": {"alpha3": "cat"},
            "Serbian (Cyrillic)": {"alpha3": "srp", "script": "Cyrl"},
            "Serbian (Latin)": {"alpha3": "srp", "script": "Latn"},
        }
        for name, expected in cases.items():
            with self.subTest(language=name):
                resolved = self.mod._language_from_name(name)
                self.assertIsNotNone(resolved, f"{name} must not resolve to None")
                payload = self.mod._language_payload(resolved)
                for key, value in expected.items():
                    self.assertEqual(payload.get(key), value, f"{name} -> {key}")

    def test_serbian_cyrillic_row_resolves_with_script(self):
        results = self._search_with_language(
            _episode_page_with_language_variant("Serbian (Cyrillic)"),
            [{"alpha3": "srp", "script": "Cyrl"}],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0]["language"],
            {"alpha3": "srp", "script": "Cyrl", "hi": False, "forced": False},
        )

    def test_chinese_traditional_row_resolves_with_script(self):
        results = self._search_with_language(
            _episode_page_with_language_variant("Chinese (Traditional)"),
            [{"alpha3": "zho", "script": "Hant"}],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0]["language"],
            {"alpha3": "zho", "script": "Hant", "hi": False, "forced": False},
        )

    def test_french_canadian_row_resolves_with_country(self):
        results = self._search_with_language(
            _episode_page_with_language_variant("French (Canadian)"),
            [{"alpha3": "fra"}],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0]["language"],
            {"alpha3": "fra", "country_alpha2": "CA", "hi": False, "forced": False},
        )

    def test_galego_row_is_not_dropped(self):
        results = self._search_with_language(
            _episode_page_with_language_variant("Galego"),
            [{"alpha3": "glg"}],
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"]["alpha3"], "glg")


class Addic7edDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_uses_referer_and_normalizes_text(self):
        provider = self.mod.Addic7edProvider()
        calls = []

        def get_response(url, headers, cookies, timeout=30, params=None, allow_redirects=True):
            del timeout, params, allow_redirects
            calls.append((url, headers, cookies))
            if url.endswith("/panel.php"):
                return self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/updated/1/2/123"):
                return self.mod.HttpResponse(
                    200,
                    b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello\r\n",
                    {"content-type": "text/plain"},
                )
            raise AssertionError(url)

        provider._http_get = get_response
        result = provider.download(
            {
                "page_url": "https://www.addic7ed.com/serie/Example_Show/1/2/Pilot",
                "download_link": "updated/1/2/123",
                "filename": "Example.Show.S01E02.srt",
            },
            {"alpha3": "eng"},
            {"cookies": "PHPSESSID=session"},
        )

        payload = base64.b64decode(result["content_b64"])
        self.assertEqual(payload, b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        self.assertEqual(result["content_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(result["format"], "srt")
        self.assertEqual(calls[1][1]["Referer"], "https://www.addic7ed.com/serie/Example_Show/1/2/Pilot")

    def test_download_reports_html_limit_response(self):
        provider = self.mod.Addic7edProvider()
        provider._http_get = lambda url, headers, cookies, timeout=30, params=None, allow_redirects=True: (
            self.mod.HttpResponse(200, b"panel", {})
            if url.endswith("/panel.php")
            else self.mod.HttpResponse(200, b"<html>limit</html>", {"content-type": "text/html"})
        )

        with self.assertRaisesRegex(RuntimeError, "download limit"):
            provider.download(
                {
                    "page_url": "https://www.addic7ed.com/serie/Example_Show/1/2/Pilot",
                    "download_link": "updated/1/2/123",
                    "filename": "Example.Show.S01E02.srt",
                },
                {"alpha3": "eng"},
                {"cookies": "PHPSESSID=session"},
            )


class Addic7edCookieTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_store_response_cookies_preserves_duplicate_set_cookie_headers(self):
        target = {}
        response = self.mod.HttpResponse(
            302,
            b"",
            [
                ("Set-Cookie", "PHPSESSID=session; path=/"),
                ("Set-Cookie", "wikisubtitlesuser=user; path=/"),
                ("Set-Cookie", "wikisubtitlespass=pass; path=/"),
            ],
        )

        self.mod._store_response_cookies(target, response)

        self.assertEqual(
            target,
            {
                "PHPSESSID": "session",
                "wikisubtitlesuser": "user",
                "wikisubtitlespass": "pass",
            },
        )


class _FakeRawResponse:
    """Stand-in for the object urllib's opener.open() returns."""

    def __init__(self, status, body=b"ok", headers=None):
        self.status = status
        self._body = body
        self.headers = _FakeHeaders(headers or [])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]


class _FakeHeaders:
    def __init__(self, items):
        self._items = list(items)

    def items(self):
        return list(self._items)


class _FakeOpener:
    """Replaces urllib.request.build_opener(); replays a scripted sequence."""

    def __init__(self, steps):
        self._steps = list(steps)
        self.calls = 0

    def open(self, request, timeout=None):
        del request, timeout
        self.calls += 1
        if not self._steps:
            raise AssertionError("opener.open called more times than scripted")
        step = self._steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class Addic7edTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self._orig_build_opener = self.mod.urllib.request.build_opener
        self._orig_sleep = self.mod.time.sleep
        self._sleeps = []
        # Module-level time.sleep is monkeypatched so retries never actually wait.
        self.mod.time.sleep = lambda delay: self._sleeps.append(delay)

    def tearDown(self):
        self.mod.urllib.request.build_opener = self._orig_build_opener
        self.mod.time.sleep = self._orig_sleep

    def _install_opener(self, steps):
        opener = _FakeOpener(steps)
        self.mod.urllib.request.build_opener = lambda *args, **kwargs: opener
        return opener

    def _get(self, **kwargs):
        return self.mod._http_request("GET", "https://www.addic7ed.com/shows.php", {}, {}, **kwargs)

    def test_url_error_is_retried_then_succeeds(self):
        opener = self._install_opener(
            [
                urllib.error.URLError("connection refused"),
                _FakeRawResponse(200, b"recovered"),
            ]
        )
        response = self._get()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"recovered")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self._sleeps), 1)

    def test_timeout_is_retried_twice_then_succeeds(self):
        opener = self._install_opener(
            [
                socket.timeout("timed out"),
                socket.timeout("timed out"),
                _FakeRawResponse(200, b"ok"),
            ]
        )
        response = self._get()
        self.assertEqual(response.status, 200)
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self._sleeps), 2)

    def test_503_get_is_retried_then_succeeds(self):
        opener = self._install_opener(
            [
                self._http_error(503),
                _FakeRawResponse(200, b"ok"),
            ]
        )
        response = self._get()
        self.assertEqual(response.status, 200)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(len(self._sleeps), 1)

    def test_persistent_url_error_raises_after_three_attempts(self):
        opener = self._install_opener(
            [
                urllib.error.URLError("connection refused"),
                urllib.error.URLError("connection refused"),
                urllib.error.URLError("connection refused"),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "Addic7ed request failed"):
            self._get()
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self._sleeps), 2)

    def test_404_is_not_retried_and_maps_to_response(self):
        opener = self._install_opener([self._http_error(404, b"missing")])
        response = self._get()
        self.assertEqual(response.status, 404)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self._sleeps, [])

    def test_403_is_not_retried(self):
        opener = self._install_opener([self._http_error(403)])
        response = self._get()
        self.assertEqual(response.status, 403)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self._sleeps, [])

    def test_value_error_propagates_on_first_attempt(self):
        opener = self._install_opener([ValueError("boom")])
        with self.assertRaises(ValueError):
            self._get()
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self._sleeps, [])

    def test_post_5xx_is_not_retried(self):
        # A non-idempotent POST (login) must never be re-submitted on a 5xx.
        opener = self._install_opener([self._http_error(503, b"server error")])
        response = self.mod._http_request(
            "POST",
            "https://www.addic7ed.com/dologin.php",
            {},
            {},
            data={"username": "u", "password": "p"},
        )
        self.assertEqual(response.status, 503)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(self._sleeps, [])

    def test_429_honors_retry_after_header(self):
        opener = self._install_opener(
            [
                self._http_error(429, b"slow down", [("Retry-After", "2")]),
                _FakeRawResponse(200, b"ok"),
            ]
        )
        response = self._get()
        self.assertEqual(response.status, 200)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(self._sleeps, [2])

    def _http_error(self, code, body=b"", headers=None):
        return urllib.error.HTTPError(
            url="https://www.addic7ed.com/shows.php",
            code=code,
            msg="error",
            hdrs=_FakeHeaders(headers or []),
            fp=io.BytesIO(body),
        )


class Addic7edHtmlParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_episode_and_show_parsers_survive_self_closing_void_and_stray_end_tags(self):
        shows_html = b"""<!DOCTYPE html>
        <html>
          <head><meta charset="utf-8" /><link rel="stylesheet" href="/s.css" /></head>
          <body>
            <table>
              <tr><td class="version"><img src="/icon.gif" /><h3><a href="/show/123">Example Show (2020)</a></h3></span></td></tr>
            </table>
          </body>
        </html>"""
        episodes_html = b"""<!DOCTYPE html>
        <html>
          <head><meta charset="utf-8" /></head>
          <body>
            <table>
              <tr class="epeven">
                <td>1<br /></td>
                <td>2</td>
                <td><img src="/ep.gif" /><a href="/serie/Example_Show/1/2/Pilot">Pilot</a></span></td>
                <td>English</td>
                <td>WEB-DL+GROUP<br /></td>
                <td>Completed</td>
                <td><img src="/hi.png" />HI</td>
                <td></td>
                <td></td>
                <td><a href="/updated/1/2/123">Download</a></td>
              </tr>
            </table>
          </body>
        </html>"""

        shows = self.mod.parse_show_ids(shows_html)
        rows = self.mod.parse_episode_rows(
            episodes_html,
            "Example Show",
            {"kind": "episode", "series": "Example Show", "season": 1, "episode": 2},
        )

        self.assertEqual(shows.get("example show 2020"), "123")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["download_link"], "updated/1/2/123")
        self.assertEqual(rows[0]["release_info"], "WEB-DL,GROUP")


class Addic7edHardeningTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_and_http_reject_disallowed_urls_before_sending_cookies(self):
        provider = self.mod.Addic7edProvider()
        bad_links = (
            "https://evil.example/sub.srt",
            "http://www.addic7ed.com/updated/1/2/123",
            "file:///etc/passwd",
            "//evil.example/sub.srt",
            "https://user:pass@www.addic7ed.com/updated/1/2/123",
        )
        for link in bad_links:
            with self.subTest(link=link):
                with self.assertRaisesRegex(ValueError, "addic7ed.com"):
                    provider.download(
                        {"download_link": link, "page_url": "https://www.addic7ed.com/show/1"},
                        {"alpha3": "eng"},
                        {"cookies": "PHPSESSID=secret"},
                    )
        with self.assertRaisesRegex(ValueError, "addic7ed.com"):
            self.mod._http_request_once("GET", "file:///etc/passwd", {}, {"PHPSESSID": "secret"})

    def test_redirect_handler_blocks_off_host_and_allows_addic7ed_https(self):
        handler = self.mod._Addic7edRedirectHandler()
        req = self.mod.urllib.request.Request(
            "https://www.addic7ed.com/updated/1/2/123",
            headers={"Cookie": "PHPSESSID=secret"},
        )
        for bad in (
            "https://evil.example/steal",
            "http://www.addic7ed.com/updated/1/2/123",
            "file:///etc/passwd",
        ):
            with self.subTest(target=bad):
                with self.assertRaisesRegex(ValueError, "addic7ed.com"):
                    handler.redirect_request(req, None, 302, "Found", {}, bad)
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "/updated/1/2/999")
        self.assertEqual(redirected.full_url, "https://www.addic7ed.com/updated/1/2/999")

    def test_http_request_once_bounds_response_size_and_closes_http_error(self):
        orig_build_opener = self.mod.urllib.request.build_opener
        orig_max = self.mod.MAX_RESPONSE_BYTES
        try:
            self.mod.MAX_RESPONSE_BYTES = 16
            opener = _FakeOpener([_FakeRawResponse(200, b"x" * 32)])
            self.mod.urllib.request.build_opener = lambda *args, **kwargs: opener
            with self.assertRaisesRegex(ValueError, "exceeded"):
                self.mod._http_request_once("GET", "https://www.addic7ed.com/shows.php", {}, {})

            fp = io.BytesIO(b"too much error body here")
            err = urllib.error.HTTPError(
                "https://www.addic7ed.com/shows.php", 500, "err", _FakeHeaders([]), fp
            )
            opener = _FakeOpener([err])
            self.mod.urllib.request.build_opener = lambda *args, **kwargs: opener
            response = self.mod._http_request_once("GET", "https://www.addic7ed.com/shows.php", {}, {})
            self.assertEqual(response.status, 500)
            self.assertEqual(len(response.body), 16)
            self.assertTrue(fp.closed)
        finally:
            self.mod.urllib.request.build_opener = orig_build_opener
            self.mod.MAX_RESPONSE_BYTES = orig_max

    def test_content_payload_omits_encoding_for_non_utf8_bytes(self):
        cp1251 = "1\n00:00:01,000 --> 00:00:02,000\nПривет\n".encode("cp1251")
        non_utf8 = self.mod._content_payload(cp1251, "srt")
        self.assertNotIn("encoding", non_utf8)

        utf8 = self.mod._content_payload("1\n00:00:01,000 --> 00:00:02,000\nHello\n".encode("utf-8"), "srt")
        self.assertEqual(utf8["encoding"], "utf-8")


if __name__ == "__main__":
    unittest.main()
