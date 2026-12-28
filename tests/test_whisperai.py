import base64
import hashlib
import importlib.util
import json
import urllib.parse
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = ROOT / "providers" / "whisperai"
FIXTURE_DIR = ROOT / "tests" / "fixtures"


def _load_provider_module():
    spec = importlib.util.spec_from_file_location(
        "whisperai_provider", PROVIDER_DIR / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VIDEO = json.loads((FIXTURE_DIR / "whisperai_video_japanese_audio.json").read_text())
CONFIG = {
    "endpoint": "http://whisper:9000",
    "response_timeout_seconds": 5,
    "transcription_timeout_seconds": 120,
    "ffmpeg_path": "ffmpeg",
    "pass_video_name": True,
}


class FakeAudioRunner:
    def __init__(self, body=b"pcm-audio"):
        self.body = body
        self.calls = []

    def __call__(self, path, ffmpeg_path, audio_stream_language=None, timeout_seconds=120, max_duration_seconds=None):
        self.calls.append((path, ffmpeg_path, audio_stream_language, timeout_seconds, max_duration_seconds))
        return self.body


class FakeHttpClient:
    def __init__(self, detect_payload=None, asr_body=b"1\n00:00:01,000 --> 00:00:02,000\nWhisper\n"):
        self.detect_payload = detect_payload or {"language_code": "ja", "detected_language": "Japanese"}
        self.asr_body = asr_body
        self.calls = []

    def post_multipart(self, endpoint, params, files, timeout):
        self.calls.append((endpoint, dict(params), dict(files), timeout))
        if endpoint == "/detect-language":
            return json.dumps(self.detect_payload).encode("utf-8"), "application/json"
        if endpoint == "/asr":
            return self.asr_body, "text/plain"
        raise AssertionError(f"unexpected endpoint: {endpoint}")


class FakeUrlopenResponse:
    def __init__(self, body=b"ok", content_type="text/plain"):
        self._body = body
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, amt=-1):
        if amt is None or amt < 0:
            return self._body
        return self._body[:amt]


class WhisperAILanguageTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_language_mapping_supports_whisper_codes(self):
        self.assertEqual(self.mod.alpha3_to_alpha2("eng"), "en")
        self.assertEqual(self.mod.alpha2_to_alpha3("ja"), "jpn")
        self.assertEqual(self.mod.normalize_language("ger"), "deu")

    def test_plan_transcribes_matching_audio_language(self):
        plan = self.mod.plan_transcription(
            {"audio_languages": ["eng"], "original_path": "/media/a.mkv"},
            {"alpha3": "eng"},
        )

        self.assertEqual(plan["task"], "transcribe")
        self.assertEqual(plan["input_language"], "eng")
        self.assertEqual(plan["output_language"], "eng")

    def test_plan_translates_to_english_only(self):
        english = self.mod.plan_transcription(
            {"audio_languages": ["jpn"], "original_path": "/media/a.mkv"},
            {"alpha3": "eng"},
        )
        spanish = self.mod.plan_transcription(
            {"audio_languages": ["jpn"], "original_path": "/media/a.mkv"},
            {"alpha3": "spa"},
        )

        self.assertEqual(english["task"], "translate")
        self.assertIsNone(spanish)


class WhisperAIProviderSearchTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_search_returns_translate_candidate_for_english_request(self):
        provider = self.mod.WhisperAIProvider(path_exists=lambda path: True)

        results = provider.search(VIDEO, [{"alpha3": "eng", "alpha2": "en"}], CONFIG)

        self.assertEqual(len(results), 1)
        candidate = results[0]
        self.assertEqual(candidate["provider"], "whisperai")
        self.assertEqual(candidate["provider_payload"]["task"], "translate")
        self.assertEqual(candidate["provider_payload"]["input_language"], "jpn")
        self.assertEqual(candidate["provider_payload"]["output_language"], "eng")
        self.assertEqual(candidate["matches"], ["title", "year"])

    def test_search_matches_movie_title_and_year_and_episode_series_season_episode(self):
        provider = self.mod.WhisperAIProvider(path_exists=lambda path: True)

        movie_results = provider.search(VIDEO, [{"alpha3": "eng", "alpha2": "en"}], CONFIG)
        self.assertEqual(movie_results[0]["matches"], ["title", "year"])

        episode = {
            "kind": "episode",
            "series": "Example Show",
            "season": 1,
            "episode": 2,
            "audio_languages": ["jpn"],
            "original_path": "/media/Example.Show.S01E02.mkv",
        }
        episode_results = provider.search(episode, [{"alpha3": "eng", "alpha2": "en"}], CONFIG)
        self.assertEqual(episode_results[0]["matches"], ["series", "season", "episode"])

    def test_search_returns_normal_subtitle_variant_for_hi_or_forced_request(self):
        provider = self.mod.WhisperAIProvider(path_exists=lambda path: True)

        results = provider.search(
            VIDEO,
            [{"alpha3": "eng", "alpha2": "en", "hi": True, "forced": True}],
            CONFIG,
        )

        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["language"]["hi"])
        self.assertFalse(results[0]["language"]["forced"])
        self.assertFalse(results[0]["hearing_impaired"])

    def test_search_detects_language_when_video_has_no_audio_tags(self):
        audio = FakeAudioRunner()
        http = FakeHttpClient({"language_code": "en", "detected_language": "English"})
        provider = self.mod.WhisperAIProvider(
            audio_runner=audio,
            http_client_factory=lambda config: http,
            path_exists=lambda path: True,
        )
        video = {**VIDEO, "audio_languages": []}

        results = provider.search(video, [{"alpha3": "eng"}], CONFIG)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["task"], "transcribe")
        self.assertEqual(audio.calls[0][0], "/media/Example.Movie.2024.mkv")
        self.assertEqual(http.calls[0][0], "/detect-language")

    def test_search_requires_endpoint_and_existing_path(self):
        provider = self.mod.WhisperAIProvider(path_exists=lambda path: False)

        self.assertEqual(provider.search(VIDEO, [{"alpha3": "eng"}], CONFIG), [])
        with self.assertRaises(ValueError):
            provider.search(VIDEO, [{"alpha3": "eng"}], {"ffmpeg_path": "ffmpeg"})


class WhisperAIProviderDownloadTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_download_posts_audio_to_asr_endpoint(self):
        audio = FakeAudioRunner(b"audio-bytes")
        http = FakeHttpClient(asr_body=b"1\n00:00:01,000 --> 00:00:02,000\nWhisper\n")
        provider = self.mod.WhisperAIProvider(
            audio_runner=audio,
            http_client_factory=lambda config: http,
        )

        payload = {
            "provider": "whisperai",
            "schema": 1,
            "path": "/media/Example.Movie.2024.mkv",
            "task": "translate",
            "input_language": "jpn",
            "output_language": "eng",
            "audio_stream_language": "jpn",
        }
        result = provider.download(payload, {"alpha3": "eng"}, CONFIG)

        self.assertEqual(audio.calls, [("/media/Example.Movie.2024.mkv", "ffmpeg", "jpn", 120, None)])
        self.assertEqual(http.calls[0][0], "/asr")
        self.assertEqual(http.calls[0][1]["task"], "translate")
        self.assertEqual(http.calls[0][1]["language"], "ja")
        self.assertEqual(http.calls[0][1]["video_file"], "/media/Example.Movie.2024.mkv")
        decoded = base64.b64decode(result["content_b64"])
        self.assertIn(b"Whisper", decoded)
        self.assertEqual(result["content_sha256"], hashlib.sha256(decoded).hexdigest())

    def test_http_client_sends_whisper_options_in_query_string(self):
        client = self.mod.WhisperHttpClient(CONFIG)

        with mock.patch.object(
            client._opener,
            "open",
            return_value=FakeUrlopenResponse(),
        ) as opener_open:
            client.post_multipart(
                "/asr",
                {"task": "translate", "language": "ja", "output": "srt", "encode": "false"},
                {"audio_file": ("audio.raw", b"audio", self.mod.PCM_MIME_TYPE)},
                timeout=30,
            )

        request = opener_open.call_args.args[0]
        parsed = urllib.parse.urlparse(request.full_url)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.assertEqual(parsed.path, "/asr")
        self.assertEqual(query, {"task": "translate", "language": "ja", "output": "srt", "encode": "false"})
        self.assertNotIn(b'name="task"', request.data)
        self.assertIn(b'name="audio_file"; filename="audio.raw"', request.data)

    def test_download_rejects_wrong_provider_payload(self):
        provider = self.mod.WhisperAIProvider(audio_runner=FakeAudioRunner())

        with self.assertRaises(ValueError):
            provider.download({"provider": "other"}, {"alpha3": "eng"}, CONFIG)

    def test_detect_language_extracts_only_a_short_sample(self):
        audio = FakeAudioRunner()
        http = FakeHttpClient({"language_code": "en", "detected_language": "English"})
        provider = self.mod.WhisperAIProvider(
            audio_runner=audio,
            http_client_factory=lambda config: http,
            path_exists=lambda path: True,
        )
        video = {**VIDEO, "audio_languages": []}

        provider.search(video, [{"alpha3": "eng"}], CONFIG)

        # Detection must cap extraction to the head of the file, not decode the whole movie.
        path, _ffmpeg, stream_lang, _timeout, max_duration = audio.calls[0]
        self.assertIsNone(stream_lang)
        self.assertEqual(max_duration, self.mod.DETECT_SAMPLE_SECONDS)
        self.assertEqual(http.calls[0][0], "/detect-language")

    def test_extract_audio_caps_duration_when_requested(self):
        captured = []

        def run(command, **kwargs):
            captured.append(command)
            return mock.Mock(returncode=0, stdout=b"pcm", stderr=b"")

        with mock.patch.object(self.mod.subprocess, "run", side_effect=run):
            self.mod.extract_audio("/media/movie.mkv", "/usr/bin/ffmpeg", max_duration_seconds=30)

        command = captured[0]
        self.assertIn("-t", command)
        self.assertEqual(command[command.index("-t") + 1], "30")
        self.assertEqual(command[-1], "-")


class WhisperAIAudioTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_extract_audio_maps_first_matching_language_stream_index(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[0].endswith("ffprobe"):
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "streams": [
                                {"index": 0, "tags": {"language": "eng"}},
                                {"index": 1, "tags": {"language": "jpn"}},
                                {"index": 2, "tags": {"language": "jpn"}},
                            ]
                        }
                    ).encode("utf-8"),
                    stderr=b"",
                )
            return mock.Mock(returncode=0, stdout=b"pcm", stderr=b"")

        with mock.patch.object(self.mod.subprocess, "run", side_effect=run):
            audio = self.mod.extract_audio("/media/movie.mkv", "/usr/bin/ffmpeg", "jpn", 120)

        self.assertEqual(audio, b"pcm")
        self.assertEqual(calls[1][calls[1].index("-map") + 1], "0:1")


class WhisperAIProtocolAndSecurityTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_audio_languages_accepts_protocol_language_dicts_and_strings(self):
        video = {
            **VIDEO,
            "audio_languages": [
                {"alpha3": "jpn", "alpha2": "ja", "country_alpha2": None, "hi": False, "forced": False},
                {"alpha2": "fr"},
                "eng",
            ],
        }
        parsed = self.mod._audio_languages(video)
        self.assertEqual(parsed, [("jpn", "jpn"), ("fr", "fra"), ("eng", "eng")])

        # With protocol dicts, search does NOT need /detect-language!
        http = FakeHttpClient()
        provider = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(),
            http_client_factory=lambda cfg: http,
            path_exists=lambda p: True,
        )
        results = provider.search(
            {**VIDEO, "audio_languages": [{"alpha3": "jpn", "alpha2": "ja"}]},
            [{"alpha3": "eng", "alpha2": "en"}],
            CONFIG,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["provider_payload"]["task"], "translate")
        self.assertEqual(results[0]["provider_payload"]["input_language"], "jpn")
        self.assertEqual(http.calls, [])

    def test_endpoint_scheme_validation_and_redirect_guard(self):
        for bad in ("file:///etc/passwd", "ftp://whisper:9000", "javascript:alert(1)", "http:///nohost"):
            with self.assertRaises(ValueError):
                self.mod._require_config({**CONFIG, "endpoint": bad})

        handler = self.mod._WhisperRedirectHandler("whisper", "https")
        req = self.mod.urllib.request.Request("https://whisper/asr")

        class _FP:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        for bad_target in ("https://evil.example/asr", "http://whisper/asr", "file:///etc/passwd"):
            fp = _FP()
            with self.assertRaises(ValueError):
                handler.redirect_request(req, fp, 302, "Found", {}, bad_target)
            self.assertTrue(fp.closed)

    def test_http_client_caps_response_size(self):
        client = self.mod.WhisperHttpClient(CONFIG)
        big = b"x" * (self.mod.MAX_RESPONSE_BYTES + 10)
        with mock.patch.object(client._opener, "open", return_value=FakeUrlopenResponse(big)):
            with self.assertRaises(self.mod.WhisperAIError):
                client.post_multipart("/asr", {}, {}, timeout=5)

    def test_detect_language_guards_non_dict_json(self):
        http = FakeHttpClient()
        http.post_multipart = lambda endpoint, params, files, timeout: (b'["ja"]', "application/json")
        provider = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(),
            http_client_factory=lambda cfg: http,
            path_exists=lambda p: True,
        )
        with self.assertRaises(self.mod.WhisperAIError):
            provider.search({**VIDEO, "audio_languages": []}, [{"alpha3": "eng"}], CONFIG)


class WhisperAIDetectSecondsAndCacheTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()
        self.mod._DETECTION_CACHE.clear()

    def tearDown(self):
        self.mod._DETECTION_CACHE.clear()

    def test_detect_seconds_schema_default_custom_and_minimum_clamp(self):
        manifest = json.loads((PROVIDER_DIR / "provider.json").read_text(encoding="utf-8"))
        prop = manifest["config_schema"]["properties"]["detect_seconds"]
        self.assertEqual(prop["default"], 300)
        self.assertEqual(prop["minimum"], 30)
        self.assertEqual(prop["type"], "integer")

        self.assertEqual(self.mod._require_config(CONFIG)["detect_seconds"], 300)
        self.assertEqual(self.mod._require_config({**CONFIG, "detect_seconds": 600})["detect_seconds"], 600)
        self.assertEqual(self.mod._require_config({**CONFIG, "detect_seconds": 10})["detect_seconds"], 30)
        self.assertEqual(self.mod._require_config({**CONFIG, "detect_seconds": 0})["detect_seconds"], 300)
        self.assertEqual(self.mod._require_config({**CONFIG, "detect_seconds": True})["detect_seconds"], 300)

        audio = FakeAudioRunner()
        http = FakeHttpClient({"language_code": "en", "detected_language": "English"})
        provider = self.mod.WhisperAIProvider(
            audio_runner=audio,
            http_client_factory=lambda cfg: http,
            path_exists=lambda p: True,
        )
        provider.search(
            {**VIDEO, "audio_languages": []},
            [{"alpha3": "eng"}],
            {**CONFIG, "detect_seconds": 180},
        )
        self.assertEqual(audio.calls[0][4], 180)

    def test_detection_cache_reuses_across_instances_and_invalidates_on_change(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "Show.S01E01.mkv"
            media.write_bytes(b"first version")
            video = {**VIDEO, "original_path": str(media), "audio_languages": []}

            audio_one = FakeAudioRunner()
            http_one = FakeHttpClient({"language_code": "en", "detected_language": "English"})
            first = self.mod.WhisperAIProvider(
                audio_runner=audio_one,
                http_client_factory=lambda cfg: http_one,
            )
            res1 = first.search(video, [{"alpha3": "eng"}], CONFIG)
            self.assertEqual(len(res1), 1)
            self.assertEqual(res1[0]["provider_payload"]["input_language"], "eng")
            self.assertEqual(len(audio_one.calls), 1)
            self.assertEqual(len(http_one.calls), 1)

            # A fresh provider instance reuses the in-worker file-signature cache.
            audio_two = FakeAudioRunner()
            http_two = FakeHttpClient({"language_code": "fr", "detected_language": "French"})
            second = self.mod.WhisperAIProvider(
                audio_runner=audio_two,
                http_client_factory=lambda cfg: http_two,
            )
            res2 = second.search(video, [{"alpha3": "eng"}], CONFIG)
            self.assertEqual(res2[0]["provider_payload"]["input_language"], "eng")
            self.assertEqual(audio_two.calls, [])
            self.assertEqual(http_two.calls, [])

            # Modifying the file size/mtime invalidates the cache and re-detects.
            media.write_bytes(b"a second, longer version of the media file")
            stat = os.stat(media)
            os.utime(media, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            audio_three = FakeAudioRunner()
            http_three = FakeHttpClient({"language_code": "pl", "detected_language": "Polish"})
            third = self.mod.WhisperAIProvider(
                audio_runner=audio_three,
                http_client_factory=lambda cfg: http_three,
            )
            res3 = third.search(video, [{"alpha3": "pol"}], CONFIG)
            self.assertEqual(res3[0]["provider_payload"]["input_language"], "pol")
            self.assertEqual(len(audio_three.calls), 1)
            self.assertEqual(len(http_three.calls), 1)

    def test_undetermined_failed_encoding_and_remote_paths_are_not_cached(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "Show.S01E02.mkv"
            media.write_bytes(b"media")
            video = {**VIDEO, "original_path": str(media), "audio_languages": []}

            # Undetermined language is not stored
            provider = self.mod.WhisperAIProvider(
                audio_runner=FakeAudioRunner(),
                http_client_factory=lambda cfg: FakeHttpClient({"language_code": "und", "detected_language": "Undefined"}),
            )
            self.assertEqual(provider.search(video, [{"alpha3": "eng"}], CONFIG), [])
            self.assertNotIn(str(media), self.mod._DETECTION_CACHE)

            # Failed encoding (audio_runner returns None) skips HTTP and is not stored
            http_fail = FakeHttpClient()
            provider_fail = self.mod.WhisperAIProvider(
                audio_runner=FakeAudioRunner(body=None),
                http_client_factory=lambda cfg: http_fail,
            )
            self.assertEqual(provider_fail.search(video, [{"alpha3": "eng"}], CONFIG), [])
            self.assertEqual(http_fail.calls, [])
            self.assertNotIn(str(media), self.mod._DETECTION_CACHE)

            # Remote/unstatable path bypasses cache cleanly
            url = "https://example.invalid/stream.mkv"
            provider_remote = self.mod.WhisperAIProvider(
                audio_runner=FakeAudioRunner(),
                http_client_factory=lambda cfg: FakeHttpClient({"language_code": "en", "detected_language": "English"}),
                path_exists=lambda p: True,
            )
            res = provider_remote.search({**VIDEO, "original_path": url, "audio_languages": []}, [{"alpha3": "eng"}], CONFIG)
            self.assertEqual(len(res), 1)
            self.assertNotIn(url, self.mod._DETECTION_CACHE)


if __name__ == "__main__":
    unittest.main()
