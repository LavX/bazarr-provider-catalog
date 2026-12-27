import base64
from email.message import Message
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "altyazidb"
FIXTURE_DIR = ROOT / "tests" / "fixtures"
SEARCH_URL = "https://altyazidb.com/api/v1/search"
DOWNLOAD_URL = "https://altyazidb.com/api/v1/download"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "altyazidb_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buffer.getvalue()


def _http_error(url, code, body=b"", headers=None):
    hdrs = Message()
    for key, value in (headers or {}).items():
        hdrs[key] = value
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs, io.BytesIO(body))


class _FakeResponse:
    def __init__(self, body, status=200):
        self._body = body
        self._status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def getcode(self):
        return self._status

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]


def _movie_dune():
    return {
        "kind": "movie",
        "title": "Dune",
        "year": 2021,
        "imdb_id": "tt1160419",
        "source": "WEBRip",
        "resolution": "1080p",
        "video_codec": "H.264",
        "audio_codec": "AC3",
        "release_group": "SHITBOX",
    }


def _episode_got():
    return {
        "kind": "episode",
        "series": "Game of Thrones",
        "year": 2011,
        "season": 3,
        "episode": 10,
        "series_imdb_id": "tt0944947",
        "source": "WEB-DL",
        "resolution": "720p",
        "video_codec": "H.264",
        "release_group": "NTb",
    }


class AltyaziDBManifestAndConfigTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_manifest_matches_contract(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_id"], "altyazidb")
        self.assertEqual(manifest["version"], "0.1.2")
        self.assertEqual(manifest["entry_class"], "AltyaziDBProvider")
        self.assertEqual(manifest["languages"], ["eng", "tur"])
        self.assertEqual(manifest["supported_media"], ["movie", "episode"])
        self.assertEqual(manifest["secret_fields"], ["api_key"])
        self.assertEqual(manifest["config_schema"]["required"], ["api_key"])
        self.assertEqual(manifest["dependencies"]["requirements"], [])

    def test_search_requires_api_key(self):
        provider = self.mod.AltyaziDBProvider()
        for bad_config in ({}, {"api_key": ""}, {"api_key": "   "}, None):
            with self.subTest(config=bad_config):
                with self.assertRaises(self.mod.ConfigurationError):
                    provider.search(_movie_dune(), [{"alpha3": "tur"}], bad_config)

    def test_download_requires_api_key(self):
        provider = self.mod.AltyaziDBProvider()
        with self.assertRaises(self.mod.ConfigurationError):
            provider.download(
                {"provider": "altyazidb", "subtitle_id": "1"},
                {"alpha3": "tur"},
                {},
            )

    def test_sends_api_key_and_provider_hub_user_agent(self):
        provider = self.mod.AltyaziDBProvider()
        captured = []

        def fake_open(request, timeout=None):
            captured.append((request, timeout))
            return _FakeResponse(b'{"success": true, "data": [], "pagination": {"total_pages": 1}}')

        with mock.patch.object(self.mod._OPENER, "open", side_effect=fake_open):
            results = provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "secret-key"})

        self.assertEqual(results, [])
        self.assertEqual(len(captured), 1)
        req, timeout = captured[0]
        self.assertEqual(timeout, self.mod.HTTP_TIMEOUT_SECONDS)
        self.assertEqual(req.get_header("X-api-key"), "secret-key")
        self.assertEqual(req.get_header("User-agent"), "BazarrProviderHub/1.0")
        parsed = urllib.parse.urlsplit(req.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["imdb_id"], ["tt1160419"])
        self.assertEqual(qs["lang"], ["tr"])

    def test_redirect_handler_allows_same_site_and_blocks_foreign_or_http(self):
        handler = self.mod._SameSiteRedirectHandler()
        orig = urllib.request.Request(
            "https://altyazidb.com/api/v1/download?sub_id=1",
            headers={"X-API-Key": "secret-key"},
        )
        blocked_foreign = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "https://evil.example/steal"
        )
        blocked_http = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "http://altyazidb.com/plain"
        )
        blocked_creds = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "https://user:pass@altyazidb.com/sub"
        )
        blocked_malformed = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "https://[bad]/sub"
        )
        allowed_sub = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "https://www.altyazidb.com/files/1.srt"
        )
        allowed_rel = handler.redirect_request(
            orig, io.BytesIO(), 302, "Found", Message(), "/api/v1/stream?sub_id=1"
        )
        self.assertIsNone(blocked_foreign)
        self.assertIsNone(blocked_http)
        self.assertIsNone(blocked_creds)
        self.assertIsNone(blocked_malformed)
        self.assertFalse(self.mod._is_allowed_altyazidb_url("https://[bad]/sub"))
        self.assertIsNotNone(allowed_sub)
        self.assertEqual(allowed_sub.full_url, "https://www.altyazidb.com/files/1.srt")
        self.assertIsNotNone(allowed_rel)
        self.assertEqual(allowed_rel.full_url, "https://altyazidb.com/api/v1/stream?sub_id=1")


class AltyaziDBSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.movie_fixture = (FIXTURE_DIR / "altyazidb_search_movie_dune.json").read_bytes()
        self.episode_fixture = (FIXTURE_DIR / "altyazidb_search_episode_got.json").read_bytes()

    def _provider_with_responses(self, handler):
        provider = self.mod.AltyaziDBProvider()
        provider._http_get = handler
        return provider

    def test_movie_search_by_imdb_id_with_fixture(self):
        seen_urls = []

        def fake_get(url, api_key, **_kwargs):
            seen_urls.append((url, api_key))
            return self.movie_fixture

        provider = self._provider_with_responses(fake_get)
        results = provider.search(
            _movie_dune(),
            [{"alpha3": "tur", "hi": False, "forced": False}],
            {"api_key": "secret-key"},
        )

        self.assertEqual(len(seen_urls), 1)
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0][0]).query)
        self.assertEqual(qs["imdb_id"], ["tt1160419"])
        self.assertEqual(qs["lang"], ["tr"])

        # Forced item 1003 is dropped; plain 1001 and HI 1002 are returned with exact flags.
        self.assertEqual([item["id"] for item in results], ["1001", "1002"])
        first, second = results
        self.assertEqual(first["provider"], "altyazidb")
        self.assertEqual(
            first["language"], {"alpha3": "tur", "alpha2": "tr", "hi": False, "forced": False}
        )
        self.assertFalse(first["hearing_impaired"])
        self.assertTrue(first["hearing_impaired_verifiable"])
        self.assertEqual(first["uploader"], "sacrer")
        self.assertEqual(first["display"]["fps"], 23.976)
        self.assertEqual(first["page_link"], "https://altyazidb.com/index.php?do=subtitle&id=1001")
        self.assertIn("Dune.2021.2160p.WEB-DL.DDP5.1.H.265-NTb.srt", first["release_info"])
        self.assertIn("imdb_id", first["matches"])
        self.assertIn("title", first["matches"])
        self.assertIn("year", first["matches"])
        self.assertIn("release_group", first["matches"])
        self.assertNotIn("tmdb_id", first["matches"])
        self.assertNotIn("secret-key", json.dumps(first))

        # Second item falls back to uploader when translator is empty and flags HI.
        self.assertTrue(second["hearing_impaired"])
        self.assertEqual(
            second["language"], {"alpha3": "tur", "alpha2": "tr", "hi": True, "forced": False}
        )
        self.assertEqual(second["uploader"], "altyazici")

    def test_movie_search_by_tmdb_id_when_imdb_missing(self):
        seen_urls = []

        def fake_get(url, **_kwargs):
            seen_urls.append(url)
            return self.movie_fixture

        provider = self._provider_with_responses(fake_get)
        video = {"kind": "movie", "title": "Dune", "year": 2021, "tmdb_id": 438631}
        results = provider.search(video, [{"alpha3": "tur"}], {"api_key": "k"})

        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
        self.assertEqual(qs["tmdb_id"], ["438631"])
        self.assertNotIn("imdb_id", qs)
        self.assertIn("tmdb_id", results[0]["matches"])
        self.assertNotIn("imdb_id", results[0]["matches"])
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_movie_title_year_fallback_does_not_claim_id_matches(self):
        seen_urls = []

        def fake_get(url, **_kwargs):
            seen_urls.append(url)
            return self.movie_fixture

        provider = self._provider_with_responses(fake_get)
        video = {"kind": "movie", "title": "Ender's Game", "year": 2013}
        results = provider.search(video, [{"alpha3": "tur"}], {"api_key": "k"})

        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
        self.assertEqual(qs["title"], ["Ender's Game"])
        self.assertEqual(qs["year"], ["2013"])
        self.assertEqual(qs["type"], ["movie"])
        self.assertNotIn("imdb_id", qs)
        self.assertIn("title", results[0]["matches"])
        self.assertNotIn("imdb_id", results[0]["matches"])
        self.assertNotIn("tmdb_id", results[0]["matches"])
        self.assertNotIn("year", results[0]["matches"])

    def test_language_filtering_variants_and_unsupported_languages(self):
        calls = []

        def fake_get(url, **_kwargs):
            calls.append(url)
            return self.movie_fixture

        provider = self._provider_with_responses(fake_get)

        # Unsupported language makes zero requests.
        self.assertEqual(provider.search(_movie_dune(), [{"alpha3": "fra"}], {"api_key": "k"}), [])
        self.assertEqual(calls, [])

        # Explicit HI request returns only HI item.
        hi_results = provider.search(
            _movie_dune(), [{"alpha3": "tur", "hi": True, "forced": False}], {"api_key": "k"}
        )
        self.assertEqual([item["id"] for item in hi_results], ["1002"])
        self.assertTrue(hi_results[0]["language"]["hi"])

        # Forced request returns only forced item.
        forced_results = provider.search(
            _movie_dune(), [{"alpha3": "tur", "hi": False, "forced": True}], {"api_key": "k"}
        )
        self.assertEqual([item["id"] for item in forced_results], ["1003"])
        self.assertTrue(forced_results[0]["language"]["forced"])

        # Item claiming another language ("en") when only "tur" was requested is dropped.
        wrong_lang_payload = json.dumps(
            {
                "success": True,
                "data": [
                    {"id": "3", "language": "en", "releases": ["Dune.2021"]},
                    {"id": "4", "language": "de", "releases": ["Dune.2021"]},
                ],
                "pagination": {"total_pages": 1},
            }
        ).encode("utf-8")
        provider_wrong = self._provider_with_responses(lambda *_a, **_k: wrong_lang_payload)
        self.assertEqual(
            provider_wrong.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"}), []
        )

    def test_episode_search_single_partial_full_pack_and_out_of_scope(self):
        seen_urls = []

        def fake_get(url, **_kwargs):
            seen_urls.append(url)
            return self.episode_fixture

        provider = self._provider_with_responses(fake_get)
        results = provider.search(_episode_got(), [{"alpha3": "tur"}], {"api_key": "k"})

        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
        self.assertEqual(qs["imdb_id"], ["tt0944947"])
        self.assertEqual(qs["season"], ["3"])
        self.assertEqual(qs["episode"], ["10"])

        # Items 2020 (pack 1-4), 2021 (ep 9), 2022 (season 4) are dropped.
        self.assertEqual([item["id"] for item in results], ["2010", "2011", "2012"])
        by_id = {item["id"]: item for item in results}

        self.assertFalse(by_id["2010"]["provider_payload"]["is_pack"])
        self.assertTrue(by_id["2011"]["provider_payload"]["is_pack"])
        self.assertTrue(by_id["2012"]["provider_payload"]["is_pack"])

        for subtitle in results:
            self.assertIn("series", subtitle["matches"])
            self.assertIn("series_imdb_id", subtitle["matches"])
            self.assertIn("season", subtitle["matches"])
            self.assertIn("episode", subtitle["matches"])
            self.assertEqual(subtitle["provider_payload"]["season"], 3)
            self.assertEqual(subtitle["provider_payload"]["episode"], 10)

    def test_episode_search_range_string_without_bounds_and_series_title_fallback(self):
        seen_urls = []
        payload = json.dumps(
            {
                "success": True,
                "data": {
                    "subtitles": [
                        {"id": "301", "language": "en", "season": 0, "episode": "0", "releases": ["Show.S00E00"]},
                        {"id": "302", "language": "en", "season": 0, "episode": "0-2", "releases": ["Show.S00E00-E02"]},
                        {"id": "303", "language": "en", "season": 0, "episode": "bad-range", "releases": ["Bad"]},
                    ]
                },
                "pagination": {"total_pages": 1},
            }
        ).encode("utf-8")

        def fake_get(url, **_kwargs):
            seen_urls.append(url)
            return payload

        provider = self._provider_with_responses(fake_get)
        video = {"kind": "episode", "series": "Mini Show", "year": 2020, "season": 0, "episode": 0}
        results = provider.search(video, [{"alpha2": "en"}], {"api_key": "k"})

        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
        self.assertEqual(qs["title"], ["Mini Show"])
        self.assertEqual(qs["type"], ["series"])
        self.assertEqual(qs["season"], ["0"])
        self.assertEqual(qs["episode"], ["0"])
        self.assertEqual([item["id"] for item in results], ["301", "302"])
        self.assertIn("series", results[0]["matches"])
        self.assertNotIn("series_imdb_id", results[0]["matches"])

    def test_pagination_caps_at_max_pages_and_deduplicates(self):
        pages = []

        def fake_get(url, **_kwargs):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            page = int(qs.get("page", ["1"])[0])
            pages.append(page)
            return json.dumps(
                {
                    "success": True,
                    "data": [
                        {"id": str(page), "language": "tr", "releases": [f"Dune.p{page}"]},
                        {"id": "1", "language": "tr", "releases": ["Dune.dup"]},
                    ],
                    "pagination": {"current_page": page, "total_pages": 10},
                }
            ).encode("utf-8")

        provider = self._provider_with_responses(fake_get)
        results = provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})

        self.assertEqual(pages, [1, 2, 3])
        self.assertEqual([item["id"] for item in results], ["1", "2", "3"])

    def test_foreign_download_url_falls_back_to_safe_default(self):
        payload = json.dumps(
            {
                "success": True,
                "data": [
                    {
                        "id": "99",
                        "language": "tr",
                        "releases": ["Dune.2021"],
                        "download_url": "https://evil.example/steal?sub_id=99",
                    },
                    {
                        "id": "100",
                        "language": "tr",
                        "releases": ["Dune.2021"],
                        "download_url": "/api/v1/stream?sub_id=100",
                    },
                    {
                        "id": "101",
                        "language": "tr",
                        "releases": ["Dune.2021"],
                        "download_url": "https://[bad]/sub",
                    },
                ],
                "pagination": {"total_pages": 1},
            }
        ).encode("utf-8")
        provider = self._provider_with_responses(lambda *_a, **_k: payload)
        results = provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})
        self.assertEqual(
            results[0]["provider_payload"]["download_url"],
            "https://altyazidb.com/api/v1/download?sub_id=99",
        )
        self.assertEqual(
            results[1]["provider_payload"]["download_url"],
            "https://altyazidb.com/api/v1/stream?sub_id=100",
        )
        self.assertEqual(
            results[2]["provider_payload"]["download_url"],
            "https://altyazidb.com/api/v1/download?sub_id=101",
        )

    def test_search_error_mapping_and_partial_language_resilience(self):
        provider = self.mod.AltyaziDBProvider()

        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(SEARCH_URL, 401, b'{"success": false}'),
        ):
            with self.assertRaises(self.mod.AuthenticationError):
                provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "bad"})

        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(SEARCH_URL, 403, b'{"success": false}'),
        ):
            with self.assertRaises(self.mod.APIThrottled):
                provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})

        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(
                SEARCH_URL, 429, b'{"success": false}', headers={"Retry-After": "45"}
            ),
        ):
            with self.assertRaises(self.mod.APIThrottled) as ctx:
                provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})
            self.assertEqual(ctx.exception.retry_after, 45.0)

        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(SEARCH_URL, 503, b"down"),
        ):
            with self.assertRaises(self.mod.ServiceUnavailable):
                provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})

        # 404 is not a provider failure.
        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(SEARCH_URL, 404, b'{"success": false}'),
        ):
            self.assertEqual(provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"}), [])

        # All-request transport failure surfaces as ServiceUnavailable.
        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            with self.assertRaises(self.mod.ServiceUnavailable):
                provider.search(_movie_dune(), [{"alpha3": "tur"}], {"api_key": "k"})

        # Partial multi-language failure keeps results gathered for the healthy language.
        def mixed_open(request, **_kwargs):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
            if qs["lang"] == ["en"]:
                raise urllib.error.URLError("transient")
            return _FakeResponse(self.movie_fixture)

        with mock.patch.object(self.mod._OPENER, "open", side_effect=mixed_open):
            results = provider.search(
                _movie_dune(), [{"alpha3": "eng"}, {"alpha3": "tur"}], {"api_key": "k"}
            )
        self.assertEqual([item["id"] for item in results], ["1001", "1002"])


class AltyaziDBDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_plain_srt_normalizes_line_endings_and_omits_encoding(self):
        provider = self.mod.AltyaziDBProvider()
        raw_srt = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nMerhaba d\xfcnya\r\n"
        provider._http_get = lambda *_a, **_k: raw_srt

        result = provider.download(
            {
                "provider": "altyazidb",
                "subtitle_id": "30",
                "download_url": f"{DOWNLOAD_URL}?sub_id=30",
                "releases": ["Dune.2021.srt"],
            },
            {"alpha3": "tur", "forced": False},
            {"api_key": "secret-key"},
        )

        self.assertFalse(result["empty"])
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_type"], "application/x-subrip")
        self.assertNotIn("encoding", result)
        decoded = base64.b64decode(result["content_b64"].encode("ascii"), validate=True)
        self.assertEqual(decoded, b"1\n00:00:01,000 --> 00:00:02,000\nMerhaba d\xfcnya\n")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_download_utf16_preserves_nul_bytes_and_detects_ass(self):
        provider = self.mod.AltyaziDBProvider()
        ass_text = "[Script Info]\r\nTitle: Test\r\n[V4+ Styles]\r\n"
        raw_utf16 = ass_text.encode("utf-16")
        provider._http_get = lambda *_a, **_k: raw_utf16

        result = provider.download(
            {"provider": "altyazidb", "subtitle_id": "31"},
            {"alpha3": "tur"},
            {"api_key": "k"},
        )
        self.assertEqual(result["format"], "ass")
        decoded = base64.b64decode(result["content_b64"].encode("ascii"), validate=True)
        self.assertEqual(decoded, raw_utf16)

    def test_download_pack_zip_pins_target_episode_and_validates_with_sdk(self):
        from sdk import cli as sdk_cli

        provider = self.mod.AltyaziDBProvider()
        archive = _zip_bytes(
            {
                "__MACOSX/._Game.of.Thrones.S03E10.srt": b"junk",
                "Game.of.Thrones.S03E09.srt": b"wrong episode",
                "Game.of.Thrones.S03E10.srt": b"1\n00:00:01,000 --> 00:00:02,000\nright\n",
                "Game.of.Thrones.S03E10.forced.srt": b"forced episode",
            }
        )
        provider._http_get = lambda *_a, **_k: archive

        payload = {
            "provider": "altyazidb",
            "subtitle_id": "40",
            "download_url": f"{DOWNLOAD_URL}?sub_id=40",
            "kind": "episode",
            "season": 3,
            "episode": 10,
            "is_pack": True,
        }
        normal = provider.download(payload, {"alpha3": "tur", "forced": False}, {"api_key": "k"})
        self.assertEqual(normal["member"], "Game.of.Thrones.S03E10.srt")
        self.assertEqual(normal["archive_sha256"], hashlib.sha256(archive).hexdigest())
        sdk_cli._validate_archive_download("altyazidb", normal)

        forced = provider.download(payload, {"alpha3": "tur", "forced": True}, {"api_key": "k"})
        self.assertEqual(forced["member"], "Game.of.Thrones.S03E10.forced.srt")
        sdk_cli._validate_archive_download("altyazidb", forced)

    def test_download_rejects_forced_only_zip_when_forced_is_false(self):
        provider = self.mod.AltyaziDBProvider()
        forced_only = _zip_bytes({"Dune.2021.forced.srt": b"1\n00:00:01,000 --> 00:00:02,000\nSign\n"})
        provider._http_get = lambda *_a, **_k: forced_only

        payload = {"provider": "altyazidb", "subtitle_id": "43", "kind": "movie"}
        self.assertEqual(
            provider.download(payload, {"alpha3": "tur", "forced": False}, {"api_key": "k"}),
            {"empty": True},
        )
        self.assertIsNone(
            self.mod._select_zip_member(["Dune.2021.forced.srt"], payload, forced=False)
        )

        ep_forced_only = _zip_bytes(
            {
                "Game.of.Thrones.S03E09.srt": b"ep 9",
                "Game.of.Thrones.S03E10.forced.srt": b"ep 10 forced",
            }
        )
        provider._http_get = lambda *_a, **_k: ep_forced_only
        ep_payload = {
            "provider": "altyazidb",
            "subtitle_id": "44",
            "kind": "episode",
            "season": 3,
            "episode": 10,
            "is_pack": True,
        }
        self.assertEqual(
            provider.download(ep_payload, {"alpha3": "tur", "forced": False}, {"api_key": "k"}),
            {"empty": True},
        )

    def test_download_pack_zip_missing_episode_defers_to_host(self):
        provider = self.mod.AltyaziDBProvider()
        archive = _zip_bytes(
            {
                "Game.of.Thrones.S03E09.srt": b"ep 9",
                "Game.of.Thrones.S03E11.srt": b"ep 11",
            }
        )
        provider._http_get = lambda *_a, **_k: archive

        result = provider.download(
            {
                "provider": "altyazidb",
                "subtitle_id": "41",
                "kind": "episode",
                "season": 3,
                "episode": 10,
                "is_pack": True,
            },
            {"alpha3": "tur"},
            {"api_key": "k"},
        )
        self.assertNotIn("member", result)
        self.assertEqual(result["season"], 3)
        self.assertEqual(result["episode"], 10)
        self.assertIn("archive_b64", result)

    def test_download_rar_hands_archive_to_host(self):
        provider = self.mod.AltyaziDBProvider()
        rar_body = b"Rar!\x1a\x07\x01\x00" + b"\x00" * 32
        provider._http_get = lambda *_a, **_k: rar_body

        result = provider.download(
            {
                "provider": "altyazidb",
                "subtitle_id": "42",
                "kind": "episode",
                "season": 3,
                "episode": 10,
                "is_pack": True,
            },
            {"alpha3": "tur"},
            {"api_key": "k"},
        )
        self.assertEqual(base64.b64decode(result["archive_b64"]), rar_body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(rar_body).hexdigest())
        self.assertEqual(result["season"], 3)
        self.assertEqual(result["episode"], 10)
        self.assertNotIn("member", result)

    def test_download_corrupt_zip_empty_html_and_404_return_empty_dict(self):
        provider = self.mod.AltyaziDBProvider()
        payload = {"provider": "altyazidb", "subtitle_id": "50", "download_url": f"{DOWNLOAD_URL}?sub_id=50"}

        # Corrupt ZIP
        provider._http_get = lambda *_a, **_k: b"PK\x03\x04corrupt-zip-data"
        self.assertEqual(provider.download(payload, {"alpha3": "tur"}, {"api_key": "k"}), {"empty": True})

        # ZIP with no subtitle members
        provider._http_get = lambda *_a, **_k: _zip_bytes({"readme.txt": b"hi"})
        self.assertEqual(provider.download(payload, {"alpha3": "tur"}, {"api_key": "k"}), {"empty": True})

        # Empty body
        provider._http_get = lambda *_a, **_k: b"   "
        self.assertEqual(provider.download(payload, {"alpha3": "tur"}, {"api_key": "k"}), {"empty": True})

        # HTML error page
        provider._http_get = lambda *_a, **_k: b"<!DOCTYPE html><html><body>Error</body></html>"
        self.assertEqual(provider.download(payload, {"alpha3": "tur"}, {"api_key": "k"}), {"empty": True})

        # HTTP 404 rejected subtitle
        provider_live = self.mod.AltyaziDBProvider()
        with mock.patch.object(
            self.mod._OPENER,
            "open",
            side_effect=_http_error(f"{DOWNLOAD_URL}?sub_id=50", 404, b'{"success": false}'),
        ):
            self.assertEqual(
                provider_live.download(payload, {"alpha3": "tur"}, {"api_key": "k"}),
                {"empty": True},
            )

    def test_download_rejects_foreign_provider_or_unsafe_url(self):
        provider = self.mod.AltyaziDBProvider()
        with self.assertRaises(ValueError):
            provider.download(
                {"provider": "other", "subtitle_id": "1"}, {"alpha3": "tur"}, {"api_key": "k"}
            )
        with self.assertRaises(ValueError):
            provider.download(
                {"provider": "altyazidb", "download_url": "https://evil.example/sub.srt"},
                {"alpha3": "tur"},
                {"api_key": "k"},
            )
        with self.assertRaises(ValueError):
            provider.download(
                {"provider": "altyazidb", "download_url": "http://altyazidb.com/api/v1/download?sub_id=1"},
                {"alpha3": "tur"},
                {"api_key": "k"},
            )
        with self.assertRaises(ValueError):
            provider.download(
                {"provider": "altyazidb", "download_url": "https://[bad]/sub"},
                {"alpha3": "tur"},
                {"api_key": "k"},
            )

    def test_regex_helpers_stay_linear_on_adversarial_inputs(self):
        bad_member = "s" + ("0" * 40000) + "e" + ("x" * 40000)
        start = time.perf_counter()
        self.assertFalse(self.mod._member_has_episode(bad_member, 3, 10))
        self.assertLess(time.perf_counter() - start, 0.05)


if __name__ == "__main__":
    unittest.main()
