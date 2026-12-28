import base64
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "subtis"

NAME = "A.Minecraft.Movie.2025.1080p.WEBRip.x265.10bit.AAC5.1-[YTS.MX].mp4"
LINK = "https://api.subt.is/v2/torrents/94/subtitles/247/download"
MATCH = {
    "torrent_id": 94,
    "subtitle_id": 247,
    "subtitle_link": LINK,
    "matched_by": "filename",
    "file_extension": "srt",
}
SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHola\n"


def load_provider_module():
    spec = importlib.util.spec_from_file_location("subtis_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _encode_body(body):
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body).encode("utf-8")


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
        status, content_type, body = item
        return status, content_type, _encode_body(body)


def _movie(name=NAME, **kwargs):
    video = {
        "kind": "movie",
        "name": name,
        "title": "A Minecraft Movie",
        "year": 2025,
    }
    video.update(kwargs)
    return video


class SubtisProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_provider_module()

    def make_provider(self, responses=None):
        return self.module.SubtisProvider(http_client=FakeHttpClient(responses))

    def test_search_sends_single_v2_match_request_with_all_video_fields(self):
        provider = self.make_provider([(200, "application/json", MATCH)])
        video = _movie(
            f"/movies/{NAME}",
            size=123,
            imdb_id="tt3566834",
            hashes={"opensubtitlescom": "1234567890ABCDEF"},
        )

        results = provider.search(video, [{"alpha3": "spa", "alpha2": "es"}], {})

        self.assertEqual(len(provider.http_client.calls), 1)
        parsed = urllib.parse.urlsplit(provider.http_client.calls[0]["url"])
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", "https://api.subt.is/v2/subtitles/match")
        params = dict(urllib.parse.parse_qsl(parsed.query))
        self.assertEqual(
            params,
            {
                "filename": NAME,
                "filebytes": "123",
                "oshash": "1234567890abcdef",
                "imdb_id": "tt3566834",
                "client": "bazarr",
                "client_version": "2.0.0",
            },
        )
        self.assertEqual(len(results), 1)
        candidate = results[0]
        self.assertEqual(candidate["provider"], "subtis")
        self.assertEqual(candidate["id"], "subtis-247")
        self.assertEqual(candidate["page_link"], "https://subtis.io/subtitle/pair/94/247")
        self.assertIsNone(candidate["release_info"])
        self.assertFalse(candidate["hash_verifiable"])
        self.assertEqual(candidate["provider_payload"]["download_url"], LINK)

    def test_search_classifies_all_v2_match_answers(self):
        cases = [
            (200, "application/json", MATCH, "found"),
            (404, "application/json", {"message": "Subtitle not found"}, "none"),
            (400, "application/json", {"message": "Invalid query"}, "none"),
            (400, "application/json", {"success": False}, "raises"),
            (401, "application/json", {"message": "Unauthorized"}, "raises"),
            (403, "application/json", {"message": "Forbidden"}, "raises"),
            (404, "application/json", "invalid", "raises"),
            (404, "text/plain; charset=UTF-8", "404 Not Found", "raises"),
            (409, "application/json", {"message": "Conflict"}, "raises"),
            (429, "application/json", {"message": "Too Many Requests"}, "raises"),
            (500, "application/json", {"message": "Internal Server Error"}, "raises"),
            (502, "text/html", "<html>Bad Gateway</html>", "raises"),
            (200, "text/html", "<html></html>", "raises"),
            (200, "application/json", [], "raises"),
            (200, "application/json", {"message": "OK"}, "raises"),
            (200, "application/json", {**MATCH, "file_extension": "ass"}, "raises"),
            (200, "application/json", {**MATCH, "subtitle_link": "https://evil.example/sub.srt"}, "raises"),
            (200, "application/json", {**MATCH, "torrent_id": True}, "raises"),
        ]
        for status, content_type, body, outcome in cases:
            with self.subTest(status=status, content_type=content_type, outcome=outcome):
                provider = self.make_provider([(status, content_type, body)])
                if outcome == "raises":
                    with self.assertRaises(self.module.ServiceUnavailable):
                        provider.search(_movie(), [{"alpha3": "spa"}], {})
                else:
                    results = provider.search(_movie(), [{"alpha3": "spa"}], {})
                    self.assertEqual([item["id"] for item in results], ["subtis-247"] if outcome == "found" else [])

    def test_search_sets_release_info_from_api_releases_and_matches_hash_or_imdb(self):
        cases = [
            ({**MATCH, "matched_by": "oshash", "releases": ["1080p WEB FLUX", "720p WEB JFF"]}, "1080p WEB FLUX, 720p WEB JFF", {"hash"}),
            ({**MATCH, "imdb_id": "tt3566834"}, None, {"imdb_id"}),
            ({**MATCH, "imdb_id": "tt0000001"}, None, set()),
        ]
        for match_payload, expected_release, expected_extra in cases:
            with self.subTest(match=match_payload):
                provider = self.make_provider([(200, "application/json", match_payload)])
                video = _movie("/movies/A Minecraft Movie (2025).mp4", imdb_id="tt3566834")
                [candidate] = provider.search(video, [{"alpha3": "spa"}], {})
                self.assertEqual(candidate["release_info"], expected_release)
                matches = set(candidate["matches"])
                self.assertTrue({"title", "year"} <= matches)
                self.assertEqual(matches & {"hash", "imdb_id"}, expected_extra)
                self.assertFalse(candidate["hash_verifiable"])

    def test_release_matches_come_only_from_returned_releases_not_submitted_filename(self):
        video = _movie(
            "Example.2025.1080p.BluRay.x264.AAC-GROUP.mkv",
            title="Example",
            year=2025,
            resolution="1080p",
            source="Blu-ray",
            video_codec="H.264",
            audio_codec="AAC",
            release_group="GROUP",
        )
        # Returned release is incompatible: must NOT claim resolution/source/codec/group from submitted filename.
        mismatched = self.make_provider(
            [(200, "application/json", {**MATCH, "releases": ["Example.2025.720p.WEB.x265.DTS-OTHER"]})]
        )
        [cand_bad] = mismatched.search(video, [{"alpha3": "spa"}], {})
        bad_matches = set(cand_bad["matches"])
        self.assertTrue({"title", "year"} <= bad_matches)
        self.assertEqual(
            bad_matches & {"resolution", "source", "video_codec", "audio_codec", "release_group"},
            set(),
        )

        # Missing/empty releases must also omit unsubstantiated release claims.
        empty_rel = self.make_provider([(200, "application/json", MATCH)])
        [cand_empty] = empty_rel.search(video, [{"alpha3": "spa"}], {})
        self.assertEqual(
            set(cand_empty["matches"]) & {"resolution", "source", "video_codec", "audio_codec", "release_group"},
            set(),
        )

        # Matching returned release awards all substantiated release fields and outscores mismatched release.
        matched = self.make_provider(
            [(200, "application/json", {**MATCH, "releases": ["Example.2025.1080p.Blu-ray.x264.AAC-GROUP"]})]
        )
        [cand_good] = matched.search(video, [{"alpha3": "spa"}], {})
        good_matches = set(cand_good["matches"])
        self.assertTrue(
            {"title", "year", "resolution", "source", "video_codec", "audio_codec", "release_group"} <= good_matches
        )
        self.assertGreater(cand_good["score"], cand_bad["score"])

    def test_search_supports_plain_spanish_and_latino_with_plain_preferred(self):
        latino = {"alpha3": "spa", "alpha2": "es", "country_alpha2": "MX"}
        plain = {"alpha3": "spa", "alpha2": "es"}

        p1 = self.make_provider([(200, "application/json", MATCH)])
        [c1] = p1.search(_movie(), [latino], {})
        self.assertEqual(c1["language"], {"alpha3": "spa", "alpha2": "es", "country_alpha2": "MX", "hi": False, "forced": False})

        p2 = self.make_provider([(200, "application/json", MATCH)])
        [c2] = p2.search(_movie(), [latino, plain], {})
        self.assertEqual(c2["language"], {"alpha3": "spa", "alpha2": "es", "hi": False, "forced": False})
        self.assertEqual(len(p2.http_client.calls), 1)

        p3 = self.make_provider([(200, "application/json", MATCH)])
        [c3] = p3.search(_movie(), [{"alpha2": "es"}], {})
        self.assertEqual(c3["language"], {"alpha3": "spa", "alpha2": "es", "hi": False, "forced": False})

    def test_search_skips_episodes_non_spanish_forced_and_hi(self):
        provider = self.make_provider()
        self.assertEqual(provider.search({**_movie(), "kind": "episode"}, [{"alpha3": "spa"}], {}), [])
        self.assertEqual(provider.search(_movie(), [{"alpha3": "eng"}], {}), [])
        self.assertEqual(provider.search(_movie(), [{"alpha3": "spa", "hi": True}], {}), [])
        self.assertEqual(provider.search(_movie(), [{"alpha3": "spa", "forced": True}], {}), [])
        self.assertEqual(provider.search(_movie(), [], {}), [])
        self.assertEqual(provider.http_client.calls, [])

    def test_search_continues_without_oshash_when_file_shrinks_during_hashing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = os.path.join(tmpdir, NAME)
            with open(video_path, "wb") as handle:
                handle.write(b"0" * 1000)
            provider = self.make_provider([(200, "application/json", MATCH)])
            with mock.patch.object(self.module.os.path, "getsize", return_value=200_000):
                results = provider.search(_movie(video_path), [{"alpha3": "spa"}], {})
        self.assertEqual(len(results), 1)
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(provider.http_client.calls[0]["url"]).query))
        self.assertEqual(params["filename"], NAME)
        self.assertNotIn("oshash", params)

    def test_download_returns_srt_bytes_and_handles_gone_404_silently(self):
        provider = self.make_provider([(200, "application/x-subrip; charset=utf-8", SRT)])
        res = provider.download({"provider": "subtis", "schema": 1, "download_url": LINK, "format": "srt"}, {}, {})
        self.assertEqual(base64.b64decode(res["content_b64"].encode("ascii"), validate=True), SRT)
        self.assertEqual(res["content_sha256"], hashlib.sha256(SRT).hexdigest())
        self.assertEqual(res["content_type"], "application/x-subrip")
        self.assertEqual(res["format"], "srt")
        self.assertFalse(res["empty"])

        gone_provider = self.make_provider([(404, "application/json", {"message": "Gone"})])
        gone = gone_provider.download({"provider": "subtis", "schema": 1, "download_url": LINK}, {}, {})
        self.assertTrue(gone["empty"])
        self.assertEqual(gone["content_b64"], "")

    def test_download_rejects_bad_status_html_wrong_media_type_and_empty_200(self):
        bad_cases = [
            (502, "text/html", "<html>Bad Gateway</html>"),
            (200, "application/x-subrip", "<html></html>"),
            (200, "application/x-subrip", b""),
            (200, "text/html", SRT),
            (200, "text/plain", SRT),
            (200, "application/octet-stream", SRT),
            (302, "text/plain", b""),
        ]
        for status, content_type, body in bad_cases:
            with self.subTest(status=status, content_type=content_type):
                provider = self.make_provider([(status, content_type, body)])
                with self.assertRaises(self.module.ServiceUnavailable):
                    provider.download({"provider": "subtis", "schema": 1, "download_url": LINK}, {}, {})

    def test_download_returns_archives_as_archive_b64_and_validates_payload(self):
        provider = self.make_provider()
        with self.assertRaisesRegex(ValueError, "download_url"):
            provider.download({"provider": "subtis", "schema": 1}, {}, {})
        with self.assertRaisesRegex(ValueError, "provider"):
            provider.download({"provider": "other", "schema": 1, "download_url": LINK}, {}, {})

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("movie.srt", SRT)
        for archive in (buf.getvalue(), b"Rar!\x1a\x07\x00rarbody", b"7z\xbc\xaf\x27\x1c7zbody"):
            p = self.make_provider([(200, "application/octet-stream", archive)])
            res = p.download({"provider": "subtis", "schema": 1, "download_url": LINK}, {}, {})
            self.assertEqual(base64.b64decode(res["archive_b64"]), archive)
            self.assertEqual(res["archive_sha256"], hashlib.sha256(archive).hexdigest())
            self.assertNotIn("content_b64", res)

    def test_http_client_enforces_allowlist_blocks_redirects_closes_http_error_and_caps_reads(self):
        client = self.module.SubtisHttpClient()
        for bad in (
            "file:///etc/passwd",
            "http://api.subt.is/v2/subtitles/match",
            "https://evil.example/sub.srt",
            "https://api.subt.is:8443/v2/subtitles/match",
            "https://user@api.subt.is/v2/subtitles/match",
            "https://proj.supabase.co/storage/v1/object/public/subtitles/a.srt",
        ):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                client.get(bad)

        # Redirect handler must refuse all redirects (returns None so urllib raises HTTPError).
        handler = next(
            h for h in client._opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        req = urllib.request.Request(LINK)
        for code in (301, 302, 303, 307, 308):
            self.assertIsNone(
                handler.redirect_request(req, None, code, "Redirect", {}, "https://example.com/247.srt")
            )

        # HTTPError closes fp and returns status/body without leaking resources.
        closed = []

        class FakeFP(io.BytesIO):
            def close(self):
                closed.append(True)
                super().close()

        err = urllib.error.HTTPError(
            LINK, 404, "Not Found", {"Content-Type": "application/json"}, FakeFP(b'{"message":"Subtitle not found"}')
        )
        with mock.patch.object(client._opener, "open", side_effect=err):
            status, ct, body = client.get(LINK)
        self.assertEqual(status, 404)
        self.assertEqual(ct, "application/json")
        self.assertEqual(body, b'{"message":"Subtitle not found"}')
        self.assertTrue(closed)

        # Network errors and timeouts do not leak filenames into exceptions.
        with mock.patch.object(client._opener, "open", side_effect=TimeoutError(NAME)):
            with self.assertRaises(TimeoutError) as ctx:
                client.get(LINK)
            self.assertNotIn(NAME, str(ctx.exception))
        with mock.patch.object(client._opener, "open", side_effect=urllib.error.URLError(NAME)):
            with self.assertRaises(self.module.ServiceUnavailable) as ctx:
                client.get(LINK)
            self.assertNotIn(NAME, str(ctx.exception))

        # Bounded read check.
        class BigResp:
            status = 200
            headers = {"Content-Type": "application/x-subrip"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                return b"z" * (n if n > 0 else 100)

        with mock.patch.object(client._opener, "open", return_value=BigResp()):
            with self.assertRaisesRegex(ValueError, "size limit"):
                client.get(LINK, max_bytes=16)


if __name__ == "__main__":
    unittest.main()
