"""Tests for the IndexSubtitle.cc Provider Hub catalog provider."""

import base64
import hashlib
import importlib.util
import io
import json
import time
import unittest
import urllib.error
import urllib.request
import warnings
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "indexsubtitle"
FIXTURE_DIR = ROOT / "tests" / "fixtures"

SRT_SAMPLE = b"1\n00:00:01,000 --> 00:00:02,500\nThere is no spoon.\n"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("indexsubtitle_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _zip_with(entries):
    stream = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in entries:
                archive.writestr(name, data)
    return stream.getvalue()


class _FakeResponse:
    def __init__(self, body=b"ok"):
        self._body = body

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class IndexSubtitleParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_build_queries_movie_and_episode(self):
        self.assertEqual(
            self.mod.build_queries({"kind": "movie", "title": "The Matrix", "year": 1999, "imdb_id": "tt0133093"}),
            ["tt0133093", "The Matrix"],
        )
        self.assertEqual(
            self.mod.build_queries({"kind": "movie", "title": "Amélie", "year": 2001}),
            ["Amélie", "Amelie"],
        )
        self.assertEqual(
            self.mod.build_queries(
                {
                    "kind": "episode",
                    "series": "Stranger Things",
                    "season": 1,
                    "episode": 1,
                    "series_imdb_id": "tt4574334",
                    "imdb_id": "tt4593118",
                }
            ),
            ["tt4574334", "Stranger Things"],
        )
        # Season 0 (specials) is valid and must not be dropped by truthiness checks.
        self.assertEqual(
            self.mod.build_queries({"kind": "episode", "series": "Doctor Who", "season": 0, "episode": 1}),
            ["Doctor Who"],
        )
        # Missing season/episode returns no queries.
        self.assertEqual(self.mod.build_queries({"kind": "episode", "series": "Stranger Things", "season": 1}), [])
        self.assertEqual(self.mod.build_queries({"kind": "unknown", "title": "X"}), [])

    def test_parse_search_results_from_captured_movie_fixture(self):
        body = (FIXTURE_DIR / "indexsubtitle_search_matrix.json").read_bytes()
        entries = self.mod.parse_search_results(body)

        self.assertGreaterEqual(len(entries), 3)
        matrix = next(item for item in entries if item["url"].endswith("/subtitles/the-matrix-1999"))
        self.assertEqual(matrix["title"], "The Matrix")
        self.assertEqual(matrix["year"], 1999)
        self.assertEqual(matrix["url"], "https://indexsubtitle.cc/subtitles/the-matrix-1999")

    def test_parse_search_results_handles_empty_and_invalid_inputs(self):
        self.assertEqual(self.mod.parse_search_results(b""), [])
        self.assertEqual(self.mod.parse_search_results(b"<html>error</html>"), [])
        self.assertEqual(self.mod.parse_search_results(b'[{"title":"No results found","url":"#"}]'), [])
        self.assertEqual(
            self.mod.parse_search_results(b'[{"title":"Evil","url":"https://evil.example/subtitles/x"}]'),
            [],
        )

    def test_parse_title_page_movie_fixture(self):
        body = (FIXTURE_DIR / "indexsubtitle_movie_matrix.html").read_bytes()
        parsed = self.mod.parse_title_page(body, page_url="https://indexsubtitle.cc/subtitles/the-matrix-1999")

        self.assertEqual(parsed["imdb_id"], "tt0133093")
        self.assertEqual(parsed["page_year"], 1999)
        self.assertIsNone(parsed["page_season"])
        self.assertTrue(parsed["ttl"] and parsed["ttl"].isdigit())
        self.assertEqual(len(parsed["rows"]), 11)

        pt_br = next(row for row in parsed["rows"] if row["raw_language"] == "brazilian_portuguese")
        self.assertEqual(pt_br["language"], "por")
        self.assertEqual(pt_br["alpha2"], "pt")
        self.assertEqual(pt_br["country"], "BR")

        pt_pt = next(row for row in parsed["rows"] if row["raw_language"] == "portuguese")
        self.assertEqual(pt_pt["language"], "por")
        self.assertIsNone(pt_pt["country"])

        coloured_hi = next(row for row in parsed["rows"] if row["subtitle_id"] == "10248446")
        self.assertTrue(coloured_hi["hi"])
        retail_non_hi = next(row for row in parsed["rows"] if row["subtitle_id"] == "1801704")
        self.assertFalse(retail_non_hi["hi"])

    def test_parse_title_page_tv_fixture_hi_negation_and_season(self):
        body = (FIXTURE_DIR / "indexsubtitle_tv_stranger_things.html").read_bytes()
        parsed = self.mod.parse_title_page(body, page_url="https://indexsubtitle.cc/subtitles/stranger-things")

        self.assertEqual(parsed["imdb_id"], "tt4574334")
        self.assertEqual(parsed["page_season"], 1)
        self.assertEqual(len(parsed["rows"]), 10)

        hi_removed = next(row for row in parsed["rows"] if row["subtitle_id"] == "1372182")
        self.assertFalse(hi_removed["hi"])
        hi_comment = next(row for row in parsed["rows"] if row["subtitle_id"] == "1372184")
        self.assertTrue(hi_comment["hi"])
        hi_title = next(row for row in parsed["rows"] if row["subtitle_id"] == "1372318")
        self.assertTrue(hi_title["hi"])

    def test_hi_detection_ignores_lowercase_greeting_and_negated_tokens(self):
        self.assertFalse(self.mod._is_hearing_impaired("Show.S01E01.Removed.HI", ""))
        self.assertFalse(self.mod._is_hearing_impaired("Show.S01E01.Non-HI", ""))
        self.assertFalse(self.mod._is_hearing_impaired("Show.S01E01", "HI Removed - official subtitles."))
        self.assertFalse(self.mod._is_hearing_impaired("Show.S01E01", "hi everyone, enjoy this sync!"))
        self.assertTrue(self.mod._is_hearing_impaired("Show.S01E01.720p.HI", ""))
        self.assertTrue(self.mod._is_hearing_impaired("Show.S01E01.SDH", ""))
        self.assertTrue(self.mod._is_hearing_impaired("Show.S01E01", "Hearing Impaired"))
        self.assertTrue(self.mod._is_hearing_impaired("Show.S01E01", "HI - official subtitles."))

    def test_language_normalization_and_regional_variants(self):
        for raw, expected in (
            ("brazilian_portuguese", ("por", "pt", "BR")),
            ("brazillian_portuguese", ("por", "pt", "BR")),
            ("portuguese", ("por", "pt", None)),
            ("big_5_code", ("zho", "zh", "TW")),
            ("chinese_bg_code", ("zho", "zh", None)),
            ("spanish_latin_america", ("spa", "es", "MX")),
            ("spanish", ("spa", "es", None)),
            ("farsi_persian", ("fas", "fa", None)),
            ("ukranian", ("ukr", "uk", None)),
        ):
            self.assertEqual(
                self.mod.NORMALIZED_LANGUAGE_NAMES[self.mod._normalize_language_key(raw)],
                expected,
            )
        self.assertNotIn(self.mod._normalize_language_key("chinese_bilingual"), self.mod.NORMALIZED_LANGUAGE_NAMES)
        self.assertNotIn(self.mod._normalize_language_key("chinese_cantonese"), self.mod.NORMALIZED_LANGUAGE_NAMES)

    def test_parse_subtitle_info_and_build_download_url(self):
        info = self.mod.parse_subtitle_info(
            b'{"id":657711,"title":"The Matrix (1999)","comment":"ok","token":"5ce7e96e06a07e156bf3970bd6cf23f36f7ea4d10b223424ee7005eb2187d375"}'
        )
        self.assertEqual(info["id"], "657711")
        url = self.mod.build_download_url(
            subtitle_id="657711",
            sub_path="the-matrix-1999/english/657711",
            token=info["token"],
            ttl="1798628082",
        )
        self.assertEqual(
            url,
            "https://indexsubtitle.cc/d/657711/1798628082/"
            "5ce7e96e06a07e156bf3970bd6cf23f36f7ea4d10b223424ee7005eb2187d375/"
            "thematrix-1999_english_657711.zip",
        )

        with self.assertRaises(ValueError):
            self.mod.parse_subtitle_info(b"<html>bad</html>")
        with self.assertRaises(ValueError):
            self.mod.parse_subtitle_info(b'{"id":1,"token":""}')

    def test_derive_matches_does_not_award_missing_imdb_or_year(self):
        row = {"release": "The.Matrix.1999.1080p.BluRay.x264-YIFY"}
        matches = self.mod.derive_matches(
            {"kind": "movie", "title": "The Matrix"},
            row,
            {"page_title": "Subtitles for: The Matrix", "imdb_id": None, "page_year": None},
        )
        self.assertIn("title", matches)
        self.assertNotIn("imdb_id", matches)
        self.assertNotIn("year", matches)

        full_matches = self.mod.derive_matches(
            {
                "kind": "movie",
                "title": "The Matrix",
                "year": 1999,
                "imdb_id": "tt0133093",
                "resolution": "1080p",
                "source": "Blu-ray",
                "video_codec": "H.264",
                "release_group": "YIFY",
            },
            row,
            {"page_title": "Subtitles for: The Matrix (1999)", "imdb_id": "tt0133093", "page_year": 1999},
        )
        self.assertEqual(
            set(full_matches),
            {"imdb_id", "title", "year", "resolution", "source", "video_codec", "release_group"},
        )


class IndexSubtitleIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def _stub_provider(self, post_map=None, get_map=None):
        provider = self.mod.IndexSubtitleProvider()
        post_map = dict(post_map or {})
        get_map = dict(get_map or {})
        calls = []

        def fake_post(url, data, timeout=15, referer=None, max_bytes=None):
            del timeout, referer, max_bytes
            key = (url, tuple(sorted(data.items())))
            calls.append(("POST", key))
            if key not in post_map:
                raise AssertionError(f"unexpected POST {key}")
            value = post_map[key]
            if isinstance(value, Exception):
                raise value
            return value

        def fake_get(url, timeout=15, referer=None, max_bytes=None):
            del timeout, referer, max_bytes
            calls.append(("GET", url))
            if url not in get_map:
                raise AssertionError(f"unexpected GET {url}")
            value = get_map[url]
            if isinstance(value, Exception):
                raise value
            return value

        provider._http_post = fake_post
        provider._http_get = fake_get
        return provider, calls

    def test_search_movie_english_and_brazilian_portuguese(self):
        search_json = (FIXTURE_DIR / "indexsubtitle_search_matrix.json").read_bytes()
        movie_html = (FIXTURE_DIR / "indexsubtitle_movie_matrix.html").read_bytes()
        provider, _calls = self._stub_provider(
            post_map={
                (self.mod.SEARCH_URL, (("query", "tt0133093"),)): search_json,
            },
            get_map={
                "https://indexsubtitle.cc/subtitles/the-matrix-1999": movie_html,
                "https://indexsubtitle.cc/subtitles/escape-the-matrix-2020": b"<html></html>",
                "https://indexsubtitle.cc/subtitles/a-glitch-in-the-matrix-2021": b"<html></html>",
            },
        )

        results = provider.search(
            video={
                "kind": "movie",
                "title": "The Matrix",
                "year": 1999,
                "imdb_id": "tt0133093",
                "resolution": "1080p",
                "source": "Blu-ray",
                "release_group": "YIFY",
            },
            languages=[
                {"alpha3": "eng", "hi": False, "forced": False},
                {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False},
                {"alpha3": "eng", "hi": False, "forced": True},
            ],
            config={},
        )

        eng = [item for item in results if item["language"]["alpha3"] == "eng"]
        pt_br = [item for item in results if item["language"].get("country_alpha2") == "BR"]
        # 4 English rows in fixture: 3 non-HI, 1 HI ("Coloured HI") excluded from hi=False request.
        self.assertEqual(len(eng), 3)
        self.assertEqual(len(pt_br), 1)
        self.assertEqual(pt_br[0]["language"]["alpha3"], "por")
        self.assertEqual(pt_br[0]["language"]["alpha2"], "pt")
        self.assertEqual(pt_br[0]["language"]["country_alpha2"], "BR")
        self.assertTrue(all(not item["language"]["forced"] for item in results))
        self.assertTrue(all(not item["hearing_impaired"] for item in results))
        # Top-ranked English hit should be the YIFY 1080p BluRay row.
        self.assertEqual(eng[0]["provider_payload"]["subtitle_id"], "657711")
        self.assertIn("imdb_id", eng[0]["matches"])

    def test_search_movie_forced_only_and_hi_only_handled_honestly(self):
        search_json = (FIXTURE_DIR / "indexsubtitle_search_matrix.json").read_bytes()
        movie_html = (FIXTURE_DIR / "indexsubtitle_movie_matrix.html").read_bytes()
        provider, _calls = self._stub_provider(
            post_map={(self.mod.SEARCH_URL, (("query", "tt0133093"),)): search_json},
            get_map={
                "https://indexsubtitle.cc/subtitles/the-matrix-1999": movie_html,
                "https://indexsubtitle.cc/subtitles/escape-the-matrix-2020": b"<html></html>",
                "https://indexsubtitle.cc/subtitles/a-glitch-in-the-matrix-2021": b"<html></html>",
            },
        )

        # Forced-only request returns empty list without touching HTTP.
        forced_only = provider.search(
            video={"kind": "movie", "title": "The Matrix", "year": 1999, "imdb_id": "tt0133093"},
            languages=[{"alpha3": "eng", "hi": False, "forced": True}],
            config={},
        )
        self.assertEqual(forced_only, [])

        # HI-only request returns ONLY the explicitly HI-marked row (10248446), never normal rows.
        hi_only = provider.search(
            video={"kind": "movie", "title": "The Matrix", "year": 1999, "imdb_id": "tt0133093"},
            languages=[{"alpha3": "eng", "hi": True, "forced": False}],
            config={},
        )
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in hi_only], ["10248446"])
        self.assertTrue(hi_only[0]["hearing_impaired"])
        self.assertTrue(hi_only[0]["language"]["hi"])

        # HI-only for Hungarian (which has only normal row in fixture) returns empty list.
        hun_hi = provider.search(
            video={"kind": "movie", "title": "The Matrix", "year": 1999, "imdb_id": "tt0133093"},
            languages=[{"alpha3": "hun", "hi": True, "forced": False}],
            config={},
        )
        self.assertEqual(hun_hi, [])

    def test_search_episode_filters_wrong_episode_and_ranks_exact_above_pack(self):
        search_json = (FIXTURE_DIR / "indexsubtitle_search_stranger_things.json").read_bytes()
        tv_html = (FIXTURE_DIR / "indexsubtitle_tv_stranger_things.html").read_bytes()
        provider, _calls = self._stub_provider(
            post_map={(self.mod.SEARCH_URL, (("query", "tt4574334"),)): search_json},
            get_map={
                "https://indexsubtitle.cc/subtitles/stranger-things": tv_html,
                "https://indexsubtitle.cc/subtitles/beyond-stranger-things": b"<html></html>",
                "https://indexsubtitle.cc/subtitles/stranger-things-tales-from-85-2026": b"<html></html>",
            },
        )

        results = provider.search(
            video={
                "kind": "episode",
                "series": "Stranger Things",
                "season": 1,
                "episode": 1,
                "series_imdb_id": "tt4574334",
                "source": "Web",
                "release_group": "TURBO",
            },
            languages=[{"alpha3": "eng", "hi": False, "forced": False}],
            config={},
        )

        ids = [item["provider_payload"]["subtitle_id"] for item in results]
        # Exact S01E01 non-HI rows + Season 1 packs are included; S01E02/E07/E08 and HI row 1372184 are excluded.
        self.assertIn("1372182", ids)
        self.assertIn("1372120", ids)
        self.assertIn("1728761", ids)
        self.assertNotIn("1372184", ids)
        self.assertNotIn("1372198", ids)
        self.assertNotIn("1372318", ids)
        # Exact episode match outscores season pack.
        exact_score = next(r["score"] for r in results if r["provider_payload"]["subtitle_id"] == "1372182")
        pack_score = next(r["score"] for r in results if r["provider_payload"]["subtitle_id"] == "1728761")
        self.assertGreater(exact_score, pack_score)

        # Requesting Season 2 against a Season 1 page yields zero matches.
        s2_results = provider.search(
            video={
                "kind": "episode",
                "series": "Stranger Things",
                "season": 2,
                "episode": 1,
                "series_imdb_id": "tt4574334",
            },
            languages=[{"alpha3": "eng", "hi": False, "forced": False}],
            config={},
        )
        self.assertEqual(s2_results, [])

    def test_search_does_not_starve_later_languages_or_late_high_score_rows(self):
        rows = [
            {
                "title": f"The.Matrix.1999.DVDRip.Release{i}",
                "language": "english",
                "author": {"name": "user", "url": None},
                "comment": "",
                "url": f"the-matrix-1999/english/{1000 + i}",
            }
            for i in range(40)
        ]
        rows.append(
            {
                "title": "The.Matrix.1999.1080p.BluRay.x264-YIFY",
                "language": "english",
                "author": {"name": "user", "url": None},
                "comment": "",
                "url": "the-matrix-1999/english/9999",
            }
        )
        rows.append(
            {
                "title": "The.Matrix.1999.1080p.BluRay-YIFY",
                "language": "spanish",
                "author": {"name": "user", "url": None},
                "comment": "",
                "url": "the-matrix-1999/spanish/8888",
            }
        )
        page_html = (
            '<html><head><title>Subtitles for: The Matrix 1999</title></head><body>'
            '<a href="https://www.imdb.com/title/tt0133093/">IMDB</a>'
            "<script>$('#example').DataTable({ data: "
            + json.dumps(rows)
            + ", columns: [] }); let ttl = 1798628082;</script></body></html>"
        ).encode("utf-8")
        provider, _calls = self._stub_provider(
            post_map={
                (self.mod.SEARCH_URL, (("query", "tt0133093"),)): b'[{"title":"The Matrix (1999)","url":"/subtitles/the-matrix-1999"}]',
            },
            get_map={"https://indexsubtitle.cc/subtitles/the-matrix-1999": page_html},
        )
        results = provider.search(
            video={
                "kind": "movie",
                "title": "The Matrix",
                "year": 1999,
                "imdb_id": "tt0133093",
                "resolution": "1080p",
                "source": "Blu-ray",
                "release_group": "YIFY",
            },
            languages=[
                {"alpha3": "eng", "hi": False, "forced": False},
                {"alpha3": "spa", "hi": False, "forced": False},
            ],
            config={},
        )
        eng = [r for r in results if r["language"]["alpha3"] == "eng"]
        spa = [r for r in results if r["language"]["alpha3"] == "spa"]
        self.assertEqual(len(eng), self.mod.MAX_RESULTS_PER_LANGUAGE)
        self.assertEqual(eng[0]["provider_payload"]["subtitle_id"], "9999")
        self.assertEqual([r["provider_payload"]["subtitle_id"] for r in spa], ["8888"])

    def test_download_returns_raw_zip_archive_with_selected_member(self):
        zip_bytes = _zip_with(
            [
                ("Stranger.Things.S01E01.WEBRip.x264-TURBO.srt", SRT_SAMPLE),
                ("Stranger.Things.S01E01.WEBRip.x264-TURBO.srt", SRT_SAMPLE),
                ("Stranger.Things.S01E02.WEBRip.x264-TURBO.srt", SRT_SAMPLE),
                ("indexsubtitle.txt", b"Downloaded from indexsubtitle.cc"),
            ]
        )
        token = "2082292dac1ace3e00516f248a9457ecfe99b952900731531136bca4d148f75c"
        dl_url = (
            "https://indexsubtitle.cc/d/1372182/1798628475/"
            f"{token}/strangerthings-season-1_english_1372182.zip"
        )
        provider, _calls = self._stub_provider(
            post_map={
                (
                    self.mod.INFO_URL,
                    (
                        ("id", "1372182"),
                        ("lang", "english"),
                        ("url", "stranger-things-season-1/english/1372182"),
                    ),
                ): json.dumps({"id": 1372182, "title": "Stranger Things - Season 1", "token": token}).encode("utf-8"),
            },
            get_map={dl_url: zip_bytes},
        )

        result = provider.download(
            {
                "subtitle_id": "1372182",
                "sub_path": "stranger-things-season-1/english/1372182",
                "raw_language": "english",
                "page_url": "https://indexsubtitle.cc/subtitles/stranger-things",
                "ttl": "1798628475",
                "season": 1,
                "episode": 1,
                "release": "Stranger.Things.S01E01.WEBRip.x264-TURBO",
            },
            {"alpha3": "eng", "hi": False, "forced": False},
            {},
        )

        self.assertEqual(result["member"], "Stranger.Things.S01E01.WEBRip.x264-TURBO.srt")
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_bytes).hexdigest())
        self.assertEqual(base64.b64decode(result["archive_b64"].encode("ascii")), zip_bytes)
        self.assertNotIn("encoding", result)

    def test_extract_download_edge_cases_and_episode_rejection(self):
        # Empty or HTML responses are rejected.
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"", {})
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"<!DOCTYPE html><html><body>Error</body></html>", {})

        # Promo-only or empty-member ZIP is rejected.
        promo_only = _zip_with([("indexsubtitle.txt", b"promo"), ("empty.srt", b"")])
        with self.assertRaises(ValueError):
            self.mod.extract_download(promo_only, {})

        # Episode archive that lacks the requested episode is rejected instead of returning E02.
        wrong_ep_zip = _zip_with(
            [
                ("Show.S01E02.srt", SRT_SAMPLE),
                ("Show.S01E03.srt", SRT_SAMPLE),
                ("indexsubtitle.txt", b"promo"),
            ]
        )
        with self.assertRaises(ValueError):
            self.mod.extract_download(wrong_ep_zip, {"season": 1, "episode": 1})

        # Forced member is ignored for normal requests; movie archive picks non-forced SRT.
        movie_zip = _zip_with(
            [
                ("Movie.2020.forced.srt", SRT_SAMPLE),
                ("Movie.2020.1080p.BluRay.srt", SRT_SAMPLE),
                ("indexsubtitle.txt", b"promo"),
            ]
        )
        res = self.mod.extract_download(movie_zip, {"resolution": "1080p"})
        self.assertEqual(res["member"], "Movie.2020.1080p.BluRay.srt")

        # RAR passthrough hands raw bytes + episode back to host without bundled extractors.
        rar_bytes = b"Rar!\x1a\x07\x01\x00" + b"payload"
        rar_res = self.mod.extract_download(rar_bytes, {"episode": 4})
        self.assertEqual(rar_res["episode"], 4)
        self.assertEqual(rar_res["archive_sha256"], hashlib.sha256(rar_bytes).hexdigest())

        # Direct SRT leaves encoding unset.
        direct = self.mod.extract_download(SRT_SAMPLE, {"filename": "movie.srt"})
        self.assertEqual(direct["format"], "srt")
        self.assertNotIn("encoding", direct)


class IndexSubtitleSecurityAndPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_url_allowlist_and_redirect_guard(self):
        provider = self.mod.IndexSubtitleProvider()
        for bad_url in (
            "",
            " https://indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://indexsubtitle.cc/subtitles/the-matrix-1999 ",
            "https://indexsubtitle.cc/subtitles/a\r\nX-Injected: 1",
            "https://indexsubtitle.cc/subtitles/a\x00b",
            "https://indexsubtitle.cc/subtitles/a\tb",
            "https://evil.example\\.indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://.indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://a..indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://indexsubtitle.cc./subtitles/the-matrix-1999",
            "https://sub_bad.indexsubtitle.cc/subtitles/the-matrix-1999",
            "file:///etc/passwd",
            "http://indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://evil.example/subtitles/the-matrix-1999",
            "https://indexsubtitle.cc.evil.example/subtitles/the-matrix-1999",
            "https://user:pass@indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://@indexsubtitle.cc/subtitles/the-matrix-1999",
            "https://indexsubtitle.cc:8443/subtitles/the-matrix-1999",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider._http_get(bad_url)
                with self.assertRaises(ValueError):
                    provider._http_post(bad_url, {"query": "test"})

        handler = self.mod._IndexSubtitleRedirectHandler()
        origin_req = urllib.request.Request("https://indexsubtitle.cc/subtitles/the-matrix-1999")
        allowed = handler.redirect_request(origin_req, None, 302, "Found", {}, "/subtitles/other")
        self.assertEqual(allowed.full_url, "https://indexsubtitle.cc/subtitles/other")

        for bad_redirect in (
            "https://evil.example/steal",
            "https://evil.example\\.indexsubtitle.cc/steal",
            "https://indexsubtitle.cc/subtitles/a\r\nb",
            "file:///etc/passwd",
        ):
            fp = mock.Mock()
            with self.subTest(redirect=bad_redirect):
                with self.assertRaises(ValueError):
                    handler.redirect_request(origin_req, fp, 302, "Found", {}, bad_redirect)
                fp.close.assert_called_once()

    def test_bounded_reads_reject_oversized_response(self):
        provider = self.mod.IndexSubtitleProvider()
        oversized = b"x" * 128
        with mock.patch.object(provider, "_opener") as mock_opener:
            mock_opener.open.return_value = _FakeResponse(oversized)
            with self.assertRaises(ValueError):
                provider._http_get("https://indexsubtitle.cc/subtitles/x", max_bytes=64)

    def test_adversarial_inputs_stay_linear_time(self):
        start = time.perf_counter()
        self.assertEqual(self.mod._split_title_year((" " * 40000) + "(2020")[1], None)
        self.assertFalse(self.mod._member_matches_episode("s" + ("0" * 40000) + "e" + ("-" * 40000) + "x", 1, 1))
        self.assertEqual(
            self.mod.parse_title_page(b"DataTable({ data: " + (b" " * 40000) + b"invalid")["rows"],
            [],
        )
        self.assertFalse(self.mod._is_hearing_impaired("non" + ("-" * 40000) + "x", "hearing" + (" " * 40000) + "x"))
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.1)


if __name__ == "__main__":
    unittest.main()
