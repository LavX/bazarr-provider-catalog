import base64
import hashlib
import http.server
import importlib.util
import io
import json
import socket
import threading
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subhd"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "subhd_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_EPISODE = (FIXTURE_DIR / "subhd_search_chernobyl_s01e01.html").read_bytes()
DETAIL_EPISODE = (FIXTURE_DIR / "subhd_detail_chernobyl_s01e01.html").read_bytes()
SEARCH_MOVIE = (FIXTURE_DIR / "subhd_search_project_hail_mary.html").read_bytes()
DETAIL_MOVIE = (FIXTURE_DIR / "subhd_detail_project_hail_mary.html").read_bytes()
DOWN_PAGE_EPISODE = (FIXTURE_DIR / "subhd_down_chernobyl.html").read_bytes()
API_DOWN = (FIXTURE_DIR / "subhd_api_down_chernobyl.json").read_bytes()
API_PREPARE = b'{"success":true,"url":"/down/uhC1c2"}'
SRT_BODY = (FIXTURE_DIR / "subhd_download_chernobyl.srt").read_bytes()


class BuildQueriesTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_episode_uses_episode_tag_then_series(self):
        queries = self.mod.build_queries(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1}
        )
        self.assertEqual(queries, ["Chernobyl S01E01", "Chernobyl"])

    def test_movie_uses_title_year_then_title(self):
        queries = self.mod.build_queries(
            {"kind": "movie", "title": "Project Hail Mary", "year": 2026}
        )
        self.assertEqual(queries, ["Project Hail Mary 2026", "Project Hail Mary"])

    def test_alternative_titles_and_series_are_appended_and_degrade_when_absent(self):
        movie_queries = self.mod.build_queries(
            {
                "kind": "movie",
                "title": "Project Hail Mary",
                "year": 2026,
                "alternative_titles": ["Project Hail Mary", "挽救计划", "", None],
            }
        )
        self.assertEqual(
            movie_queries,
            ["Project Hail Mary 2026", "Project Hail Mary", "挽救计划 2026", "挽救计划"],
        )

        episode_queries = self.mod.build_queries(
            {
                "kind": "episode",
                "series": "Special Ops: Lioness",
                "season": 3,
                "episode": 7,
                "alternative_series": ["Lioness", "母狮"],
            }
        )
        self.assertEqual(
            episode_queries,
            [
                "Special Ops: Lioness S03E07",
                "Special Ops: Lioness",
                "Lioness S03E07",
                "Lioness",
                "母狮 S03E07",
                "母狮",
            ],
        )

        # Older hosts omit alternative_titles / alternative_series or send None.
        self.assertEqual(
            self.mod.build_queries(
                {"kind": "movie", "title": "Project Hail Mary", "year": 2026, "alternative_titles": None}
            ),
            ["Project Hail Mary 2026", "Project Hail Mary"],
        )
        self.assertEqual(
            self.mod.build_queries(
                {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1, "alternative_series": []}
            ),
            ["Chernobyl S01E01", "Chernobyl"],
        )


class ParseSearchResultsTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_bilingual_chinese_labels_are_chinese_first(self):
        block = (
            '<span class="p-1 fw-bold">双语</span>'
            '<span class="p-1 fw-bold">简体</span>'
            '<span class="p-1 fw-bold">繁体</span>'
            '<span class="p-1 fw-bold">英语</span>'
        ).encode("utf-8")

        self.assertEqual(self.mod._languages_from_block(block), ["zho"])

    def test_episode_search_extracts_subtitle_rows(self):
        rows = self.mod.parse_search_results(SEARCH_EPISODE)
        first = rows[0]
        self.assertEqual(first["subtitle_id"], "uhC1c2")
        self.assertEqual(first["media_id"], "27098632")
        self.assertIn("Chernobyl s01e01", first["release_info"])
        self.assertEqual(first["languages"], ["zho"])
        self.assertEqual(first["download_count"], 82)
        self.assertEqual(first["detail_url"], "https://subhd.tv/a/uhC1c2")

    def test_movie_search_extracts_multilingual_rows(self):
        rows = self.mod.parse_search_results(SEARCH_MOVIE)
        multilingual = next(item for item in rows if item["subtitle_id"] == "eVki86")
        self.assertEqual(multilingual["media_id"], "35010610")
        self.assertIn("eng", multilingual["languages"])
        self.assertIn("fra", multilingual["languages"])
        self.assertIn("spa", multilingual["languages"])

    def test_russian_label_maps_to_russian(self):
        block = '<span class="p-1 fw-bold">俄语</span>'.encode("utf-8")

        self.assertEqual(self.mod._languages_from_block(block), ["rus"])

    def test_parse_search_results_skips_sup_only_cards_and_keeps_mixed_formats(self):
        html_body = """
        <div class="bg-white shadow-sm rounded-3 mb-4">
          <a href="/d/100">Media</a>
          <a href="/a/supOnly1">Show Title</a>
          <a href="/a/supOnly1">Show.S01E01.BluRay.PGS</a>
          <span class="p-1 fw-bold">简体</span>
          <span class="p-1 text-secondary">SUP</span>
        </div>
        <div class="bg-white shadow-sm rounded-3 mb-4">
          <a href="/d/100">Media</a>
          <a href="/a/supExt2">Show Title</a>
          <a href="/a/supExt2">Show.S01E01.chs.sup</a>
          <span class="p-1 fw-bold">简体</span>
        </div>
        <div class="bg-white shadow-sm rounded-3 mb-4">
          <a href="/d/100">Media</a>
          <a href="/a/mixed3">Show Title</a>
          <a href="/a/mixed3">Show.S01E01.BluRay.chs</a>
          <span class="p-1 fw-bold">简体</span>
          <span class="p-1 text-secondary">SUP</span>
          <span class="p-1 text-secondary">ASS</span>
        </div>
        """.encode("utf-8")

        rows = self.mod.parse_search_results(html_body)

        self.assertEqual([row["subtitle_id"] for row in rows], ["mixed3"])
        self.assertEqual(rows[0]["format"], "ass")


class ParseDetailTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_episode_detail_extracts_download_metadata(self):
        detail = self.mod.parse_detail_page(DETAIL_EPISODE, "https://subhd.tv/a/uhC1c2")
        self.assertEqual(detail["subtitle_id"], "uhC1c2")
        self.assertEqual(detail["media_title"], "Chernobyl")
        self.assertIn("Chernobyl s01e01", detail["release_info"])
        self.assertEqual(detail["format"], "srt")
        self.assertEqual(detail["languages"], ["zho"])

    def test_movie_detail_extracts_preview_file_and_metadata(self):
        # Pre-redesign markup: <a class="btn btn-danger down" sid=... href="/down/...">.
        detail = self.mod.parse_detail_page(DETAIL_MOVIE, "https://subhd.tv/a/PuCsoN")
        self.assertEqual(detail["subtitle_id"], "PuCsoN")
        self.assertEqual(detail["media_title"], "Project Hail Mary")
        self.assertEqual(detail["format"], "srt")
        self.assertEqual(detail["download_count"], 2343)
        self.assertEqual(detail["languages"], ["zho"])
        self.assertIn("1776336311088.srt", detail["files"])


class DownloadResponseTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_api_response_exposes_final_url(self):
        url = self.mod.parse_download_response(API_DOWN)
        self.assertEqual(url, "https://dl.subhd.tv/2026/03/1772600046334.srt")

    def test_download_api_response_rejects_refusal_with_site_message(self):
        body = '{"success":true,"pass":false,"msg":"下载频率过高，请不要再试","url":null}'.encode("utf-8")
        with self.assertRaisesRegex(ValueError, "refused: 下载频率过高"):
            self.mod.parse_download_response(body)

    def test_download_api_response_rejects_expired_temp_page(self):
        body = '{"success":false,"msg":"时间过长本临时页面已经失效","pass":false,"url":null}'.encode("utf-8")
        with self.assertRaisesRegex(ValueError, "临时页面已经失效"):
            self.mod.parse_download_response(body)

    def test_prepare_download_response_exposes_temp_page(self):
        url = self.mod.parse_prepare_download_response(API_PREPARE)
        self.assertEqual(url, "https://subhd.tv/down/uhC1c2")

    def test_prepare_download_response_rejects_failure(self):
        body = '{"success":false,"msg":"准备下载失败"}'.encode("utf-8")
        with self.assertRaisesRegex(ValueError, "prepare-download failed: 准备下载失败"):
            self.mod.parse_prepare_download_response(body)

    def test_temp_page_sid_comes_from_download_button(self):
        sid = self.mod.parse_temp_page_sid(DOWN_PAGE_EPISODE, "https://subhd.tv/down/other")
        self.assertEqual(sid, "uhC1c2")

    def test_prepare_url_requires_the_exact_https_origin_and_sid_path(self):
        for url in [
            "https://foreign.invalid/down/abc", "//foreign.invalid/down/abc",
            "http://subhd.tv/down/abc", "https://subhd.tv:443/down/abc",
            "https://user@subhd.tv/down/abc", "https://subhd.tv.evil/down/abc",
            "/other/down/abc", "/down/", "/down/abc/extra", "/down/..",
            "/down/%2e%2e", "/down/abc?x=1", "/down/abc#fragment",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.mod.parse_prepare_download_response(json.dumps({"success": True, "url": url}).encode())

    def test_file_url_requires_http_or_https(self):
        for url in ["file:///tmp/subtitle.srt", "ftp://example.com/a.srt", "data:text/plain,subtitle", "//example.com/a.srt", "https:///missing-host"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.mod.parse_download_response(json.dumps({"success": True, "url": url}).encode())
        for scheme in ["http", "https"]:
            url = scheme + "://dl.subhd.tv/file.srt"
            self.assertEqual(self.mod.parse_download_response(json.dumps({"success": True, "url": url}).encode()), url)

    def test_api_parsers_reject_malformed_json_and_missing_urls(self):
        for parser in [self.mod.parse_prepare_download_response, self.mod.parse_download_response]:
            for body in [b"not json", b"[]", b"null", b"1", b'{"success":true}', b'{"success":true,"url":null}', b'{"success":true,"url":42}', b'{"success":true,"url":""}']:
                with self.subTest(parser=parser.__name__, body=body), self.assertRaises(ValueError):
                    parser(body)

    def test_temp_page_sid_falls_back_to_url(self):
        sid = self.mod.parse_temp_page_sid(b"<html></html>", "https://subhd.tv/down/Xy12ab?x=1")
        self.assertEqual(sid, "Xy12ab")


class SubHDProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_returns_requested_language_result(self):
        responses = {
            "https://subhd.tv/search/Chernobyl%20S01E01": SEARCH_EPISODE,
            "https://subhd.tv/a/uhC1c2": DETAIL_EPISODE,
        }
        provider = self.mod.SubHDProvider()
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            called.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            [{"alpha3": "zho", "alpha2": "zh"}],
            {"request_delay_ms": 0},
        )

        self.assertGreater(len(results), 0)
        self.assertEqual(called[:2], list(responses))
        first = results[0]
        self.assertEqual(first["provider"], "subhd")
        self.assertEqual(first["language"]["alpha3"], "zho")
        self.assertIn("episode", first["matches"])
        self.assertEqual(first["provider_payload"]["subtitle_id"], "uhC1c2")
        self.assertEqual(first["provider_payload"]["detail_url"], "https://subhd.tv/a/uhC1c2")
        self.assertNotIn("download_url", first["provider_payload"])

    def test_search_rechecks_detail_languages_before_returning_english(self):
        responses = {
            "https://subhd.tv/search/Chernobyl%20S01E01": SEARCH_EPISODE.replace(
                (
                    '<span class="p-1 fw-bold">双语</span>\n'
                    '            <span class="p-1 fw-bold">英语</span>'
                    '<span class="p-1 fw-bold">简体</span>'
                ).encode("utf-8"),
                '<span class="p-1 fw-bold">英语</span>'.encode("utf-8"),
                1,
            ),
            "https://subhd.tv/search/Chernobyl": SEARCH_EPISODE,
            "https://subhd.tv/a/uhC1c2": DETAIL_EPISODE,
        }
        provider = self.mod.SubHDProvider()

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {"kind": "episode", "series": "Chernobyl", "season": 1, "episode": 1},
            [{"alpha3": "eng", "alpha2": "en"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(results, [])

    def test_search_uses_configured_mirror_base_url_and_alternative_series_fallback(self):
        mirror = "https://subhdtw.com"
        responses = {
            f"{mirror}/search/Missing%20Title%20S01E01": b"<html></html>",
            f"{mirror}/search/Missing%20Title": b"<html></html>",
            f"{mirror}/search/Chernobyl%20S01E01": SEARCH_EPISODE,
            f"{mirror}/a/uhC1c2": DETAIL_EPISODE,
        }
        provider = self.mod.SubHDProvider()
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            called.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Missing Title",
                "alternative_series": ["Chernobyl"],
                "season": 1,
                "episode": 1,
            },
            [{"alpha3": "zho", "alpha2": "zh", "country_alpha2": "CN"}],
            {"base_url": f"{mirror}/", "request_delay_ms": 0},
        )

        self.assertEqual(called[:4], list(responses))
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0]["page_link"], f"{mirror}/a/uhC1c2")
        self.assertEqual(results[0]["provider_payload"]["detail_url"], f"{mirror}/a/uhC1c2")
        self.assertEqual(results[0]["language"]["country_alpha2"], "CN")
        self.assertIn("series", results[0]["matches"])

    def test_invalid_base_url_raises_value_error(self):
        provider = self.mod.SubHDProvider()
        for bad_url in ("ftp://subhdtw.com", "https://user@subhdtw.com", "https://subhdtw.com/subpath", "not-a-url"):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                provider.search(
                    {"kind": "movie", "title": "Dune"},
                    [{"alpha3": "zho"}],
                    {"base_url": bad_url},
                )


PAYLOAD = {
    "provider": "subhd",
    "schema": 1,
    "subtitle_id": "uhC1c2",
    "detail_url": "https://subhd.tv/a/uhC1c2",
    "season": 1,
    "episode": 1,
}
FILE_URL = "https://dl.subhd.tv/2026/03/1772600046334.srt"


class SubHDProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _stub_provider(self, file_body=SRT_BODY, down_body=API_DOWN, prepare_body=API_PREPARE, temp_body=DOWN_PAGE_EPISODE):
        provider = self.mod.SubHDProvider()
        called = []

        def get_stub(url, timeout=15, referer=None):
            del timeout
            called.append(("GET", url, referer))
            if url == "https://subhd.tv/a/uhC1c2":
                return DETAIL_EPISODE
            if url == "https://subhd.tv/down/uhC1c2":
                return temp_body
            if url == FILE_URL:
                return file_body
            raise AssertionError(f"unexpected GET: {url}")

        def post_stub(url, payload, timeout=15, referer=None):
            del timeout
            called.append(("POST", url, referer, payload))
            if url == "https://subhd.tv/api/sub/prepare-download":
                return prepare_body
            if url == "https://subhd.tv/api/sub/down":
                return down_body
            raise AssertionError(f"unexpected POST: {url}")

        provider._http_get = get_stub
        provider._http_post_json = post_stub
        return provider, called

    def test_download_prepares_temp_page_posts_api_and_fetches_file(self):
        provider, called = self._stub_provider()

        result = provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, {})

        self.assertEqual(called, [
            ("GET", "https://subhd.tv/a/uhC1c2", None),
            ("POST", "https://subhd.tv/api/sub/prepare-download", "https://subhd.tv/a/uhC1c2",
             {"sid": "uhC1c2"}),
            ("GET", "https://subhd.tv/down/uhC1c2", "https://subhd.tv/a/uhC1c2"),
            ("POST", "https://subhd.tv/api/sub/down", "https://subhd.tv/down/uhC1c2",
             {"sid": "uhC1c2"}),
            ("GET", FILE_URL, "https://subhd.tv/down/uhC1c2"),
        ])
        self.assertEqual(result["format"], "srt")
        self.assertFalse(result["empty"])
        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)
        self.assertEqual(result["content_sha256"], hashlib.sha256(SRT_BODY).hexdigest())
        self.assertNotIn("encoding", result)

    def test_download_accepts_payload_with_legacy_download_url(self):
        provider, called = self._stub_provider()
        payload = dict(PAYLOAD, download_url="https://subhd.tv/down/uhC1c2")

        result = provider.download(payload, {"alpha3": "zho", "alpha2": "zh"}, {})

        self.assertEqual(called, [
            ("GET", "https://subhd.tv/a/uhC1c2", None),
            ("POST", "https://subhd.tv/api/sub/prepare-download", "https://subhd.tv/a/uhC1c2", {"sid": "uhC1c2"}),
            ("GET", "https://subhd.tv/down/uhC1c2", "https://subhd.tv/a/uhC1c2"),
            ("POST", "https://subhd.tv/api/sub/down", "https://subhd.tv/down/uhC1c2", {"sid": "uhC1c2"}),
            ("GET", FILE_URL, "https://subhd.tv/down/uhC1c2"),
        ])
        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)

    def test_prepare_failure_stops_before_temp_page_and_download_api(self):
        for body in [b'{"success":false}', b'{"success":true,"url":"https://foreign.invalid/down/abc"}']:
            provider, called = self._stub_provider(prepare_body=body)
            with self.subTest(body=body), self.assertRaises(ValueError):
                provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {})
            self.assertEqual(called, [
                ("GET", "https://subhd.tv/a/uhC1c2", None),
                ("POST", "https://subhd.tv/api/sub/prepare-download", "https://subhd.tv/a/uhC1c2", {"sid": "uhC1c2"}),
            ])

    def test_download_uses_the_sid_from_the_temporary_page(self):
        provider, called = self._stub_provider(temp_body=DOWN_PAGE_EPISODE.replace(b'uhC1c2', b'NewSid'))
        result = provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {})
        self.assertEqual(called[3], ("POST", "https://subhd.tv/api/sub/down", "https://subhd.tv/down/uhC1c2", {"sid": "NewSid"}))
        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)

    def test_download_returns_archive_bytes_for_zip_final_file(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("Chernobyl.S01E01.long.name.srt", b"1\n00:00 --> 00:01\nhi\n")
            archive.writestr("Chernobyl.S01E01.srt", SRT_BODY)
            archive.writestr("readme.txt", b"ignore")
        zip_body = archive_bytes.getvalue()
        provider, _ = self._stub_provider(file_body=zip_body)

        result = provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, {})

        self.assertEqual(base64.b64decode(result["archive_b64"]), zip_body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_body).hexdigest())
        # Member selection (shortest .srt) is preserved; extraction is left to the host.
        self.assertEqual(result["member"], "Chernobyl.S01E01.srt")
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_refusal_is_not_retried(self):
        refusal = '{"success":true,"pass":false,"msg":"下载频率过高，请不要再试","url":null}'.encode("utf-8")
        provider, called = self._stub_provider(down_body=refusal)

        with self.assertRaisesRegex(ValueError, "下载频率过高"):
            provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, {})

        posts = [item[1] for item in called if item[0] == "POST"]
        self.assertEqual(posts, [
            "https://subhd.tv/api/sub/prepare-download",
            "https://subhd.tv/api/sub/down",
        ])

    def test_download_requires_subtitle_id_and_detail_url(self):
        provider, _ = self._stub_provider()
        with self.assertRaisesRegex(ValueError, "requires subtitle_id and detail_url"):
            provider.download({"subtitle_id": "uhC1c2"}, {"alpha3": "zho"}, {})

    def test_download_rejects_empty_final_file(self):
        provider, _ = self._stub_provider(file_body=b"")
        with self.assertRaisesRegex(ValueError, "empty subtitle"):
            provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, {})

    def test_download_rejects_html_error_body(self):
        provider, _ = self._stub_provider(file_body=b"<!DOCTYPE html><html><body>error</body></html>")
        with self.assertRaisesRegex(ValueError, "HTML"):
            provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, {})

    def test_archive_member_selection_prefers_shortest_srt(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("Chernobyl.S01E01.ass", b"styles")
            archive.writestr("Chernobyl.S01E01.long.srt", b"data")
            archive.writestr("Chernobyl.S01E01.srt", b"data")

        self.assertEqual(
            self.mod._select_archive_member(archive_body.getvalue()),
            "Chernobyl.S01E01.srt",
        )

    def test_archive_member_selection_rejects_archive_without_subtitles(self):
        archive_body = io.BytesIO()
        with zipfile.ZipFile(archive_body, "w") as archive:
            archive.writestr("readme.txt", b"no subtitles here")

        with self.assertRaisesRegex(ValueError, "no subtitle files"):
            self.mod._select_archive_member(archive_body.getvalue())

    def test_download_uses_mirror_base_url_with_two_step_handshake(self):
        mirror = "https://subhdtw.com"
        provider = self.mod.SubHDProvider()
        called = []

        def get_stub(url, timeout=15, referer=None):
            del timeout
            called.append(("GET", url, referer))
            if url == f"{mirror}/a/uhC1c2":
                return DETAIL_EPISODE
            if url == f"{mirror}/down/uhC1c2":
                return DOWN_PAGE_EPISODE
            if url == FILE_URL:
                return SRT_BODY
            raise AssertionError(f"unexpected GET: {url}")

        def post_stub(url, payload, timeout=15, referer=None):
            del timeout
            called.append(("POST", url, referer, payload))
            if url == f"{mirror}/api/sub/prepare-download":
                return API_PREPARE
            if url == f"{mirror}/api/sub/down":
                return API_DOWN
            raise AssertionError(f"unexpected POST: {url}")

        provider._http_get = get_stub
        provider._http_post_json = post_stub
        payload = dict(PAYLOAD, detail_url=f"{mirror}/a/uhC1c2")

        result = provider.download(payload, {"alpha3": "zho", "country_alpha2": "CN"}, {"base_url": mirror})

        self.assertEqual(
            called,
            [
                ("GET", f"{mirror}/a/uhC1c2", None),
                ("POST", f"{mirror}/api/sub/prepare-download", f"{mirror}/a/uhC1c2", {"sid": "uhC1c2"}),
                ("GET", f"{mirror}/down/uhC1c2", f"{mirror}/a/uhC1c2"),
                ("POST", f"{mirror}/api/sub/down", f"{mirror}/down/uhC1c2", {"sid": "uhC1c2"}),
                ("GET", FILE_URL, f"{mirror}/down/uhC1c2"),
            ],
        )
        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)

        with self.assertRaises(ValueError):
            self.mod.parse_prepare_download_response(
                b'{"success":true,"url":"https://subhd.tv/down/uhC1c2"}',
                base_url=mirror,
            )

    def test_download_rejects_direct_pgs_sup_payload(self):
        provider, _ = self._stub_provider(file_body=b"PG\x00\x01binary-pgs-stream")
        with self.assertRaisesRegex(ValueError, "SUP/PGS"):
            provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {})

    def test_archive_member_selection_picks_chinese_variant_and_episode(self):
        archive_buf = io.BytesIO()
        with zipfile.ZipFile(archive_buf, "w") as archive:
            archive.writestr("__MACOSX/._Special.Ops.Lioness.S03E07.简英.ass", b"junk")
            archive.writestr("Special.Ops.Lioness.S03E07.1080p.sup", b"PG")
            archive.writestr("Special.Ops.Lioness.S03E07.1080p.简英.ass", b"chs e07")
            archive.writestr("Special.Ops.Lioness.S03E07.1080p.繁英.ass", b"cht e07")
            archive.writestr("Special.Ops.Lioness.S03E08.1080p.简英.ass", b"chs e08")
        zip_body = archive_buf.getvalue()

        chs = self.mod._select_archive_member(
            zip_body,
            language={"alpha3": "zho", "country_alpha2": "CN"},
            episode=7,
            season=3,
        )
        cht = self.mod._select_archive_member(
            zip_body,
            language={"alpha3": "zho", "country_alpha2": "TW"},
            episode=7,
            season=3,
        )
        self.assertEqual(chs, "Special.Ops.Lioness.S03E07.1080p.简英.ass")
        self.assertEqual(cht, "Special.Ops.Lioness.S03E07.1080p.繁英.ass")

        # End-to-end download() passes requested language and episode into member selection.
        provider, _ = self._stub_provider(file_body=zip_body)
        payload = dict(PAYLOAD, season=3, episode=7)
        result = provider.download(payload, {"alpha3": "zho", "country_alpha2": "TW"}, {})
        self.assertEqual(result["member"], "Special.Ops.Lioness.S03E07.1080p.繁英.ass")

        # When every member explicitly belongs to another episode, reject the archive.
        with self.assertRaisesRegex(ValueError, "matching requested episode"):
            self.mod._select_archive_member(
                zip_body,
                language={"alpha3": "zho", "country_alpha2": "CN"},
                episode=9,
                season=3,
            )

    def test_archive_member_selection_rejects_explicit_season_mismatch_before_episode_bonus(self):
        archive_buf = io.BytesIO()
        with zipfile.ZipFile(archive_buf, "w") as archive:
            archive.writestr("Show.S01.E01.chs.ass", b"wrong season with language bonus")
            archive.writestr("Show.S02.E01.srt", b"right season plain")
        zip_body = archive_buf.getvalue()

        selected = self.mod._select_archive_member(
            zip_body,
            language={"alpha3": "zho"},
            episode=1,
            season=2,
        )
        self.assertEqual(selected, "Show.S02.E01.srt")

        dir_buf = io.BytesIO()
        with zipfile.ZipFile(dir_buf, "w") as archive:
            archive.writestr("Season 1/Show.E01.chs.ass", b"wrong season dir with language bonus")
            archive.writestr("Season 2/Show.E01.srt", b"right season dir")
        dir_selected = self.mod._select_archive_member(
            dir_buf.getvalue(),
            language={"alpha3": "zho"},
            episode=1,
            season=2,
        )
        self.assertEqual(dir_selected, "Season 2/Show.E01.srt")

        wrong_only_buf = io.BytesIO()
        with zipfile.ZipFile(wrong_only_buf, "w") as archive:
            archive.writestr("Show.S01.E01.chs.ass", b"wrong season only")
        with self.assertRaisesRegex(ValueError, "matching requested episode"):
            self.mod._select_archive_member(
                wrong_only_buf.getvalue(),
                language={"alpha3": "zho"},
                episode=1,
                season=2,
            )

    def test_archive_member_selection_matches_glued_sxe_names(self):
        glued_buf = io.BytesIO()
        with zipfile.ZipFile(glued_buf, "w") as archive:
            archive.writestr("GoodOmensS01E02.srt", b"wrong episode")
            archive.writestr("GoodOmensS01E01.srt", b"right episode")
        self.assertEqual(
            self.mod._select_archive_member(
                glued_buf.getvalue(),
                language={"alpha3": "zho"},
                episode=1,
                season=1,
            ),
            "GoodOmensS01E01.srt",
        )

        glued_season_buf = io.BytesIO()
        with zipfile.ZipFile(glued_season_buf, "w") as archive:
            archive.writestr("GoodOmensS01E01.chs.ass", b"wrong season with language bonus")
            archive.writestr("GoodOmensS02E01.srt", b"right season")
        self.assertEqual(
            self.mod._select_archive_member(
                glued_season_buf.getvalue(),
                language={"alpha3": "zho"},
                episode=1,
                season=2,
            ),
            "GoodOmensS02E01.srt",
        )

        # Lowercase 's' glued to a preceding letter (e.g. 'Chess01E02') must not match as S01E02,
        # while separated lowercase 'show.s01e01.srt' still matches.
        self.assertIsNone(self.mod._explicit_member_season("Chess01E02.srt"))
        self.assertEqual(self.mod._explicit_member_season("show.s01e01.srt"), 1)
        self.assertEqual(self.mod._explicit_member_season("GoodOmensS01E01.srt"), 1)
        self.assertEqual(self.mod._explicit_member_season("Show.S02.E01.srt"), 2)

        chess_buf = io.BytesIO()
        with zipfile.ZipFile(chess_buf, "w") as archive:
            archive.writestr("Chess01E02.srt", b"word ending in s")
            archive.writestr("Chess.S02E02.srt", b"explicit s02e02")
        self.assertEqual(
            self.mod._select_archive_member(
                chess_buf.getvalue(),
                language={"alpha3": "zho"},
                episode=2,
                season=2,
            ),
            "Chess.S02E02.srt",
        )

    def test_has_keyword_enforces_token_boundaries_for_ascii_tokens(self):
        self.assertFalse(self.mod._has_keyword("show.s03e07.escape.srt", ["sc"]))
        self.assertFalse(self.mod._has_keyword("scrubs.s01e01.srt", ["sc"]))
        self.assertTrue(self.mod._has_keyword("show.s03e07.sc.srt", ["sc"]))
        self.assertTrue(self.mod._has_keyword("show.s03e07.gbk.srt", ["gb", "gbk"]))
        self.assertTrue(self.mod._has_keyword("show.s03e07.zh-tw.srt", ["zh-tw"]))
        self.assertTrue(self.mod._has_keyword("show.s03e07.简英.ass", ["简英"]))


TURNSTILE_PAGE = (
    b'<button class="down" sid="uhC1c2"></button><script>\n'
    b'    const turnstileConfig = {"siteKey":"0x4AAA_b-c","required":true,"words":{"hint":"verify; first"}};\n'
    b'    const wechatConfig = {"required":false};\n</script>'
)


class SubHDTurnstileTests(unittest.TestCase):
    """Downloads from a page that asks for a Turnstile check, with a solver on a local port."""

    _stub_provider = SubHDProviderDownloadTests._stub_provider

    def setUp(self):
        self.mod = _load_provider_module()

    def solver(self, status=200, answer=None):
        requests = []
        body = json.dumps(answer or {"status": "ok", "solution": {"turnstile_token": "0.token"}}).encode()

        class Solver(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                requests.append((self.path, None))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Solver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return {"flaresolverr_url": f"http://127.0.0.1:{server.server_port}/v1"}, requests

    def test_the_token_of_the_solver_is_sent_with_the_download(self):
        config, solved = self.solver()
        provider, called = self._stub_provider(temp_body=TURNSTILE_PAGE)

        result = provider.download(dict(PAYLOAD), {"alpha3": "zho", "alpha2": "zh"}, config)

        self.assertEqual(solved, [("/v1", {
            "cmd": "turnstile.solve",
            "url": "https://subhd.tv/down/uhC1c2",
            "sitekey": "0x4AAA_b-c",
            "action": "download",
            "maxTimeout": 30000,
        })])
        self.assertEqual(called[3], (
            "POST", "https://subhd.tv/api/sub/down", "https://subhd.tv/down/uhC1c2",
            {"sid": "uhC1c2", "turnstileToken": "0.token", "timeZone": "UTC"},
        ))
        self.assertEqual(base64.b64decode(result["content_b64"]), SRT_BODY)

    def test_a_page_that_asks_for_no_check_never_calls_the_solver(self):
        for page in (
            DOWN_PAGE_EPISODE,
            TURNSTILE_PAGE.replace(b'"required":true', b'"required":false', 1),
            b"<script>const turnstileConfig = null;</script>",
            b"<script>const turnstileConfig = {broken;</script>",
        ):
            with self.subTest(page=page[-60:]):
                config, solved = self.solver()
                provider, called = self._stub_provider(temp_body=page)
                provider.download(dict(PAYLOAD), {"alpha3": "zho"}, config)
                self.assertEqual(solved, [])
                self.assertEqual(called[3][3], {"sid": "uhC1c2"})

    def test_without_a_solver_the_download_is_not_attempted(self):
        provider, called = self._stub_provider(temp_body=TURNSTILE_PAGE)
        with self.assertRaisesRegex(self.mod.ServiceUnavailable, "Turnstile challenge.*Cloudflare Bypass"):
            provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {})
        self.assertEqual(len(called), 3)

    def test_a_solver_that_fails_is_reported_with_its_reason(self):
        refusal = {"status": "error", "message": "Error: Request parameter 'cmd' = 'turnstile.solve' is invalid."}
        for status, answer, reason in (
            (500, refusal, "is invalid.*Cloudflare Bypass"),
            (200, refusal, "is invalid"),
            (200, {"status": "ok", "solution": {}}, "no token"),
            (200, ["ok"], "no token"),
            (302, None, "HTTP 302"),
        ):
            with self.subTest(status=status, answer=answer):
                config, solved = self.solver(status, answer)
                provider, called = self._stub_provider(temp_body=TURNSTILE_PAGE)
                with self.assertRaisesRegex(self.mod.ServiceUnavailable, reason):
                    provider.download(dict(PAYLOAD), {"alpha3": "zho"}, config)
                self.assertEqual((len(solved), len(called)), (1, 3))

    def test_a_solver_that_cannot_be_reached_is_reported(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{unused.getsockname()[1]}/v1"
            provider, _called = self._stub_provider(temp_body=TURNSTILE_PAGE)
            with self.assertRaisesRegex(self.mod.ServiceUnavailable, "Turnstile challenge"):
                provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {"flaresolverr_url": url})

    def test_the_solver_address_must_be_http(self):
        provider, _called = self._stub_provider(temp_body=TURNSTILE_PAGE)
        for url in ("file:///etc/passwd", "ftp://solver/v1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                provider.download(dict(PAYLOAD), {"alpha3": "zho"}, {"flaresolverr_url": url})

    def test_the_daily_limit_is_a_download_limit(self):
        body = '{"success":false,"dailyLimitReached":true,"turnstileRequired":true,"msg":"请明天再来"}'.encode()
        with self.assertRaisesRegex(self.mod.DownloadLimitExceeded, "请明天再来"):
            self.mod.parse_download_response(body)
        for code in (403, 429):
            with self.subTest(code=code):
                provider = self.mod.SubHDProvider()
                stream = io.BytesIO(body)
                error = urllib.error.HTTPError("https://subhd.tv/api/sub/down", code, "Refused", {}, stream)
                with mock.patch.object(provider._opener, "open", side_effect=error):
                    with self.assertRaises(self.mod.DownloadLimitExceeded):
                        provider._http_post_json("https://subhd.tv/api/sub/down", {"sid": "uhC1c2"})
                self.assertTrue(stream.closed)

    def test_the_manifest_lets_the_host_hand_over_its_solver(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["flaresolverr"], True)
        self.assertIn("flaresolverr_url", manifest["config_schema"]["properties"])


class SubHDCrossTitleMergeTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    @staticmethod
    def _card(sid, media_title, release_info, downloads=10):
        return (
            '<div class="bg-white shadow-sm rounded-3 mb-4">'
            '<a href="/d/999">Media</a>'
            f'<a href="/a/{sid}">{media_title}</a>'
            f'<a href="/a/{sid}">{release_info}</a>'
            '<span class="p-1 fw-bold">简体</span>'
            '<span class="p-1 text-secondary">SRT</span>'
            f'<svg class="bi bi-download"></svg><span class="align-text-top me-3">{downloads}</span>'
            "</div>"
        ).encode("utf-8")

    @staticmethod
    def _detail(sid, en_title, release_info, downloads=10):
        title_line = f"<b>Title</b>: {en_title}<br>" if en_title else ""
        return (
            f"<html><body>{title_line}"
            f'<div class="f16 fw-bold mb-2">{release_info}</div>'
            '<span class="p-1 fw-bold">简体</span>'
            '<span class="p-1 text-secondary">SRT</span>'
            f'<svg class="bi bi-download"></svg><span class="align-text-top me-3">{downloads}</span>'
            f'<button class="btn down subtitle-prepare-download" data-sid="{sid}">Download</button>'
            "</body></html>"
        ).encode("utf-8")

    def test_merges_primary_and_complementary_alternative_dedups_and_caps_at_two_titles(self):
        provider = self.mod.SubHDProvider()
        cn_url = "https://subhd.tv/search/%E6%97%A0%E9%97%B4%E9%81%93%202002"
        en_url = "https://subhd.tv/search/Infernal%20Affairs%202002"
        responses = {
            cn_url: (
                self._card("sub1", "无间道", "无间道.1080p", downloads=20)
                + self._card("sub2", "无间道", "无间道2002蓝光中字", downloads=30)
            ),
            en_url: (
                self._card("sub1", "Infernal Affairs", "Infernal.Affairs.2002.BluRay.1080p", downloads=20)
                + self._card("sub3", "Infernal Affairs", "Infernal.Affairs.2002.1080p.BluRay", downloads=50)
            ),
            "https://subhd.tv/a/sub1": self._detail("sub1", "", "", downloads=20),
            "https://subhd.tv/a/sub2": self._detail("sub2", "", "无间道2002蓝光中字", downloads=30),
            "https://subhd.tv/a/sub3": self._detail(
                "sub3", "Infernal Affairs", "Infernal.Affairs.2002.1080p.BluRay", downloads=50
            ),
        }
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            called.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "source": "BluRay",
                "alternative_titles": ["無間道", "Infernal Affairs", "Mou gaan dou"],
            },
            [{"alpha3": "zho", "alpha2": "zh"}],
            {"request_delay_ms": 0},
        )

        search_calls = [u for u in called if "/search/" in u]
        self.assertEqual(search_calls, [cn_url, en_url])
        # Overlapping subtitle detail page is fetched only once across merged queries.
        self.assertEqual(called.count("https://subhd.tv/a/sub1"), 1)
        by_sid = {item["provider_payload"]["subtitle_id"]: item for item in results}
        self.assertEqual(set(by_sid), {"sub1", "sub2", "sub3"})
        self.assertIn("title", by_sid["sub1"]["matches"])
        self.assertIn("year", by_sid["sub1"]["matches"])
        self.assertIn("source", by_sid["sub1"]["matches"])
        self.assertEqual(by_sid["sub1"]["score"], 100)
        self.assertIn("title", by_sid["sub2"]["matches"])
        self.assertIn("title", by_sid["sub3"]["matches"])
        self.assertEqual(by_sid["sub3"]["score"], 100)

    def test_ascii_primary_prioritizes_non_ascii_alternative(self):
        provider = self.mod.SubHDProvider()
        en_url = "https://subhd.tv/search/Infernal%20Affairs%202002"
        cn_url = "https://subhd.tv/search/%E6%97%A0%E9%97%B4%E9%81%93%202002"
        responses = {
            en_url: self._card("e1", "Infernal Affairs", "Infernal.Affairs.2002.1080p"),
            cn_url: self._card("c1", "无间道", "无间道.2002.1080p"),
            "https://subhd.tv/a/e1": self._detail("e1", "Infernal Affairs", "Infernal.Affairs.2002.1080p"),
            "https://subhd.tv/a/c1": self._detail("c1", "", "无间道.2002.1080p"),
        }
        search_calls = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if "/search/" in url:
                search_calls.append(url)
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Infernal Affairs",
                "year": 2002,
                "alternative_titles": ["Infernal Affairs I", "无间道"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(search_calls, [en_url, cn_url])
        self.assertEqual({item["provider_payload"]["subtitle_id"] for item in results}, {"e1", "c1"})

    def test_preserves_primary_results_on_complementary_http_error_or_rate_limit(self):
        import urllib.error

        provider = self.mod.SubHDProvider()
        cn_url = "https://subhd.tv/search/%E6%97%A0%E9%97%B4%E9%81%93%202002"
        en_url = "https://subhd.tv/search/Infernal%20Affairs%202002"
        cn_html = self._card("p1", "无间道", "无间道.2002.1080p")
        p1_detail = self._detail("p1", "Infernal Affairs", "Infernal.Affairs.2002.1080p")

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if url == cn_url:
                return cn_html
            if url == "https://subhd.tv/a/p1":
                return p1_detail
            if url == en_url:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limited"))
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "alternative_titles": ["Infernal Affairs"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["p1"])

    def test_no_extra_search_without_distinct_alternative(self):
        provider = self.mod.SubHDProvider()
        en_url = "https://subhd.tv/search/Infernal%20Affairs%202002"
        responses = {
            en_url: self._card("only1", "Infernal Affairs", "Infernal.Affairs.2002.1080p"),
            "https://subhd.tv/a/only1": self._detail("only1", "Infernal Affairs", "Infernal.Affairs.2002.1080p"),
        }
        search_calls = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if "/search/" in url:
                search_calls.append(url)
            return responses[url]

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Infernal Affairs",
                "year": 2002,
                "alternative_titles": ["infernal affairs", "Infernal Affairs!"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(search_calls, [en_url])
        self.assertEqual(len(results), 1)

    def test_detail_rate_limit_preserves_already_collected_results(self):
        import urllib.error

        provider = self.mod.SubHDProvider()
        cn_url = "https://subhd.tv/search/%E6%97%A0%E9%97%B4%E9%81%93%202002"
        en_url = "https://subhd.tv/search/Infernal%20Affairs%202002"

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            if url == cn_url:
                return self._card("k1", "无间道", "无间道.2002.1080p")
            if url == "https://subhd.tv/a/k1":
                return self._detail("k1", "", "无间道.2002.1080p")
            if url == en_url:
                return self._card("k2", "Infernal Affairs", "Infernal.Affairs.2002.1080p")
            if url == "https://subhd.tv/a/k2":
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limited"))
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "alternative_titles": ["Infernal Affairs"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["k1"])

    def test_zero_result_fallback_is_bounded_for_many_alternatives(self):
        provider = self.mod.SubHDProvider()
        search_calls = []

        def stub(url, timeout=15, referer=None):
            del timeout, referer
            search_calls.append(url)
            return b"<html></html>"

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "alternative_titles": [f"Alias {i}" for i in range(1, 9)],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(results, [])
        self.assertEqual(len(search_calls), self.mod.MAX_FALLBACK_TITLE_SEARCHES)

    def test_turnstile_403_raises_service_unavailable_and_closes_http_error(self):
        import urllib.error
        from unittest.mock import patch

        provider = self.mod.SubHDProvider()
        err_stream = io.BytesIO(b'{"success":false,"turnstileRequired":true,"msg":"verify"}')
        http_err = urllib.error.HTTPError(
            "https://subhd.tv/api/sub/down", 403, "Forbidden", {}, err_stream
        )
        with patch.object(provider._opener, "open", side_effect=http_err):
            with self.assertRaisesRegex(self.mod.ServiceUnavailable, "Turnstile"):
                provider._http_post_json("https://subhd.tv/api/sub/down", {"sid": "uhC1c2"})
        self.assertTrue(err_stream.closed)

    def test_rar_defer_coerces_episode_includes_season_and_sub_extension_supported(self):
        self.assertIn(".sub", self.mod.SUBTITLE_EXTENSIONS)
        self.assertEqual(self.mod._format_from_url("https://dl.subhd.tv/a.sub"), "sub")
        self.assertEqual(self.mod._content_type("sub"), "text/plain")

        provider = self.mod.SubHDProvider()
        rar_body = b"Rar!\x1a\x07\x00" + b"\x00" * 32

        def get_stub(url, timeout=15, referer=None):
            del timeout, referer
            if url == "https://subhd.tv/a/uhC1c2":
                return DETAIL_EPISODE
            if url == "https://subhd.tv/down/uhC1c2":
                return DOWN_PAGE_EPISODE
            return rar_body

        def post_stub(url, payload, timeout=15, referer=None):
            del timeout, referer, payload
            if url.endswith("prepare-download"):
                return API_PREPARE
            return API_DOWN

        provider._http_get = get_stub
        provider._http_post_json = post_stub
        result = provider.download(
            dict(PAYLOAD, season="2", episode=[3, 4]),
            {"alpha3": "zho"},
            {},
        )
        self.assertEqual(result["season"], 2)
        self.assertEqual(result["episode"], 3)

    def test_archive_member_excludes_forced_and_backslash_hidden_and_multi_episode_queries(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("__MACOSX\\._show.s01e01.srt", b"junk")
            archive.writestr("sub\\.hidden.srt", b"junk")
            archive.writestr("Show.S01E01.forced.srt", b"forced")
            archive.writestr("Show.S01E01.sub", b"{1}{2}ok")
        selected = self.mod._select_archive_member(
            buf.getvalue(),
            language={"alpha3": "eng", "forced": False},
            episode=[1, 2],
            season=1,
        )
        self.assertEqual(selected, "Show.S01E01.sub")

        self.assertEqual(
            self.mod.build_queries({"kind": "episode", "series": "Chernobyl", "season": 1, "episode": [1, 2]}),
            ["Chernobyl S01E01", "Chernobyl"],
        )
        self.mod._sleep({"request_delay_ms": "0"})
        with self.assertRaisesRegex(ValueError, "origin mismatch"):
            self.mod.SubHDProvider().download(
                dict(PAYLOAD, detail_url="https://evil.invalid/a/uhC1c2"),
                {"alpha3": "zho"},
                {},
            )

    def test_archive_member_excludes_paired_vobsub_sub_idx_but_keeps_text_sub(self):
        mixed = io.BytesIO()
        with zipfile.ZipFile(mixed, "w") as archive:
            archive.writestr("Movie.eng.sub", b"\x00\x00\x01\xbabinary-vobsub")
            archive.writestr("Movie.eng.idx", b"# VobSub index file")
            archive.writestr("Movie.English.ass", b"[Script Info]\n")
        self.assertEqual(
            self.mod._select_archive_member(mixed.getvalue(), language={"alpha3": "eng"}),
            "Movie.English.ass",
        )

        vobsub_only = io.BytesIO()
        with zipfile.ZipFile(vobsub_only, "w") as archive:
            archive.writestr("sub\\Movie.eng.sub", b"\x00\x00\x01\xba")
            archive.writestr("sub\\Movie.eng.IDX", b"# VobSub index file")
        with self.assertRaisesRegex(ValueError, "no subtitle files"):
            self.mod._select_archive_member(vobsub_only.getvalue(), language={"alpha3": "eng"})


if __name__ == "__main__":
    unittest.main()
