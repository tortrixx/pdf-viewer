"""Offline tests for update decisions, sync guards, adaptation, verification and rollback.

Run from the repository root:
    .venv/bin/python -m unittest discover -s tests -v

No network, Rust, Playwright or large artifacts are needed. Real browser verification lives in
scripts/browser_check.py and is run by the workflow before any candidate can be deployed.
"""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import support  # tests/support.py (adds scripts/ to sys.path)
import archive
import core
import patch
import sync
import verify

ROOT = support.ROOT


class FixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="pdf-viewer-test-")
        self.td = Path(self._td.name)
        self.addCleanup(self._td.cleanup)

    def build_site(self, *, marker: str = "alpha", app_version: str = "1.2.3", break_pwa: bool = False, break_drive: bool = False, name: str = "site"):
        tree, meta = support.make_upstream(app_version=app_version, marker=marker, break_pwa=break_pwa, break_drive=break_drive)
        raw = self.td / f"{name}-raw"
        support.write_tree(tree, raw)
        meta_path = self.td / f"{name}-upstream.json"
        core.write_json(meta_path, meta)
        site = self.td / name
        version = patch.apply_adaptation(raw, meta, site, ROOT)
        return tree, meta, version, site, raw, meta_path


class UpdateDecisionTests(FixtureCase):
    def test_unchanged_upstream_and_adapter_skips(self) -> None:
        _, meta, _, site, _, _ = self.build_site()
        snapshot = support.snapshot_from(*support.make_upstream())
        deployed = support.make_deployed(site)
        adapter = core.adapter_info(ROOT)
        decision = sync.evaluate_update(snapshot, deployed, adapter)
        self.assertFalse(decision["changed"], decision)
        self.assertIn("unchanged", decision["reason"])

    def test_adapter_change_rebuilds_even_when_upstream_is_same(self) -> None:
        _, meta, _, site, _, _ = self.build_site()
        snapshot = support.snapshot_from(*support.make_upstream())
        deployed = support.make_deployed(site)
        adapter = core.adapter_info(ROOT)
        changed_fp = dict(adapter, fingerprint="0" * 64)
        decision = sync.evaluate_update(snapshot, deployed, changed_fp)
        self.assertTrue(decision["changed"])
        self.assertIn("adapter", decision["reason"])
        changed_ver = dict(adapter, version="999")
        self.assertTrue(sync.evaluate_update(snapshot, deployed, changed_ver)["changed"])

    def test_upstream_change_is_detected(self) -> None:
        _, _, _, site, _, _ = self.build_site(marker="alpha")
        beta_tree, beta_meta = support.make_upstream(marker="beta")
        deployed = support.make_deployed(site)
        decision = sync.evaluate_update(support.snapshot_from(beta_tree, beta_meta), deployed, core.adapter_info(ROOT))
        self.assertTrue(decision["changed"])
        self.assertIn("upstream build_id", decision["reason"])

    def test_ocr_runtime_only_change_is_detected_even_if_app_build_id_is_same(self) -> None:
        # OCR is deliberately outside the upstream precache/build-ID rule. Its own hash must still
        # trigger a rebuild so a changed runtime never rides silently on the old deployment.
        tree, meta = support.make_upstream()
        _, _, _, site, _, _ = self.build_site()
        changed = dict(tree)
        changed["ocr/ocr-bridge.js"] = b"// a changed on-demand runtime\n"
        meta2 = json.loads(json.dumps(meta))
        for extra in meta2["extras"]:
            if extra["path"] == "ocr/ocr-bridge.js":
                extra["sha256"] = core.sha256_bytes(changed["ocr/ocr-bridge.js"])
        meta2["extras_sha256"] = core.extras_digest(meta2["extras"])
        decision = sync.evaluate_update(support.snapshot_from(changed, meta2), support.make_deployed(site), core.adapter_info(ROOT))
        self.assertTrue(decision["changed"])
        self.assertIn("on-demand OCR runtime digest", decision["reason"])

    def test_broken_deployed_record_never_skips(self) -> None:
        snapshot = support.snapshot_from(*support.make_upstream())
        for deployed in ({"ok": False, "reason": "404"}, {"ok": True, "build_id": "x"}):
            decision = sync.evaluate_update(snapshot, deployed, core.adapter_info(ROOT))
            self.assertTrue(decision["changed"])

        for key in ("adapter", "upstream"):
            deployed = {"ok": True, "version": {key: ["broken"]}}
            self.assertTrue(sync.evaluate_update(snapshot, deployed, core.adapter_info(ROOT))["changed"])

    def test_archive_marker_resolves_only_the_exact_artifact(self) -> None:
        version = {"build_id": "1.2.3+abcdef123456", "integrity": {"artifact_digest": "a" * 64}}
        good = f"pdf-viewer-{version['build_id']}-{'a' * 64}.tar.gz"

        def fake_get(path: str):
            self.assertIn("/releases/tags/builds", path)
            return {"assets": [{"name": "other.tar.gz"}, {"name": good, "state": "uploaded", "size": 123}]}

        with mock.patch.object(sync, "_github_get", side_effect=fake_get):
            res = sync.find_verified_archive(version["build_id"], "a" * 64, repo="tortrixx/pdf-viewer")
        self.assertTrue(res["verified"])
        self.assertEqual(res["asset"], good)
        with mock.patch.object(sync, "_github_get", return_value={"assets": [{"name": good, "state": "starter", "size": 0}]}):
            self.assertFalse(sync.find_verified_archive(version["build_id"], "a" * 64)["verified"])
        # An archive for a different OCR revision (same build ID, different tree digest) is not proof.
        with mock.patch.object(sync, "_github_get", side_effect=fake_get):
            res = sync.find_verified_archive(version["build_id"], "b" * 64, repo="tortrixx/pdf-viewer")
        self.assertFalse(res["verified"])
        with mock.patch.object(sync, "_github_get", side_effect=OSError("offline")):
            res = sync.find_verified_archive(version["build_id"], "a" * 64, repo="tortrixx/pdf-viewer")
        self.assertFalse(res["verified"])
        self.assertIn("lookup failed", res["reason"])

    def test_skip_requires_exact_verified_archive(self) -> None:
        tree, meta = support.make_upstream()
        _, _, _, site, _, _ = self.build_site()
        snapshot = support.snapshot_from(tree, meta)
        deployed = support.make_deployed(site)
        adapter = core.adapter_info(ROOT)
        with mock.patch.object(sync, "stable_snapshot", return_value=snapshot), \
             mock.patch.object(sync, "fetch_deployed", return_value=deployed), \
             mock.patch.object(sync, "find_verified_archive", return_value={"verified": False, "reason": "missing"}):
            plan = sync.check_update(core.DEFAULT_SITE_URL, ROOT)
        self.assertTrue(plan["changed"])
        self.assertIn("verified rollback archive", plan["reason"])
        with mock.patch.object(sync, "stable_snapshot", return_value=snapshot), \
             mock.patch.object(sync, "fetch_deployed", return_value=deployed), \
             mock.patch.object(sync, "find_verified_archive", return_value={"verified": True, "asset": "pdf-viewer-x.tar.gz"}):
            plan = sync.check_update(core.DEFAULT_SITE_URL, ROOT)
        self.assertFalse(plan["changed"])
        self.assertIn("archive exists", plan["reason"])
        self.assertTrue(plan["deployed_archive"]["verified"])


class CoreTests(unittest.TestCase):
    def test_manifest_html_entry_must_match_index_bytes(self) -> None:
        tree, _ = support.make_upstream()
        parsed = core.parse_sw(tree["sw.js"].decode())
        entries = [dict(e) for e in parsed["entries"]]
        entries[0]["sha256"] = "0" * 64
        bad_sw = parsed["template"].replace("%VERSION%", parsed["version"]).replace("%PRECACHE%", json.dumps(entries, indent=2))
        with self.assertRaises(core.IntegrityError) as caught:
            core.verify_upstream_build(tree["index.html"].decode(), bad_sw)
        self.assertIn("./ SHA-256", str(caught.exception))

    def test_upstream_url_guard(self) -> None:
        for bad in (
            "http://anoma.ly/darkline/app/sw.js",
            "https://evil.example/darkline/app/sw.js",
            "https://anoma.ly/darkline/app/../release/x",
            "https://anoma.ly/darkline/app/%2e%2e/release/x",
            "https://user:pass@anoma.ly/darkline/app/sw.js",
            "https://anoma.ly/darkline/app/sw.js#frag",
        ):
            with self.subTest(bad=bad), self.assertRaises(core.IntegrityError):
                core.check_upstream_url(bad)
        self.assertEqual(core.check_upstream_url("https://anoma.ly/darkline/app/sw.js?check=1"), "https://anoma.ly/darkline/app/sw.js?check=1")


def _fake_sync(trees_and_metas: list[tuple[dict, dict]], *, corrupt_path: str | None = None):
    """Return mock.patch context tuple making sync.upstream run entirely in memory."""
    current: list[dict] = [{}]
    queue = list(trees_and_metas)

    def collect(_opener, _nonce):
        if not queue:
            raise AssertionError("collect_snapshot called more times than the test provided")
        tree, meta = queue.pop(0)
        current[0] = tree
        return support.snapshot_from(tree, meta)

    def fetch(_opener, url, **_kwargs):
        path = urlsplit(url).path
        prefix = "/darkline/app/"
        if not path.startswith(prefix):
            raise AssertionError(f"unexpected fake fetch URL {url}")
        rel = path[len(prefix):]
        if rel == corrupt_path:
            return b"corrupted bytes that do not match the manifest"
        if rel not in current[0]:
            raise AssertionError(f"fake fetch for unknown path {rel}")
        return current[0][rel]

    return (
        mock.patch.object(sync, "make_upstream_opener", return_value=object()),
        mock.patch.object(sync, "collect_snapshot", side_effect=collect),
        mock.patch.object(sync, "fetch_url", side_effect=fetch),
        mock.patch.object(sync.time, "sleep", lambda *_a: None),
    )


class SyncTests(FixtureCase):
    def test_truncated_download_is_rejected(self) -> None:
        response = io.BytesIO(b"abc")
        response.headers = {"Content-Length": "9"}
        with self.assertRaisesRegex(sync.SyncError, "received 3 bytes, expected 9"):
            sync._read_limited(response, 16, "ocr.js")

    def test_unreviewed_spell_module_blocks_snapshot(self) -> None:
        tree, _ = support.make_upstream()
        with mock.patch.object(sync, "fetch_url", side_effect=[tree["index.html"], tree["sw.js"]]):
            with self.assertRaisesRegex(core.IntegrityError, "MPL source"):
                sync.collect_snapshot(object(), "test")

    def test_successful_sync_downloads_the_whole_verified_tree(self) -> None:
        tree, meta = support.make_upstream()
        patches = _fake_sync([(tree, meta), (tree, meta)])
        out = self.td / "out"
        meta_path = self.td / "meta.json"
        with patches[0], patches[1], patches[2], patches[3]:
            result = sync.sync_upstream(out, meta_path, release_info=False)
        self.assertEqual(result["build_id"], meta["build_id"])
        self.assertEqual(result["manifest_count"], meta["manifest_count"])
        self.assertEqual(result["sync_attempts"], 1)
        self.assertEqual(core.all_site_files(out), sorted(tree))
        self.assertEqual(core.sha256_file(out / "index.html"), meta["index_sha256"])
        self.assertEqual(core.sha256_file(out / "sw.js"), meta["sw_sha256"])
        parsed = core.verify_upstream_build((out / "index.html").read_text(), (out / "sw.js").read_text())
        self.assertEqual(parsed["build_id"], meta["build_id"])
        self.assertEqual(core.read_json(meta_path)["build_id"], meta["build_id"])

    def test_hash_mismatch_fails_and_leaves_no_output(self) -> None:
        tree, meta = support.make_upstream()
        patches = _fake_sync([(tree, meta)] * 6, corrupt_path="app.js")
        out = self.td / "out"
        meta_path = self.td / "meta.json"
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(sync.SyncError) as caught:
                sync.sync_upstream(out, meta_path, release_info=False)
        self.assertIn("would not hold still", str(caught.exception))
        self.assertFalse(out.exists())
        self.assertFalse(meta_path.exists())
        self.assertEqual(list(self.td.glob(".out.tmp-*")), [])

    def test_mid_sync_version_switch_retries_whole_sync_and_never_mixes(self) -> None:
        a_tree, a_meta = support.make_upstream(marker="alpha")
        b_tree, b_meta = support.make_upstream(marker="beta")
        # Attempt 1 sees A then B (switch). Attempt 2 sees B at both ends and may publish.
        patches = _fake_sync([(a_tree, a_meta), (b_tree, b_meta), (b_tree, b_meta), (b_tree, b_meta)])
        out = self.td / "out"
        meta_path = self.td / "meta.json"
        with patches[0], patches[1], patches[2], patches[3]:
            result = sync.sync_upstream(out, meta_path, release_info=False)
        self.assertEqual(result["build_id"], b_meta["build_id"])
        self.assertEqual(result["sync_attempts"], 2)
        self.assertEqual((out / "index.html").read_bytes(), b_tree["index.html"])
        self.assertEqual((out / "app.js").read_bytes(), b_tree["app.js"])
        self.assertNotEqual(a_meta["build_id"], b_meta["build_id"])

    def test_persistent_switch_publishes_nothing(self) -> None:
        a_tree, a_meta = support.make_upstream(marker="alpha")
        b_tree, b_meta = support.make_upstream(marker="beta")
        patches = _fake_sync([(a_tree, a_meta), (b_tree, b_meta)] * 3)
        out = self.td / "out"
        meta_path = self.td / "meta.json"
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(sync.SyncError):
                sync.sync_upstream(out, meta_path, release_info=False)
        self.assertFalse(out.exists())
        self.assertFalse(meta_path.exists())
        self.assertEqual(list(self.td.glob(".out.tmp-*")), [])

    def test_stable_snapshot_retries_transient_upstream_change(self) -> None:
        tree, meta = support.make_upstream()
        snapshot = support.snapshot_from(tree, meta)
        calls = [sync.UpstreamChanged("simulated mid-deploy incoherent snapshot"), snapshot, snapshot]

        def collect(_opener, _nonce):
            item = calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(sync, "collect_snapshot", side_effect=collect), \
             mock.patch.object(sync.time, "sleep", lambda *_a: None):
            result = sync.stable_snapshot(object())
        self.assertEqual(result["snapshot_attempts"], 2)
        self.assertEqual(calls, [])
        self.assertEqual(result["parsed"]["build_id"], meta["build_id"])

    def test_total_upstream_size_budget_is_enforced(self) -> None:
        tree, meta = support.make_upstream()
        parsed = core.parse_sw(tree["sw.js"].decode())
        manifest_total = len(tree["index.html"]) + sum(len(tree[e["path"]]) for e in parsed["entries"][1:])
        extras_total = sum(len(tree[p]) for p in core.EXTRA_RESOURCES)
        # Two budgets: the manifest fits but sw.js pushes the tree over; then the manifest + sw.js
        # fit but the OCR extras push it over. Both must fail without publishing anything.
        for label, budget in (
            ("sw.js", manifest_total + len(tree["sw.js"]) - 1),
            ("ocr extras", manifest_total + len(tree["sw.js"]) + extras_total - 1),
        ):
            with self.subTest(boundary=label):
                out = self.td / f"out-{label.replace(' ', '-')}"
                meta_path = self.td / f"meta-{label.replace(' ', '-')}.json"
                patches = _fake_sync([(tree, meta)] * 6)
                with patches[0], patches[1], patches[2], patches[3], mock.patch.object(core, "MAX_UPSTREAM_TOTAL_BYTES", budget):
                    with self.assertRaises(sync.SyncError) as caught:
                        sync.sync_upstream(out, meta_path, release_info=False)
                self.assertIn("nothing was published", str(caught.exception))
                self.assertFalse(out.exists())
                self.assertFalse(meta_path.exists())

    def test_release_mapping_is_version_only_and_never_fabricates(self) -> None:
        releases = [
            {"tag_name": "v9.9.9", "draft": False, "prerelease": False, "published_at": "2026-01-02T00:00:00Z", "html_url": "https://example.invalid/9"},
            {"tag_name": "v1.2.3", "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z", "html_url": "https://example.invalid/1"},
        ]

        def fake_get(path: str):
            if "releases" in path:
                return releases
            if "/git/ref/tags/" in path:
                return {"object": {"type": "commit", "sha": "a" * 40}}
            if "/commits/production" in path:
                return {"sha": "b" * 40, "commit": {"committer": {"date": "2026-01-01T01:00:00Z"}, "message": "promote\n"}}
            raise AssertionError(path)

        with mock.patch.object(sync, "_github_get", side_effect=fake_get):
            info = sync.release_mapping("1.2.3")
        self.assertEqual(info["status"], "matched")
        self.assertEqual(info["tag"], "v1.2.3")
        self.assertEqual(info["latest_formal_tag"], "v9.9.9")
        self.assertEqual(info["tag_commit"], "a" * 40)
        self.assertIn("not a Git commit", info["note"])
        # A newer release without a matching version must not be silently treated as the build.
        with mock.patch.object(sync, "_github_get", side_effect=lambda path: [releases[0]] if "releases" in path else {}):
            info = sync.release_mapping("1.2.3")
        self.assertEqual(info["status"], "not-matched")
        self.assertIsNone(info["tag"])
        # GitHub API failure is recorded, never invented and never blocks syncing the verified build.
        with mock.patch.object(sync, "_github_get", side_effect=OSError("offline")):
            info = sync.release_mapping("1.2.3")
        self.assertEqual(info["status"], "unavailable")
        self.assertIsNone(info.get("tag"))


class PatchTests(FixtureCase):
    def test_patch_restamps_and_only_intended_files_change(self) -> None:
        tree, meta, version, site, raw, _ = self.build_site()
        self.assertNotEqual(version["build_id"], meta["build_id"])
        self.assertTrue(version["build_id"].startswith(meta["app_version"] + "+"))
        result = verify.verify_static(site, ROOT)
        self.assertTrue(result["ok"])
        # wasm and app.data remain byte-identical; app_bg.wasm stays content-addressed.
        self.assertEqual((site / meta["wasm_path"]).read_bytes(), tree[meta["wasm_path"]])
        self.assertEqual((site / meta["wasm_path"]).read_bytes()[:4], b"\x00asm")
        self.assertEqual((site / "app.data").read_bytes(), tree["app.data"])
        self.assertEqual((site / "app.js").read_bytes(), tree["app.js"])
        self.assertIn("sw.js", version["adapter"]["modified"])
        pwa = (site / "pwa.js").read_text()
        self.assertIn("launch(name, bytes) {", pwa)
        self.assertIn("launchQueue", pwa)
        self.assertIn('src="./remote-pdf.js"', (site / "index.html").read_text())
        self.assertNotIn("anoma.ly/release", (site / "ocr/ocr-storage.js").read_text())
        self.assertIn("new URL(\"../models/\", import.meta.url)", (site / "ocr/ocr-storage.js").read_text())
        # The input raw tree was not modified.
        self.assertEqual((raw / "pwa.js").read_bytes(), tree["pwa.js"])
        self.assertEqual((raw / "index.html").read_bytes(), tree["index.html"])

    def test_incompatible_pwa_anchor_fails_before_creating_output(self) -> None:
        tree, meta = support.make_upstream(break_pwa=True)
        raw = self.td / "raw"
        support.write_tree(tree, raw)
        out = self.td / "out"
        with self.assertRaises(patch.PatchError) as caught:
            patch.apply_adaptation(raw, meta, out, ROOT)
        self.assertIn("pwa.js launched queue", str(caught.exception))
        self.assertFalse(out.exists())
        self.assertEqual(list(self.td.glob(".out.tmp-*")), [])

    def test_incompatible_drive_anchor_fails(self) -> None:
        tree, meta = support.make_upstream(break_drive=True)
        raw = self.td / "raw"
        support.write_tree(tree, raw)
        with self.assertRaises(patch.PatchError) as caught:
            patch.apply_adaptation(raw, meta, self.td / "out", ROOT)
        self.assertIn("drive.js prepare", str(caught.exception))

    def test_directory_links_rejected_before_copy_and_deploy(self) -> None:
        _, meta, _, site, raw, _ = self.build_site()
        for root in (raw, site):
            (root / ".extra").symlink_to(self.td, target_is_directory=True)
        with self.assertRaisesRegex(core.IntegrityError, "symlink"):
            patch.apply_adaptation(raw, meta, self.td / "out", ROOT)
        with self.assertRaisesRegex(core.IntegrityError, "symlink"):
            verify.verify_static(site)

    def test_tampered_raw_tree_is_refused(self) -> None:
        tree, meta = support.make_upstream()
        raw = self.td / "raw"
        support.write_tree(tree, raw)
        (raw / "pwa.js").write_text((raw / "pwa.js").read_text() + "\n// tampered\n")
        with self.assertRaises(patch.PatchError) as caught:
            patch.apply_adaptation(raw, meta, self.td / "out", ROOT)
        self.assertIn("hash mismatch", str(caught.exception))

    def test_nonempty_google_client_id_is_refused(self) -> None:
        tree, meta = support.make_upstream(google_client_id="12345.apps.googleusercontent.com")
        raw = self.td / "raw"
        support.write_tree(tree, raw)
        with self.assertRaises(patch.PatchError) as caught:
            patch.apply_adaptation(raw, meta, self.td / "out", ROOT)
        self.assertIn("google-client-id", str(caught.exception))

    def test_duplicate_extra_resource_is_refused(self) -> None:
        tree, meta = support.make_upstream()
        raw = self.td / "raw"
        support.write_tree(tree, raw)
        meta["extras"].append(dict(meta["extras"][0]))
        meta["extras_sha256"] = core.extras_digest(meta["extras"])
        with self.assertRaises(patch.PatchError) as caught:
            patch.apply_adaptation(raw, meta, self.td / "out", ROOT)
        self.assertIn("duplicate extra resource", str(caught.exception))
        self.assertFalse((self.td / "out").exists())

    def test_static_verify_detects_post_build_tampering(self) -> None:
        _, _, _, site, _, _ = self.build_site()
        (site / "app.data").write_bytes((site / "app.data").read_bytes() + b"x")
        with self.assertRaises(core.IntegrityError):
            verify.verify_static(site)


def _tar_gz(name: str, members: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for rel, data in members.items():
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = 0
                tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


class ArchiveTests(FixtureCase):
    def test_pack_and_restore_roundtrip(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        out = self.td / "release"
        packed = archive.pack(site, out)
        self.assertEqual(packed["build_id"], version["build_id"])
        self.assertEqual(packed["artifact_digest"], version["integrity"]["artifact_digest"])
        self.assertTrue((out / packed["filename"]).is_file())
        restored = self.td / "restored"
        result = archive.restore(out, version["build_id"], restored)
        self.assertTrue(result["ok"])
        self.assertEqual(result["build_id"], version["build_id"])
        self.assertEqual(core.all_site_files(restored), core.all_site_files(site))
        for rel in core.all_site_files(site):
            self.assertEqual((restored / rel).read_bytes(), (site / rel).read_bytes(), rel)
        self.assertEqual(verify.verify_static(restored)["build_id"], version["build_id"])

    def test_tampered_archive_content_is_rejected(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        members = {rel: (site / rel).read_bytes() for rel in core.all_site_files(site)}
        members["app.data"] += b"tampered"
        digest = version["integrity"]["artifact_digest"]
        bad = self.td / f"release-bad/pdf-viewer-{version['build_id']}-{digest}.tar.gz"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(_tar_gz(bad.name, members))
        with self.assertRaises(core.IntegrityError) as caught:
            archive.restore(bad.parent, version["build_id"], self.td / "restored")
        self.assertIn("digest", str(caught.exception))
        self.assertFalse((self.td / "restored").exists())

    def test_archive_path_traversal_is_rejected(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        members = {rel: (site / rel).read_bytes() for rel in core.all_site_files(site)}
        members["../escape.txt"] = b"do not write me"
        digest = version["integrity"]["artifact_digest"]
        bad = self.td / f"release-bad/pdf-viewer-{version['build_id']}-{digest}.tar.gz"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(_tar_gz(bad.name, members))
        with self.assertRaises(core.IntegrityError) as caught:
            archive.restore(bad.parent, version["build_id"], self.td / "restored")
        self.assertIn("path", str(caught.exception).lower())
        self.assertFalse((self.td / "escape.txt").exists())
        self.assertFalse((self.td / "restored").exists())

    def test_missing_or_wrong_build_archive_fails(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        out = self.td / "release"
        packed = archive.pack(site, out)
        with self.assertRaises(core.IntegrityError):
            archive.restore(out, "1.2.3+000000000000", self.td / "restored")
        self.assertFalse((self.td / "restored").exists())
        self.assertIn("pdf-viewer-", packed["filename"])

    def test_archive_compressed_size_and_member_count_limits(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        with mock.patch.object(archive, "MAX_ARCHIVE_BYTES", 16):
            with self.assertRaises(core.IntegrityError) as caught:
                archive.pack(site, self.td / "pack-too-big")
            self.assertIn("packed archive is too large", str(caught.exception))
            self.assertEqual(list((self.td / "pack-too-big").glob("*.tar.gz")), [])

        out = self.td / "release"
        archive.pack(site, out)
        with mock.patch.object(archive, "MAX_ARCHIVE_BYTES", 16):
            with self.assertRaises(core.IntegrityError) as caught:
                archive.restore(out, version["build_id"], self.td / "too-big-restored")
            self.assertIn("compressed archive is too large", str(caught.exception))
            self.assertFalse((self.td / "too-big-restored").exists())

        members = {rel: (site / rel).read_bytes() for rel in core.all_site_files(site)}
        digest = version["integrity"]["artifact_digest"]
        bad = self.td / f"release-many/pdf-viewer-{version['build_id']}-{digest}.tar.gz"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(_tar_gz(bad.name, members))
        with mock.patch.object(archive, "MAX_ARCHIVE_MEMBERS", 2):
            with self.assertRaises(core.IntegrityError) as caught:
                archive.restore(bad.parent, version["build_id"], self.td / "many-restored")
            self.assertIn("too many entries", str(caught.exception))
            self.assertFalse((self.td / "many-restored").exists())


class QuietHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass


class LocalHttpWebsiteTests(FixtureCase):
    def serve(self, site: Path) -> str:
        server = QuietHttpServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(site.parent)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/{site.name}/"

    def test_fetch_deployed_and_live_verify_roundtrip(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        digest = version["integrity"]["artifact_digest"]
        base = self.serve(site)
        deployed = sync.fetch_deployed(base)
        self.assertTrue(deployed["ok"], deployed["reason"])
        self.assertEqual(deployed["build_id"], version["build_id"])
        self.assertEqual(deployed["adapter"]["fingerprint"], version["adapter"]["fingerprint"])
        live = verify.verify_live_once(base, version["build_id"], digest)
        self.assertTrue(live["ok"])
        self.assertEqual(live["build_id"], version["build_id"])
        self.assertEqual(live["upstream_build_id"], version["upstream"]["build_id"])
        self.assertEqual(live["artifact_digest"], digest)
        self.assertEqual(
            live["files_verified"],
            len(core.parse_sw((site / "sw.js").read_text())["entries"]) + len(core.EXTRA_RESOURCES) + 2,
        )
        # A post-build corrupted precached file is caught by full live verification. (The cheap
        # fetch_deployed record check cannot see it, which is why the archive marker gates skips.)
        (site / "app.js").write_text("tampered after build\n")
        with self.assertRaises(core.IntegrityError):
            verify.verify_live_once(base, version["build_id"], digest)
        self.assertTrue(sync.fetch_deployed(base)["ok"])

    def test_live_verify_rejects_same_build_with_changed_ocr_runtime(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        build_id = version["build_id"]
        old_digest = version["integrity"]["artifact_digest"]
        base = self.serve(site)

        # Changing only the non-precached OCR runtime leaves the SW/build ID unchanged, so the
        # candidate digest is the only identity that distinguishes the old and new live trees.
        bridge = site / "ocr/ocr-bridge.js"
        bridge.write_bytes(b"// changed non-precached OCR runtime\n")
        with self.assertRaises(core.IntegrityError) as caught:
            verify.verify_live_once(base, build_id, old_digest)
        self.assertIn("OCR runtime hash mismatch", str(caught.exception))

        # Re-stamp the mutated tree properly (the same thing a new candidate build would do).
        new_sha = core.sha256_bytes(bridge.read_bytes())
        for extra in version["integrity"]["extras"]:
            if extra["path"] == "ocr/ocr-bridge.js":
                extra["sha256"] = extra["upstream_sha256"] = new_sha
        version["integrity"]["extras_sha256"] = core.extras_digest(version["integrity"]["extras"])
        for extra in version["upstream"]["extras"]:
            if extra["path"] == "ocr/ocr-bridge.js":
                extra["sha256"] = new_sha
        version["upstream"]["extras_sha256"] = core.extras_digest(version["upstream"]["extras"])
        version["integrity"]["artifact_digest"] = core.artifact_digest(site)
        new_digest = version["integrity"]["artifact_digest"]
        self.assertEqual(version["build_id"], build_id)
        self.assertNotEqual(new_digest, old_digest)
        (site / "version.json").write_text(
            json.dumps(version, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        self.assertTrue(verify.verify_static(site, ROOT)["ok"])

        # The old candidate's digest must not accept the new same-build live tree; the new
        # candidate digest must.
        with self.assertRaises(core.IntegrityError) as caught:
            verify.verify_live_once(base, build_id, old_digest)
        self.assertIn("expected candidate digest", str(caught.exception))
        self.assertEqual(verify.verify_live_once(base, build_id, new_digest)["artifact_digest"], new_digest)

    def test_live_verify_recomputes_tree_digest_and_requires_full_ocr_runtime(self) -> None:
        _, _, version, site, _, _ = self.build_site()
        build_id = version["build_id"]
        digest = version["integrity"]["artifact_digest"]
        base = self.serve(site)

        # A self-consistent-looking version.json must not be able to bless a made-up digest: the
        # verifier recomputes the tree digest from the bytes it actually fetched.
        bad = json.loads(json.dumps(version))
        bad["integrity"]["artifact_digest"] = "f" * 64
        (site / "version.json").write_text(json.dumps(bad, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(core.IntegrityError) as caught:
            verify.verify_live_once(base, build_id, "f" * 64)
        self.assertIn("live fetched tree digest", str(caught.exception))
        (site / "version.json").write_text(json.dumps(version, indent=2) + "\n", encoding="utf-8")

        # `.nojekyll` is part of the static artifact digest and is included in live verification.
        (site / ".nojekyll").write_bytes(b"not-empty\n")
        with self.assertRaises(core.IntegrityError) as caught:
            verify.verify_live_once(base, build_id, digest)
        self.assertIn("live fetched tree digest", str(caught.exception))
        (site / ".nojekyll").write_bytes(b"")

        # A live record that silently drops the on-demand OCR files (and self-consistently
        # hashes the reduced tree) must not pass as the complete artifact.
        for rel in core.EXTRA_RESOURCES:
            (site / rel).unlink()
        missing = json.loads(json.dumps(version))
        missing["integrity"]["extras"] = []
        missing["integrity"]["extras_sha256"] = core.extras_digest([])
        missing["integrity"]["artifact_digest"] = core.artifact_digest(site)
        (site / "version.json").write_text(json.dumps(missing, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(core.IntegrityError) as caught:
            verify.verify_live_once(base, build_id, missing["integrity"]["artifact_digest"])
        self.assertIn("expected OCR runtime files", str(caught.exception))


class WorkflowGuardrailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")

    def test_schedule_and_manual_only(self) -> None:
        self.assertIn('cron: "0 1 * * 1"', self.text)
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotIn("pull_request:", self.text)
        self.assertNotIn("on:\n  push:", self.text)
        self.assertIn("permissions: {}", self.text)

    def test_no_rust_or_paid_runner(self) -> None:
        lower = self.text.lower()
        for forbidden in ("cargo", "rustup", "wasm-bindgen", "wasm-opt", "blacksmith", "larger runner", "larger-runner"):
            self.assertNotIn(forbidden, lower)
        self.assertIn("runs-on: ubuntu-24.04", self.text)

    def test_all_actions_are_pinned_to_commit_shas(self) -> None:
        uses = [line.strip() for line in self.text.splitlines() if line.strip().startswith("uses:")]
        self.assertGreater(len(uses), 5)
        for line in uses:
            ref = line.split("uses:", 1)[1].strip().split()[0]
            self.assertRegex(ref, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$", line)

    def test_verified_artifact_is_the_only_deploy_input(self) -> None:
        browser = self.text.index("Real-browser smoke tests")
        upload_site = self.text.index("Upload verified candidate site artifact")
        deploy = self.text.index("Deploy to GitHub Pages")
        self.assertLess(browser, upload_site)
        self.assertLess(upload_site, deploy)
        self.assertNotIn("continue-on-error", self.text)
        # Build/test has no write permission; only deploy gets pages/id-token and archive gets contents:write.
        build_start = self.text.index("  build-and-test:")
        deploy_start = self.text.index("  deploy:")
        archive_start = self.text.index("  archive:")
        build_block = self.text[build_start:deploy_start]
        deploy_block = self.text[deploy_start:archive_start]
        archive_block = self.text[archive_start:]
        self.assertIn("permissions:\n      contents: read", build_block)
        self.assertNotIn("contents: write", build_block)
        self.assertNotIn("pages: write", build_block)
        self.assertIn("pages: write", deploy_block)
        self.assertIn("id-token: write", deploy_block)
        self.assertNotIn("contents: write", deploy_block)
        self.assertIn("contents: write", archive_block)
        self.assertNotIn("pages: write", archive_block)
        # No auto-commit/loop and no state write before deployment.
        self.assertNotIn("git push", self.text)
        self.assertNotIn("git commit", self.text)

    def test_deploy_depends_on_verified_build_and_archive_waits_for_deploy(self) -> None:
        self.assertIn("needs: build-and-test", self.text)
        self.assertIn("needs: [build-and-test, deploy]", self.text)
        browser = self.text.index("Real-browser smoke tests")
        candidate = self.text.index("Record verified candidate outputs")
        self.assertLess(browser, candidate)
        live = self.text.index("Verify the live deployment byte-for-byte")
        deploy = self.text.index("Deploy to GitHub Pages")
        self.assertLess(deploy, live)
        self.assertIn("github.ref == 'refs/heads/main'", self.text)
        self.assertIn("environment:", self.text)
        self.assertIn("name: github-pages", self.text)

    def test_rollback_and_bounded_archive_retention_exist(self) -> None:
        self.assertIn("rollback_to:", self.text)
        self.assertIn("gh release download", self.text)
        self.assertIn("scripts/archive.py restore", self.text)
        self.assertIn("scripts/archive.py pack", self.text)
        self.assertIn("delete-asset", self.text)
        self.assertIn("newest 3", self.text)
        self.assertIn("--wait-seconds 300", self.text)

    def test_hidden_files_survive_artifact_transfer(self) -> None:
        # .nojekyll is part of the verified tree (archive verify_static requires it), and GitHub's
        # artifact actions exclude dotfiles unless explicitly opted in.
        self.assertGreaterEqual(self.text.count("include-hidden-files: true"), 2)

    def test_piped_checks_run_with_pipefail(self) -> None:
        # Without explicit shell: bash, GitHub runs `bash -e {0}` (no pipefail), so `verify | tee`
        # and `browser_check | tee` would mask failures. Explicit shell adds -eo pipefail.
        self.assertIn("defaults:\n  run:\n", self.text)
        self.assertIn("shell: bash", self.text)
        for marker in ("scripts/verify.py live", "scripts/browser_check.py", "scripts/verify.py"):
            line = next(line for line in self.text.splitlines() if marker in line)
            self.assertIn("| tee", line)

    def test_live_verify_and_archive_are_bound_to_candidate_digest(self) -> None:
        deploy_start = self.text.index("  deploy:")
        archive_start = self.text.index("  archive:")
        deploy_block = self.text[deploy_start:archive_start]
        archive_block = self.text[archive_start:]
        self.assertIn("EXPECTED_ARTIFACT_DIGEST: ${{ needs.build-and-test.outputs.artifact_digest }}", deploy_block)
        self.assertIn('--expected-build "$EXPECTED_BUILD" --expected-artifact-digest "$EXPECTED_ARTIFACT_DIGEST"', deploy_block)
        self.assertIn("Re-verify candidate and match recorded build outputs", deploy_block)
        self.assertLess(deploy_block.index("Re-verify candidate and match recorded build outputs"), deploy_block.index("Upload GitHub Pages artifact"))
        self.assertIn("EXPECTED_ARTIFACT_DIGEST: ${{ needs.build-and-test.outputs.artifact_digest }}", archive_block)
        self.assertIn('EXPECTED_ARCHIVE="pdf-viewer-${BUILD_ID}-${EXPECTED_ARTIFACT_DIGEST}.tar.gz"', archive_block)
        self.assertLess(archive_block.index("does not match the live-verified candidate"), archive_block.index("gh release upload"))

    def test_scheduled_updates_can_be_paused_without_blocking_manual_runs(self) -> None:
        plan_block = self.text[self.text.index("      - name: Decide rollback / sync / skip"):self.text.index("      - name: Install Playwright")]
        self.assertIn("AUTO_UPDATE: ${{ vars.AUTO_UPDATE }}", plan_block)
        rollback = plan_block.index('if [ -n "$ROLLBACK_TO" ]')
        pause = plan_block.index('if [ "$GITHUB_EVENT_NAME" = "schedule" ]')
        check = plan_block.index("scripts/sync.py check")
        self.assertLess(rollback, pause)
        self.assertLess(pause, check)
        self.assertIn('"$auto_update" = "false"', plan_block)
        self.assertIn("skip_kind=auto-update-paused", plan_block)
        self.assertIn("manual workflow_dispatch remains available", plan_block)
        self.assertIn("Automatic update paused", self.text)
        self.assertIn("Manual dispatch and rollback still work while automatic updates are paused", self.text)

    def test_failure_summaries_state_no_automatic_rollback_and_give_recovery(self) -> None:
        lower = self.text.lower()
        self.assertGreaterEqual(lower.count("no automatic rollback"), 2)
        for marker in (
            "Report archive failure and manual follow-up",
            "Explain incomplete deployment and manual recovery",
            "Live verification failed",
            "will **not** retry archive pruning",
        ):
            self.assertIn(marker, self.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
