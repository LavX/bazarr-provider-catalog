import base64
import hashlib
import importlib.util
import io
import json
import unittest
import zlib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "zimuku"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location("zimuku_provider", PROVIDER_DIR / "provider.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHALLENGE_HTML = (FIXTURE_DIR / "zimuku_challenge.html").read_bytes()
SEARCH_HTML = (FIXTURE_DIR / "zimuku_search_game_of_thrones.html").read_bytes()
EPISODE_HTML = (FIXTURE_DIR / "zimuku_episode_game_of_thrones.html").read_bytes()
DETAIL_HTML = (FIXTURE_DIR / "zimuku_detail_page.html").read_bytes()
DOWNLOAD_HTML = (FIXTURE_DIR / "zimuku_download_page.html").read_bytes()
CURRENT_SEARCH_HTML = """
<div class="item prel clearfix">
  <div class="litpic hidden-xs"><a href="//zimuku.org/subs/59295.html"><img alt="沙丘 Dune 字幕下载"/></a></div>
  <div class="title"><p class="tt clearfix"><a href="//zimuku.org/subs/59295.html"><b>沙丘 Dune (2021)</b></a></p>
  <div class="sublist"><table><tbody>
    <tr class="odd"><td class="first">
      <img alt="&nbsp;简体中文字幕&nbsp;繁體中文字幕&nbsp;English字幕" title="&nbsp;简体中文字幕&nbsp;繁體中文字幕&nbsp;English字幕" src="/images/v2/flag/jollyroger.gif">
      <a href="//zimuku.org/detail/210615.html" title="沙丘.Dune.2021.官方简繁英粵.7z"><b>沙丘.Dune.2021.官方简繁英粵.7z</b></a>
      <span class="label label-info">SRT</span>
    </td></tr>
  </tbody></table></div></div>
</div>
<div class="item prel clearfix">
  <div class="title"><p class="tt clearfix"><a href="//zimuku.org/subs/59400.html"><b>沙丘行星 Planet Dune (2021)</b></a></p>
  <div class="sublist"><table><tbody>
    <tr class="odd"><td class="first">
      <img alt="&nbsp;简体中文字幕" title="&nbsp;简体中文字幕" src="/images/v2/flag/china.gif">
      <a href="//zimuku.org/detail/161440.html" title="沙丘行星.Planet.Dune.2021.1080p.WEB-DL.srt"><b>沙丘行星.Planet.Dune.2021.1080p.WEB-DL.srt</b></a>
      <span class="label label-info">SRT</span>
    </td></tr>
  </tbody></table></div></div>
</div>
""".encode("utf-8")
YUNSUO_CAPTCHA_42168_ZLIB_B64 = (
    "eNrtWd1LU2EYt5uu1JomzCZ+EISBSFAmJkKkQ8TMizALSyO66cabvHFIUxTJsx3P2ZfbWrqGn2VMIVEpneLHprJNneWFinrl39Ev35DDHPXsiHRzDjvwOw/P7zzvec77e5/nvLtftZOVcHzcwZmL8xVODc4LCepj+0DW8QU7/xx7e3uRSOTo6EgB/wRKBuhAyQAdKBlQNPhfNDi/MD/0ZWjv+KDcFs6TM5PeCW8UoNBPswCIz7K7uytlrays0FMBZ2nQzcimPA3WWeoSnAkj3hFiaDjH/FHoMYmUoD+3f+psOimr9X1rMBikBD04OICzlNv5sRM3lKHBR4ZHoI9PjhPfb7FQDP8rpiulQuk9470SroQBCp0553bn4g43xBuMTgkaDAelQQFwybk5StAOZwec08xpLDoALsVBkaJBwweD87PT3G9m4K7xLrg6lw4WSuiFxQWk6yZ/c3R8VN7KIAwKiNjuaKezWmwtKqtK59AxC8Al8yXinIQbnPV9emYBuGy5HFMIdBERQwNMTE0UCUUlxpKxr2My0oUsIVaXu4vOgn++IV9qwcuiCx/OUsst4RaMFA3CLcWcUmuobbA01Al11/hrsFTwFbDQn/eT91OBUFDOlyNv8aYLWUJEzC46i/68pwHc4Cy1IO0xJ8Zp7mPDY7VZbRu0MUutUAvitG863unhHnHnC/nVfPWMb+a8NQh/jVnjGHYwC0C6kE4UwlPhKZzdXjezAFwVr9YYaiga9Af8iKIVtPLqoBTY++3Xxes13TV+v/+8NYgfYjVaG18LrwFw+dz4nF4XIJ83zjegMx0tLi9SNIhGpUFsyOjOcI26ZNTBKKDltKDj3Z23BjEZKrnKk6X1hfXFxuYGhR4IBOAsXZafGJ7s7OwQe9HIVgRPhyydRYMM9H3u0wgael2QrUGsObPzs+iy0B2hX/LN+Yj0UDhU1lWWJ+aBBToAltml5SV6L+rxenKEHNEtPrM8k63BeEvSWTSoMquQJRkjfCA+yBQze4d7mQUgy5SFWkbvRWd9s8gS9HtGDcZVkmRr8J3n3e81ltPKGOFZ6uAJeNvzNseUk25Kj0uDVVyV1NLU05RkSSJqEC33S/6lDA1+m/nGem+9Xc8s9cb6rR9bxDmJETa7mpkFINmaTOxFpQXxIfeQLXd0DV7suXibu41etJAvBEi1pIKOTwDiEp1kTcrms+PV4Mn3oNqkZtETrYlIIIWObxMmYTZmAFzG/Ej5+92gQZYrugY9Y56obp8f4Le3t4l7FExN8WoQAJsDjWKjjKChUAjO0gG32dsODw/j3ZNBQZz6PoVPlf39feLIw+Hw3OIcYzGwtrZGV9Pq6ipjxaxEfwfrG+vygsJZOmaIV9kXVfZFlf8mlP8mFA0qGlRAFPgFroID+A=="
)


def _zip_body():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(".hidden.srt", "ignore")
        archive.writestr("Game.of.Thrones.S01E01.HDTV.XviD-FEVER.cht.ass", "traditional")
        archive.writestr("Game.of.Thrones.S01E01.HDTV.XviD-FEVER.chs&eng.srt", "simplified bilingual")
    return stream.getvalue()


def _mixed_language_zip_body():
    # One CHS, one CHT, one ENG member for the same release, plus a sidecar that must
    # never be picked. This is the shape a Zimuku 简繁英 archive carries.
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("__MACOSX/._Dune.2021.chs.srt", "sidecar")
        archive.writestr("Dune.2021.1080p.WEB-DL.chs.srt", "simplified")
        archive.writestr("Dune.2021.1080p.WEB-DL.cht.srt", "traditional")
        archive.writestr("Dune.2021.1080p.WEB-DL.eng.srt", "english")
    return stream.getvalue()


def _single_language_zip_body():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("Dune.2021.1080p.WEB-DL.chs.srt", "simplified")
        archive.writestr("Dune.2021.1080p.WEB-DL.chs.alt.srt", "simplified alt")
    return stream.getvalue()


def _season_pack_zip_body():
    # Two episodes per language inside one season-pack archive.
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("Show.S01E01.720p.chs.srt", "e01 chs")
        archive.writestr("Show.S01E02.720p.chs.srt", "e02 chs")
        archive.writestr("Show.S01E01.720p.cht.srt", "e01 cht")
        archive.writestr("Show.S01E02.720p.cht.srt", "e02 cht")
    return stream.getvalue()


def _rar_body():
    return b"Rar!\x1a\x07\x00" + b"\x00" * 64


def _7z_body():
    return b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64


class ZimukuParserTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_parse_yunsuo_challenge_extracts_verify_path_and_image(self):
        challenge = self.mod.parse_yunsuo_challenge(CHALLENGE_HTML)

        self.assertEqual(challenge["verify_prefix"], "/search?q=Dune 2021&security_verify_img=")
        self.assertEqual(challenge["image_b64"], "Qk1GQUtFQk1Q")
        self.assertEqual(self.mod.string_to_hex("1234"), "31323334")

    def test_solves_live_yunsuo_bitmap_captcha(self):
        image = zlib.decompress(base64.b64decode(YUNSUO_CAPTCHA_42168_ZLIB_B64))

        self.assertEqual(self.mod.solve_yunsuo_captcha_image(image), "42168")

    def test_yunsuo_templates_are_bundled_separately(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))

        self.assertTrue((PROVIDER_DIR / "yunsuo_templates.py").is_file())
        self.assertIn("yunsuo_templates.py", manifest["files"])

    def test_parse_search_results_filters_requested_episode_season(self):
        rows = self.mod.parse_search_results(SEARCH_HTML, {"kind": "episode", "series": "Game of Thrones", "season": 1, "year": 2011})

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "权力的游戏 Game of Thrones 第一季 (2011)")
        self.assertEqual(rows[0]["year"], 2011)
        self.assertEqual(rows[0]["url"], "https://zimuku.org/detail/game-of-thrones-season-1.html")

    def test_parse_episode_page_expands_language_rows(self):
        rows = self.mod.parse_episode_page(EPISODE_HTML, 2011)

        self.assertEqual([row["language"] for row in rows], ["zho-CN", "zho-TW", "eng"])
        self.assertEqual(rows[0]["release_info"], "Game.of.Thrones.S01E01.HDTV.XviD-FEVER.CHS.CHT")
        self.assertEqual(rows[0]["year"], 2011)
        self.assertEqual(rows[2]["detail_url"], "https://zimuku.org/subtitle/game-of-thrones-s01e01-eng.html")

    def test_parse_current_search_page_subtitle_rows(self):
        rows = self.mod.parse_search_subtitle_rows(CURRENT_SEARCH_HTML, {"kind": "movie", "title": "Dune", "year": 2021})

        self.assertEqual([row["language"] for row in rows], ["zho-TW", "zho-CN", "eng"])
        self.assertEqual(rows[0]["detail_url"], "https://zimuku.org/detail/210615.html")
        self.assertEqual(rows[0]["release_info"], "Dune.2021")
        self.assertEqual(rows[0]["year"], 2021)

    def test_extract_download_returns_select_member_for_zip(self):
        body = _zip_body()

        result = self.mod.extract_download(body, {"filename": "archive.zip", "episode": 1})

        self.assertEqual(base64.b64decode(result["archive_b64"]), body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(body).hexdigest())
        self.assertTrue(result["select_member"])
        self.assertNotIn("member", result)
        self.assertNotIn("episode", result)
        self.assertNotIn("content_b64", result)

    def test_extract_download_returns_select_member_for_rar(self):
        # rar/7z can't be listed worker-side; the host lists them and calls
        # select_archive_member, so the worker still language-pins (no blanket reject).
        body = _rar_body()
        self.assertTrue(self.mod._is_rar_archive(body))

        result = self.mod.extract_download(
            body, {"filename": "archive.rar", "episode": 3, "language": "zho-TW"}
        )

        self.assertTrue(result["select_member"])
        self.assertEqual(base64.b64decode(result["archive_b64"]), body)

    def test_extract_download_returns_select_member_for_7z(self):
        body = _7z_body()
        self.assertTrue(self.mod._is_7z_archive(body))

        result = self.mod.extract_download(
            body, {"filename": "archive.7z", "episode": 5, "language": "eng"}
        )

        self.assertTrue(result["select_member"])

    def test_extract_download_direct_subtitle_body_is_content_mode(self):
        body = b"1\n00:00:01,000 --> 00:00:02,000\nhello\n"

        result = self.mod.extract_download(body, {"filename": "dune.srt"})

        self.assertNotIn("archive_b64", result)
        self.assertEqual(result["format"], "srt")
        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertNotIn("encoding", result)

    def test_extract_download_rejects_empty_body(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"", {"filename": "dune.zip"})
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"   \n", {"filename": "dune.zip"})

    def test_extract_download_rejects_html_error_body(self):
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"<!DOCTYPE html><html><body>error</body></html>", {"filename": "dune.zip"})

    def test_languages_from_row_merges_flag_and_bilingual_text(self):
        # Finding 3: a Chinese flag plus a *.CHS.ENG release must still expose
        # the English/bilingual half.
        row = (
            '<td class="tac lang"><img src="/static/images/china.gif" alt="简体"></td>'
            '<td><a href="/subtitle/x.html">Show.S01E01.CHS.ENG.srt</a></td>'
        )
        languages = self.mod._languages_from_row(row, "Show.S01E01.CHS.ENG.srt")

        self.assertIn("eng", languages)
        self.assertIn("zho-CN", languages)

    def test_languages_from_row_emits_zho_cn_for_simplified(self):
        # Finding 4: simplified rows must be returned for zho-CN requests.
        row = (
            '<td class="tac lang"><img src="/static/images/china.gif" alt="简体"></td>'
            '<td><a href="/subtitle/x.html">Show.S01E01.CHS.srt</a></td>'
        )
        languages = self.mod._languages_from_row(row, "Show.S01E01.CHS.srt")

        self.assertEqual(languages, ["zho-CN"])
        self.assertTrue(self.mod._requested("zho-CN", {"zho-CN"}))
        # A generic zho request must still accept the zho-CN row.
        self.assertTrue(self.mod._requested("zho-CN", {"zho"}))
        # A zho-CN request must not pull in traditional rows.
        self.assertFalse(self.mod._requested("zho-TW", {"zho-CN"}))

    _MIXED = [
        "__MACOSX/._Dune.2021.chs.srt",
        "Dune.2021.1080p.WEB-DL.chs.srt",
        "Dune.2021.1080p.WEB-DL.cht.srt",
        "Dune.2021.1080p.WEB-DL.eng.srt",
    ]
    _PACK = [
        "Show.S01E01.720p.chs.srt",
        "Show.S01E02.720p.chs.srt",
        "Show.S01E01.720p.cht.srt",
        "Show.S01E02.720p.cht.srt",
    ]

    def test_pick_archive_member_pins_requested_language(self):
        # A 简繁英 archive mixes languages the host's episode-only pick cannot tell apart;
        # pin the member matching the requested script.
        self.assertEqual(self.mod._pick_archive_member(self._MIXED, {"language": "zho-TW"}),
                         ("Dune.2021.1080p.WEB-DL.cht.srt", "pin"))
        self.assertEqual(self.mod._pick_archive_member(self._MIXED, {"language": "zho-CN"}),
                         ("Dune.2021.1080p.WEB-DL.chs.srt", "pin"))
        self.assertEqual(self.mod._pick_archive_member(self._MIXED, {"language": "eng"}),
                         ("Dune.2021.1080p.WEB-DL.eng.srt", "pin"))

    def test_pick_archive_member_never_picks_sidecar(self):
        # The __MACOSX/._*.srt sidecar tags as zho-CN by its name but must never win.
        member, decision = self.mod._pick_archive_member(self._MIXED, {"language": "zho-CN"})
        self.assertEqual(decision, "pin")
        self.assertFalse(member.startswith("__MACOSX"))

    def test_pick_archive_member_defers_single_language(self):
        # Nothing to disambiguate: a single-language archive defers to the host episode pick.
        members = ["Dune.2021.1080p.WEB-DL.chs.srt", "Dune.2021.1080p.WEB-DL.chs.alt.srt"]
        self.assertEqual(self.mod._pick_archive_member(members, {"language": "zho-CN", "episode": 1}),
                         (None, "defer"))

    def test_pick_archive_member_rejects_when_requested_language_absent(self):
        # Multilingual pack with no English member for an English request: reject (deferring
        # to the host's episode pick would risk returning a Chinese member).
        self.assertEqual(self.mod._pick_archive_member(self._PACK, {"language": "eng", "episode": 2}),
                         (None, "reject"))

    def test_pick_archive_member_narrows_season_pack_by_episode(self):
        # Within a language, a season pack still needs the requested episode pinned, and the
        # "720" in "720p" must not be misread as an episode marker.
        self.assertEqual(
            self.mod._pick_archive_member(self._PACK, {"language": "zho-CN", "season": 1, "episode": 2}),
            ("Show.S01E02.720p.chs.srt", "pin"),
        )

    def test_pick_archive_member_rejects_when_episode_absent_from_pack(self):
        # Episode markers exist but none matches: pinning the wrong one (or deferring across
        # languages) would be wrong, so reject.
        self.assertEqual(
            self.mod._pick_archive_member(self._PACK, {"language": "zho-CN", "season": 1, "episode": 9}),
            (None, "reject"),
        )

    def test_select_archive_member_op_pins_requested_language(self):
        provider = self.mod.ZimukuProvider()
        members = [
            "Dune.2021.1080p.WEB-DL.chs.srt",
            "Dune.2021.1080p.WEB-DL.cht.srt",
            "Dune.2021.1080p.WEB-DL.eng.srt",
        ]
        result = provider.select_archive_member({"language": "zho-TW"}, {"alpha3": "zho-TW"}, members, {})
        self.assertEqual(result, {"member": "Dune.2021.1080p.WEB-DL.cht.srt", "decision": "pin"})

    def test_file_matches_episode_requires_left_boundary(self):
        # _normalize collapses separators to spaces, so a legitimate SxxExx token is preceded
        # by a space or start-of-string. A glued token (no left delimiter) must not match,
        # mirroring the boundary guard the other archive selectors carry.
        self.assertTrue(self.mod._file_matches_episode("show s01 e02 720p", 1, 2))
        self.assertTrue(self.mod._file_matches_episode("s01e02", 1, 2))
        self.assertFalse(self.mod._file_matches_episode("originals1e02", 1, 2))


class ZimukuProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_solves_yunsuo_challenge_and_returns_requested_language(self):
        provider = self.mod.ZimukuProvider()
        calls = []
        responses = {
            "https://zimuku.org/search?q=Game+of+Thrones.S01": [
                self.mod.HttpResponse(404, CHALLENGE_HTML, {}, "https://zimuku.org/search?q=Game+of+Thrones.S01"),
                self.mod.HttpResponse(200, SEARCH_HTML, {}, "https://zimuku.org/search?q=Game+of+Thrones.S01"),
            ],
            "https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334": [
                self.mod.HttpResponse(302, b"", {"Location": "/search?q=Game+of+Thrones.S01"}, "https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334"),
            ],
            "https://zimuku.org/detail/game-of-thrones-season-1.html": [
                self.mod.HttpResponse(200, EPISODE_HTML, {}, "https://zimuku.org/detail/game-of-thrones-season-1.html"),
            ],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            calls.append(url)
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        provider._solve_yunsuo_image = lambda challenge, config: "1234"
        results = provider.search(
            {"kind": "episode", "series": "Game of Thrones", "season": 1, "episode": 1, "year": 2011, "release_group": "FEVER"},
            [{"alpha3": "zho", "alpha2": "zh"}],
            {"request_delay_ms": 0},
        )

        self.assertIn("https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334", calls)
        cookies = {cookie.name: cookie.value for cookie in provider._cookie_jar}
        self.assertEqual(cookies["srcurl"], self.mod.string_to_hex("https://zimuku.org/search?q=Dune 2021"))
        self.assertEqual({item["provider_payload"]["language"] for item in results}, {"zho-CN", "zho-TW"})
        self.assertTrue(all(item["provider"] == "zimuku" for item in results))
        for item in results:
            self.assertEqual(item["filename"], item["provider_payload"]["filename"])
            self.assertEqual(item["score_without_hash"], item["score"])
            self.assertEqual(item["score_out_of"], 100)
            self.assertIs(item["hash_verifiable"], False)
            self.assertIs(item["hearing_impaired_verifiable"], False)
            self.assertIs(item["hearing_impaired"], False)
        # Episode searches must carry the episode (and season) into the payload so
        # download() can pass episode for host-side member selection.
        self.assertTrue(all(item["provider_payload"]["episode"] == 1 for item in results))
        self.assertTrue(all(item["provider_payload"]["season"] == 1 for item in results))

    def test_search_uses_current_inline_search_rows(self):
        provider = self.mod.ZimukuProvider()
        calls = []
        responses = {
            "https://zimuku.org/search?q=Dune+2021": [
                self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, "https://zimuku.org/search?q=Dune+2021"),
            ],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            calls.append(url)
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [{"alpha3": "zho", "alpha2": "zh"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(calls, ["https://zimuku.org/search?q=Dune+2021"])
        self.assertEqual({item["provider_payload"]["language"] for item in results}, {"zho-CN", "zho-TW"})
        self.assertEqual({item["provider_payload"]["detail_url"] for item in results}, {"https://zimuku.org/detail/210615.html"})
        # Movies carry no episode.
        self.assertTrue(all(item["provider_payload"]["episode"] is None for item in results))

    def test_yunsuo_bypass_allows_multiple_challenge_retries(self):
        provider = self.mod.ZimukuProvider()
        search_url = "https://zimuku.org/search?q=Dune+2021"
        verify_url = "https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334"
        responses = {
            search_url: [self.mod.HttpResponse(404, CHALLENGE_HTML, {}, search_url) for _index in range(5)]
            + [self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, search_url)],
            verify_url: [self.mod.HttpResponse(302, b"", {}, verify_url) for _index in range(5)],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        provider._solve_yunsuo_image = lambda challenge, config: "1234"

        response = provider._bypass_get(search_url, {"request_delay_ms": 0})

        self.assertEqual(response.status, 200)

    def test_yunsuo_bypass_solves_challenge_body_without_404_status(self):
        provider = self.mod.ZimukuProvider()
        search_url = "https://zimuku.org/search?q=Dune+2021"
        verify_url = "https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334"
        responses = {
            search_url: [
                self.mod.HttpResponse(200, CHALLENGE_HTML, {}, search_url),
                self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, search_url),
            ],
            verify_url: [self.mod.HttpResponse(302, b"", {}, verify_url)],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        provider._solve_yunsuo_image = lambda challenge, config: "1234"

        response = provider._bypass_get(search_url, {"request_delay_ms": 0})

        self.assertEqual(response.content, CURRENT_SEARCH_HTML)

    def test_yunsuo_verify_url_uses_challenge_response_host(self):
        provider = self.mod.ZimukuProvider()
        detail_url = "https://zimuku.org/detail/210615.html"
        verify_url = "https://zimuku.org/search?q=Dune%202021&security_verify_img=31323334"
        calls = []
        responses = {
            detail_url: [
                self.mod.HttpResponse(404, CHALLENGE_HTML, {}, detail_url),
                self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, detail_url),
            ],
            verify_url: [self.mod.HttpResponse(302, b"", {}, verify_url)],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            calls.append(url)
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        provider._solve_yunsuo_image = lambda challenge, config: "1234"

        response = provider._bypass_get(detail_url, {"request_delay_ms": 0})

        self.assertEqual(response.status, 200)
        self.assertIn(verify_url, calls)
        cookies = {cookie.name: cookie.value for cookie in provider._cookie_jar}
        self.assertEqual(cookies["srcurl"], self.mod.string_to_hex("https://zimuku.org/search?q=Dune 2021"))

    def test_yunsuo_bypass_generates_coordinate_response_without_image(self):
        provider = self.mod.ZimukuProvider()
        search_url = "https://zimuku.org/search?q=Dune+2021"
        challenge_without_image = CHALLENGE_HTML.replace(
            b'    <img class="verifyimg" alt="verify_img" src="data:image/bmp;base64,Qk1GQUtFQk1Q" />\n',
            b"",
        )
        decoded_codes = []
        responses = {
            search_url: [
                self.mod.HttpResponse(404, challenge_without_image, {}, search_url),
                self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, search_url),
            ],
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url.startswith("https://zimuku.org/search?q=Dune%202021&security_verify_img="):
                hex_code = url.rsplit("=", 1)[1]
                decoded_codes.append(bytes.fromhex(hex_code).decode("ascii"))
                return self.mod.HttpResponse(302, b"", {}, url)
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub

        response = provider._bypass_get(search_url, {"request_delay_ms": 0})

        self.assertEqual(response.status, 200)
        self.assertEqual(len(decoded_codes), 1)
        self.assertRegex(decoded_codes[0], r"^\d{3,4},\d{3,4}$")

    def test_download_follows_detail_and_download_pages(self):
        provider = self.mod.ZimukuProvider()
        zip_body = _zip_body()
        calls = []
        responses = {
            "https://zimuku.org/subtitle/game-of-thrones-s01e01-chs-cht.html": self.mod.HttpResponse(200, DETAIL_HTML, {}, "https://zimuku.org/subtitle/game-of-thrones-s01e01-chs-cht.html"),
            "https://zimuku.org/download/dune-2021.html": self.mod.HttpResponse(200, DOWNLOAD_HTML, {}, "https://zimuku.org/download/dune-2021.html"),
            "https://zimuku.org/download/file/dune-2021.zip": self.mod.HttpResponse(200, zip_body, {"Content-Disposition": "attachment; filename=dune.zip"}, "https://zimuku.org/download/file/dune-2021.zip"),
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, allow_redirects
            calls.append((url, referer))
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get_response = response_stub
        result = provider.download(
            {
                "detail_url": "https://zimuku.org/subtitle/game-of-thrones-s01e01-chs-cht.html",
                "language": "zho-TW",
                "filename": "Game.of.Thrones.S01E01.zip",
                "episode": 1,
            },
            {"alpha3": "zho", "alpha2": "zh", "country": "TW"},
            {"request_delay_ms": 0},
        )

        self.assertEqual(calls[1][1], "https://zimuku.org/subtitle/game-of-thrones-s01e01-chs-cht.html")
        self.assertEqual(calls[2][1], "https://zimuku.org/subtitle/game-of-thrones-s01e01-chs-cht.html")
        # Host-side archive mode: the raw zip bytes are handed back with select_member set.
        # The host lists the members and calls select_archive_member to language-pin; download()
        # never names a member or guesses an episode itself.
        self.assertEqual(base64.b64decode(result["archive_b64"]), zip_body)
        self.assertEqual(result["archive_sha256"], hashlib.sha256(zip_body).hexdigest())
        self.assertIs(result["select_member"], True)
        self.assertNotIn("member", result)
        self.assertNotIn("episode", result)
        self.assertNotIn("content_b64", result)

    def test_search_filters_wrong_episode_rows(self):
        # Finding 5: a season result listing sibling episodes must not offer the
        # wrong-episode subtitle for a single-episode request.
        provider = self.mod.ZimukuProvider()
        search_html = (
            '<div class="item prel clearfix">'
            '<div class="title"><p class="tt clearfix">'
            '<a href="//zimuku.org/subs/1.html"><b>Game of Thrones 第一季 (2011)</b></a></p>'
            '<div class="sublist"><table><tbody>'
            '<tr class="odd"><td class="first">'
            '<img alt="简体" src="/images/v2/flag/china.gif">'
            '<a href="//zimuku.org/detail/e01.html" title="Game.of.Thrones.S01E01.HDTV.chs.srt">'
            '<b>Game.of.Thrones.S01E01.HDTV.chs.srt</b></a></td></tr>'
            '<tr class="even"><td class="first">'
            '<img alt="简体" src="/images/v2/flag/china.gif">'
            '<a href="//zimuku.org/detail/e02.html" title="Game.of.Thrones.S01E02.HDTV.chs.srt">'
            '<b>Game.of.Thrones.S01E02.HDTV.chs.srt</b></a></td></tr>'
            "</tbody></table></div></div></div>"
        ).encode("utf-8")
        search_url = "https://zimuku.org/search?q=Game+of+Thrones.S01"
        responses = {search_url: [self.mod.HttpResponse(200, search_html, {}, search_url)]}

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url not in responses or not responses[url]:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url].pop(0)

        provider._http_get_response = response_stub
        results = provider.search(
            {"kind": "episode", "series": "Game of Thrones", "season": 1, "episode": 1, "year": 2011},
            [{"alpha3": "zho", "alpha2": "zh", "country": "CN"}],
            {"request_delay_ms": 0},
        )

        detail_urls = {item["provider_payload"]["detail_url"] for item in results}
        self.assertEqual(detail_urls, {"https://zimuku.org/detail/e01.html"})

    def test_http_get_response_honors_disabled_redirects(self):
        # Finding 6: the Yunsuo verification request must not follow its 302.
        provider = self.mod.ZimukuProvider()
        used = []

        class FakeResponse:
            status = 302
            headers = {"Location": "/the-subtitle-file"}

            def read(self, size=-1):
                del size
                return b""

            def geturl(self):
                return "https://zimuku.org/verify"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeOpener:
            def __init__(self, name):
                self.name = name

            def open(self, request, timeout=None):
                used.append(self.name)
                return FakeResponse()

        provider._opener = FakeOpener("follow")
        provider._no_redirect_opener = FakeOpener("no-redirect")

        response = provider._http_get_response("https://zimuku.org/verify", allow_redirects=False)

        self.assertEqual(used, ["no-redirect"])
        self.assertEqual(response.status, 302)


class ZimukuAnimeAndArchiveTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_season_from_title_recognizes_chinese_english_and_roman_formats(self):
        cases = [
            ("示例番剧 第三季 サンプル番組 3 (2024)", 3),
            ("示例番剧 第二季 サンプル番組 2期 (2022)", 2),
            ("示例番剧 第二期 (2022)", 2),
            ("示例番剧 第十二季 (2020)", 12),
            ("示例番剧 サンプル番組 2期 (2022)", 2),
            ("示例番剧 第四季 サンプル番組 Season 4 (2025)", 4),
            ("示例番剧 S5 (2025)", 5),
            ("示例番剧 Ⅲ サンプル番組 III (2022)", 3),
            ("示例番剧 サンプル番組 III (2022)", 3),
            ("示例剧 第六季 Example Show Season 6 (2022)", 6),
            ("示例番剧 サンプル番組 (2016)", None),
            ("示例番剧 OVA2 サンプル番組 (2019)", None),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(self.mod._season_from_title(title), expected)

    def test_episodes_in_name_parses_packs_fansub_and_standard_markers(self):
        cases = [
            ("[Group][示例番剧 第三季][01-11TV全集+特典映像][1080P][BDRip][HEVC-10bit][简繁中文字幕]", set(range(1, 12))),
            ("示例番剧第四季特效字幕[Group] Sample Bangumi S4 [01-12][WebRip 1080p HEVC-10bit AAC].zip", set(range(1, 13))),
            ("[Group][示例番剧][11][1080P][BDRip].sc.ass", {11}),
            ("[Group] Example Show 100 III - 05 [WebRip 1080p].ass", {5}),
            ("Example.Show.S03E04.1080p.srt", {4}),
            ("Example.Show.S03E04-E05.1080p.srt", {4, 5}),
            ("示例番剧 第05集.ass", {5}),
            ("[Group] Example Show 100 Special [1080p].ass", set()),
            ("Example.Show.2016-2018.x264-5.1.srt", set()),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(self.mod._episodes_in_name(name), expected)

    def test_anime_bare_title_retry_season_pack_and_stop_on_match(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"

        def result_item(href, title):
            return f'<div class="item"><p class="tt clearfix"><a href="{href}"><b>{title}</b></a></p></div>'

        pages = {
            f"{base}/search?q=Example+Show": result_item("/subs/2", "示例番剧 第二季 サンプル番組 2期 (2018)"),
            f"{base}/search?q=%E3%82%B5%E3%83%B3%E3%83%97%E3%83%AB%E7%95%AA%E7%B5%84": (
                result_item("/subs/1", "示例番剧 サンプル番組 (2016)")
                + result_item("/subs/3", "示例番剧 第三季 サンプル番組 3 (2024)")
            ),
            f"{base}/subs/3": (
                '<table><tbody><tr><td><a href="/detail/3.html">'
                '[Group][示例番剧 第三季][01-12][1080P][简繁中文字幕].zip</a></td>'
                '<td class="tac lang"><img src="/china.png"><img src="/hongkong.png"></td>'
                '</tr><tr><td><a href="/detail/4.html">[Group] 示例番剧 特别篇 [1080P].ass</a></td>'
                '<td class="tac lang"><img src="/china.png"></td></tr></tbody></table>'
            ),
        }
        searched_urls = []

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if "/search?q=" in url:
                searched_urls.append(url)
            body = pages.get(url, "<html></html>").encode("utf-8")
            return self.mod.HttpResponse(200, body, {}, url)

        provider._http_get_response = response_stub
        video = {
            "kind": "episode",
            "series": "Example Show",
            "season": 3,
            "episode": 11,
            "alternative_series": ["サンプル番組", "Unused Alias"],
        }
        results = provider.search(
            video,
            [{"alpha3": "zho", "alpha2": "zh"}, {"alpha3": "zho", "alpha2": "zh", "country": "TW"}],
            {"request_delay_ms": 0},
        )

        # ".S03" finds nothing for either title, bare titles are retried, and
        # searching stops once the matching show is found (never querying Unused Alias).
        self.assertEqual(
            searched_urls,
            [
                f"{base}/search?q=Example+Show.S03",
                f"{base}/search?q=Example+Show",
                f"{base}/search?q=%E3%82%B5%E3%83%B3%E3%83%97%E3%83%AB%E7%95%AA%E7%B5%84.S03",
                f"{base}/search?q=%E3%82%B5%E3%83%B3%E3%83%97%E3%83%AB%E7%95%AA%E7%B5%84",
            ],
        )
        pack = [item for item in results if item["provider_payload"]["detail_url"].endswith("/detail/3.html")]
        self.assertEqual({item["provider_payload"]["language"] for item in pack}, {"zho-CN", "zho-TW"})
        for item in pack:
            self.assertTrue({"series", "season", "episode"}.issubset(item["matches"]))
            self.assertEqual(item["score"], 100)
            self.assertTrue(item["provider_payload"]["mixed_chinese"])

        special = [item for item in results if item["provider_payload"]["detail_url"].endswith("/detail/4.html")]
        self.assertEqual(len(special), 1)
        self.assertNotIn("episode", special[0]["matches"])
        self.assertLess(special[0]["score"], 100)

        # Verify archive member selection for the anime season pack with sc/tc labels.
        pack_members = [
            "[Group][示例番剧][10][1080P].sc.ass",
            "[Group][示例番剧][10][1080P].tc.ass",
            "[Group][示例番剧][11][1080P].sc.ass",
            "[Group][示例番剧][11][1080P].tc.ass",
        ]
        by_lang = {item["provider_payload"]["language"]: item["provider_payload"] for item in pack}
        self.assertEqual(
            provider.select_archive_member(by_lang["zho-CN"], {"alpha3": "zho"}, pack_members, {}),
            {"member": "[Group][示例番剧][11][1080P].sc.ass", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(by_lang["zho-TW"], {"alpha3": "zho", "country": "TW"}, pack_members, {}),
            {"member": "[Group][示例番剧][11][1080P].tc.ass", "decision": "pin"},
        )

    def test_search_does_not_stop_on_unrelated_entry_title(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        pages = {
            f"{base}/search?q=Example+Show.S02": (
                '<div class="item"><p class="tt clearfix">'
                '<a href="/subs/99"><b>无关剧集 第二季 Unrelated Show (2023)</b></a></p></div>'
            ),
            f"{base}/subs/99": (
                '<table><tbody><tr><td><a href="/detail/99.html">Unrelated.Show.S02E01.chs.srt</a></td>'
                '<td class="tac lang"><img src="/china.png"></td></tr></tbody></table>'
            ),
            f"{base}/search?q=%E3%82%B5%E3%83%B3%E3%83%97%E3%83%AB%E7%95%AA%E7%B5%84": (
                '<div class="item"><p class="tt clearfix">'
                '<a href="/subs/2"><b>示例番剧 サンプル番組 2期 (2023)</b></a></p></div>'
            ),
            f"{base}/subs/2": (
                '<table><tbody><tr><td><a href="/detail/20.html">[Group][示例番剧][01-12][1080P].zip</a></td>'
                '<td class="tac lang"><img src="/china.png"></td></tr></tbody></table>'
            ),
        }
        searched = []

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if "/search?q=" in url:
                searched.append(url)
            return self.mod.HttpResponse(200, pages.get(url, "<html></html>").encode("utf-8"), {}, url)

        provider._http_get_response = response_stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "Example Show",
                "season": 2,
                "episode": 1,
                "alternative_series": ["サンプル番組", "Third Alias"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        # Continues past unrelated result under Example Show, stops after matching second alias.
        self.assertEqual(len(searched), 3)
        self.assertTrue(any(item["provider_payload"]["detail_url"].endswith("/detail/20.html") for item in results))
        self.assertEqual(results[0]["provider_payload"]["detail_url"], f"{base}/detail/20.html")

    def test_anime_season_pack_without_requested_episode_rejects(self):
        members = [
            "[Group][示例番剧][10][1080P].sc.ass",
            "[Group][示例番剧][10][1080P].tc.ass",
            "[Group][示例番剧][11][1080P].sc.ass",
            "[Group][示例番剧][11][1080P].tc.ass",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN", "season": 3, "episode": 12}),
            (None, "reject"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN", "season": 3, "episode": 10}),
            ("[Group][示例番剧][10][1080P].sc.ass", "pin"),
        )

    def test_single_unnumbered_member_kept_for_episode_search(self):
        self.assertEqual(
            self.mod._pick_archive_member(["Example.Show.chs.srt"], {"language": "zho-CN", "season": 1, "episode": 4}),
            ("Example.Show.chs.srt", "pin"),
        )

    def test_archive_member_preserves_parent_directory_season_for_seasonless_filenames(self):
        members = [
            "Season 1/Show - 01.chs.srt",
            "Season 1/Show - 01.cht.srt",
            "Season 2/Show - 01.chs.srt",
            "Season 2/Show - 01.cht.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN", "season": 2, "episode": 1}),
            ("Season 2/Show - 01.chs.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-TW", "season": 2, "episode": 1}),
            ("Season 2/Show - 01.cht.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN", "season": 3, "episode": 1}),
            (None, "reject"),
        )

        cn_members = [
            "第一季/第01集.chs.srt",
            "第二季/第01集.chs.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(cn_members, {"language": "zho-CN", "season": 2, "episode": 1}),
            ("第二季/第01集.chs.srt", "pin"),
        )

        nested_members = [
            "Show S01-S02/Season 1/Show - 01.chs.srt",
            "Show S01-S02/Season 2/Show - 01.chs.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(nested_members, {"language": "zho-CN", "season": 2, "episode": 1}),
            ("Show S01-S02/Season 2/Show - 01.chs.srt", "pin"),
        )

    def test_chinese_variant_selection_respects_requested_variant_regardless_of_order(self):
        for reverse in (False, True):
            members = ["Movie.chs.srt", "Movie.cht.srt"]
            if reverse:
                members.reverse()
            with self.subTest(reverse=reverse):
                self.assertEqual(
                    self.mod._pick_archive_member(members, {"language": "zho"}),
                    ("Movie.chs.srt", "pin"),
                )
                self.assertEqual(
                    self.mod._pick_archive_member(members, {"language": "zho-CN"}),
                    ("Movie.chs.srt", "pin"),
                )
                self.assertEqual(
                    self.mod._pick_archive_member(members, {"language": "zho-TW"}),
                    ("Movie.cht.srt", "pin"),
                )

    def test_chinese_variant_never_substitutes_known_opposite(self):
        for name in ("Movie.chs.eng.srt", "Movie.简英.srt", "Movie.zh-Hans.srt", "Movie.sc.ass"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.mod._pick_archive_member([name], {"language": "zho-TW"}),
                    (None, "reject"),
                )
        for name in ("Movie.cht.eng.srt", "Movie.繁英.srt", "Movie.zh-Hant.srt", "Movie.tc.ass"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.mod._pick_archive_member([name], {"language": "zho-CN"}),
                    (None, "reject"),
                )

    def test_chinese_variant_requested_wins_over_bilingual_bonus(self):
        members = ["Movie.简英.srt", "Movie.繁體.srt"]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-TW"}),
            ("Movie.繁體.srt", "pin"),
        )

    def test_chinese_variant_recognizes_traditional_and_simplified_labels(self):
        trad_names = [
            "Movie.CHT.srt",
            "Movie.zh-Hant.srt",
            "Movie.zh-TW.srt",
            "Movie.BIG5.srt",
            "Movie.繁體.srt",
            "Movie.繁英.srt",
            "Movie.tc.ass",
            "繁中/Movie.srt",
            "Movie." + "繁体".encode("gbk").decode("cp437") + ".srt",
        ]
        for name in trad_names:
            with self.subTest(trad=name):
                self.assertEqual(
                    self.mod._pick_archive_member(["Movie.CHS.srt", name], {"language": "zho-TW"}),
                    (name, "pin"),
                )

        simp_names = [
            "Movie.CHS.srt",
            "Movie.zh-Hans.srt",
            "Movie.GB2312.srt",
            "Movie.簡體.srt",
            "Movie.sc.ass",
            "简中/Movie.srt",
        ]
        for name in simp_names:
            with self.subTest(simp=name):
                self.assertEqual(
                    self.mod._pick_archive_member(["Movie.CHT.srt", name], {"language": "zho-CN"}),
                    (name, "pin"),
                )

    def test_chinese_variant_ambiguity_rules(self):
        # Single-variant archive with unlabelled member keeps compatibility when mixed_chinese is False,
        # and rejects when mixed_chinese is True.
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.zh-en.srt"], {"language": "zho-TW", "mixed_chinese": False}),
            ("Movie.zh-en.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.zh-en.srt"], {"language": "zho-TW", "mixed_chinese": True}),
            (None, "reject"),
        )
        # Unlabelled member next to an explicit opposite is ambiguous.
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.chs.srt", "Movie.zh-en.srt"], {"language": "zho-TW"}),
            (None, "reject"),
        )
        # Conflicting labels on a single member are ambiguous.
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.chs.cht.srt"], {"language": "zho-TW"}),
            (None, "reject"),
        )
        # Word boundary prevents matching "cht" inside "Licht".
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.Licht.srt", "Movie.cht.srt"], {"language": "zho-TW"}),
            ("Movie.cht.srt", "pin"),
        )

    def test_archive_excludes_txt_instruction_files(self):
        members = [
            "ass为特效字幕.txt",
            "srt无特效.txt",
            "Test.Movie.2026.2160p.zh-en.srt",
            "Test.Movie.2026.2160p.typeset.ass",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN"}),
            ("Test.Movie.2026.2160p.zh-en.srt", "pin"),
        )
        # Archive with only .txt instruction files must be rejected, never deferred.
        self.assertEqual(
            self.mod._pick_archive_member(["ass为特效字幕.txt", "readme.txt"], {"language": "zho-CN"}),
            (None, "reject"),
        )
        # A .txt file with a matching language tag must still be excluded in favor of real subtitles.
        self.assertEqual(
            self.mod._pick_archive_member(["readme.chs.txt", "Movie.chs.srt"], {"language": "zho-CN"}),
            ("Movie.chs.srt", "pin"),
        )

    def test_base_url_and_protocol_relative_download_links(self):
        self.assertEqual(self.mod.BASE_URL, "https://zimuku.org")
        self.assertEqual(self.mod.SEARCH_URL, "https://zimuku.org/search")

        provider = self.mod.ZimukuProvider()
        srt_body = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n"
        detail_html = b'<html><a id="down1" href="//zimuku.org/dld/99.html">Download</a></html>'
        down_html = b'<html><a rel="nofollow" href="//dld.zimuku.org/file/99.srt">Direct</a></html>'
        calls = []
        responses = {
            "https://zimuku.org/detail/99.html": self.mod.HttpResponse(200, detail_html, {}, "https://zimuku.org/detail/99.html"),
            "https://zimuku.org/dld/99.html": self.mod.HttpResponse(200, down_html, {}, "https://zimuku.org/dld/99.html"),
            "https://dld.zimuku.org/file/99.srt": self.mod.HttpResponse(
                200, srt_body, {"Content-Disposition": 'attachment; filename="movie.srt"'}, "https://dld.zimuku.org/file/99.srt"
            ),
        }

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            calls.append(url)
            if url not in responses:
                raise AssertionError(f"unexpected URL: {url}")
            return responses[url]

        provider._http_get_response = response_stub
        result = provider.download(
            {"detail_url": "//zimuku.org/detail/99.html", "language": "zho-CN"},
            {"alpha3": "zho", "country": "CN"},
            {"request_delay_ms": 0},
        )

        self.assertEqual(
            calls,
            [
                "https://zimuku.org/detail/99.html",
                "https://zimuku.org/dld/99.html",
                "https://dld.zimuku.org/file/99.srt",
            ],
        )
        self.assertEqual(base64.b64decode(result["content_b64"]), srt_body)

    def test_sup_only_rows_are_skipped_and_pgs_payloads_rejected(self):
        episode_html = (
            "<table><tbody>"
            '<tr><td><a href="/detail/1.html">Movie.2026.BluRay.zip</a>'
            '<span class="label label-info">SUP</span></td>'
            '<td class="tac lang"><img src="/china.png"></td></tr>'
            '<tr><td><a href="/detail/2.html">Movie.2026.BluRay.sup.zip</a></td>'
            '<td class="tac lang"><img src="/china.png"></td></tr>'
            '<tr><td><a href="/detail/3.html">Movie.2026.BluRay.srt.sup.zip</a></td>'
            '<td class="tac lang"><img src="/china.png"></td></tr>'
            '<tr><td><a href="/detail/4.html">Movie.2026.Super.BluRay.srt</a>'
            '<span class="label label-info">SRT</span></td>'
            '<td class="tac lang"><img src="/china.png"></td></tr>'
            "</tbody></table>"
        ).encode("utf-8")
        rows = self.mod.parse_episode_page(episode_html, 2026)
        self.assertEqual(
            [row["detail_url"] for row in rows],
            ["https://zimuku.org/detail/3.html", "https://zimuku.org/detail/4.html"],
        )

        # Inline search rows also skip SUP-only listings.
        inline_html = (
            '<div class="item"><p class="tt clearfix"><a href="/subs/1.html"><b>Dune (2021)</b></a></p>'
            '<div class="sublist"><table><tbody>'
            '<tr><td><img src="/china.png"><a href="/detail/10.html" title="Dune.2021.BluRay.zip">'
            '<b>Dune.2021.BluRay.zip</b></a><span class="label label-info">SUP</span></td></tr>'
            '<tr><td><img src="/china.png"><a href="/detail/11.html" title="Dune.2021.BluRay.srt">'
            '<b>Dune.2021.BluRay.srt</b></a><span class="label label-info">SRT</span></td></tr>'
            "</tbody></table></div></div>"
        ).encode("utf-8")
        inline_rows = self.mod.parse_search_subtitle_rows(inline_html, {"kind": "movie", "title": "Dune", "year": 2021})
        self.assertEqual([row["detail_url"] for row in inline_rows], ["https://zimuku.org/detail/11.html"])

        # Direct PGS/SUP binary responses and SUP-only archives are rejected.
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"PG\x00\x01\x02\x03", {"filename": "movie.srt"})
        with self.assertRaises(ValueError):
            self.mod.extract_download(b"raw bitmap", {"filename": "movie.sup"})
        self.assertEqual(
            self.mod._pick_archive_member(["Movie.2026.chs.sup", "Movie.2026.cht.sup"], {"language": "zho-CN"}),
            (None, "reject"),
        )

    def test_cp437_gbk_archive_member_names_and_parent_directories(self):
        gbk_simp_dir = "简体".encode("gbk").decode("cp437") + "/Movie.2026.srt"
        gbk_trad_dir = "繁体".encode("gbk").decode("cp437") + "/Movie.2026.srt"
        self.assertEqual(
            self.mod._pick_archive_member([gbk_simp_dir, gbk_trad_dir], {"language": "zho-CN"}),
            (gbk_simp_dir, "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member([gbk_simp_dir, gbk_trad_dir], {"language": "zho-TW"}),
            (gbk_trad_dir, "pin"),
        )

        # Parent directories using Unicode names ("简体/", "繁体/") also disambiguate.
        self.assertEqual(
            self.mod._pick_archive_member(["简体/Movie.srt", "繁体/Movie.srt"], {"language": "zho-CN"}),
            ("简体/Movie.srt", "pin"),
        )
        self.assertEqual(
            self.mod._pick_archive_member(["简体/Movie.srt", "繁体/Movie.srt"], {"language": "zho-TW"}),
            ("繁体/Movie.srt", "pin"),
        )

        # CP437-GBK bilingual marker ("中英") outscores plain member within the same variant.
        gbk_bilingual = "Movie." + "简英".encode("gbk").decode("cp437") + ".srt"
        gbk_plain = "Movie." + "简体".encode("gbk").decode("cp437") + ".srt"
        self.assertEqual(
            self.mod._pick_archive_member([gbk_plain, gbk_bilingual], {"language": "zho-CN"}),
            (gbk_bilingual, "pin"),
        )

    def test_host_country_alpha2_language_abi_in_search_and_archive_selection(self):
        provider = self.mod.ZimukuProvider()
        search_url = "https://zimuku.org/search?q=Dune+2021"

        def response_stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url != search_url:
                raise AssertionError(f"unexpected URL: {url}")
            return self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, search_url)

        provider._http_get_response = response_stub
        movie = {"kind": "movie", "title": "Dune", "year": 2021}

        # Traditional Chinese request via host country_alpha2="TW".
        tw_req = [{"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"}]
        tw_results = provider.search(movie, tw_req, {"request_delay_ms": 0})
        self.assertEqual(len(tw_results), 1)
        self.assertEqual(tw_results[0]["language"].get("country_alpha2"), "TW")
        self.assertEqual(tw_results[0]["provider_payload"]["language"], "zho-TW")

        # Plain Simplified Chinese request via host country_alpha2=None: zho-CN row emits
        # plain {"alpha3": "zho", "alpha2": "zh"} (no country_alpha2) while keeping
        # provider_payload["language"] == "zho-CN" for strict archive selection.
        plain_req = [{"alpha3": "zho", "alpha2": "zh", "country_alpha2": None}]
        plain_results = provider.search(movie, plain_req, {"request_delay_ms": 0})
        by_payload_lang = {item["provider_payload"]["language"]: item for item in plain_results}
        self.assertIn("zho-CN", by_payload_lang)
        self.assertIn("zho-TW", by_payload_lang)
        self.assertIsNone(by_payload_lang["zho-CN"]["language"].get("country_alpha2"))
        self.assertEqual(by_payload_lang["zho-TW"]["language"].get("country_alpha2"), "TW")

        # Explicit zho-CN request emits country_alpha2="CN".
        cn_req = [{"alpha3": "zho", "alpha2": "zh", "country_alpha2": "CN"}]
        cn_results = provider.search(movie, cn_req, {"request_delay_ms": 0})
        self.assertEqual(len(cn_results), 1)
        self.assertEqual(cn_results[0]["language"].get("country_alpha2"), "CN")
        self.assertEqual(cn_results[0]["provider_payload"]["language"], "zho-CN")

        # select_archive_member and _requested_chinese_variant respect country_alpha2.
        members = ["Dune.2021.chs.srt", "Dune.2021.cht.srt"]
        self.assertEqual(
            self.mod._requested_chinese_variant({"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"}),
            "cht",
        )
        self.assertEqual(
            self.mod._requested_chinese_variant({"alpha3": "zho", "alpha2": "zh", "country_alpha2": None}),
            "chs",
        )
        self.assertEqual(
            provider.select_archive_member({}, {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"}, members, {}),
            {"member": "Dune.2021.cht.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member({}, {"alpha3": "zho", "alpha2": "zh", "country_alpha2": None}, members, {}),
            {"member": "Dune.2021.chs.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                by_payload_lang["zho-CN"]["provider_payload"],
                {"alpha3": "zho", "alpha2": "zh", "country_alpha2": None},
                members,
                {},
            ),
            {"member": "Dune.2021.chs.srt", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                tw_results[0]["provider_payload"],
                {"alpha3": "zho", "alpha2": "zh", "country_alpha2": "TW"},
                members,
                {},
            ),
            {"member": "Dune.2021.cht.srt", "decision": "pin"},
        )


class ZimukuAntiCaptchaCooldownTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.mod._solve_cooldowns.clear()

    def tearDown(self):
        self.mod._solve_cooldowns.clear()

    def _unsolvable_challenge_html(self):
        # Valid HTML challenge with an image the local template solver cannot decode.
        return CHALLENGE_HTML

    def test_solve_cooldown_expires_and_clears_on_success(self):
        now = [1000.0]
        cooldown = self.mod.SolveCooldown(cooldown_seconds=100, clock=lambda: now[0])

        self.assertTrue(cooldown.is_available())
        cooldown.report_failure()
        self.assertFalse(cooldown.is_available())
        now[0] += 99
        self.assertFalse(cooldown.is_available())
        now[0] += 1
        self.assertTrue(cooldown.is_available())

        cooldown.report_failure()
        self.assertFalse(cooldown.is_available())
        cooldown.report_success()
        self.assertTrue(cooldown.is_available())

    def test_yunsuo_bypass_makes_at_most_one_paid_attempt_per_call(self):
        provider = self.mod.ZimukuProvider()
        url = "https://zimuku.org/search?q=Dune+2021"
        solver_url = "https://solver.example/solve"
        http_calls = []
        solver_calls = []

        def response_stub(req_url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if req_url == url:
                http_calls.append(req_url)
                return self.mod.HttpResponse(404, self._unsolvable_challenge_html(), {}, url)
            return self.mod.HttpResponse(302, b"", {}, req_url)

        def solver_stub(req_url, method="GET", data=None, headers=None, timeout=30):
            del method, data, headers, timeout
            solver_calls.append(req_url)
            return json.dumps({"response": ""}).encode("utf-8")

        provider._http_get_response = response_stub
        provider._raw_request = solver_stub

        with self.assertRaises(RuntimeError):
            provider._bypass_get(url, {"captcha_solver_url": solver_url})

        self.assertEqual(len(http_calls), self.mod.YUNSUO_MAX_VERIFY_ATTEMPTS)
        self.assertEqual(len(solver_calls), 1)
        self.assertFalse(self.mod.get_solve_cooldown(solver_url).is_available())

    def test_rejected_paid_answer_pauses_shared_cooldown_across_instances(self):
        url = "https://zimuku.org/search?q=Dune+2021"
        solver_url = "https://solver.example/shared"
        other_solver_url = "https://solver.example/other"
        answers = ["11111", "22222"]
        solver_calls = []

        def make_provider():
            provider = self.mod.ZimukuProvider()

            def response_stub(req_url, timeout=30, referer=None, allow_redirects=True):
                del timeout, referer, allow_redirects
                if req_url == url:
                    return self.mod.HttpResponse(404, self._unsolvable_challenge_html(), {}, url)
                return self.mod.HttpResponse(302, b"", {}, req_url)

            def solver_stub(req_url, method="GET", data=None, headers=None, timeout=30):
                del method, data, headers, timeout
                solver_calls.append(req_url)
                token = answers.pop(0) if answers else ""
                return json.dumps({"response": token}).encode("utf-8")

            provider._http_get_response = response_stub
            provider._raw_request = solver_stub
            return provider

        # First call gets a paid answer, server rejects it with another challenge -> cooldown starts.
        with self.assertRaises(RuntimeError):
            make_provider()._bypass_get(url, {"captcha_solver_url": solver_url})
        self.assertEqual(solver_calls, [solver_url])
        self.assertFalse(self.mod.get_solve_cooldown(solver_url).is_available())

        # Second call on a fresh provider instance must not call the same paid solver during cooldown.
        with self.assertRaises(RuntimeError):
            make_provider()._bypass_get(url, {"captcha_solver_url": solver_url})
        self.assertEqual(solver_calls, [solver_url])

        # A distinct solver endpoint has its own independent cooldown.
        self.assertTrue(self.mod.get_solve_cooldown(other_solver_url).is_available())

    def test_accepted_paid_answer_does_not_pause_paid_solving(self):
        provider = self.mod.ZimukuProvider()
        url = "https://zimuku.org/search?q=Dune+2021"
        solver_url = "https://solver.example/accept"
        responses = [
            self.mod.HttpResponse(404, self._unsolvable_challenge_html(), {}, url),
            self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, url),
        ]
        solver_calls = []

        def response_stub(req_url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if req_url == url:
                return responses.pop(0)
            return self.mod.HttpResponse(302, b"", {}, req_url)

        def solver_stub(req_url, method="GET", data=None, headers=None, timeout=30):
            del method, data, headers, timeout
            solver_calls.append(req_url)
            return json.dumps({"response": "11111"}).encode("utf-8")

        provider._http_get_response = response_stub
        provider._raw_request = solver_stub

        result = provider._bypass_get(url, {"captcha_solver_url": solver_url})

        self.assertEqual(result.status, 200)
        self.assertEqual(solver_calls, [solver_url])
        self.assertTrue(self.mod.get_solve_cooldown(solver_url).is_available())

    def test_local_template_solver_still_bypasses_external_solver(self):
        provider = self.mod.ZimukuProvider()
        url = "https://zimuku.org/search?q=Dune+2021"
        solver_url = "https://solver.example/unused"
        live_bmp = zlib.decompress(base64.b64decode(YUNSUO_CAPTCHA_42168_ZLIB_B64))
        live_b64 = base64.b64encode(live_bmp).decode("ascii").encode("ascii")
        live_challenge = CHALLENGE_HTML.replace(b"Qk1GQUtFQk1Q", live_b64)
        responses = [
            self.mod.HttpResponse(404, live_challenge, {}, url),
            self.mod.HttpResponse(200, CURRENT_SEARCH_HTML, {}, url),
        ]
        solver_calls = []
        verified = []

        def response_stub(req_url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if req_url == url:
                return responses.pop(0)
            verified.append(req_url)
            return self.mod.HttpResponse(302, b"", {}, req_url)

        def solver_stub(req_url, method="GET", data=None, headers=None, timeout=30):
            del method, data, headers, timeout
            solver_calls.append(req_url)
            return json.dumps({"response": "99999"}).encode("utf-8")

        provider._http_get_response = response_stub
        provider._raw_request = solver_stub

        result = provider._bypass_get(url, {"captcha_solver_url": solver_url})

        self.assertEqual(result.status, 200)
        self.assertEqual(solver_calls, [])
        self.assertEqual(len(verified), 1)
        self.assertTrue(verified[0].endswith(self.mod.string_to_hex("42168")))


class ZimukuCrossTitleMergeTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    @staticmethod
    def _inline_item(entry_title, rows):
        tr_html = "".join(
            f'<tr><td><a href="{href}" title="{name}">{name}</a></td>'
            f'<td class="tac lang"><img src="/china.png" alt="简体中文字幕"></td></tr>'
            for href, name in rows
        )
        return (
            f'<div class="item"><p class="tt clearfix"><a href="/subs/1"><b>{entry_title}</b></a></p>'
            f"<table><tbody>{tr_html}</tbody></table></div>"
        ).encode("utf-8")

    def test_merges_primary_and_complementary_latin_alternative_with_dedup_and_match_credit(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        cn_url = f"{base}/search?q=%E6%97%A0%E9%97%B4%E9%81%93+2002"
        en_url = f"{base}/search?q=Infernal+Affairs+2002"
        pages = {
            cn_url: self._inline_item(
                "无间道 (2002)",
                [
                    ("/detail/101.html", "无间道.2002.1080p.chs.srt"),
                    ("/detail/102.html", "无间道.2002.中文字幕.srt"),
                ],
            ),
            en_url: self._inline_item(
                "Infernal Affairs (2002)",
                [
                    ("/detail/101.html", "Infernal.Affairs.2002.1080p.BluRay.chs.srt"),
                    ("/detail/103.html", "Infernal.Affairs.2002.1080p.BluRay.x264.chs.srt"),
                ],
            ),
        }
        searched = []

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            searched.append(url)
            if url not in pages:
                raise AssertionError(f"unexpected search URL: {url}")
            return self.mod.HttpResponse(200, pages[url], {}, url)

        provider._http_get_response = stub
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "source": "Blu-ray",
                "alternative_titles": ["無間道", "Infernal Affairs", "Mou gaan dou"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        # Prioritizes Latin alternative over Traditional Chinese and strictly caps at 2 title searches.
        self.assertEqual(searched, [cn_url, en_url])
        by_url = {item["provider_payload"]["detail_url"]: item for item in results}
        self.assertEqual(
            set(by_url),
            {f"{base}/detail/101.html", f"{base}/detail/102.html", f"{base}/detail/103.html"},
        )
        # Overlap keeps the richer metadata including source match.
        self.assertIn("source", by_url[f"{base}/detail/101.html"]["matches"])
        for item in by_url.values():
            self.assertIn("title", item["matches"])
            self.assertIn("year", item["matches"])
            self.assertEqual(item["score"], 90)

    def test_ascii_primary_prioritizes_non_ascii_alternative(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        en_url = f"{base}/search?q=Infernal+Affairs+2002"
        cn_url = f"{base}/search?q=%E6%97%A0%E9%97%B4%E9%81%93+2002"
        pages = {
            en_url: self._inline_item("Infernal Affairs (2002)", [("/detail/111.html", "Infernal.Affairs.2002.chs.srt")]),
            cn_url: self._inline_item("无间道 (2002)", [("/detail/112.html", "无间道.2002.chs.srt")]),
        }
        searched = []

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            searched.append(url)
            return self.mod.HttpResponse(200, pages[url], {}, url)

        provider._http_get_response = stub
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

        self.assertEqual(searched, [en_url, cn_url])
        self.assertEqual(len(results), 2)

    def test_preserves_primary_results_when_complementary_search_rate_limits(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        cn_url = f"{base}/search?q=%E6%97%A0%E9%97%B4%E9%81%93+2002"
        en_url = f"{base}/search?q=Infernal+Affairs+2002"
        cn_html = self._inline_item("无间道 (2002)", [("/detail/201.html", "无间道.2002.chs.srt")])

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if url == cn_url:
                return self.mod.HttpResponse(200, cn_html, {}, url)
            if url == en_url:
                return self.mod.HttpResponse(429, b"rate limited", {}, url)
            raise AssertionError(f"unexpected URL: {url}")

        provider._http_get_response = stub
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

        self.assertEqual([item["provider_payload"]["detail_url"] for item in results], [f"{base}/detail/201.html"])

    def test_no_extra_request_when_no_distinct_alternative_title_exists(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        en_url = f"{base}/search?q=Infernal+Affairs+2002"
        html_body = self._inline_item("Infernal Affairs (2002)", [("/detail/301.html", "Infernal.Affairs.2002.chs.srt")])
        searched = []

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            searched.append(url)
            return self.mod.HttpResponse(200, html_body, {}, url)

        provider._http_get_response = stub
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

        self.assertEqual(searched, [en_url])
        self.assertEqual(len(results), 1)

    def test_episode_complementary_search_awards_series_match_credit(self):
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        cn_url = f"{base}/search?q=%E9%BB%91%E9%95%9C.S01"
        en_url = f"{base}/search?q=Black+Mirror.S01"
        pages = {
            cn_url: self._inline_item("黑镜 第一季 (2011)", [("/detail/401.html", "黑镜.S01E01.1080p.chs.srt")]),
            en_url: self._inline_item("Black Mirror (2011)", [("/detail/402.html", "Black.Mirror.S01E01.1080p.chs.srt")]),
        }

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            return self.mod.HttpResponse(200, pages[url], {}, url)

        provider._http_get_response = stub
        results = provider.search(
            {
                "kind": "episode",
                "series": "黑镜",
                "season": 1,
                "episode": 1,
                "alternative_series": ["Black Mirror"],
            },
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )

        self.assertEqual(len(results), 2)
        for item in results:
            self.assertTrue({"series", "season", "episode"}.issubset(item["matches"]))
            self.assertEqual(item["score"], 100)

    def test_zero_result_fallback_is_bounded_for_many_alternatives(self):
        provider = self.mod.ZimukuProvider()
        searched = []

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            searched.append(url)
            return self.mod.HttpResponse(200, b"<html></html>", {}, url)

        provider._http_get_response = stub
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
        self.assertEqual(len(searched), self.mod.MAX_FALLBACK_TITLE_SEARCHES)

    def test_display_emits_dict(self):
        provider = self.mod.ZimukuProvider()
        provider._http_get_response = lambda url, timeout=30, referer=None, allow_redirects=True: self.mod.HttpResponse(
            200, CURRENT_SEARCH_HTML, {}, url
        )
        results = provider.search(
            {"kind": "movie", "title": "Dune", "year": 2021},
            [{"alpha3": "zho", "alpha2": "zh"}],
            {"request_delay_ms": 0},
        )
        self.assertTrue(results)
        for item in results:
            self.assertIsInstance(item["display"], dict)
            self.assertEqual(item["display"]["source"], "zimuku.org")
            self.assertEqual(item["display"]["release"], item["release_info"])

    def test_pick_archive_member_excludes_forced_tracks(self):
        members = [
            "Dune.2021.chs.forced.srt",
            "Dune.2021.forced.chs.srt",
            "Dune.2021.chs.srt",
        ]
        self.assertEqual(
            self.mod._pick_archive_member(members, {"language": "zho-CN"}),
            ("Dune.2021.chs.srt", "pin"),
        )
        # Multiple non-forced members plus a forced member must pin rather than defer.
        mixed = [
            "Dune.2021.forced.chs.srt",
            "Dune.2021.chs.a.srt",
            "Dune.2021.chs.b.srt",
        ]
        picked, decision = self.mod._pick_archive_member(mixed, {"language": "zho-CN"})
        self.assertEqual(decision, "pin")
        self.assertNotIn("forced", picked)
        # Forced-only archive must reject.
        self.assertEqual(
            self.mod._pick_archive_member(["Dune.2021.forced.chs.srt"], {"language": "zho-CN"}),
            (None, "reject"),
        )

    def test_http_get_closes_http_error_enforces_allowlist_and_size_cap(self):
        import urllib.error
        import urllib.request
        from unittest import mock

        provider = self.mod.ZimukuProvider()
        with self.assertRaises(ValueError):
            provider._http_get_response("https://evil.invalid/steal")
        with self.assertRaises(ValueError):
            provider.download({"detail_url": "https://evil.invalid/detail/1.html"}, {"alpha3": "zho"}, {})

        handler = self.mod._ZimukuRedirectHandler()
        req = urllib.request.Request("https://zimuku.org/detail/1.html")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.invalid/steal")

        closed = []

        class TrackedHTTPError(urllib.error.HTTPError):
            def close(self):
                closed.append(True)
                super().close()

        class ErrorOpener:
            def open(self, request, timeout=None):
                del timeout
                raise TrackedHTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"challenge"))

        provider._opener = ErrorOpener()
        resp = provider._http_get_response("https://zimuku.org/search?q=test")
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.content, b"challenge")
        self.assertEqual(closed, [True])

        class BigResponse:
            status = 200
            headers = {}

            def read(self, size=-1):
                return b"a" * (size if size and size > 0 else 2048)

            def geturl(self):
                return "https://zimuku.org/file.zip"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class BigOpener:
            def open(self, request, timeout=None):
                del request, timeout
                return BigResponse()

        provider._opener = BigOpener()
        with mock.patch.object(self.mod, "MAX_RESPONSE_BYTES", 1024):
            with self.assertRaises(ValueError):
                provider._http_get_response("https://zimuku.org/file.zip")

    def test_anime_ordinal_season_mixed_script_inline_and_wrong_season_retry_offline(self):
        self.assertEqual(self.mod._season_from_title("从零开始的异世界生活 Re:ゼロから始める異世界生活 2nd Season (2020)"), 2)
        self.assertEqual(self.mod._season_from_title("药屋少女的呢喃 3rd Season (2025)"), 3)

        # Inline anime search row with mixed-script alias (ASCII prefix + Japanese kana + 2nd Season)
        inline_html = (
            '<div class="item"><p class="tt clearfix">'
            '<a href="/subs/22.html"><b>从零开始的异世界生活 Re:ゼロから始める異世界生活 2nd Season (2020)</b></a></p>'
            '<div class="sublist"><table><tbody><tr><td>'
            '<img alt="简体" src="/images/v2/flag/china.gif">'
            '<a href="/detail/2201.html" title="[Group][从零开始的异世界生活 第二季][01-13][1080P].sc.zip">'
            '<b>[Group][从零开始的异世界生活 第二季][01-13][1080P].sc.zip</b></a>'
            '</td></tr></tbody></table></div></div>'
        ).encode("utf-8")
        video = {
            "kind": "episode",
            "series": "Re:ZERO -Starting Life in Another World-",
            "season": 2,
            "episode": 5,
            "alternative_series": ["Re:ゼロから始める異世界生活"],
        }
        rows = self.mod.parse_search_subtitle_rows(inline_html, video)
        self.assertEqual([r["detail_url"] for r in rows], ["https://zimuku.org/detail/2201.html"])
        self.assertEqual(rows[0]["season"], 2)

        # When ".S03" returns only Season 1 items (0 matching Season 3 rows), retry bare title.
        provider = self.mod.ZimukuProvider()
        base = "https://zimuku.org"
        pages = {
            f"{base}/search?q=Example+Show.S03": (
                '<div class="item"><p class="tt clearfix"><a href="/subs/1"><b>Example Show (2016)</b></a></p></div>'
            ),
            f"{base}/search?q=Example+Show": (
                '<div class="item"><p class="tt clearfix">'
                '<a href="/subs/3"><b>示例番剧 第三季 Example Show 3rd Season (2024)</b></a></p></div>'
            ),
            f"{base}/subs/3": (
                '<table><tbody><tr><td><a href="/detail/303.html">[Group][示例番剧 第三季][01-12][1080P].zip</a></td>'
                '<td class="tac lang"><img src="/china.png"></td></tr></tbody></table>'
            ),
        }
        searched = []

        def stub(url, timeout=30, referer=None, allow_redirects=True):
            del timeout, referer, allow_redirects
            if "/search?q=" in url:
                searched.append(url)
            return self.mod.HttpResponse(200, pages.get(url, "<html></html>").encode("utf-8"), {}, url)

        provider._http_get_response = stub
        results = provider.search(
            {"kind": "episode", "series": "Example Show", "season": 3, "episode": 4},
            [{"alpha3": "zho"}],
            {"request_delay_ms": 0},
        )
        self.assertEqual(searched, [f"{base}/search?q=Example+Show.S03", f"{base}/search?q=Example+Show"])
        self.assertEqual([r["provider_payload"]["detail_url"] for r in results], [f"{base}/detail/303.html"])
        self.assertTrue({"series", "season", "episode"}.issubset(results[0]["matches"]))
        self.assertEqual(results[0]["score"], 100)


if __name__ == "__main__":
    unittest.main()
