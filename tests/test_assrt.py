import base64
import hashlib
import importlib.util
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import unittest
from unittest import mock
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "assrt"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "assrt_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


QUOTA = json.loads((FIXTURE_DIR / "assrt_quota.json").read_text())
INVALID_TOKEN = json.loads((FIXTURE_DIR / "assrt_invalid_token.json").read_text())
SEARCH_RICK = json.loads((FIXTURE_DIR / "assrt_search_rick_morty.json").read_text())
SEARCH_PACK = json.loads((FIXTURE_DIR / "assrt_search_season_pack.json").read_text())
DETAIL_PACK = json.loads((FIXTURE_DIR / "assrt_detail_season_pack.json").read_text())
DETAIL_SINGLE = json.loads((FIXTURE_DIR / "assrt_detail_single_file.json").read_text())
SEARCH_CURRENT = json.loads((FIXTURE_DIR / "assrt_search_current_schema.json").read_text())
DETAIL_CURRENT = json.loads((FIXTURE_DIR / "assrt_detail_current_schema.json").read_text())
SEARCH_BILINGUAL = {
    "sub": {
        "subs": [
            {
                "id": 73001,
                "videoname": "Example.Movie.2024.1080p.WEB-DL",
                "lang": {"langlist": {"langdou": 1}},
            }
        ]
    }
}
SEARCH_BILINGUAL_NON_ENGLISH = {
    "sub": {
        "subs": [
            {
                "id": 73002,
                "videoname": "Korean.Movie.2024.1080p.WEB-DL",
                "lang": {"langlist": {"langdou": 1, "langkor": 1}},
            }
        ]
    }
}
SEARCH_BILINGUAL_WITH_ENGLISH = {
    "sub": {
        "subs": [
            {
                "id": 73003,
                "videoname": "Example.Movie.2024.1080p.WEB-DL",
                "lang": {"langlist": {"langdou": 1, "langeng": 1}},
            }
        ]
    }
}
DETAIL_ASS = {
    "sub": {
        "subs": [
            {
                "id": 71001,
                "filelist": [
                    {"f": "Rick.and.Morty.S07E10.chs.ass", "url": "https://file0.assrt.net/download/rick-s07e10-chs.ass"}
                ],
            }
        ]
    }
}
DETAIL_MULTI_SEASON_PACK = {
    "sub": {
        "subs": [
            {
                "id": 72002,
                "filelist": [
                    {
                        "f": "Rick.and.Morty.S01E02.1080p.BluRay.x264-STORiES.eng.srt",
                        "url": "https://file0.assrt.net/download/rick-s01e02-eng.srt",
                    },
                    {
                        "f": "Rick.and.Morty.S06E02.1080p.BluRay.x264-STORiES.eng.srt",
                        "url": "https://file0.assrt.net/download/rick-s06e02-eng.srt",
                    },
                ],
            }
        ]
    }
}
DETAIL_PENGUIN_LANGUAGE_PACK = {
    "sub": {
        "subs": [
            {
                "id": 72003,
                "filelist": [
                    {
                        "f": "The.Penguin.S01E01.chs.srt",
                        "url": "https://file0.assrt.net/download/penguin-s01e01-chs.srt",
                    },
                    {
                        "f": "The.Penguin.S01E01.eng.srt",
                        "url": "https://file0.assrt.net/download/penguin-s01e01-eng.srt",
                    },
                ],
            }
        ]
    }
}
DETAIL_PACK_MISSING_EPISODE = {
    "sub": {
        "subs": [
            {
                "id": 72004,
                "filelist": [
                    {
                        "f": "Rick.and.Morty.S06E01.eng.srt",
                        "url": "https://file0.assrt.net/download/rick-s06e01-eng.srt",
                    },
                    {
                        "f": "Rick.and.Morty.S06E03.eng.srt",
                        "url": "https://file0.assrt.net/download/rick-s06e03-eng.srt",
                    },
                ],
            }
        ]
    }
}
# Current-schema rows carry "fileid" instead of "id", "sub_name" instead of
# "videoname", and "m_langn" instead of the "lang" block. "m_langn" holds the
# same "lang<code>" keys, as a single string or a list, and "m_lang" is only a
# display name the provider never reads.
SEARCH_CURRENT_STRING_M_LANGN = {
    "sub": {
        "subs": [
            {
                "fileid": 73006,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": "langchs",
            }
        ]
    }
}
SEARCH_CURRENT_TRADITIONAL_ONLY = {
    "sub": {
        "subs": [
            {
                "fileid": 73007,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langcht"],
            }
        ]
    }
}
# A row can carry a different language in each source, or the same key in both.
SEARCH_MIXED_LANGUAGE_SOURCES = {
    "sub": {
        "subs": [
            {
                "id": 73008,
                "videoname": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langeng": 1}},
                "m_langn": ["langchs"],
            }
        ]
    }
}
SEARCH_DUPLICATE_LANGUAGE_SOURCES = {
    "sub": {
        "subs": [
            {
                "fileid": 73012,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
                "m_langn": ["langchs"],
            }
        ]
    }
}
# Two rows of one response can share a "fileid", which is one subtitle listed
# twice.
SEARCH_DUPLICATE_FILEID_ROWS = {
    "sub": {
        "subs": [
            {
                "fileid": 73022,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs", "langeng"],
            },
            {
                "fileid": 73022,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs", "langeng"],
            },
        ]
    }
}
SEARCH_CURRENT_BILINGUAL = {
    "sub": {
        "subs": [
            {
                "fileid": 73013,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langdou"],
            }
        ]
    }
}
SEARCH_NONSTRING_M_LANGN = {
    "sub": {
        "subs": [
            {
                "fileid": 73014,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": [1],
            },
            {
                "fileid": 73015,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": [1, "langchs"],
            },
        ]
    }
}
# "langchs2" and "langlist" have the shape of a key but name no language, and a
# trailing newline must not smuggle a real language key through.
SEARCH_ANCHORED_LANGUAGE_KEYS = {
    "sub": {
        "subs": [
            {
                "fileid": 73016,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs2", "langlist", "langchs\n"],
            },
            {
                "fileid": 73017,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            },
        ]
    }
}
SEARCH_ID_AND_FILEID = {
    "sub": {
        "subs": [
            {
                "id": 73009,
                "fileid": 73099,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            }
        ]
    }
}
SEARCH_VIDEONAME_AND_SUB_NAME = {
    "sub": {
        "subs": [
            {
                "fileid": 73010,
                "videoname": "Rick.and.Morty.S07E10.1080p.BluRay.x264-ETHEL",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            }
        ]
    }
}
SEARCH_MEANINGLESS_VIDEONAME_WITH_SUB_NAME = {
    "sub": {
        "subs": [
            {
                "id": 73011,
                "videoname": "\u4e0d\u77e5\u9053",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
            }
        ]
    }
}
SEARCH_EMPTY_ID_WITH_FILEID = {
    "sub": {
        "subs": [
            {
                "id": "",
                "fileid": 73018,
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            }
        ]
    }
}
# An empty "native_name", alone or inside a list, is no title at all.
SEARCH_EMPTY_NATIVE_NAME = {
    "sub": {
        "subs": [
            {
                "id": 73019,
                "native_name": "",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
            },
            {
                "id": 73020,
                "native_name": [""],
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
            },
            {
                "id": 73021,
                "native_name": [None],
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
            },
        ]
    }
}
# A native title read past an empty entry of its list outranks "sub_name".
SEARCH_NATIVE_NAME_AND_SUB_NAME = {
    "sub": {
        "subs": [
            {
                "fileid": 73023,
                "videoname": "\u4e0d\u77e5\u9053",
                "native_name": ["", "Rick.and.Morty.S07E10.720p.WEB.x264-GalaxyTV"],
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            }
        ]
    }
}
# A row that carries neither "id" nor "fileid", or carries both of them empty,
# has nothing to download with, so search must skip it instead of building a
# candidate for it.
SEARCH_WITHOUT_ID = {
    "sub": {
        "subs": [
            {
                "videoname": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "lang": {"langlist": {"langchs": 1}},
            },
            {
                "sub_name": "Rick.and.Morty.S07E10.720p.WEB.x264-GalaxyTV",
                "m_langn": ["langchs"],
            },
            {
                "id": "",
                "fileid": "",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langchs"],
            },
            {
                "id": "",
                "fileid": "",
                "sub_name": "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL",
                "m_langn": ["langeng"],
            },
        ]
    }
}


def _query(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


class AssrtProviderTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_token_is_required_and_not_returned_in_payload(self):
        provider = self.mod.AssrtProvider()

        with self.assertRaises(ValueError):
            provider.search({"kind": "movie", "title": "Dune"}, [{"alpha3": "eng"}], {})

    def test_api_status_error_is_raised(self):
        with self.assertRaisesRegex(ValueError, "invalid token"):
            self.mod.check_api_status(INVALID_TOKEN)

    def test_search_builds_episode_query_and_returns_requested_languages(self):
        provider = self.mod.AssrtProvider()
        calls = []

        def stub(url, timeout=15, config=None):
            del timeout, config
            calls.append(url)
            return QUOTA if "/user/quota" in url else SEARCH_RICK

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        search_params = _query(calls[1])
        self.assertEqual(search_params["q"], "Rick and Morty S07E10")
        self.assertEqual(search_params["is_file"], "1")
        self.assertEqual({item["language"]["alpha3"] for item in results}, {"zho", "eng"})
        self.assertNotIn("secret-token", json.dumps(results, sort_keys=True))

    def test_search_recognizes_bilingual_language_code(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_BILINGUAL
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "movie", "title": "Example Movie", "year": 2024},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # "langdou" only reliably implies the Chinese half of a bilingual
        # subtitle, so an English request must not be satisfied by it.
        self.assertEqual({item["language"]["alpha3"] for item in results}, {"zho"})

    def test_search_does_not_treat_bilingual_as_english(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_BILINGUAL_NON_ENGLISH
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "movie", "title": "Korean Movie", "year": 2024},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # A Chinese/Korean bilingual entry carries no English track, so an
        # English-only request must return nothing.
        self.assertEqual(results, [])

    def test_search_advertises_english_when_explicitly_present(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_BILINGUAL_WITH_ENGLISH
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "movie", "title": "Example Movie", "year": 2024},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # An explicit "langeng" entry alongside "langdou" must still surface both
        # Chinese and English.
        self.assertEqual({item["language"]["alpha3"] for item in results}, {"zho", "eng"})

    def test_search_ignores_falsy_legacy_language_values(self):
        for absent in (False, 0, "", None, [], {}):
            with self.subTest(absent=absent):
                response = {"sub": {"subs": [{
                    "id": 74010,
                    "videoname": "Example.Movie.2024",
                    "lang": {"langlist": {"langchs": True, "langeng": absent}},
                }]}}
                provider = self.mod.AssrtProvider()
                provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else response
                provider._sleep = lambda seconds: None

                results = provider.search(
                    {"kind": "movie", "title": "Example Movie", "year": 2024},
                    [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
                    {"token": "secret-token"},
                )

                self.assertEqual([item["language"]["alpha3"] for item in results], ["zho"])

    def test_search_skips_non_dict_legacy_lang_without_losing_valid_rows(self):
        for malformed in ("English", "", ["langeng"], [], 1, False):
            with self.subTest(lang=malformed):
                response = {"sub": {"subs": [
                    {"id": 74011, "videoname": "Example.Movie.2024", "lang": malformed, "m_langn": "langeng"},
                    {"id": 74012, "videoname": "Example.Movie.2024", "lang": {"langlist": {"langeng": 1}}},
                    {"fileid": 74013, "sub_name": "Example.Movie.2024", "m_langn": "langeng"},
                ]}}
                provider = self.mod.AssrtProvider()
                provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else response
                provider._sleep = lambda seconds: None

                results = provider.search(
                    {"kind": "movie", "title": "Example Movie", "year": 2024},
                    [{"alpha3": "eng"}],
                    {"token": "secret-token"},
                )

                self.assertEqual({item["provider_payload"]["subtitle_id"] for item in results}, {"74012", "74013"})

    def test_search_keeps_meaningless_videoname_when_sub_name_is_empty(self):
        response = {"sub": {"subs": [{
            "id": 74014,
            "videoname": "不知道",
            "sub_name": "",
            "lang": {"langlist": {"langeng": 1}},
        }]}}
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else response
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "movie", "title": "Example Movie", "year": 2024},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["74014"])
        self.assertEqual(results[0]["release_info"], "不知道")

    def test_search_honors_country_alpha2_for_chinese_variants(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "TW"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["71002"])
        self.assertEqual(results[0]["language"]["country_alpha2"], "TW")

    def test_search_uses_native_name_when_videoname_is_meaningless(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country": "TW"}],
            {"token": "secret-token"},
        )

        self.assertEqual(results[0]["provider_payload"]["subtitle_id"], "71002")
        self.assertIn("720p.WEB", results[0]["release_info"])

    def test_search_marks_season_pack_as_episode_match(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_PACK
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 6, "episode": 2},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        self.assertIn("episode", results[0]["matches"])

    def test_download_uses_single_file_detail_url(self):
        provider = self.mod.AssrtProvider()
        calls = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            calls.append(url)
            return QUOTA if "/user/quota" in url else DETAIL_SINGLE

        provider._http_get_json = json_stub
        provider._http_get_bytes = lambda url, timeout=15, config=None: b"1\r\n00:00:01,000 --> 00:00:02,000\r\nLine\r\n"
        provider._sleep = lambda seconds: None
        result = provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "71001",
                "language_code": "chs",
                "filename": "rick.srt",
            },
            {"alpha3": "zho", "country": "CN"},
            {"token": "secret-token"},
        )

        self.assertEqual(_query(calls[1])["id"], "71001")
        decoded = base64.b64decode(result["content_b64"])
        self.assertNotIn(b"\r\n", decoded)
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_download_uses_selected_detail_file_extension(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_ASS
        provider._http_get_bytes = lambda url, timeout=15, config=None: b"[Script Info]\r\nTitle: Rick\r\n"
        provider._sleep = lambda seconds: None

        result = provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "71001",
                "language_code": "chs",
                "filename": "rick.srt",
            },
            {"alpha3": "zho", "country_alpha2": "CN"},
            {"token": "secret-token"},
        )

        self.assertEqual(result["format"], "ass")

    def test_download_selects_target_episode_file_from_season_pack(self):
        provider = self.mod.AssrtProvider()
        selected_urls = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            return QUOTA if "/user/quota" in url else DETAIL_PACK

        def bytes_stub(url, timeout=15, config=None):
            del timeout, config
            selected_urls.append(url)
            return b"1\n00:00:01,000 --> 00:00:02,000\nEpisode two\n"

        provider._http_get_json = json_stub
        provider._http_get_bytes = bytes_stub
        provider._sleep = lambda seconds: None
        result = provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "72001",
                "language_code": "eng",
                "season": 6,
                "episode": 2,
                "filename": "rick-pack.srt",
            },
            {"alpha3": "eng"},
            {"token": "secret-token"},
        )

        self.assertEqual(selected_urls[0], "https://file0.assrt.net/download/rick-s06e02-eng.srt")
        self.assertIn(b"Episode two", base64.b64decode(result["content_b64"]))

    def test_download_selects_pack_file_by_season_and_episode(self):
        provider = self.mod.AssrtProvider()
        selected_urls = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_MULTI_SEASON_PACK

        def bytes_stub(url, timeout=15, config=None):
            del timeout, config
            selected_urls.append(url)
            return b"1\n00:00:01,000 --> 00:00:02,000\nSeason six\n"

        provider._http_get_bytes = bytes_stub
        provider._sleep = lambda seconds: None
        provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "72002",
                "language_code": "eng",
                "season": 6,
                "episode": 2,
                "filename": "rick-pack.srt",
            },
            {"alpha3": "eng"},
            {"token": "secret-token"},
        )

        self.assertEqual(selected_urls[0], "https://file0.assrt.net/download/rick-s06e02-eng.srt")

    def test_download_rejects_pack_without_requested_episode(self):
        provider = self.mod.AssrtProvider()
        selected_urls = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_PACK_MISSING_EPISODE
        provider._http_get_bytes = lambda url, timeout=15, config=None: selected_urls.append(url) or b"wrong episode"
        provider._sleep = lambda seconds: None

        with self.assertRaisesRegex(ValueError, "download URL"):
            provider.download(
                {
                    "provider": "assrt",
                    "schema": 1,
                    "subtitle_id": "72004",
                    "language_code": "eng",
                    "season": 6,
                    "episode": 2,
                    "filename": "rick-pack.srt",
                },
                {"alpha3": "eng"},
                {"token": "secret-token"},
            )

        self.assertEqual(selected_urls, [])

    def test_download_matches_language_code_as_a_filename_token(self):
        provider = self.mod.AssrtProvider()
        selected_urls = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_PENGUIN_LANGUAGE_PACK
        provider._http_get_bytes = lambda url, timeout=15, config=None: selected_urls.append(url) or b"english"
        provider._sleep = lambda seconds: None

        provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "72003",
                "language_code": "eng",
                "season": 1,
                "episode": 1,
                "filename": "penguin-pack.srt",
            },
            {"alpha3": "eng"},
            {"token": "secret-token"},
        )

        self.assertEqual(selected_urls, ["https://file0.assrt.net/download/penguin-s01e01-eng.srt"])

    def test_download_rejects_standalone_wrong_episode_tags(self):
        for name in ("Show.E03.eng.srt", "Show.Episode3.eng.srt", "Show_Ep03_eng.srt", "Show.S02.E02.eng.srt"):
            with self.subTest(name=name):
                detail = {"sub": {"subs": [{"filelist": [{"f": name, "url": "https://file0.assrt.net/sub"}]}]}}
                self.assertIsNone(self.mod.select_download_file(detail, {"season": 6, "episode": 2, "language_code": "eng"}))
        detail = {"sub": {"subs": [{"filelist": [{"f": "Show.E02.eng.srt", "url": "https://file0.assrt.net/sub"}]}]}}
        self.assertEqual(self.mod.select_download_file(detail, {"episode": 2, "language_code": "eng"})["f"], "Show.E02.eng.srt")

    def test_download_rejects_explicit_other_language_and_allows_unlabelled(self):
        files = [{"f": "Show.S01E01.chs.srt", "url": "https://file0.assrt.net/chinese"}]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        payload = {"season": 1, "episode": 1, "language_code": "eng"}
        self.assertIsNone(self.mod.select_download_file(detail, payload))
        files.append({"f": "Show.S01E01.srt", "url": "https://file0.assrt.net/unlabelled"})
        self.assertEqual(self.mod.select_download_file(detail, payload)["url"], "https://file0.assrt.net/unlabelled")

    def test_search_accepts_declared_chinese_variant_codes(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        # Provider Hub smoke tests can pass the exact manifest code "zho-TW".
        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho-TW"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["71002"])
        self.assertEqual(results[0]["language"]["country_alpha2"], "TW")

    def test_search_declared_variant_code_excludes_other_variant(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        # "zho-CN" must not accept the Traditional-only (langcht / 71002) result.
        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho-CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["71001"])
        self.assertEqual(results[0]["language"]["country_alpha2"], "CN")

    def test_download_payload_includes_content_type_without_encoding_guess(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_ASS
        provider._http_get_bytes = lambda url, timeout=15, config=None: "[Script Info]\nTitle: 你好\n".encode("utf-8")
        provider._sleep = lambda seconds: None

        result = provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "71001",
                "language_code": "chs",
                "filename": "rick.srt",
            },
            {"alpha3": "zho", "country_alpha2": "CN"},
            {"token": "secret-token"},
        )

        self.assertEqual(result["format"], "ass")
        self.assertEqual(result["content_type"], "text/x-ssa")
        self.assertNotIn("encoding", result)

    def test_download_payload_does_not_guess_gbk_encoding(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else DETAIL_SINGLE
        provider._http_get_bytes = lambda url, timeout=15, config=None: "1\n00:00:01,000 --> 00:00:02,000\n你好世界\n".encode("gbk")
        provider._sleep = lambda seconds: None

        result = provider.download(
            {
                "provider": "assrt",
                "schema": 1,
                "subtitle_id": "71001",
                "language_code": "chs",
                "filename": "rick.srt",
            },
            {"alpha3": "zho", "country_alpha2": "CN"},
            {"token": "secret-token"},
        )

        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["content_type"], "application/x-subrip")
        self.assertNotIn("encoding", result)

    def _download_with_detail_url(self, url):
        provider = self.mod.AssrtProvider()
        fetched = []
        detail = {"sub": {"subs": [{"id": 602333, "url": url, "filelist": []}]}}
        provider._http_get_json = lambda u, timeout=15, config=None: QUOTA if "/user/quota" in u else detail
        provider._http_get_bytes = lambda u, timeout=15, config=None: fetched.append(u) or b"1\n"
        provider._sleep = lambda seconds: None
        provider.download(
            {"subtitle_id": "602333", "language_code": "chs", "filename": "x.srt"},
            {"alpha3": "zho", "country_alpha2": "CN"},
            {"token": "secret-token"},
        )
        return fetched

    def test_download_rejects_empty_and_html_bodies(self):
        detail = {"sub": {"subs": [{"id": 602333, "url": "https://file0.assrt.net/x.srt", "filelist": []}]}}
        for body in (
            b"",
            b" \r\n\t",
            b"<!DOCTYPE html><html><body>Quota exceeded</body></html>",
            b"\xef\xbb\xbf\r\n<html><head><title>Login</title></head></html>",
            b"<body>File expired</body>",
        ):
            with self.subTest(body=body):
                provider = self.mod.AssrtProvider()
                provider._http_get_json = lambda u, timeout=15, config=None: QUOTA if "/user/quota" in u else detail
                provider._http_get_bytes = lambda u, timeout=15, config=None, body=body: body
                provider._sleep = lambda seconds: None
                with self.assertRaisesRegex(ValueError, "empty file|HTML page"):
                    provider.download(
                        {"subtitle_id": "602333", "language_code": "chs", "filename": "x.srt"},
                        {"alpha3": "zho", "country_alpha2": "CN"},
                        {"token": "secret-token"},
                    )

    def test_download_rejects_urls_outside_the_assrt_file_hosts(self):
        for url in ("http://127.0.0.1/admin", "https://example.com/x.srt", "https://assrt.net.example.com/x.srt"):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "outside the Assrt file hosts"):
                    self._download_with_detail_url(url)

    def test_download_fetches_documented_http_file_url_over_https(self):
        # The Assrt API documents file0.assrt.net links as plain http.
        fetched = self._download_with_detail_url("http://file0.assrt.net/onthefly/602333/-/1/x.srt?api=1")

        self.assertEqual(fetched, ["https://file0.assrt.net/onthefly/602333/-/1/x.srt?api=1"])

    def test_redirects_are_followed_only_to_https_assrt_hosts(self):
        handler = self.mod._AssrtRedirectHandler()
        request = urllib.request.Request("https://file0.assrt.net/onthefly/602333/-/1/x.srt")

        for target in ("http://127.0.0.1/admin", "http://assrt.net/download/failed/x", "https://example.com/x.srt"):
            with self.subTest(target=target):
                self.assertIsNone(handler.redirect_request(request, None, 302, "Found", {}, target))
        followed = handler.redirect_request(request, None, 302, "Found", {}, "https://assrt.net/download/failed/x")
        self.assertEqual(followed.full_url, "https://assrt.net/download/failed/x")

    def test_search_drops_rows_for_a_different_episode(self):
        search = {
            "sub": {
                "subs": [
                    {"id": 74001, "videoname": "Rick.and.Morty.S06E03.1080p.WEB.h264-ETHEL", "lang": {"langlist": {"langeng": 1}}},
                    {"id": 74002, "videoname": "Rick.and.Morty.S06E02.1080p.WEB.h264-ETHEL", "lang": {"langlist": {"langeng": 1}}},
                ]
            }
        }
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else search
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 6, "episode": 2},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["74002"])

    def _search_release_names(self, names, season, episode):
        search = {
            "sub": {
                "subs": [
                    {"id": 75000 + index, "videoname": name, "lang": {"langlist": {"langeng": 1}}}
                    for index, name in enumerate(names)
                ]
            }
        }
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else search
        provider._sleep = lambda seconds: None
        results = provider.search(
            {"kind": "episode", "series": "Show", "season": season, "episode": episode},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )
        return [item["release_info"] for item in results]

    def test_search_keeps_multi_episode_rows_only_for_the_episodes_they_give(self):
        cases = (
            ("Show.S01E01-E02.1080p.WEB", 2, True),
            ("Show.S01E01-02.1080p.WEB", 2, True),
            ("Show.S01E01.E02.1080p.WEB", 2, True),
            ("Show.S01E01E02.1080p.WEB", 1, True),
            ("Show.S01E01E02.1080p.WEB", 2, True),
            ("Show.S01E01E02.1080p.WEB", 3, False),
            ("Show.S01E01+E02.1080p.WEB", 2, True),
            # A range covers the episodes between its ends; a chained tag lists only its own.
            ("Show.S01E01-E03.1080p.WEB", 2, True),
            ("Show.S01E01E03.1080p.WEB", 2, False),
            ("Show.S01E01-E24.1080p.WEB", 12, True),
            ("Show.S01E01-E24.1080p.WEB", 25, False),
            # A resolution after a hyphen is not the end of a range.
            ("Show.S01E01-720p.WEB", 2, False),
            ("Show.S01E01-1080p.WEB", 2, False),
            ("Show.S01E02-720p.WEB", 2, True),
            ("Show.S02E01-E02.1080p.WEB", 2, False),
            # A spaced hyphen is a title separator unless an E follows it.
            ("Show.S01E05 - 10 Things I Hate", 5, True),
            ("Show.S01E05 - 10 Things I Hate", 7, False),
            ("Show.S01E01 - E03.1080p.WEB", 2, True),
            # Tags that touch a Chinese title, an underscore or a split season still count.
            ("剧集S01E01E02中英字幕", 2, True),
            ("剧集S01E01E02中英字幕", 3, False),
            ("Show_S01E03_1080p", 2, False),
            ("Show.S01.E03.1080p.WEB", 2, False),
            ("Show.S01.E02.1080p.WEB", 2, True),
            ("Show.S01-E03.1080p.WEB", 2, False),
            ("Show.S01 - E02 - Title", 2, True),
            # A tilde reads as a hyphen, in its ASCII, full-width and wave-dash
            # forms, and a comma chains like a dot.
            ("Show.S01E01~E03.1080p.WEB", 2, True),
            ("Show.S01E01~03.1080p.WEB", 2, True),
            ("Show.S01E01～E02.1080p.WEB", 2, True),
            ("剧集S01E01〜E03中字", 2, True),
            ("剧集S01E01〜E03中字", 4, False),
            ("Show.S01E05 ~ 10 Things I Hate", 7, False),
            ("Show.S01E01,E02.1080p.WEB", 2, True),
            ("Show.S01E01,E03.1080p.WEB", 2, False),
            # Chinese names join a range with "至" or "到" ("to"), and some use
            # an en or em dash.
            ("剧集S01E01至E05中字", 3, True),
            ("剧集S01E01至E05中字", 6, False),
            ("剧集S01E01到E05", 5, True),
            ("剧集S01E01至05中字", 4, True),
            ("Show.S01E01\N{EN DASH}E05.1080p.WEB", 3, True),
            ("Show.S01E01\N{EM DASH}E05.1080p.WEB", 3, True),
            ("Show.S01E01\N{EN DASH}E05.1080p.WEB", 6, False),
            ("Show.S01E05 \N{EN DASH} 10 Things I Hate", 7, False),
            # A bit depth after a hyphen is not the end of a range either.
            ("Show.S01E05-10-bit.1080p", 5, True),
            ("Show.S01E05-10-bit.1080p", 7, False),
            ("Show.S01E05-8-bit.1080p", 6, False),
            ("Show.S01E05-10.Bit.1080p", 7, False),
            # A range can repeat its season at the far end, but only the same season.
            ("Show.S01E01-S01E03.1080p.WEB", 2, True),
            ("Show.S01E01-S01E03.1080p.WEB", 4, False),
            ("Show.S01E01 - S01E03.1080p.WEB", 2, True),
            ("Show.S01E01~S1E03.1080p.WEB", 2, True),
            ("剧集S01E01至S01E05中字", 4, True),
            ("Show.S01E09-S02E02.1080p.WEB", 10, False),
        )
        for name, episode, kept in cases:
            with self.subTest(name=name, episode=episode):
                self.assertEqual(self._search_release_names([name], 1, episode), [name] if kept else [])

    def test_search_reads_only_the_ends_of_a_very_long_range(self):
        name = "Show.S01E01-E150.WEB"

        self.assertEqual(self._search_release_names([name], 1, 150), [name])
        self.assertEqual(self._search_release_names([name], 1, 75), [])

    def test_long_chained_tags_from_uploaders_are_read_quickly(self):
        # Zero-padded continuations must each parse one way. When they did not,
        # every extra "E001" tripled the time, and names this long took most of
        # a minute, past the host's worker deadline.
        chain = "E001" * 14
        detail = {"sub": {"subs": [{"filelist": [{"f": f"Ep01{chain.lower()}x.srt", "url": "https://file0.assrt.net/x"}]}]}}

        started = time.perf_counter()
        self._search_release_names([f"Show.S01E01{chain}x"], 1, 2)
        self.mod.select_download_file(detail, {"season": 1, "episode": 2, "language_code": "eng"})

        self.assertLess(time.perf_counter() - started, 1.0)

    def test_derive_matches_reads_the_season_from_contiguous_tags(self):
        video = {"kind": "episode", "series": "Rick and Morty", "season": 6, "episode": 2}
        for name in (
            "Rick.and.Morty.S06E02.1080p.WEB",
            "Rick.and.Morty.S06E01E02.1080p.WEB",
            "Rick.and.Morty.S06E01-E02.1080p.WEB",
            "瑞克和莫蒂S06E02中英",
        ):
            with self.subTest(name=name):
                matches = self.mod.derive_matches(video, name)
                self.assertIn("season", matches)
                self.assertIn("episode", matches)
        self.assertNotIn("season", self.mod.derive_matches(video, "Rick.and.Morty.S16E02.1080p.WEB"))

    def test_derive_matches_gives_no_episode_to_a_tag_it_cannot_read(self):
        # These tags still name one episode, so they must not pass as a season
        # pack that fits every episode of the season.
        video = {"kind": "episode", "series": "Show", "season": 1, "episode": 5}
        for name in (
            "Show.S01E01v2.1080p",
            "Show.S01E01E02v2.1080p",
            "Show.S01E01a.1080p",
            "Show.S01E01HDTV",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.mod.derive_matches(video, name), ["series"])
        self.assertEqual(self.mod.derive_matches(video, "Show.S01.E01v2.1080p"), ["series", "season"])
        self.assertEqual(self.mod.derive_matches(video, "Show.S01-E01.1080p"), ["series", "season"])
        self.assertEqual(self.mod.derive_matches(video, "Show.S01-E05.1080p"), ["series", "season", "episode"])
        for name in ("Show.S01.1080p.WEB", "Show.Season.1.Complete", "Show.S01中英字幕"):
            with self.subTest(name=name):
                self.assertEqual(self.mod.derive_matches(video, name), ["series", "season", "episode"])

    def test_download_reads_a_pack_member_by_its_own_name_before_its_folder(self):
        for separator in ("/", "\\"):
            files = [
                {
                    "f": f"Show.S01E01-E10{separator}Show.S01E{episode:02d}.eng.srt",
                    "url": f"https://file0.assrt.net/e{episode:02d}",
                }
                for episode in range(1, 11)
            ]
            detail = {"sub": {"subs": [{"filelist": files}]}}
            for episode in (1, 5, 10):
                with self.subTest(separator=separator, episode=episode):
                    selected = self.mod.select_download_file(detail, {"season": 1, "episode": episode, "language_code": "eng"})
                    self.assertEqual(selected["url"], f"https://file0.assrt.net/e{episode:02d}")
        # A member whose own name gives no episode is read by its folder.
        files = [
            {"f": "Show.S01E03/Show.eng.srt", "url": "https://file0.assrt.net/folder-e03"},
            {"f": "Show.S01E04/Show.eng.srt", "url": "https://file0.assrt.net/folder-e04"},
            {"f": "Season 1/Show.E06.eng.srt", "url": "https://file0.assrt.net/season1-e06"},
            {"f": "Season 2/Show.E06.eng.srt", "url": "https://file0.assrt.net/season2-e06"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        expected = {(1, 4): "folder-e04", (1, 6): "season1-e06", (2, 6): "season2-e06", (1, 5): None}
        for (season, episode), url in expected.items():
            with self.subTest(season=season, episode=episode):
                selected = self.mod.select_download_file(detail, {"season": season, "episode": episode, "language_code": "eng"})
                if url is None:
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(selected["url"], f"https://file0.assrt.net/{url}")
        # A member named only by its episode takes the season from the tag on
        # its folder, whether that tag names one episode or a range.
        files = [
            {"f": "Show.S02E05/Show.E05.eng.srt", "url": "https://file0.assrt.net/s02-e05"},
            {"f": "Show.S01E05/Show.E05.eng.srt", "url": "https://file0.assrt.net/s01-e05"},
            {"f": "Show.S04E01-E10/Show.E07.eng.srt", "url": "https://file0.assrt.net/s04-e07"},
            {"f": "Show.S03E01-E10/Show.E07.eng.srt", "url": "https://file0.assrt.net/s03-e07"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        expected = {(1, 5): "s01-e05", (2, 5): "s02-e05", (3, 7): "s03-e07", (4, 7): "s04-e07", (3, 5): None}
        for (season, episode), url in expected.items():
            with self.subTest(season=season, episode=episode):
                selected = self.mod.select_download_file(detail, {"season": season, "episode": episode, "language_code": "eng"})
                if url is None:
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(selected["url"], f"https://file0.assrt.net/{url}")

    def test_download_picks_a_multi_episode_pack_member_for_each_episode_it_lists(self):
        files = [
            {"f": "Show.S01E01E02.eng.srt", "url": "https://file0.assrt.net/s01e01e02"},
            {"f": "Show.S01E03-E04.eng.srt", "url": "https://file0.assrt.net/s01e03-e04"},
            {"f": "Show.E05E06.eng.srt", "url": "https://file0.assrt.net/e05e06"},
            {"f": "Show_Ep07-08_eng.srt", "url": "https://file0.assrt.net/ep07-08"},
            # No member names E10, so the one whose range spans it answers, as
            # search already offered this subtitle for E10.
            {"f": "Show.S01E09-E11.eng.srt", "url": "https://file0.assrt.net/s01e09-e11"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        expected = {
            1: "s01e01e02",
            2: "s01e01e02",
            3: "s01e03-e04",
            4: "s01e03-e04",
            5: "e05e06",
            6: "e05e06",
            7: "ep07-08",
            8: "ep07-08",
            9: "s01e09-e11",
            10: "s01e09-e11",
            11: "s01e09-e11",
            12: None,
        }
        for episode, url in expected.items():
            with self.subTest(episode=episode):
                selected = self.mod.select_download_file(detail, {"season": 1, "episode": episode, "language_code": "eng"})
                if url is None:
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(selected["url"], f"https://file0.assrt.net/{url}")
        self.assertIsNone(self.mod.select_download_file(detail, {"season": 2, "episode": 2, "language_code": "eng"}))

    def test_download_reads_a_pack_member_range_that_repeats_its_season(self):
        files = [
            {"f": "Show.S01E01-S01E03.eng.srt", "url": "https://file0.assrt.net/s01e01-s01e03"},
            {"f": "Show.S01E04.eng.srt", "url": "https://file0.assrt.net/s01e04"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        expected = {1: "s01e01-s01e03", 2: "s01e01-s01e03", 3: "s01e01-s01e03", 4: "s01e04", 5: None}
        for episode, url in expected.items():
            with self.subTest(episode=episode):
                selected = self.mod.select_download_file(detail, {"season": 1, "episode": episode, "language_code": "eng"})
                if url is None:
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(selected["url"], f"https://file0.assrt.net/{url}")

    def test_download_does_not_read_a_bit_depth_as_a_pack_member_range(self):
        files = [{"f": "Show.S01E05-10-bit.eng.srt", "url": "https://file0.assrt.net/s01e05-10bit"}]
        detail = {"sub": {"subs": [{"filelist": files}]}}

        selected = self.mod.select_download_file(detail, {"season": 1, "episode": 5, "language_code": "eng"})
        self.assertEqual(selected["url"], "https://file0.assrt.net/s01e05-10bit")
        self.assertIsNone(self.mod.select_download_file(detail, {"season": 1, "episode": 7, "language_code": "eng"}))

    def test_download_prefers_a_member_naming_the_episode_over_a_range_spanning_it(self):
        files = [
            {"f": "Show.S01E01-E03.eng.srt", "url": "https://file0.assrt.net/s01e01-e03"},
            {"f": "Show.S01E02.eng.srt", "url": "https://file0.assrt.net/s01e02"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}

        selected = self.mod.select_download_file(detail, {"season": 1, "episode": 2, "language_code": "eng"})

        self.assertEqual(selected["url"], "https://file0.assrt.net/s01e02")

    def test_download_prefers_a_member_made_for_the_episode_alone_over_a_combined_one(self):
        # A combined subtitle is timed for the joined video, so it only answers
        # when no member was made for the episode alone.
        packs = (
            (
                ["Show.S01E01E02.eng.srt", "Show.S01E01.eng.srt", "Show.S01E02.eng.srt"],
                {1: "Show.S01E01.eng.srt", 2: "Show.S01E02.eng.srt", 3: None},
            ),
            (
                ["Show.S01E01-E03.eng.srt", "Show.S01E03.eng.srt"],
                {1: "Show.S01E01-E03.eng.srt", 2: "Show.S01E01-E03.eng.srt", 3: "Show.S01E03.eng.srt"},
            ),
            (
                ["Show.S01E01-E03.eng.srt", "Show.S01E01E02.eng.srt", "Show.S01E03.eng.srt"],
                {1: "Show.S01E01-E03.eng.srt", 2: "Show.S01E01E02.eng.srt", 3: "Show.S01E03.eng.srt"},
            ),
        )
        for names, expected in packs:
            detail = {"sub": {"subs": [{"filelist": [{"f": name, "url": f"https://file0.assrt.net/{name}"} for name in names]}]}}
            for episode, name in expected.items():
                with self.subTest(names=names, episode=episode):
                    selected = self.mod.select_download_file(detail, {"season": 1, "episode": episode, "language_code": "eng"})
                    if name is None:
                        self.assertIsNone(selected)
                    else:
                        self.assertEqual(selected["f"], name)

    def test_download_falls_back_to_a_wider_member_in_the_requested_language(self):
        files = [
            {"f": "Show.S01E01-E03.eng.srt", "url": "https://file0.assrt.net/s01e01-e03-eng"},
            {"f": "Show.S01E01E02.cht.srt", "url": "https://file0.assrt.net/s01e01e02-cht"},
            {"f": "Show.S01E02.chs.srt", "url": "https://file0.assrt.net/s01e02-chs"},
        ]
        detail = {"sub": {"subs": [{"filelist": files}]}}
        expected = {"eng": "s01e01-e03-eng", "cht": "s01e01e02-cht", "chs": "s01e02-chs"}
        for language_code, url in expected.items():
            with self.subTest(language_code=language_code):
                selected = self.mod.select_download_file(detail, {"season": 1, "episode": 2, "language_code": language_code})
                self.assertEqual(selected["url"], f"https://file0.assrt.net/{url}")

    def test_download_fetches_a_lone_range_member_for_an_episode_inside_it(self):
        detail = {
            "sub": {
                "subs": [
                    {
                        "id": 75102,
                        "filelist": [
                            {"f": "Show.S01E09-E11.eng.srt", "url": "https://file0.assrt.net/download/s01e09-e11-eng.srt"},
                        ],
                    }
                ]
            }
        }
        provider = self.mod.AssrtProvider()
        fetched = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail
        provider._http_get_bytes = lambda url, timeout=15, config=None: fetched.append(url) or b"1\n00:00:01,000 --> 00:00:02,000\nTen\n"
        provider._sleep = lambda seconds: None

        provider.download(
            {"subtitle_id": "75102", "language_code": "eng", "season": 1, "episode": 10, "filename": "show.srt"},
            {"alpha3": "eng"},
            {"token": "secret-token"},
        )

        self.assertEqual(fetched, ["https://file0.assrt.net/download/s01e09-e11-eng.srt"])

    def test_download_fetches_the_two_episode_member_for_its_second_episode(self):
        detail = {
            "sub": {
                "subs": [
                    {
                        "id": 75101,
                        "filelist": [
                            {"f": "Show.S01E01E02.eng.srt", "url": "https://file0.assrt.net/download/s01e01e02-eng.srt"},
                            {"f": "Show.S01E03.eng.srt", "url": "https://file0.assrt.net/download/s01e03-eng.srt"},
                        ],
                    }
                ]
            }
        }
        provider = self.mod.AssrtProvider()
        fetched = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail
        provider._http_get_bytes = lambda url, timeout=15, config=None: fetched.append(url) or b"1\n00:00:01,000 --> 00:00:02,000\nTwo\n"
        provider._sleep = lambda seconds: None

        provider.download(
            {"subtitle_id": "75101", "language_code": "eng", "season": 1, "episode": 2, "filename": "show.srt"},
            {"alpha3": "eng"},
            {"token": "secret-token"},
        )

        self.assertEqual(fetched, ["https://file0.assrt.net/download/s01e01e02-eng.srt"])

    def test_search_skips_forced_only_and_hi_only_requests(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        # Assrt exposes no forced or HI metadata, so it cannot satisfy either variant.
        for flag in ("forced", "hi"):
            with self.subTest(flag=flag):
                results = provider.search(
                    {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
                    [{"alpha3": "eng", flag: True}],
                    {"token": "secret-token"},
                )
                self.assertEqual(results, [])

    def test_search_emits_country_alpha2_for_chinese_variants(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_RICK
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "zho", "country_alpha2": "TW"}],
            {"token": "secret-token"},
        )

        # The host builds the result Language from country_alpha2 only.
        self.assertEqual(
            {item["provider_payload"]["subtitle_id"]: item["language"].get("country_alpha2") for item in results},
            {"71001": "CN", "71002": "TW"},
        )
        self.assertFalse(any("country" in item["language"] for item in results))

    def test_search_reads_current_schema_rows(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_CURRENT
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # A current-schema row carries "fileid" instead of "id", "sub_name"
        # instead of "videoname", and "m_langn" instead of the "lang" block.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73005"])
        self.assertEqual(results[0]["release_info"], "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL")
        self.assertEqual(results[0]["language"]["alpha3"], "zho")
        self.assertEqual(results[0]["language"]["country_alpha2"], "CN")

    def test_search_reads_a_single_string_m_langn(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_CURRENT_STRING_M_LANGN
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73006"])

    def test_search_matches_current_schema_variant_keys(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_CURRENT_TRADITIONAL_ONLY
        provider._sleep = lambda seconds: None

        # "langcht" claims the Traditional variant only, so a Traditional
        # request reads the row and a Simplified one does not. Reading "m_langn"
        # is what the Traditional half proves: ignoring it would leave both
        # requests empty.
        traditional = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "TW"}],
            {"token": "secret-token"},
        )
        simplified = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in traditional], ["73007"])
        self.assertEqual(traditional[0]["language"]["country_alpha2"], "TW")
        self.assertEqual(simplified, [])

    def test_search_reads_both_language_sources_of_a_mixed_row(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_MIXED_LANGUAGE_SOURCES
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # The legacy "lang" block and "m_langn" are both read, so a row offering
        # its English through the former and its Chinese through the latter
        # yields a candidate for each language.
        self.assertEqual({item["language"]["alpha3"] for item in results}, {"zho", "eng"})
        self.assertEqual({item["provider_payload"]["subtitle_id"] for item in results}, {"73008"})

    def test_search_dedupes_a_language_key_read_twice(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_DUPLICATE_LANGUAGE_SOURCES
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # The same key read from the legacy "lang" block and from "m_langn" is
        # one language, so the row yields a single candidate.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73012"])

    def test_search_dedupes_fileid_rows_read_twice(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_DUPLICATE_FILEID_ROWS
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # Two rows sharing one "fileid" are one subtitle listed twice, so each
        # requested language still yields a single candidate.
        self.assertEqual(
            [(item["provider_payload"]["subtitle_id"], item["language"]["alpha3"]) for item in results],
            [("73022", "zho"), ("73022", "eng")],
        )

    def test_search_reads_langdou_from_m_langn_as_chinese_only(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_CURRENT_BILINGUAL
        provider._sleep = lambda seconds: None

        chinese = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )
        english = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # "langdou" read from "m_langn" still claims only the Chinese half of a
        # bilingual subtitle; English needs its own "langeng" entry.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in chinese], ["73013"])
        self.assertEqual(chinese[0]["language"]["country_alpha2"], "CN")
        self.assertEqual(english, [])

    def test_search_ignores_non_string_m_langn_entries(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_NONSTRING_M_LANGN
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # A number inside "m_langn" is not a language key, so the row carrying
        # only numbers stays out and the mixed row yields one candidate.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73015"])

    def test_search_ignores_anchored_keys_that_name_no_language(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_ANCHORED_LANGUAGE_KEYS
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # "langchs2" and "langlist" have the shape of a key but name no language,
        # and a trailing newline must not smuggle "langchs" through, so only the
        # "langchs" row yields a candidate.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73017"])

    def test_search_skips_rows_without_id_or_fileid(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_WITHOUT_ID
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(results, [])

    def test_search_prefers_id_over_fileid(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_ID_AND_FILEID
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # "fileid" is a fallback for rows without "id", so a row carrying both is
        # downloaded through its "id".
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73009"])

    def test_search_reads_fileid_when_id_is_empty(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_EMPTY_ID_WITH_FILEID
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # An empty "id" is as good as none, so the row falls back to "fileid"
        # instead of producing a candidate that downloads with an empty id.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73018"])

    def test_search_skips_rows_with_empty_id_and_empty_fileid(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_WITHOUT_ID
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}, {"alpha3": "eng"}],
            {"token": "secret-token"},
        )

        # An empty "id" with an empty "fileid" leaves nothing to download with,
        # so the row yields no candidate for any requested language.
        self.assertEqual(results, [])

    def test_search_prefers_videoname_over_sub_name(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_VIDEONAME_AND_SUB_NAME
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # "sub_name" is a fallback for rows without "videoname", so a row
        # carrying both is titled by its "videoname".
        self.assertEqual([item["release_info"] for item in results], ["Rick.and.Morty.S07E10.1080p.BluRay.x264-ETHEL"])

    def test_search_uses_sub_name_when_videoname_is_meaningless(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_MEANINGLESS_VIDEONAME_WITH_SUB_NAME
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # A meaningless "videoname" is no title, so the row is titled by its
        # "sub_name" instead.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73011"])
        self.assertEqual(results[0]["release_info"], "Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL")

    def test_search_reads_sub_name_when_native_name_is_empty(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_EMPTY_NATIVE_NAME
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # An empty "native_name", alone or inside a list, hides a valid
        # "sub_name", so each row falls through to that title instead.
        self.assertEqual(
            {item["provider_payload"]["subtitle_id"] for item in results},
            {"73019", "73020", "73021"},
        )
        self.assertEqual(
            {item["release_info"] for item in results},
            {"Rick.and.Morty.S07E10.1080p.WEB.h264-ETHEL"},
        )

    def test_search_prefers_native_name_over_sub_name(self):
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else SEARCH_NATIVE_NAME_AND_SUB_NAME
        provider._sleep = lambda seconds: None

        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        # A native title read past the empty entries of its list outranks
        # "sub_name", so the row is titled by the native release and not by the
        # current-schema fallback.
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73023"])
        self.assertEqual(results[0]["release_info"], "Rick.and.Morty.S07E10.720p.WEB.x264-GalaxyTV")

    def test_download_uses_current_schema_fileid_as_detail_id(self):
        provider = self.mod.AssrtProvider()
        calls = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            calls.append(url)
            if "/user/quota" in url:
                return QUOTA
            if "/sub/search" in url:
                return SEARCH_CURRENT
            return DETAIL_CURRENT

        provider._http_get_json = json_stub
        provider._http_get_bytes = lambda url, timeout=15, config=None: b"1\n00:00:01,000 --> 00:00:02,000\nCurrent schema\n"
        provider._sleep = lambda seconds: None
        results = provider.search(
            {"kind": "episode", "series": "Rick and Morty", "season": 7, "episode": 10},
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["73005"])
        result = provider.download(
            results[0]["provider_payload"],
            {"alpha3": "zho", "country_alpha2": "CN"},
            {"token": "secret-token"},
        )

        # The quota is cached from the search, so the third call is the detail
        # lookup, which must use the row's "fileid" as its id.
        self.assertEqual(_query(calls[2])["id"], "73005")
        self.assertIn(b"Current schema", base64.b64decode(result["content_b64"]))
        self.assertEqual(result["format"], "srt")

    def test_episode_falls_back_to_alternative_series(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 0, "sub": {"subs": {}}},
            {"status": 0, "sub": {"subs": {}}},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 81001,
                            "sub_name": "Other.Alt.Title.S02E09.1080p.WEB",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "episode",
                "series": "The Eminence in Shadow",
                "season": 2,
                "episode": 9,
                "alternative_series": ["Kage no Jitsuryokusha ni Naritakute!", "Other Alt Title"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(
            queries,
            [
                "The Eminence in Shadow S02E09",
                "Kage no Jitsuryokusha ni Naritakute S02E09",
                "Other Alt Title S02E09",
            ],
        )
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["81001"])
        self.assertIn("series", results[0]["matches"])

    def test_episode_stops_at_first_alternative_with_results(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 0, "sub": {"subs": {}}},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 81002,
                            "sub_name": "Kage.no.Jitsuryokusha.ni.Naritakute.S02E09.1080p",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
            {"status": 0, "sub": {"subs": {}}},
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "episode",
                "series": "The Eminence in Shadow",
                "season": 2,
                "episode": 9,
                "alternative_series": ["Kage no Jitsuryokusha ni Naritakute!", "Other Alt Title"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(
            queries,
            [
                "The Eminence in Shadow S02E09",
                "Kage no Jitsuryokusha ni Naritakute S02E09",
            ],
        )
        self.assertEqual(len(results), 1)

    def test_movie_falls_back_to_alternative_titles_and_dedupes(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 0, "sub": {"subs": {}}},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 81003,
                            "sub_name": "Hou.Shi.2026.1080p.WEB-DL",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "movie",
                "title": "Backrooms",
                "year": 2026,
                "alternative_titles": ["Hou Shi", "Backrooms"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["Backrooms 2026", "Hou Shi 2026"])
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])

    def test_absent_alternative_titles_and_series_degrade_gracefully(self):
        # Older hosts omit alternative_titles and alternative_series from video payloads.
        for video, expected_queries in (
            (
                {"kind": "movie", "title": "Backrooms", "year": 2026},
                ["Backrooms 2026"],
            ),
            (
                {"kind": "movie", "title": "Backrooms", "year": 2026, "alternative_titles": None},
                ["Backrooms 2026"],
            ),
            (
                {"kind": "episode", "series": "Solo Show", "season": 1, "episode": 2},
                ["Solo Show S01E02", "Solo Show"],
            ),
            (
                {"kind": "episode", "series": "Solo Show", "season": 1, "episode": 2, "alternative_series": []},
                ["Solo Show S01E02", "Solo Show"],
            ),
        ):
            with self.subTest(video=video):
                provider = self.mod.AssrtProvider()
                queries = []

                def stub(url, timeout=15, config=None, qlist=queries):
                    del timeout, config
                    if "/user/quota" in url:
                        return QUOTA
                    qlist.append(_query(url)["q"])
                    return {"status": 0, "sub": {"subs": {}}}

                provider._http_get_json = stub
                provider._sleep = lambda seconds: None
                results = provider.search(video, [{"alpha3": "zho"}], {"token": "secret-token"})
                self.assertEqual(results, [])
                self.assertEqual(queries, expected_queries)

    def test_query_strips_punctuation_that_causes_30002(self):
        provider = self.mod.AssrtProvider()
        queries = []

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 81004,
                            "sub_name": "KonoSuba.S02E03.1080p",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            }

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        provider.search(
            {
                "kind": "episode",
                "series": "KonoSuba \u2013 God\u2019s blessing on this wonderful world!!",
                "season": 2,
                "episode": 3,
            },
            [{"alpha3": "zho"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["KonoSuba God s blessing on this wonderful world S02E03"])

    def test_search_30002_error_falls_back_to_next_title_without_raising(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 30002, "errmsg": "search engine is unavailable"},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 81005,
                            "sub_name": "Kono.Subarashii.S02E03.1080p",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "episode",
                "series": "KonoSuba",
                "season": 2,
                "episode": 3,
                "alternative_series": ["Kono Subarashii"],
            },
            [{"alpha3": "zho"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["KonoSuba S02E03", "Kono Subarashii S02E03"])
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["81005"])

    def test_search_30002_on_all_queries_returns_empty_and_is_not_cached(self):
        provider = self.mod.AssrtProvider()
        calls = []

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            calls.append(_query(url)["q"])
            return {"status": 30002, "errmsg": "search engine is unavailable"}

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        video = {"kind": "episode", "series": "Show", "season": 1, "episode": 1}

        self.assertEqual(provider.search(video, [{"alpha3": "zho"}], {"token": "secret-token"}), [])
        self.assertEqual(calls, ["Show S01E01", "Show"])
        # A transient 30002 bare-title response must not be cached.
        self.assertEqual(provider._title_cache, {})

    def test_traditional_does_not_satisfy_plain_chinese(self):
        provider = self.mod.AssrtProvider()
        search_cht = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 82001,
                        "videoname": "Some.Movie.2024.1080p.WEB-DL",
                        "lang": {"langlist": {"langcht": True}},
                    }
                ]
            },
        }
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else search_cht
        provider._sleep = lambda seconds: None
        video = {"kind": "movie", "title": "Some Movie", "year": 2024}

        # Bazarr requests Simplified Chinese as plain "zho"; Traditional ("langcht" / zho-TW)
        # must not satisfy plain "zho".
        self.assertEqual(provider.search(video, [{"alpha3": "zho"}], {"token": "secret-token"}), [])

        results = provider.search(
            video,
            [{"alpha3": "zho"}, {"alpha3": "zho", "country_alpha2": "TW"}],
            {"token": "secret-token"},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["language"]["alpha3"], "zho")
        self.assertEqual(results[0]["language"].get("country_alpha2"), "TW")

    def test_detail_picks_script_keyword_and_prefers_single_language(self):
        names = (
            "CHS-ENG.Some.Movie.2024.srt",
            "CHT.Some.Movie.2024.srt",
            "CHT-ENG.Some.Movie.2024.srt",
            "CHS.Some.Movie.2024.srt",
        )
        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "url": "https://file0.assrt.net/download/7/pack.zip",
                        "filelist": [
                            {"f": name, "url": f"https://file0.assrt.net/onthefly/7/-/{idx}/{name}"}
                            for idx, name in enumerate(names)
                        ],
                    }
                ]
            },
        }

        picked_chs = self.mod.select_download_file(detail, {"language_code": "chs"})
        picked_cht = self.mod.select_download_file(detail, {"language_code": "cht"})
        self.assertEqual(picked_chs["f"], "CHS.Some.Movie.2024.srt")
        self.assertEqual(picked_cht["f"], "CHT.Some.Movie.2024.srt")

    def test_detail_picks_cjk_script_keywords_and_sc_tc_fansub_markers(self):
        cjk_detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "filelist": [
                            {"f": "\u7e41\u4f53.Some.Movie.2024.srt", "url": "https://file0.assrt.net/cht"},
                            {"f": "\u7b80\u4f53.Some.Movie.2024.srt", "url": "https://file0.assrt.net/chs"},
                        ]
                    }
                ]
            },
        }
        self.assertEqual(
            self.mod.select_download_file(cjk_detail, {"language_code": "chs"})["url"],
            "https://file0.assrt.net/chs",
        )
        self.assertEqual(
            self.mod.select_download_file(cjk_detail, {"language_code": "cht"})["url"],
            "https://file0.assrt.net/cht",
        )

        fansub_detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "filelist": [
                            {
                                "f": "[VCB-Studio] Foo [03][Ma10p_1080p][x265_flac_aac].KissSub&FZSD-TC.ass",
                                "url": "https://file0.assrt.net/tc",
                            },
                            {
                                "f": "[VCB-Studio] Foo [03][Ma10p_1080p][x265_flac_aac].KissSub&FZSD-SC.ass",
                                "url": "https://file0.assrt.net/sc",
                            },
                        ]
                    }
                ]
            },
        }
        self.assertEqual(
            self.mod.select_download_file(fansub_detail, {"language_code": "chs"})["url"],
            "https://file0.assrt.net/sc",
        )
        self.assertEqual(
            self.mod.select_download_file(fansub_detail, {"language_code": "cht"})["url"],
            "https://file0.assrt.net/tc",
        )

        # A TC-only fansub pack must not satisfy a Simplified Chinese request.
        tc_only_detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "filelist": [
                            {
                                "f": "[VCB-Studio] Foo [03].KissSub-TC.ass",
                                "url": "https://file0.assrt.net/tc",
                            }
                        ]
                    }
                ]
            },
        }
        self.assertIsNone(self.mod.select_download_file(tc_only_detail, {"language_code": "chs"}))

    def test_per_file_493_falls_back_to_zip_archive_with_gbk_member(self):
        member = "\u7b80\u4f53.Some.Movie.2024.srt"
        srt_bytes = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nHello subtitle\r\n\r\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            # Zip entry without the UTF-8 flag stores GBK bytes decoded as cp437.
            archive.writestr(zipfile.ZipInfo(member.encode("gbk").decode("cp437")), srt_bytes)

        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 83001,
                        "url": "http://file0.assrt.net/download/83001/pack.zip",
                        "filelist": [
                            {"f": member, "url": f"https://file0.assrt.net/onthefly/83001/-/0/{member}"}
                        ],
                    }
                ]
            },
        }
        provider = self.mod.AssrtProvider()
        fetched = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail

        def bytes_stub(url, timeout=15, config=None):
            del timeout, config
            fetched.append(url)
            if "/onthefly/" in url:
                raise urllib.error.HTTPError(url, 493, "Blocked", {}, io.BytesIO(b""))
            return buf.getvalue()

        provider._http_get_bytes = bytes_stub
        provider._sleep = lambda seconds: None

        result = provider.download(
            {"subtitle_id": "83001", "language_code": "chs", "filename": "movie.srt"},
            {"alpha3": "zho"},
            {"token": "secret-token"},
        )

        self.assertEqual(
            fetched,
            [
                f"https://file0.assrt.net/onthefly/83001/-/0/{member}",
                "https://file0.assrt.net/download/83001/pack.zip",
            ],
        )
        decoded = base64.b64decode(result["content_b64"])
        self.assertIn(b"Hello subtitle", decoded)
        self.assertNotIn(b"\r\n", decoded)
        self.assertEqual(result["format"], "srt")

    def test_per_file_493_falls_back_to_host_archive_payload_for_rar_and_7z(self):
        member = "Show.S02E03.chs.ass"
        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 83002,
                        "url": "https://file0.assrt.net/download/83002/pack.rar",
                        "filelist": [
                            {"f": member, "url": f"https://file0.assrt.net/onthefly/83002/-/0/{member}"}
                        ],
                    }
                ]
            },
        }
        for magic in (b"Rar!\x1a\x07\x00fake-rar-body", b"7z\xbc\xaf\x27\x1cfake-7z-body"):
            with self.subTest(magic=magic[:4]):
                provider = self.mod.AssrtProvider()
                provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail

                def bytes_stub(url, timeout=15, config=None, body=magic):
                    del timeout, config
                    if "/onthefly/" in url:
                        raise urllib.error.HTTPError(url, 493, "Blocked", {}, None)
                    return body

                provider._http_get_bytes = bytes_stub
                provider._sleep = lambda seconds: None
                payload = {
                    "subtitle_id": "83002",
                    "language_code": "chs",
                    "season": 2,
                    "episode": 3,
                    "filename": "show.ass",
                }
                result = provider.download(payload, {"alpha3": "zho"}, {"token": "secret-token"})

                self.assertEqual(base64.b64decode(result["archive_b64"]), magic)
                self.assertEqual(result["archive_sha256"], hashlib.sha256(magic).hexdigest())
                self.assertTrue(result["select_member"])
                self.assertEqual(result["season"], 2)
                self.assertEqual(result["episode"], 3)

                decision = provider.select_archive_member(
                    payload,
                    {"alpha3": "zho"},
                    ["Show.S02E02.chs.ass", "Show.S02E03.cht.ass", "folder/Show.S02E03.chs.ass"],
                    {"token": "secret-token"},
                )
                self.assertEqual(
                    decision,
                    {"member": "folder/Show.S02E03.chs.ass", "decision": "pin"},
                )

    def test_select_archive_member_cold_pins_matching_episode_and_rejects_mismatch(self):
        provider = self.mod.AssrtProvider()
        members = [
            "[VCB-Studio] Foo 2 [03][1080p].KissSub-TC.ass",
            "[VCB-Studio] Foo 2 [03][1080p].KissSub-SC.ass",
            "[VCB-Studio] Foo 2 [04][1080p].KissSub-SC.ass",
        ]
        self.assertEqual(
            provider.select_archive_member(
                {"subtitle_id": "12", "language_code": "chs", "season": 2, "episode": 3, "title_only": True},
                {"alpha3": "zho"},
                members,
                {"token": "secret-token"},
            ),
            {"member": "[VCB-Studio] Foo 2 [03][1080p].KissSub-SC.ass", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                {"subtitle_id": "12", "language_code": "cht", "season": 2, "episode": 3, "title_only": True},
                {"alpha3": "zho", "country_alpha2": "TW"},
                members,
                {"token": "secret-token"},
            ),
            {"member": "[VCB-Studio] Foo 2 [03][1080p].KissSub-TC.ass", "decision": "pin"},
        )
        self.assertEqual(
            provider.select_archive_member(
                {"subtitle_id": "12", "language_code": "chs", "season": 2, "episode": 9, "title_only": True},
                {"alpha3": "zho"},
                members,
                {"token": "secret-token"},
            ),
            {"member": None, "decision": "reject"},
        )

    def test_ambiguous_basename_falls_back_to_season_aware_member_selection(self):
        members = [
            "Season 1/Show.E01.chs.srt",
            "Season 2/Show.E01.chs.srt",
        ]
        # Direct helper must reject ambiguous bare basenames instead of pinning Season 1.
        self.assertIsNone(self.mod._match_archive_member_name(members, "Show.E01.chs.srt"))
        self.assertEqual(
            self.mod._match_archive_member_name(members, "Season 2/Show.E01.chs.srt"),
            "Season 2/Show.E01.chs.srt",
        )
        self.assertEqual(
            self.mod._match_archive_member_name(["Season 2/Show.E01.chs.srt"], "Show.E01.chs.srt"),
            "Season 2/Show.E01.chs.srt",
        )

        # select_archive_member with a remembered bare basename resolves Season 2 via season-aware filtering.
        provider = self.mod.AssrtProvider()
        payload = {"subtitle_id": "77", "language_code": "chs", "season": 2, "episode": 1}
        provider._remember_selected_file(payload, "Show.E01.chs.srt")
        self.assertEqual(
            provider.select_archive_member(payload, {"alpha3": "zho"}, members, {"token": "secret-token"}),
            {"member": "Season 2/Show.E01.chs.srt", "decision": "pin"},
        )

        # ZIP extraction also falls back to season-aware selection when wanted_name basename is ambiguous.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("Season 1/Show.E01.chs.srt", "1\n00:00:01,000 --> 00:00:02,000\nSeason 1\n")
            archive.writestr("Season 2/Show.E01.chs.srt", "1\n00:00:01,000 --> 00:00:02,000\nSeason 2\n")
        with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as archive:
            self.assertEqual(
                self.mod._find_zip_member(archive, "Show.E01.chs.srt", payload),
                "Season 2/Show.E01.chs.srt",
            )

    def test_per_file_493_rejects_archive_url_outside_assrt_hosts(self):
        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 83003,
                        "url": "https://evil.example/pack.zip",
                        "filelist": [
                            {"f": "x.srt", "url": "https://file0.assrt.net/onthefly/83003/-/0/x.srt"}
                        ],
                    }
                ]
            },
        }
        provider = self.mod.AssrtProvider()
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail
        provider._http_get_bytes = lambda url, timeout=15, config=None: (_ for _ in ()).throw(
            urllib.error.HTTPError(url, 493, "Blocked", {}, io.BytesIO(b""))
        )
        provider._sleep = lambda seconds: None

        with self.assertRaisesRegex(ValueError, "outside the Assrt file hosts"):
            provider.download(
                {"subtitle_id": "83003", "language_code": "chs", "filename": "x.srt"},
                {"alpha3": "zho"},
                {"token": "secret-token"},
            )

    def test_shared_rate_limit_paces_separate_provider_instances(self):
        sleeps = []
        with mock.patch.object(self.mod.time, "monotonic", return_value=1000.0):
            with mock.patch.object(self.mod, "_last_request", [995.0]):
                self.mod.throttle(5, sleep_fn=sleeps.append)
        self.assertEqual(sleeps, [7.0])

        # Two distinct AssrtProvider instances share one process-wide clock.
        p1 = self.mod.AssrtProvider()
        p2 = self.mod.AssrtProvider()
        p1_sleeps = []
        p2_sleeps = []
        p1._sleep = p1_sleeps.append
        p2._sleep = p2_sleeps.append
        search_ok = {
            "status": 0,
            "sub": {"subs": [{"id": 84001, "videoname": "Show.S01E01.WEB", "lang": {"langlist": {"langeng": 1}}}]},
        }
        quota_5 = {"status": 0, "user": {"quota": 5}}
        p1._http_get_json = lambda url, timeout=15, config=None: quota_5 if "/user/quota" in url else search_ok
        p2._http_get_json = lambda url, timeout=15, config=None: quota_5 if "/user/quota" in url else search_ok
        video = {"kind": "episode", "series": "Show", "season": 1, "episode": 1}

        now = [1000.0]

        def advance_p1(seconds):
            p1_sleeps.append(seconds)
            now[0] += seconds

        def advance_p2(seconds):
            p2_sleeps.append(seconds)
            now[0] += seconds

        p1._sleep = advance_p1
        p2._sleep = advance_p2

        with mock.patch.object(self.mod.time, "monotonic", side_effect=lambda: now[0]):
            with mock.patch.object(self.mod, "_last_request", [None]):
                p1.search(video, [{"alpha3": "eng"}], {"token": "secret-token"})
                now[0] = 1005.0
                p2.search(video, [{"alpha3": "eng"}], {"token": "secret-token"})

        self.assertEqual(p1_sleeps, [])
        self.assertEqual(p2_sleeps, [7.0])

    def test_pack_season_from_title(self):
        self.assertEqual(
            self.mod.pack_season("[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [Ma10p_1080p]"),
            2,
        )
        self.assertEqual(
            self.mod.pack_season("[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! [Ma10p_1080p]"),
            1,
        )
        self.assertEqual(self.mod.pack_season("\u3053\u306e\u7d20\u6674\u3089\u3057\u3044\u4e16\u754c\u306b\u795d\u798f\u3092\uff01\uff13"), 3)
        self.assertEqual(self.mod.pack_season("Spy x Family S2"), 2)
        self.assertEqual(self.mod.pack_season("Foo Season 03"), 3)
        self.assertEqual(self.mod.pack_season("Re:Zero 2nd Season"), 2)
        self.assertEqual(self.mod.pack_season("\u76fe\u4e4b\u52c7\u8005\u6210\u540d\u5f55 \u7b2c\u4e8c\u5b63"), 2)
        self.assertEqual(self.mod.pack_season("Show \u7b2c\u5341\u5b63"), 10)
        self.assertEqual(self.mod.pack_season("Show \u7b2c\u5341\u4e00\u5b63"), 11)
        self.assertEqual(self.mod.pack_season("Show \u7b2c\u4e8c\u5341\u5b63"), 20)
        self.assertEqual(self.mod.pack_season("Show \u3010\u7b2c\u4e8c\u5341\u4e09\u5b63\u3011 [1080p]"), 23)
        self.assertEqual(self.mod.pack_season("Show \u7b2c12\u5b63"), 12)
        self.assertEqual(self.mod.pack_season("Show [S02] [1080p]"), 2)
        self.assertEqual(self.mod.pack_season("Show (Season 2)"), 2)
        self.assertEqual(self.mod.pack_season("Show [2nd Season] [HEVC]"), 2)
        self.assertEqual(self.mod.pack_season("Show \u3010\u7b2c\u4e8c\u5b63\u3011 [1080p]"), 2)
        self.assertEqual(self.mod.pack_season("Show [5.1+2.0] [S02]"), 2)
        self.assertIsNone(self.mod.pack_season("Show [S01+S02] [1080p]"))
        self.assertIsNone(
            self.mod.pack_season("\u4e3a\u7f8e\u597d\u7684\u4e16\u754c\u732e\u4e0a\u795d\u798f\uff011+2+\u5267\u573a\u7248 [BDRip]")
        )

    def test_bare_title_pack_with_bracketed_season_matches_only_that_season(self):
        pack_s2 = "Example [S02] [1080p]"

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            q = _query(url)["q"]
            if "S0" in q:
                return {"status": 0, "sub": {"subs": {}}}
            return {
                "status": 0,
                "sub": {
                    "subs": [
                        {"id": 301, "videoname": pack_s2, "lang": {"langlist": {"langchs": True}}},
                    ]
                },
            }

        provider = self.mod.AssrtProvider()
        provider._http_get_json = json_stub
        provider._sleep = lambda seconds: None

        s1_video = {"kind": "episode", "series": "Example", "season": 1, "episode": 1}
        s2_video = {"kind": "episode", "series": "Example", "season": 2, "episode": 1}

        self.assertEqual(provider.search(s1_video, [{"alpha3": "zho"}], {"token": "secret-token"}), [])
        s2_results = provider.search(s2_video, [{"alpha3": "zho"}], {"token": "secret-token"})
        self.assertEqual([item["release_info"] for item in s2_results], [pack_s2])
        self.assertTrue(s2_results[0]["provider_payload"].get("title_only"))

    def _konosuba_video(self, season, episode):
        return {
            "kind": "episode",
            "series": "KonoSuba \u2013 God\u2019s blessing on this wonderful world!!",
            "season": season,
            "episode": episode,
            "alternative_series": [
                "Kono Subarashii Sekai ni Shukufuku wo! 2",
                "Kono Subarashii Sekai ni Shukufuku wo!",
            ],
        }

    def test_episode_falls_back_to_bare_title_season_pack_and_caches_per_show(self):
        pack_s1 = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! [Ma10p_1080p]"
        pack_s2 = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [Ma10p_1080p]"
        pack_multi = "\u4e3a\u7f8e\u597d\u7684\u4e16\u754c\u732e\u4e0a\u795d\u798f\uff011+2+\u5267\u573a\u7248 [BDRip]"
        search_queries = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            q = _query(url)["q"]
            search_queries.append(q)
            if "S0" in q:
                return {"status": 0, "sub": {"subs": {}}}
            return {
                "status": 0,
                "sub": {
                    "subs": [
                        {"id": 11, "videoname": pack_s1, "lang": {"langlist": {"langchs": True}}},
                        {"id": 12, "videoname": pack_s2, "lang": {"langlist": {"langchs": True}}},
                        {"id": 13, "videoname": "\u4e0d\u77e5\u9053", "native_name": "", "lang": {"langlist": {"langchs": True}}},
                        {"id": 14, "videoname": pack_multi, "lang": {"langlist": {"langchs": True}}},
                    ]
                },
            }

        provider = self.mod.AssrtProvider()
        provider._http_get_json = json_stub
        provider._sleep = lambda seconds: None

        for season, wanted in ((2, pack_s2), (1, pack_s1)):
            results = provider.search(self._konosuba_video(season, 3), [{"alpha3": "zho"}], {"token": "secret-token"})
            self.assertEqual([item["release_info"] for item in results], [wanted])
            self.assertTrue({"series", "season", "episode"} <= set(results[0]["matches"]))
            self.assertTrue(results[0]["provider_payload"].get("title_only"))

        # The bare-title search is shared across episodes and subsequent episodes
        # skip the fruitless "<title> SxxEyy" queries.
        bare_queries = [q for q in search_queries if "S0" not in q]
        self.assertEqual(bare_queries, ["KonoSuba God s blessing on this wonderful world"])
        self.assertFalse(any("S01E03" in q for q in search_queries))

    def test_known_pack_show_falls_back_to_episode_search_when_cached_pack_does_not_match(self):
        pack_s1 = "[SubGroup] Example S01 [1080p]"
        ep_s2e01 = "Example.S02E01.1080p.WEB-DL"
        search_queries = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            q = _query(url)["q"]
            search_queries.append(q)
            if q == "Example S01E01":
                return {"status": 0, "sub": {"subs": {}}}
            if q == "Example":
                return {
                    "status": 0,
                    "sub": {
                        "subs": [
                            {"id": 101, "videoname": pack_s1, "lang": {"langlist": {"langchs": True}}},
                        ]
                    },
                }
            if q == "Example S02E01":
                return {
                    "status": 0,
                    "sub": {
                        "subs": [
                            {"id": 202, "videoname": ep_s2e01, "lang": {"langlist": {"langchs": True}}},
                        ]
                    },
                }
            return {"status": 0, "sub": {"subs": {}}}

        provider = self.mod.AssrtProvider()
        provider._http_get_json = json_stub
        provider._sleep = lambda seconds: None

        s1_video = {"kind": "episode", "series": "Example", "season": 1, "episode": 1}
        s2_video = {"kind": "episode", "series": "Example", "season": 2, "episode": 1}

        s1_results = provider.search(s1_video, [{"alpha3": "zho"}], {"token": "secret-token"})
        self.assertEqual([item["release_info"] for item in s1_results], [pack_s1])
        self.assertTrue(s1_results[0]["provider_payload"].get("title_only"))

        s2_results = provider.search(s2_video, [{"alpha3": "zho"}], {"token": "secret-token"})
        self.assertEqual([item["release_info"] for item in s2_results], [ep_s2e01])
        self.assertFalse(s2_results[0]["provider_payload"].get("title_only"))
        self.assertEqual(search_queries, ["Example S01E01", "Example", "Example S02E01"])

    def test_season_pack_archive_and_detail_are_fetched_once_for_several_episodes(self):
        pack_s2 = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [Ma10p_1080p]"
        pack_s2_file = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [{:02d}][Ma10p_1080p][x265_flac_aac].ass"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for ep in (3, 4):
                archive.writestr(pack_s2_file.format(ep), f"[Script Info]\r\nTitle: Episode {ep}\r\n".encode("utf-8"))

        json_calls = []
        byte_calls = []

        def json_stub(url, timeout=15, config=None):
            del timeout, config
            json_calls.append(url)
            if "/user/quota" in url:
                return QUOTA
            if "/sub/search" in url:
                q = _query(url)["q"]
                if "S0" in q:
                    return {"status": 0, "sub": {"subs": {}}}
                return {
                    "status": 0,
                    "sub": {"subs": [{"id": 12, "videoname": pack_s2, "lang": {"langlist": {"langchs": True}}}]},
                }
            return {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "id": 12,
                            "url": "https://file0.assrt.net/download/12/pack.zip",
                            "filelist": [
                                {
                                    "f": pack_s2_file.format(ep),
                                    "url": f"https://file0.assrt.net/onthefly/12/-/{ep}/{pack_s2_file.format(ep)}",
                                }
                                for ep in (3, 4)
                            ],
                        }
                    ]
                },
            }

        def bytes_stub(url, timeout=15, config=None):
            del timeout, config
            byte_calls.append(url)
            return buf.getvalue()

        provider = self.mod.AssrtProvider()
        provider._http_get_json = json_stub
        provider._http_get_bytes = bytes_stub
        provider._sleep = lambda seconds: None

        for ep in (3, 4):
            video = self._konosuba_video(2, ep)
            results = provider.search(video, [{"alpha3": "zho"}], {"token": "secret-token"})
            self.assertEqual(len(results), 1)
            downloaded = provider.download(results[0]["provider_payload"], {"alpha3": "zho"}, {"token": "secret-token"})
            decoded = base64.b64decode(downloaded["content_b64"])
            self.assertIn(f"Episode {ep}".encode("utf-8"), decoded)
            self.assertEqual(downloaded["format"], "ass")

        self.assertEqual(sum("/sub/detail" in url for url in json_calls), 1)
        self.assertEqual(byte_calls, ["https://file0.assrt.net/download/12/pack.zip"])
        self.assertFalse(any("/onthefly/" in url for url in byte_calls))

    def test_season_pack_without_requested_episode_is_not_downloaded(self):
        pack_s2_file = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [{:02d}][Ma10p_1080p][x265_flac_aac].ass"
        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 12,
                        "url": "https://file0.assrt.net/download/12/pack.zip",
                        "filelist": [
                            {
                                "f": pack_s2_file.format(ep),
                                "url": f"https://file0.assrt.net/onthefly/12/-/{ep}/{pack_s2_file.format(ep)}",
                            }
                            for ep in (3, 4)
                        ],
                    }
                ]
            },
        }
        provider = self.mod.AssrtProvider()
        fetched = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail
        provider._http_get_bytes = lambda url, timeout=15, config=None: fetched.append(url) or b"wrong"
        provider._sleep = lambda seconds: None

        with self.assertRaisesRegex(ValueError, "download URL"):
            provider.download(
                {
                    "subtitle_id": "12",
                    "language_code": "chs",
                    "season": 2,
                    "episode": 9,
                    "title_only": True,
                    "filename": "pack.ass",
                },
                {"alpha3": "zho"},
                {"token": "secret-token"},
            )
        self.assertEqual(fetched, [])

        # A bare-title pack with unnumbered files also must not fall through to an unrelated file.
        unnumbered_detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 15,
                        "filelist": [
                            {"f": "KonoSuba.Movie.chs.ass", "url": "https://file0.assrt.net/movie.ass"}
                        ],
                    }
                ]
            },
        }
        self.assertIsNone(
            self.mod.select_download_file(
                unnumbered_detail,
                {"season": 2, "episode": 9, "language_code": "chs", "title_only": True},
            )
        )

    def test_season_pack_falls_back_to_per_file_when_archive_extraction_fails(self):
        pack_s2_file = "[VCB-Studio] Kono Subarashii Sekai ni Shukufuku wo! 2 [03][Ma10p_1080p].ass"
        detail = {
            "status": 0,
            "sub": {
                "subs": [
                    {
                        "id": 12,
                        "url": "https://file0.assrt.net/download/12/pack.bin",
                        "filelist": [
                            {"f": pack_s2_file, "url": "https://file0.assrt.net/onthefly/12/-/3/ep03.ass"}
                        ],
                    }
                ]
            },
        }
        provider = self.mod.AssrtProvider()
        fetched = []
        provider._http_get_json = lambda url, timeout=15, config=None: QUOTA if "/user/quota" in url else detail

        def bytes_stub(url, timeout=15, config=None):
            del timeout, config
            fetched.append(url)
            if url.endswith("pack.bin"):
                return b"not-a-supported-archive"
            return b"[Script Info]\r\nTitle: Ep 3\r\n"

        provider._http_get_bytes = bytes_stub
        provider._sleep = lambda seconds: None

        result = provider.download(
            {
                "subtitle_id": "12",
                "language_code": "chs",
                "season": 2,
                "episode": 3,
                "title_only": True,
                "filename": "pack.ass",
            },
            {"alpha3": "zho"},
            {"token": "secret-token"},
        )

        self.assertEqual(
            fetched,
            [
                "https://file0.assrt.net/download/12/pack.bin",
                "https://file0.assrt.net/onthefly/12/-/3/ep03.ass",
            ],
        )
        self.assertIn(b"Ep 3", base64.b64decode(result["content_b64"]))

    def test_user_agent_defaults_to_provider_hub_and_honors_sz_env(self):
        self.assertEqual(self.mod.USER_AGENT, "BazarrProviderHub/1.0")
        provider = self.mod.AssrtProvider()
        seen = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                body = b"{}"
                return body if size is None or size < 0 else body[:size]

        class _FakeOpener:
            def open(self, request, timeout=None):
                del timeout
                seen.append(request.get_header("User-agent"))
                return _FakeResp()

        with mock.patch.object(self.mod.urllib.request, "build_opener", return_value=_FakeOpener()):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SZ_USER_AGENT", None)
                provider._http_get_bytes("https://api.assrt.net/v1/sub/search")
            with mock.patch.dict(os.environ, {"SZ_USER_AGENT": ""}):
                provider._http_get_bytes("https://api.assrt.net/v1/sub/search")
            with mock.patch.dict(os.environ, {"SZ_USER_AGENT": "Bazarr+/2.8.2"}):
                provider._http_get_bytes("https://api.assrt.net/v1/sub/search")

        self.assertEqual(
            seen,
            ["BazarrProviderHub/1.0", "BazarrProviderHub/1.0", "Bazarr+/2.8.2"],
        )

    def test_quota_safe_does_not_double_requests_when_primary_hits(self):
        provider = self.mod.AssrtProvider()
        queries = []

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 91001,
                            "sub_name": "无间道2002蓝光中字",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            }

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "alternative_titles": ["Infernal Affairs"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["无间道 2002"])
        self.assertEqual(len(results), 1)
        self.assertIn("title", results[0]["matches"])
        self.assertEqual(results[0]["score"], 95)

    def test_zero_result_fallback_prioritizes_latin_alternative_and_awards_match_credit(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 0, "sub": {"subs": {}}},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 91002,
                            "sub_name": "Infernal.Affairs.2002.1080p.BluRay",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "movie",
                "title": "无间道",
                "year": 2002,
                "alternative_titles": ["無間道", "Infernal Affairs", "Mou gaan dou"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["无间道 2002", "Infernal Affairs 2002"])
        self.assertEqual([item["provider_payload"]["subtitle_id"] for item in results], ["91002"])
        self.assertIn("title", results[0]["matches"])
        self.assertIn("year", results[0]["matches"])
        self.assertEqual(results[0]["score"], 95)

    def test_episode_zero_result_fallback_prioritizes_latin_alternative_series(self):
        provider = self.mod.AssrtProvider()
        queries = []
        responses = iter([
            {"status": 0, "sub": {"subs": {}}},
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "fileid": 91003,
                            "sub_name": "Black.Mirror.S01E01.1080p.WEB-DL",
                            "m_langn": ["langchs"],
                        }
                    ]
                },
            },
        ])

        def stub(url, timeout=15, config=None):
            del timeout, config
            if "/user/quota" in url:
                return QUOTA
            queries.append(_query(url)["q"])
            return next(responses)

        provider._http_get_json = stub
        provider._sleep = lambda seconds: None
        results = provider.search(
            {
                "kind": "episode",
                "series": "黑镜",
                "season": 1,
                "episode": 1,
                "alternative_series": ["黑鏡", "Black Mirror"],
            },
            [{"alpha3": "zho", "country_alpha2": "CN"}],
            {"token": "secret-token"},
        )

        self.assertEqual(queries, ["黑镜 S01E01", "Black Mirror S01E01"])
        self.assertTrue({"series", "season", "episode"}.issubset(results[0]["matches"]))
        self.assertEqual(results[0]["score"], 95)

    def test_http_get_bytes_rejects_oversized_response(self):
        provider = self.mod.AssrtProvider()

        class _BigResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"x" * (size if size and size > 0 else 64)

        class _FakeOpener:
            def open(self, request, timeout=None):
                del request, timeout
                return _BigResp()

        with mock.patch.object(self.mod, "_MAX_RESPONSE_BYTES", 16):
            with mock.patch.object(self.mod.urllib.request, "build_opener", return_value=_FakeOpener()):
                with self.assertRaisesRegex(ValueError, "exceeds"):
                    provider._http_get_bytes("https://api.assrt.net/v1/sub/search")

    def test_zip_member_chunked_stream_enforces_limit_without_trusting_header_size(self):
        provider = self.mod.AssrtProvider()
        provider._sleep = lambda seconds: None
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Show.S01E01.chs.srt", b"1\n00:00:01,000 --> 00:00:02,000\n" + (b"A" * 200) + b"\n")
        archive_bytes = buf.getvalue()
        provider._http_get_bytes = lambda url, timeout=15, config=None: archive_bytes

        with mock.patch.object(self.mod, "_MAX_ARCHIVE_MEMBER_BYTES", 64):
            with mock.patch.object(zipfile.ZipFile, "read", side_effect=AssertionError("must use archive.open")):
                with self.assertRaisesRegex(ValueError, "size limit"):
                    provider._download_from_archive(
                        archive_url="https://file1.assrt.net/archive.zip",
                        wanted_name="Show.S01E01.chs.srt",
                        payload={"season": 1, "episode": 1, "language_code": "chs"},
                        quota=20,
                        config={"token": "secret"},
                        subtitle_id="999",
                    )

    def test_title_only_archive_fallback_closes_http_error(self):
        provider = self.mod.AssrtProvider()
        provider._sleep = lambda seconds: None
        provider._quota_by_token["secret"] = 20
        provider._detail_cache[("secret", "777")] = (
            self.mod.time.monotonic(),
            {
                "status": 0,
                "sub": {
                    "subs": [
                        {
                            "url": "https://file1.assrt.net/pack.zip",
                            "filelist": [
                                {"f": "Show.S01E01.chs.srt", "url": "https://file1.assrt.net/onthefly/ep1.srt"}
                            ],
                        }
                    ]
                },
            },
        )
        fp = io.BytesIO(b"fail")
        err = urllib.error.HTTPError("https://file1.assrt.net/pack.zip", 502, "Bad Gateway", {}, fp)

        def stub_bytes(url, timeout=15, config=None):
            del timeout, config
            if url.endswith("pack.zip"):
                raise err
            return b"1\n00:00:01,000 --> 00:00:02,000\nFallback\n"

        provider._http_get_bytes = stub_bytes
        result = provider.download(
            {"subtitle_id": "777", "language_code": "chs", "season": 1, "episode": 1, "title_only": True},
            {"alpha3": "zho"},
            {"token": "secret"},
        )
        self.assertTrue(fp.closed)
        self.assertEqual(result["format"], "srt")


if __name__ == "__main__":
    unittest.main()
