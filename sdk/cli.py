import argparse
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import host_revocation, released_hosts

SCHEMA_VERSION = 1
CATALOG_NAME = "Bazarr Provider Catalog"
API_VERSION = "bazarr.provider-hub.v1"
EXPECTED_SMOKE_PROVIDER_ID = "smokehub"
DEFAULT_SMOKE_CONFIG = {
    "profile_name": "smoke-profile",
    "api_token": "smoke-secret-token",
}
DEFAULT_SMOKE_VIDEOS = (
    {"kind": "movie", "title": "Smoke Movie"},
    {"kind": "episode", "series": "Smoke Show", "season": 1, "episode": 2},
)
DEFAULT_SMOKE_LANGUAGES = ({"alpha3": "eng", "hi": False, "forced": False},)
EXPECTED_SMOKE_SUBTITLE = """1
00:00:01,000 --> 00:00:02,500
SmokeHub deterministic subtitle.
"""
_HEX_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_HEX_COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
# The host's dependency rules (provider_hub/manifest.py): a bare distribution name, so no extras such
# as requests[socks], no markers and no URLs, and an exact version.
_DEPENDENCY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_DEPENDENCY_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.!+~-]*")
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CONFIG_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# A row of the README provider table: the folder it links to, the version, then the hand-written notes.
_README_ROW_RE = re.compile(r"(\| \[`[^`]+`\]\(providers/(?P<folder>[^/)]+)/\) \| )[^|]*?( \| .*)")
README_TABLE_HEADER = ("| Provider | Version | Notes |", "| --- | --- | --- |")
_ENTRY_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ALLOWED_MEDIA = {"movie", "episode"}
SUPPORTED_CONFIG_TYPES = {"string", "boolean", "number", "integer"}
DISALLOWED_SCHEMA_KEYS = {"$ref", "oneOf", "anyOf", "allOf", "not", "items"}
SUPPORTED_PYTHON_REQUIRES = ">=3.13,<3.16"
SUPPORTED_PYTHON_VERSIONS = ("3.13", "3.14", "3.15")
SUPPORTED_PYTHON_ABI_TAGS = ("cp313", "cp314", "cp315", "abi3")
SUPPORTED_WHEEL_PLATFORM_TAGS = ("manylinux2014_x86_64", "manylinux2014_aarch64")
WHEEL_COVERAGE_POLICY = (
    "Use a py3-none-any wheel when available. ABI-specific wheels must include "
    "hashes for cp313, cp314, cp315, or a compatible stable-ABI wheel such as "
    "cp311-abi3, on every Bazarr+ platform you support."
)
# Packages that ship ABI/platform-specific wheels and therefore must carry hashes
# for more than one wheel (cp313/cp314/cp315 across manylinux x86_64 and aarch64,
# or a compatible abi3 wheel). A single hash means a pip --require-hashes install
# fails on any worker that resolves a different wheel than the one pinned. Use
# scripts/expand_wheel_hashes.py to regenerate the full set from PyPI.
KNOWN_MULTIWHEEL_PACKAGES = frozenset({
    "aiohttp", "brotli", "Brotli", "cffi", "charset-normalizer", "charset_normalizer",
    "cryptography", "frozenlist", "multidict", "propcache", "psutil",
    "pycryptodome", "pycryptodomex", "yarl",
})
# Archive libraries must not be bundled: the Bazarr+ host extracts zip/rar/7z members
# itself (see docs/provider-bulk-creation-guide.md "Archive extraction"), so a worker
# never carries py7zz (which has no aarch64 wheel) or another archive backend.
BUNDLED_ARCHIVE_PACKAGES = frozenset({"py7zz", "py7zr", "rarfile"})
# Fields only a schema-2 host understands. Hosts up to 2.7 ignore unknown fields,
# so a providers entry that carries one would install without the behavior it
# asks for. A schema 2 entry cannot ship in this catalog yet.
SCHEMA_2_ONLY_FIELDS = frozenset({
    "id", "kind", "kind_api", "min_host_version", "platforms", "runtime", "settings",
    "settings_version", "requires", "provides", "extends", "permissions", "endpoints", "login",
})


# Schema 2 plugins live under plugins/<id>/plugin.json. Released hosts never read that
# directory: only the signed feed of a 2.8 or later host carries these entries.
PLUGIN_SCHEMA_VERSION = 2
PLUGIN_MANIFEST_FILE = "plugin.json"
# The host writes provider.json into every bundle it stages, so a bundle cannot carry one.
RESERVED_BUNDLE_FILE = "provider.json"
SIGNED_FEED_SCHEMA_VERSION = 2
SIGNED_FEED_CHANNELS = ("main", "beta")
# The revocation list of a branch: a JSON array of entries, read at the repo root. The signed feed
# carries it as the top-level "revocations" field, in the form the host's parser accepts.
REVOCATIONS_FILE = "revocations.json"
REVOCATIONS_MAX_ENTRIES = 2000
REVOCATION_MAX_VERSION = 64
REVOCATION_MAX_REASON = 300
REVOCATION_FIELDS = frozenset({"id", "version", "reason", "revoked_at"})
_REVOCATION_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_PLUGIN_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_PLUGIN_KIND_API_RE = re.compile(r"^bazarr\.(?P<kind>[a-z][a-z0-9_]*)\.v[1-9][0-9]*$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*$")
_SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ENDPOINT_RE = re.compile(
    r"^(?P<scheme>https|http)://"
    r"(?P<host>(?=.{1,253}:)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r":(?P<port>[1-9][0-9]{0,4})$"
)
_SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_BUNDLE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.!+~-]*$")
_PYTHON_TAG_RE = re.compile(r"^(?:cp3[0-9]{1,2}|py3)$")
PLUGIN_PLATFORMS = frozenset({
    "any", "linux-x86_64", "linux-aarch64", "linux-armv7l", "linux-i686",
    "linux-musl-x86_64", "linux-musl-aarch64", "windows-x86_64", "macos-x86_64", "macos-arm64",
})
PLUGIN_RUNTIMES = frozenset({
    ("python", "worker"), ("archive", "worker"), ("archive", "daemon"), ("oci", "daemon"), ("none", "external"),
})
PLUGIN_PERMISSIONS = frozenset({"network", "media_read", "data_dir", "binaries", "docker", "interactive_login"})
PLUGIN_LOGIN_KEYS = frozenset({"argv", "flow", "paths"})
PLUGIN_LOGIN_FLOWS = frozenset({"device_code", "paste_code"})
PLUGIN_SETTING_TYPES = frozenset({
    "text", "secret", "number", "integer", "toggle", "choice", "list", "key_list", "orderable_list", "options",
})
PLUGIN_SECRET_FLAG_TYPES = frozenset({"text", "secret", "key_list"})
PLUGIN_BACKEND_HOST_FIELDS = frozenset({"model", "price_input_per_million", "price_output_per_million"})


class CatalogError(Exception):
    pass


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CatalogError(f"missing file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError(f"invalid JSON in {path}: {exc}") from exc


def dump_json(data):
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bundle_sha256(manifest, provider_dir):
    digest = hashlib.sha256()
    for relative_path in sorted(manifest["files"]):
        data = (provider_dir / relative_path).read_bytes()
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def safe_rel_path(path, allow_python=True):
    if not isinstance(path, str) or not path:
        raise CatalogError("paths must be non-empty strings")
    if path.startswith("/") or "\\" in path:
        raise CatalogError(f"unsafe path: {path}")
    parsed = PurePosixPath(path)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise CatalogError(f"unsafe path: {path}")
    if allow_python and parsed.suffix != ".py":
        raise CatalogError(f"only .py files are allowed: {path}")
    return parsed.as_posix()


def discover_provider_dirs(root):
    providers_root = root / "providers"
    if not providers_root.is_dir():
        raise CatalogError(f"missing providers directory: {providers_root}")
    return sorted(path for path in providers_root.iterdir() if (path / "provider.json").is_file())


def validate_dependency_lock(manifest_path, dependencies):
    if not isinstance(dependencies, dict):
        raise CatalogError(f"{manifest_path} dependencies must be an object")
    requirements = dependencies.get("requirements", [])
    if not isinstance(requirements, list):
        raise CatalogError(f"{manifest_path} dependencies.requirements must be a list")
    for requirement in requirements:
        if not isinstance(requirement, dict):
            raise CatalogError(f"{manifest_path} dependency must be an object")
        name = requirement.get("name")
        version = requirement.get("version")
        hashes = requirement.get("hashes")
        if not isinstance(name, str) or not _DEPENDENCY_NAME_RE.fullmatch(name):
            raise CatalogError(f"{manifest_path} dependency has unsafe name: {name!r}")
        if not isinstance(version, str) or not _DEPENDENCY_VERSION_RE.fullmatch(version):
            raise CatalogError(f"{manifest_path} dependency {name} must be pinned to an exact version")
        if not isinstance(hashes, list) or not hashes:
            raise CatalogError(f"{manifest_path} dependency {name} needs hashes")
        for digest in hashes:
            if not isinstance(digest, str) or not digest.startswith("sha256:") or not _HEX_SHA256_RE.match(digest[7:]):
                raise CatalogError(f"{manifest_path} dependency {name} has invalid hash")
        if re.sub(r"[-_.]+", "-", name).lower() in BUNDLED_ARCHIVE_PACKAGES:
            # Compare PEP 503 normalized names so a different casing/separator (Py7zz,
            # RarFile, py_7zz) cannot smuggle a banned archive library past the gate.
            raise CatalogError(
                f"{manifest_path} must not bundle archive library {name}; the Bazarr+ host "
                f"extracts zip/rar/7z members (return an archive_b64 download payload)"
            )
        if name in KNOWN_MULTIWHEEL_PACKAGES and len(hashes) < 2:
            raise CatalogError(
                f"{manifest_path} dependency {name} ships ABI-specific wheels but pins only "
                f"{len(hashes)} hash; include the cp313/cp314/cp315 manylinux x86_64+aarch64 "
                f"(or abi3) wheel hashes (run scripts/expand_wheel_hashes.py)"
            )


def validate_config_schema(manifest_path, config_schema, secret_fields):
    if config_schema.get("type") != "object":
        raise CatalogError(f"{manifest_path} config_schema.type must be object")
    if any(key in config_schema for key in DISALLOWED_SCHEMA_KEYS):
        raise CatalogError(f"{manifest_path} config_schema contains unsupported composition keys")

    properties = config_schema.get("properties", {})
    if not isinstance(properties, dict):
        raise CatalogError(f"{manifest_path} config_schema.properties must be an object")

    required = config_schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise CatalogError(f"{manifest_path} config_schema.required must be a string list")

    for key, field in properties.items():
        if not isinstance(key, str) or not _CONFIG_KEY_RE.match(key):
            raise CatalogError(f"{manifest_path} config key is invalid: {key}")
        if not isinstance(field, dict):
            raise CatalogError(f"{manifest_path} config field {key} must be an object")
        if any(item in field for item in DISALLOWED_SCHEMA_KEYS | {"properties"}):
            raise CatalogError(f"{manifest_path} config field {key} contains unsupported nested schema")
        field_type = field.get("type")
        if field_type not in SUPPORTED_CONFIG_TYPES:
            raise CatalogError(f"{manifest_path} config field {key} has unsupported type")
        enum = field.get("enum")
        if enum is not None:
            if not isinstance(enum, list) or not enum:
                raise CatalogError(f"{manifest_path} config field {key} enum must be a non-empty list")
            if any(not isinstance(item, (str, int, float, bool)) for item in enum):
                raise CatalogError(f"{manifest_path} config field {key} enum must use scalar values")

    for key in required:
        if key not in properties:
            raise CatalogError(f"{manifest_path} required config field is not declared: {key}")

    for key in secret_fields:
        field = properties.get(key)
        if field is None:
            raise CatalogError(f"{manifest_path} secret field is not declared in config_schema: {key}")
        if field.get("type") != "string":
            raise CatalogError(f"{manifest_path} secret field must be a string: {key}")


def validate_manifest(root, provider_dir, seen_ids):
    manifest_path = provider_dir / "provider.json"
    manifest = read_json(manifest_path)

    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise CatalogError(f"{manifest_path} schema_version must be {SCHEMA_VERSION}")
    newer_fields = sorted(SCHEMA_2_ONLY_FIELDS & set(manifest))
    if newer_fields:
        raise CatalogError(
            f"{manifest_path} uses {newer_fields}, which released hosts ignore; a schema 2 entry cannot ship in this catalog yet"
        )
    provider_id = manifest.get("provider_id")
    if not isinstance(provider_id, str) or not _PROVIDER_ID_RE.match(provider_id):
        raise CatalogError(f"{manifest_path} provider_id is invalid")
    if provider_id in seen_ids:
        raise CatalogError(f"duplicate provider id: {provider_id}")
    seen_ids.add(provider_id)

    for field in ("name", "version", "entry_module", "entry_class"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise CatalogError(f"{manifest_path} {field} must be a non-empty string")
    if not _ENTRY_MODULE_RE.match(manifest["entry_module"]):
        raise CatalogError(f"{manifest_path} entry_module must be a simple Python module name")
    if manifest.get("api_version") != API_VERSION:
        raise CatalogError(f"{manifest_path} api_version must be {API_VERSION}")
    if not isinstance(manifest.get("config_schema"), dict):
        raise CatalogError(f"{manifest_path} config_schema must be an object")
    if not isinstance(manifest.get("secret_fields"), list) or any(not isinstance(item, str) for item in manifest["secret_fields"]):
        raise CatalogError(f"{manifest_path} secret_fields must be a string list")
    validate_config_schema(manifest_path, manifest["config_schema"], manifest["secret_fields"])
    if not isinstance(manifest.get("supported_media"), list) or not manifest["supported_media"] or any(item not in ALLOWED_MEDIA for item in manifest["supported_media"]):
        raise CatalogError(f"{manifest_path} supported_media is invalid")
    if not isinstance(manifest.get("languages"), list) or not manifest["languages"] or any(not isinstance(item, str) or not item for item in manifest["languages"]):
        raise CatalogError(f"{manifest_path} languages must be a non-empty string list")

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise CatalogError(f"{manifest_path} files must be a non-empty object")
    declared_files = set()
    for relative_path, expected in files.items():
        safe_path = safe_rel_path(relative_path)
        declared_files.add(safe_path)
        file_path = provider_dir / safe_path
        if file_path.is_symlink():
            raise CatalogError(f"symlink not allowed: {file_path}")
        if not file_path.is_file():
            raise CatalogError(f"missing declared file: {file_path}")
        if expected != file_sha256(file_path):
            raise CatalogError(f"sha mismatch for {safe_path}")
    for path in provider_dir.rglob("*"):
        if "__pycache__" in path.parts:
            continue
        if path.name == "provider.json":
            continue
        if path.is_symlink():
            raise CatalogError(f"symlink not allowed: {path}")
        if path.is_file() and path.suffix == ".py":
            rel = path.relative_to(provider_dir).as_posix()
            if rel not in declared_files:
                raise CatalogError(f"undeclared python file: {rel}")
        if path.is_file() and path.suffix not in {".py", ".json"}:
            raise CatalogError(f"unexpected file: {path}")
    entry_file = safe_rel_path(f"{manifest['entry_module']}.py")
    if entry_file not in declared_files:
        raise CatalogError(f"{manifest_path} entry_module must resolve to a declared file: {entry_file}")

    if manifest.get("bundle_sha256") != bundle_sha256(manifest, provider_dir):
        raise CatalogError(f"{manifest_path} bundle_sha256 is stale")

    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("type") != "github":
        raise CatalogError(f"{manifest_path} source.type must be github")
    if source.get("repo") != "LavX/bazarr-provider-catalog":
        raise CatalogError(f"{manifest_path} source.repo must be LavX/bazarr-provider-catalog")
    if source.get("ref") != "main":
        raise CatalogError(f"{manifest_path} source.ref must be main")
    if not isinstance(source.get("commit"), str) or not _HEX_COMMIT_RE.match(source["commit"]):
        raise CatalogError(f"{manifest_path} source.commit must be a 40 char SHA placeholder or commit")
    expected_path = provider_dir.relative_to(root).as_posix()
    if safe_rel_path(source.get("path"), allow_python=False) != expected_path:
        raise CatalogError(f"{manifest_path} source.path must be {expected_path}")

    validate_dependency_lock(manifest_path, manifest.get("dependencies"))
    return manifest


def refresh_manifest_hashes(provider_dir):
    manifest = read_json(provider_dir / "provider.json")
    files = {}
    for path in sorted(provider_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(provider_dir).as_posix()
        files[rel] = file_sha256(path)
    manifest["files"] = files
    manifest["bundle_sha256"] = bundle_sha256(manifest, provider_dir)
    return manifest


def build_catalog(root, write_manifests=False):
    root = Path(root).resolve()
    seen_ids = set()
    manifests = []
    for provider_dir in discover_provider_dirs(root):
        manifest = refresh_manifest_hashes(provider_dir)
        if write_manifests:
            (provider_dir / "provider.json").write_text(dump_json(manifest), encoding="utf-8")
        manifests.append(validate_manifest(root, provider_dir, seen_ids))
    manifests.sort(key=lambda item: item["provider_id"])
    return {
        "schema_version": SCHEMA_VERSION,
        "name": CATALOG_NAME,
        "providers": [{"manifest": manifest} for manifest in manifests],
    }


def sync_readme_table(text, catalog):
    """Return the README text with its provider table matching the catalog.

    Versions come from the manifests and rows are sorted by provider folder. The notes of an existing row
    are kept; a new provider starts with its manifest description, and a removed one loses its row.
    """
    lines = text.split("\n")
    start = next((i for i in range(len(lines)) if tuple(lines[i:i + 2]) == README_TABLE_HEADER), None)
    if start is None:
        raise CatalogError("README.md has no provider table (| Provider | Version | Notes |)")
    start += len(README_TABLE_HEADER)
    end = start
    rows = {}
    while end < len(lines) and lines[end].startswith("|"):
        match = _README_ROW_RE.fullmatch(lines[end])
        if match is None:
            raise CatalogError(f"README.md line {end + 1} is not a provider table row: {lines[end][:80]}")
        if match["folder"] in rows:
            raise CatalogError(f"README.md lists providers/{match['folder']}/ twice")
        rows[match["folder"]] = match
        end += 1
    table = {}
    for item in catalog["providers"]:
        manifest = item["manifest"]
        folder = PurePosixPath(manifest["source"]["path"]).name
        row = rows.get(folder)
        if row is not None:
            table[folder] = f"{row[1]}{manifest['version']}{row[3]}"
        else:
            notes = " ".join(manifest["description"].split()).replace("|", "\\|")
            table[folder] = f"| [`{manifest['provider_id']}`](providers/{folder}/) | {manifest['version']} | {notes} |"
    return "\n".join(lines[:start] + [table[folder] for folder in sorted(table)] + lines[end:])


def validate_catalog(root):
    root = Path(root).resolve()
    catalog_path = root / "catalog.json"
    catalog = read_json(catalog_path)
    expected = build_catalog(root)
    if catalog != expected:
        raise CatalogError("catalog.json is stale or invalid, run: python -m sdk build-catalog")
    errors = released_hosts.released_host_errors([item["manifest"] for item in catalog["providers"]])
    if errors:
        raise CatalogError("released hosts cannot load these providers entries:\n  " + "\n  ".join(errors))
    # plugins/ is read by 2.8 hosts only, so the released-host check above never sees it.
    build_plugins(root, taken_ids=provider_ids(catalog))
    # The revocation list rides in the signed feed only, but a bad entry would make every host refuse it.
    load_revocations(root)
    check_revocations_not_lost(root)
    return catalog


def _plugin_text(where, value, field):
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{where} {field} must be a non-empty string")
    return value


def _plugin_string_list(where, value, field):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CatalogError(f"{where} {field} must be a list of strings")
    if len(set(value)) != len(value):
        raise CatalogError(f"{where} {field} must not repeat a value")
    return list(value)


def _plugin_capabilities(where, value, field):
    items = _plugin_string_list(where, value, field)
    for item in items:
        if not _CAPABILITY_RE.match(item):
            raise CatalogError(f"{where} {field} entry {item!r} must look like name.v1")
    return items


def _plugin_endpoints(where, value, field):
    items = _plugin_string_list(where, value, field)
    for item in items:
        match = _ENDPOINT_RE.match(item)
        if not match or int(match.group("port")) > 65535:
            raise CatalogError(
                f"{where} {field} entry {item!r} must be an origin written as scheme://host:port, "
                "such as https://api.example.org:443"
            )
    return items


def _plugin_field_list(where, fields, label, host_keys=frozenset(), *, allow_constraints=False):
    if not isinstance(fields, list):
        raise CatalogError(f"{where} {label} must be a list")
    seen = set()
    for index, item in enumerate(fields):
        if not isinstance(item, dict):
            raise CatalogError(f"{where} {label}[{index}] must be an object")
        key = item.get("key")
        if not isinstance(key, str) or not _SETTING_KEY_RE.match(key):
            raise CatalogError(f"{where} {label}[{index}].key is invalid")
        if key in seen:
            raise CatalogError(f"{where} settings field {key} is declared twice")
        seen.add(key)
        if item.get("type") not in PLUGIN_SETTING_TYPES:
            raise CatalogError(f"{where} settings field {key} has an unsupported type")
        if item.get("secret") is True and item.get("type") not in PLUGIN_SECRET_FLAG_TYPES:
            raise CatalogError(f"{where} settings field {key} is marked secret, which only a text or key list field can be")
        if key in host_keys and (
            item.get("type") == "secret" or item.get("secret") is True or item.get("destination") is True
        ):
            raise CatalogError(
                f"{where} settings field {key} is kept by the host as a plain value and cannot be a secret or an address"
            )
    declared = {item["key"]: item for item in fields}
    for item in fields:
        if "forbidden_if" not in item:
            continue
        name = f"{where} {label}.{item['key']}.forbidden_if"
        if not allow_constraints:
            raise CatalogError(f"{name} is only supported on translator connection fields")
        condition = item["forbidden_if"]
        if (item["type"] != "list" or item.get("secret") is True
                or not isinstance(condition, dict) or set(condition) != {"key", "equals"}
                or not isinstance(condition["key"], str) or not isinstance(condition["equals"], str)
                or not condition["equals"].strip()):
            raise CatalogError(f"{name} needs a public list, key and nonempty equals")
        required = item.get("required")
        if (required is not None and required is not False) or item.get("default") not in (None, []):
            raise CatalogError(f"{name} needs an optional clearable list with no default entries")
        minima = (item.get("min"), item.get("min_items"), item.get("minItems"))
        max_items = item.get("max_items")
        if (any(value is not None and (type(value) not in (int, float) or value != 0) for value in minima)
                or (max_items is not None and (type(max_items) is not int or max_items < 0))):
            raise CatalogError(f"{name} needs a clearable list with limits that allow zero entries")
        if ("const" in item or "enum" in item or item.get("items") not in (None, [])
                or item.get("choices") not in (None, [])):
            raise CatalogError(f"{name} needs a clearable list without fixed values")
        controller = declared.get(condition["key"], {})
        choices = controller.get("choices")
        if controller.get("type") != "choice" or not isinstance(choices, list):
            raise CatalogError(f"{name} must name a declared choice field")
        values = set()
        for choice in choices:
            if isinstance(choice, dict):
                title, sets = choice.get("label"), choice.get("sets")
                if ((title is not None and not isinstance(title, str))
                        or (sets is not None and not isinstance(sets, dict))):
                    raise CatalogError(f"{name} controller has an invalid choice")
                choice = choice.get("value")
            if not isinstance(choice, str) or not choice.strip() or choice in values:
                raise CatalogError(f"{name} controller needs distinct nonempty choice values")
            values.add(choice)
        if condition["equals"] not in values:
            raise CatalogError(f"{name} must name a declared choice value")


def _validate_plugin_settings(where, manifest):
    settings = manifest.get("settings")
    settings_version = manifest.get("settings_version")
    if settings is None:
        if settings_version is not None:
            raise CatalogError(f"{where} settings_version is set but there are no settings")
        return
    if not isinstance(settings, dict):
        raise CatalogError(f"{where} settings must be an object")
    if isinstance(settings_version, bool) or not isinstance(settings_version, int) or settings_version < 1:
        raise CatalogError(f"{where} settings_version must be a positive integer when settings are declared")
    _plugin_field_list(where, settings.get("fields"), "settings.fields")
    types = settings.get("backend_types")
    if types is None:
        return
    if not isinstance(types, dict):
        raise CatalogError(f"{where} settings.backend_types must be an object")
    for type_id in sorted(types):
        definition = types[type_id]
        if not isinstance(type_id, str) or not _SETTING_KEY_RE.match(type_id) or not isinstance(definition, dict):
            raise CatalogError(f"{where} settings.backend_types.{type_id} must be an object under a type id")
        _plugin_endpoints(where, definition.get("endpoints"), f"settings.backend_types.{type_id}.endpoints")
        _plugin_field_list(
            where, definition.get("fields") or [], f"settings.backend_types.{type_id}.fields",
            host_keys=PLUGIN_BACKEND_HOST_FIELDS, allow_constraints=manifest.get("kind") == "translator",
        )


def _validate_plugin_login(where, manifest, permissions):
    if "login" not in manifest:
        return
    login = manifest["login"]
    if not isinstance(login, dict):
        raise CatalogError(f"{where} login must be an object with argv, flow and paths")
    unknown = sorted(str(key) for key in login if key not in PLUGIN_LOGIN_KEYS)
    if unknown:
        raise CatalogError(f"{where} login names an unknown key: {', '.join(unknown)}")
    if not PLUGIN_LOGIN_KEYS <= set(login):
        raise CatalogError(f"{where} login must name argv, flow and paths")
    if not isinstance(login["flow"], str) or login["flow"] not in PLUGIN_LOGIN_FLOWS:
        raise CatalogError(f"{where} login.flow must be one of device_code or paste_code")
    argv = login["argv"]
    if (
        not isinstance(argv, list) or not 1 <= len(argv) <= 64
        or not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in argv)
    ):
        raise CatalogError(f"{where} login.argv must be a list of 1 to 64 non-empty strings without NUL bytes")
    paths = login["paths"]
    if not isinstance(paths, list) or not paths:
        raise CatalogError(f"{where} login.paths must be a non-empty list of relative paths")
    for path in paths:
        if (
            not isinstance(path, str) or path.startswith("/") or "\\" in path
            or any(part in ("", "..") for part in path.split("/"))
        ):
            raise CatalogError(f"{where} login.paths entry {path!r} must be a relative POSIX path with no empty or '..' segment")
    if "interactive_login" not in permissions:
        raise CatalogError(f"{where} login needs the interactive_login permission")


def validate_plugin_envelope(where, manifest):
    """Check a plugin manifest's envelope the way the 2.8 host's manifest parser does."""
    if manifest.get("schema_version") != PLUGIN_SCHEMA_VERSION:
        raise CatalogError(f"{where} schema_version must be {PLUGIN_SCHEMA_VERSION}")
    plugin_id = _plugin_text(where, manifest.get("id"), "id")
    if not _PLUGIN_ID_RE.match(plugin_id):
        raise CatalogError(f"{where} id must use lowercase plugin id syntax")
    legacy_id = manifest.get("provider_id")
    if legacy_id is not None and legacy_id != plugin_id:
        raise CatalogError(f"{where} provider_id, when present, must equal id")
    kind = _plugin_text(where, manifest.get("kind"), "kind")
    if not _PLUGIN_KIND_RE.match(kind):
        raise CatalogError(f"{where} kind must use lowercase kind syntax")
    if kind == "subtitle_provider":
        raise CatalogError(f"{where} is a subtitle provider: providers belong under providers/, not plugins/")
    kind_api = _plugin_text(where, manifest.get("kind_api"), "kind_api")
    api_match = _PLUGIN_KIND_API_RE.match(kind_api)
    if not api_match:
        raise CatalogError(f"{where} kind_api must look like bazarr.<kind>.v<major>")
    if api_match.group("kind") != kind:
        raise CatalogError(f"{where} kind_api {kind_api} does not belong to kind {kind}")
    _plugin_text(where, manifest.get("name"), "name")
    version = _plugin_text(where, manifest.get("version"), "version")
    if not _BUNDLE_VERSION_RE.match(version) or version in (".", ".."):
        raise CatalogError(
            f"{where} version must be a safe identifier (letters, digits, '.', '_', '-', '+', '!', '~')"
        )
    min_host_version = manifest.get("min_host_version")
    if min_host_version is not None:
        if not isinstance(min_host_version, str) or not _SEMVER_RE.match(min_host_version):
            raise CatalogError(f"{where} min_host_version must be a semantic version such as 2.8.0")

    runtime = manifest.get("runtime")
    if runtime is None:
        artifact, process = "python", "worker"
    else:
        if not isinstance(runtime, dict):
            raise CatalogError(f"{where} runtime must be an object")
        artifact = _plugin_text(where, runtime.get("artifact"), "runtime.artifact")
        process = _plugin_text(where, runtime.get("process"), "runtime.process")
        if (artifact, process) not in PLUGIN_RUNTIMES:
            raise CatalogError(f"{where} runtime {artifact} run as {process} is not a supported combination")

    _validate_plugin_settings(where, manifest)
    provides = _plugin_capabilities(where, manifest.get("provides"), "provides")
    if any(item.startswith("host.") for item in provides):
        raise CatalogError(f"{where} a plugin cannot provide a host capability")
    _plugin_capabilities(where, manifest.get("requires"), "requires")

    extends = manifest.get("extends")
    if extends is not None:
        if not isinstance(extends, dict):
            raise CatalogError(f"{where} extends must be an object with id and capability")
        extends_id = _plugin_text(where, extends.get("id"), "extends.id")
        if not _PLUGIN_ID_RE.match(extends_id):
            raise CatalogError(f"{where} extends.id must be a plugin id")
        capability = _plugin_text(where, extends.get("capability"), "extends.capability")
        if not _CAPABILITY_RE.match(capability) or capability.startswith("host."):
            raise CatalogError(f"{where} extends.capability must be a plugin capability such as ai_translator.backend.v1")
        if extends_id == plugin_id:
            raise CatalogError(f"{where} a plugin cannot extend itself")

    permissions = _plugin_string_list(where, manifest.get("permissions"), "permissions")
    unknown = sorted(set(permissions) - PLUGIN_PERMISSIONS)
    if unknown:
        raise CatalogError(f"{where} permissions names an unknown permission: {', '.join(unknown)}")

    platforms = manifest.get("platforms")
    if platforms is None:
        platforms = ["any"]
    else:
        platforms = _plugin_string_list(where, platforms, "platforms")
        if not platforms:
            raise CatalogError(f"{where} platforms must not be empty")
        unknown = sorted(set(platforms) - PLUGIN_PLATFORMS)
        if unknown:
            raise CatalogError(f"{where} platforms names an unknown platform: {', '.join(unknown)}")
        if "any" in platforms and len(platforms) > 1:
            raise CatalogError(f"{where} platforms lists 'any' together with specific platforms")
    if artifact == "archive" and "any" in platforms:
        raise CatalogError(
            f"{where} runtime {artifact} run as {process} ships a native build per platform, "
            "so platforms must name the platforms it is built for, not any"
        )
    if artifact == "oci" and "docker" not in permissions:
        raise CatalogError(
            f"{where} runtime {artifact} run as {process} starts a managed container, so permissions must include docker"
        )
    _validate_plugin_login(where, manifest, permissions)
    _plugin_endpoints(where, manifest.get("endpoints"), "endpoints")
    for tag in _plugin_string_list(where, manifest.get("python_tags"), "python_tags"):
        if not _PYTHON_TAG_RE.match(tag):
            raise CatalogError(f"{where} python_tags entry {tag!r} must be a tag such as cp314 or py3")


def discover_plugin_dirs(root):
    plugins_root = root / "plugins"
    if not plugins_root.is_dir():
        return []
    found = []
    for path in sorted(plugins_root.iterdir()):
        if path.name == "__pycache__":
            continue
        if not path.is_dir() or path.is_symlink():
            raise CatalogError(f"unexpected entry in plugins/: {path.name}")
        if not (path / PLUGIN_MANIFEST_FILE).is_file():
            raise CatalogError(f"plugins/{path.name} has no {PLUGIN_MANIFEST_FILE}")
        found.append(path)
    return found


def plugin_bundle_files(plugin_dir):
    """The files a plugin bundle carries: everything beside the manifest, as POSIX paths."""
    files = []
    for path in sorted(plugin_dir.rglob("*")):
        if "__pycache__" in path.parts:
            continue
        if path.is_symlink():
            raise CatalogError(f"symlink not allowed: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(plugin_dir).as_posix()
        if relative == PLUGIN_MANIFEST_FILE:
            continue
        files.append(relative)
    return files


def refresh_plugin_manifest(plugin_dir):
    manifest = read_json(plugin_dir / PLUGIN_MANIFEST_FILE)
    if not isinstance(manifest, dict):
        raise CatalogError(f"{plugin_dir / PLUGIN_MANIFEST_FILE} must be an object")
    manifest["files"] = {rel: file_sha256(plugin_dir / rel) for rel in plugin_bundle_files(plugin_dir)}
    manifest["bundle_sha256"] = bundle_sha256(manifest, plugin_dir)
    return manifest


def validate_plugin(root, plugin_dir, seen_ids):
    manifest_path = plugin_dir / PLUGIN_MANIFEST_FILE
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise CatalogError(f"{manifest_path} must be an object")
    validate_plugin_envelope(manifest_path, manifest)
    plugin_id = manifest["id"]
    if plugin_dir.name != plugin_id:
        raise CatalogError(f"{manifest_path} id must match its directory name {plugin_dir.name}")
    if plugin_id in seen_ids:
        raise CatalogError(f"duplicate plugin or provider id: {plugin_id}")
    seen_ids.add(plugin_id)

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise CatalogError(f"{manifest_path} files must be a non-empty object")
    declared_files = set()
    for relative_path, expected in files.items():
        safe_path = safe_rel_path(relative_path, allow_python=False)
        if safe_path in (RESERVED_BUNDLE_FILE, PLUGIN_MANIFEST_FILE):
            raise CatalogError(f"{manifest_path} files must not list {safe_path}")
        declared_files.add(safe_path)
        file_path = plugin_dir / safe_path
        if file_path.is_symlink():
            raise CatalogError(f"symlink not allowed: {file_path}")
        if not file_path.is_file():
            raise CatalogError(f"missing declared file: {file_path}")
        if expected != file_sha256(file_path):
            raise CatalogError(f"sha mismatch for {safe_path}")
    for relative in plugin_bundle_files(plugin_dir):
        if relative not in declared_files:
            raise CatalogError(f"undeclared file in plugin bundle: {plugin_id}/{relative}")
    runtime = manifest.get("runtime") or {}
    if (runtime.get("artifact", "python"), runtime.get("process", "worker")) == ("python", "worker"):
        # A Python bundle run as a worker is started from its entry point, so the entry module has
        # to be one of the bundle's files, exactly as a provider's is.
        for field in ("entry_module", "entry_class"):
            if not isinstance(manifest.get(field), str) or not manifest[field]:
                raise CatalogError(f"{manifest_path} {field} must be a non-empty string")
        if not _ENTRY_MODULE_RE.match(manifest["entry_module"]):
            raise CatalogError(f"{manifest_path} entry_module must be a simple Python module name")
        entry_file = safe_rel_path(f"{manifest['entry_module']}.py")
        if entry_file not in declared_files:
            raise CatalogError(f"{manifest_path} entry_module must resolve to a declared file: {entry_file}")
    if manifest.get("bundle_sha256") != bundle_sha256(manifest, plugin_dir):
        raise CatalogError(f"{manifest_path} bundle_sha256 is stale")

    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("type") != "github":
        raise CatalogError(f"{manifest_path} source.type must be github")
    if source.get("repo") != "LavX/bazarr-provider-catalog":
        raise CatalogError(f"{manifest_path} source.repo must be LavX/bazarr-provider-catalog")
    if source.get("ref") != "main":
        raise CatalogError(f"{manifest_path} source.ref must be main")
    if not isinstance(source.get("commit"), str) or not _HEX_COMMIT_RE.match(source["commit"]):
        raise CatalogError(f"{manifest_path} source.commit must be a 40 char SHA placeholder or commit")
    expected_path = plugin_dir.relative_to(root).as_posix()
    if safe_rel_path(source.get("path"), allow_python=False) != expected_path:
        raise CatalogError(f"{manifest_path} source.path must be {expected_path}")

    dependencies = manifest.get("dependencies", {})
    validate_dependency_lock(manifest_path, dependencies)
    validate_baked_wheels(manifest_path, plugin_dir, declared_files, dependencies)
    return manifest


def _wheel_identity(filename):
    """(normalized distribution name, version) from a wheel file name, or None when it is not one."""
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or not all(parts):
        return None
    return re.sub(r"[-_.]+", "-", parts[0]).lower(), parts[1].replace("_", "-")


def validate_baked_wheels(manifest_path, plugin_dir, declared_files, dependencies):
    """A plugin bundle that carries wheels carries exactly the ones its dependency lock names.

    Every file under ``wheels/`` is a wheel of a locked dependency, at the locked version, with a sha256 the
    lock lists, and every locked dependency has one. A wheel the lock does not name would be signed and
    served with the bundle, so it is refused here.
    """
    baked = sorted(path for path in declared_files if path == "wheels" or path.startswith("wheels/"))
    if not baked:
        return
    locked = {}
    for requirement in dependencies.get("requirements", []):
        key = re.sub(r"[-_.]+", "-", requirement["name"]).lower()
        locked[key] = requirement
    covered = set()
    for relative in baked:
        filename = relative.removeprefix("wheels/")
        identity = _wheel_identity(filename) if "/" not in filename else None
        if identity is None:
            raise CatalogError(f"{manifest_path} {relative} is not a wheel directly under wheels/")
        requirement = locked.get(identity[0])
        if requirement is None:
            raise CatalogError(f"{manifest_path} {relative} is not a locked dependency")
        if identity[1] != requirement["version"]:
            raise CatalogError(f"{manifest_path} {relative} is not the locked version {requirement['version']}")
        if f"sha256:{file_sha256(plugin_dir / relative)}" not in {digest.lower() for digest in requirement["hashes"]}:
            raise CatalogError(f"{manifest_path} {relative} is not among the hashes locked for {requirement['name']}")
        covered.add(identity[0])
    missing = sorted(set(locked) - covered)
    if missing:
        raise CatalogError(f"{manifest_path} locks {', '.join(missing)} but wheels/ carries no wheel of it")


def build_plugins(root, taken_ids=(), write_manifests=False):
    """The validated plugin manifests, sorted by id. Nothing here touches catalog.json."""
    root = Path(root).resolve()
    seen_ids = set(taken_ids)
    manifests = []
    for plugin_dir in discover_plugin_dirs(root):
        if write_manifests:
            (plugin_dir / PLUGIN_MANIFEST_FILE).write_text(dump_json(refresh_plugin_manifest(plugin_dir)), encoding="utf-8")
        manifests.append(validate_plugin(root, plugin_dir, seen_ids))
    manifests.sort(key=lambda item: item["id"])
    return manifests


def provider_ids(catalog):
    return {item["manifest"]["provider_id"] for item in catalog["providers"]}


def _refuse_control_characters(label, text, categories=("Cc", "Cs")):
    """Control characters (NUL, escapes, line breaks, tabs) and lone surrogates have no place in a version or a reason."""
    for char in text:
        if unicodedata.category(char) in categories:
            raise CatalogError(f"{label} must not hold control characters or lone surrogates (found U+{ord(char):04X})")


def _revocation_entry(where, item):
    if not isinstance(item, dict):
        raise CatalogError(f"{where} must be an object")
    unknown = sorted(str(name) for name in item if name not in REVOCATION_FIELDS)
    if unknown:
        raise CatalogError(f"{where} has fields a host does not know: {', '.join(unknown)}")
    for name, value in item.items():
        if value is None:
            raise CatalogError(f"{where} {name} must not be null, leave the field out instead")
        if not isinstance(value, str):
            raise CatalogError(f"{where} {name} must be text")
    plugin_id = item.get("id")
    # fullmatch, never match: "$" also matches before a trailing newline, and the host refuses such an id.
    if plugin_id is None or not _PROVIDER_ID_RE.fullmatch(plugin_id):
        raise CatalogError(f"{where} id is required and must look like a plugin id")
    entry = {"id": plugin_id}
    if "version" in item:
        version = item["version"]
        # A version also takes no format characters (zero-width space, joiners, bidi marks): they
        # make two releases look alike and never match the release a person meant.
        _refuse_control_characters(f"{where} version", version, ("Cc", "Cs", "Cf"))
        if not version.strip() or version != " ".join(version.split()):
            raise CatalogError(f"{where} version must be text with no blank or padding, or be left out to revoke every release")
        if len(version) > REVOCATION_MAX_VERSION:
            raise CatalogError(f"{where} version is longer than {REVOCATION_MAX_VERSION} characters")
        entry["version"] = version
    if "reason" in item:
        _refuse_control_characters(f"{where} reason", item["reason"])
        reason = " ".join(item["reason"].split())
        if not reason:
            raise CatalogError(f"{where} reason must not be blank, leave the field out instead")
        if len(reason) > REVOCATION_MAX_REASON:
            raise CatalogError(f"{where} reason is longer than {REVOCATION_MAX_REASON} characters, put the point first and shorten it")
        entry["reason"] = reason
    if "revoked_at" in item:
        stamp = item["revoked_at"]
        try:
            valid = bool(_REVOCATION_TIMESTAMP_RE.fullmatch(stamp)) and datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            valid = False
        if not valid:
            raise CatalogError(f"{where} revoked_at must look like 2026-12-31T00:00:00Z")
        entry["revoked_at"] = stamp
    return entry


def load_revocations(root):
    """The revocation list the tree carries, as the entries the signed feed publishes, or None.

    None means the tree has no revocations.json, so the feed carries no field. A file that holds
    an empty array is a list on purpose: the feed then carries ``"revocations": []``. Entries are
    sorted by id, then by version with an entry that has no version first, so a tree gives one
    list. Any entry that breaks the host's rules fails the build, because the host refuses a
    whole catalog over one bad entry.
    """
    path = Path(root).resolve() / REVOCATIONS_FILE
    if not path.is_file():
        return None
    data = read_json(path)
    if not isinstance(data, list):
        raise CatalogError(f"{REVOCATIONS_FILE} must be a JSON array of entries")
    if len(data) > REVOCATIONS_MAX_ENTRIES:
        raise CatalogError(f"{REVOCATIONS_FILE} holds at most {REVOCATIONS_MAX_ENTRIES} entries")
    entries = [_revocation_entry(f"{REVOCATIONS_FILE} entry {index}", item) for index, item in enumerate(data)]
    seen = set()
    for entry in entries:
        key = (entry["id"], entry.get("version"))
        if key in seen:
            raise CatalogError(f"{REVOCATIONS_FILE} lists {entry['id']} {entry.get('version', '(every release)')} twice")
        seen.add(key)
    entries.sort(key=lambda entry: (entry["id"], "version" in entry, entry.get("version", "")))
    check_host_reads(entries)
    return entries


def check_revocations_not_lost(root):
    """Fail when the tree has no revocations.json but a committed signed body carries a non-empty list.

    validate does not know which branch it runs on, so it looks at the signed body of every channel
    in the tree. A signing run would refuse the same tree, but this fails the pull request first.
    Lifting every entry on purpose is a revocations.json that holds [].
    """
    root = Path(root).resolve()
    if (root / REVOCATIONS_FILE).is_file():
        return
    for channel in SIGNED_FEED_CHANNELS:
        body_path = root / "signed" / channel / "catalog.json"
        if not body_path.is_file():
            continue
        held = read_json(body_path)
        held = held.get("revocations") if isinstance(held, dict) else None
        if isinstance(held, list) and held:
            raise CatalogError(
                f"signed/{channel}/catalog.json carries {len(held)} revocation(s) but {REVOCATIONS_FILE} is missing: "
                f"restore it, or set it to [] to lift every entry on purpose"
            )


def check_host_reads(entries):
    """Run the list through the vendored copy of the host's parser: whatever it refuses, the feed must not carry."""
    try:
        parsed = host_revocation.parse(entries)
    except host_revocation.RevocationFormatError as exc:
        raise CatalogError(f"a host would refuse the revocation list: {exc}") from exc
    if entries is not None and [item.as_record() for item in parsed] != entries:
        raise CatalogError("a host would read the revocation list differently from how it is written")


def build_signed_feed(root, channel):
    """The unsigned body of signed/<channel>/catalog.json.

    The four fields a signing run stamps (signed_version, not_before, expires and
    source_commit) are left out. The providers are the ones catalog.json carries, so the
    two feeds cannot drift, and the plugins come sorted by id. The same tree always gives
    the same body. When the tree has a revocations.json the body also carries its entries as
    "revocations"; without one the field is left out.
    """
    if channel not in SIGNED_FEED_CHANNELS:
        raise CatalogError(f"channel must be one of {', '.join(SIGNED_FEED_CHANNELS)}")
    root = Path(root).resolve()
    catalog = build_catalog(root)
    plugins = build_plugins(root, taken_ids=provider_ids(catalog))
    body = {
        "schema_version": SIGNED_FEED_SCHEMA_VERSION,
        "name": CATALOG_NAME,
        "channel": channel,
        "providers": catalog["providers"],
        "plugins": [{"manifest": manifest} for manifest in plugins],
    }
    revocations = load_revocations(root)
    if revocations is not None:
        body["revocations"] = revocations
    return body


def load_provider_class(provider_dir, manifest):
    path = provider_dir / f"{manifest['entry_module']}.py"
    spec = importlib.util.spec_from_file_location("provider_under_test", path)
    if spec is None or spec.loader is None:
        raise CatalogError(f"cannot import provider module: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise CatalogError(f"cannot import provider module {path}: {exc}") from exc
    cls = getattr(module, manifest["entry_class"], None)
    if cls is None:
        raise CatalogError(f"missing provider class: {manifest['entry_class']}")
    return cls


def _load_config(config_file=None, config_json=None, secret_specs=None, defaults=None):
    config = dict(defaults or {})
    if config_file:
        file_config = read_json(Path(config_file))
        if not isinstance(file_config, dict):
            raise CatalogError("--config-file must contain a JSON object")
        config.update(file_config)
    if config_json:
        try:
            inline_config = json.loads(config_json)
        except json.JSONDecodeError as exc:
            raise CatalogError(f"--config-json must be a JSON object: {exc}") from exc
        if not isinstance(inline_config, dict):
            raise CatalogError("--config-json must be a JSON object")
        config.update(inline_config)
    for spec in secret_specs or []:
        if "=" not in spec:
            raise CatalogError("--secret must use FIELD=ENV_VAR")
        field, env_var = spec.split("=", 1)
        if not _CONFIG_KEY_RE.match(field):
            raise CatalogError(f"--secret field is invalid: {field}")
        if not env_var:
            raise CatalogError("--secret requires an environment variable name")
        if env_var not in os.environ:
            raise CatalogError(f"environment variable is not set: {env_var}")
        config[field] = os.environ[env_var]
    return config


def _load_video_fixtures(paths):
    if not paths:
        return [dict(item) for item in DEFAULT_SMOKE_VIDEOS]
    videos = []
    for path in paths:
        payload = read_json(Path(path))
        if isinstance(payload, dict):
            videos.append(payload)
        elif isinstance(payload, list) and all(isinstance(item, dict) for item in payload):
            videos.extend(payload)
        else:
            raise CatalogError(f"video fixture must be an object or object list: {path}")
    if not videos:
        raise CatalogError("at least one video fixture is required")
    return videos


def _language_payloads(language_codes):
    codes = language_codes or ["eng"]
    return [{"alpha3": code, "hi": False, "forced": False} for code in codes]


def _language_code_parts(language):
    alpha3 = str(language.get("alpha3") or "")
    country = str(language.get("country_alpha2") or language.get("country") or "").upper()
    if "-" in alpha3 and not country:
        alpha3, country = alpha3.split("-", 1)
        country = country.upper()
    return alpha3, country


def _language_matches_requested(candidate_language, requested_languages):
    if not isinstance(candidate_language, dict):
        return False
    candidate_alpha3 = candidate_language.get("alpha3")
    for requested_language in requested_languages:
        if isinstance(requested_language, dict) and candidate_alpha3 == requested_language.get("alpha3"):
            return True

    candidate_alpha3, candidate_country = _language_code_parts(candidate_language)
    for requested_language in requested_languages:
        if not isinstance(requested_language, dict):
            continue
        requested_alpha3, requested_country = _language_code_parts(requested_language)
        if candidate_alpha3 != requested_alpha3:
            continue
        if not requested_country:
            return True
        if candidate_country == requested_country:
            return True
    return False


def _assert_secret_not_leaked(config, secret_fields, payload, context):
    serialized = json.dumps(payload, sort_keys=True)
    for field in secret_fields:
        value = config.get(field)
        if isinstance(value, str) and value and value in serialized:
            raise CatalogError(f"secret field {field} leaked through {context}")


def smoke_test(
    root,
    provider_id=EXPECTED_SMOKE_PROVIDER_ID,
    config=None,
    videos=None,
    languages=None,
    expect_min_results=1,
    skip_download=False,
):
    root = Path(root).resolve()
    catalog = validate_catalog(root)
    manifest = next((item["manifest"] for item in catalog["providers"] if item["manifest"]["provider_id"] == provider_id), None)
    if manifest is None:
        raise CatalogError(f"provider not found in catalog: {provider_id}")

    provider_dir = root / manifest["source"]["path"]
    provider = load_provider_class(provider_dir, manifest)()
    is_official_smoke = provider_id == EXPECTED_SMOKE_PROVIDER_ID
    secret_fields = manifest.get("secret_fields") or []
    config = dict(config or {})
    videos = videos or [dict(item) for item in DEFAULT_SMOKE_VIDEOS]
    languages = languages or [dict(item) for item in DEFAULT_SMOKE_LANGUAGES]
    last_candidate = None
    for video in videos:
        try:
            results = provider.search(video=video, languages=languages, config=config)
        except Exception as exc:
            raise CatalogError(f"{provider_id} search failed: {exc}") from exc
        if len(results) < expect_min_results:
            raise CatalogError(f"{provider_id} returned {len(results)} candidates, expected at least {expect_min_results}")
        if is_official_smoke and len(results) != 1:
            raise CatalogError(f"{provider_id} returned {len(results)} candidates, expected 1")
        candidate = results[0]
        if candidate.get("provider") != provider_id:
            raise CatalogError(f"{provider_id} returned wrong provider id")
        if not _language_matches_requested(candidate.get("language"), languages):
            raise CatalogError(f"{provider_id} returned invalid language payload")
        if not isinstance(candidate.get("provider_payload"), dict):
            raise CatalogError(f"{provider_id} returned no provider_payload")
        _assert_secret_not_leaked(config, secret_fields, candidate, f"{provider_id} search")
        last_candidate = candidate

    if skip_download:
        return provider_id

    try:
        content = provider.download(last_candidate["provider_payload"], {"alpha3": "eng"}, config)
    except Exception as exc:
        raise CatalogError(f"{provider_id} download failed: {exc}") from exc
    if not isinstance(content, dict):
        raise CatalogError(f"{provider_id} download must return a content or archive payload")
    if "archive_b64" in content:
        # Archive payloads do not carry `empty`; the host extracts the member.
        names = _validate_archive_download(provider_id, content)
        if content.get("select_member"):
            _smoke_select_archive_member(provider_id, provider, last_candidate, names, config)
    elif content.get("empty") is False:
        data = base64.b64decode(content["content_b64"].encode("ascii"), validate=True)
        if hashlib.sha256(data).hexdigest() != content.get("content_sha256"):
            raise CatalogError(f"{provider_id} download hash mismatch")
        if is_official_smoke and data.decode("utf-8") != EXPECTED_SMOKE_SUBTITLE:
            raise CatalogError(f"{provider_id} download content does not match fixed SRT")
    else:
        raise CatalogError(f"{provider_id} download must return a content or archive payload")
    _assert_secret_not_leaked(config, secret_fields, content, f"{provider_id} download")
    return provider_id


def _validate_archive_download(provider_id, content):
    """Validate an archive-mode download payload.

    Providers may hand the raw archive bytes back to the Bazarr+ host, which extracts
    the member with its own rarfile/zipfile/7z stack. The SDK validates the shape offline:
    the bytes must be a real zip, rar, or 7z archive (direct subtitle bytes belong in
    content_b64), and a named member, if given, must exist. Full extraction is exercised
    host-side on a test server.
    """
    raw = base64.b64decode(content["archive_b64"].encode("ascii"), validate=True)
    expected = content.get("archive_sha256")
    if expected and hashlib.sha256(raw).hexdigest() != str(expected).lower():
        raise CatalogError(f"{provider_id} download archive_sha256 mismatch")
    stream = io.BytesIO(raw)
    is_rar = raw[:4] == b"Rar!"
    is_7z = raw[:6] == b"7z\xbc\xaf\x27\x1c"
    names = None
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            names = archive.namelist()
    elif not is_rar and not is_7z:
        # archive_b64 must be a real zip, rar, or 7z (the formats the host extracts). A
        # non-archive payload (empty bytes, an HTML/error page, or a bare subtitle stream)
        # would pass here but fail host-side extraction; direct subtitle bytes belong in
        # content_b64, not archive_b64. rar/7z are not listable with the stdlib, so they
        # leave names=None and skip the member/subtitle checks below (the host lists them).
        raise CatalogError(
            f"{provider_id} download archive_b64 is not a valid zip, rar, or 7z archive"
        )
    member = content.get("member")
    if member and names is not None and member not in names:
        raise CatalogError(f"{provider_id} download member is not in the archive: {member}")
    if names is not None and not any(
        name.lower().endswith((".srt", ".sub", ".ssa", ".ass", ".vtt")) for name in names
    ):
        raise CatalogError(f"{provider_id} download archive has no subtitle member")
    return names


def _smoke_select_archive_member(provider_id, provider, candidate, names, config):
    """Exercise the select_archive_member op that a select_member download asks the host
    to call after listing the archive members."""
    selector = getattr(provider, "select_archive_member", None)
    if selector is None:
        raise CatalogError(
            f"{provider_id} download set select_member but exposes no select_archive_member method"
        )
    members = list(names) if names is not None else []
    try:
        decision = selector(candidate["provider_payload"], {"alpha3": "eng"}, members, config)
    except Exception as exc:
        raise CatalogError(f"{provider_id} select_archive_member failed: {exc}") from exc
    if not isinstance(decision, dict) or decision.get("decision") not in ("pin", "defer", "reject"):
        raise CatalogError(
            f"{provider_id} select_archive_member must return {{'member', 'decision': pin|defer|reject}}"
        )
    chosen = decision.get("member")
    if decision["decision"] == "pin" and (chosen is None or (names is not None and chosen not in names)):
        raise CatalogError(
            f"{provider_id} select_archive_member pinned a member not in the archive: {chosen!r}"
        )


def command_validate(args):
    validate_catalog(args.root)
    print("catalog ok")
    return 0


def command_hash(args):
    provider_dir = Path(args.provider_dir).resolve()
    manifest = refresh_manifest_hashes(provider_dir)
    print(manifest["bundle_sha256"])
    return 0


def command_build_catalog(args):
    root = Path(args.root).resolve()
    catalog = build_catalog(root, write_manifests=not args.stdout)
    # Refresh and check plugins/ as well. They never enter catalog.json.
    build_plugins(root, taken_ids=provider_ids(catalog), write_manifests=not args.stdout)
    output = dump_json(catalog)
    if args.stdout:
        print(output, end="")
    else:
        output_path = Path(args.output)
        if not output_path.is_absolute():
            output_path = root / output_path
        output_path.write_text(output, encoding="utf-8")
        try:
            display_path = output_path.relative_to(root)
        except ValueError:
            display_path = output_path
        print(f"wrote {display_path}")
        # validate does not check the table: it also gates feed signing, which a README must never block.
        readme_path = root / "README.md"
        if readme_path.is_file():
            readme = readme_path.read_text(encoding="utf-8")
            synced = sync_readme_table(readme, catalog)
            if synced != readme:
                readme_path.write_text(synced, encoding="utf-8")
                print("wrote README.md")
    return 0


def command_build_signed_feed(args):
    root = Path(args.root).resolve()
    output = dump_json(build_signed_feed(root, args.channel))
    if not args.output:
        print(output, end="")
        return 0
    output_path = Path(args.output)
    if not output_path.is_absolute():
        output_path = root / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(output, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


def command_sign(args):
    from . import resign, signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    key = signing.private_key_from_env(args.key_env)
    source_commit = args.source_commit
    if source_commit is None and not args.renew:
        source_commit = _git_head(Path(args.root).resolve())
    result = signing.sign(
        args.root,
        args.channel,
        key,
        now=now,
        source_commit=source_commit,
        renew=args.renew,
        validity_days=args.validity_days,
    )
    print(
        f"signed {args.channel}: signed_version {result.signed_version}, "
        f"key {result.signer_key_id}, expires {signing.format_time(result.expires)}"
    )
    renew_by, alarm_by = resign.reminder_dates(result.expires)
    print()
    print(
        f"calendar: add two reminders outside GitHub, on {renew_by.isoformat()} "
        f"({resign.REMINDER_DAYS[0]} days before expiry) and {alarm_by.isoformat()} "
        f"({resign.REMINDER_DAYS[1]} days before expiry), both UTC dates"
    )
    return 0


def command_check_expiry(args):
    from . import resign, signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    channels = args.channel or SIGNED_FEED_CHANNELS
    root = Path(args.root).resolve()
    assessments = resign.check(
        root, channels, now=now, runs=resign.load_runs(args.runs), git_ref_prefix=args.git_ref_prefix
    )
    print(resign.render(assessments), end="")
    request = " ".join(item.channel for item in assessments if item.request)
    problems = [f"{item.channel}: {item.detail}" for item in assessments if item.alarm]
    # GitHub turns scheduled workflows off after 60 days without repository activity. That only matters
    # once something is signed, because only a signature can run out.
    signed = [item for item in assessments if item.state != resign.ABSENT]
    if signed and args.git_ref_prefix is not None:
        quiet = resign.quiet_days(root, channels, now=now, git_ref_prefix=args.git_ref_prefix)
        if quiet is not None:
            print(f"\nNewest commit on the signed branches: {quiet:.1f} days ago (alarm at {resign.QUIET_ALARM_DAYS}).")
            if quiet >= resign.QUIET_ALARM_DAYS:
                problems.append(
                    f"the repository has had no commit for {quiet:.0f} days; GitHub turns scheduled workflows "
                    "off after 60 days without activity"
                )
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if args.outputs_file:
        with Path(args.outputs_file).open("a", encoding="utf-8") as handle:
            handle.write(f"request={request}\nalarm={'true' if problems else 'false'}\n")
    return 1 if problems and args.fail_on_alarm else 0


def command_verify(args):
    from . import signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    result = signing.verify_files(args.root, args.channel, now=now, baked=args.ignore_expiry)
    if not result.ok:
        raise CatalogError(f"{args.channel}: {result.status.value}: {result.detail}")
    print(
        f"{args.channel} ok: signed_version {result.signed_version}, key {result.signer_key_id}, "
        f"expires {signing.format_time(result.expires)}"
    )
    return 0


def _git_head(root):
    import subprocess

    try:
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CatalogError("could not read the current commit; pass --source-commit") from exc


def command_smoke_test(args):
    defaults = DEFAULT_SMOKE_CONFIG if args.provider == EXPECTED_SMOKE_PROVIDER_ID else {}
    config = _load_config(args.config_file, args.config_json, args.secret, defaults=defaults)
    provider_id = smoke_test(
        args.root,
        args.provider,
        config=config,
        videos=_load_video_fixtures(args.video_fixture),
        languages=_language_payloads(args.language),
        expect_min_results=args.expect_min_results,
        skip_download=args.skip_download,
    )
    print(f"{provider_id} ok")
    return 0


def command_runtime_matrix(args):
    matrix = {
        "python_requires": SUPPORTED_PYTHON_REQUIRES,
        "python_versions": list(SUPPORTED_PYTHON_VERSIONS),
        "abi_tags": list(SUPPORTED_PYTHON_ABI_TAGS),
        "platform_tags": list(SUPPORTED_WHEEL_PLATFORM_TAGS),
        "wheel_coverage": WHEEL_COVERAGE_POLICY,
    }
    print(dump_json(matrix), end="")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="sdk", description="Provider Hub catalog SDK tooling")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate catalog.json and provider manifests")
    validate.add_argument("root", nargs="?", default=".", help="catalog root directory")
    validate.set_defaults(func=command_validate)

    hash_command = subparsers.add_parser("hash", help="print a provider bundle SHA256")
    hash_command.add_argument("provider_dir", help="provider directory to hash")
    hash_command.set_defaults(func=command_hash)

    build = subparsers.add_parser("build-catalog", help="build catalog.json and the README provider table from providers/*/provider.json")
    build.add_argument("root", nargs="?", default=".", help="catalog root directory")
    build.add_argument("--output", default="catalog.json", help="output path relative to root")
    build.add_argument("--stdout", action="store_true", help="write generated catalog to stdout")
    build.set_defaults(func=command_build_catalog)

    feed = subparsers.add_parser(
        "build-signed-feed",
        help="build the unsigned body of signed/<channel>/catalog.json from providers/ and plugins/",
    )
    feed.add_argument("root", nargs="?", default=".", help="catalog root directory")
    feed.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel the body is for")
    feed.add_argument("--output", help="write the body to this path (relative to root) instead of stdout")
    feed.set_defaults(func=command_build_signed_feed)

    sign = subparsers.add_parser(
        "sign",
        help="sign signed/<channel>/catalog.json with the CI signing key read from an environment variable",
    )
    sign.add_argument("root", nargs="?", default=".", help="catalog root directory")
    sign.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel to sign")
    sign.add_argument("--key-env", default="CATALOG_SIGNING_KEY", help="environment variable holding the PEM key")
    sign.add_argument("--source-commit", help="commit the body is built from (default: the checkout's HEAD)")
    sign.add_argument("--renew", action="store_true", help="restamp the current signed body, keeping its source_commit")
    sign.add_argument("--validity-days", type=int, default=90, help="days until expiry, 1 to 366 (default 90)")
    sign.add_argument("--now", help="signing time as YYYY-MM-DDTHH:MM:SSZ (tests and rehearsals only)")
    sign.set_defaults(func=command_sign)

    check_expiry = subparsers.add_parser(
        "check-expiry",
        help="read the expiry of each channel's signed body and decide whether to request a renewal or raise the alarm",
    )
    check_expiry.add_argument("root", nargs="?", default=".", help="catalog root directory")
    check_expiry.add_argument("--channel", action="append", choices=SIGNED_FEED_CHANNELS, help="channel to check (default: all)")
    check_expiry.add_argument("--git-ref-prefix", help="read signed/<channel>/ from <prefix><channel> of the checkout, such as origin/")
    check_expiry.add_argument("--runs", help="the publish workflow's unfinished runs (status, headBranch, event) as a JSON list or JSON lines; missing or unreadable means unknown")
    check_expiry.add_argument("--now", help="the time to judge at, as YYYY-MM-DDTHH:MM:SSZ (tests and rehearsals only)")
    check_expiry.add_argument("--outputs-file", help="append request=<channels> and alarm=<true|false> here (GITHUB_OUTPUT)")
    check_expiry.add_argument("--fail-on-alarm", action="store_true", help="exit 1 while any channel is in the alarm window")
    check_expiry.set_defaults(func=command_check_expiry)

    verify = subparsers.add_parser(
        "verify",
        help="check signed/<channel>/ with the host's verifier, the root it trusts and keys/catalog-signing-keys.json",
    )
    verify.add_argument("root", nargs="?", default=".", help="catalog root directory")
    verify.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel to check")
    verify.add_argument("--ignore-expiry", action="store_true", help="check signature and chain only")
    verify.add_argument("--now", help="verification time as YYYY-MM-DDTHH:MM:SSZ")
    verify.set_defaults(func=command_verify)

    smoke = subparsers.add_parser("smoke-test", help="run the deterministic smoke provider contract")
    smoke.add_argument("root", nargs="?", default=".", help="catalog root directory")
    smoke.add_argument("--provider", default=EXPECTED_SMOKE_PROVIDER_ID, help="provider id to smoke test")
    smoke.add_argument("--config-json", help="JSON object merged into the provider config")
    smoke.add_argument("--config-file", help="path to a JSON object merged into the provider config")
    smoke.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="FIELD=ENV_VAR",
        help="read a secret config field from an environment variable",
    )
    smoke.add_argument(
        "--video-fixture",
        action="append",
        default=[],
        help="JSON video fixture object, or list of objects, to use for search",
    )
    smoke.add_argument(
        "--language",
        action="append",
        default=[],
        help="language alpha3 code to request, default eng",
    )
    smoke.add_argument(
        "--expect-min-results",
        type=int,
        default=1,
        help="minimum expected candidates per video fixture",
    )
    smoke.add_argument("--skip-download", action="store_true", help="only run search")
    smoke.set_defaults(func=command_smoke_test)

    runtime_matrix = subparsers.add_parser(
        "runtime-matrix",
        help="print the Bazarr+ Provider Hub Python runtime matrix",
    )
    runtime_matrix.set_defaults(func=command_runtime_matrix)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
