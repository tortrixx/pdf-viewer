#!/usr/bin/env python3
"""Synchronize Darkline's live production Web build into a verified, untouched raw tree.

  sync.py check  --site-url URL [--plan-out FILE] [--github-output FILE] [--force]
  sync.py sync   --out DIR --meta FILE [--no-release-info]

Discovery is the real Service Worker manifest (sw.js FILES), parsed as static JSON -- downloaded
JavaScript is never executed. Hashes, the build ID and the worker template are cross-checked
against the same rule scripts/web.sh uses. Two snapshots bracket every full download: if the
production build (or the non-precached OCR runtime) changes mid-sync, the attempt is discarded and
retried; if it never settles, nothing is published.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import core
from core import IntegrityError

USER_AGENT = "pdf-viewer-sync/1 (+https://github.com/tortrixx/pdf-viewer)"
SYNC_ATTEMPTS = 3
STABLE_SNAPSHOT_ATTEMPTS = 3

REQUIRED_ENTRIES = (
    "app.js",
    "app.data",
    "boot.js",
    "drive.js",
    "manifest.webmanifest",
    "notice.js",
    "pwa.js",
)
REQUIRED_PREFIXES = ("assets/", "fonts/", "locales/", "plugins/", "sign/", "snippets/")


class SyncError(RuntimeError):
    pass


class UpstreamChanged(SyncError):
    """The production build changed while a sync was in flight."""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _append_query(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    sep = "&" if parts.query else "?"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query + (sep if parts.query else "") + f"{key}={quote(value)}", ""))


class _OfficialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Only follow redirects that stay on the pinned official HTTPS origin and app path."""

    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - stdlib API
        target = urljoin(req.full_url, newurl)
        core.check_upstream_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


def make_upstream_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_OfficialRedirectHandler())


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects rather than let urllib copy an Authorization header to a new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - stdlib API
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _read_limited(response, max_bytes: int, url: str) -> bytes:
    declared = None
    length_header = response.headers.get("Content-Length")
    if length_header and length_header.strip().isdigit():
        declared = int(length_header.strip())
        if declared > max_bytes:
            raise SyncError(f"{url}: Content-Length {declared} exceeds the {max_bytes}-byte limit")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise SyncError(f"{url}: response exceeds the {max_bytes}-byte limit")
        chunks.append(chunk)
    if declared is not None and total != declared:
        raise SyncError(f"{url}: received {total} bytes, expected {declared}")
    return b"".join(chunks)


def fetch_url(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    max_bytes: int = core.MAX_UPSTREAM_FILE_BYTES,
    attempts: int = core.REQUEST_ATTEMPTS,
) -> bytes:
    """GET one URL with bounded retries, timeout and a hard byte limit."""
    core.check_upstream_url(url)
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Cache-Control": "no-cache",
                    "Accept": "*/*",
                },
            )
            with opener.open(request, timeout=core.REQUEST_TIMEOUT_SECONDS) as response:
                final = response.geturl()
                core.check_upstream_url(final)
                if response.status != 200:
                    raise SyncError(f"{url}: expected HTTP 200, got {response.status}")
                data = _read_limited(response, max_bytes, url)
            if not data:
                raise SyncError(f"{url}: empty response")
            return data
        except urllib.error.HTTPError as exc:
            last = SyncError(f"{url}: HTTP {exc.code} {exc.reason}")
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, SyncError) as exc:
            last = exc if isinstance(exc, SyncError) else SyncError(f"{url}: {exc}")
            if isinstance(exc, SyncError) and ("limit" in str(exc).lower() or "exceeds" in str(exc).lower()):
                break  # A size violation is deterministic; do not retry a huge file.
        if attempt + 1 < attempts:
            time.sleep(min(2 ** attempt, 4))
    raise SyncError(f"could not fetch {url} after {attempts} attempts: {last}")


def _extra_url(path: str) -> str:
    core.validate_site_path(path)
    if path not in core.EXTRA_RESOURCES:
        raise SyncError(f"unexpected on-demand resource: {path}")
    url = urljoin(core.UPSTREAM_BASE, quote(path, safe="/"))
    core.check_upstream_url(url)
    return url


def collect_snapshot(opener: urllib.request.OpenerDirector, nonce: str) -> dict:
    """Fetch index + sw + on-demand OCR runtime once into memory and validate their structure."""
    index_url = _append_query(core.UPSTREAM_BASE, "check", f"{nonce}-index")
    sw_url = _append_query(urljoin(core.UPSTREAM_BASE, "sw.js"), "check", f"{nonce}-sw")
    index_bytes = fetch_url(opener, index_url, max_bytes=4 * 1024 * 1024)
    sw_bytes = fetch_url(opener, sw_url, max_bytes=4 * 1024 * 1024)
    try:
        parsed = core.verify_upstream_build(index_bytes.decode("utf-8"), sw_bytes.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise UpstreamChanged(f"upstream index/sw is not UTF-8: {exc}") from exc
    except IntegrityError as exc:
        # Most often a deploy is switching index.html and sw.js at different instants. Treat it as
        # a move and retry; after the bounded attempts sync.py reports it as an upstream failure.
        raise UpstreamChanged(f"upstream index/sw did not form a valid coherent build: {exc}") from exc
    # Only this module has corresponding MPL source in licenses/sources/.
    spell = [e["sha256"] for e in parsed["entries"] if e["path"].startswith("spell.") and e["path"].endswith(".wasm")]
    if spell != ["06bf3b3954bfc3e1cb9c308fe35df6369350efb4cb5e8cd3503945ac247a36bf"]:
        raise IntegrityError("spell module changed: review MPL source and THIRD_PARTY_NOTICES.md before syncing")
    extras: dict[str, bytes] = {}
    for path in core.EXTRA_RESOURCES:
        url = _append_query(_extra_url(path), "check", f"{nonce}-{len(extras)}")
        data = fetch_url(opener, url, max_bytes=16 * 1024 * 1024)
        if path.endswith(".wasm") and not data.startswith(b"\x00asm"):
            raise UpstreamChanged(f"upstream {path} is not a WebAssembly module")
        extras[path] = data
    extra_entries = [
        {
            "path": path,
            "source": _extra_url(path),
            "sha256": core.sha256_bytes(data),
            "type": core.type_for(path),
            "upstream_manifest": False,
        }
        for path, data in extras.items()
    ]
    return {
        "index": index_bytes,
        "sw": sw_bytes,
        "parsed": parsed,
        "extras": extras,
        "extras_meta": extra_entries,
        "index_sha256": core.sha256_bytes(index_bytes),
        "sw_sha256": core.sha256_bytes(sw_bytes),
        "extras_sha256": core.extras_digest(extra_entries),
    }


def _same_snapshot(a: dict, b: dict) -> bool:
    return (
        a["index"] == b["index"]
        and a["sw"] == b["sw"]
        and a["extras"] == b["extras"]
    )


def stable_snapshot(opener: urllib.request.OpenerDirector) -> dict:
    """A snapshot bracketed by a second identical snapshot (no switch in between)."""
    last: Exception | None = None
    for attempt in range(STABLE_SNAPSHOT_ATTEMPTS):
        nonce = f"{int(time.time() * 1000)}-{os.getpid()}-{attempt}"
        try:
            first = collect_snapshot(opener, nonce + "a")
            second = collect_snapshot(opener, nonce + "b")
        except (IntegrityError, SyncError) as exc:
            # collect_snapshot reports an incoherent mid-deploy index/sw as UpstreamChanged (a
            # SyncError); network failures are SyncError too. Both are worth a bounded retry.
            last = exc
        else:
            if _same_snapshot(first, second):
                first["snapshot_attempts"] = attempt + 1
                return first
            last = UpstreamChanged("upstream index/sw/OCR changed between two snapshots")
        if attempt + 1 < STABLE_SNAPSHOT_ATTEMPTS:
            time.sleep(1 + attempt)
    raise SyncError(f"upstream did not remain stable while reading it: {last}")


def validate_required_coverage(parsed: dict) -> None:
    """Fail if the manifest shape no longer covers the app surfaces this mirror relies on."""
    paths = {e["path"] for e in parsed["entries"]}
    missing = [p for p in REQUIRED_ENTRIES if p not in paths]
    if parsed["wasm_path"] not in paths:
        missing.append(parsed["wasm_path"])
    if missing:
        raise IntegrityError(f"upstream manifest is missing required app files: {missing}")
    for prefix in REQUIRED_PREFIXES:
        if not any(p.startswith(prefix) for p in paths):
            raise IntegrityError(f"upstream manifest is missing the {prefix}* asset group")


def _download_tree(snapshot: dict, out: Path, opener: urllib.request.OpenerDirector, nonce: str) -> dict:
    parsed = snapshot["parsed"]
    entries = parsed["entries"]
    validate_required_coverage(parsed)
    out.mkdir(parents=True, exist_ok=False)
    total = 0
    # index.html is the FILES "./" entry; use the same bytes as the snapshot, verified against it.
    index_bytes = snapshot["index"]
    if core.sha256_bytes(index_bytes) != entries[0]["sha256"]:
        raise UpstreamChanged("index.html does not match the FILES HTML hash")
    (out / "index.html").write_bytes(index_bytes)
    total += len(index_bytes)
    for i, entry in enumerate(entries[1:]):
        rel = core.validate_manifest_path(entry["path"])
        url = _append_query(core.resource_url(core.UPSTREAM_BASE, rel), "check", f"{nonce}-{i}")
        data = fetch_url(opener, url)
        actual = core.sha256_bytes(data)
        if actual != entry["sha256"]:
            raise UpstreamChanged(f"hash mismatch for {rel}: server sent {actual[:12]}..., manifest says {entry['sha256'][:12]}...")
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        total += len(data)
        if total > core.MAX_UPSTREAM_TOTAL_BYTES:
            raise SyncError(f"upstream download exceeded {core.MAX_UPSTREAM_TOTAL_BYTES} bytes")
    (out / "sw.js").write_bytes(snapshot["sw"])
    total += len(snapshot["sw"])
    if total > core.MAX_UPSTREAM_TOTAL_BYTES:
        raise SyncError(f"upstream download exceeded {core.MAX_UPSTREAM_TOTAL_BYTES} bytes")
    for extra in snapshot["extras_meta"]:
        rel = core.validate_site_path(extra["path"])
        data = snapshot["extras"][rel]
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        total += len(data)
        if total > core.MAX_UPSTREAM_TOTAL_BYTES:
            raise SyncError(f"upstream download exceeded {core.MAX_UPSTREAM_TOTAL_BYTES} bytes")
    # Verify every downloaded byte against the snapshot before asking whether upstream held still.
    for entry in entries:
        rel = "index.html" if entry["path"] == "./" else entry["path"]
        if core.sha256_file(out / rel) != entry["sha256"]:
            raise UpstreamChanged(f"downloaded {rel} changed while writing the staging tree")
    for extra in snapshot["extras_meta"]:
        if core.sha256_file(out / extra["path"]) != extra["sha256"]:
            raise UpstreamChanged(f"downloaded {extra['path']} changed while writing the staging tree")
    wasm_file = out / parsed["wasm_path"]
    if not wasm_file.is_file() or wasm_file.stat().st_size != parsed["wasm_bytes"]:
        raise UpstreamChanged("downloaded app_bg.wasm size does not match index.html wasm-bytes")
    return {"bytes": total}


def _github_get(path: str) -> dict | list:
    url = "https://api.github.com" + path
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    # Never follow a redirect with the bearer token attached (default urllib would copy headers).
    with _NO_REDIRECT_OPENER.open(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def release_mapping(app_version: str) -> dict:
    """Best-effort version-level association between the live web build and a formal Release.

    A build ID is a content digest, not a Git SHA. We only record an association when a formal
    (non-draft, non-prerelease) release tag exactly matches the app version in the build ID, and we
    never mix assets from different versions into the sync.
    """
    base = {"web_build_version": app_version, "mapping": "version-only (not a commit identity)"}
    try:
        releases = _github_get(f"/repos/{core.DARKLINE_REPO}/releases?per_page=50")
        if not isinstance(releases, list):
            raise ValueError("GitHub releases response was not a list")
        formal = [r for r in releases if isinstance(r, dict) and not r.get("draft") and not r.get("prerelease")]
        wanted = {f"v{app_version}", app_version}
        match = next((r for r in formal if r.get("tag_name") in wanted), None)
        latest = formal[0].get("tag_name") if formal else None
        base["latest_formal_tag"] = latest
        if match:
            tag = match.get("tag_name")
            base.update({
                "status": "matched",
                "tag": tag,
                "published_at": match.get("published_at"),
                "html_url": match.get("html_url"),
            })
            try:
                ref = _github_get(f"/repos/{core.DARKLINE_REPO}/git/ref/tags/{quote(str(tag))}")
                obj = ref.get("object", {}) if isinstance(ref, dict) else {}
                if obj.get("type") == "tag" and obj.get("sha"):
                    tag_obj = _github_get(f"/repos/{core.DARKLINE_REPO}/git/tags/{obj['sha']}")
                    base["tag_commit"] = tag_obj.get("object", {}).get("sha")
                else:
                    base["tag_commit"] = obj.get("sha")
            except Exception as exc:  # tag lookup is optional provenance
                base["tag_commit"] = None
                base["tag_commit_error"] = str(exc)[:160]
            try:
                prod = _github_get(f"/repos/{core.DARKLINE_REPO}/commits/production")
                if isinstance(prod, dict):
                    base["production_head"] = {
                        "sha": prod.get("sha"),
                        "committed_at": prod.get("commit", {}).get("committer", {}).get("date"),
                        "title": (prod.get("commit", {}).get("message") or "").splitlines()[0][:200],
                    }
            except Exception as exc:
                base["production_head"] = None
                base["production_head_error"] = str(exc)[:160]
            base["note"] = (
                "The formal Release tag matches the app version in the live web build ID. "
                "The build ID is a SHA-256 content digest of the web files, not a Git commit. "
                "If latest_formal_tag differs from tag, the production website and formal Release are momentarily out of step; "
                "only this coherent production web build was synced."
            )
        else:
            base.update({
                "status": "not-matched",
                "tag": None,
                "note": "No formal Release has a tag matching the app version in the live web build; the web build is tracked independently.",
            })
        return base
    except Exception as exc:
        base.update({"status": "unavailable", "error": str(exc)[:240]})
        return base


def sync_upstream(out: Path, meta_path: Path, *, release_info: bool = True) -> dict:
    """Stage a consistent upstream tree and its metadata before publishing either."""
    out = Path(out)
    meta_path = Path(meta_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        raise SyncError(f"output directory already exists: {out}")
    opener = make_upstream_opener()
    started = time.monotonic()
    last_error: Exception | None = None
    for attempt in range(1, SYNC_ATTEMPTS + 1):
        nonce = f"{int(time.time() * 1000)}-{os.getpid()}-{attempt}"
        temp = Path(tempfile.mkdtemp(prefix=f".{out.name}.tmp-", dir=str(out.parent.resolve())))
        temp_out = temp / "tree"
        try:
            first = collect_snapshot(opener, nonce + "start")
            stats = _download_tree(first, temp_out, opener, nonce + "dl")
            second = collect_snapshot(opener, nonce + "end")
            if not _same_snapshot(first, second):
                raise UpstreamChanged(
                    f"upstream changed during sync (start {first['parsed']['build_id']} / end {second['parsed']['build_id']})"
                )
            parsed = first["parsed"]
            total = stats["bytes"]
            entry_by_path = {e["path"]: e for e in parsed["entries"]}
            meta = {
                "schema": 1,
                "origin": core.UPSTREAM_BASE,
                "build_id": parsed["build_id"],
                "app_version": parsed["app_version"],
                "index_sha256": first["index_sha256"],
                "sw_sha256": first["sw_sha256"],
                "manifest_sha256": core.manifest_digest(parsed["entries"]),
                "manifest_count": len(parsed["entries"]),
                "wasm_sha256": parsed["wasm_sha256"],
                "wasm_path": parsed["wasm_path"],
                "wasm_bytes": parsed["wasm_bytes"],
                "app_data_sha256": entry_by_path["app.data"]["sha256"],
                "extras": first["extras_meta"],
                "extras_sha256": first["extras_sha256"],
                "release": release_mapping(parsed["app_version"]) if release_info else {"status": "skipped"},
                "retrieved_at": now_utc(),
                "downloaded_bytes": total,
                "download_seconds": round(time.monotonic() - started, 2),
                "sync_attempts": attempt,
                "verification": {
                    "manifest_sha256": "upstream sw.js SHA-256 for every precached file",
                    "build_id": "recomputed from upstream index.html, sw.js template and FILES; exact match",
                    "extras": "source recorded + local SHA-256 only; NOT certified by upstream sw.js",
                },
            }
            # Move the verified tree, then the metadata, into place.
            if out.exists():
                raise SyncError(f"output directory appeared during sync: {out}")
            with tempfile.TemporaryDirectory(dir=meta_path.parent) as staging:
                staged_meta = Path(staging) / "upstream.json"
                core.write_json(staged_meta, meta)
                os.replace(temp_out, out)
                try:
                    os.replace(staged_meta, meta_path)
                except OSError:
                    os.replace(out, temp_out)
                    raise
            shutil.rmtree(temp, ignore_errors=True)
            return meta
        except (UpstreamChanged, SyncError) as exc:
            last_error = exc
            shutil.rmtree(temp, ignore_errors=True)
            if attempt < SYNC_ATTEMPTS:
                time.sleep(1 + attempt)
                continue
            break
        except Exception:
            shutil.rmtree(temp, ignore_errors=True)
            raise
    if isinstance(last_error, UpstreamChanged):
        raise SyncError(
            f"upstream would not hold still across {SYNC_ATTEMPTS} full attempts; refusing to publish a mixed build: {last_error}"
        )
    raise SyncError(f"sync failed after {SYNC_ATTEMPTS} full attempts; nothing was published: {last_error}")


# ---------------------------------------------------------------------------------------------
# Update check / deployed-state comparison


def _get_public(url: str, *, max_bytes: int = 4 * 1024 * 1024, attempts: int = 3) -> bytes:
    """Small GET for the deployed site record. Public content only; no credentials are sent."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise SyncError(f"unsupported public URL: {url!r}")
    expected_origin = f"{parts.scheme}://{parts.netloc}"
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(request, timeout=20) as response:
                final = urlsplit(response.geturl())
                if f"{final.scheme}://{final.netloc}" != expected_origin:
                    raise SyncError(f"{url} redirected off-origin to {response.geturl()}")
                if response.status != 200:
                    raise SyncError(f"{url}: HTTP {response.status}")
                return _read_limited(response, max_bytes, url)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, SyncError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(1 + attempt)
    raise SyncError(f"could not read {url}: {last}")


def fetch_deployed(site_url: str) -> dict:
    """Read and verify the live site's version.json/index/sw relationship.

    `version.json` travels inside the deployed artifact: it is the single deployed-version record.
    """
    if not site_url.endswith("/"):
        site_url += "/"
    nonce = str(int(time.time() * 1000))
    result: dict = {"ok": False, "reason": "no deployed site record", "site_url": site_url}
    try:
        version_raw = _get_public(_append_query(urljoin(site_url, "version.json"), "t", nonce))
        version = json.loads(version_raw.decode("utf-8"))
        if not isinstance(version, dict) or version.get("schema") != 1 or version.get("project") != core.PROJECT:
            raise SyncError("version.json is not a pdf-viewer schema 1 record")
        result["version"] = version
        build_id = version.get("build_id")
        core.check_build_id(str(build_id))
        integrity = version.get("integrity") or {}
        index_bytes = _get_public(_append_query(site_url, "t", nonce))
        sw_bytes = _get_public(_append_query(urljoin(site_url, "sw.js"), "t", nonce))
        if core.sha256_bytes(index_bytes) != integrity.get("index_sha256"):
            raise SyncError("live index.html does not match deployed version.json")
        if core.sha256_bytes(sw_bytes) != integrity.get("sw_sha256"):
            raise SyncError("live sw.js does not match deployed version.json")
        index_text = index_bytes.decode("utf-8")
        if core.extract_meta(index_text, "build-version") != build_id:
            raise SyncError("live index.html build-version does not match deployed version.json")
        computed = core.verify_upstream_build(index_text, sw_bytes.decode("utf-8"))
        if computed["build_id"] != build_id:
            raise SyncError("live build ID does not match its files")
        if (
            core.manifest_digest(computed["entries"]) != integrity.get("manifest_sha256")
            or len(computed["entries"]) != integrity.get("manifest_count")
        ):
            raise SyncError("live sw.js FILES does not match deployed version.json")
        result.update({
            "ok": True,
            "reason": "live site record is internally consistent",
            "build_id": build_id,
            "app_version": version.get("app_version"),
            "adapter": version.get("adapter") or {},
            "upstream": version.get("upstream") or {},
            "artifact_digest": integrity.get("artifact_digest"),
        })
    except Exception as exc:
        result["ok"] = False
        result["reason"] = str(exc)[:300]
        result.pop("build_id", None)
    return result


def evaluate_update(upstream: dict, deployed: dict, adapter: dict) -> dict:
    """Decide whether a rebuild is needed from the upstream snapshot + deployed record."""
    up = upstream["parsed"]
    current = {
        "build_id": up["build_id"],
        "app_version": up["app_version"],
        "index_sha256": upstream["index_sha256"],
        "sw_sha256": upstream["sw_sha256"],
        "manifest_sha256": core.manifest_digest(up["entries"]),
        "extras_sha256": upstream["extras_sha256"],
    }
    if not deployed.get("ok") or not isinstance(deployed.get("version"), dict):
        return {"changed": True, "reason": f"deployed site is not a verified current record: {deployed.get('reason')}", "upstream": current}
    ver = deployed["version"]
    live_up = ver.get("upstream") or {}
    live_adapter = ver.get("adapter") or {}
    if not isinstance(live_up, dict) or not isinstance(live_adapter, dict):
        return {"changed": True, "reason": "malformed upstream or adapter record", "upstream": current}
    checks: list[tuple[bool, str]] = [
        (deployed.get("build_id") == ver.get("build_id"), "deployed build_id"),
        (live_up.get("build_id") == current["build_id"], "upstream build_id"),
        (live_up.get("sw_sha256") == current["sw_sha256"], "upstream sw.js hash"),
        (live_up.get("index_sha256") == current["index_sha256"], "upstream index.html hash"),
        (live_up.get("manifest_sha256") == current["manifest_sha256"], "upstream manifest digest"),
        (live_up.get("extras_sha256") == current["extras_sha256"], "on-demand OCR runtime digest"),
        (live_adapter.get("version") == adapter["version"], "adapter version"),
        (live_adapter.get("fingerprint") == adapter["fingerprint"], "adapter fingerprint"),
    ]
    failed = [name for ok, name in checks if not ok]
    if failed:
        return {"changed": True, "reason": "deployed record differs: " + ", ".join(failed), "upstream": current}
    return {"changed": False, "reason": "upstream web build, OCR runtime and local adapter are unchanged since the verified deployment", "upstream": current}


def find_verified_archive(build_id: str, artifact_digest: str, *, repo: str | None = None) -> dict:
    """Prove a deployed tree was archived only after a successful deploy + live verification.

    The archive job needs the deploy job (including verify.py live) to succeed and names each
    asset by build ID + the exact artifact digest. Its presence is therefore the durable marker
    that this exact deployed tree passed full live verification. If it is missing (archive step
    failed, or live verification failed after Pages accepted the tree), check_update does not skip:
    the next run rebuilds, re-verifies and re-deploys, which heals the missing record.
    """
    repo = repo or os.environ.get("GITHUB_REPOSITORY") or core.PROJECT_REPO
    if not build_id or not artifact_digest:
        return {"verified": False, "reason": "deployed record has no build/artifact digest"}
    expected = f"pdf-viewer-{build_id}-{artifact_digest}.tar.gz"
    try:
        release = _github_get(f"/repos/{repo}/releases/tags/{core.ARCHIVE_RELEASE}")
    except urllib.error.HTTPError as exc:
        return {"verified": False, "reason": f"archive release lookup failed: HTTP {exc.code}"}
    except Exception as exc:
        return {"verified": False, "reason": f"archive release lookup failed: {str(exc)[:160]}"}
    assets = release.get("assets", []) if isinstance(release, dict) else []
    if isinstance(assets, list) and any(
        isinstance(a, dict) and a.get("name") == expected and a.get("state") == "uploaded"
        and isinstance(a.get("size"), int) and a["size"] > 0 for a in assets
    ):
        return {"verified": True, "repo": repo, "release": core.ARCHIVE_RELEASE, "asset": expected}
    return {"verified": False, "reason": f"expected archived asset not found in {core.ARCHIVE_RELEASE}: {expected}"}


def check_update(site_url: str, repo_root: Path, *, force: bool = False) -> dict:
    adapter = core.adapter_info(repo_root)
    opener = make_upstream_opener()
    snapshot = stable_snapshot(opener)
    validate_required_coverage(snapshot["parsed"])
    deployed = fetch_deployed(site_url)
    archive: dict | None = None
    if force:
        decision = {
            "changed": True,
            "reason": "forced by workflow_dispatch input",
            "upstream": {
                "build_id": snapshot["parsed"]["build_id"],
                "app_version": snapshot["parsed"]["app_version"],
                "index_sha256": snapshot["index_sha256"],
                "sw_sha256": snapshot["sw_sha256"],
                "manifest_sha256": core.manifest_digest(snapshot["parsed"]["entries"]),
                "extras_sha256": snapshot["extras_sha256"],
            },
        }
    else:
        decision = evaluate_update(snapshot, deployed, adapter)
        if not decision["changed"]:
            # A skip needs proof that this exact tree already passed the post-deploy live check.
            # The rollback archive is written only after that check, so its absence means a
            # previous run deployed but failed verification/archiving; rebuild to heal it.
            archive = find_verified_archive(deployed.get("build_id", ""), deployed.get("artifact_digest", ""))
            if not archive.get("verified"):
                decision = {
                    "changed": True,
                    "reason": (
                        "deployed build has no verified rollback archive for its exact artifact "
                        f"({archive.get('reason', 'missing')}); rebuilding/redeploying to verify and record it"
                    ),
                    "upstream": decision["upstream"],
                }
            else:
                decision["reason"] += "; exact verified rollback archive exists"
    return {
        "schema": 1,
        "checked_at": now_utc(),
        "site_url": site_url,
        "current_adapter": adapter,
        "upstream": decision["upstream"],
        "deployed": {
            k: deployed.get(k)
            for k in ("ok", "reason", "build_id", "app_version", "artifact_digest")
        } | {"upstream": deployed.get("upstream"), "adapter": deployed.get("adapter")} if deployed.get("ok") else {
            "ok": False, "reason": deployed.get("reason"),
        },
        "changed": decision["changed"],
        "reason": decision["reason"],
        "deployed_archive": archive,
    }


def _write_github_output(path: str, values: dict[str, str]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            clean = str(value).replace("\n", " ").replace("\r", " ")
            fh.write(f"{key}={clean}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="read current upstream + deployed site and decide whether to rebuild")
    p_check.add_argument("--site-url", default=core.DEFAULT_SITE_URL)
    p_check.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    p_check.add_argument("--plan-out", type=Path)
    p_check.add_argument("--github-output", type=Path)
    p_check.add_argument("--force", action="store_true")

    p_sync = sub.add_parser("sync", help="download and verify a coherent upstream raw tree")
    p_sync.add_argument("--out", required=True, type=Path)
    p_sync.add_argument("--meta", required=True, type=Path)
    p_sync.add_argument("--no-release-info", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            plan = check_update(args.site_url, args.repo_root, force=args.force)
            if args.plan_out:
                args.plan_out.parent.mkdir(parents=True, exist_ok=True)
                core.write_json(args.plan_out, plan)
            if args.github_output:
                _write_github_output(str(args.github_output), {
                    "changed": "true" if plan["changed"] else "false",
                    "reason": plan["reason"],
                    "upstream_build": plan["upstream"]["build_id"],
                })
            print(json.dumps(plan, indent=2, ensure_ascii=False))
            print(f"check: changed={str(plan['changed']).lower()} — {plan['reason']}", file=sys.stderr)
            return 0
        meta = sync_upstream(args.out, args.meta, release_info=not args.no_release_info)
        print(json.dumps({
            "build_id": meta["build_id"],
            "files": meta["manifest_count"],
            "manifest_sha256": meta["manifest_sha256"],
            "downloaded_bytes": meta["downloaded_bytes"],
            "download_seconds": meta["download_seconds"],
            "sync_attempts": meta["sync_attempts"],
            "release": meta["release"].get("status"),
        }, indent=2))
        return 0
    except (SyncError, IntegrityError, OSError) as exc:
        print(f"sync failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
