"""Unit tests for the Wyzie Subs REST API catalog provider."""

import base64
import hashlib
import importlib.util
import io
import json
import time
import unittest
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "wyzie"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

SECRET_KEY = "wyzie_test_secret_key_9999"
SRT_BYTES = b"1\n00:00:01,000 --> 00:00:02,500\nHello from Wyzie.\n"
ASS_BYTES = b"[Script Info]\nTitle: Wyzie\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hi\n"


def load_provider_module():
    spec = importlib.util.spec_from_file_location("wyzie_provider", PROVIDER_DIR / "provider.py")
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
        self.timeout = 20
        self.download_timeout = 30
        self.responses = list(responses or [])
        self.calls = []

    def get(self, url, *, timeout=None, max_bytes=None, accept=None):
        self.calls.append({"url": url, "timeout": timeout, "max_bytes": max_bytes, "accept": accept})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if len(item) == 3:
            status, content_type, body = item
            headers = {}
        else:
            status, content_type, headers, body = item
        return status, content_type, headers, _encode_body(body)


class WyzieProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_provider_module()
        cls.martian_fixture = (FIXTURE_DIR / "wyzie_search_martian.json").read_bytes()
        cls.season_fixture = (FIXTURE_DIR / "wyzie_search_season_breaking_bad.json").read_bytes()
        cls.sources_fixture = (FIXTURE_DIR / "wyzie_sources.json").read_bytes()
        cls.status_fixture = (FIXTURE_DIR / "wyzie_status.json").read_bytes()

    def make_provider(self, responses=None):
        return self.module.WyzieProvider(http_client=FakeHttpClient(responses))

    def test_resolve_media_identifiers_movies_episodes_and_anime_ids(self):
        resolve = self.module.resolve_media_identifiers

        # Movies: IMDb, TMDB, AniList, MAL, AniDB, Kitsu
        self.assertEqual(
            resolve({"kind": "movie", "imdb_id": "tt3659388", "tmdb_id": 286217}),
            {"id": "tt3659388", "_id_type": "imdb_id"},
        )
        self.assertEqual(
            resolve({"kind": "movie", "tmdb_id": 286217}),
            {"id": "286217", "_id_type": "tmdb_id"},
        )
        self.assertEqual(
            resolve({"kind": "movie", "anilist_id": 199}),
            {"anilist": "199", "_id_type": "anilist"},
        )
        self.assertEqual(
            resolve({"kind": "movie", "mal_id": 199}),
            {"mal": "199", "_id_type": "mal"},
        )
        self.assertEqual(
            resolve({"kind": "movie", "anidb_id": 112}),
            {"anidb": "112", "_id_type": "anidb"},
        )
        self.assertEqual(
            resolve({"kind": "movie", "kitsu_id": 176}),
            {"kitsu": "176", "_id_type": "kitsu"},
        )

        # Episodes: series_imdb_id, series_tmdb_id, season=0 specials, anime IDs
        self.assertEqual(
            resolve({"kind": "episode", "series_imdb_id": "tt0903747", "season": 0, "episode": 1}),
            {"id": "tt0903747", "season": "0", "episode": "1", "_id_type": "series_imdb_id"},
        )
        self.assertEqual(
            resolve({"kind": "episode", "series_tmdb_id": 1396, "season": 1, "episode": 2}),
            {"id": "1396", "season": "1", "episode": "2", "_id_type": "series_tmdb_id"},
        )
        self.assertEqual(
            resolve({"kind": "episode", "anilist_id": 21, "episode": 5}),
            {"anilist": "21", "episode": "5", "_id_type": "anilist"},
        )
        self.assertEqual(
            resolve({"kind": "episode", "series_anidb_id": 69, "series_anidb_episode_no": 12}),
            {"anidb": "69", "episode": "12", "_id_type": "anidb"},
        )
        self.assertEqual(
            resolve({"kind": "episode", "mal_id": 21, "season": 1, "episode": 5}),
            {"mal": "21", "season": "1", "episode": "5", "_id_type": "mal"},
        )
        self.assertEqual(
            resolve({"kind": "episode", "kitsu_id": 12, "episode": 3}),
            {"kitsu": "12", "episode": "3", "_id_type": "kitsu"},
        )
        # Missing season for IMDb episode -> None
        self.assertIsNone(resolve({"kind": "episode", "series_imdb_id": "tt0903747", "episode": 1}))
        self.assertIsNone(resolve({"kind": "series", "series_imdb_id": "tt0903747"}))

    def test_language_mapping_covers_pt_br_zho_tw_and_60_plus_languages(self):
        self.assertGreaterEqual(len(self.module._LANGUAGE_TO_WYZIE), 70)

        # Brazilian Portuguese must map to pt-BR and return alpha3=por, country_alpha2=BR
        code_br, lang_br = self.module._normalize_requested_language(
            {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False}
        )
        self.assertEqual(code_br, "pt-BR")
        self.assertEqual(lang_br, {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False})

        code_br2, lang_br2 = self.module._normalize_requested_language({"alpha3": "por-BR"})
        self.assertEqual(code_br2, "pt-BR")
        self.assertEqual(lang_br2["country_alpha2"], "BR")

        # pt-BR returned from Wyzie matches por-BR, NEVER plain por
        self.assertEqual(
            self.module.map_wyzie_language("pt-BR", [lang_br]),
            {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False},
        )
        self.assertIsNone(
            self.module.map_wyzie_language("pt-BR", [{"alpha3": "por", "alpha2": "pt", "hi": False, "forced": False}])
        )
        # Legacy code "pb" also maps to por-BR
        self.assertEqual(self.module.map_wyzie_language("pb", [lang_br])["country_alpha2"], "BR")

        # por-PT and spa-ES match pt-PT/pt and es-ES/es respectively, never pt-BR or es-419
        code_pt, lang_pt = self.module._normalize_requested_language({"alpha3": "por", "country_alpha2": "PT"})
        self.assertEqual(code_pt, "pt-PT")
        self.assertEqual(self.module.map_wyzie_language("pt-PT", [lang_pt])["country_alpha2"], "PT")
        self.assertEqual(self.module.map_wyzie_language("pt", [lang_pt])["country_alpha2"], "PT")
        self.assertIsNone(self.module.map_wyzie_language("pt-BR", [lang_pt]))
        self.assertEqual(
            self.module.map_wyzie_language("pt-PT", [{"alpha3": "por", "alpha2": "pt", "hi": False, "forced": False}]),
            {"alpha3": "por", "alpha2": "pt", "hi": False, "forced": False},
        )

        code_es, lang_es = self.module._normalize_requested_language({"alpha3": "spa", "country_alpha2": "ES"})
        self.assertEqual(code_es, "es-ES")
        self.assertEqual(self.module.map_wyzie_language("es-ES", [lang_es])["country_alpha2"], "ES")
        self.assertEqual(self.module.map_wyzie_language("es", [lang_es])["country_alpha2"], "ES")
        self.assertIsNone(self.module.map_wyzie_language("es-419", [lang_es]))

        plain_spa = {"alpha3": "spa", "alpha2": "es", "hi": False, "forced": False}
        self.assertIsNone(self.module.map_wyzie_language("es-419", [plain_spa]))
        self.assertIsNone(self.module.map_wyzie_language("es-MX", [plain_spa]))
        self.assertEqual(self.module.map_wyzie_language("es-ES", [plain_spa]), plain_spa)

        code_mx, lang_mx = self.module._normalize_requested_language({"alpha3": "spa", "country_alpha2": "MX"})
        self.assertEqual(code_mx, "es-419")
        self.assertEqual(self.module.map_wyzie_language("es-419", [lang_mx])["country_alpha2"], "MX")
        self.assertEqual(self.module.map_wyzie_language("es-MX", [lang_mx])["country_alpha2"], "MX")

        # Traditional Chinese
        code_tw, lang_tw = self.module._normalize_requested_language({"alpha3": "zho", "country_alpha2": "TW"})
        self.assertEqual(code_tw, "zh-TW")
        self.assertEqual(self.module.map_wyzie_language("zh-TW", [lang_tw])["country_alpha2"], "TW")
        self.assertIsNone(
            self.module.map_wyzie_language("zh-TW", [{"alpha3": "zho", "alpha2": "zh", "hi": False, "forced": False}])
        )

        # Forced-only request returns None
        self.assertIsNone(self.module._normalize_requested_language({"alpha3": "eng", "forced": True}))

    def test_search_movie_fixture_never_leaks_api_key_and_handles_hi_and_variants(self):
        provider = self.make_provider([(200, "application/json", self.martian_fixture)])
        video = {
            "kind": "movie",
            "name": "/movies/The.Martian.2015.1080p.WEB-DL.x264-NTb.mkv",
            "title": "The Martian",
            "year": 2015,
            "imdb_id": "tt3659388",
            "resolution": "1080p",
            "source": "WEB-DL",
            "video_codec": "H.264",
            "release_group": "NTb",
            "hashes": {"opensubtitlescom": "8e245d9679d31e12"},
        }
        config = {"api_key": SECRET_KEY, "sources": "charlie,papa,zulu", "exclude_machine": True}
        languages = [
            {"alpha3": "eng", "hi": False, "forced": False},
            {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False},
            {"alpha3": "zho", "country_alpha2": "TW", "hi": False, "forced": False},
        ]

        results = provider.search(video, languages, config)
        self.assertEqual(len(results), 3)

        # Verify query params
        parsed = urllib.parse.urlsplit(provider.http_client.calls[0]["url"])
        params = dict(urllib.parse.parse_qsl(parsed.query))
        self.assertEqual(params["id"], "tt3659388")
        self.assertEqual(params["key"], SECRET_KEY)
        self.assertEqual(params["source"], "charlie,papa,zulu")
        self.assertEqual(params["machine"], "exclude")
        self.assertEqual(params["hash"], "8e245d9679d31e12")
        self.assertEqual(params["video"], "The.Martian.2015.1080p.WEB-DL.x264-NTb.mkv")
        self.assertNotIn("hi", params)
        self.assertEqual(set(params["language"].split(",")), {"en", "pt-BR", "zh-TW"})

        # Secret must NEVER leak anywhere in returned candidates
        serialized = json.dumps(results, sort_keys=True)
        self.assertNotIn(SECRET_KEY, serialized)

        # Row 0 is the hash-matched English non-HI row (HI row was filtered out!)
        top = results[0]
        self.assertEqual(top["id"], "wyzie-charlie-1955024019")
        self.assertTrue(top["hash_verifiable"])
        self.assertEqual(top["score"], 100)
        self.assertTrue(top["hearing_impaired_verifiable"])
        self.assertFalse(top["hearing_impaired"])
        self.assertTrue({"hash", "imdb_id", "title", "year", "resolution", "source", "video_codec", "release_group"} <= set(top["matches"]))

        # Brazilian Portuguese and Traditional Chinese rows are properly shaped
        by_id = {item["id"]: item for item in results}
        self.assertEqual(
            by_id["wyzie-papa-1955024021"]["language"],
            {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False, "forced": False},
        )
        self.assertEqual(
            by_id["wyzie-zulu-1955024022"]["language"],
            {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW", "hi": False, "forced": False},
        )
        self.assertEqual(by_id["wyzie-zulu-1955024022"]["provider_payload"]["format"], "ass")
        self.assertFalse(by_id["wyzie-papa-1955024021"]["hash_verifiable"])

    def test_search_hi_only_passes_hi_param_and_excludes_non_hi_rows(self):
        provider = self.make_provider([(200, "application/json", self.martian_fixture)])
        results = provider.search(
            {"kind": "movie", "imdb_id": "tt3659388", "title": "The Martian"},
            [{"alpha3": "eng", "hi": True, "forced": False}],
            {"api_key": SECRET_KEY},
        )
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(provider.http_client.calls[0]["url"]).query))
        self.assertEqual(params["hi"], "true")
        self.assertEqual([r["id"] for r in results], ["wyzie-charlie-1955024020"])
        self.assertTrue(results[0]["language"]["hi"])
        self.assertFalse(results[0]["language"]["forced"])
        self.assertTrue(results[0]["hearing_impaired"])
        self.assertTrue(results[0]["hearing_impaired_verifiable"])

    def test_search_skips_forced_and_wrong_episode_rows(self):
        provider = self.make_provider()
        self.assertEqual(
            provider.search(
                {"kind": "movie", "imdb_id": "tt3659388"},
                [{"alpha3": "eng", "forced": True}],
                {"api_key": SECRET_KEY},
            ),
            [],
        )
        self.assertEqual(provider.http_client.calls, [])

        # Rows tagged wrong_season / wrong_episode are dropped
        wrong_rows = [
            {
                "id": "99",
                "url": "https://sub.wyzie.io/c/abc/id/99?tok=t",
                "format": "srt",
                "language": "en",
                "isHearingImpaired": False,
                "source": "charlie",
                "match": {"score": 3, "reasons": ["wrong_episode"]},
            }
        ]
        p2 = self.make_provider([(200, "application/json", wrong_rows)])
        self.assertEqual(
            p2.search(
                {"kind": "episode", "series_imdb_id": "tt0903747", "season": 1, "episode": 1},
                [{"alpha3": "eng"}],
                {"api_key": SECRET_KEY},
            ),
            [],
        )

    def test_search_error_classification_and_secret_redaction(self):
        video = {"kind": "movie", "imdb_id": "tt3659388"}
        langs = [{"alpha3": "eng"}]

        # Missing api_key -> AuthenticationError
        with self.assertRaises(self.module.AuthenticationError):
            self.make_provider().search(video, langs, {})

        cases = [
            (401, {"code": 401, "message": f"Invalid key {SECRET_KEY}"}, self.module.AuthenticationError),
            (403, {"code": 403, "message": "Invalid API key"}, self.module.AuthenticationError),
            (403, {"code": 403, "message": "Provider not available on free plan"}, self.module.ConfigurationError),
            (402, {"code": 402, "message": "Pro key request balance exhausted"}, self.module.DownloadLimitExceeded),
            (429, {"code": 429, "message": "Daily request limit reached"}, self.module.DownloadLimitExceeded),
            (400, {"code": 400, "message": "Invalid source"}, ValueError),
            (503, {"code": 503, "message": "Source temporarily offline"}, self.module.ServiceUnavailable),
        ]
        for status, body, exc_type in cases:
            with self.subTest(status=status, exc=exc_type.__name__):
                p = self.make_provider([(status, "application/json", body)])
                with self.assertRaises(exc_type) as ctx:
                    p.search(video, langs, {"api_key": SECRET_KEY})
                self.assertNotIn(SECRET_KEY, str(ctx.exception))

        # 404 returns empty list cleanly
        p404 = self.make_provider([(404, "application/json", {"code": 404, "message": "No subtitles found"})])
        self.assertEqual(p404.search(video, langs, {"api_key": SECRET_KEY}), [])

    def test_season_pack_query_and_parser_alignment(self):
        params = self.module.build_season_search_params(
            {"kind": "episode", "series_imdb_id": "tt0903747", "season": 1},
            "en",
            {"api_key": SECRET_KEY, "sources": "charlie"},
            episodes="1-2",
            as_zip=True,
        )
        self.assertEqual(
            params,
            {
                "id": "tt0903747",
                "season": "1",
                "source": "charlie",
                "key": SECRET_KEY,
                "language": "en",
                "episodes": "1-2",
                "zip": "1",
            },
        )

        parsed = self.module.parse_season_pack_response(self.season_fixture)
        self.assertEqual(parsed["id"], "tt0903747")
        self.assertEqual(parsed["season"], 1)
        self.assertEqual(parsed["found"], 2)
        self.assertEqual(sorted(parsed["by_episode"].keys()), [1, 2])
        self.assertEqual(parsed["by_episode"][1]["id"], "7001")

    def test_live_captured_sources_and_status_fixtures_parse_cleanly(self):
        provider = self.make_provider(
            [
                (200, "application/json", self.sources_fixture),
                (200, "application/json", self.status_fixture),
            ]
        )
        sources = provider.fetch_sources()
        self.assertIn("charlie", sources["sources"])
        self.assertIn("free", sources)
        self.assertIn("paid", sources)

        status = provider.fetch_status()
        self.assertIn("charlie", status)
        self.assertEqual(status["charlie"]["status"], "operational")

    def test_download_direct_archive_and_error_handling(self):
        dl_url = "https://sub.wyzie.io/c/198e0c4d/id/1955024019?format=srt&tok=REDACTED"
        p = self.make_provider([(200, "text/plain; charset=utf-8", SRT_BYTES)])
        res = p.download({"provider": "wyzie", "schema": 1, "download_url": dl_url, "format": "srt"}, {}, {"api_key": SECRET_KEY})
        self.assertFalse(res["empty"])
        self.assertIsNone(res["encoding"])
        self.assertEqual(res["format"], "srt")
        self.assertEqual(res["content_type"], "application/x-subrip")
        self.assertEqual(base64.b64decode(res["content_b64"].encode("ascii")), SRT_BYTES)
        self.assertEqual(res["content_sha256"], hashlib.sha256(SRT_BYTES).hexdigest())

        # ASS preserves format and content_type
        p_ass = self.make_provider([(200, "text/plain", ASS_BYTES)])
        res_ass = p_ass.download({"provider": "wyzie", "schema": 1, "download_url": dl_url, "format": "ass"}, {}, {})
        self.assertEqual(res_ass["format"], "ass")
        self.assertEqual(res_ass["content_type"], "text/x-ssa")
        self.assertIsNone(res_ass["encoding"])

        # Archive passthrough (ZIP / RAR / 7z)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Breaking.Bad.S01E01.srt", SRT_BYTES)
        for archive in (buf.getvalue(), b"Rar!\x1a\x07\x00rarbody", b"7z\xbc\xaf\x27\x1c7zbody"):
            p_arc = self.make_provider([(200, "application/zip", archive)])
            res_arc = p_arc.download({"provider": "wyzie", "schema": 1, "download_url": dl_url, "episode": 1}, {}, {})
            self.assertEqual(base64.b64decode(res_arc["archive_b64"]), archive)
            self.assertEqual(res_arc["episode"], 1)
            self.assertNotIn("content_b64", res_arc)

        # 404 returns empty payload
        p404 = self.make_provider([(404, "application/json", {"code": 404, "message": "Not found"})])
        self.assertTrue(p404.download({"provider": "wyzie", "schema": 1, "download_url": dl_url}, {}, {})["empty"])

        # Empty / HTML / JSON 200 raise ServiceUnavailable
        for bad in (b"", b"<html><body>error</body></html>", b'{"error": "expired"}'):
            p_bad = self.make_provider([(200, "text/html", bad)])
            with self.assertRaises(self.module.ServiceUnavailable):
                p_bad.download({"provider": "wyzie", "schema": 1, "download_url": dl_url}, {}, {})

    def test_url_allowlist_and_redirect_guard_hardening(self):
        client = self.module.WyzieHttpClient()
        for bad_url in (
            "file:///etc/passwd",
            "http://sub.wyzie.io/search?id=tt3659388",
            "https://evil.example/sub.srt",
            "https://sub.wyzie.io.evil.example/sub.srt",
            "https://sub.wyzie.io:8443/c/1/id/2",
            "https://user:pass@sub.wyzie.io/c/1/id/2",
            "https://.wyzie.io/c/1/id/2",
            "https://a..wyzie.io/c/1/id/2",
            "https://sub.wyzie.io./c/1/id/2",
            "https://evil.example\\.wyzie.io/c/1/id/2",
            "https://sub_bad.wyzie.io/c/1/id/2",
            "https://sub.wyzie.io/c/1\r\n/id/2",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    client.get(bad_url)

        guard = self.module._WyzieRedirectGuard()
        req = urllib.request.Request(
            "https://sub.wyzie.io/c/1/id/2",
            headers={"Authorization": "Bearer secret"},
        )
        redirected = guard.redirect_request(
            req, None, 302, "Found", {}, "https://cdn.wyzie.io/files/2.srt"
        )
        self.assertIsNotNone(redirected)
        self.assertIsNone(redirected.get_header("Authorization"))

        fake_fp = mock.Mock()
        with self.assertRaises(ValueError):
            guard.redirect_request(req, fake_fp, 302, "Found", {}, "https://evil.example/steal")
        fake_fp.close.assert_called_once()

        # Verify _strip_key_from_url strips any accidental key query param
        stripped = self.module._strip_key_from_url(
            f"https://sub.wyzie.io/c/1/id/2?tok=abc&key={SECRET_KEY}&lang=en"
        )
        self.assertNotIn(SECRET_KEY, stripped)
        self.assertIn("tok=abc", stripped)

    def test_redaction_and_regex_linear_on_adversarial_inputs(self):
        adversarial = "?key=" + ("a" * 40000) + "&other=1"
        start = time.perf_counter()
        redacted = self.module._redact_secret(adversarial, api_key="secret")
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.05)
        self.assertEqual(redacted, "?key=<redacted>&other=1")

    def test_manifest_contract_and_secret_fields(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_id"], "wyzie")
        self.assertEqual(manifest["secret_fields"], ["api_key"])
        self.assertEqual(manifest["config_schema"]["required"], ["api_key"])
        self.assertTrue(manifest["config_schema"]["properties"]["api_key"]["secret"])
        self.assertGreaterEqual(len(manifest["languages"]), 60)
        self.assertIn("por-BR", manifest["languages"])
        self.assertEqual(manifest["dependencies"]["requirements"], [])
        actual_sha = hashlib.sha256((PROVIDER_DIR / "provider.py").read_bytes()).hexdigest()
        self.assertEqual(manifest["files"]["provider.py"], actual_sha)

    def test_ai_and_machine_flags_emitted_at_top_level(self):
        rows = [
            {
                "id": "ai-1",
                "url": "https://sub.wyzie.io/file/ai-1.srt",
                "language": "en",
                "format": "srt",
                "release": "Film.2024",
                "source": "subdl",
                "ai": True,
                "machine": False,
            },
            {
                "id": "mt-2",
                "url": "https://sub.wyzie.io/file/mt-2.srt",
                "language": "en",
                "format": "srt",
                "release": "Film.2024",
                "source": "subdl",
                "ai": False,
                "machine": True,
            },
        ]
        provider = self.module.WyzieProvider()
        provider.http_client.get = lambda *a, **k: (200, "application/json", {}, json.dumps(rows).encode("utf-8"))
        results = provider.search(
            {"kind": "movie", "title": "Film", "year": 2024, "imdb_id": "tt1234567"},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"api_key": "test-key"},
        )
        by_id = {r["provider_payload"]["subtitle_id"]: r for r in results}
        self.assertIs(by_id["ai-1"]["ai_translated"], True)
        self.assertIs(by_id["ai-1"]["machine_translated"], False)
        self.assertIs(by_id["mt-2"]["ai_translated"], False)
        self.assertIs(by_id["mt-2"]["machine_translated"], True)


if __name__ == "__main__":
    unittest.main()
