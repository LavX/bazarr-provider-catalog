import base64
import hashlib
import importlib.util
import io
import json
import socket
import unittest
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "legendasnet"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "legendasnet_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture(name):
    return (FIXTURE_DIR / name).read_bytes()


def _json_fixture(name):
    return json.loads((FIXTURE_DIR / name).read_text())


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


class LegendasNetSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_requires_username_and_password(self):
        provider = self.mod.LegendasNetProvider()

        with self.assertRaisesRegex(PermissionError, "username and password"):
            provider.search(_json_fixture("legendasnet_video_dune_2021.json"), [{"alpha3": "por-BR"}], {})

        with self.assertRaisesRegex(PermissionError, "username and password"):
            provider.search(
                _json_fixture("legendasnet_video_dune_2021.json"),
                [{"alpha3": "por", "country": "BR"}],
                {"username": "user"},
            )

    def test_movie_search_logs_in_and_returns_forced_and_normal_results(self):
        provider = self.mod.LegendasNetProvider()
        calls = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del headers, timeout
            calls.append((method, url, dict(json_body or {})))
            if url.endswith("/login"):
                self.assertEqual(method, "POST")
                self.assertEqual(json_body, {"email": "user", "password": "pass"})
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del timeout
            parts = urllib.parse.urlsplit(url)
            qs = urllib.parse.parse_qs(parts.query)
            calls.append(("GET", parts.path, qs))
            self.assertEqual(parts.path, "/api/v1/search/movie")
            self.assertEqual(headers["Authorization"], "Bearer unit-token")
            self.assertEqual(
                qs,
                {
                    "page": ["1"],
                    "per_page": ["25"],
                    "tmdb_id": ["438631"],
                },
            )
            return self.mod.HttpResponse(200, _fixture("legendasnet_search_dune.json"), {})

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por", "alpha2": "pt", "country": "BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[1][0], "GET")
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["provider"], "legendasnet")
        self.assertEqual(results[0]["language"], {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False})
        self.assertEqual(results[0]["provider_payload"]["file_id"], 101)
        self.assertEqual(results[0]["page_link"], "https://legendas.net/legenda?movie_id=438631&legenda_id=101")
        self.assertIn("title", results[0]["matches"])
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertIn("release_group", results[0]["matches"])
        self.assertTrue(results[1]["language"]["forced"])
        self.assertTrue(results[1]["provider_payload"]["forced"])

    def test_movie_search_accepts_provider_hub_country_alpha2_language_payload(self):
        provider = self.mod.LegendasNetProvider()

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            if "/search/movie?" in url:
                return self.mod.HttpResponse(200, _fixture("legendasnet_search_dune.json"), {})
            raise AssertionError(url)

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(len(results), 2)

    def test_movie_search_falls_back_to_title_and_alternative_when_tmdb_id_missing(self):
        provider = self.mod.LegendasNetProvider()
        searched_queries = []
        video = _json_fixture("legendasnet_video_dune_2021.json")
        # Keep imdb_id present to prove Legendas.net ignores imdb_id and falls back to title.
        video.pop("tmdb_id")

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            self.assertNotIn("imdb_id", qs)
            self.assertNotIn("tmdb_id", qs)
            searched_queries.append(qs["name"][0])
            if qs["name"][0] == "Dune: Part One":
                return self.mod.HttpResponse(200, b'{"success": true, "movies": []}', {})
            if qs["name"][0] == "Dune":
                return self.mod.HttpResponse(200, _fixture("legendasnet_search_dune.json"), {})
            raise AssertionError(url)

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            video,
            [{"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(searched_queries, ["Dune: Part One", "Dune"])
        self.assertEqual(len(results), 2)

    def test_episode_search_uses_series_tmdb_id_as_query_params_and_filters_episode(self):
        provider = self.mod.LegendasNetProvider()

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            parts = urllib.parse.urlsplit(url)
            self.assertEqual(parts.path, "/api/v1/search/tv")
            self.assertEqual(
                urllib.parse.parse_qs(parts.query),
                {
                    "page": ["1"],
                    "per_page": ["25"],
                    "tv_episode": ["1"],
                    "tv_season": ["1"],
                    "tmdb_id": ["87108"],
                },
            )
            return self.mod.HttpResponse(200, _fixture("legendasnet_search_chernobyl.json"), {})

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            _json_fixture("legendasnet_video_chernobyl_s01e01.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual([item["provider_payload"]["file_id"] for item in results], [201])
        self.assertEqual(results[0]["page_link"], "https://legendas.net/tv_legenda?movie_id=87108&legenda_id=201")
        # Season/episode are carried so the host can pick the archive member.
        self.assertEqual(results[0]["provider_payload"]["season"], 1)
        self.assertEqual(results[0]["provider_payload"]["episode"], 1)
        self.assertIn("series", results[0]["matches"])
        self.assertIn("series_imdb_id", results[0]["matches"])
        self.assertIn("season", results[0]["matches"])
        self.assertIn("episode", results[0]["matches"])

    def test_episode_search_falls_back_to_series_name_when_tmdb_id_is_missing(self):
        provider = self.mod.LegendasNetProvider()
        video = _json_fixture("legendasnet_video_chernobyl_s01e01.json")
        # Keep series_imdb_id present to prove Legendas.net falls back to series name without series_tmdb_id.
        video.pop("series_tmdb_id")
        search_queries = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            parts = urllib.parse.urlsplit(url)
            self.assertEqual(parts.path, "/api/v1/search/tv")
            search_queries.append(urllib.parse.parse_qs(parts.query))
            return self.mod.HttpResponse(200, _fixture("legendasnet_search_chernobyl.json"), {})

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            video,
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(
            search_queries,
            [{"name": ["Chernobyl"], "page": ["1"], "per_page": ["25"], "tv_episode": ["1"], "tv_season": ["1"]}],
        )
        self.assertEqual([item["provider_payload"]["file_id"] for item in results], [201])

    def test_search_uses_only_tmdb_id_when_movie_tmdb_id_is_available(self):
        provider = self.mod.LegendasNetProvider()
        search_queries = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            search_queries.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query))
            return self.mod.HttpResponse(200, _fixture("legendasnet_search_dune.json"), {})

        provider._http_json = post_login
        provider._http_get = get_search
        provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(search_queries, [{"page": ["1"], "per_page": ["25"], "tmdb_id": ["438631"]}])

    def test_search_uses_only_series_tmdb_id_when_episode_tmdb_id_is_available(self):
        provider = self.mod.LegendasNetProvider()
        search_queries = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            search_queries.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query))
            return self.mod.HttpResponse(200, _fixture("legendasnet_search_chernobyl.json"), {})

        provider._http_json = post_login
        provider._http_get = get_search
        provider.search(
            _json_fixture("legendasnet_video_chernobyl_s01e01.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(
            search_queries,
            [{"page": ["1"], "per_page": ["25"], "tv_episode": ["1"], "tv_season": ["1"], "tmdb_id": ["87108"]}],
        )

    def test_search_handles_null_release_name_and_uses_item_tmdb_id_for_page_link(self):
        provider = self.mod.LegendasNetProvider()
        tv_payload = json.dumps(
            {
                "tv_shows": [
                    {
                        "id": 10,
                        "path": "/api/v1/download/tv/21/10/show.srt?movie_id=21&legenda_id=10",
                        "tmdb_id": 21,
                        "name": "Show",
                        "season": 1,
                        "episode": 2,
                        "release_name": None,
                        "uploader": "someone",
                    }
                ],
                "page": 1,
                "per_page": 25,
                "has_more": False,
            }
        ).encode("utf-8")
        provider._http_json = lambda method, url, headers=None, json_body=None, timeout=30: self.mod.HttpResponse(
            200, _fixture("legendasnet_login.json"), {}
        )
        provider._http_get = lambda url, headers=None, timeout=30: self.mod.HttpResponse(200, tv_payload, {})

        results = provider.search(
            {"kind": "episode", "series": "Show", "season": 1, "episode": 2, "series_tmdb_id": 21},
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["page_link"], "https://legendas.net/tv_legenda?movie_id=21&legenda_id=10")
        self.assertEqual(results[0]["release_info"], "Legendas.net subtitle")

    def test_search_reauthenticates_once_after_expired_access_token(self):
        provider = self.mod.LegendasNetProvider()
        login_tokens = ["old-token", "new-token"]
        login_calls = []
        search_authorizations = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                login_calls.append(1)
                token = login_tokens[len(login_calls) - 1]
                return self.mod.HttpResponse(200, json.dumps({"access_token": token}).encode(), {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del timeout
            if "/search/movie?" in url:
                authorization = (headers or {}).get("Authorization")
                search_authorizations.append(authorization)
                if authorization == "Bearer old-token":
                    return self.mod.HttpResponse(401, b"expired", {})
                return self.mod.HttpResponse(200, _fixture("legendasnet_search_dune.json"), {})
            raise AssertionError(url)

        provider._http_json = post_login
        provider._http_get = get_search
        results = provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertTrue(results)
        self.assertEqual(len(login_calls), 2)
        self.assertEqual(search_authorizations, ["Bearer old-token", "Bearer new-token"])

    def test_search_raises_after_one_reauthentication_if_token_stays_invalid(self):
        provider = self.mod.LegendasNetProvider()
        login_calls = []
        search_calls = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                login_calls.append(1)
                return self.mod.HttpResponse(
                    200,
                    json.dumps({"access_token": f"token-{len(login_calls)}"}).encode(),
                    {},
                )
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            if "/search/movie?" in url:
                search_calls.append(1)
                status = 401 if len(search_calls) == 1 else 403
                return self.mod.HttpResponse(status, b"invalid token", {})
            raise AssertionError(url)

        provider._http_json = post_login
        provider._http_get = get_search
        with self.assertRaisesRegex(PermissionError, "token"):
            provider.search(
                _json_fixture("legendasnet_video_dune_2021.json"),
                [{"alpha3": "por-BR"}],
                {"username": "user", "password": "pass"},
            )

        self.assertEqual(len(login_calls), 2)
        self.assertEqual(len(search_calls), 2)

    def test_search_does_not_repeat_login_when_reauthentication_credentials_are_rejected(self):
        provider = self.mod.LegendasNetProvider()
        login_calls = []
        search_calls = []

        def post_login(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            if url.endswith("/login"):
                login_calls.append(1)
                status = 200 if len(login_calls) == 1 else 401
                body = json.dumps({"access_token": "old-token"}).encode() if status == 200 else b"invalid credentials"
                return self.mod.HttpResponse(status, body, {})
            raise AssertionError(url)

        def get_search(url, headers=None, timeout=30):
            del headers, timeout
            if "/search/movie?" in url:
                search_calls.append(1)
                return self.mod.HttpResponse(401, b"expired", {})
            raise AssertionError(url)

        provider._http_json = post_login
        provider._http_get = get_search
        with self.assertRaisesRegex(PermissionError, "username or password"):
            provider.search(
                _json_fixture("legendasnet_video_dune_2021.json"),
                [{"alpha3": "por-BR"}],
                {"username": "user", "password": "pass"},
            )

        self.assertEqual(len(login_calls), 2)
        self.assertEqual(len(search_calls), 1)

    def test_unsuccessful_api_payload_returns_no_results(self):
        provider = self.mod.LegendasNetProvider()
        provider._http_json = lambda method, url, headers=None, json_body=None, timeout=30: (
            self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})
        )
        provider._http_get = lambda url, headers=None, timeout=30: (
            self.mod.HttpResponse(200, b'{"success": false, "error": "not found"}', {})
        )

        results = provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(results, [])


class LegendasNetDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_reauthenticates_once_and_preserves_archive_handoff(self):
        provider = self.mod.LegendasNetProvider()
        archive_body = _zip_body(
            {"episode.srt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nLine\r\n"}
        )
        login_calls = []
        download_authorizations = []

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, timeout
            if url.endswith("/login"):
                login_calls.append(1)
                return self.mod.HttpResponse(
                    200,
                    json.dumps({"access_token": f"token-{len(login_calls)}"}).encode(),
                    {},
                )
            raise AssertionError(url)

        def get(url, headers=None, timeout=30):
            del timeout
            self.assertEqual(url, "https://legendas.net/download/tv/201")
            authorization = (headers or {}).get("Authorization")
            download_authorizations.append(authorization)
            if authorization == "Bearer token-1":
                return self.mod.HttpResponse(401, b"expired", {})
            return self.mod.HttpResponse(200, archive_body, {"content-type": "application/zip"})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/tv/201",
                "filename": "legendasnet.201.zip",
                "episode": 1,
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(len(login_calls), 2)
        self.assertEqual(download_authorizations, ["Bearer token-1", "Bearer token-2"])
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive_body)
        self.assertEqual(result["member"], "episode.srt")

    def test_download_zip_archive_returns_raw_archive_for_host(self):
        provider = self.mod.LegendasNetProvider()
        archive_body = _zip_body(
            {
                "Dune.Part.One.2021.pt-BR.srt": b"1\r\n00:00:01,000 --> 00:00:02,000\r\nMovie line\r\n",
                "README.txt": b"not a subtitle",
            }
        )

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del timeout
            self.assertEqual(headers["Authorization"], "Bearer unit-token")
            self.assertEqual(url, "https://legendas.net/download/movie/101")
            return self.mod.HttpResponse(200, archive_body, {"content-type": "application/zip"})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/movie/101",
                "filename": "legendasnet.101.zip",
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        # Host-side extraction: the raw archive is forwarded with the member the
        # provider selected. No extraction, decoding, or encoding guess worker-side.
        self.assertEqual(base64.b64decode(result["archive_b64"]), archive_body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive_body).hexdigest())
        self.assertEqual(result["member"], "Dune.Part.One.2021.pt-BR.srt")
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_rar_archive_returns_raw_archive_with_episode(self):
        provider = self.mod.LegendasNetProvider()
        archive_body = b"Rar!\x1a\x07\x00rar-bytes"

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del headers, timeout
            return self.mod.HttpResponse(200, archive_body, {})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/tv/201",
                "filename": "legendasnet.201.zip",
                "episode": 1,
                "season": 1,
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive_body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive_body).hexdigest())
        self.assertEqual(result["episode"], 1)
        self.assertNotIn("member", result)
        self.assertNotIn("encoding", result)

    def test_download_7z_archive_returns_raw_archive_with_episode(self):
        provider = self.mod.LegendasNetProvider()
        archive_body = b"7z\xbc\xaf\x27\x1c7z-bytes"

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del headers, timeout
            return self.mod.HttpResponse(200, archive_body, {})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/movie/101",
                "filename": "legendasnet.101.zip",
                "episode": None,
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(base64.b64decode(result["archive_b64"]), archive_body)
        self.assertIsNone(result["episode"])
        self.assertNotIn("member", result)

    def test_download_rejects_empty_body(self):
        provider = self.mod.LegendasNetProvider()
        provider._http_json = lambda method, url, headers=None, json_body=None, timeout=30: self.mod.HttpResponse(
            200, _fixture("legendasnet_login.json"), {}
        )
        provider._http_get = lambda url, headers=None, timeout=30: self.mod.HttpResponse(200, b"   ", {})

        with self.assertRaisesRegex(ValueError, "empty body"):
            provider.download(
                {"download_link": "/download/movie/101", "filename": "legendasnet.101.zip"},
                {"alpha3": "por-BR"},
                {"username": "user", "password": "pass"},
            )

    def test_download_rejects_html_error_page(self):
        provider = self.mod.LegendasNetProvider()
        provider._http_json = lambda method, url, headers=None, json_body=None, timeout=30: self.mod.HttpResponse(
            200, _fixture("legendasnet_login.json"), {}
        )
        provider._http_get = lambda url, headers=None, timeout=30: self.mod.HttpResponse(
            200, b"<!DOCTYPE html><html><body>error</body></html>", {}
        )

        with self.assertRaisesRegex(ValueError, "HTML/error page"):
            provider.download(
                {"download_link": "/download/movie/101", "filename": "legendasnet.101.zip"},
                {"alpha3": "por-BR"},
                {"username": "user", "password": "pass"},
            )

    def test_direct_ass_download_keeps_real_format_despite_zip_filename(self):
        provider = self.mod.LegendasNetProvider()
        subtitle_body = (
            b"[Script Info]\r\nScriptType: v4.00+\r\n\r\n[Events]\r\n"
            b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Movie line\r\n"
        )

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del headers, timeout
            self.assertEqual(url, "https://legendas.net/legendas/dune.por-br.ass")
            return self.mod.HttpResponse(200, subtitle_body, {"content-type": "text/plain"})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/legendas/dune.por-br.ass",
                "filename": "legendasnet.101.pt-br.zip",
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(result["format"], "ass")
        self.assertEqual(result["content_type"], "text/x-ssa")
        self.assertNotIn("encoding", result)
        self.assertNotIn("archive_b64", result)
        decoded = base64.b64decode(result["content_b64"])
        self.assertEqual(decoded, self.mod._normalize_line_endings(subtitle_body))

    def test_direct_download_uses_content_disposition_filename_for_format(self):
        provider = self.mod.LegendasNetProvider()
        subtitle_body = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nMovie line\n"

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del headers, timeout
            return self.mod.HttpResponse(
                200,
                subtitle_body,
                {"Content-Disposition": 'attachment; filename="dune.por-br.vtt"'},
            )

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/movie/101",
                "filename": "legendasnet.101.pt-br.zip",
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(result["format"], "vtt")
        self.assertEqual(result["content_type"], "text/vtt")

    def test_direct_download_without_extension_sniffs_content(self):
        provider = self.mod.LegendasNetProvider()
        subtitle_body = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nMovie line\n"

        def request(method, url, headers=None, json_body=None, timeout=30):
            del method, headers, json_body, timeout
            return self.mod.HttpResponse(200, _fixture("legendasnet_login.json"), {})

        def get(url, headers=None, timeout=30):
            del headers, timeout
            return self.mod.HttpResponse(200, subtitle_body, {})

        provider._http_json = request
        provider._http_get = get
        result = provider.download(
            {
                "provider": "legendasnet",
                "schema": 1,
                "download_link": "/download/movie/101",
                "filename": "legendasnet.101.pt-br.zip",
            },
            {"alpha3": "por-BR"},
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(result["format"], "vtt")

    def test_download_reports_daily_limit(self):
        provider = self.mod.LegendasNetProvider()
        provider._http_json = lambda method, url, headers=None, json_body=None, timeout=30: self.mod.HttpResponse(
            200,
            _fixture("legendasnet_login.json"),
            {},
        )
        provider._http_get = lambda url, headers=None, timeout=30: self.mod.HttpResponse(429, b"limit", {})

        with self.assertRaisesRegex(RuntimeError, "Daily download limit"):
            provider.download(
                {"download_link": "/download/movie/101", "filename": "legendasnet.101.zip"},
                {"alpha3": "por-BR"},
                {"username": "user", "password": "pass"},
            )


class _FakeUrlopenResponse:
    def __init__(self, status, body, headers):
        self.status = status
        self._body = body
        self.headers = _FakeHeaders(headers)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]


class _FakeHeaders:
    def __init__(self, headers):
        self._headers = dict(headers or {})

    def items(self):
        return self._headers.items()


class LegendasNetTransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.slept = []
        self._real_sleep = self.mod.time.sleep
        self.mod.time.sleep = lambda seconds: self.slept.append(seconds)
        self._real_open = self.mod._OPENER.open

    def tearDown(self):
        self.mod.time.sleep = self._real_sleep
        self.mod._OPENER.open = self._real_open

    def _install_urlopen(self, outcomes):
        calls = {"count": 0}

        def fake_open(request, timeout=None):
            del request, timeout
            outcome = outcomes[calls["count"]]
            calls["count"] += 1
            if isinstance(outcome, Exception):
                raise outcome
            status, body, headers = outcome
            return _FakeUrlopenResponse(status, body, headers)

        self.mod._OPENER.open = fake_open
        return calls

    def test_http_get_retries_transient_urlerror_then_succeeds(self):
        provider = self.mod.LegendasNetProvider()
        calls = self._install_urlopen(
            [
                urllib.error.URLError("connection reset"),
                (200, b"subtitle-bytes", {"content-type": "text/plain"}),
            ]
        )

        response = provider._http_get("https://legendas.net/download/movie/101")

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"subtitle-bytes")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.slept), 1)

    def test_http_get_retries_timeout_twice_then_succeeds(self):
        provider = self.mod.LegendasNetProvider()
        calls = self._install_urlopen(
            [
                socket.timeout("timed out"),
                socket.timeout("timed out"),
                (200, b"ok", {}),
            ]
        )

        response = provider._http_get("https://legendas.net/download/movie/101")

        self.assertEqual(response.status, 200)
        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(self.slept), 2)

    def test_http_get_retries_on_503_then_succeeds(self):
        provider = self.mod.LegendasNetProvider()

        def make_503():
            return urllib.error.HTTPError(
                "https://legendas.net/download/movie/101", 503, "Service Unavailable", {}, io.BytesIO(b"down")
            )

        calls = self._install_urlopen(
            [
                make_503(),
                (200, b"recovered", {}),
            ]
        )

        response = provider._http_get("https://legendas.net/download/movie/101")

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b"recovered")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.slept), 1)

    def test_http_get_does_not_retry_404(self):
        provider = self.mod.LegendasNetProvider()

        def make_404():
            return urllib.error.HTTPError(
                "https://legendas.net/download/movie/101", 404, "Not Found", {}, io.BytesIO(b"missing")
            )

        calls = self._install_urlopen([make_404()])

        response = provider._http_get("https://legendas.net/download/movie/101")

        # 4xx (other than 429) is converted to a status-bearing response on the
        # first attempt and never retried.
        self.assertEqual(response.status, 404)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(self.slept, [])

    def test_http_get_does_not_retry_after_final_transient_failure(self):
        provider = self.mod.LegendasNetProvider()
        calls = self._install_urlopen(
            [
                urllib.error.URLError("reset"),
                urllib.error.URLError("reset"),
                urllib.error.URLError("reset"),
            ]
        )

        with self.assertRaises(urllib.error.URLError):
            provider._http_get("https://legendas.net/download/movie/101")

        # Exactly HTTP_MAX_ATTEMPTS attempts, then the same transport error
        # propagates unchanged.
        self.assertEqual(calls["count"], self.mod.HTTP_MAX_ATTEMPTS)
        self.assertEqual(len(self.slept), self.mod.HTTP_MAX_ATTEMPTS - 1)

    def test_http_get_honors_retry_after_on_429(self):
        provider = self.mod.LegendasNetProvider()

        def make_429():
            return urllib.error.HTTPError(
                "https://legendas.net/download/movie/101",
                429,
                "Too Many Requests",
                {"Retry-After": "5"},
                io.BytesIO(b"slow down"),
            )

        self._install_urlopen(
            [
                make_429(),
                (200, b"ok", {}),
            ]
        )

        response = provider._http_get("https://legendas.net/download/movie/101")

        self.assertEqual(response.status, 200)
        # Retry-After (5s) wins over the small backoff base on the 429 retry.
        self.assertEqual(self.slept, [5.0])

    def test_http_json_retries_transient_urlerror_then_succeeds(self):
        provider = self.mod.LegendasNetProvider()
        calls = self._install_urlopen(
            [
                urllib.error.URLError("dns failure"),
                (200, b'{"access_token": "unit-token"}', {}),
            ]
        )

        response = provider._http_json(
            "POST", "https://legendas.net/api/v1/login", json_body={"email": "u", "password": "p"}
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, b'{"access_token": "unit-token"}')
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(self.slept), 1)

    def test_search_sends_get_query_string_without_json_body_or_content_type(self):
        provider = self.mod.LegendasNetProvider()
        captured = []

        def fake_urlopen(request, timeout=None):
            del timeout
            captured.append(request)
            if request.full_url.endswith("/login"):
                return _FakeUrlopenResponse(200, _fixture("legendasnet_login.json"), {})
            return _FakeUrlopenResponse(200, _fixture("legendasnet_search_dune.json"), {})

        self.mod._OPENER.open = fake_urlopen
        results = provider.search(
            _json_fixture("legendasnet_video_dune_2021.json"),
            [{"alpha3": "por-BR"}],
            {"username": "user", "password": "pass"},
        )

        self.assertEqual(len(results), 2)
        self.assertEqual(len(captured), 2)
        search_req = captured[1]
        self.assertEqual(search_req.get_method(), "GET")
        self.assertIsNone(search_req.data)
        self.assertNotIn("Content-type", search_req.headers)
        self.assertNotIn("Content-Type", search_req.headers)
        parts = urllib.parse.urlsplit(search_req.full_url)
        self.assertEqual(parts.path, "/api/v1/search/movie")
        self.assertEqual(
            urllib.parse.parse_qs(parts.query),
            {"page": ["1"], "per_page": ["25"], "tmdb_id": ["438631"]},
        )

    def test_download_and_redirect_reject_off_origin_and_oversized_response(self):
        provider = self.mod.LegendasNetProvider()
        for bad in ("https://evil.example/sub.zip", "http://legendas.net/sub.zip", "file:///etc/passwd"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    provider.download({"download_link": bad}, {"alpha3": "por-BR"}, {"username": "u", "password": "p"})
        handler = self.mod._LegendasNetRedirectHandler()
        req = self.mod.urllib.request.Request(
            "https://legendas.net/download/1", headers={"Authorization": "Bearer secret"}
        )
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        self._install_urlopen([(200, b"a" * (self.mod.MAX_RESPONSE_BYTES + 1), {})])
        with self.assertRaisesRegex(ValueError, "size limit"):
            provider._http_get("https://legendas.net/download/movie/101")

    def test_archive_member_filtering_and_season_on_rar_and_malformed_items(self):
        rar_payload = self.mod._download_payload(
            b"Rar!\x1a\x07\x00data", "x.rar", {"season": 2, "episode": 4}
        )
        self.assertEqual(rar_payload["season"], 2)
        self.assertEqual(rar_payload["episode"], 4)
        self.assertEqual(
            self.mod._first_subtitle_file(
                [
                    "__MACOSX/Show.S01E02.srt",
                    "forced.srt",
                    "Show.S01E02(forced).srt",
                    "Show.S01E02.forced.srt",
                    "Show.S01E01-E10/Show.S01E01.srt",
                    "Show.S01E01-E10/Show.S01E02.srt",
                ],
                {"season": 1, "episode": 2},
            ),
            "Show.S01E01-E10/Show.S01E02.srt",
        )
        with self.assertRaises(ValueError):
            self.mod._first_subtitle_file(["README.txt", "forced.srt", "Show.forced.srt"])
        with self.assertRaises(ValueError):
            self.mod._first_subtitle_file(["Show.S01E01.srt"], {"season": 1, "episode": 2})

        matches = self.mod.derive_matches({"kind": "episode"}, {"release_name": "Show"}, "episode")
        self.assertNotIn("season", matches)
        self.assertNotIn("episode", matches)
        self.assertEqual(
            self.mod._episode_items({"tv_shows": ["bad", {"season": 1, "episode": 1}, {"id": None, "season": 1, "episode": 1}]}, {"season": 1, "episode": 1}),
            [],
        )
        self.assertEqual(
            self.mod._episode_items({"tv_shows": [{"id": 1, "season": None, "episode": None}]}, {"season": None, "episode": None}),
            [],
        )


if __name__ == "__main__":
    unittest.main()
