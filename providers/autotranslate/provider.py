"""Auto Translate provider for the Bazarr+ Provider Hub catalog."""

from __future__ import annotations

import base64
import hashlib
import os

PROVIDER_ID = "autotranslate"
HOST_TRANSLATION_CAPABILITY = "host.translation.v1"
UPLOADER_NAME = "Bazarr+ Auto Translate"

ALPHA3_TO_ALPHA2 = {
    "aar": "aa",
    "abk": "ab",
    "afr": "af",
    "aka": "ak",
    "amh": "am",
    "ara": "ar",
    "arg": "an",
    "asm": "as",
    "ava": "av",
    "ave": "ae",
    "aym": "ay",
    "aze": "az",
    "bak": "ba",
    "bam": "bm",
    "bel": "be",
    "ben": "bn",
    "bis": "bi",
    "bod": "bo",
    "bos": "bs",
    "bre": "br",
    "bul": "bg",
    "cat": "ca",
    "ces": "cs",
    "cha": "ch",
    "che": "ce",
    "chu": "cu",
    "chv": "cv",
    "cor": "kw",
    "cos": "co",
    "cre": "cr",
    "cym": "cy",
    "dan": "da",
    "deu": "de",
    "div": "dv",
    "dzo": "dz",
    "ell": "el",
    "eng": "en",
    "epo": "eo",
    "est": "et",
    "eus": "eu",
    "ewe": "ee",
    "fao": "fo",
    "fas": "fa",
    "fij": "fj",
    "fin": "fi",
    "fra": "fr",
    "fry": "fy",
    "ful": "ff",
    "gla": "gd",
    "gle": "ga",
    "glg": "gl",
    "glv": "gv",
    "grn": "gn",
    "guj": "gu",
    "hat": "ht",
    "hau": "ha",
    "hbs": "sh",
    "heb": "he",
    "her": "hz",
    "hin": "hi",
    "hmo": "ho",
    "hrv": "hr",
    "hun": "hu",
    "hye": "hy",
    "ibo": "ig",
    "ido": "io",
    "iii": "ii",
    "iku": "iu",
    "ile": "ie",
    "ina": "ia",
    "ind": "id",
    "ipk": "ik",
    "isl": "is",
    "ita": "it",
    "jav": "jv",
    "jpn": "ja",
    "kal": "kl",
    "kan": "kn",
    "kas": "ks",
    "kat": "ka",
    "kau": "kr",
    "kaz": "kk",
    "khm": "km",
    "kik": "ki",
    "kin": "rw",
    "kir": "ky",
    "kom": "kv",
    "kon": "kg",
    "kor": "ko",
    "kua": "kj",
    "kur": "ku",
    "lao": "lo",
    "lat": "la",
    "lav": "lv",
    "lim": "li",
    "lin": "ln",
    "lit": "lt",
    "ltz": "lb",
    "lub": "lu",
    "lug": "lg",
    "mah": "mh",
    "mal": "ml",
    "mar": "mr",
    "mkd": "mk",
    "mlg": "mg",
    "mlt": "mt",
    "mon": "mn",
    "mri": "mi",
    "msa": "ms",
    "mya": "my",
    "nau": "na",
    "nav": "nv",
    "nbl": "nr",
    "nde": "nd",
    "ndo": "ng",
    "nep": "ne",
    "nld": "nl",
    "nno": "nn",
    "nob": "nb",
    "nor": "no",
    "nya": "ny",
    "oci": "oc",
    "oji": "oj",
    "ori": "or",
    "orm": "om",
    "oss": "os",
    "pan": "pa",
    "pli": "pi",
    "pol": "pl",
    "por": "pt",
    "pus": "ps",
    "que": "qu",
    "roh": "rm",
    "ron": "ro",
    "run": "rn",
    "rus": "ru",
    "sag": "sg",
    "san": "sa",
    "sin": "si",
    "slk": "sk",
    "slv": "sl",
    "sme": "se",
    "smo": "sm",
    "sna": "sn",
    "snd": "sd",
    "som": "so",
    "sot": "st",
    "spa": "es",
    "sqi": "sq",
    "srd": "sc",
    "srp": "sr",
    "ssw": "ss",
    "sun": "su",
    "swa": "sw",
    "swe": "sv",
    "tah": "ty",
    "tam": "ta",
    "tat": "tt",
    "tel": "te",
    "tgk": "tg",
    "tgl": "tl",
    "tha": "th",
    "tir": "ti",
    "ton": "to",
    "tsn": "tn",
    "tso": "ts",
    "tuk": "tk",
    "tur": "tr",
    "twi": "tw",
    "uig": "ug",
    "ukr": "uk",
    "urd": "ur",
    "uzb": "uz",
    "ven": "ve",
    "vie": "vi",
    "vol": "vo",
    "wln": "wa",
    "wol": "wo",
    "xho": "xh",
    "yid": "yi",
    "yor": "yo",
    "zha": "za",
    "zho": "zh",
    "zul": "zu",
}

ALPHA2_TO_ALPHA3 = {code2: code3 for code3, code2 in ALPHA3_TO_ALPHA2.items()}

ALIASES = {
    "alb": "sqi",
    "arm": "hye",
    "baq": "eus",
    "bur": "mya",
    "chi": "zho",
    "cze": "ces",
    "dut": "nld",
    "fre": "fra",
    "geo": "kat",
    "ger": "deu",
    "gre": "ell",
    "ice": "isl",
    "mac": "mkd",
    "mao": "mri",
    "may": "msa",
    "mol": "ron",
    "per": "fas",
    "rum": "ron",
    "scc": "srp",
    "scr": "hrv",
    "slo": "slk",
    "tib": "bod",
    "wel": "cym",
}

_VIDEO_METADATA_KEYS = (
    "kind",
    "original_path",
    "title",
    "series",
    "year",
    "season",
    "episode",
    "imdb_id",
    "series_imdb_id",
    "tmdb_id",
    "tvdb_id",
)

_UNAVAILABLE_HOST_CODES = frozenset({"denied", "refused", "unauthorized", "unavailable"})
_MISSING_VIDEO_ERROR_FRAGMENT = "video_path must point to an existing file"


class ProviderError(RuntimeError):
    """Raised when Auto Translate encounters a provider error."""


class ConfigurationError(ProviderError):
    """Raised when Auto Translate lacks required host capability or valid configuration."""


def _require_host_translation(host_module=None):
    host = host_module
    if host is None:
        try:
            import bazarr_host as host  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ConfigurationError(
                "Auto Translate requires Bazarr+ host translation support (host.translation.v1)"
            ) from exc

    granted_fn = getattr(host, "granted", None)
    call_fn = getattr(host, "call", None)
    if not callable(granted_fn) or not callable(call_fn):
        raise ConfigurationError(
            "Auto Translate host bridge does not expose granted() and call()"
        )

    granted = tuple(granted_fn() or ())
    if HOST_TRANSLATION_CAPABILITY not in granted:
        raise ConfigurationError(
            "Auto Translate requires the trusted host.translation.v1 capability"
        )
    return host


def _is_host_call_error(host, exc):
    host_call_error = getattr(host, "HostCallError", None)
    return host_call_error is not None and isinstance(exc, host_call_error)


def _host_call(host, payload):
    try:
        answer = host.call(HOST_TRANSLATION_CAPABILITY, payload)
    except Exception as exc:
        if _is_host_call_error(host, exc):
            code = getattr(exc, "code", None)
            if code in _UNAVAILABLE_HOST_CODES:
                raise ConfigurationError(str(exc)) from exc
            raise ProviderError(str(exc)) from exc
        raise
    if not isinstance(answer, dict):
        raise ProviderError("Auto Translate host returned an invalid response payload")
    return answer


def _as_bool(value, *, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_list(value, *, default=None):
    if value is None:
        return list(default) if default is not None else []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


def _timeout(value, *, default=600):
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, 86400))


def _video_path(video):
    for key in ("original_path", "path", "name"):
        value = (video or {}).get(key)
        if value:
            return str(value)
    return None


def _video_metadata(video, video_path):
    video = video or {}
    meta = {}
    for key in _VIDEO_METADATA_KEYS:
        value = video.get(key)
        if value is not None:
            meta[key] = value
    if "title" not in meta and video.get("episode_title") is not None:
        meta["title"] = video["episode_title"]
    meta.setdefault("original_path", video_path)
    return meta


def _language_payload(language):
    if isinstance(language, dict):
        payload = dict(language)
    elif language is None:
        payload = {}
    else:
        payload = {"alpha3": str(language)}

    raw_alpha3 = str(payload.get("alpha3") or "").strip()
    if "-" in raw_alpha3:
        base_part, subtag = raw_alpha3.split("-", 1)
        alpha3 = base_part.lower()
        subtag = subtag.strip()
        if len(subtag) == 4 and subtag.isalpha() and not payload.get("script"):
            payload["script"] = subtag.title()
        elif subtag and not payload.get("country_alpha2"):
            payload["country_alpha2"] = subtag.upper()
    else:
        alpha3 = raw_alpha3.lower()

    if len(alpha3) == 2 and alpha3 in ALPHA2_TO_ALPHA3:
        payload.setdefault("alpha2", alpha3)
        alpha3 = ALPHA2_TO_ALPHA3[alpha3]
    elif not alpha3 and payload.get("alpha2"):
        alpha2_clean = str(payload["alpha2"]).strip().lower()
        alpha3 = ALPHA2_TO_ALPHA3.get(alpha2_clean, "")

    alpha3 = ALIASES.get(alpha3, alpha3)
    if alpha3:
        payload["alpha3"] = alpha3
    if not payload.get("alpha2") and alpha3 in ALPHA3_TO_ALPHA2:
        payload["alpha2"] = ALPHA3_TO_ALPHA2[alpha3]
    if payload.get("country_alpha2"):
        payload["country_alpha2"] = str(payload["country_alpha2"]).strip().upper()
    script = payload.get("script")
    if isinstance(script, str) and len(script.strip()) == 4 and script.strip().isalpha():
        payload["script"] = script.strip().title()
    payload["hi"] = _as_bool(payload.get("hi"), default=False)
    payload["forced"] = _as_bool(payload.get("forced"), default=False)
    return payload


def _target_language_rpc(lang_payload):
    rpc = {
        "alpha3": lang_payload.get("alpha3"),
        "hi": bool(lang_payload.get("hi", False)),
        "forced": bool(lang_payload.get("forced", False)),
    }
    if lang_payload.get("country_alpha2"):
        rpc["country_alpha2"] = lang_payload["country_alpha2"]
    if lang_payload.get("script"):
        rpc["script"] = lang_payload["script"]
    return rpc


def _lang_str(lang_payload):
    ietf = lang_payload.get("ietf")
    if ietf:
        base = str(ietf)
    else:
        basename = lang_payload.get("basename")
        if basename:
            base = str(basename)
        else:
            alpha3 = str(lang_payload.get("alpha3") or "").lower()
            code = lang_payload.get("alpha2") or ALPHA3_TO_ALPHA2.get(alpha3) or alpha3 or "und"
            parts = [code]
            if lang_payload.get("script"):
                parts.append(str(lang_payload["script"]))
            if lang_payload.get("country_alpha2"):
                parts.append(str(lang_payload["country_alpha2"]))
            base = "-".join(parts)
    return f"{base}:forced" if lang_payload.get("forced") else base


def _candidate_filename(video_path, lang_payload):
    base = os.path.basename(video_path or "autotranslate")
    stem = os.path.splitext(base)[0] or "autotranslate"
    alpha3 = lang_payload.get("alpha3") or "und"
    country = lang_payload.get("country_alpha2")
    code = f"{alpha3}-{country}" if country else alpha3
    parts = [stem, code]
    if lang_payload.get("hi"):
        parts.append("hi")
    parts.append("srt")
    return ".".join(parts)


def _worker_id_for_candidate(candidate, video_path, lang_str):
    kind = candidate.get("kind")
    if kind == "embedded":
        c_video_path = candidate.get("video_path") or video_path
        stream_index = candidate.get("stream_index")
        return f"embedded:{c_video_path}:{stream_index}:{lang_str}"
    source_path = candidate.get("source_path") or candidate.get("video_path") or video_path
    return f"file:{source_path}:{lang_str}"


def _build_candidate(candidate, video_metadata, video_path, lang_payload):
    kind = str(candidate.get("kind") or "external")
    c_video_path = candidate.get("video_path") or video_path
    display_name = str(
        candidate.get("display_name")
        or candidate.get("source_path")
        or os.path.basename(c_video_path)
    )
    src_lang = candidate.get("effective_lang") or "und"
    lang_str = _lang_str(lang_payload)
    worker_id = _worker_id_for_candidate(candidate, video_path, lang_str)
    is_hi = bool(lang_payload.get("hi", False))
    matches = ["hash", "hearing_impaired"] if is_hi else ["hash"]
    target_rpc = _target_language_rpc(lang_payload)

    return {
        "provider": PROVIDER_ID,
        "id": worker_id,
        "language": dict(lang_payload),
        "release_info": f"Auto-translated from {src_lang}: {display_name}",
        "filename": _candidate_filename(c_video_path, lang_payload),
        "page_link": video_path,
        "matches": matches,
        "score": 100,
        "score_without_hash": 80,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": is_hi,
        "ai_translated": True,
        "uploader": UPLOADER_NAME,
        "display": {
            "source": "autotranslate",
            "candidate_kind": kind,
            "source_language": src_lang,
            "source_name": display_name,
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "candidate": {
                "kind": kind,
                "video_path": c_video_path,
                "source_path": candidate.get("source_path"),
                "stream_index": candidate.get("stream_index"),
                "codec": candidate.get("codec"),
                "declared_lang": candidate.get("declared_lang"),
                "detected_lang": candidate.get("detected_lang"),
                "effective_lang": candidate.get("effective_lang"),
                "hi": bool(candidate.get("hi", False)),
                "ext_or_codec": candidate.get("ext_or_codec") or "",
                "display_name": display_name,
            },
            "video": dict(video_metadata),
            "target_language": target_rpc,
        },
    }


def _dedupe_languages(languages):
    seen = set()
    searchable = []
    for raw in languages or []:
        lang_payload = _language_payload(raw)
        alpha3 = lang_payload.get("alpha3")
        if not alpha3 or lang_payload.get("forced"):
            continue
        key = (
            alpha3,
            lang_payload.get("country_alpha2"),
            lang_payload.get("script"),
            bool(lang_payload.get("hi", False)),
        )
        if key in seen:
            continue
        seen.add(key)
        searchable.append(lang_payload)
    return searchable


class AutoTranslateProvider:
    def __init__(self, host_module=None):
        self._host_module = host_module

    def search(self, video, languages, config):
        host = _require_host_translation(self._host_module)
        video = video or {}
        kind = video.get("kind")
        if kind not in (None, "", "movie", "episode"):
            return []

        video_path = _video_path(video)
        if not video_path:
            return []

        searchable = _dedupe_languages(languages)
        if not searchable:
            return []

        availability = _host_call(host, {"op": "availability"})
        if not availability.get("available"):
            return []

        cfg = dict(config or {})
        source_priority = (
            str(cfg.get("source_priority") or "external_first").strip()
            or "external_first"
        )
        preferred_source_languages = _as_list(
            cfg.get("preferred_source_languages"), default=["en"]
        )
        allow_any_source_language = _as_bool(
            cfg.get("allow_any_source_language"), default=True
        )
        verify_source_language = _as_bool(
            cfg.get("verify_source_language"), default=True
        )
        hi_fallback = _as_bool(cfg.get("hi_fallback"), default=True)
        included_codecs = _as_list(cfg.get("included_codecs"), default=[])

        video_metadata = _video_metadata(video, video_path)
        results = []
        for lang_payload in searchable:
            try:
                response = _host_call(
                    host,
                    {
                        "op": "discover_sources",
                        "video_path": video_path,
                        "target_language": _target_language_rpc(lang_payload),
                        "source_priority": source_priority,
                        "preferred_source_languages": preferred_source_languages,
                        "allow_any_source_language": allow_any_source_language,
                        "verify_source_language": verify_source_language,
                        "hi_fallback": hi_fallback,
                        "included_codecs": included_codecs,
                    },
                )
            except ProviderError as exc:
                if (
                    not isinstance(exc, ConfigurationError)
                    and _MISSING_VIDEO_ERROR_FRAGMENT in str(exc)
                ):
                    return []
                raise
            candidates = response.get("candidates")
            if not isinstance(candidates, list):
                continue
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                results.append(
                    _build_candidate(item, video_metadata, video_path, lang_payload)
                )
        return results

    def download(self, provider_payload, language, config):
        host = _require_host_translation(self._host_module)
        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("AutoTranslate payload belongs to a different provider")

        candidate = payload.get("candidate")
        if not isinstance(candidate, dict) or candidate.get("kind") not in (
            "external",
            "embedded",
        ):
            raise ValueError("AutoTranslate download requires a valid candidate descriptor")
        video_path = candidate.get("video_path")
        if not isinstance(video_path, str) or not video_path.strip():
            raise ValueError("AutoTranslate download requires candidate.video_path")
        if candidate["kind"] == "external":
            source_path = candidate.get("source_path")
            if not isinstance(source_path, str) or not source_path.strip():
                raise ValueError("AutoTranslate external download requires candidate.source_path")
        else:
            stream_index = candidate.get("stream_index")
            if type(stream_index) is not int or stream_index < 0:
                raise ValueError(
                    "AutoTranslate embedded download requires a non-negative integer candidate.stream_index"
                )

        video_metadata = payload.get("video")
        if not isinstance(video_metadata, dict):
            video_metadata = {"original_path": video_path}

        has_explicit_lang = (
            isinstance(language, dict)
            and bool(language.get("alpha3") or language.get("alpha2"))
        ) or (isinstance(language, str) and bool(language.strip()))
        lang_source = language if has_explicit_lang else payload.get("target_language")
        lang_payload = _language_payload(lang_source or {})
        if not lang_payload.get("alpha3"):
            raise ValueError("AutoTranslate download requires target language alpha3")

        cfg = dict(config or {})
        result = _host_call(
            host,
            {
                "op": "translate_candidate",
                "candidate": dict(candidate),
                "video": dict(video_metadata),
                "target_language": _target_language_rpc(lang_payload),
                "preferred_source_languages": _as_list(
                    cfg.get("preferred_source_languages"), default=["en"]
                ),
                "allow_any_source_language": _as_bool(
                    cfg.get("allow_any_source_language"), default=True
                ),
                "verify_source_language": _as_bool(
                    cfg.get("verify_source_language"), default=True
                ),
                "timeout": _timeout(cfg.get("timeout"), default=600),
            },
        )
        if result.get("empty") is True or not result.get("srt_b64"):
            return {"empty": True}

        srt_b64 = result["srt_b64"]
        if not isinstance(srt_b64, str):
            raise ProviderError("Auto Translate host returned non-string srt_b64")
        try:
            srt_bytes = base64.b64decode(srt_b64.encode("ascii"), validate=True)
        except Exception as exc:
            raise ProviderError(
                "Auto Translate host returned invalid base64 subtitle data"
            ) from exc
        if not srt_bytes:
            return {"empty": True}

        return {
            "content_b64": base64.b64encode(srt_bytes).decode("ascii"),
            "content_sha256": hashlib.sha256(srt_bytes).hexdigest(),
            "content_type": "application/x-subrip",
            "format": "srt",
            "encoding": "utf-8",
            "empty": False,
        }
