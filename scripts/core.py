"""Shared constants and integrity helpers for pdf-viewer.

The build rules here mirror Darkline's scripts/web.sh (production v1.6.0). Keeping the hashing in
one small stdlib-only module means sync.py, patch.py, verify.py and archive.py all agree on what
the build ID and artifact digest mean.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urljoin, urlsplit

PROJECT = "pdf-viewer"
ADAPTER_VERSION = "1"

UPSTREAM_BASE = "https://anoma.ly/darkline/app/"
UPSTREAM_PATH_PREFIX = "/darkline/app/"
DARKLINE_REPO = "anomalyco/darkline"
PROJECT_REPO = "tortrixx/pdf-viewer"
ARCHIVE_RELEASE = "builds"
DEFAULT_SITE_URL = "https://tortrixx.github.io/pdf-viewer/"

# Limits for the sync side. The current build is about 48 MB in total, with a 28 MB wasm file.
MAX_UPSTREAM_FILE_BYTES = 64 * 1024 * 1024
MAX_UPSTREAM_TOTAL_BYTES = 256 * 1024 * 1024
MAX_UPSTREAM_FILES = 256
REQUEST_TIMEOUT_SECONDS = 45
REQUEST_ATTEMPTS = 4

# GitHub Pages limits (https://docs.github.com/pages/getting-started-with-github-pages/github-pages-limits):
# a published site may be at most 1 GB. The task also asks for individual files under 100 MB.
MAX_ARTIFACT_BYTES = 1_000_000_000
MAX_ARTIFACT_FILE_BYTES = 100_000_000

# The exact content types Darkline's build stamps into sw.js (scripts/web.sh, TYPES).
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".wasm": "application/wasm",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
    ".ttf": "font/ttf",
    ".woff2": "font/woff2",
    ".json": "application/json",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}

# OCR is built by the same web.sh but deliberately left out of the upstream precache list. These
# files are mirrored beside the app so the on-demand module resolves; the models themselves are
# NOT mirrored, and the adapted runtime looks for them beside ocr/ instead of Anomaly's service.
EXTRA_RESOURCES = (
    "ocr/ocr.js",
    "ocr/ocr_bg.wasm",
    "ocr/ocr-worker.js",
    "ocr/ocr-bridge.js",
    "ocr/ocr-storage.js",
)

RESERVED_MANIFEST_PATHS = frozenset({"index.html", "sw.js", "reload.js", "version.json"})
EXCLUDED_FIRST_PARTS = frozenset({"ocr", "models"})
EXCLUDED_SUFFIXES = (".d.ts", ".onnx", ".onnx.br", ".rten")

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
BUILD_ID_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\+([0-9a-f]{12})$")


class IntegrityError(ValueError):
    """An artifact or upstream snapshot failed a structural or hash check."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def type_for(path: str) -> str:
    return TYPES.get(PurePosixPath(path).suffix, "application/octet-stream")


def validate_manifest_path(path: object, *, allow_root: bool = False) -> str:
    """Validate a path from an upstream manifest before it is used as a URL or filename.

    Accepts clean relative POSIX paths only. Manifest paths are never decoded a second time: a
    percent, query or fragment marker is refused, so no path can turn into a different URL than
    the one we validated.
    """
    if not isinstance(path, str) or not path:
        raise IntegrityError("manifest path must be a non-empty string")
    if path == "./":
        if allow_root:
            return path
        raise IntegrityError("only the HTML entry may use './'")
    if len(path) > 512:
        raise IntegrityError(f"manifest path is too long: {path[:40]!r}...")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise IntegrityError(f"manifest path has control characters: {path!r}")
    if "\\" in path or "%" in path or "?" in path or "#" in path:
        raise IntegrityError(f"manifest path has an unsafe character: {path!r}")
    if path.startswith("/") or path.startswith("./") or path.endswith("/"):
        raise IntegrityError(f"manifest path is not a clean relative file path: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise IntegrityError(f"manifest path has an empty or dot segment: {path!r}")
    if any(part.startswith(".") for part in parts):
        raise IntegrityError(f"manifest path has a hidden segment: {path!r}")
    if PurePosixPath(path).is_absolute():
        raise IntegrityError(f"manifest path is absolute: {path!r}")
    if path in RESERVED_MANIFEST_PATHS:
        raise IntegrityError(f"manifest path is reserved: {path!r}")
    if parts[0] in EXCLUDED_FIRST_PARTS or path.endswith(EXCLUDED_SUFFIXES):
        raise IntegrityError(f"manifest path is outside the precache scope: {path!r}")
    return path


def validate_site_path(path: object) -> str:
    """Validate a relative site path (used for extra files such as OCR and archive entries)."""
    if not isinstance(path, str) or not path or len(path) > 512:
        raise IntegrityError("site path must be a non-empty string of reasonable length")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise IntegrityError(f"site path has control characters: {path!r}")
    if "\\" in path or path.startswith("/") or path.endswith("/"):
        raise IntegrityError(f"site path is not a clean relative path: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise IntegrityError(f"site path has an empty or dot segment: {path!r}")
    if PurePosixPath(path).is_absolute():
        raise IntegrityError(f"site path is absolute: {path!r}")
    return path


def resource_url(base: str, path: str) -> str:
    """Join a validated relative manifest path to the pinned official base URL."""
    if path == "./":
        url = base
    else:
        validate_manifest_path(path)
        url = urljoin(base, quote(path, safe="/"))
    check_upstream_url(url)
    return url


def check_upstream_url(url: str) -> str:
    """Only the pinned official HTTPS origin and app path are ever fetched by sync.py."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "anoma.ly" or parts.port not in (None, 443):
        raise IntegrityError(f"refusing non-official upstream URL: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise IntegrityError(f"refusing credentials in upstream URL: {url!r}")
    if not parts.path.startswith(UPSTREAM_PATH_PREFIX):
        raise IntegrityError(f"refusing upstream URL outside the web app path: {url!r}")
    raw_path = parts.path
    if (
        "\\" in raw_path
        or any(segment in (".", "..") for segment in raw_path.split("/"))
        or re.search(r"%(?:2e|2f|5c)", raw_path, flags=re.I)
    ):
        raise IntegrityError(f"refusing upstream URL with encoded or dot path segments: {url!r}")
    if parts.fragment:
        raise IntegrityError(f"refusing upstream URL with a fragment: {url!r}")
    return url


def validate_manifest_entries(entries: object) -> list[dict]:
    """Validate the FILES array parsed from sw.js and return it normalised."""
    if not isinstance(entries, list) or len(entries) < 2:
        raise IntegrityError("sw.js FILES must be a non-empty array with the HTML entry")
    if len(entries) > MAX_UPSTREAM_FILES:
        raise IntegrityError(f"sw.js FILES has too many entries ({len(entries)})")
    seen: set[str] = set()
    out: list[dict] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256", "type"}:
            raise IntegrityError(f"sw.js FILES[{i}] has unexpected keys")
        path = validate_manifest_path(entry["path"], allow_root=(i == 0))
        if i == 0 and path != "./":
            raise IntegrityError("sw.js FILES[0] must be './'")
        if i > 0 and path == "./":
            raise IntegrityError("sw.js FILES may only contain './' once")
        digest = entry["sha256"]
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise IntegrityError(f"sw.js FILES[{i}] has an invalid sha256")
        kind = entry["type"]
        if not isinstance(kind, str) or kind != type_for(path if path != "./" else "index.html"):
            raise IntegrityError(f"sw.js FILES[{i}] has unexpected type {kind!r} for {path!r}")
        if path in seen:
            raise IntegrityError(f"sw.js FILES repeats {path!r}")
        seen.add(path)
        out.append({"path": path, "sha256": digest, "type": kind})
    paths = [e["path"] for e in out[1:]]
    if paths != sorted(paths):
        raise IntegrityError("sw.js FILES entries after './' must be sorted by path")
    return out


def parse_sw(sw_text: str) -> dict:
    """Parse the stamped sw.js without executing it.

    Returns the version, validated entries, and the un-stamped template reconstructed by exact
    round-trip. The build script is the sole authority on the template; if its quoting or JSON
    formatting changes, this fails instead of guessing.
    """
    if not isinstance(sw_text, str):
        raise IntegrityError("sw.js is not text")
    vm = re.findall(r'^const VERSION = "([^"]+)";$', sw_text, flags=re.M)
    if len(vm) != 1:
        raise IntegrityError("sw.js must contain exactly one VERSION line")
    version = vm[0]
    fm = re.search(r"^const FILES = (\[.*?^\]);$", sw_text, flags=re.M | re.S)
    if not fm:
        raise IntegrityError("sw.js must contain one FILES array")
    try:
        entries = json.loads(fm.group(1))
    except json.JSONDecodeError as exc:
        raise IntegrityError(f"sw.js FILES is not valid JSON: {exc}") from exc
    entries = validate_manifest_entries(entries)
    # Reconstruct the template exactly as scripts/web.sh does: %VERSION% in the VERSION line,
    # %PRECACHE% as the whole JSON array. Round-trip proves the formatting is the upstream one.
    version_line = f'const VERSION = "{version}";'
    files_block = fm.group(0)
    template = sw_text.replace(version_line, 'const VERSION = "%VERSION%";', 1)
    template = template.replace(files_block, "const FILES = %PRECACHE%;", 1)
    if template.count("%VERSION%") != 1 or template.count("%PRECACHE%") != 1:
        raise IntegrityError("sw.js template placeholders are ambiguous")
    roundtrip = template.replace("%VERSION%", version).replace("%PRECACHE%", json.dumps(entries, indent=2))
    if roundtrip != sw_text:
        raise IntegrityError("sw.js was not generated with the expected JSON formatting")
    return {"version": version, "entries": entries, "template": template}


def extract_meta(index_text: str, name: str) -> str:
    matches = re.findall(rf'<meta name="{re.escape(name)}" content="([^"]*)">', index_text)
    if len(matches) != 1:
        raise IntegrityError(f"index.html must contain exactly one {name!r} meta tag")
    return matches[0]


def check_build_id(build_id: str) -> tuple[str, str]:
    match = BUILD_ID_RE.match(build_id)
    if not match:
        raise IntegrityError(f"unexpected build ID format: {build_id!r}")
    return match.group(1), match.group(2)


def page_pre_version(index_text: str, build_id: str) -> str:
    if index_text.count(build_id) != 1:
        raise IntegrityError("build ID must occur exactly once in index.html")
    return index_text.replace(build_id, "%VERSION%", 1)


def compute_build_id(template: str, page_pre: str, files: list[tuple[str, str]], app_version: str) -> str:
    """Reproduce scripts/web.sh's build ID: SHA-256(worker template + NUL + pre-version page +
    for each sorted file: NUL + path + NUL + sha256), first 12 hex chars, prefixed by app version.
    """
    if [p for p, _ in files] != sorted(p for p, _ in files):
        raise IntegrityError("files passed to compute_build_id must be sorted by path")
    whole = hashlib.sha256(template.encode("utf-8") + b"\0" + page_pre.encode("utf-8"))
    for path, digest in files:
        whole.update(f"\0{path}\0{digest}".encode("utf-8"))
    return f"{app_version}+{whole.hexdigest()[:12]}"


def verify_upstream_build(index_text: str, sw_text: str) -> dict:
    """Check the published index/sw pair against the upstream generation rule, without running JS."""
    parsed = parse_sw(sw_text)
    build_id = parsed["version"]
    app_version, _ = check_build_id(build_id)
    if parsed["entries"][0]["sha256"] != sha256_bytes(index_text.encode("utf-8")):
        raise IntegrityError("index.html does not match the FILES ./ SHA-256 entry")
    meta_version = extract_meta(index_text, "build-version")
    if meta_version != build_id:
        raise IntegrityError("index.html build-version does not match sw.js VERSION")
    page_pre = page_pre_version(index_text, build_id)
    files = [(e["path"], e["sha256"]) for e in parsed["entries"][1:]]
    computed = compute_build_id(parsed["template"], page_pre, files, app_version)
    if computed != build_id:
        raise IntegrityError(f"upstream build ID does not match its files: got {computed}, declared {build_id}")
    wasm_path = extract_meta(index_text, "wasm-path")
    if not wasm_path.startswith("./"):
        raise IntegrityError("index.html wasm-path is not relative")
    rel_wasm = wasm_path[2:]
    expected_wasm_digest = rel_wasm.split("/")[1] if rel_wasm.startswith("wasm/") else ""
    if not SHA256_RE.match(expected_wasm_digest) or not rel_wasm.endswith("/app_bg.wasm"):
        raise IntegrityError("index.html wasm-path is not content-addressed as wasm/<sha256>/app_bg.wasm")
    by_path = {e["path"]: e for e in parsed["entries"]}
    if rel_wasm not in by_path or by_path[rel_wasm]["sha256"] != expected_wasm_digest:
        raise IntegrityError("the wasm entry in sw.js does not match the wasm-path digest")
    wasm_bytes = extract_meta(index_text, "wasm-bytes")
    if not wasm_bytes.isdigit() or int(wasm_bytes) <= 0:
        raise IntegrityError("index.html wasm-bytes is not a positive integer")
    return {
        "build_id": build_id,
        "app_version": app_version,
        "entries": parsed["entries"],
        "template": parsed["template"],
        "page_pre": page_pre,
        "wasm_path": rel_wasm,
        "wasm_sha256": expected_wasm_digest,
        "wasm_bytes": int(wasm_bytes),
    }


def manifest_digest(entries: list[dict]) -> str:
    h = hashlib.sha256()
    for entry in entries:
        h.update(f"{entry['path']}\t{entry['sha256']}\t{entry['type']}\n".encode("utf-8"))
    return h.hexdigest()


def extras_digest(extras: list[dict]) -> str:
    h = hashlib.sha256()
    for extra in sorted(extras, key=lambda x: x["path"]):
        h.update(f"{extra['path']}\0{extra['sha256']}\0{extra['type']}\n".encode("utf-8"))
    return h.hexdigest()


def is_served_asset(path: str) -> bool:
    """Darkline scripts/web.sh's `served` predicate plus our local metadata files."""
    if path in RESERVED_MANIFEST_PATHS or path == ".nojekyll":
        return False
    parts = path.split("/")
    if any(part.startswith(".") for part in parts):
        return False
    if parts[0] in EXCLUDED_FIRST_PARTS or path.endswith(EXCLUDED_SUFFIXES):
        return False
    return True


def served_files(site_dir: Path) -> list[dict]:
    """Every file the SW precache should contain, in the upstream order, with SHA-256 and type."""
    site_dir = Path(site_dir)
    found: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(site_dir):
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.is_symlink():
                raise IntegrityError(f"symlink not allowed in site: {full.relative_to(site_dir)}")
            rel = full.relative_to(site_dir).as_posix()
            if not full.is_file():
                raise IntegrityError(f"non-regular file in site: {rel}")
            if not is_served_asset(rel):
                continue
            validate_manifest_path(rel)
            found.append({"path": rel, "sha256": sha256_file(full), "type": type_for(rel)})
    found.sort(key=lambda e: e["path"])
    return found


def all_site_files(site_dir: Path) -> list[str]:
    """All regular files in a site tree, as sorted POSIX relative paths; rejects symlinks."""
    site_dir = Path(site_dir)
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(site_dir):
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                raise IntegrityError(f"non-regular file in site: {full}")
            out.append(full.relative_to(site_dir).as_posix())
    return sorted(out)


def artifact_digest_from_hashes(hashes: dict[str, str]) -> str:
    """Digest a complete artifact from its relative-path -> SHA-256 map.

    `version.json` carries the digest and is therefore excluded from its own input. Both static
    verification (from disk) and live verification (from fetched bytes) use this one rule.
    """
    if not isinstance(hashes, dict) or not hashes:
        raise IntegrityError("artifact digest needs a non-empty path/hash map")
    for rel, digest in hashes.items():
        if not isinstance(rel, str) or not rel or not isinstance(digest, str) or not SHA256_RE.match(digest):
            raise IntegrityError("invalid path/hash pair for artifact digest")
    h = hashlib.sha256()
    for rel in sorted(hashes):
        digest = hashes[rel]
        if rel == "version.json":
            raise IntegrityError("version.json must not be part of artifact_digest")
        h.update(rel.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n")
    return h.hexdigest()


def artifact_digest(site_dir: Path, *, exclude: frozenset[str] = frozenset({"version.json"})) -> str:
    """Digest of the whole deployed tree, excluding the record that carries it (version.json)."""
    site_dir = Path(site_dir)
    hashes = {
        rel: sha256_file(site_dir / rel)
        for rel in all_site_files(site_dir)
        if rel not in exclude
    }
    return artifact_digest_from_hashes(hashes)


def adapter_fingerprint(repo_root: Path) -> str:
    """Content fingerprint of the local adaptation. Changes here trigger a rebuild even when the
    upstream build did not move (the workflow compares it with the deployed version.json)."""
    repo_root = Path(repo_root)
    h = hashlib.sha256()
    for rel in ("patches/remote-pdf.js", "scripts/patch.py", "scripts/core.py"):
        p = repo_root / rel
        if not p.is_file():
            raise IntegrityError(f"adapter source missing: {rel}")
        h.update(rel.encode("utf-8") + b"\0" + sha256_file(p).encode("ascii") + b"\n")
    return h.hexdigest()


def adapter_info(repo_root: Path) -> dict:
    return {"version": ADAPTER_VERSION, "fingerprint": adapter_fingerprint(repo_root)}


def stamp_page(index_text: str, build_id: str, old_build_id: str) -> str:
    if index_text.count(old_build_id) != 1:
        raise IntegrityError("old build ID must occur exactly once in index.html")
    return index_text.replace(old_build_id, html.escape(build_id, quote=True), 1)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IntegrityError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise IntegrityError(f"expected a JSON object in {path}")
    return data


def write_json(path: Path, data: dict) -> None:
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
