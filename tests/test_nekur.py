import base64
import hashlib
import importlib.util
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "nekur"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "nekur_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEARCH_HTML = (FIXTURE_DIR / "nekur_search_dune.html").read_bytes()


def _zip_body(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


class NekurParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_search_results_extracts_table_rows(self):
        rows = self.mod.parse_search_results(SEARCH_HTML)

        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["title"], "Dune: Part One")
        self.assertEqual(first["year"], 2021)
        self.assertEqual(first["imdb_id"], "tt1160419")
        self.assertEqual(first["fps"], "23.976")
        self.assertEqual(first["notes"], "DVD, BD")
        self.assertEqual(
            first["download_url"],
            "https://subtitri.nekur.net/filmu-subtitri/download/51fcaecad656f7e9894c70d0bab7a3dc",
        )


class NekurProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_returns_latvian_movie_match_by_imdb(self):
        provider = self.mod.NekurProvider()
        queries = []

        def stub(title, timeout=10):
            del timeout
            queries.append(title)
            return SEARCH_HTML

        provider._http_post_search = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Dune",
                "year": 2021,
                "imdb_id": "tt1160419",
                "source": "Blu-ray",
            },
            [{"alpha3": "lav", "alpha2": "lv"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(queries, ["Dune"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"]["alpha3"], "lav")
        self.assertEqual(results[0]["provider_payload"]["imdb_id"], "tt1160419")
        self.assertIn("imdb_id", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        # The host needs episode (and season) to pick the archive member; movies carry None.
        self.assertIsNone(results[0]["provider_payload"]["episode"])
        self.assertIsNone(results[0]["provider_payload"]["season"])

    def test_search_uses_alternative_titles_and_deduplicates(self):
        provider = self.mod.NekurProvider()
        queries = []

        def stub(title, timeout=10):
            del timeout
            queries.append(title)
            return SEARCH_HTML

        provider._http_post_search = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Missing Title",
                "alternative_titles": ["Dune"],
                "year": 2021,
                "imdb_id": "tt1160419",
            },
            [{"alpha3": "lav", "alpha2": "lv"}],
            {},
        )

        self.assertEqual(queries, ["Missing Title", "Dune"])
        self.assertEqual(len(results), 1)

    def test_search_matches_alternative_title_without_imdb_id(self):
        provider = self.mod.NekurProvider()
        queries = []

        def stub(title, timeout=10):
            del timeout
            queries.append(title)
            return SEARCH_HTML

        provider._http_post_search = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "Missing Title",
                "alternative_titles": ["Dune: Part One"],
                "year": 2021,
            },
            [{"alpha3": "lav", "alpha2": "lv"}],
            {},
        )

        self.assertEqual(queries, ["Missing Title", "Dune: Part One"])
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_search_ignores_episodes_and_unrequested_languages(self):
        provider = self.mod.NekurProvider()

        self.assertEqual(
            provider.search({"kind": "episode", "series": "Dune", "season": 1, "episode": 1}, [{"alpha3": "lav"}], {}),
            [],
        )
        self.assertEqual(
            provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "eng"}], {}),
            [],
        )

    def test_download_zip_archive_returns_raw_archive_for_host(self):
        provider = self.mod.NekurProvider()
        body = _zip_body(
            {
                "Dune.Part.Two.2024.lv.srt": "wrong movie",
                "Dune.Part.One.2021.BD.lv.srt": "right subtitle",
            }
        )
        provider._http_get = lambda url, timeout=10: (body, {})

        content = provider.download(
            {
                "download_url": "https://subtitri.nekur.net/filmu-subtitri/download/51fcaecad656f7e9894c70d0bab7a3dc",
                "filename": "nekur.dune-part-one.2021.zip",
                "title": "Dune: Part One",
                "year": 2021,
                "episode": None,
            },
            {"alpha3": "lav", "alpha2": "lv"},
            {},
        )

        # Archive mode: the worker hands the raw archive bytes back untouched.
        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertIsNone(content["episode"])
        # No extraction, member selection, or encoding guessing happens worker-side.
        self.assertNotIn("content_b64", content)
        self.assertNotIn("member", content)
        self.assertNotIn("encoding", content)

    def test_download_rar_archive_returns_raw_archive_for_host(self):
        provider = self.mod.NekurProvider()
        # Minimal RAR4 signature; the host extracts, the worker only forwards bytes.
        body = b"Rar!\x1a\x07\x00" + b"\x00" * 32
        provider._http_get = lambda url, timeout=10: (body, {})

        content = provider.download(
            {
                "download_url": "https://subtitri.nekur.net/filmu-subtitri/download/abc",
                "filename": "nekur.dune-part-one.2021.zip",
                "title": "Dune: Part One",
                "year": 2021,
                "episode": None,
            },
            {"alpha3": "lav", "alpha2": "lv"},
            {},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertIsNone(content["episode"])
        self.assertNotIn("content_b64", content)
        self.assertNotIn("encoding", content)

    def test_extract_download_carries_episode_through_for_host(self):
        # Movies leave episode None, but download() must forward whatever the
        # payload holds so the host can pick the right archive member.
        body = _zip_body({"Show.S01E07.lv.srt": "episode subtitle"})

        content = self.mod.extract_download(
            body,
            "nekur.show.zip",
            {"episode": 7},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertEqual(content["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(content["episode"], 7)

    def test_download_archive_episode_is_none_for_movie(self):
        body = _zip_body({"Dune.Part.One.2021.lv.srt": "movie subtitle"})

        content = self.mod.extract_download(
            body,
            "nekur.dune-part-one.2021.zip",
            {"title": "Dune: Part One", "year": 2021, "episode": None},
        )

        self.assertEqual(base64.b64decode(content["archive_b64"]), body)
        self.assertIsNone(content["episode"])

    def test_extract_download_concatenates_multipart_subtitle(self):
        # A CD1/CD2 movie must be joined into one subtitle: the single-member host
        # contract would return only one disc, so the worker concatenates in order.
        body = _zip_body(
            {
                "Dune.CD2.lv.srt": "2\n00:10:00,000 --> 00:10:02,000\nPart two\n",
                "Dune.CD1.lv.srt": "1\n00:00:01,000 --> 00:00:02,000\nPart one\n",
            }
        )

        content = self.mod.extract_download(
            body, "nekur.dune.zip", {"title": "Dune", "episode": None}
        )

        self.assertNotIn("archive_b64", content)
        joined = base64.b64decode(content["content_b64"]).decode("utf-8")
        # CD1 precedes CD2 regardless of archive order.
        self.assertLess(joined.index("Part one"), joined.index("Part two"))
        self.assertIn("Part two", joined)

    def test_extract_download_prefers_single_over_low_scoring_multipart(self):
        # A better-matching single file must win over a stray CD1/CD2 pair; the whole
        # archive then goes to the host so it can pick that member by episode.
        body = _zip_body(
            {
                "Random.CD1.lv.srt": "cd one",
                "Random.CD2.lv.srt": "cd two",
                "Dune.2021.lv.srt": "1\n00:00:01,000 --> 00:00:02,000\nright\n",
            }
        )

        content = self.mod.extract_download(
            body, "nekur.dune.zip", {"title": "Dune", "year": 2021, "episode": None}
        )

        self.assertNotIn("content_b64", content)
        self.assertEqual(base64.b64decode(content["archive_b64"]), body)

    def test_extract_download_single_file_zip_goes_to_host(self):
        # No multipart set: the archive is handed to the host unchanged.
        body = _zip_body({"Dune.2021.lv.srt": "only subtitle"})

        content = self.mod.extract_download(
            body, "nekur.dune.zip", {"title": "Dune", "year": 2021, "episode": None}
        )

        self.assertNotIn("content_b64", content)
        self.assertEqual(base64.b64decode(content["archive_b64"]), body)

    def test_download_rejects_empty_body(self):
        provider = self.mod.NekurProvider()
        provider._http_get = lambda url, timeout=10: (b"", {})

        with self.assertRaises(ValueError):
            provider.download(
                {
                    "download_url": "https://subtitri.nekur.net/filmu-subtitri/download/abc",
                    "filename": "nekur.dune-part-one.2021.zip",
                },
                {"alpha3": "lav", "alpha2": "lv"},
                {},
            )

    def test_download_rejects_html_error_response(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(
                b"<html><title>Error</title><body>Download unavailable</body></html>",
                "nekur.dune-part-one.2021.zip",
                {},
            )

    def test_extract_download_accepts_direct_subtitle_file(self):
        content = self.mod.extract_download(b"1\n00:00:01,000 --> 00:00:02,000\nSveiki\n", "direct.srt", {})

        data = base64.b64decode(content["content_b64"])
        self.assertTrue(data.startswith(b"1\n00:00:01"))
        self.assertEqual(content["content_type"], "application/x-subrip")
        # Direct content path must not ship a worker-guessed encoding; the host normalizes.
        self.assertNotIn("encoding", content)

    def test_download_keeps_direct_subtitle_despite_zip_filename(self):
        # Regression: the synthetic ".zip" filename must not reject a direct
        # subtitle. The real format comes from the Content-Disposition header.
        provider = self.mod.NekurProvider()
        subtitle = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nSveiki\r\n"
        provider._http_get = lambda url, timeout=10: (
            subtitle,
            {"Content-Disposition": 'attachment; filename="Dune.Part.One.2021.lv.srt"'},
        )

        content = provider.download(
            {
                "download_url": "https://subtitri.nekur.net/filmu-subtitri/download/abc",
                "filename": "nekur.dune-part-one.2021.lv.zip",
                "title": "Dune: Part One",
                "year": 2021,
            },
            {"alpha3": "lav", "alpha2": "lv"},
            {},
        )

        data = base64.b64decode(content["content_b64"])
        self.assertEqual(data, subtitle)
        self.assertEqual(content["format"], "srt")
        self.assertFalse(content["empty"])
        self.assertNotIn("archive_b64", content)

    def test_download_sniffs_direct_subtitle_without_disposition(self):
        # Even without a usable filename, a body that is plainly SubRip must be
        # accepted rather than rejected because of the ".zip" extension.
        provider = self.mod.NekurProvider()
        subtitle = b"1\n00:00:01,000 --> 00:00:02,000\nSveiki\n"
        provider._http_get = lambda url, timeout=10: (subtitle, {})

        content = provider.download(
            {
                "download_url": "https://subtitri.nekur.net/filmu-subtitri/download/abc",
                "filename": "nekur.dune-part-one.2021.lv.zip",
            },
            {"alpha3": "lav", "alpha2": "lv"},
            {},
        )

        data = base64.b64decode(content["content_b64"])
        self.assertEqual(data, subtitle)
        self.assertEqual(content["format"], "srt")

    def test_hardening_http_error_close_7z_forced_imdb_and_delay(self):
        provider = self.mod.NekurProvider()
        closed = []

        class _TrackedError(self.mod.urllib.error.HTTPError):
            def close(self):
                closed.append(True)
                super().close()

        class _ErrOpener:
            def open(self, request, timeout=None):
                del request, timeout
                raise _TrackedError(self.url, 502, "Bad Gateway", {}, io.BytesIO(b"<html>ok</html>"))

        _ErrOpener.url = self.mod.SEARCH_URL
        provider._opener = _ErrOpener()
        self.assertEqual(provider._http_post_search("Dune"), b"<html>ok</html>")
        self.assertTrue(closed)

        # 7z magic returned as archive_b64
        seven_z = b"7z\xbc\xaf\x27\x1c" + b"\x00" * 16
        res = self.mod.extract_download(seven_z, "sub.zip", {})
        self.assertEqual(base64.b64decode(res["archive_b64"]), seven_z)

        # Forced multipart members excluded when forced=False; pins main non-forced member
        forced_cd = _zip_body(
            {"Dune.CD1.forced.srt": "p1", "Dune.CD2.forced.srt": "p2", "Dune.2021.srt": "main"}
        )
        res = self.mod.extract_download(forced_cd, "sub.zip", {"title": "Dune", "year": 2021})
        self.assertIn("archive_b64", res)
        self.assertEqual(res["member"], "Dune.2021.srt")

        # Forced-only ZIP rejected when forced=False
        forced_only = _zip_body({"Dune.2021.forced.srt": "forced"})
        with self.assertRaisesRegex(ValueError, "only forced"):
            self.mod.extract_download(forced_only, "sub.zip", {"title": "Dune", "year": 2021})

        # Empty IMDB must not match empty IMDB
        self.assertNotIn("imdb_id", self.mod.derive_matches({"title": "Dune"}, {"title": "Dune", "imdb_id": ""}))

        # Forced/HI requests skipped and string request_delay_ms coerced safely
        self.assertFalse(self.mod._requests_latvian([{"alpha3": "lav", "forced": True}]))
        self.assertFalse(self.mod._requests_latvian([{"alpha3": "lav", "hi": True}]))
        self.mod._sleep({"request_delay_ms": "0"})
        self.mod._sleep({"request_delay_ms": "bad"})

        # Symlink in ZIP rejected
        sym = io.BytesIO()
        with zipfile.ZipFile(sym, "w") as zf:
            info = zipfile.ZipInfo("Dune.CD1.srt")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, b"/etc/passwd")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.mod.extract_download(sym.getvalue(), "sub.zip", {})


if __name__ == "__main__":
    unittest.main()
