"""Workflow Provider for the Bazarr+ Provider Hub catalog."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os

logger = logging.getLogger(__name__)

PROVIDER_ID = "workflow_provider"
HOST_PLUGINS_CAPABILITY = "host.plugins.v1"
WORKFLOW_CAPABILITY = "workflow.v1"
UPLOADER_NAME = "Bazarr+ Workflow Provider"

DEFAULT_TIMEOUT_SECONDS = 1800
MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 86400
MATCH_TIMEOUT_SECONDS = 15
# Provider Hub allows 16 host calls per worker request (1 list + up to 15 match calls).
MAX_WORKFLOW_PLUGINS = 15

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
    "title",
    "series",
    "year",
    "season",
    "episode",
    "absolute_episode",
    "imdb_id",
    "series_imdb_id",
    "tmdb_id",
    "tvdb_id",
)

_UNAVAILABLE_HOST_CODES = frozenset({"denied", "refused", "unauthorized", "unavailable"})
_SKIPPABLE_MATCH_CODES = _UNAVAILABLE_HOST_CODES | frozenset({"not_found"})
_CONTENT_TYPES = {
    "srt": "application/x-subrip",
    "ass": "text/x-ssa",
    "ssa": "text/x-ssa",
    "vtt": "text/vtt",
}


class ProviderError(RuntimeError):
    """Raised when Workflow Provider encounters a provider error."""


class ConfigurationError(ProviderError):
    """Raised when Workflow Provider lacks required host capability or valid config."""


def _require_host_plugins(host_module=None):
    host = host_module
    if host is None:
        try:
            import bazarr_host as host  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ConfigurationError(
                "Workflow Provider requires Bazarr+ host plugin broker support (host.plugins.v1)"
            ) from exc

    granted_fn = getattr(host, "granted", None)
    call_fn = getattr(host, "call", None)
    if not callable(granted_fn) or not callable(call_fn):
        raise ConfigurationError(
            "Workflow Provider host bridge does not expose granted() and call()"
        )

    granted = tuple(granted_fn() or ())
    if HOST_PLUGINS_CAPABILITY not in granted:
        raise ConfigurationError(
            "Workflow Provider requires the host.plugins.v1 capability"
        )
    return host


def _is_host_call_error(host, exc):
    host_call_error = getattr(host, "HostCallError", None)
    return host_call_error is not None and isinstance(exc, host_call_error)


def _host_call(host, payload):
    # Provider Hub's bazarr_host.call(capability, payload) accepts two arguments;
    # per-call timeouts travel inside payload["timeout"] for op == "call".
    try:
        answer = host.call(HOST_PLUGINS_CAPABILITY, payload)
    except Exception as exc:
        if _is_host_call_error(host, exc):
            code = getattr(exc, "code", None)
            if code in _UNAVAILABLE_HOST_CODES:
                raise ConfigurationError(str(exc)) from exc
            err = ProviderError(str(exc))
            err.code = code
            raise err from exc
        raise
    if not isinstance(answer, dict):
        raise ProviderError("Workflow Provider host returned an invalid response payload")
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


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    else:
        items = [str(item).strip() for item in value if str(item).strip()]
    seen = set()
    deduped = []
    for item in items:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _timeout(value, *, default=DEFAULT_TIMEOUT_SECONDS):
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        parsed = default
    return max(MIN_TIMEOUT_SECONDS, min(parsed, MAX_TIMEOUT_SECONDS))


def _clean_optional_str(value):
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _has_ambiguity(value):
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, dict):
        if "ambiguous" in value:
            return bool(value["ambiguous"])
        return any(bool(item) for item in value.values())
    return bool(value)


def _video_metadata(video):
    video = video or {}
    raw_kind = str(video.get("kind") or "").strip().lower()
    if raw_kind in ("movie", "episode"):
        kind = raw_kind
    elif any(video.get(field) is not None for field in ("series", "season", "episode")):
        kind = "episode"
    else:
        kind = "movie"

    meta = {"kind": kind}
    for key in _VIDEO_METADATA_KEYS:
        value = video.get(key)
        if value is not None:
            meta[key] = value
    if "title" not in meta and video.get("episode_title") is not None:
        meta["title"] = video["episode_title"]
    if isinstance(video.get("audio_languages"), list):
        meta["audio_languages"] = list(video["audio_languages"])
    if isinstance(video.get("subtitle_languages"), list):
        meta["subtitle_languages"] = list(video["subtitle_languages"])
    media_ids = video.get("media_ids")
    if isinstance(media_ids, dict):
        meta["media_ids"] = {
            k: v for k, v in media_ids.items() if k in ("radarrId", "sonarrSeriesId", "sonarrEpisodeId") and v is not None
        }
    return meta


def _video_hash(video, video_meta):
    video = video or {}
    for key in ("original_path", "path", "name"):
        value = video.get(key)
        if value:
            return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]
    encoded = json.dumps(video_meta, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _language_payload(language):
    if isinstance(language, dict):
        payload = dict(language)
        raw_alpha3 = str(payload.get("alpha3") or "").strip()
    elif language is None:
        payload = {}
        raw_alpha3 = ""
    else:
        payload = {}
        parts = [part.strip() for part in str(language).split(":")]
        raw_alpha3 = parts[0] if parts else ""
        flags = {part.lower() for part in parts[1:] if part}
        if "hi" in flags:
            payload["hi"] = True
        if "forced" in flags:
            payload["forced"] = True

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
    if lang_payload.get("alpha2"):
        rpc["alpha2"] = lang_payload["alpha2"]
    if lang_payload.get("country_alpha2"):
        rpc["country_alpha2"] = lang_payload["country_alpha2"]
    if lang_payload.get("script"):
        rpc["script"] = lang_payload["script"]
    return rpc


def _lang_match_key(lang_payload):
    return (
        lang_payload.get("alpha3"),
        lang_payload.get("country_alpha2"),
        lang_payload.get("script"),
        bool(lang_payload.get("hi", False)),
        bool(lang_payload.get("forced", False)),
    )


def _dedupe_languages(languages):
    seen = set()
    searchable = []
    for raw in languages or []:
        lang_payload = _language_payload(raw)
        if not lang_payload.get("alpha3"):
            continue
        key = _lang_match_key(lang_payload)
        if key in seen:
            continue
        seen.add(key)
        searchable.append(lang_payload)
    return searchable


def _lang_tag(lang_payload):
    ietf = lang_payload.get("ietf")
    if ietf:
        base = str(ietf)
    elif lang_payload.get("basename"):
        base = str(lang_payload["basename"])
    else:
        alpha3 = str(lang_payload.get("alpha3") or "").lower()
        code = lang_payload.get("alpha2") or ALPHA3_TO_ALPHA2.get(alpha3) or alpha3 or "und"
        parts = [code]
        if lang_payload.get("script"):
            parts.append(str(lang_payload["script"]))
        if lang_payload.get("country_alpha2"):
            parts.append(str(lang_payload["country_alpha2"]))
        base = "-".join(parts)
    if lang_payload.get("hi"):
        base = f"{base}:hi"
    if lang_payload.get("forced"):
        base = f"{base}:forced"
    return base


def _candidate_filename(video, video_meta, lang_payload, fmt):
    stem = ""
    for key in ("original_path", "path", "name"):
        value = (video or {}).get(key)
        if value:
            stem = os.path.splitext(os.path.basename(str(value)))[0]
            break
    if not stem:
        stem = str(video_meta.get("title") or video_meta.get("series") or PROVIDER_ID).strip() or PROVIDER_ID
    alpha3 = lang_payload.get("alpha3") or "und"
    country = lang_payload.get("country_alpha2")
    code = f"{alpha3}-{country}" if country else alpha3
    parts = [stem, code]
    if lang_payload.get("hi"):
        parts.append("hi")
    if lang_payload.get("forced"):
        parts.append("forced")
    parts.append(fmt or "srt")
    return ".".join(parts)


def _normalize_format(raw_format):
    fmt = str(raw_format or "srt").strip().lstrip(".").lower()
    return fmt if fmt in _CONTENT_TYPES else "srt"


def _is_allowed_workflow(plugin_id, workflow_id, allowset):
    if not allowset:
        return True
    return workflow_id in allowset or f"{plugin_id}:{workflow_id}" in allowset


def _filter_plugins_by_allowlist(plugin_ids, allowlist):
    if not allowlist or any(":" not in item for item in allowlist):
        return plugin_ids
    allowed_plugins = set()
    for item in allowlist:
        plugin_part, workflow_part = item.split(":", 1)
        plugin_name = plugin_part.strip()
        if plugin_name and workflow_part.strip():
            allowed_plugins.add(plugin_name)
    return [plugin_id for plugin_id in plugin_ids if plugin_id in allowed_plugins]


def _plugin_allowlist(plugin_id, allowlist):
    if not allowlist:
        return []
    prefix = f"{plugin_id}:"
    scoped = []
    for item in allowlist:
        if item.startswith(prefix):
            bare = item[len(prefix) :].strip()
            if bare and bare not in scoped:
                scoped.append(bare)
        elif ":" not in item and item not in scoped:
            scoped.append(item)
    # Keep a non-empty allowlist non-empty so target plugins do not treat it as allow-all.
    return scoped if scoped else list(allowlist)


def _match_requested_language(raw_lang, item, searchable):
    normalized = _language_payload(raw_lang)
    raw_dict = raw_lang if isinstance(raw_lang, dict) else {}
    raw_str = str(raw_lang).lower() if isinstance(raw_lang, str) else ""
    if "hi" in item and "hi" not in raw_dict and ":hi" not in raw_str:
        normalized["hi"] = _as_bool(item.get("hi"), default=normalized["hi"])
    if "forced" in item and "forced" not in raw_dict and ":forced" not in raw_str:
        normalized["forced"] = _as_bool(item.get("forced"), default=normalized["forced"])

    if not normalized.get("alpha3"):
        return []

    target_key = _lang_match_key(normalized)
    exact = [entry for entry in searchable if _lang_match_key(entry) == target_key]
    if exact:
        return exact
    if not normalized.get("country_alpha2") and not normalized.get("script"):
        return [
            entry
            for entry in searchable
            if entry.get("alpha3") == normalized["alpha3"]
            and bool(entry.get("hi", False)) == bool(normalized["hi"])
            and bool(entry.get("forced", False)) == bool(normalized["forced"])
        ]
    return []


def _resolve_candidate_languages(item, searchable):
    if "language" in item and item["language"] is not None:
        return _match_requested_language(item["language"], item, searchable)
    if "target_language" in item and item["target_language"] is not None:
        return _match_requested_language(item["target_language"], item, searchable)
    if isinstance(item.get("languages"), list):
        resolved = []
        seen = set()
        for raw_lang in item["languages"]:
            for entry in _match_requested_language(raw_lang, item, searchable):
                key = _lang_match_key(entry)
                if key not in seen:
                    seen.add(key)
                    resolved.append(entry)
        return resolved
    if len(searchable) == 1:
        return [searchable[0]]
    return []


def _build_candidate(plugin_id, workflow_id, item, video, video_meta, video_digest, lang_payload):
    workflow_name = (
        _clean_optional_str(item.get("workflow_name"))
        or _clean_optional_str(item.get("name"))
        or _clean_optional_str(item.get("label"))
        or workflow_id
    )
    release_info = _clean_optional_str(item.get("release_info"))
    if not release_info:
        summary = _clean_optional_str(item.get("summary")) or _clean_optional_str(item.get("steps_summary"))
        release_info = f"Workflow: {summary}" if summary else f"Workflow: {workflow_name}"

    is_hi = bool(lang_payload.get("hi", False))
    is_forced = bool(lang_payload.get("forced", False))
    is_ai_translated = _as_bool(item.get("ai_translated"), default=False) or _as_bool(
        item.get("has_translator"), default=False
    )
    fmt = _normalize_format(item.get("format"))
    matches = ["hash", "hearing_impaired"] if is_hi else ["hash"]
    lang_tag = _lang_tag(lang_payload)

    return {
        "provider": PROVIDER_ID,
        "id": f"{plugin_id}:{workflow_id}:{video_digest}:{lang_tag}",
        "language": dict(lang_payload),
        "release_info": release_info,
        "filename": _candidate_filename(video, video_meta, lang_payload, fmt),
        "matches": matches,
        "score": 100,
        "score_without_hash": 80,
        "score_out_of": 100,
        "hash_verifiable": False,
        "hearing_impaired_verifiable": True,
        "hearing_impaired": is_hi,
        "ai_translated": is_ai_translated,
        "uploader": UPLOADER_NAME,
        "display": {
            "source": PROVIDER_ID,
            "workflow_plugin_id": plugin_id,
            "workflow_id": workflow_id,
            "workflow_name": workflow_name,
        },
        "provider_payload": {
            "provider": PROVIDER_ID,
            "schema": 1,
            "workflow_plugin_id": plugin_id,
            "workflow_id": workflow_id,
            "target_language": _target_language_rpc(lang_payload),
            "hi": is_hi,
            "forced": is_forced,
        },
    }


def _extract_plugin_ids(list_response):
    raw_plugins = list_response.get("plugins")
    if not isinstance(raw_plugins, list):
        return []
    plugin_ids = []
    seen = set()
    for entry in raw_plugins:
        if not isinstance(entry, dict):
            continue
        plugin_id = _clean_optional_str(entry.get("id"))
        if not plugin_id or plugin_id == PROVIDER_ID or plugin_id in seen:
            continue
        seen.add(plugin_id)
        plugin_ids.append(plugin_id)
    return plugin_ids


def _pinned_workflow_from_context(container):
    if not isinstance(container, dict):
        return None
    search_ctx = container.get("search_context")
    if not isinstance(search_ctx, dict):
        return None
    profile_options = search_ctx.get("profile_options")
    if not isinstance(profile_options, dict):
        return None
    return _clean_optional_str(profile_options.get("fallback_workflow"))


def _resolve_pinned_candidates(collected, observed_pins):
    if not observed_pins:
        return collected
    if len(observed_pins) > 1:
        logger.warning(
            "Workflow Provider: conflicting pinned fallback_workflow values (%s); failing closed",
            ", ".join(sorted(observed_pins)),
        )
        return None
    pin = next(iter(observed_pins))
    if ":" in pin:
        pin_plugin, pin_workflow = pin.split(":", 1)
        return [
            entry
            for entry in collected
            if entry[0] == pin_plugin and entry[1] == pin_workflow
        ]
    matching_plugins = {
        entry[0] for entry in collected if entry[1] == pin
    }
    if len(matching_plugins) > 1:
        logger.warning(
            "Workflow Provider: ambiguous bare pinned workflow %r matched multiple plugins (%s); failing closed",
            pin,
            ", ".join(sorted(matching_plugins)),
        )
        return None
    return [entry for entry in collected if entry[1] == pin]


class WorkflowProvider:
    def __init__(self, host_module=None):
        self._host_module = host_module

    def search(self, video, languages, config):
        try:
            host = _require_host_plugins(self._host_module)
        except ConfigurationError as exc:
            logger.warning("Workflow Provider search unavailable: %s", exc)
            return []

        video = video or {}
        kind = video.get("kind")
        if kind not in (None, "", "movie", "episode"):
            return []

        searchable = _dedupe_languages(languages)
        if not searchable:
            return []

        try:
            list_response = _host_call(
                host,
                {"op": "list", "provides": WORKFLOW_CAPABILITY},
            )
        except ConfigurationError as exc:
            logger.warning("Workflow Provider cannot list workflow plugins: %s", exc)
            return []

        plugin_ids = _extract_plugin_ids(list_response)
        if not plugin_ids:
            return []

        cfg = dict(config or {})
        allowlist = _as_list(cfg.get("workflow_ids"))
        allowset = set(allowlist)
        allow_upgrades = _as_bool(cfg.get("allow_upgrades"), default=False)

        plugin_ids = _filter_plugins_by_allowlist(plugin_ids, allowlist)
        if not plugin_ids:
            return []
        if len(plugin_ids) > MAX_WORKFLOW_PLUGINS:
            logger.warning(
                "Workflow Provider found %d workflow plugins; querying the first %d to stay within the host call limit",
                len(plugin_ids),
                MAX_WORKFLOW_PLUGINS,
            )
            plugin_ids = plugin_ids[:MAX_WORKFLOW_PLUGINS]

        video_meta = _video_metadata(video)
        video_digest = _video_hash(video, video_meta)
        lang_list = [_target_language_rpc(lp) for lp in searchable]

        collected = []
        observed_pins = set()
        for plugin_id in plugin_ids:
            provider_config = {
                "workflow_ids": _plugin_allowlist(plugin_id, allowlist),
                "allow_upgrades": allow_upgrades,
            }
            match_request = {
                "video": dict(video_meta),
                "languages": list(lang_list),
                # host.plugins.v1 replaces request["config"] with the target plugin's
                # effective config; provider_config keeps these caller filters intact.
                "config": dict(provider_config),
                "provider_config": dict(provider_config),
            }
            try:
                response = _host_call(
                    host,
                    {
                        "op": "call",
                        "plugin_id": plugin_id,
                        "target_op": "match",
                        "request": match_request,
                        "timeout": MATCH_TIMEOUT_SECONDS,
                    },
                )
            except ConfigurationError as exc:
                logger.warning(
                    "Workflow Provider skipping workflow plugin %r during match: %s",
                    plugin_id,
                    exc,
                )
                continue
            except ProviderError as exc:
                if getattr(exc, "code", None) in _SKIPPABLE_MATCH_CODES:
                    logger.warning(
                        "Workflow Provider skipping workflow plugin %r during match: %s",
                        plugin_id,
                        exc,
                    )
                    continue
                raise

            if response.get("ambiguous") is True or _has_ambiguity(response.get("ambiguity")):
                logger.warning(
                    "Workflow Provider plugin %r reported ambiguous match; failing closed",
                    plugin_id,
                )
                return []

            search_ctx = response.get("search_context")
            if not isinstance(search_ctx, dict):
                search_ctx = {}
            resp_pin = _pinned_workflow_from_context(response)
            if resp_pin:
                observed_pins.add(resp_pin)
            resp_is_upgrade = (
                response.get("is_upgrade") is True or search_ctx.get("is_upgrade") is True
            )

            raw_candidates = response.get("candidates")
            if not isinstance(raw_candidates, list):
                continue
            for item in raw_candidates:
                if not isinstance(item, dict):
                    continue
                if item.get("ambiguous") is True or _has_ambiguity(item.get("ambiguity")):
                    logger.warning(
                        "Workflow Provider plugin %r returned ambiguous candidate; failing closed",
                        plugin_id,
                    )
                    return []
                workflow_id = _clean_optional_str(item.get("workflow_id") or item.get("id"))
                if not workflow_id:
                    continue
                prefix = f"{plugin_id}:"
                if workflow_id.startswith(prefix):
                    workflow_id = workflow_id[len(prefix) :].strip()
                if not workflow_id:
                    continue
                item_ctx = item.get("search_context")
                if not isinstance(item_ctx, dict):
                    item_ctx = {}
                item_pin = _pinned_workflow_from_context(item) or resp_pin
                if item_pin:
                    observed_pins.add(item_pin)
                item_is_upgrade = (
                    resp_is_upgrade
                    or item.get("is_upgrade") is True
                    or item_ctx.get("is_upgrade") is True
                )
                collected.append((plugin_id, workflow_id, item, item_is_upgrade))

        resolved = _resolve_pinned_candidates(collected, observed_pins)
        if resolved is None:
            return []

        results = []
        seen_candidates = set()
        for plugin_id, workflow_id, item, item_is_upgrade in resolved:
            if not _is_allowed_workflow(plugin_id, workflow_id, allowset):
                continue
            if item_is_upgrade and (not allow_upgrades or item.get("allow_upgrades") is False):
                continue
            for lang_payload in _resolve_candidate_languages(item, searchable):
                dedupe_key = (plugin_id, workflow_id, _lang_match_key(lang_payload))
                if dedupe_key in seen_candidates:
                    continue
                seen_candidates.add(dedupe_key)
                candidate = _build_candidate(
                    plugin_id,
                    workflow_id,
                    item,
                    video,
                    video_meta,
                    video_digest,
                    lang_payload,
                )
                if item_is_upgrade:
                    candidate["provider_payload"]["is_upgrade"] = True
                results.append(candidate)
        return results

    def download(self, provider_payload, language, config):
        host = _require_host_plugins(self._host_module)
        payload = dict(provider_payload or {})
        if payload.get("provider") not in (None, PROVIDER_ID):
            raise ValueError("WorkflowProvider payload belongs to a different provider")

        plugin_id = _clean_optional_str(payload.get("workflow_plugin_id"))
        if not plugin_id:
            raise ValueError("WorkflowProvider download requires workflow_plugin_id")
        workflow_id = _clean_optional_str(payload.get("workflow_id"))
        if not workflow_id:
            raise ValueError("WorkflowProvider download requires workflow_id")

        cfg = dict(config or {})
        allowlist = _as_list(cfg.get("workflow_ids"))
        allowset = set(allowlist)
        allow_upgrades = _as_bool(cfg.get("allow_upgrades"), default=False)
        if not _is_allowed_workflow(plugin_id, workflow_id, allowset):
            raise ConfigurationError(
                f"Workflow '{plugin_id}:{workflow_id}' is not permitted by workflow_ids"
            )
        if _as_bool(payload.get("is_upgrade"), default=False) and not allow_upgrades:
            logger.debug(
                "Workflow Provider skipping upgrade download for %s:%s because allow_upgrades is disabled",
                plugin_id,
                workflow_id,
            )
            return {"empty": True}

        has_explicit_lang = (
            isinstance(language, dict)
            and bool(language.get("alpha3") or language.get("alpha2"))
        ) or (isinstance(language, str) and bool(language.strip()))
        lang_source = language if has_explicit_lang else payload.get("target_language")
        lang_payload = _language_payload(lang_source or {})
        alpha3 = lang_payload.get("alpha3")
        if not alpha3:
            raise ValueError("WorkflowProvider download requires target language alpha3")

        raw_lang_dict = language if isinstance(language, dict) else {}
        raw_lang_str = language.lower() if isinstance(language, str) else ""
        if "hi" in raw_lang_dict or ":hi" in raw_lang_str:
            is_hi = bool(lang_payload.get("hi", False))
        else:
            is_hi = _as_bool(payload.get("hi"), default=bool(lang_payload.get("hi", False)))
        if "forced" in raw_lang_dict or ":forced" in raw_lang_str:
            is_forced = bool(lang_payload.get("forced", False))
        else:
            is_forced = _as_bool(
                payload.get("forced"), default=bool(lang_payload.get("forced", False))
            )

        run_request = {
            "action_id": workflow_id,
            "mode": "provider",
            "write": False,
            "target_language": alpha3,
            "hi": is_hi,
            "forced": is_forced,
            "provider_config": {
                "workflow_ids": _plugin_allowlist(plugin_id, allowlist),
                "allow_upgrades": allow_upgrades,
            },
        }
        if lang_payload.get("country_alpha2"):
            run_request["country_alpha2"] = lang_payload["country_alpha2"]
        if lang_payload.get("script"):
            run_request["script"] = lang_payload["script"]

        timeout_seconds = _timeout(cfg.get("timeout"), default=DEFAULT_TIMEOUT_SECONDS)
        try:
            result = _host_call(
                host,
                {
                    "op": "call",
                    "plugin_id": plugin_id,
                    "target_op": "run",
                    "request": run_request,
                    "timeout": timeout_seconds,
                },
            )
        except ProviderError as exc:
            if getattr(exc, "code", None) == "not_found":
                logger.info(
                    "Workflow %s:%s produced no subtitle: %s",
                    plugin_id,
                    workflow_id,
                    exc,
                )
                return {"empty": True}
            raise
        if result.get("empty") is True:
            return {"empty": True}

        if result.get("srt_b64") not in (None, ""):
            field_name = "srt_b64"
            raw_b64 = result["srt_b64"]
        elif result.get("content_b64") not in (None, ""):
            field_name = "content_b64"
            raw_b64 = result["content_b64"]
        else:
            return {"empty": True}

        if not isinstance(raw_b64, str):
            raise ProviderError(
                f"Workflow Provider host returned non-string {field_name}"
            )
        if not raw_b64:
            return {"empty": True}
        try:
            content_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError, TypeError) as exc:
            raise ProviderError(
                f"Workflow Provider host returned invalid base64 subtitle data in {field_name}"
            ) from exc
        if not content_bytes:
            return {"empty": True}

        fmt = _normalize_format(result.get("format"))
        encoding = _clean_optional_str(result.get("encoding")) or "utf-8"
        return {
            "content_b64": base64.b64encode(content_bytes).decode("ascii"),
            "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
            "content_type": _CONTENT_TYPES[fmt],
            "format": fmt,
            "encoding": encoding,
            "empty": False,
        }
