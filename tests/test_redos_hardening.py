"""Regression tests verifying linear-time regex and parser behavior on adversarial inputs."""

import importlib.util
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUDGET_SECONDS = 0.05

_MODULE_CACHE = {}


def _load_provider(provider_id):
    if provider_id not in _MODULE_CACHE:
        path = ROOT / "providers" / provider_id / "provider.py"
        spec = importlib.util.spec_from_file_location(f"redos_{provider_id}_provider", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULE_CACHE[provider_id] = module
    return _MODULE_CACHE[provider_id]


class RedosHardeningTests(unittest.TestCase):
    def _assert_fast(self, label, fn, *args, budget=BUDGET_SECONDS):
        start = time.perf_counter()
        result = fn(*args)
        elapsed = time.perf_counter() - start
        self.assertLess(
            elapsed,
            budget,
            f"{label} took {elapsed:.4f}s (budget {budget:.3f}s), possible super-linear backtracking",
        )
        return result

    def test_my_subs_real_url_exponential_backslash_and_semantics(self):
        mod = _load_provider("my_subs")
        # Previously exponential on unclosed REAL_URL with long backslash runs.
        adversarial = b'REAL_URL = "' + (b"\\" * 40000) + b"x"
        result = self._assert_fast("my_subs.extract_download_url", mod.extract_download_url, adversarial, "https://my-subs.co/")
        self.assertIsNone(result)

        # Escaped slashes and quotes still parse identically.
        valid = rb'var REAL_URL = "https:\/\/my-subs.co\/downloads\/42\"file.srt";'
        self.assertEqual(
            mod.extract_download_url(valid, "https://my-subs.co/"),
            'https://my-subs.co/downloads/42\\"file.srt',
        )

        # Trailing year cleanup on long whitespace input stays linear.
        long_spaces = b'<a href="/film-versions-1-test-subtitles">' + (b" " * 40000) + b"Title (2020)</a>"
        rows = self._assert_fast("my_subs.parse_search_results", mod.parse_search_results, long_spaces)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Title")
        self.assertEqual(rows[0]["year"], 2020)

    def test_legendasdivx_redundant_branch_and_adversarial_inputs(self):
        mod = _load_provider("legendasdivx")
        # Semantic parity after removing redundant episodio alternative.
        for sample, expected in (
            ("Show Episodio 05", "5"),
            ("Show Epis\u00f3dio 12", "12"),
            ("Show Episdio 7", "7"),
            ("Show Ep. 03", "3"),
        ):
            match = mod._EXPLICIT_EPISODE_ONLY_RE.search(sample)
            self.assertIsNotNone(match, sample)
            self.assertEqual(match.group("episode"), expected)

        # Adversarial inputs for download link, pager, and release extractor.
        bad_anchors = ('<a href="x" ' * 4000) + '<a class="sub_download" ' * 4000
        self.assertEqual(self._assert_fast("legendasdivx._download_link", mod._download_link, bad_anchors), "")

        bad_pager = ("(" + ("1. " * 15000)).encode("utf-8")
        self.assertEqual(self._assert_fast("legendasdivx._page_count", mod._page_count, bad_pager), 1)

        bad_release = ("a" * 40000) + " 1080p"
        self._assert_fast("legendasdivx.extract_release_info", mod.extract_release_info, "Show", 2020, bad_release)

    def test_supersubtitles_adversarial_inputs(self):
        mod = _load_provider("supersubtitles")
        bad_html = ('<a href="action=letolt" ' * 4000) + ('<div class="magyar">' * 4000)
        self.assertEqual(self._assert_fast("supersubtitles.parse_movie_rows", mod.parse_movie_rows, bad_html), [])

        bad_title = "(2020) " * 6000 + "x"
        self._assert_fast("supersubtitles._parse_title_year_releases", mod._parse_title_year_releases, bad_title)

        bad_ep = (" " * 40000) + ")"
        self._assert_fast("supersubtitles._parse_episode_name", mod._parse_episode_name, bad_ep)

        bad_local = (" " * 40000) + "(SubRip" * 2000
        self._assert_fast("supersubtitles._clean_local_title", mod._clean_local_title, bad_local)

        bad_member = "s" + ("0" * 40000) + "e" + ("x" * 40000)
        self.assertFalse(
            self._assert_fast(
                "supersubtitles._member_has_season_episode_token",
                mod._member_has_season_episode_token,
                bad_member,
            )
        )

    def test_tvsubtitles_adversarial_inputs(self):
        mod = _load_provider("tvsubtitles")
        bad_links = b'<a href="/tvshow-1-1.html" ' * 4000
        self.assertEqual(self._assert_fast("tvsubtitles.parse_show_index", mod.parse_show_index, bad_links), [])

        bad_subs = (b'<a href="/subtitle-1.html">' * 4000) + (b"<div><span><b>" * 4000)
        self.assertEqual(
            self._assert_fast(
                "tvsubtitles.parse_episode_subtitles",
                mod.parse_episode_subtitles,
                bad_subs,
                "Show",
                1,
                1,
            ),
            [],
        )

        bad_digits = b"1" * 40000
        self.assertIsNone(
            self._assert_fast("tvsubtitles._find_episode_number", mod._find_episode_number, bad_digits)
        )

        bad_spaces = (" " * 40000) + "Show"
        self.assertEqual(
            self._assert_fast("tvsubtitles._show_name_without_region", mod._show_name_without_region, bad_spaces),
            "Show",
        )
        self.assertEqual(mod._show_name_without_region("The Office (US)"), "The Office")

    def test_fansubs_adversarial_inputs(self):
        mod = _load_provider("fansubs")
        bad_search = b'<a href="base.php?id=1">' * 4000
        self.assertEqual(self._assert_fast("fansubs.parse_search_results", mod.parse_search_results, bad_search), [])

        bad_detail = (b'<input name="srt" ' * 4000) + (b'<td class="row3">' * 4000)
        res = self._assert_fast("fansubs.parse_detail_page", mod.parse_detail_page, bad_detail, "1")
        self.assertEqual(res["subtitles"], [])

        bad_zeros = ("0" * 40000) + "-" + ("0" * 40000) + "a"
        self.assertFalse(
            self._assert_fast("fansubs._member_has_episode", mod._member_has_episode, bad_zeros, 1, 2)
        )

    def test_opensubtitles_org_adversarial_inputs(self):
        mod = _load_provider("opensubtitles_org")
        bad_href = 'href="/en/subtitles/' + ("1" * 40000)
        self.assertIsNone(
            self._assert_fast("opensubtitles_org._SUBTITLE_LINK_RE", mod._SUBTITLE_LINK_RE.search, bad_href)
        )

        bad_anubis = '<script id="anubis_challenge">' + (" " * 40000)
        self.assertIsNone(
            self._assert_fast("opensubtitles_org._extract_anubis_challenge", mod._extract_anubis_challenge, bad_anubis)
        )

        bad_title = (" " * 40000) + "Title"
        self.assertEqual(
            self._assert_fast("opensubtitles_org._strip_year_tail", mod._strip_year_tail, bad_title),
            "Title",
        )

        bad_row = "<tr>" + ("1" * 40000) + "</tr>"
        self.assertEqual(
            self._assert_fast(
                "opensubtitles_org._parse_subtitle_rows",
                mod._parse_subtitle_rows,
                bad_row,
                "https://www.opensubtitles.org/en/search",
            ),
            [],
        )

    def test_subcentral_adversarial_inputs(self):
        mod = _load_provider("subcentral")
        bad_options = b'<option value="123">' * 4000
        self.assertEqual(
            self._assert_fast("subcentral.parse_series_options", mod.parse_series_options, bad_options),
            [],
        )
        bad_threads = b'<a href="index.php?page=Thread&amp;threadID=1">' * 4000
        self.assertEqual(
            self._assert_fast("subcentral.parse_board_threads", mod.parse_board_threads, bad_threads, "Show"),
            [],
        )
        bad_rows = b'<tr class="aktiv"><td class="release"><a href="index.php?page=Attachment&attachmentID=1&h=ab">' * 2000
        self.assertEqual(
            self._assert_fast("subcentral._attachments_from_group", mod._attachments_from_group, bad_rows, "deu"),
            [],
        )

    def test_subtitrarinoi_adversarial_inputs(self):
        mod = _load_provider("subtitrarinoi")
        bad_html = '<div id="round" ' * 4000 + '<div id="content-main">' * 4000
        self.assertEqual(
            self._assert_fast("subtitrarinoi.parse_search_results", mod.parse_search_results, bad_html),
            [],
        )
        bad_comment = '<div style="font-weight:bold; font-style:italic">' * 4000
        self.assertEqual(self._assert_fast("subtitrarinoi._comments", mod._comments, bad_comment), "")
        bad_suffix = (" " * 40000) + "Show"
        self.assertEqual(
            self._assert_fast("subtitrarinoi._strip_season_suffix", mod._strip_season_suffix, bad_suffix),
            "Show",
        )
        self.assertEqual(mod._strip_season_suffix("Show - Sezonul 3"), "Show")

    def test_isubtitles_adversarial_inputs(self):
        mod = _load_provider("isubtitles")
        bad_links = b'<h3><a href="/movie-subtitles">' * 4000
        self.assertEqual(
            self._assert_fast("isubtitles.parse_search_results", mod.parse_search_results, bad_links),
            [],
        )
        bad_ep = "s01e" + ("01 " * 10000) + "x"
        self._assert_fast("isubtitles._has_episode_marker", mod._has_episode_marker, bad_ep)
        bad_x = ("0" * 40000) + "x" + ("0" * 40000) + "a"
        self.assertFalse(
            self._assert_fast("isubtitles._has_season_marker", mod._has_season_marker, bad_x)
        )

    def test_subclub_and_subs4series_adversarial_inputs(self):
        subclub = _load_provider("subclub")
        bad_archive = '<a href="down.php?id=1&filename=a.srt">' * 4000
        self.assertEqual(
            self._assert_fast("subclub.parse_archive_listing", subclub.parse_archive_listing, bad_archive),
            [],
        )
        bad_title = ("a" * 40000) + " (2020)x"
        self.assertIsNone(
            self._assert_fast("subclub._parse_title_line", subclub._parse_title_line, bad_title)
        )

        subs4series = _load_provider("subs4series")
        bad_ep_season = "1 - " + (" " * 40000) + "x"
        self.assertIsNone(
            self._assert_fast(
                "subs4series._EPISODE_SEASON_RE",
                subs4series._EPISODE_SEASON_RE.search,
                bad_ep_season,
            )
        )
        bad_qual = ("a" * 40000) + " (" + (" " * 10000) + "x"
        self.assertEqual(
            self._assert_fast(
                "subs4series._split_title_qualifier",
                subs4series._split_title_qualifier,
                bad_qual,
            )[1:],
            (None, None),
        )
        self._assert_fast("subs4series._title_aliases", subs4series._title_aliases, bad_qual)

    def test_anubis_parsers_all_linear(self):
        anubis_providers = (
            "opensubtitles_org",
            "subs4series",
            "yavkanet",
            "sub_scene",
            "subs4free",
            "napiprojekt",
            "turkcealtyaziorg",
            "wizdom",
        )
        adversarial = '<script id="anubis_challenge">' + (" " * 40000)
        for pid in anubis_providers:
            mod = _load_provider(pid)
            self.assertIsNone(
                self._assert_fast(
                    f"{pid}._extract_anubis_challenge",
                    mod._extract_anubis_challenge,
                    adversarial,
                )
            )

    def test_other_hardened_providers_adversarial_inputs(self):
        addic7ed = _load_provider("addic7ed")
        self._assert_fast("addic7ed._show_text_keys", addic7ed._show_text_keys, "a" * 40000)
        self.assertFalse(
            self._assert_fast("addic7ed._has_incomplete_status", addic7ed._has_incomplete_status, ["1" * 40000])
        )

        subdl = _load_provider("subdl")
        self.assertIsNone(
            self._assert_fast("subdl._RANGE_RE", subdl._RANGE_RE.search, "E1" + ("-" * 40000) + "x")
        )

        subf2m = _load_provider("subf2m")
        self._assert_fast(
            "subf2m._series_title_without_season",
            subf2m._series_title_without_season,
            (" " * 40000) + "Show",
        )

        animesubinfo = _load_provider("animesubinfo")
        self.assertEqual(
            self._assert_fast(
                "animesubinfo.parse_release_groups",
                animesubinfo.parse_release_groups,
                "Synchro" + (" " * 40000) + "\n",
            ),
            [],
        )
        self.assertIsNone(
            self._assert_fast(
                "animesubinfo._subtitle_format_from_body",
                animesubinfo._subtitle_format_from_body,
                b"\n" * 40000,
            )
        )

        karagarga = _load_provider("karagarga")
        self.assertIsNone(
            self._assert_fast(
                "karagarga._format_from_content",
                karagarga._format_from_content,
                b"1" + (b"\n" * 4000),
            )
        )

        pipocas = _load_provider("pipocas")
        bad_pipocas = b'href="/legendas/download/' + (b"a/legendas/download/" * 2000)
        self.assertIsNone(
            self._assert_fast("pipocas.parse_detail_page", pipocas.parse_detail_page, bad_pipocas, "https://pipocas.tv/")
        )

        subtitlecat = _load_provider("subtitlecat")
        self.assertIsNone(
            self._assert_fast(
                "subtitlecat._ORIG_FILENAME_RE",
                subtitlecat._ORIG_FILENAME_RE.search,
                b"a" * 40000,
            )
        )

        subtitriid = _load_provider("subtitriid")
        self.assertIsNone(
            self._assert_fast("subtitriid._year", subtitriid._year, "<a-" * 15000)
        )

        subsunacs = _load_provider("subsunacs")
        self._assert_fast(
            "subsunacs._title_and_episode_from_text",
            subsunacs._title_and_episode_from_text,
            "a" + (" " * 40000) + "x",
        )

        titlovi = _load_provider("titlovi")
        self._assert_fast("titlovi._split_title", titlovi._split_title, "a" * 40000)

        titrari = _load_provider("titrari")
        self._assert_fast("titrari._parse_title", titrari._parse_title, (" " * 40000) + "Show")

        zimuku = _load_provider("zimuku")
        self.assertIsNone(
            self._assert_fast("zimuku._season_from_title", zimuku._season_from_title, "\u7b2c" + (" " * 40000))
        )

    def test_unicode_expanding_casefold_preserves_tag_slicing_offsets(self):
        # Turkish dotted capital I ('\u0130') expands to 2 code points under str.lower(),
        # so slicing source using offsets from source.lower() would truncate or corrupt closing tags.
        subclub = _load_provider("subclub")
        subclub_html = (
            '<table><tr class="alt1"><td>'
            '<span>\u0130stanbul \u0130stanbul</span>'
            '<a href="down.php?id=99">\u0130stanbul (2024)</a>'
            '</td></tr></table>'
        )
        rows = subclub.parse_search_results(subclub_html)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "\u0130stanbul")
        self.assertEqual(rows[0]["year"], 2024)

        subclub_archive_html = (
            '<a href="down.php?id=99&amp;note=\u0130stanbul&amp;filename=sub.srt">'
            '\u0130stanbul.2024.srt</a>'
        )
        archive_rows = subclub.parse_archive_listing(subclub_archive_html)
        self.assertEqual(len(archive_rows), 1)
        self.assertEqual(archive_rows[0]["filename"], "\u0130stanbul.2024.srt")

        anubis_html = (
            '<title>\u0130stanbul \u0130stanbul</title>'
            '<script id="anubis_challenge" type="application/json">'
            '{"challenge":{"id":"cid-\u0130","randomData":"abc123","difficulty":4,"method":"fast"}}'
            '</script>'
        )
        for pid in (
            "opensubtitles_org",
            "subs4series",
            "yavkanet",
            "sub_scene",
            "subs4free",
            "napiprojekt",
            "turkcealtyaziorg",
            "wizdom",
        ):
            mod = _load_provider(pid)
            parsed = mod._extract_anubis_challenge(anubis_html)
            self.assertIsNotNone(parsed, pid)
            self.assertEqual(parsed["id"], "cid-\u0130", pid)

        supersubtitles = _load_provider("supersubtitles")
        div_html = '<p>\u0130stanbul</p><div class="eredeti">\u0130stanbul (2024)</div>'
        self.assertEqual(
            supersubtitles._first_div_body_by_class(div_html, "eredeti"),
            "\u0130stanbul (2024)",
        )

        subtitlestar = _load_provider("subtitlestar")
        star_html = (
            b"<title>\xc4\xb0stanbul</title>"
            b'<span class="icon-years"></span><a href="/y">2024</a>'
        )
        self.assertEqual(subtitlestar.parse_detail_page(star_html)["year"], "2024")

    def test_greeksubsnet_title_suffixes_adversarial_inputs(self):
        mod = _load_provider("greeksubsnet")
        # A season span "(S" + digits + ")" not at the end: the old pattern took over a second.
        self.assertEqual(
            self._assert_fast("greeksubsnet._strip_title_suffix", mod._strip_title_suffix, "(s" + "1" * 40000 + ")x"),
            "(s" + "1" * 40000 + ")x",
        )
        self._assert_fast("greeksubsnet._strip_title_suffix", mod._strip_title_suffix, "(s1" + " " * 40000 + "x")
        # Spaces before a namesake suffix that is not at the end: the old pattern took over a second.
        names = self._assert_fast(
            "greeksubsnet._video_names", mod._video_names, {"series": "(US)" + " " * 40000 + "x"}, "series"
        )
        self.assertEqual(len(names), 1)
        # Semantics stay as they were.
        for title, expected in (
            ("Love Legend (S01)", "Love Legend"),
            ("Abbott Elementary (έως S06E07)", "Abbott Elementary"),
            ("Black Mirror (S01 - S07)", "Black Mirror"),
            ("Dune (2021)", "Dune"),
            ("Spaces (S1) ", "Spaces"),
            ("Mission (Impossible)", "Mission (Impossible)"),
            ("Babylon 5 (S05", "Babylon 5 (S05"),
        ):
            self.assertEqual(mod._strip_title_suffix(title), expected, title)
        self.assertEqual(mod._video_names({"series": "Doctor Who (2005)"}, "series"), ["Doctor Who", "Doctor Who (2005)"])
        self.assertEqual(mod._video_names({"series": "M*A*S*H (TV)"}, "series"), ["M*A*S*H", "M*A*S*H (TV)"])
        self.assertEqual(mod._video_names({"series": "Heroes (Reborn)"}, "series"), ["Heroes (Reborn)"])

    def test_greeksubspro_adversarial_inputs(self):
        mod = _load_provider("greeksubspro")
        # 1. Trailing qualifier stripping on long leading whitespace without a trailing qualifier.
        bad_qualifier = (" " * 40000) + "(2020)x"
        self.assertEqual(
            self._assert_fast("greeksubspro._strip_qualifiers", mod._strip_qualifiers, bad_qualifier),
            bad_qualifier,
        )
        for sample, expected in (
            ("The Office (US)", "The Office"),
            ("Dune (2021) ", "Dune"),
            ("Shameless (US) (2011)", "Shameless"),
            ("(2020)", "(2020)"),
        ):
            self.assertEqual(mod._strip_qualifiers(sample), expected, sample)

        # 2. CSRF token extraction on repeated unclosed <input tags.
        bad_csrf = ("<input " * 10000).encode("utf-8")
        self.assertEqual(self._assert_fast("greeksubspro.parse_csrf_token", mod.parse_csrf_token, bad_csrf), "")
        self.assertEqual(
            mod.parse_csrf_token(b'<form><input type="hidden" name="csrf_token" value="tok123"></form>'),
            "tok123",
        )

        # 3. Search page card parsing on repeated unclosed card-link anchors.
        bad_cards = (b'<a href="movie_details.php?id=1" class="card-link">' * 3000)
        self.assertEqual(self._assert_fast("greeksubspro.parse_search_page", mod.parse_search_page, bad_cards), [])
        valid_card = (
            b'<a href="movie_details.php?id=42" class="card-link">'
            b'<h3>Interstellar</h3><h4 class="title-el">Interstellar EL</h4><span class="year">2014</span></a>'
        )
        self.assertEqual(
            mod.parse_search_page(valid_card),
            [{"id": 42, "type": "movie", "title": "Interstellar", "title_el": "Interstellar EL", "year": 2014}],
        )

        # 4. Multi-episode tail matching on long space runs after S01E01.
        bad_sxe = "S01E01" + (" " * 15000) + "x"
        self.assertEqual(
            self._assert_fast("greeksubspro._season_episode_markers", mod._season_episode_markers, bad_sxe),
            {(1, 1)},
        )
        bad_sxe_dash = "S01E01" + (" " * 15000) + "-" + (" " * 15000) + "x"
        self.assertEqual(
            self._assert_fast("greeksubspro._season_episode_markers", mod._season_episode_markers, bad_sxe_dash),
            {(1, 1)},
        )
        self.assertEqual(mod._season_episode_markers("Show.S01E01-E03.1080p"), {(1, 1), (1, 2), (1, 3)})
        self.assertEqual(mod._season_episode_markers("Show.S01E01E02.1080p"), {(1, 1), (1, 2)})
        self.assertEqual(mod._season_episode_markers("Show.S01E05-720p"), {(1, 5)})


if __name__ == "__main__":
    unittest.main()
