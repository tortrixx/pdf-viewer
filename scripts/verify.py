#!/usr/bin/env python3
"""Static and live verification for pdf-viewer.

  verify.py --site DIR [--repo-root DIR]
      Verify a complete built site: version record, upstream build rule, SW manifest, every hash,
      HTML references, manifest scope, SRI, OCR runtime provenance and GitHub Pages size limits.
  verify.py live --site-url URL --expected-build ID --expected-artifact-digest SHA256
                 [--wait-seconds N] [--interval S]
      Poll the deployed Pages site until the expected build ID and full artifact digest are
      served, then fetch the complete live tree (SW precache, sw.js, OCR runtime and .nojekyll),
      verify every file against the live version.json and recompute the full artifact digest.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import core
from core import IntegrityError

USER_AGENT = "pdf-viewer-verify/1"


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise IntegrityError(message)


def verify_static(site: Path, repo_root: Path | None = None) -> dict:
    site = Path(site)
    _expect(site.is_dir(), f"site directory does not exist: {site}")
    files = core.all_site_files(site)
    total_bytes = 0
    for rel in files:
        size = (site / rel).stat().st_size
        _expect(size <= core.MAX_ARTIFACT_FILE_BYTES, f"{rel} is {size} bytes, over the 100 MB per-file Pages limit")
        total_bytes += size
    _expect(total_bytes <= core.MAX_ARTIFACT_BYTES, f"artifact is {total_bytes} bytes, over the 1 GB GitHub Pages limit")

    version = core.read_json(site / "version.json")
    _expect(version.get("schema") == 1, "version.json schema must be 1")
    _expect(version.get("project") == core.PROJECT, "version.json project mismatch")
    _expect(version.get("unofficial") is True, "version.json must mark the project unofficial")
    build_id = version.get("build_id")
    _expect(isinstance(build_id, str), "version.json build_id missing")
    app_version, _ = core.check_build_id(build_id)
    _expect(version.get("app_version") == app_version, "version.json app_version differs from build_id")
    upstream = version.get("upstream") or {}
    integrity = version.get("integrity") or {}
    adapter = version.get("adapter") or {}
    _expect(upstream.get("origin") == core.UPSTREAM_BASE, "version.json upstream.origin is not the pinned production URL")
    up_build = upstream.get("build_id")
    _expect(isinstance(up_build, str) and core.check_build_id(up_build)[0] == app_version, "upstream.build_id is invalid")
    _expect(isinstance(adapter.get("version"), str) and adapter["version"], "adapter.version missing")
    _expect(isinstance(adapter.get("fingerprint"), str) and core.SHA256_RE.match(adapter["fingerprint"]), "adapter.fingerprint invalid")
    if repo_root is not None:
        current = core.adapter_info(Path(repo_root))
        _expect(adapter["version"] == current["version"], "adapter.version differs from this checkout")
        _expect(adapter["fingerprint"] == current["fingerprint"], "adapter fingerprint differs from this checkout")

    # Stable identity of what was upstream: wasm and app.data must be byte-identical.
    index_bytes = (site / "index.html").read_bytes()
    _expect(core.sha256_bytes(index_bytes) == integrity.get("index_sha256"), "index.html does not match version.json")
    index_text = index_bytes.decode("utf-8")
    _expect(core.extract_meta(index_text, "build-version") == build_id, "index.html build-version is not the local build ID")
    _expect(core.extract_meta(index_text, "google-client-id") == "", "google-client-id must be empty: Drive is disabled on this origin")
    wasm_path = core.extract_meta(index_text, "wasm-path")
    _expect(wasm_path.startswith("./"), "wasm-path must be relative")
    wasm_rel = wasm_path[2:]
    _expect(wasm_rel == upstream.get("wasm_path"), "wasm path is not the upstream content-addressed path")
    _expect(wasm_rel in files, "wasm path must name a regular file in the site")
    wasm_file = site / wasm_rel
    _expect(wasm_file.is_file(), f"wasm file missing: {wasm_rel}")
    wasm_bytes = wasm_file.read_bytes()
    wasm_sha = core.sha256_bytes(wasm_bytes)
    _expect(wasm_bytes[:4] == b"\x00asm", "app_bg.wasm is not a WebAssembly module")
    _expect(wasm_sha == upstream.get("wasm_sha256"), "wasm bytes are not the upstream wasm")
    _expect(wasm_rel == f"wasm/{wasm_sha}/app_bg.wasm", "wasm path is not content-addressed by its actual SHA-256")
    _expect(str(len(wasm_bytes)) == core.extract_meta(index_text, "wasm-bytes"), "wasm-bytes meta does not match the wasm file")
    app_data = (site / "app.data").read_bytes()
    _expect(core.sha256_bytes(app_data) == upstream.get("app_data_sha256"), "app.data differs from upstream")
    app_js = (site / "app.js").read_text(encoding="utf-8")
    sri = re.findall(r"integrity: 'sha256-([A-Za-z0-9+/=]+)'", app_js)
    _expect(len(sri) == 1, "app.js must carry exactly one app.data SRI hash")
    _expect(
        base64.b64encode(hashlib.sha256(app_data).digest()).decode("ascii") == sri[0],
        "app.js app.data SRI does not match app.data",
    )
    _expect("new URL('./app.data', import.meta.url)" in app_js, "app.js does not load app.data beside itself")

    # Service-Worker manifest and re-stamped build ID.
    sw_bytes = (site / "sw.js").read_bytes()
    sw_text = sw_bytes.decode("utf-8")
    _expect(core.sha256_bytes(sw_bytes) == integrity.get("sw_sha256"), "sw.js does not match version.json")
    parsed = core.verify_upstream_build(index_text, sw_text)
    _expect(parsed["build_id"] == build_id, "sw.js/index.html build ID mismatch")
    _expect(parsed["app_version"] == app_version, "sw.js app version mismatch")
    entries = parsed["entries"]
    _expect(len(entries) == integrity.get("manifest_count"), "manifest_count mismatch")
    _expect(core.manifest_digest(entries) == integrity.get("manifest_sha256"), "FILES digest does not match version.json")
    # The upstream precache manifest is recorded in version.json; re-prove independently that the
    # only precache changes are the two adapted files plus the new adapter module.
    _expect(isinstance(upstream.get("index_sha256"), str) and core.SHA256_RE.match(upstream["index_sha256"]), "upstream.index_sha256 missing/invalid")
    _expect(isinstance(upstream.get("sw_sha256"), str) and core.SHA256_RE.match(upstream["sw_sha256"]), "upstream.sw_sha256 missing/invalid")
    _expect(isinstance(upstream.get("manifest_sha256"), str) and core.SHA256_RE.match(upstream["manifest_sha256"]), "upstream.manifest_sha256 missing/invalid")
    upstream_precache = core.validate_manifest_entries(upstream.get("precache"))
    _expect(len(upstream_precache) == upstream.get("manifest_count"), "upstream precache count mismatch")
    _expect(core.manifest_digest(upstream_precache) == upstream.get("manifest_sha256"), "upstream precache digest mismatch")
    _expect(upstream_precache[0]["sha256"] == upstream.get("index_sha256"), "upstream precache ./ hash does not match upstream index hash")
    old_map = {e["path"]: e["sha256"] for e in upstream_precache[1:]}
    new_map = {e["path"]: e["sha256"] for e in entries[1:]}
    _expect(set(new_map) - set(old_map) == {"remote-pdf.js"}, f"unexpected added precache files: {sorted(set(new_map) - set(old_map))}")
    _expect(set(old_map) - set(new_map) == set(), f"missing upstream precache files: {sorted(set(old_map) - set(new_map))}")
    for path, old_hash in old_map.items():
        if path in ("pwa.js", "drive.js"):
            _expect(new_map[path] != old_hash, f"{path} was expected to be adapted but matches upstream")
        else:
            _expect(new_map[path] == old_hash, f"unexpected content change vs upstream precache: {path}")
    expected_files = core.served_files(site)
    expected_by_path = {e["path"]: e for e in expected_files}
    _expect(entries[0] == {"path": "./", "sha256": core.sha256_bytes(index_bytes), "type": core.type_for("index.html")}, "FILES[0] is not the current index.html")
    _expect(entries[1:] == expected_files, "sw.js FILES does not exactly match the served files on disk")
    _expect("remote-pdf.js" in expected_by_path, "remote-pdf.js is not in the SW precache")
    _expect("drive.js" in expected_by_path and "pwa.js" in expected_by_path, "pwa.js/drive.js missing from SW precache")
    for path in ("sw.js", "version.json", ".nojekyll", "index.html"):
        _expect(path not in expected_by_path, f"{path} must not be in FILES")
    for path in expected_by_path:
        if path.endswith(".wasm"):
            with (site / path).open("rb") as module:
                _expect(module.read(4) == b"\x00asm", f"{path} is not a WebAssembly module")
    _expect("const PREFIX = `reader-app:${scope.pathname}:`;" in sw_text, "SW cache prefix no longer has the per-scope namespace")
    _expect("key.startsWith(PREFIX) && key !== CACHE" in sw_text, "SW cache cleanup no longer deletes only its own old builds")
    _expect("file.sha256" in sw_text and "crypto.subtle.digest(\"SHA-256\"" in sw_text, "SW SHA-256 verification appears removed")
    _expect("SKIP_WAITING" in sw_text and "GET_VERSION" in sw_text, "SW update messages missing")

    # PWA bridge, adapter markers and degradation patches.
    pwa = (site / "pwa.js").read_text(encoding="utf-8")
    _expect("launch(name, bytes) {" in pwa and "launched.push([name, bytes]);" in pwa, "pwa.js launch bridge is missing")
    _expect("takeLaunched: () => launched.splice(0)" in pwa, "pwa.js takeLaunched missing")
    _expect("launchQueue" in pwa and 'register("./sw.js", { scope: "./", updateViaCache: "none" })' in pwa, "pwa.js launchQueue/SW registration changed")
    drive = (site / "drive.js").read_text(encoding="utf-8")
    _expect("OFFICIAL_HOSTS.has(location.hostname)" in drive, "drive.js OAuth host gate missing")
    _expect("DRIVE_DISABLED" in drive and "if (!clientId()) return Promise.reject" in drive, "drive.js degradation guards missing")
    _expect('return CLIENTS[location.hostname] ?? CLIENT;' not in drive, "drive.js still falls back to Anomaly's client on arbitrary hosts")
    remote = (site / "remote-pdf.js").read_text(encoding="utf-8")
    for marker in ('redirect: "error"', 'credentials: "omit"', 'cache: "no-store"', "MAX_FILE_BYTES", "PDF_HEADER", "bridge.launch"):
        _expect(marker in remote, f"remote-pdf.js is missing expected marker: {marker}")

    # index.html references: all local assets relative and present; only the upstream privacy link is external.
    refs = re.findall(r'(?:src|href)="([^"]+)"', index_text)
    local_refs = []
    external_refs = []
    for ref in refs:
        if ref.startswith("data:"):
            continue
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", ref):
            external_refs.append(ref)
        elif ref.startswith("/") or ref.startswith("//"):
            raise IntegrityError(f"index.html has an absolute/root-relative asset reference: {ref}")
        else:
            local_refs.append(ref)
    privacy = ["https://anoma.ly/darkline/privacy/"]
    notices = "https://github.com/tortrixx/pdf-viewer/blob/main/THIRD_PARTY_NOTICES.md"
    # Historical rollback archives predate the source link.
    allowed = [privacy + [notices]] if repo_root is not None else [privacy, privacy + [notices]]
    _expect(external_refs in allowed, f"unexpected external references in index.html: {external_refs}")
    for ref in local_refs:
        clean = ref.split("#", 1)[0].split("?", 1)[0]
        target = (site / clean).resolve()
        _expect(target.is_relative_to(site.resolve()), f"index.html reference escapes the site: {ref}")
        _expect(target.is_file(), f"index.html references a missing local file: {ref}")
    _expect(index_text.count('src="./remote-pdf.js"') == 1, "remote-pdf.js script must be included exactly once")
    _expect(index_text.index('src="./pwa.js"') < index_text.index('src="./remote-pdf.js"') < index_text.index('src="./boot.js"'), "module script order must be pwa.js, remote-pdf.js, boot.js")
    _expect("This is an unofficial self-hosted copy of Darkline. Google Drive is disabled." in index_text, "self-hosted notice text missing")
    _expect("Google Drive is optional" not in index_text, "obsolete Google Drive optional notice remains")

    # Manifest: relative scope/start_url/id, local icons.
    manifest = json.loads((site / "manifest.webmanifest").read_text(encoding="utf-8"))
    for key in ("id", "start_url", "scope"):
        _expect(manifest.get(key) == "./", f"manifest {key} must remain './' for subpath hosting")
    for icon in manifest.get("icons", []):
        src = icon.get("src", "")
        _expect(not src.startswith("/") and not src.startswith("http") and ".." not in src.split("/"), f"unsafe manifest icon src: {src}")
        _expect((site / src).is_file(), f"manifest icon missing: {src}")
    for handler in manifest.get("file_handlers", []):
        _expect(handler.get("action") == "./", "manifest file_handlers.action must stay relative")

    # OCR runtime: not precached, recorded separately; adapted model base and no external release URL.
    final_extras = integrity.get("extras") or []
    _expect(len(final_extras) == len(core.EXTRA_RESOURCES), "unexpected OCR extras count")
    _expect([e["path"] for e in sorted(final_extras, key=lambda e: e["path"])] == sorted(core.EXTRA_RESOURCES), "OCR extras list mismatch")
    _expect(core.extras_digest(final_extras) == integrity.get("extras_sha256"), "extras digest mismatch")
    upstream_extras = {e["path"]: e["sha256"] for e in upstream.get("extras", [])}
    _expect(core.extras_digest(upstream.get("extras", [])) == upstream.get("extras_sha256"), "upstream extras digest mismatch")
    for extra in final_extras:
        path = core.validate_site_path(extra["path"])
        file = site / path
        _expect(file.is_file(), f"OCR runtime file missing: {path}")
        actual = core.sha256_file(file)
        _expect(actual == extra["sha256"], f"OCR runtime hash mismatch: {path}")
        _expect(extra["type"] == core.type_for(path), f"OCR runtime type mismatch: {path}")
        _expect(extra.get("upstream_manifest") is False, f"OCR runtime must not claim upstream SW certification: {path}")
        _expect(upstream_extras.get(path) == extra.get("upstream_sha256"), f"OCR upstream hash record mismatch: {path}")
        if path != "ocr/ocr-storage.js":
            _expect(actual == extra.get("upstream_sha256"), f"unexpected OCR runtime change: {path}")
        else:
            _expect(actual != extra.get("upstream_sha256") and extra.get("adapted") is True, "ocr-storage.js must record its adaptation")
        if path.endswith(".wasm"):
            _expect(file.read_bytes()[:4] == b"\x00asm", f"OCR wasm is not a WebAssembly module: {path}")
    paths = set(files)
    expected_all = {"index.html", "sw.js", "version.json", ".nojekyll"} | {e["path"] for e in entries[1:]} | set(core.EXTRA_RESOURCES)
    _expect(paths == expected_all, f"site tree has unexpected or missing files: extra={sorted(paths - expected_all)}, missing={sorted(expected_all - paths)}")
    ocr_storage = (site / "ocr/ocr-storage.js").read_text(encoding="utf-8")
    _expect('DEFAULT_MODEL_BASE = new URL("../models/", import.meta.url).href;' in ocr_storage, "OCR model base is not same-origin")
    _expect("anoma.ly/release" not in ocr_storage, "OCR runtime still points at Anomaly's release service")

    actual_digest = core.artifact_digest(site)
    _expect(actual_digest == integrity.get("artifact_digest"), "version.json artifact_digest does not match the tree")

    return {
        "ok": True,
        "build_id": build_id,
        "app_version": app_version,
        "upstream_build_id": up_build,
        "adapter_version": adapter["version"],
        "adapter_fingerprint": adapter["fingerprint"],
        "files": len(files),
        "precache_entries": len(entries),
        "extras": len(final_extras),
        "bytes": total_bytes,
        "mib": round(total_bytes / (1024 * 1024), 2),
        "artifact_digest": actual_digest,
        "release": (upstream.get("release") or {}).get("status"),
        "wasm_sha256": wasm_sha,
        "app_data_sha256": core.sha256_bytes(app_data),
    }


def _append_q(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    query = parts.query + ("&" if parts.query else "") + f"{key}={quote(value)}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _public_get(url: str, origin: str, max_bytes: int, *, attempts: int = 3) -> bytes:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise IntegrityError(f"unsupported public URL: {url!r}")
    if f"{parts.scheme}://{parts.netloc}" != origin:
        raise IntegrityError(f"URL escaped the expected origin: {url!r}")
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(request, timeout=45) as response:
                final = urlsplit(response.geturl())
                if f"{final.scheme}://{final.netloc}" != origin:
                    raise IntegrityError(f"{url} redirected off-origin to {response.geturl()}")
                if response.status != 200:
                    raise IntegrityError(f"{url}: HTTP {response.status}")
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise IntegrityError(f"{url}: response is over {max_bytes} bytes")
                return data
        except Exception as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(1 + attempt)
    raise IntegrityError(f"could not fetch {url}: {last}")


def _site_origin(site_url: str) -> tuple[str, str]:
    if not site_url.endswith("/"):
        site_url += "/"
    parts = urlsplit(site_url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise IntegrityError(f"invalid site URL: {site_url!r}")
    return site_url, f"{parts.scheme}://{parts.netloc}"


def _expected_values(expected_build: str, expected_artifact_digest: str) -> None:
    core.check_build_id(expected_build)
    if not isinstance(expected_artifact_digest, str) or not core.SHA256_RE.match(expected_artifact_digest):
        raise IntegrityError(f"invalid expected artifact digest: {expected_artifact_digest!r}")


def verify_live_once(site_url: str, expected_build: str, expected_artifact_digest: str) -> dict:
    _expected_values(expected_build, expected_artifact_digest)
    site_url, origin = _site_origin(site_url)
    nonce = str(int(time.time() * 1000))
    version_raw = _public_get(_append_q(urljoin(site_url, "version.json"), "t", nonce), origin, 4 * 1024 * 1024)
    version = json.loads(version_raw.decode("utf-8"))
    if not isinstance(version, dict) or version.get("project") != core.PROJECT or version.get("schema") != 1:
        raise IntegrityError("live version.json is not a pdf-viewer record")
    if version.get("build_id") != expected_build:
        raise IntegrityError(f"live build is {version.get('build_id')!r}, expected {expected_build!r}")
    integrity = version.get("integrity") or {}
    if integrity.get("artifact_digest") != expected_artifact_digest:
        raise IntegrityError(
            f"live artifact digest is {integrity.get('artifact_digest')!r}, "
            f"expected candidate digest {expected_artifact_digest!r}"
        )
    index_bytes = _public_get(_append_q(site_url, "t", nonce), origin, 4 * 1024 * 1024)
    sw_bytes = _public_get(_append_q(urljoin(site_url, "sw.js"), "t", nonce), origin, 4 * 1024 * 1024)
    if core.sha256_bytes(index_bytes) != integrity.get("index_sha256"):
        raise IntegrityError("live index.html SHA-256 does not match version.json")
    if core.sha256_bytes(sw_bytes) != integrity.get("sw_sha256"):
        raise IntegrityError("live sw.js SHA-256 does not match version.json")
    index_text = index_bytes.decode("utf-8")
    if core.extract_meta(index_text, "build-version") != expected_build:
        raise IntegrityError("live index.html build-version does not match expected build")
    parsed = core.verify_upstream_build(index_text, sw_bytes.decode("utf-8"))
    entries = parsed["entries"]
    if parsed["build_id"] != expected_build:
        raise IntegrityError("live build ID does not match its files")
    if core.manifest_digest(entries) != integrity.get("manifest_sha256") or len(entries) != integrity.get("manifest_count"):
        raise IntegrityError("live sw.js manifest does not match version.json")

    live_hashes = {
        "index.html": core.sha256_bytes(index_bytes),
        "sw.js": core.sha256_bytes(sw_bytes),
    }

    def fetch_entry(entry: dict) -> tuple[str, int, str]:
        path = entry["path"]
        if path == "./":
            return path, len(index_bytes), live_hashes["index.html"]
        url = _append_q(urljoin(site_url, quote(path, safe="/")), "t", nonce)
        data = _public_get(url, origin, core.MAX_ARTIFACT_FILE_BYTES)
        actual = core.sha256_bytes(data)
        if actual != entry["sha256"]:
            raise IntegrityError(f"live file hash mismatch: {path}")
        if path.endswith(".wasm") and data[:4] != b"\x00asm":
            raise IntegrityError(f"live {path} is not WebAssembly")
        return path, len(data), actual

    with ThreadPoolExecutor(max_workers=8) as pool:
        sizes: dict[str, int] = {}
        for path, size, digest in pool.map(fetch_entry, entries):
            sizes[path] = size
            if path != "./":
                live_hashes[path] = digest
    total = sum(sizes.values()) + len(sw_bytes)

    raw_extras = integrity.get("extras")
    if not isinstance(raw_extras, list) or len(raw_extras) != len(core.EXTRA_RESOURCES):
        raise IntegrityError("live version.json does not list exactly the expected OCR runtime files")
    extras: list[dict] = []
    for extra in raw_extras:
        if not isinstance(extra, dict):
            raise IntegrityError("live OCR runtime record is malformed")
        path = core.validate_site_path(extra.get("path"))
        if extra.get("type") != core.type_for(path):
            raise IntegrityError(f"live OCR runtime type mismatch: {path}")
        if not isinstance(extra.get("sha256"), str) or not core.SHA256_RE.match(extra["sha256"]):
            raise IntegrityError(f"live OCR runtime hash is malformed: {path}")
        extras.append(extra)
    if sorted(extra["path"] for extra in extras) != sorted(core.EXTRA_RESOURCES):
        raise IntegrityError("live version.json OCR runtime paths do not match the expected on-demand files")
    if core.extras_digest(extras) != integrity.get("extras_sha256"):
        raise IntegrityError("live OCR runtime digest does not match version.json")
    for extra in extras:
        path = extra["path"]
        data = _public_get(_append_q(urljoin(site_url, quote(path, safe="/")), "t", nonce), origin, core.MAX_ARTIFACT_FILE_BYTES)
        actual = core.sha256_bytes(data)
        if actual != extra["sha256"]:
            raise IntegrityError(f"live OCR runtime hash mismatch: {path}")
        live_hashes[path] = actual
        total += len(data)

    # `.nojekyll` is not in the SW manifest but is part of the statically verified artifact.
    nojekyll = _public_get(_append_q(urljoin(site_url, ".nojekyll"), "t", nonce), origin, 1024)
    live_hashes[".nojekyll"] = core.sha256_bytes(nojekyll)
    total += len(nojekyll)
    if total > core.MAX_ARTIFACT_BYTES:
        raise IntegrityError("live verified content exceeds the GitHub Pages size limit")

    live_digest = core.artifact_digest_from_hashes(live_hashes)
    if live_digest != expected_artifact_digest:
        raise IntegrityError(
            f"live fetched tree digest {live_digest} does not match expected candidate digest "
            f"{expected_artifact_digest}"
        )
    upstream = version.get("upstream") or {}
    wasm_rel = parsed["wasm_path"]
    if sizes.get(wasm_rel) != upstream.get("wasm_bytes"):
        raise IntegrityError("live app_bg.wasm size does not match the recorded upstream wasm-bytes")
    if sizes.get("app.data") is None:
        raise IntegrityError("live app.data was not verified")
    return {
        "ok": True,
        "site_url": site_url,
        "build_id": expected_build,
        "upstream_build_id": upstream.get("build_id"),
        "files_verified": len(live_hashes),
        "bytes_verified": total,
        "mib": round(total / (1024 * 1024), 2),
        "artifact_digest": live_digest,
    }


def verify_live(
    site_url: str,
    expected_build: str,
    expected_artifact_digest: str,
    *,
    wait_seconds: int = 180,
    interval: int = 10,
) -> dict:
    _expected_values(expected_build, expected_artifact_digest)
    deadline = time.monotonic() + wait_seconds
    last: Exception | None = None
    while True:
        try:
            return verify_live_once(site_url, expected_build, expected_artifact_digest)
        except Exception as exc:
            last = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IntegrityError(f"live verification did not pass within {wait_seconds}s: {last}") from last
            time.sleep(min(interval, remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    p_static = sub.add_parser("static", help="verify a built site directory (default when --site is used)")
    p_static.add_argument("--site", required=True, type=Path)
    p_static.add_argument("--repo-root", type=Path)
    # Convenience: `verify.py --site DIR` without the subcommand.
    parser.add_argument("--site", dest="plain_site", type=Path)
    parser.add_argument("--repo-root", dest="plain_repo_root", type=Path)
    p_live = sub.add_parser("live", help="verify the live GitHub Pages deployment")
    p_live.add_argument("--site-url", default=core.DEFAULT_SITE_URL)
    p_live.add_argument("--expected-build", required=True)
    p_live.add_argument("--expected-artifact-digest", required=True)
    p_live.add_argument("--wait-seconds", type=int, default=180)
    p_live.add_argument("--interval", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        if args.command == "live":
            result = verify_live(
                args.site_url,
                args.expected_build,
                args.expected_artifact_digest,
                wait_seconds=args.wait_seconds,
                interval=args.interval,
            )
        elif args.command == "static":
            result = verify_static(args.site, args.repo_root)
        elif args.plain_site is not None:
            result = verify_static(args.plain_site, args.plain_repo_root)
        else:
            parser.error("choose 'static' (or --site DIR) or 'live'")
        print(json.dumps(result, indent=2))
        return 0
    except IntegrityError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
