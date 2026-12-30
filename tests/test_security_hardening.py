"""Security hardening regression tests across catalog providers."""

import hashlib
import importlib.util
import io
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load_provider(provider_id):
    path = ROOT / "providers" / provider_id / "provider.py"
    spec = importlib.util.spec_from_file_location(f"hardening_{provider_id}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, body=b"ok", status=200, headers=None):
        self._body = body
        self._status = status
        self.headers = headers or {}

    def getcode(self):
        return self._status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class AuthProviderHardeningTests(unittest.TestCase):
    def test_jimaku_rejects_disallowed_urls_and_strips_auth_off_api(self):
        mod = _load_provider("jimaku")
        provider = mod.JimakuProvider()
        config = {"api_key": "secret-jimaku-key"}

        for bad_url in (
            "file:///etc/passwd",
            "http://jimaku.cc/files/sub.srt",
            "https://evil.example/sub.srt",
            "https://user:pass@jimaku.cc/files/sub.srt",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider.download({"url": bad_url, "filename": "sub.srt"}, {"alpha3": "jpn"}, config)

        seen_requests = []

        class _Opener:
            def open(self, request, timeout=None):
                del timeout
                seen_requests.append(request)
                return _FakeResponse(b"1\n00:00:01,000 --> 00:00:02,000\nhi\n")

        with mock.patch.object(mod.urllib.request, "build_opener", return_value=_Opener()):
            provider._http_get("entries/search", config=config, api=True)
            provider._http_get("https://jimaku.cc/files/sub.srt", config=config, api=False)
            provider._http_get("https://cdn.jimaku.cc/files/sub.srt", config=config, api=False)

        self.assertEqual(seen_requests[0].get_header("Authorization"), "secret-jimaku-key")
        self.assertIsNone(seen_requests[1].get_header("Authorization"))
        self.assertIsNone(seen_requests[2].get_header("Authorization"))

        handler = mod._JimakuRedirectHandler()
        api_req = urllib.request.Request(
            "https://jimaku.cc/api/entries/1/files",
            headers={"Authorization": "secret-jimaku-key"},
        )
        redirected = handler.redirect_request(
            api_req, None, 302, "Found", {}, "https://cdn.jimaku.cc/files/sub.srt"
        )
        self.assertIsNotNone(redirected)
        self.assertIsNone(redirected.get_header("Authorization"))
        with self.assertRaises(ValueError):
            handler.redirect_request(api_req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(api_req, None, 302, "Found", {}, "file:///etc/passwd")

    def test_subsro_rejects_disallowed_urls_and_strips_api_key_across_hosts(self):
        mod = _load_provider("subsro")
        provider = mod.SubsRoProvider()
        config = {"api_key": "secret-subsro-key"}

        for bad_url in (
            "file:///etc/passwd",
            "http://api.subs.ro/v1.0/subtitle/1/download",
            "https://evil.example/sub.zip",
            "https://user:pass@subs.ro/sub.zip",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider.download({"download_url": bad_url}, {"alpha3": "ron"}, config)

        seen_requests = []

        class _Opener:
            def open(self, request, timeout=None):
                del timeout
                seen_requests.append(request)
                return _FakeResponse(b"1\n00:00:01,000 --> 00:00:02,000\nhi\n")

        with mock.patch.object(mod.urllib.request, "build_opener", return_value=_Opener()):
            provider._http_request("https://api.subs.ro/v1.0/search/imdbid/tt1375666", "secret-subsro-key")
            provider._http_request("https://cdn.subs.ro/files/101.zip", "secret-subsro-key")

        self.assertEqual(seen_requests[0].get_header("X-subs-api-key"), "secret-subsro-key")
        self.assertIsNone(seen_requests[1].get_header("X-subs-api-key"))

        handler = mod._SubsRoRedirectHandler()
        api_req = urllib.request.Request(
            "https://api.subs.ro/v1.0/subtitle/101/download",
            headers={"X-Subs-Api-Key": "secret-subsro-key"},
        )
        redirected = handler.redirect_request(
            api_req, None, 302, "Found", {}, "https://cdn.subs.ro/files/101.zip"
        )
        self.assertIsNotNone(redirected)
        self.assertIsNone(redirected.get_header("X-subs-api-key"))
        with self.assertRaises(ValueError):
            handler.redirect_request(api_req, None, 302, "Found", {}, "https://evil.example/steal")

    def test_subx_rejects_disallowed_urls_and_cross_host_redirects(self):
        mod = _load_provider("subx")
        provider = mod.SubXProvider()
        config = {"api_key": "secret-subx-key"}

        for bad_url in (
            "file:///etc/passwd",
            "http://subx-api.duckdns.org/api/subtitles/1/download",
            "https://evil.example/sub.srt",
            "https://subx-api.duckdns.org.evil.example/sub.srt",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    provider.download({"download_url": bad_url}, {"alpha3": "spa"}, config)

        handler = mod._SubXRedirectHandler()
        req = urllib.request.Request(
            "https://subx-api.duckdns.org/api/subtitles/1/download",
            headers={"Authorization": "Bearer secret-subx-key"},
        )
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")


class UrlValidationHardeningTests(unittest.TestCase):
    PROVIDER_CASES = [
        ("animetosho", "AnimeToshoProvider", "_http_get", "https://animetosho.org/a", "_AnimeToshoRedirectHandler"),
        ("isubtitles", "ISubtitlesProvider", "_http_get", "https://isubtitles.org/a", "_ISubtitlesRedirectHandler"),
        ("yifysubtitles", "YifySubtitlesProvider", "_http_get", "https://yifysubtitles.ch/a", "_YifySubtitlesRedirectHandler"),
        ("titlovi", "TitloviProvider", "_http_get", "https://kodi.titlovi.com/a", "_TitloviRedirectHandler"),
        ("subtitulamostv", "SubtitulamosTVProvider", "_http_get", "https://www.subtitulamos.tv/a", "_SubtitulamosTVRedirectHandler"),
        ("moviesubtitles", "MoviesubtitlesProvider", "_http_request", "https://www.moviesubtitles.org/a", "_MoviesubtitlesRedirectHandler"),
        ("bollynook", "BollyNookProvider", "_http_request", "https://www.bollynook.com/a", "_BollyNookRedirectHandler"),
        ("betaseries", "BetaSeriesProvider", "_http_get_bytes", "https://api.betaseries.com/a", "_BetaSeriesRedirectHandler"),
        ("nekur", "NekurProvider", "_http_get", "https://subtitri.nekur.net/a", "_NekurRedirectHandler"),
        ("subsynchro", "SubsynchroProvider", "_http_request", "https://www.subsynchro.com/a", "_SubsynchroRedirectHandler"),
        ("subtitlestar", "SubtitlestarProvider", "_http_get", "https://subtitlestar.com/a", "_SubtitlestarRedirectHandler"),
        ("subtitriid", "SubtitriIdProvider", "_http_get", "https://subtitri.do.am/a", "_SubtitriIdRedirectHandler"),
        ("supersubtitles", "SuperSubtitlesProvider", "_http_get", "https://feliratok.eu/a", "_SuperSubtitlesRedirectHandler"),
        ("kitsunekko", "KitsunekkoProvider", "_http_get", "https://kitsunekko.net/a", "_KitsunekkoRedirectHandler"),
        ("subf2m", "SubF2MProvider", "_http_get", "https://subf2m.co/a", "_SubF2MRedirectHandler"),
    ]

    def test_all_hardened_providers_reject_file_and_cross_host_urls(self):
        for provider_id, cls_name, method_name, origin_url, handler_name in self.PROVIDER_CASES:
            with self.subTest(provider=provider_id):
                mod = _load_provider(provider_id)
                provider = getattr(mod, cls_name)()
                method = getattr(provider, method_name)
                for bad_url in (
                    "file:///etc/passwd",
                    "ftp://example.com/sub.srt",
                    "https://evil.example/sub.srt",
                    origin_url.replace("https://", "http://"),
                    origin_url.replace("https://", "https://user:pass@"),
                ):
                    with self.assertRaises(ValueError):
                        method(bad_url)

                handler = getattr(mod, handler_name)()
                req = urllib.request.Request(origin_url)
                with self.assertRaises(ValueError):
                    handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
                with self.assertRaises(ValueError):
                    handler.redirect_request(req, None, 302, "Found", {}, "file:///etc/passwd")

    def test_bsplayer_rejects_file_and_cross_host_urls_and_drops_noqa(self):
        source = (ROOT / "providers" / "bsplayer" / "provider.py").read_text(encoding="utf-8")
        self.assertNotIn("noqa: S310", source)

        mod = _load_provider("bsplayer")
        client = mod.BSPlayerApiClient()
        for bad_url in (
            "file:///etc/passwd",
            "ftp://download.bsplayer-subtitles.com/sub.gz",
            "http://evil.example/sub.gz",
            "http://user:pass@download.bsplayer-subtitles.com/sub.gz",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    client.get_bytes(bad_url)

        with self.assertRaises(ValueError):
            mod.BSPlayerApiClient(api_url="file:///etc/passwd")

        handler = mod._BSPlayerRedirectHandler()
        req = urllib.request.Request("http://download.bsplayer-subtitles.com/sub.gz")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://evil.example/steal")

    def test_subf2m_never_disables_tls_verification(self):
        source = (ROOT / "providers" / "subf2m" / "provider.py").read_text(encoding="utf-8")
        self.assertNotIn("_create_unverified_context", source)

        mod = _load_provider("subf2m")
        provider = mod.SubF2MProvider()
        seen = []

        def fake_open(request, timeout=None):
            seen.append((request.full_url, timeout))
            return _FakeResponse(b"ok")

        provider._opener.open = fake_open
        with self.assertLogs(mod.logger, level="WARNING") as logs:
            body = provider._http_get("https://subf2m.co/subtitles", config={"verify_ssl": False})

        self.assertEqual(body, b"ok")
        self.assertEqual(len(seen), 1)
        self.assertTrue(any("verify_ssl=False" in line for line in logs.output))


class AnubisPowHardeningTests(unittest.TestCase):
    def test_submitted_solution_has_the_requested_leading_zero_hex_digits(self):
        # Anubis checks strings.HasPrefix(response, strings.Repeat("0", difficulty)).
        page = (
            '<script id="anubis_challenge" type="application/json">'
            '{"challenge":{"id":"c-1","randomData":"seed","difficulty":4,"method":"fast"}}</script>'
        ).encode("utf-8")

        class Response:
            status_code = 200
            headers = {}
            cookies = ()
            text = page.decode("utf-8")
            content = page

            def __init__(self, url):
                self.url = url

            def iter_content(self, chunk_size=None):
                yield page

            def close(self):
                pass

        class Session:
            cookies = ()

            def __init__(self):
                self.urls = []

            def get(self, url, **_kwargs):
                self.urls.append(url)
                return Response(url)

        for provider_id, site in (
            ("napiprojekt", "https://www.napiprojekt.pl"),
            ("sub_scene", "https://sub-scene.com"),
            ("yavkanet", "https://yavka.net"),
        ):
            with self.subTest(provider=provider_id):
                session = Session()
                url = f"{site}/.within.website/?redir=/"
                _load_provider(provider_id).solve_anubis_challenge(session, url, f"{site}/", timeout=30)
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(session.urls[-1]).query)
                expected = hashlib.sha256(f"seed{query['nonce'][0]}".encode("utf-8")).hexdigest()
                self.assertEqual(query["response"], [expected])
                self.assertTrue(expected.startswith("0000"), expected)

    def test_pow_difficulty_iteration_and_deadline_caps(self):
        cases = [
            ("turkcealtyaziorg", 9),
            ("yavkanet", 25),
            ("sub_scene", 64),
        ]
        for provider_id, excessive_difficulty in cases:
            with self.subTest(provider=provider_id):
                mod = _load_provider(provider_id)
                with self.assertRaises(ValueError):
                    mod._solve_pow("seed", excessive_difficulty)
                with self.assertRaises(ValueError):
                    mod._solve_pow("seed", -1)
                with self.assertRaises(TimeoutError):
                    mod._solve_pow("seed", 4, deadline=time.monotonic() - 1.0)
                with self.assertRaises(TimeoutError):
                    mod._solve_pow("seed", 4, max_iterations=1)

                _digest, delay = mod._solve_preact("seed", 999999)
                self.assertLessEqual(delay, mod.ANUBIS_MAX_DELAY_SECONDS)

    def test_metarefresh_rejects_cross_origin_redirect_and_caps_delay(self):
        for provider_id in ("turkcealtyaziorg", "yavkanet", "sub_scene"):
            with self.subTest(provider=provider_id):
                mod = _load_provider(provider_id)
                evil_html = '<meta http-equiv="refresh" content="999; url=https://evil.example/.within.website/x">'
                session = SimpleNamespace(
                    cookies={},
                    get=lambda url, **kwargs: SimpleNamespace(text=evil_html, headers={}, cookies={}),
                )
                with self.assertRaises(ValueError):
                    mod.solve_anubis_challenge(
                        session,
                        "https://example.org/.within.website/challenge",
                        "https://example.org/",
                    )


class ZimukuAndSubSceneHardeningTests(unittest.TestCase):
    def test_zimuku_rejects_invalid_captcha_solver_url_before_sending_bearer(self):
        mod = _load_provider("zimuku")
        provider = mod.ZimukuProvider()
        called = []
        provider._raw_request = lambda *args, **kwargs: called.append((args, kwargs)) or b'{"response":"ok"}'

        for bad_url in (
            "file:///etc/passwd",
            "ftp://solver.example/solve",
            "https://user:pass@solver.example/solve",
            "/relative/path",
        ):
            with self.subTest(url=bad_url):
                result = provider._solve_with_external_solver(
                    {"image_b64": "Qk0="},
                    {"captcha_solver_token": "bearer-secret"},
                    bad_url,
                )
                self.assertIsNone(result)
        self.assertEqual(called, [])

        with self.assertRaises(ValueError):
            mod.ZimukuProvider()._raw_request("file:///etc/passwd")

    def test_sub_scene_propagates_detail_and_download_errors_with_logging(self):
        mod = _load_provider("sub_scene")
        with mock.patch.object(mod, "_http_get", side_effect=RuntimeError("upstream boom")):
            with self.assertLogs(mod.logger, level="WARNING"):
                with self.assertRaises(RuntimeError):
                    mod._get_detail_page("/subscene/123", delay_ms=0, config={}, state={})
            with self.assertLogs(mod.logger, level="WARNING"):
                with self.assertRaises(RuntimeError):
                    mod._get_subtitle_detail("/subtitle/123", delay_ms=0, config={}, state={})
            with self.assertLogs(mod.logger, level="WARNING"):
                with self.assertRaises(RuntimeError):
                    mod._download_subtitle("/download/123", delay_ms=0, config={}, state={})


class RetryBackoffAndCiHardeningTests(unittest.TestCase):
    def test_subssabbz_caps_retry_after(self):
        mod = _load_provider("subssabbz")
        err = urllib.error.HTTPError(
            "http://subs.sab.bz/", 403, "Forbidden", {"Retry-After": "120"}, io.BytesIO(b"")
        )
        try:
            self.assertEqual(mod._retry_delay_seconds(err, 1), mod.RETRY_BACKOFF_CAP_SECONDS)
        finally:
            err.close()

    def test_subsarr_bounds_retry_delay_and_rejects_file_scheme(self):
        mod = _load_provider("subsarr")
        provider = mod.SubsarrProvider()
        with self.assertRaises(ValueError):
            provider._http_get_bytes("file:///etc/passwd")
        self.assertEqual(mod._retry_delay_seconds(0), 0.5)
        self.assertEqual(mod._retry_delay_seconds(1), 1.0)
        err = urllib.error.HTTPError(
            "https://subsarr.test/api", 503, "Unavailable", {"Retry-After": "90"}, io.BytesIO(b"")
        )
        try:
            self.assertEqual(mod._retry_delay_seconds(0, err), mod.RETRY_BACKOFF_CAP_SECONDS)
        finally:
            err.close()

    def test_fansubs_caps_retry_after(self):
        mod = _load_provider("fansubs")
        self.assertEqual(mod._rate_limit_delay_seconds({}), 2.0)
        self.assertEqual(mod._rate_limit_delay_seconds({"Retry-After": "3"}), 3.0)
        self.assertEqual(mod._rate_limit_delay_seconds({"Retry-After": "60"}), 5.0)

    def test_ci_workflow_enforces_require_hashes_for_provider_test_deps(self):
        ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(ci_yml.count("--require-hashes"), 2)


if __name__ == "__main__":
    unittest.main()
