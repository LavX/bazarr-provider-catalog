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


class WhisperAIStreamingTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_provider_module()

    def test_provider_defaults_to_extract_audio_to_file(self):
        provider = self.mod.WhisperAIProvider()
        self.assertIs(provider.audio_runner, self.mod.extract_audio_to_file)

    def test_extract_audio_to_file_streams_ffmpeg_stdout_to_temp_file(self):
        captured = {}
        payload = b"pcm-sample-" * 1024

        def run(command, **kwargs):
            captured["command"] = command
            captured["stdout"] = kwargs["stdout"]
            kwargs["stdout"].write(payload)
            kwargs["stdout"].flush()
            return mock.Mock(returncode=0, stderr=b"")

        with mock.patch.object(self.mod.subprocess, "run", side_effect=run):
            tmp_file = self.mod.extract_audio_to_file(
                "/media/movie.mkv",
                "/usr/bin/ffmpeg",
                max_duration_seconds=45,
            )
        try:
            self.assertIsNot(captured["stdout"], self.mod.subprocess.PIPE)
            self.assertEqual(captured["command"][:5], ["/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"])
            self.assertIn("-vn", captured["command"])
            self.assertIn("-sn", captured["command"])
            self.assertIn("-dn", captured["command"])
            self.assertEqual(captured["command"][captured["command"].index("-t") + 1], "45")
            self.assertEqual(tmp_file.tell(), 0)
            self.assertEqual(tmp_file.read(), payload)
        finally:
            tmp_file.close()

    def test_extract_audio_to_file_closes_temp_file_on_error_and_timeout(self):
        created = []
        real_temp = self.mod.tempfile.TemporaryFile

        def tracked_temp(*args, **kwargs):
            handle = real_temp(*args, **kwargs)
            created.append(handle)
            return handle

        with (
            mock.patch.object(self.mod.tempfile, "TemporaryFile", side_effect=tracked_temp),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                return_value=mock.Mock(returncode=1, stderr=b"boom"),
            ),
        ):
            with self.assertRaises(self.mod.WhisperAIError):
                self.mod.extract_audio_to_file("/media/movie.mkv", "/usr/bin/ffmpeg")
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

        with (
            mock.patch.object(self.mod.tempfile, "TemporaryFile", side_effect=tracked_temp),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                side_effect=self.mod.subprocess.TimeoutExpired(["ffmpeg"], 5),
            ),
        ):
            with self.assertRaises(self.mod.subprocess.TimeoutExpired):
                self.mod.extract_audio_to_file("/media/movie.mkv", "/usr/bin/ffmpeg", timeout_seconds=5)
        self.assertEqual(len(created), 2)
        self.assertTrue(created[1].closed)

    def test_http_client_streams_file_like_audio_with_exact_content_length_and_rewind(self):
        import io

        client = self.mod.WhisperHttpClient(CONFIG)
        raw_audio = b"0123456789abcdef" * 9000  # > 2 * 64 KiB
        stream = io.BytesIO(raw_audio)

        with mock.patch.object(
            client._opener,
            "open",
            return_value=FakeUrlopenResponse(),
        ) as opener_open:
            client.post_multipart(
                "/asr",
                {"task": "transcribe", "language": "en", "output": "srt", "encode": "false"},
                {"audio_file": ("audio.raw", stream, self.mod.PCM_MIME_TYPE)},
                timeout=30,
            )

        request = opener_open.call_args.args[0]
        self.assertIsInstance(request.data, self.mod._MultipartStream)
        chunks_first = list(request.data)
        chunks_second = list(request.data)
        self.assertEqual(chunks_first, chunks_second)
        assembled = b"".join(chunks_first)
        self.assertEqual(int(request.get_header("Content-length")), len(assembled))
        self.assertIn(raw_audio, assembled)
        self.assertGreater(len(chunks_first), 3)

    def test_http_client_streams_temp_file_over_real_local_http_server(self):
        import http.server
        import tempfile
        import threading

        received = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["content_length"] = length
                received["transfer_encoding"] = self.headers.get("Transfer-Encoding")
                received["content_type"] = self.headers.get("Content-Type")
                received["body"] = self.rfile.read(length)
                reply = b"1\n00:00:00,000 --> 00:00:01,000\nStreamed\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, format, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        raw_audio = bytes(range(256)) * 1024  # 256 KiB (4 chunks)
        try:
            with tempfile.TemporaryFile(prefix="whisperai-test-", suffix=".raw") as tmp_file:
                tmp_file.write(raw_audio)
                tmp_file.seek(0)
                client = self.mod.WhisperHttpClient(
                    {**CONFIG, "endpoint": f"http://127.0.0.1:{port}"}
                )
                body, _ctype = client.post_multipart(
                    "/asr",
                    {"task": "transcribe", "language": "en", "output": "srt", "encode": "false"},
                    {"audio_file": ("audio.raw", tmp_file, self.mod.PCM_MIME_TYPE)},
                    timeout=10,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertIn(b"Streamed", body)
        self.assertIsNone(received["transfer_encoding"])
        self.assertEqual(received["content_length"], len(received["body"]))
        self.assertIn(raw_audio, received["body"])
        self.assertIn(b'name="audio_file"; filename="audio.raw"', received["body"])

    def test_multipart_stream_handles_unseekable_and_truncated_streams(self):
        import io

        class Unseekable:
            def __init__(self, data):
                self._data = data

            def read(self, size=-1):
                return self._data

        body, _ctype, length = self.mod._prepare_multipart_body(
            {},
            {"audio_file": ("audio.raw", Unseekable(b"abc"), self.mod.PCM_MIME_TYPE)},
        )
        self.assertIsInstance(body, bytes)
        self.assertEqual(length, len(body))
        self.assertIn(b"abc", body)

        stream = io.BytesIO(b"1234567890")
        multipart_stream, _ctype, _length = self.mod._prepare_multipart_body(
            {},
            {"audio_file": ("audio.raw", stream, self.mod.PCM_MIME_TYPE)},
        )
        stream.truncate(4)
        with self.assertRaises(self.mod.WhisperAIError):
            list(multipart_stream)

    def test_download_and_detect_language_close_file_like_audio_on_success_and_error(self):
        import io

        class TrackedStream(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.was_closed = False

            def close(self):
                self.was_closed = True
                super().close()

        # Download success closes stream
        s_ok = TrackedStream(b"pcm-download")
        provider = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(s_ok),
            http_client_factory=lambda cfg: FakeHttpClient(),
        )
        payload = {
            "provider": "whisperai",
            "schema": 1,
            "path": "/media/Example.Movie.2024.mkv",
            "task": "transcribe",
            "input_language": "eng",
            "output_language": "eng",
        }
        provider.download(payload, {"alpha3": "eng"}, CONFIG)
        self.assertTrue(s_ok.was_closed)

        # Download HTTP failure still closes stream
        s_err = TrackedStream(b"pcm-download-err")
        failing_http = FakeHttpClient()
        failing_http.post_multipart = mock.Mock(side_effect=RuntimeError("network down"))
        provider_err = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(s_err),
            http_client_factory=lambda cfg: failing_http,
        )
        with self.assertRaises(RuntimeError):
            provider_err.download(payload, {"alpha3": "eng"}, CONFIG)
        self.assertTrue(s_err.was_closed)

        # Language detection closes stream on both success and failure
        s_det_ok = TrackedStream(b"pcm-detect")
        provider_det = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(s_det_ok),
            http_client_factory=lambda cfg: FakeHttpClient({"language_code": "en"}),
            path_exists=lambda p: True,
        )
        self.assertEqual(
            len(provider_det.search({**VIDEO, "audio_languages": []}, [{"alpha3": "eng"}], CONFIG)),
            1,
        )
        self.assertTrue(s_det_ok.was_closed)

        s_det_err = TrackedStream(b"pcm-detect-err")
        provider_det_err = self.mod.WhisperAIProvider(
            audio_runner=FakeAudioRunner(s_det_err),
            http_client_factory=lambda cfg: failing_http,
            path_exists=lambda p: True,
        )
        with self.assertRaises(RuntimeError):
            provider_det_err.search({**VIDEO, "audio_languages": []}, [{"alpha3": "eng"}], CONFIG)
        self.assertTrue(s_det_err.was_closed)


if __name__ == "__main__":
    unittest.main()
