"""Offline, deterministic miniature upstream/site fixtures for the pipeline tests.

The fixture follows the same build rule as Darkline's scripts/web.sh and contains the exact
anchor snippets the adapter patches. It is never deployed; it only lets tests exercise sync,
patch, integrity verification, update decisions, archive/restore and workflow guards without
network access, Rust or Playwright.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import core  # noqa: E402


def _b64_sha(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


SW_TEMPLATE = """// Miniature test SW template mirroring scripts/web.sh's stamping shape.
const VERSION = "%VERSION%";
const FILES = %PRECACHE%;
const scope = new URL(self.registration.scope);
const PREFIX = `reader-app:${scope.pathname}:`;
const CACHE = PREFIX + VERSION;
const BY_URL = new Map(FILES.map((file) => [new URL(file.path, scope).href, file]));
async function fetched(url, file) {
  const response = await fetch(url, { cache: "no-cache", credentials: "same-origin" });
  const bytes = await response.arrayBuffer();
  if (hex(await crypto.subtle.digest("SHA-256", bytes)) !== file.sha256) throw new Error(file.path);
  return response;
}
self.addEventListener("message", (event) => {
  if (event.data?.type === "SKIP_WAITING") self.skipWaiting();
  else if (event.data?.type === "GET_VERSION") event.ports[0]?.postMessage(VERSION);
});
self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith(PREFIX) && key !== CACHE) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});
"""

PWA_JS = """// Miniature test pwa.js with the real upstream anchors and the bridge surface the verifier expects.
const launched = [];
let listener = null;
function tell() { listener?.(); }
function start() {
  return navigator.serviceWorker.register("./sw.js", { scope: "./", updateViaCache: "none" });
}
if ("launchQueue" in globalThis) {
  globalThis.launchQueue.setConsumer(async (params) => { for (const handle of params.files ?? []) void handle; });
}
globalThis.__readerPwa = {
  listen(fn) { listener = fn; if (launched.length > 0) fn(); },
  start,
  /** The files the app was opened with since the last call, as [name, bytes] pairs. */
  takeLaunched: () => launched.splice(0),
};"""

DRIVE_JS = """// Miniature test drive.js with the real upstream anchors and the offline degradation markers.
const FILES = "https://www.googleapis.com/drive/v3/files";
const UPLOAD = "https://www.googleapis.com/upload/drive/v3/files";
const CLIENTS = { "dev.anoma.ly": "587457122772-h3ekje4ag8ks4ks6uocksh5aahvjgnu8.apps.googleusercontent.com" };
const CLIENT = "192833156404-ia7dn3cgnr5iffg1jash54vm7riq14tc.apps.googleusercontent.com";
let user = null;
let token = null;
let until = 0;
let client = null;
let waiting = null;
let hinted = false;
let switched = false;
let ready = null;
const failure = (code, message) => Object.assign(new Error(message), { code });
const drive = async () => ({ ok: true, json: async () => ({}) });
export function clientId() {
  const stamped = document.querySelector('meta[name="google-client-id"]')?.content?.trim() ?? "";
  if (stamped && !stamped.startsWith("%")) return stamped;
  return CLIENTS[location.hostname] ?? CLIENT;
}
export function prepare(hint) {
  if (hint && user && hint !== user) {
    token = null;
    until = 0;
    switched = true;
  }
  return Promise.resolve();
}
export function signIn() {
  const ask = () =>
    new Promise((resolve) => resolve());
  return client ? ask() : prepare().then(ask);
}
export async function open(id, keys, exported) {
  const file = `${FILES}/${encodeURIComponent(id)}`;
  const meta = await (await drive()).json();
  return { name: String(meta.name ?? ""), canEdit: true, folder: null, bytes: new Uint8Array() };
}
export async function upload(id, folder, keys, name, bytes) {
  if (id) {
    return id;
  }
  return "";
}
"""

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Darkline</title>
<meta name="build-version" content="%VERSION%">
<meta name="wasm-bytes" content="%WASM_BYTES%">
<meta name="wasm-path" content="%WASM_PATH%">
<meta name="google-client-id" content="%GOOGLE_CLIENT_ID%">
<link rel="manifest" href="./manifest.webmanifest">
<link rel="icon" type="image/svg+xml" href="./favicon.svg">
<script type="module" src="./pwa.js"></script>
<script type="module" src="./boot.js"></script>
<link rel="preload" as="fetch" crossorigin href="%WASM_PATH%">
<link rel="preload" as="fetch" crossorigin href="./app.data">
<link rel="modulepreload" href="./app.js">
</head>
<body>
<div id="notice">
  <h1 id="notice-title">Runs locally in your browser</h1>
    <p class="fine">Google Drive is optional. If you connect it, files go straight between this browser and your own Drive. <a href="../privacy/" target="_blank" rel="noopener">Privacy policy</a></p>
</div>
</body>
</html>
"""

MANIFEST = {
    "id": "./",
    "name": "Darkline",
    "short_name": "Darkline",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "icons": [
        {"src": "icon-32.png", "sizes": "32x32", "type": "image/png", "purpose": "any"},
    ],
    "file_handlers": [{"action": "./", "accept": {"application/pdf": [".pdf"]}}],
}

OCR_JS = "// miniature test OCR runtime\nexport const ok = true;\n"
OCR_WASM = b"\x00asm\x01\x00\x00\x00" + b"ocr-wasm-test"
OCR_STORAGE = """// test OCR storage with the real upstream model-base anchor.
export const DEFAULT_MODEL_BASE = "https://anoma.ly/release/darkline/files/";
export function ok() { return true; }
"""


def make_upstream(
    *,
    app_version: str = "1.2.3",
    marker: str = "alpha",
    break_pwa: bool = False,
    break_drive: bool = False,
    google_client_id: str = "",
) -> tuple[dict[str, bytes], dict]:
    """Build a raw upstream tree + sync metadata following the real build rule."""
    files: dict[str, bytes] = {}
    wasm = b"\x00asm\x01\x00\x00\x00" + f"test-wasm-{marker}".encode()
    wasm_sha = core.sha256_bytes(wasm)
    wasm_path = f"wasm/{wasm_sha}/app_bg.wasm"
    app_data = f"miniature app.data {marker}\n".encode() + bytes(range(256)) * 4
    sri = _b64_sha(app_data)
    app_js = (
        f"const image = await fetch(new URL('./app.data', import.meta.url), {{ integrity: 'sha256-{sri}' }});\n"
        "if (!image.ok) throw new Error(`app.data: ${image.status}`);\n"
        "let initialMemory = new Uint8Array(await image.arrayBuffer());\n"
        f"// app marker {marker}\n"
    )
    pwa_js = PWA_JS.replace(
        "takeLaunched: () => launched.splice(0),",
        "takeLaunched: () => launched.splice(0, 0),",
    ) if break_pwa else PWA_JS
    drive_js = DRIVE_JS.replace(
        "export function prepare(hint) {",
        "export function prepare(hint, extra) {",
    ) if break_drive else DRIVE_JS
    files.update({
        "app.js": app_js.encode(),
        "app.data": app_data,
        "boot.js": f"// boot {marker}\n".encode(),
        "drive.js": drive_js.encode(),
        "manifest.webmanifest": (json.dumps(MANIFEST, indent=2) + "\n").encode(),
        "notice.js": b"// notice\n",
        "pwa.js": pwa_js.encode(),
        "icon-32.png": b"\x89PNG\r\n\x1a\nmock",
        "favicon.svg": b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
        "assets.json": b"{}\n",
        "assets/cmaps.brotli": b"cmaps",
        "fonts/Test.ttf": b"font-bytes",
        "locales/en.bin": b"locale-bytes",
        "plugins/plugins.js": "export {};\n".encode(),
        "sign/sign.js": "export {};\n".encode(),
        "snippets/test/inline0.js": "export {};\n".encode(),
        "spell.0123456789ab.wasm": b"\x00asm\x01\x00\x00\x00spell",
        wasm_path: wasm,
    })
    extras: dict[str, bytes] = {
        "ocr/ocr.js": OCR_JS.encode(),
        "ocr/ocr_bg.wasm": OCR_WASM,
        "ocr/ocr-worker.js": b"// ocr worker\n",
        "ocr/ocr-bridge.js": b"// ocr bridge\n",
        "ocr/ocr-storage.js": OCR_STORAGE.encode(),
    }
    page_pre = (
        INDEX_HTML.replace("%WASM_BYTES%", str(len(wasm)))
        .replace("%WASM_PATH%", "./" + wasm_path)
        .replace("%GOOGLE_CLIENT_ID%", html.escape(google_client_id))
    )
    files_sorted = sorted((p, core.sha256_bytes(d)) for p, d in files.items())
    build_id = core.compute_build_id(SW_TEMPLATE, page_pre, files_sorted, app_version)
    page = page_pre.replace("%VERSION%", build_id)
    entries = [{"path": "./", "sha256": core.sha256_bytes(page.encode()), "type": "text/html; charset=utf-8"}]
    entries += [{"path": p, "sha256": d, "type": core.type_for(p)} for p, d in files_sorted]
    sw = SW_TEMPLATE.replace("%VERSION%", build_id).replace("%PRECACHE%", json.dumps(entries, indent=2))
    tree = dict(files)
    tree["index.html"] = page.encode()
    tree["sw.js"] = sw.encode()
    tree.update(extras)
    extras_meta = [
        {
            "path": path,
            "source": core.UPSTREAM_BASE + path,
            "sha256": core.sha256_bytes(data),
            "type": core.type_for(path),
            "upstream_manifest": False,
        }
        for path, data in extras.items()
    ]
    meta = {
        "schema": 1,
        "origin": core.UPSTREAM_BASE,
        "build_id": build_id,
        "app_version": app_version,
        "index_sha256": core.sha256_bytes(page.encode()),
        "sw_sha256": core.sha256_bytes(sw.encode()),
        "manifest_sha256": core.manifest_digest(entries),
        "manifest_count": len(entries),
        "wasm_sha256": wasm_sha,
        "wasm_path": wasm_path,
        "wasm_bytes": len(wasm),
        "app_data_sha256": core.sha256_bytes(app_data),
        "extras": extras_meta,
        "extras_sha256": core.extras_digest(extras_meta),
        "release": {"status": "skipped", "note": "offline fixture"},
        "retrieved_at": "2026-01-01T00:00:00Z",
        "downloaded_bytes": sum(len(x) for x in tree.values()),
        "download_seconds": 0.0,
        "sync_attempts": 1,
    }
    return tree, meta


def write_tree(tree: dict[str, bytes], root: Path) -> None:
    root.mkdir(parents=True, exist_ok=False)
    for rel, data in tree.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def snapshot_from(tree: dict[str, bytes], meta: dict) -> dict:
    parsed = core.verify_upstream_build(tree["index.html"].decode(), tree["sw.js"].decode())
    extras = {p: tree[p] for p in core.EXTRA_RESOURCES}
    return {
        "index": tree["index.html"],
        "sw": tree["sw.js"],
        "parsed": parsed,
        "extras": extras,
        "extras_meta": meta["extras"],
        "index_sha256": core.sha256_bytes(tree["index.html"]),
        "sw_sha256": core.sha256_bytes(tree["sw.js"]),
        "extras_sha256": core.extras_digest(meta["extras"]),
    }


def make_deployed(site: Path) -> dict:
    version = json.loads((site / "version.json").read_text())
    return {
        "ok": True,
        "reason": "fixture",
        "build_id": version["build_id"],
        "app_version": version["app_version"],
        "adapter": version["adapter"],
        "upstream": version["upstream"],
        "artifact_digest": version["integrity"]["artifact_digest"],
        "version": version,
    }
