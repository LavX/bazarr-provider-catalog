"""Generic Custom HTTP/JSON REST subtitle provider for Bazarr+ Provider Hub.

Allows self-hosters to integrate private or custom JSON subtitle APIs through
configuration (endpoint URL, secret auth headers, query parameter mapping,
JSON results path, and dot-notation field mapping) without writing a dedicated
provider bundle.

Security posture:
- Strict URL and SSRF validation blocks non-HTTP(S) schemes, embedded
  credentials, loopback, link-local/cloud metadata, unspecified, multicast,
  and reserved IP targets, enforced both on URL parsing and at socket connect
  time (preventing DNS rebinding).
- Redirects are bounded (max 3), reject HTTPS-to-HTTP downgrades, re-validate
  each target against the SSRF guard, and strip all auth headers on origin
  changes.
- Wall-clock request deadlines and bounded chunked reads cap search responses
  at 4 MiB and downloads at 16 MiB.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROVIDER_ID = "customapi"
USER_AGENT = "BazarrProviderHub-CustomAPI/0.1.0"

DEFAULT_TIMEOUT_SECONDS = 15
MIN_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 60
MAX_SEARCH_BYTES = 4 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
MAX_REDIRECTS = 3
MAX_RESULTS = 200

SUBTITLE_EXTENSIONS = frozenset({"srt", "ass", "ssa", "vtt", "sub", "smi", "txt"})
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+)\}")
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)
_AUTH_HEADER_NAMES_LOWER = frozenset({"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie"})

DEFAULT_FIELD_MAP = {
    "id": "id",
    "language": "language",
    "download_url": "download_url",
    "filename": "filename",
    "release": "release",
    "hearing_impaired": "hearing_impaired",
    "forced": "forced",
    "score": "score",
    "page_link": "page_link",
    "ai_translated": "ai_translated",
    "machine_translated": "machine_translated",
}

_ALPHA3_TO_ALPHA2 = {
    "ara": "ar",
    "aze": "az",
    "bel": "be",
    "ben": "bn",
    "bos": "bs",
    "bul": "bg",
    "cat": "ca",
    "ces": "cs",
    "dan": "da",
    "deu": "de",
    "ell": "el",
    "eng": "en",
    "epo": "eo",
    "est": "et",
    "eus": "eu",
    "fas": "fa",
    "fin": "fi",
    "fra": "fr",
    "heb": "he",
    "hin": "hi",
    "hrv": "hr",
    "hun": "hu",
    "hye": "hy",
    "ind": "id",
    "isl": "is",
    "ita": "it",
    "jpn": "ja",
    "kan": "kn",
    "kat": "ka",
    "kaz": "kk",
    "khm": "km",
    "kor": "ko",
    "kur": "ku",
    "lav": "lv",
    "lit": "lt",
    "mal": "ml",
    "mar": "mr",
    "mkd": "mk",
    "mon": "mn",
    "msa": "ms",
    "mya": "my",
    "nep": "ne",
    "nld": "nl",
    "nor": "no",
    "pan": "pa",
    "pol": "pl",
    "por": "pt",
    "pus": "ps",
    "ron": "ro",
    "rus": "ru",
    "sin": "si",
    "slk": "sk",
    "slv": "sl",
    "spa": "es",
    "sqi": "sq",
    "srp": "sr",
    "swa": "sw",
    "swe": "sv",
    "tam": "ta",
    "tel": "te",
    "tgl": "tl",
    "tha": "th",
    "tur": "tr",
    "ukr": "uk",
    "urd": "ur",
    "uzb": "uz",
    "vie": "vi",
    "zho": "zh",
}
_ALPHA2_TO_ALPHA3 = {v: k for k, v in _ALPHA3_TO_ALPHA2.items()}
_LANG_ALIASES = {
    "pb": ("por", "pt", "BR"),
    "pob": ("por", "pt", "BR"),
    "pt-br": ("por", "pt", "BR"),
    "por-br": ("por", "pt", "BR"),
    "ea": ("spa", "es", "MX"),
    "spl": ("spa", "es", "MX"),
    "es-419": ("spa", "es", "MX"),
    "es-mx": ("spa", "es", "MX"),
    "spa-mx": ("spa", "es", "MX"),
    "zt": ("zho", "zh", "TW"),
    "zht": ("zho", "zh", "TW"),
    "zh-tw": ("zho", "zh", "TW"),
    "zho-tw": ("zho", "zh", "TW"),
    "zh-hant": ("zho", "zh", "TW"),
    "zh-cn": ("zho", "zh", None),
    "zh-hans": ("zho", "zh", None),
    "iw": ("heb", "he", None),
    "in": ("ind", "id", None),
    "fil": ("tgl", "tl", None),
    "fre": ("fra", "fr", None),
    "ger": ("deu", "de", None),
    "dut": ("nld", "nl", None),
    "chi": ("zho", "zh", None),
    "cze": ("ces", "cs", None),
    "gre": ("ell", "el", None),
    "per": ("fas", "fa", None),
    "rum": ("ron", "ro", None),
    "slo": ("slk", "sk", None),
}


class ConfigurationError(ValueError):
    """Raised when the provider configuration is invalid or unsafe."""


class ServiceUnavailable(RuntimeError):
    """Raised when the custom API endpoint cannot be reached or fails."""


class AuthenticationError(ValueError):
    """Raised when the custom API rejects the configured credentials."""


def _coerce_int(value):
    """Safely extract an integer from scalar or multi-episode list/tuple values."""
    if isinstance(value, (list, tuple)):
        for item in value:
            parsed = _coerce_int(item)
            if parsed is not None:
                return parsed
        return None
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdecimal() and text not in ("", "-"):
            return int(text)
    return None


def _coerce_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if item not in (None, "")]
        return " ".join(parts)
    return str(value).strip()


def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in ("true", "1", "yes", "on"):
            return True
        if lower in ("false", "0", "no", "off", ""):
            return False
    return None


def _is_blocked_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    )


def _check_hostname_ssrf(host):
    lower = (host or "").strip().lower().rstrip(".")
    if not lower:
        raise ConfigurationError("URL must include a hostname")
    if lower in _BLOCKED_HOSTNAMES or lower.endswith(".localhost"):
        raise ConfigurationError("URL points to a blocked local or metadata host")
    try:
        ip_obj = ipaddress.ip_address(lower)
    except ValueError:
        return
    if _is_blocked_ip(ip_obj):
        raise ConfigurationError("URL points to a blocked loopback, link-local, or reserved IP address")


def _origin_of(url):
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def validate_url(url, *, context="URL"):
    """Validate an HTTP/HTTPS URL and reject SSRF-unsafe targets."""
    if not isinstance(url, str) or not url.strip():
        raise ConfigurationError(f"{context} is required")
    cleaned = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ConfigurationError(f"{context} contains control characters")
    try:
        parts = urllib.parse.urlsplit(cleaned)
    except ValueError:
        raise ConfigurationError(f"{context} is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigurationError(f"{context} must use http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ConfigurationError(f"{context} must not include embedded credentials")
    if parts.fragment:
        raise ConfigurationError(f"{context} must not include a fragment")
    try:
        _ = parts.port
    except ValueError:
        raise ConfigurationError(f"{context} has an invalid port") from None
    host = parts.hostname
    if not host:
        raise ConfigurationError(f"{context} must include a hostname")
    if not host.isascii():
        raise ConfigurationError(f"{context} hostname must be ASCII")
    _check_hostname_ssrf(host)
    return cleaned


def _resolve_and_validate_addresses(host, port):
    """Resolve DNS and reject any blocked IP address before opening a socket."""
    _check_hostname_ssrf(host)
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except OSError as exc:
        raise ServiceUnavailable(f"could not resolve host ({type(exc).__name__})") from None
    if not infos:
        raise ServiceUnavailable("DNS resolution returned no addresses")
    validated = []
    for family, socktype, proto, canonname, sockaddr in infos:
        ip_text = sockaddr[0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_text)
        except ValueError:
            raise ConfigurationError("resolved address is not a valid IP") from None
        if _is_blocked_ip(ip_obj):
            raise ConfigurationError("resolved address points to a blocked loopback, link-local, or reserved IP")
        validated.append((family, socktype, proto, canonname, sockaddr))
    return validated


_LOCAL = threading.local()


def _connect_validated(address, timeout=None, source_address=None):
    host, port = address
    infos = _resolve_and_validate_addresses(host, port)
    deadline = getattr(_LOCAL, "deadline", None)
    last_error = None
    for family, socktype, proto, _canon, sockaddr in infos:
        remaining = timeout
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("request ran out of its time budget")
            remaining = left if remaining is None else min(remaining, left)
        sock = socket.socket(family, socktype, proto)
        try:
            if remaining is not None:
                sock.settimeout(remaining)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
        except BaseException:
            sock.close()
            raise
    raise last_error or OSError("failed to connect")


class _SafeHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _connect_validated((self.host, self.port), self.timeout, self.source_address)


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        raw_sock = _connect_validated((self.host, self.port), self.timeout, self.source_address)
        try:
            deadline = getattr(_LOCAL, "deadline", None)
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("TLS handshake ran out of its time budget")
                raw_sock.settimeout(left)
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_SafeHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SafeHTTPSConnection, req, context=self._context)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validates every redirect hop against SSRF rules and strips auth off-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = getattr(req, "_redirect_hops", 0) + 1
        if hops > MAX_REDIRECTS:
            fp.close()
            raise ServiceUnavailable("too many redirects")
        resolved = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        try:
            validate_url(resolved, context="Redirect target")
        except ConfigurationError:
            fp.close()
            raise
        if urllib.parse.urlsplit(req.full_url).scheme.lower() == "https":
            if urllib.parse.urlsplit(resolved).scheme.lower() != "https":
                fp.close()
                raise ConfigurationError("refusing HTTPS-to-HTTP redirect downgrade")
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        new_req._redirect_hops = hops
        origin_allowed = getattr(req, "_auth_origin", None)
        auth_keys = getattr(req, "_auth_header_keys", frozenset())
        if origin_allowed is None or _origin_of(resolved) != origin_allowed:
            for key in list(new_req.headers):
                if key.lower() in auth_keys or key.lower() in _AUTH_HEADER_NAMES_LOWER:
                    new_req.remove_header(key)
            for key in list(new_req.unredirected_hdrs):
                if key.lower() in auth_keys or key.lower() in _AUTH_HEADER_NAMES_LOWER:
                    del new_req.unredirected_hdrs[key]
        else:
            new_req._auth_origin = origin_allowed
            new_req._auth_header_keys = auth_keys
        return new_req


_OPENER = urllib.request.build_opener(_SafeRedirectHandler, _SafeHTTPHandler, _SafeHTTPSHandler)


def _read_bounded(response, max_bytes, deadline):
    chunks = []
    total = 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ServiceUnavailable("endpoint did not finish sending within the timeout")
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(left)
        chunk = response.read(min(READ_CHUNK_BYTES, max_bytes + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            raise ServiceUnavailable("endpoint response exceeded size limit")
        chunks.append(chunk)


def _validate_header_pair(name, value):
    if not isinstance(name, str) or not _HEADER_NAME_RE.match(name.strip()):
        raise ConfigurationError("invalid HTTP header name in configuration")
    if not isinstance(value, str):
        raise ConfigurationError("HTTP header value must be a string")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ConfigurationError("HTTP header value contains forbidden control characters")
    return name.strip(), value


def _build_auth_headers(config):
    headers = {}
    api_key = str((config or {}).get("api_key") or "")
    if api_key:
        header_name = str((config or {}).get("auth_header") or "X-Api-Key").strip() or "X-Api-Key"
        prefix = str((config or {}).get("auth_prefix") or "")
        k, v = _validate_header_pair(header_name, f"{prefix}{api_key}")
        headers[k] = v
    raw_extra = str((config or {}).get("auth_headers_json") or "").strip()
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
        except ValueError:
            raise ConfigurationError("auth_headers_json must be valid JSON") from None
        if not isinstance(parsed, dict):
            raise ConfigurationError("auth_headers_json must be a JSON object")
        for key, val in parsed.items():
            k, v = _validate_header_pair(key, str(val))
            headers[k] = v
    return headers


def _parse_field_map(config):
    mapping = dict(DEFAULT_FIELD_MAP)
    raw = str((config or {}).get("field_map") or "").strip()
    if not raw:
        return mapping
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ConfigurationError("field_map must be valid JSON") from None
    if not isinstance(parsed, dict):
        raise ConfigurationError("field_map must be a JSON object")
    for key, path in parsed.items():
        if key not in DEFAULT_FIELD_MAP:
            continue
        if path is None or path == "":
            mapping[key] = ""
        elif isinstance(path, str):
            mapping[key] = path.strip()
        else:
            raise ConfigurationError(f"field_map[{key!r}] must be a string path")
    return mapping


def _parse_extra_params(config):
    raw = str((config or {}).get("extra_params") or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ConfigurationError("extra_params JSON is invalid") from None
        if not isinstance(parsed, dict):
            raise ConfigurationError("extra_params JSON must be an object")
        return {str(k): "" if v is None else str(v) for k, v in parsed.items()}
    params = {}
    if "\n" in raw:
        for line in raw.splitlines():
            line = line.strip()
            if not line or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip():
                params[key.strip()] = val.strip()
        return params
    for key, val in urllib.parse.parse_qsl(raw, keep_blank_values=True):
        if key:
            params[key] = val
    return params


def _timeout_seconds(config):
    raw = (config or {}).get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT_SECONDS
    parsed = _coerce_int(raw)
    if parsed is None or not (MIN_TIMEOUT_SECONDS <= parsed <= MAX_TIMEOUT_SECONDS):
        raise ConfigurationError(
            f"timeout_seconds must be an integer between {MIN_TIMEOUT_SECONDS} and {MAX_TIMEOUT_SECONDS}"
        )
    return parsed


def traverse_path(obj, path):
    """Traverse a JSON object using dot notation (supporting list indices)."""
    if path is None:
        return None
    cleaned = str(path).strip()
    if not cleaned or cleaned == ".":
        return obj
    current = obj
    for segment in cleaned.split("."):
        if current is None:
            return None
        if isinstance(current, dict):
            current = current.get(segment)
        elif isinstance(current, list) and segment.isdigit():
            idx = int(segment)
            current = current[idx] if 0 <= idx < len(current) else None
        else:
            return None
    return current


def normalize_language(value):
    """Return ``(alpha3, alpha2, country_or_None)`` for a language code or dict."""
    country = None
    if isinstance(value, dict):
        country = (value.get("country_alpha2") or value.get("country") or "").strip().upper() or None
        raw = str(value.get("alpha3") or value.get("alpha2") or value.get("code") or "").strip()
    else:
        raw = str(value or "").strip()
    if not raw:
        return None
    cleaned = raw.replace("_", "-").lower()
    if cleaned in _LANG_ALIASES:
        a3, a2, alias_country = _LANG_ALIASES[cleaned]
        return (a3, a2, country or alias_country)
    base, _, suffix = cleaned.partition("-")
    if not country and len(suffix) == 2 and suffix.isalpha():
        country = suffix.upper()
    if base in _ALPHA3_TO_ALPHA2:
        return (base, _ALPHA3_TO_ALPHA2[base], country)
    if base in _ALPHA2_TO_ALPHA3:
        return (_ALPHA2_TO_ALPHA3[base], base, country)
    if base in _LANG_ALIASES:
        a3, a2, alias_country = _LANG_ALIASES[base]
        return (a3, a2, country or alias_country)
    return None


def _requested_languages(languages):
    specs = []
    for item in languages or []:
        norm = normalize_language(item)
        if not norm:
            continue
        hi = bool(item.get("hi")) if isinstance(item, dict) else False
        forced = bool(item.get("forced")) if isinstance(item, dict) else False
        specs.append((norm[0], norm[1], norm[2], hi, forced))
    return specs


def _interpolate_template(template, context, *, url_encode=False):
    def replace(match):
        key = match.group(1)
        if key not in context:
            return match.group(0)
        val = str(context[key])
        return urllib.parse.quote(val, safe="") if url_encode else val

    return _PLACEHOLDER_RE.sub(replace, template)


def _template_context(video, req_specs):
    kind = str((video or {}).get("kind") or "movie").lower()
    title = _coerce_text((video or {}).get("series" if kind == "episode" else "title"))
    if not title:
        title = _coerce_text((video or {}).get("title") or (video or {}).get("original_name"))
    year = _coerce_int((video or {}).get("year"))
    season = _coerce_int((video or {}).get("season")) if kind == "episode" else None
    episode = _coerce_int((video or {}).get("episode")) if kind == "episode" else None
    imdb_raw = (video or {}).get("series_imdb_id" if kind == "episode" else "imdb_id") or (video or {}).get("imdb_id")
    imdb_id = _coerce_text(imdb_raw)
    tmdb_raw = (video or {}).get("series_tmdb_id" if kind == "episode" else "tmdb_id") or (video or {}).get("tmdb_id")
    tmdb_id = _coerce_int(tmdb_raw)
    alpha2s = []
    alpha3s = []
    for a3, a2, _country, _hi, _forced in req_specs:
        if a2 not in alpha2s:
            alpha2s.append(a2)
        if a3 not in alpha3s:
            alpha3s.append(a3)
    query = title
    if kind == "episode" and season is not None and episode is not None and title:
        query = f"{title} S{season:02d}E{episode:02d}"
    elif kind == "movie" and year is not None and title:
        query = f"{title} {year}"
    return {
        "type": kind,
        "title": title,
        "series": _coerce_text((video or {}).get("series")),
        "query": query,
        "year": "" if year is None else str(year),
        "season": "" if season is None else str(season),
        "episode": "" if episode is None else str(episode),
        "imdb_id": imdb_id,
        "tmdb_id": "" if tmdb_id is None else str(tmdb_id),
        "language": alpha2s[0] if alpha2s else "",
        "languages": ",".join(alpha2s),
        "language_alpha3": alpha3s[0] if alpha3s else "",
        "languages_alpha3": ",".join(alpha3s),
    }


def _build_search_url(base_url, video, req_specs, extra_params):
    context = _template_context(video, req_specs)
    had_placeholders = bool(_PLACEHOLDER_RE.search(base_url))
    expanded = _interpolate_template(base_url, context, url_encode=True)
    parts = urllib.parse.urlsplit(expanded)
    query_pairs = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))

    if not had_placeholders:
        defaults = {
            "type": context["type"],
            "query": context["query"],
            "languages": context["languages"],
        }
        for opt_key in ("imdb_id", "tmdb_id", "year", "season", "episode"):
            if context[opt_key]:
                defaults[opt_key] = context[opt_key]
        for key, value in defaults.items():
            if key not in query_pairs and value != "":
                query_pairs[key] = value

    for key, value in (extra_params or {}).items():
        rendered = _interpolate_template(str(value), context, url_encode=False)
        query_pairs[key] = rendered

    encoded_query = urllib.parse.urlencode(query_pairs)
    rebuilt = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, encoded_query, ""))
    return validate_url(rebuilt, context="Search URL")


def _match_requested_language(item_lang, item_hi, item_forced, req_specs):
    """Return a language dict if the item matches a requested language, else None."""
    norm = normalize_language(item_lang)
    if norm is None:
        return None
    item_a3, item_a2, item_country = norm
    effective_hi = bool(item_hi)
    effective_forced = bool(item_forced)
    for req_a3, req_a2, req_country, req_hi, req_forced in req_specs:
        if item_a3 != req_a3:
            continue
        if req_country and item_country != req_country:
            continue
        if effective_hi != req_hi:
            continue
        if effective_forced != req_forced:
            continue
        payload = {
            "alpha3": item_a3,
            "alpha2": item_a2,
            "hi": effective_hi,
            "forced": effective_forced,
        }
        if item_country:
            payload["country_alpha2"] = item_country
        return payload
    return None


def _derive_matches(video, release_text):
    kind = (video or {}).get("kind")
    matches = []
    norm_release = re.sub(r"[^a-z0-9]+", " ", (release_text or "").lower()).strip()
    tokens = set(norm_release.split())
    if kind == "movie":
        title_tokens = [t for t in re.sub(r"[^a-z0-9]+", " ", _coerce_text(video.get("title")).lower()).split() if t]
        if title_tokens and all(t in tokens for t in title_tokens):
            matches.append("title")
        year = _coerce_int(video.get("year"))
        if year and str(year) in tokens:
            matches.append("year")
    elif kind == "episode":
        series_tokens = [t for t in re.sub(r"[^a-z0-9]+", " ", _coerce_text(video.get("series")).lower()).split() if t]
        if series_tokens and all(t in tokens for t in series_tokens):
            matches.append("series")
        season = _coerce_int(video.get("season"))
        episode = _coerce_int(video.get("episode"))
        if season is not None and re.search(rf"\bs0*{season}(?=e|\W|$)", norm_release):
            matches.append("season")
        if season is not None and episode is not None and re.search(rf"\bs0*{season}e0*{episode}\b", norm_release):
            matches.append("episode")
    return matches


def _is_zip(body):
    return body.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def _is_html(body):
    head = body[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _subtitle_format(filename, download_url):
    for candidate in (filename, urllib.parse.urlsplit(download_url or "").path):
        ext = os.path.splitext(str(candidate or ""))[1].lstrip(".").lower()
        if ext in SUBTITLE_EXTENSIONS:
            return ext
    return "srt"


class CustomApiProvider:
    """Provider Hub v1 plugin for generic user-configured HTTP/JSON REST APIs."""

    def _http_get(self, url, *, headers, timeout, max_bytes, auth_origin=None, auth_header_keys=frozenset()):
        safe_url = validate_url(url, context="Request URL")
        req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, */*"}
        for key, value in (headers or {}).items():
            req_headers[key] = value
        req = urllib.request.Request(safe_url, headers=req_headers, method="GET")
        req._auth_origin = auth_origin
        req._auth_header_keys = auth_header_keys
        deadline = time.monotonic() + float(timeout)
        _LOCAL.deadline = deadline
        try:
            try:
                response = _OPENER.open(req, timeout=float(timeout))
            except urllib.error.HTTPError as error:
                status = error.code
                error.close()
                if status in (401, 403):
                    raise AuthenticationError(f"Custom API rejected credentials (HTTP {status})") from None
                raise ServiceUnavailable(f"Custom API returned HTTP {status}") from None
            except ConfigurationError:
                raise
            except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, OSError, http.client.HTTPException):
                raise ServiceUnavailable("Custom API request failed or timed out") from None
            with response:
                status = response.getcode()
                if status in (401, 403):
                    raise AuthenticationError(f"Custom API rejected credentials (HTTP {status})")
                if status != 200:
                    raise ServiceUnavailable(f"Custom API returned HTTP {status}")
                return _read_bounded(response, max_bytes, deadline)
        finally:
            _LOCAL.deadline = None

    def search(self, video, languages, config):
        config = dict(config or {})
        base_url = validate_url(config.get("search_url"), context="search_url")
        timeout = _timeout_seconds(config)
        auth_headers = _build_auth_headers(config)
        field_map = _parse_field_map(config)
        extra_params = _parse_extra_params(config)
        results_path = str(config.get("results_path") if config.get("results_path") is not None else "results").strip()

        req_specs = _requested_languages(languages)
        if not req_specs:
            return []

        search_url = _build_search_url(base_url, video or {}, req_specs, extra_params)
        search_origin = _origin_of(base_url)
        auth_keys = frozenset(key.lower() for key in auth_headers)

        body = self._http_get(
            search_url,
            headers=auth_headers,
            timeout=timeout,
            max_bytes=MAX_SEARCH_BYTES,
            auth_origin=search_origin,
            auth_header_keys=auth_keys,
        )
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ServiceUnavailable("Custom API search response is not valid JSON") from None

        items = traverse_path(data, results_path)
        if items is None:
            return []
        if not isinstance(items, list):
            raise ServiceUnavailable("Custom API results_path did not resolve to a JSON array")

        results = []
        seen_ids = set()
        episode_num = _coerce_int((video or {}).get("episode")) if (video or {}).get("kind") == "episode" else None

        for idx, item in enumerate(items[:MAX_RESULTS]):
            if not isinstance(item, dict):
                continue
            raw_download = traverse_path(item, field_map["download_url"])
            if not isinstance(raw_download, str) or not raw_download.strip():
                continue
            resolved_download = urllib.parse.urljoin(base_url, raw_download.strip())
            try:
                safe_download = validate_url(resolved_download, context="download_url")
            except ConfigurationError:
                continue

            raw_lang = traverse_path(item, field_map["language"])
            item_hi = _coerce_bool(traverse_path(item, field_map["hearing_impaired"])) if field_map["hearing_impaired"] else None
            item_forced = _coerce_bool(traverse_path(item, field_map["forced"])) if field_map["forced"] else None
            language_obj = _match_requested_language(raw_lang, item_hi, item_forced, req_specs)
            if language_obj is None:
                continue

            raw_id = traverse_path(item, field_map["id"]) if field_map["id"] else None
            item_id = _coerce_text(raw_id) or hashlib.sha256(safe_download.encode("utf-8")).hexdigest()[:16]
            candidate_id = f"{PROVIDER_ID}-{item_id}-{language_obj['alpha3']}"
            if language_obj.get("country_alpha2"):
                candidate_id = f"{candidate_id}-{language_obj['country_alpha2'].lower()}"
            if candidate_id in seen_ids:
                continue
            seen_ids.add(candidate_id)

            filename = _coerce_text(traverse_path(item, field_map["filename"])) if field_map["filename"] else ""
            release = _coerce_text(traverse_path(item, field_map["release"])) if field_map["release"] else ""
            if not filename:
                path_name = os.path.basename(urllib.parse.urlsplit(safe_download).path)
                filename = path_name or f"{PROVIDER_ID}.{item_id}.{language_obj['alpha2']}.srt"
            if not release:
                release = filename

            raw_score = traverse_path(item, field_map["score"]) if field_map["score"] else None
            score = _coerce_int(raw_score)
            matches = _derive_matches(video or {}, release)
            if score is None:
                score = 90 if matches else 75
            else:
                score = max(0, min(100, score))

            ai_translated = bool(_coerce_bool(traverse_path(item, field_map["ai_translated"]))) if field_map["ai_translated"] else False
            machine_translated = bool(_coerce_bool(traverse_path(item, field_map["machine_translated"]))) if field_map["machine_translated"] else False

            page_link = None
            if field_map["page_link"]:
                raw_page = traverse_path(item, field_map["page_link"])
                if isinstance(raw_page, str) and raw_page.strip():
                    try:
                        page_link = validate_url(urllib.parse.urljoin(base_url, raw_page.strip()), context="page_link")
                    except ConfigurationError:
                        page_link = None

            payload = {
                "provider": PROVIDER_ID,
                "schema": 1,
                "download_url": safe_download,
                "filename": filename,
                "language": language_obj["alpha3"],
            }
            if episode_num is not None:
                payload["episode"] = episode_num

            candidate = {
                "provider": PROVIDER_ID,
                "id": candidate_id,
                "language": language_obj,
                "release_info": release,
                "filename": filename,
                "matches": matches,
                "score": score,
                "score_without_hash": score,
                "score_out_of": 100,
                "hash_verifiable": False,
                "hearing_impaired_verifiable": item_hi is not None,
                "hearing_impaired": bool(language_obj["hi"]),
                "ai_translated": ai_translated,
                "machine_translated": machine_translated,
                "display": {
                    "source": PROVIDER_ID,
                    "release": release,
                },
                "provider_payload": payload,
            }
            if page_link:
                candidate["page_link"] = page_link
            results.append(candidate)

        results.sort(key=lambda entry: entry["score"], reverse=True)
        return results

    def download(self, provider_payload, language, config):
        del language
        config = dict(config or {})
        payload = dict(provider_payload or {})
        base_url = validate_url(config.get("search_url"), context="search_url")
        raw_url = payload.get("download_url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ValueError("customapi download requires download_url")
        safe_url = validate_url(urllib.parse.urljoin(base_url, raw_url.strip()), context="download_url")

        timeout = _timeout_seconds(config)
        search_origin = _origin_of(base_url)
        send_auth = config.get("send_auth_on_download", True) is True
        auth_headers = _build_auth_headers(config) if send_auth and _origin_of(safe_url) == search_origin else {}
        auth_keys = frozenset(key.lower() for key in auth_headers)

        body = self._http_get(
            safe_url,
            headers=auth_headers,
            timeout=timeout,
            max_bytes=MAX_DOWNLOAD_BYTES,
            auth_origin=search_origin if auth_headers else None,
            auth_header_keys=auth_keys,
        )
        fmt = _subtitle_format(payload.get("filename"), safe_url)
        if not body:
            return {
                "content_b64": "",
                "content_sha256": "",
                "content_type": "application/x-subrip",
                "format": fmt,
                "empty": True,
            }
        if _is_zip(body):
            result = {
                "archive_b64": base64.b64encode(body).decode("ascii"),
                "archive_sha256": hashlib.sha256(body).hexdigest(),
            }
            episode = _coerce_int(payload.get("episode"))
            if episode is not None:
                result["episode"] = episode
            return result
        if _is_html(body):
            raise ValueError("Custom API download returned an HTML page instead of a subtitle")
        result = {
            "content_b64": base64.b64encode(body).decode("ascii"),
            "content_sha256": hashlib.sha256(body).hexdigest(),
            "content_type": "application/x-subrip",
            "format": fmt,
            "empty": False,
        }
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            result["encoding"] = "utf-8"
        return result
