import base64
import hashlib
import importlib.util
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "yifysubtitles"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("yifysubtitles_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOVIE_HTML = b"""
<table class="table other-subs">
  <tbody>
    <tr data-id="364913">
      <td class="rating-cell"><span class="label label-success">7</span></td>
      <td class="flag-cell"><span class="flag flag-gb"></span><span class="sub-lang">English</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-english-yify-364913">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.HMAX.WEBRip.DDP5.1.Atmos.x264-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell"><a href="/user/TeTeT">TeTeT</a></td>
    </tr>
    <tr data-id="364982">
      <td class="rating-cell"><span class="label label-success">9</span></td>
      <td class="flag-cell"><span class="flag flag-es"></span><span class="sub-lang">Spanish</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-spanish-yify-364982">
          <span class="text-muted">subtitle</span> Dune (2021) [1080p] [WEBRip] [YTS.MX]
        </a>
      </td>
      <td class="other-cell"><span class="hi-subtitle" title="hearing impaired"></span></td>
      <td class="uploader-cell">uploader</td>
    </tr>
  </tbody>
</table>
"""
BRAZILIAN_HTML = b"""
<table class="table other-subs">
  <tbody>
    <tr data-id="500001">
      <td class="rating-cell"><span class="label label-success">5</span></td>
      <td class="flag-cell"><span class="flag flag-br"></span><span class="sub-lang">Brazilian Portuguese</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-brazilian-portuguese-yify-500001">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">br_uploader</td>
    </tr>
  </tbody>
</table>
"""
BIG5_HTML = b"""
<table class="table other-subs">
  <tbody>
    <tr data-id="500002">
      <td class="rating-cell"><span class="label label-success">4</span></td>
      <td class="flag-cell"><span class="flag flag-tw"></span><span class="sub-lang">Big 5 code</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-big-5-yify-500002">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">tw_uploader</td>
    </tr>
  </tbody>
</table>
"""
NORMALIZED_LANG_HTML = b"""
<table class="table other-subs">
  <tbody>
    <tr data-id="500010">
      <td class="rating-cell"><span class="label label-success">6</span></td>
      <td class="flag-cell"><span class="flag flag-br"></span><span class="sub-lang">brazilian_portuguese</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-brazilian-portuguese-yify-500010">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">br_underscore</td>
    </tr>
    <tr data-id="500011">
      <td class="rating-cell"><span class="label label-success">8</span></td>
      <td class="flag-cell"><span class="flag flag-ir"></span><span class="sub-lang">farsi_persian</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-farsi-persian-yify-500011">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">fa_underscore</td>
    </tr>
    <tr data-id="500012">
      <td class="rating-cell"><span class="label label-success">3</span></td>
      <td class="flag-cell"><span class="flag flag-gb"></span><span class="sub-lang">ENGLISH</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-english-yify-500012">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">upper_en</td>
    </tr>
    <tr data-id="500013">
      <td class="rating-cell"><span class="label label-success">2</span></td>
      <td class="flag-cell"><span class="flag flag-xx"></span><span class="sub-lang">klingon_imperial</span></td>
      <td>
        <a href="/subtitles/dune-part-one-2021-klingon-yify-500013">
          <span class="text-muted">subtitle</span> Dune.2021.1080p.WEBRip-CM
        </a>
      </td>
      <td class="other-cell"></td>
      <td class="uploader-cell">alien</td>
    </tr>
  </tbody>
</table>
"""
DETAIL_HTML = b"""
<a class="btn-icon download-subtitle" href="/subtitle/dune-2021-english-yify-364913.zip">
  <span class="title">DOWNLOAD SUBTITLE</span>
</a>
"""
SRT_BODY = b"1\n00:00:01,000 --> 00:00:02,000\nYIFY subtitle.\n"


def _zip_with(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return stream.getvalue()


class YifyParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_movie_page_extracts_rows(self):
        rows = self.mod.parse_movie_page(MOVIE_HTML)

        self.assertEqual(len(rows), 2)
        english = rows[0]
        self.assertEqual(english["subtitle_id"], "364913")
        self.assertEqual(english["language"], "eng")
        self.assertFalse(english["hi"])
        self.assertEqual(english["rating"], 7)
        self.assertEqual(english["uploader"], "TeTeT")
        self.assertEqual(
            english["page_url"],
            "https://yifysubtitles.ch/subtitles/dune-part-one-2021-english-yify-364913",
        )
        self.assertIn("WEBRip", english["release"])
        self.assertTrue(rows[1]["hi"])
        self.assertEqual(rows[1]["language"], "spa")

    def test_parse_download_url(self):
        self.assertEqual(
            self.mod.parse_download_url(DETAIL_HTML),
            "https://yifysubtitles.ch/subtitle/dune-2021-english-yify-364913.zip",
        )

    def test_derive_matches_movie(self):
        row = self.mod.parse_movie_page(MOVIE_HTML)[0]
        matches = self.mod.derive_matches(
            {
                "kind": "movie",
                "title": "Dune",
                "year": 2021,
                "imdb_id": "tt1160419",
                "release_group": "CM",
                "resolution": "1080p",
                "source": "Web",
            },
            row,
        )

        self.assertEqual(set(matches), {"title", "imdb_id", "release_group", "resolution", "source"})

    def test_parse_movie_page_marks_brazilian_portuguese_country(self):
        rows = self.mod.parse_movie_page(BRAZILIAN_HTML)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["language"], "por")
        self.assertEqual(rows[0]["country"], "BR")

    def test_parse_movie_page_parses_big5_traditional_chinese_label(self):
        rows = self.mod.parse_movie_page(BIG5_HTML)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["language"], "zho")
        self.assertIsNone(rows[0]["country"])

    def test_parse_movie_page_normalizes_language_labels_and_logs_unsupported(self):
        with self.assertLogs(self.mod.logger, level="DEBUG") as captured:
            rows = self.mod.parse_movie_page(NORMALIZED_LANG_HTML)

        self.assertEqual(
            [(row["subtitle_id"], row["language"], row["country"]) for row in rows],
            [
                ("500010", "por", "BR"),
                ("500011", "fas", None),
                ("500012", "eng", None),
            ],
        )
        self.assertTrue(
            any("klingon_imperial" in message for message in captured.output),
            captured.output,
        )

    def test_parse_movie_page_logs_row_parse_failure_at_debug_and_continues(self):
        original_rating = self.mod._rating
        calls = {"count": 0}

        def flaky_rating(row_html):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("corrupt rating cell")
            return original_rating(row_html)

        self.mod._rating = flaky_rating
        try:
            with self.assertLogs(self.mod.logger, level="DEBUG") as captured:
                rows = self.mod.parse_movie_page(MOVIE_HTML)
        finally:
            self.mod._rating = original_rating

        self.assertEqual([row["subtitle_id"] for row in rows], ["364982"])
        self.assertTrue(
            any("Failed to parse YIFY subtitle row" in message for message in captured.output),
            captured.output,
        )

    def test_release_group_matches_only_on_token_boundary(self):
        # "CM" must not match a different group like "CMRG" via raw substring.
        self.assertFalse(
            self.mod._release_group_matches("CM", "Dune.2021.1080p.WEBRip-CMRG")
        )
        self.assertTrue(
            self.mod._release_group_matches("CM", "Dune.2021.1080p.WEBRip-CM")
        )

    def test_derive_matches_skips_release_group_substring_collision(self):
        row = {"release": "Dune.2021.1080p.WEBRip-CMRG"}
        matches = self.mod.derive_matches({"release_group": "CM"}, row)

        self.assertNotIn("release_group", matches)


class YifyProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_filters_language_and_preserves_requested_variant(self):
        provider = self.mod.YifySubtitlesProvider()
        called = []

        def stub(url, timeout=15, referer=None):
            del timeout
            called.append((url, referer))
            if url == "https://yifysubtitles.ch/movie-imdb/tt1160419":
                return MOVIE_HTML
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Dune",
                "year": 2021,
                "imdb_id": "tt1160419",
                "release_group": "CM",
                "resolution": "1080p",
                "source": "Web",
            },
            [{"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(called, [("https://yifysubtitles.ch/movie-imdb/tt1160419", "https://yifysubtitles.ch/")])
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result["provider"], "yifysubtitles")
        self.assertEqual(result["language"], {"alpha3": "eng", "alpha2": "en", "hi": False, "forced": False})
        self.assertEqual(result["provider_payload"]["page_url"], rows_page_url())
        self.assertIn("release_group", result["matches"])

    def test_search_matches_hearing_impaired_variant_only_when_requested(self):
        provider = self.mod.YifySubtitlesProvider()
        provider._http_get = lambda url, timeout=15, referer=None: MOVIE_HTML

        normal = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "spa", "alpha2": "es", "hi": False}],
            {},
        )
        hi = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "spa", "alpha2": "es", "hi": True}],
            {},
        )

        self.assertEqual(normal, [])
        self.assertEqual(len(hi), 1)
        self.assertTrue(hi[0]["language"]["hi"])

    def test_search_distinguishes_brazilian_from_plain_portuguese(self):
        provider = self.mod.YifySubtitlesProvider()
        provider._http_get = lambda url, timeout=15, referer=None: BRAZILIAN_HTML

        plain = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "por", "alpha2": "pt", "hi": False}],
            {},
        )
        brazilian = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False}],
            {},
        )

        # Plain Portuguese requests must not pick up Brazilian rows.
        self.assertEqual(plain, [])
        self.assertEqual(len(brazilian), 1)
        result = brazilian[0]
        self.assertEqual(result["language"]["alpha3"], "por")
        self.assertEqual(result["language"]["country_alpha2"], "BR")
        self.assertEqual(result["provider_payload"]["country_alpha2"], "BR")

    def test_search_matches_normalized_underscore_language_labels(self):
        provider = self.mod.YifySubtitlesProvider()
        provider._http_get = lambda url, timeout=15, referer=None: NORMALIZED_LANG_HTML

        results = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [
                {"alpha3": "por", "alpha2": "pt", "country_alpha2": "BR", "hi": False},
                {"alpha3": "fas", "alpha2": "fa", "hi": False},
            ],
            {},
        )

        self.assertEqual(
            [
                (
                    item["provider_payload"]["subtitle_id"],
                    item["language"]["alpha3"],
                    item["language"].get("country_alpha2"),
                )
                for item in results
            ],
            [
                ("500011", "fas", None),
                ("500010", "por", "BR"),
            ],
        )

    def test_search_skips_forced_variant_without_network(self):
        provider = self.mod.YifySubtitlesProvider()
        provider._http_get = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected network"))

        results = provider.search(
            {"kind": "movie", "title": "Dune", "imdb_id": "tt1160419"},
            [{"alpha3": "eng", "alpha2": "en", "forced": True}],
            {},
        )

        self.assertEqual(results, [])

    def test_search_skips_non_movie_or_missing_imdb_without_network(self):
        provider = self.mod.YifySubtitlesProvider()
        provider._http_get = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected network"))

        self.assertEqual(provider.search({"kind": "episode", "series": "Dune"}, [{"alpha3": "eng"}], {}), [])
        self.assertEqual(provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "eng"}], {}), [])

    def test_search_returns_empty_for_missing_imdb_page(self):
        provider = self.mod.YifySubtitlesProvider()

        def raise_not_found(url, timeout=15, referer=None):
            del timeout, referer
            raise self.mod.urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        provider._http_get = raise_not_found
        results = provider.search(
            {"kind": "movie", "title": "Missing", "imdb_id": "tt0000000"},
            [{"alpha3": "eng"}],
            {},
        )

        self.assertEqual(results, [])

    def test_download_follows_detail_page_and_returns_archive_for_host(self):
        member = "Dune.2021.1080p.HMAX.WEBRip.DDP5.1.Atmos.x264-CM-English.srt"
        archive = _zip_with({member: SRT_BODY})
        provider = self.mod.YifySubtitlesProvider()

        def stub(url, timeout=15, referer=None):
            del timeout
            if url == rows_page_url():
                return DETAIL_HTML
            if url == "https://yifysubtitles.ch/subtitle/dune-2021-english-yify-364913.zip":
                return archive
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get = stub
        result = provider.download(
            {
                "page_url": rows_page_url(),
                "release": "Dune.2021.1080p.HMAX.WEBRip.DDP5.1.Atmos.x264-CM",
                "filename": "yifysubtitles.364913.en.zip",
            },
            {"alpha3": "eng"},
            {},
        )

        # The worker hands the raw archive bytes back; the host extracts the member.
        data = base64.b64decode(result["archive_b64"].encode("ascii"), validate=True)
        self.assertEqual(data, archive)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(result["member"], member)
        self.assertNotIn("content_b64", result)
        self.assertNotIn("encoding", result)

    def test_download_applies_configured_delay_between_detail_and_zip_requests(self):
        archive = _zip_with({"Dune.2021.srt": SRT_BODY})
        provider = self.mod.YifySubtitlesProvider()
        events = []
        original_sleep = self.mod._sleep

        def stub(url, timeout=15, referer=None):
            del timeout
            if url == rows_page_url():
                events.append(("detail", referer))
                return DETAIL_HTML
            if url == "https://yifysubtitles.ch/subtitle/dune-2021-english-yify-364913.zip":
                events.append(("zip", referer))
                return archive
            raise AssertionError(f"unexpected URL: {url}")

        def fake_sleep(config):
            events.append(("sleep", dict(config or {})))

        provider._http_get = stub
        self.mod._sleep = fake_sleep
        try:
            provider.download(
                {
                    "page_url": rows_page_url(),
                    "release": "Dune.2021",
                    "filename": "yifysubtitles.364913.en.zip",
                },
                {"alpha3": "eng"},
                {"request_delay_ms": 250},
            )
        finally:
            self.mod._sleep = original_sleep

        self.assertEqual(
            events,
            [
                ("detail", "https://yifysubtitles.ch/"),
                ("sleep", {"request_delay_ms": 250}),
                ("zip", rows_page_url()),
            ],
        )

    def test_select_subtitle_file_scores_archive_members_without_release_metadata(self):
        selected = self.mod.select_subtitle_file(
            [
                "Other.Movie.srt",
                "Dune.2021.1080p.WEBRip-CM.srt",
            ],
            {
                "release": "Dune Part One 2021 1080p WEBRip-CM",
                "resolution": "1080p",
                "source": "Web",
                "release_group": "CM",
            },
        )

        self.assertEqual(selected, "Dune.2021.1080p.WEBRip-CM.srt")

    def test_extract_download_returns_archive_mode_with_selected_member(self):
        # A non-utf8 member must not trigger any worker-side encoding guess; the host
        # detects encoding via Subtitle.normalize().
        body = "Acentuado ü".encode("latin-1")
        archive = _zip_with({"Dune.2021.srt": body})

        payload = self.mod.extract_download(
            archive,
            {"filename": "yifysubtitles.364913.en.zip"},
        )

        self.assertEqual(
            base64.b64decode(payload["archive_b64"].encode("ascii"), validate=True),
            archive,
        )
        self.assertEqual(payload["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(payload["member"], "Dune.2021.srt")
        self.assertNotIn("encoding", payload)
        self.assertNotIn("content_b64", payload)

    def test_extract_download_returns_direct_body_for_non_archive(self):
        payload = self.mod.extract_download(
            SRT_BODY,
            {"filename": "yifysubtitles.364913.en.srt"},
        )

        self.assertEqual(
            base64.b64decode(payload["content_b64"].encode("ascii"), validate=True),
            SRT_BODY,
        )
        self.assertEqual(payload["format"], "srt")
        self.assertNotIn("encoding", payload)
        self.assertNotIn("archive_b64", payload)

    def test_extract_download_marks_empty_body(self):
        payload = self.mod.extract_download(b"", {"filename": "yifysubtitles.364913.en.zip"})

        self.assertTrue(payload["empty"])
        self.assertNotIn("archive_b64", payload)
        self.assertNotIn("encoding", payload)

    def test_extract_download_rejects_html_error_body(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(
                b"<!DOCTYPE html><html><body>error</body></html>",
                {"filename": "yifysubtitles.364913.en.zip"},
            )


def rows_page_url():
    return "https://yifysubtitles.ch/subtitles/dune-part-one-2021-english-yify-364913"


if __name__ == "__main__":
    unittest.main()
