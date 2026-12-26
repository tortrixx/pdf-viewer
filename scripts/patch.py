#!/usr/bin/env python3
"""Apply pdf-viewer's small adaptation to a verified Darkline web build and re-stamp integrity.

Inputs are the untouched sync tree (raw/) and its upstream.json provenance. The input is never
modified. The output is a complete site tree ready for static verification and the browser tests.
Every textual hunk requires exactly one match; an upstream change fails loudly instead of silently
producing a broken build. Only the files listed in ADAPTER_META (plus version.json) change.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import core
from core import IntegrityError


class PatchError(IntegrityError):
    """An adaptation anchor did not match the expected upstream code exactly once."""


ADAPTER_VERSION = core.ADAPTER_VERSION

# --- pwa.js: expose a queue-add for the adapter. No existing behaviour is changed. -------------
PWA_OLD = """  /** The files the app was opened with since the last call, as [name, bytes] pairs. */
  takeLaunched: () => launched.splice(0),
};"""

PWA_NEW = """  /** The files the app was opened with since the last call, as [name, bytes] pairs. */
  takeLaunched: () => launched.splice(0),
  /** pdf-viewer's ?file= adapter (remote-pdf.js) hands a fetched PDF to the same launched queue
   *  the installed app's launchQueue uses. The desktop and mobile apps both drain it natively. */
  launch(name, bytes) {
    if (typeof name !== "string" || !(bytes instanceof Uint8Array)) return false;
    launched.push([name, bytes]);
    tell();
    return true;
  },
};"""

# --- drive.js: refuse Anomaly's OAuth client on third-party origins before any Google request. ---
DRIVE_CONST_OLD = """const CLIENTS = { "dev.anoma.ly": "587457122772-h3ekje4ag8ks4ks6uocksh5aahvjgnu8.apps.googleusercontent.com" };
const CLIENT = "192833156404-ia7dn3cgnr5iffg1jash54vm7riq14tc.apps.googleusercontent.com";
"""

DRIVE_CONST_NEW = """const CLIENTS = { "dev.anoma.ly": "587457122772-h3ekje4ag8ks4ks6uocksh5aahvjgnu8.apps.googleusercontent.com" };
const CLIENT = "192833156404-ia7dn3cgnr5iffg1jash54vm7riq14tc.apps.googleusercontent.com";
// pdf-viewer: Google's OAuth clients are bound to the origins configured for them. This mirror is
// not an Anomaly origin, so only use the upstream clients on Anomaly's own hosts; elsewhere report
// a clear error instead of asking Google with a client that is not ours.
const OFFICIAL_HOSTS = new Set(["anoma.ly", "www.anoma.ly", "dev.anoma.ly"]);
const DRIVE_DISABLED = "Google Drive is not available in this self-hosted viewer.";
"""

DRIVE_CLIENT_OLD = """  return CLIENTS[location.hostname] ?? CLIENT;
"""

DRIVE_CLIENT_NEW = """  return OFFICIAL_HOSTS.has(location.hostname) ? (CLIENTS[location.hostname] ?? CLIENT) : "";
"""

DRIVE_PREPARE_OLD = """export function prepare(hint) {
  if (hint && user && hint !== user) {
"""

DRIVE_PREPARE_NEW = """export function prepare(hint) {
  if (!clientId()) return Promise.reject(failure("failed", DRIVE_DISABLED));
  if (hint && user && hint !== user) {
"""

DRIVE_OPEN_OLD = """export async function open(id, keys, exported) {
  const file = `${FILES}/${encodeURIComponent(id)}`;
"""

DRIVE_OPEN_NEW = """export async function open(id, keys, exported) {
  if (!clientId()) throw failure("failed", DRIVE_DISABLED);
  const file = `${FILES}/${encodeURIComponent(id)}`;
"""

DRIVE_UPLOAD_OLD = """export async function upload(id, folder, keys, name, bytes) {
  if (id) {
"""

DRIVE_UPLOAD_NEW = """export async function upload(id, folder, keys, name, bytes) {
  if (!clientId()) throw failure("failed", DRIVE_DISABLED);
  if (id) {
"""

DRIVE_SIGNIN_OLD = """export function signIn() {
  const ask = () =>
"""

DRIVE_SIGNIN_NEW = """export function signIn() {
  if (!clientId()) return Promise.reject(failure("failed", DRIVE_DISABLED));
  const ask = () =>
"""

# --- index.html: one extra module (before boot.js), and a truthful self-hosted notice. ---------
INDEX_SCRIPTS_OLD = """<script type="module" src="./pwa.js"></script>
<script type="module" src="./boot.js"></script>
"""

INDEX_SCRIPTS_NEW = """<script type="module" src="./pwa.js"></script>
<script type="module" src="./remote-pdf.js"></script>
<script type="module" src="./boot.js"></script>
"""

NOTICE_OLD = """    <p class="fine">Google Drive is optional. If you connect it, files go straight between this browser and your own Drive. <a href="../privacy/" target="_blank" rel="noopener">Privacy policy</a></p>
"""

NOTICE_NEW = """    <p class="fine">This is an unofficial self-hosted copy of Darkline. Google Drive is disabled. <a href="https://anoma.ly/darkline/privacy/" target="_blank" rel="noopener">Upstream privacy policy</a></p>
"""

# --- OCR runtime: never reach for Anomaly's model service; fail locally if models are absent. ----
OCR_BASE_OLD = 'export const DEFAULT_MODEL_BASE = "https://anoma.ly/release/darkline/files/";\n'

OCR_BASE_NEW = """// pdf-viewer: OCR models are not bundled with this mirror. Resolve them from a same-origin path
// so an OCR request fails locally (404) rather than calling Anomaly's release service. A
// self-hoster may place Apache-2.0 models under /models/<sha256>/<filename>.
export const DEFAULT_MODEL_BASE = new URL("../models/", import.meta.url).href;
"""

ADAPTER_FILES_MODIFIED = ("pwa.js", "drive.js", "index.html", "ocr/ocr-storage.js")
ADAPTER_FILES_ADDED = ("remote-pdf.js", ".nojekyll", "version.json")
EXPECTED_CHANGED_SERVED = frozenset({"pwa.js", "drive.js"})
EXPECTED_ADDED_SERVED = frozenset({"remote-pdf.js"})


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise PatchError(f"incompatible upstream code: {label} anchor matched {count} times (expected exactly 1)")
    return text.replace(old, new, 1)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PatchError(f"cannot read {path} as UTF-8: {exc}") from exc


def _validate_meta(meta: dict) -> None:
    required = {
        "origin", "build_id", "app_version", "index_sha256", "sw_sha256",
        "manifest_sha256", "manifest_count", "extras", "extras_sha256",
        "wasm_sha256", "wasm_path", "wasm_bytes",
    }
    missing = sorted(required - set(meta))
    if missing:
        raise PatchError(f"upstream metadata is missing fields: {', '.join(missing)}")
    if meta["origin"] != core.UPSTREAM_BASE:
        raise PatchError("upstream metadata is not for the pinned production origin")
    core.check_build_id(meta["build_id"])
    if meta["app_version"] != core.check_build_id(meta["build_id"])[0]:
        raise PatchError("upstream app_version does not match build_id")


def validate_raw_tree(site: Path, meta: dict) -> dict:
    """Verify that raw/ is exactly the upstream manifest + sw.js + on-demand OCR runtime."""
    _validate_meta(meta)
    site = Path(site)
    index = site / "index.html"
    sw = site / "sw.js"
    if not index.is_file() or not sw.is_file():
        raise PatchError("raw tree is missing index.html or sw.js")
    index_bytes = index.read_bytes()
    sw_bytes = sw.read_bytes()
    if core.sha256_bytes(index_bytes) != meta["index_sha256"]:
        raise PatchError("raw index.html does not match upstream metadata")
    if core.sha256_bytes(sw_bytes) != meta["sw_sha256"]:
        raise PatchError("raw sw.js does not match upstream metadata")
    parsed = core.verify_upstream_build(index_bytes.decode("utf-8"), sw_bytes.decode("utf-8"))
    if parsed["build_id"] != meta["build_id"]:
        raise PatchError("raw tree build ID does not match upstream metadata")
    if core.extract_meta(index_bytes.decode("utf-8"), "google-client-id") != "":
        raise PatchError(
            "upstream index.html now carries a non-empty google-client-id; "
            "review the self-hosted Drive policy before adapting this build"
        )
    if core.manifest_digest(parsed["entries"]) != meta["manifest_sha256"]:
        raise PatchError("raw tree manifest digest does not match upstream metadata")
    if len(parsed["entries"]) != meta["manifest_count"]:
        raise PatchError("raw tree manifest count does not match upstream metadata")
    if parsed["wasm_path"] != meta["wasm_path"] or parsed["wasm_sha256"] != meta["wasm_sha256"]:
        raise PatchError("raw tree wasm identity does not match upstream metadata")
    expected: dict[str, str] = {"sw.js": meta["sw_sha256"]}
    for entry in parsed["entries"]:
        rel = "index.html" if entry["path"] == "./" else entry["path"]
        p = site / rel
        if p.is_symlink() or not p.is_file():
            raise PatchError(f"raw tree is missing manifest file {rel}")
        actual = core.sha256_file(p)
        if actual != entry["sha256"]:
            raise PatchError(f"raw tree hash mismatch for {rel}")
        expected[rel] = actual
    wasm_file = site / parsed["wasm_path"]
    if not wasm_file.is_file():
        raise PatchError("raw tree is missing the content-addressed wasm")
    if wasm_file.stat().st_size != parsed["wasm_bytes"]:
        raise PatchError("raw wasm size does not match index.html wasm-bytes")
    if core.sha256_file(wasm_file) != meta["wasm_sha256"]:
        raise PatchError("raw wasm hash does not match content-addressed path")
    extras = meta["extras"]
    if not isinstance(extras, list) or core.extras_digest(extras) != meta["extras_sha256"]:
        raise PatchError("raw metadata extras digest is inconsistent")
    expected_extra_paths: set[str] = set()
    for extra in extras:
        path = core.validate_site_path(extra.get("path", ""))
        if not path.startswith("ocr/"):
            raise PatchError(f"unexpected extra resource path: {path}")
        p = site / path
        if p.is_symlink() or not p.is_file():
            raise PatchError(f"raw tree is missing extra resource {path}")
        actual = core.sha256_file(p)
        if actual != extra.get("sha256"):
            raise PatchError(f"raw extra resource hash mismatch for {path}")
        if actual in expected_extra_paths:
            raise PatchError("duplicate extra resource")
        expected_extra_paths.add(path)
        expected[path] = actual
    actual_files = set(core.all_site_files(site))
    if actual_files != set(expected):
        unexpected = sorted(actual_files - set(expected))
        missing = sorted(set(expected) - actual_files)
        raise PatchError(f"raw tree file set differs from upstream manifest (unexpected={unexpected}, missing={missing})")
    return parsed


def _apply_patches(site: Path) -> None:
    # pwa.js: only append the launch method to the bridge object.
    pwa = _read_text(site / "pwa.js")
    pwa = replace_once(pwa, PWA_OLD, PWA_NEW, "pwa.js launched queue")
    (site / "pwa.js").write_text(pwa, encoding="utf-8")

    # drive.js: pin OAuth to Anomaly hosts (unless a self-hoster stamps their own client ID) and
    # reject Drive operations locally, before any Google script or network request.
    drive = _read_text(site / "drive.js")
    for old, new, label in (
        (DRIVE_CONST_OLD, DRIVE_CONST_NEW, "drive.js OAuth constants"),
        (DRIVE_CLIENT_OLD, DRIVE_CLIENT_NEW, "drive.js clientId fallback"),
        (DRIVE_PREPARE_OLD, DRIVE_PREPARE_NEW, "drive.js prepare"),
        (DRIVE_OPEN_OLD, DRIVE_OPEN_NEW, "drive.js open"),
        (DRIVE_UPLOAD_OLD, DRIVE_UPLOAD_NEW, "drive.js upload"),
        (DRIVE_SIGNIN_OLD, DRIVE_SIGNIN_NEW, "drive.js signIn"),
    ):
        drive = replace_once(drive, old, new, label)
    (site / "drive.js").write_text(drive, encoding="utf-8")

    # index.html: add the adapter module, and correct the notice/fine-print for this unofficial,
    # Drive-disabled deployment. The build ID is re-stamped after the list of files is computed.
    index = _read_text(site / "index.html")
    index = replace_once(index, INDEX_SCRIPTS_OLD, INDEX_SCRIPTS_NEW, "index.html module scripts")
    index = replace_once(index, NOTICE_OLD, NOTICE_NEW, "index.html self-hosted notice")
    (site / "index.html").write_text(index, encoding="utf-8")

    # OCR runtime: same-origin model base. This file is deliberately NOT in the SW precache; it is
    # verified only by our local integrity list and recorded as adapted in version.json.
    ocr_storage = _read_text(site / "ocr/ocr-storage.js")
    ocr_storage = replace_once(ocr_storage, OCR_BASE_OLD, OCR_BASE_NEW, "ocr-storage.js model base")
    (site / "ocr/ocr-storage.js").write_text(ocr_storage, encoding="utf-8")

    # New files: the adapter itself, .nojekyll (GitHub Pages serves files verbatim) and later
    # version.json. The adapter is copied byte-for-byte from the repo; its fingerprint is in core.
    adapter = (Path(__file__).resolve().parent.parent / "patches" / "remote-pdf.js").read_bytes()
    (site / "remote-pdf.js").write_bytes(adapter)
    (site / ".nojekyll").write_bytes(b"")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def apply_adaptation(site_in: Path, upstream_meta: dict, out: Path, repo_root: Path, *, generated_at: str | None = None) -> dict:
    """Patch a verified raw tree into a complete, re-stamped site tree. Returns version.json."""
    site_in = Path(site_in)
    out = Path(out)
    repo_root = Path(repo_root)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        raise PatchError(f"output directory already exists: {out}")
    parsed = validate_raw_tree(site_in, upstream_meta)
    old_entries = parsed["entries"]
    old_build = parsed["build_id"]
    app_version = parsed["app_version"]

    temp = Path(tempfile.mkdtemp(prefix=f".{out.name}.tmp-", dir=str(out.parent.resolve())))
    try:
        shutil.copytree(site_in, temp, dirs_exist_ok=True, symlinks=False)
        _apply_patches(temp)

        new_index_text = _read_text(temp / "index.html")
        page_pre = core.page_pre_version(new_index_text, old_build)
        template = parsed["template"]
        files = core.served_files(temp)
        old_by_path = {e["path"]: e for e in old_entries[1:]}
        new_by_path = {e["path"]: e for e in files}
        missing = sorted(set(old_by_path) - set(new_by_path))
        added = sorted(set(new_by_path) - set(old_by_path))
        if missing:
            raise PatchError(f"adapted tree lost upstream files: {missing}")
        if set(added) != EXPECTED_ADDED_SERVED:
            raise PatchError(f"adapted tree added unexpected served files: {added}")
        for path, old in old_by_path.items():
            new = new_by_path[path]
            if path in EXPECTED_CHANGED_SERVED:
                if new["sha256"] == old["sha256"]:
                    raise PatchError(f"expected {path} to change, but its hash is unchanged")
            elif new["sha256"] != old["sha256"]:
                raise PatchError(f"unexpected content change in {path}")
            if new["type"] != old["type"]:
                raise PatchError(f"unexpected content type change in {path}")

        new_build = core.compute_build_id(template, page_pre, [(e["path"], e["sha256"]) for e in files], app_version)
        if new_build == old_build:
            raise PatchError("adapted build ID unexpectedly equals upstream build ID")
        page = core.stamp_page(new_index_text, new_build, old_build)
        index_bytes = page.encode("utf-8")
        (temp / "index.html").write_bytes(index_bytes)
        entries = [{"path": "./", "sha256": core.sha256_bytes(index_bytes), "type": core.type_for("index.html")}]
        entries += files
        worker_text = template.replace("%VERSION%", new_build).replace("%PRECACHE%", json.dumps(entries, indent=2))
        (temp / "sw.js").write_text(worker_text, encoding="utf-8")

        # Re-parse our own output with the same independent checks used for upstream.
        check = core.verify_upstream_build(page, worker_text)
        if check["build_id"] != new_build or check["entries"] != entries:
            raise PatchError("re-stamped build failed self-check")

        # Integrity of the extra (non-precached) OCR files. ocr-storage.js is adapted; all five
        # are recorded with source and actual hash, explicitly NOT certified by upstream sw.js.
        final_extras: list[dict] = []
        for old_extra in sorted(upstream_meta["extras"], key=lambda e: e["path"]):
            path = core.validate_site_path(old_extra["path"])
            actual = core.sha256_file(temp / path)
            final_extras.append({
                "path": path,
                "source": old_extra["source"],
                "sha256": actual,
                "upstream_sha256": old_extra["sha256"],
                "type": old_extra["type"],
                "adapted": actual != old_extra["sha256"],
                "upstream_manifest": False,
            })
        if "ocr/ocr-storage.js" not in {e["path"] for e in final_extras}:
            raise PatchError("OCR storage file is missing from extras")
        ocr_js = "\n".join(_read_text(temp / e["path"]) for e in final_extras if e["path"].endswith(".js"))
        if "anoma.ly/release" in ocr_js:
            raise PatchError("OCR runtime still references Anomaly's release service")

        adapter = core.adapter_info(repo_root)
        upstream_for_version = dict(upstream_meta)
        # Record the upstream precache manifest in version.json so static verification can
        # independently re-prove that only pwa.js/drive.js changed and remote-pdf.js was added.
        upstream_for_version["precache"] = [
            {"path": e["path"], "sha256": e["sha256"], "type": e["type"]} for e in old_entries
        ]
        version = {
            "schema": 1,
            "project": core.PROJECT,
            "unofficial": True,
            "build_id": new_build,
            "app_version": app_version,
            "generated_at": generated_at or _now_utc(),
            "adapter": {
                **adapter,
                "modified": list(ADAPTER_FILES_MODIFIED),
                "added": list(ADAPTER_FILES_ADDED),
                "notes": "Only the URL loader, Drive degradation, OCR model base and self-hosted notice are local changes; app.js, app.data and wasm are byte-identical to upstream.",
            },
            "upstream": upstream_for_version,
            "integrity": {
                "index_sha256": core.sha256_bytes(index_bytes),
                "sw_sha256": core.sha256_bytes(worker_text.encode("utf-8")),
                "manifest_sha256": core.manifest_digest(entries),
                "manifest_count": len(entries),
                "extras_sha256": core.extras_digest(final_extras),
                "extras": final_extras,
                "artifact_digest": "",  # filled after computing over the tree without version.json
            },
        }
        (temp / "version.json").write_text(json.dumps(version, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        version["integrity"]["artifact_digest"] = core.artifact_digest(temp)
        (temp / "version.json").write_text(json.dumps(version, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        # Move into place only after every check has passed.
        if out.exists():
            raise PatchError(f"output directory already exists: {out}")
        os.replace(temp, out)
        return version
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True, type=Path, help="verified upstream raw tree (read-only)")
    parser.add_argument("--upstream-meta", required=True, type=Path, help="upstream.json written by sync.py")
    parser.add_argument("--out", required=True, type=Path, help="new adapted site directory (must not exist)")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    try:
        meta = core.read_json(args.upstream_meta)
        version = apply_adaptation(args.site, meta, args.out, args.repo_root)
    except IntegrityError as exc:
        print(f"patch failed: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"patch failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"build_id": version["build_id"], "artifact_digest": version["integrity"]["artifact_digest"], "adapter": version["adapter"]}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
