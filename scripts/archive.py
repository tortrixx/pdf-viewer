#!/usr/bin/env python3
"""Pack verified builds into versioned rollback archives, and restore them safely.

  archive.py pack    --site DIR --out DIR
  archive.py restore --release-dir DIR --build-id ID --out DIR

The archive filename carries both the build ID and the tree digest:
    pdf-viewer-<build_id>-<artifact_digest>.tar.gz
Restoring verifies the filename digest, the internal version.json, every extracted path and the
whole static site before the tree is moved into place. Archives are kept as bounded GitHub
Release assets (see the workflow); only small sources and notices live in git.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

import core
import verify as static_verify
from core import IntegrityError

ARCHIVE_RE = re.compile(r"^pdf-viewer-(?P<build>.+)-(?P<digest>[0-9a-f]{64})\.tar\.gz$")
# A synced raw tree is capped at 256 MiB; allow for the small local files and tar/gzip framing.
# The current archive is ~20 MiB. Enforce the same cap when packing and when restoring.
MAX_ARCHIVE_BYTES = 300 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 1024  # the current site has 113 regular files


def _archive_name(build_id: str, artifact_digest: str) -> str:
    core.check_build_id(build_id)
    if not core.SHA256_RE.match(artifact_digest):
        raise IntegrityError("invalid artifact digest")
    return f"pdf-viewer-{build_id}-{artifact_digest}.tar.gz"


def pack(site: Path, out: Path) -> dict:
    site = Path(site)
    out = Path(out)
    summary = static_verify.verify_static(site)
    build_id = summary["build_id"]
    digest = summary["artifact_digest"]
    name = _archive_name(build_id, digest)
    out.mkdir(parents=True, exist_ok=True)
    target = out / name
    temp = out / f".{name}.tmp-{os.getpid()}"
    files = core.all_site_files(site)
    try:
        with temp.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                    for rel in files:
                        data = (site / rel).read_bytes()
                        info = tarfile.TarInfo(name=rel)
                        info.size = len(data)
                        info.mtime = 0
                        info.mode = 0o644
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        tar.addfile(info, io.BytesIO(data))
        temp_size = temp.stat().st_size
        if temp_size > MAX_ARCHIVE_BYTES:
            raise IntegrityError(f"packed archive is too large ({temp_size} bytes, limit {MAX_ARCHIVE_BYTES})")
        os.replace(temp, target)
        archive_sha = core.sha256_file(target)
        return {
            "archive": str(target.resolve()),
            "filename": name,
            "archive_sha256": archive_sha,
            "archive_bytes": target.stat().st_size,
            "build_id": build_id,
            "artifact_digest": digest,
            "files": len(files),
            "site_bytes": summary["bytes"],
        }
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def restore(release_dir: Path, build_id: str, out: Path) -> dict:
    release_dir = Path(release_dir)
    out = Path(out)
    core.check_build_id(build_id)
    if not release_dir.is_dir():
        raise IntegrityError(f"archive directory does not exist: {release_dir}")
    matches = sorted(release_dir.glob(f"pdf-viewer-{build_id}-*.tar.gz"))
    if len(matches) != 1:
        raise IntegrityError(f"expected exactly one archive for build {build_id!r}, found {len(matches)}")
    archive = matches[0]
    match = ARCHIVE_RE.match(archive.name)
    if not match or match.group("build") != build_id:
        raise IntegrityError(f"unexpected archive filename: {archive.name}")
    expected_digest = match.group("digest")
    if archive.is_symlink() or not archive.is_file():
        raise IntegrityError(f"archive is not a regular file: {archive}")
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise IntegrityError(f"compressed archive is too large ({archive.stat().st_size} bytes)")
    if out.exists():
        raise IntegrityError(f"restore output already exists: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=f".{out.name}.restore-", dir=str(out.parent.resolve())))
    try:
        seen: set[str] = set()
        total = 0
        entries = 0
        try:
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    entries += 1
                    if entries > MAX_ARCHIVE_MEMBERS:
                        raise IntegrityError(f"archive has too many entries (limit {MAX_ARCHIVE_MEMBERS})")
                    if not member.isfile():
                        raise IntegrityError(f"archive contains a non-regular entry: {member.name!r}")
                    rel = core.validate_site_path(member.name)
                    if rel in seen:
                        raise IntegrityError(f"archive repeats {rel}")
                    seen.add(rel)
                    if member.size > core.MAX_ARTIFACT_FILE_BYTES:
                        raise IntegrityError(f"archive file is too large: {rel}")
                    handle = tar.extractfile(member)
                    if handle is None:
                        raise IntegrityError(f"cannot read archive member {rel}")
                    data = handle.read(core.MAX_ARTIFACT_FILE_BYTES + 1)
                    if len(data) != member.size or len(data) > core.MAX_ARTIFACT_FILE_BYTES:
                        raise IntegrityError(f"archive member size mismatch: {rel}")
                    total += len(data)
                    if total > core.MAX_ARTIFACT_BYTES:
                        raise IntegrityError("archive exceeds the GitHub Pages size budget")
                    target = temp / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise IntegrityError(f"archive is unreadable or corrupt: {exc}") from exc
        if "version.json" not in seen:
            raise IntegrityError("archive has no version.json")
        version = core.read_json(temp / "version.json")
        if version.get("build_id") != build_id:
            raise IntegrityError("archive version.json build_id does not match the requested build")
        if (version.get("integrity") or {}).get("artifact_digest") != expected_digest:
            raise IntegrityError("archive version.json artifact_digest does not match the filename")
        actual_digest = core.artifact_digest(temp)
        if actual_digest != expected_digest:
            raise IntegrityError("restored tree digest does not match the filename/version.json")
        check = static_verify.verify_static(temp)
        if check["build_id"] != build_id or check["artifact_digest"] != expected_digest:
            raise IntegrityError("restored tree failed static verification")
        if out.exists():
            raise IntegrityError(f"restore output appeared during restore: {out}")
        os.replace(temp, out)
        return {
            "ok": True,
            "archive": str(archive.resolve()),
            "archive_sha256": core.sha256_file(archive),
            "build_id": build_id,
            "artifact_digest": expected_digest,
            "files": len(seen),
            "bytes": total,
            "verify": check,
        }
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_pack = sub.add_parser("pack", help="verify a site and create a rollback archive")
    p_pack.add_argument("--site", required=True, type=Path)
    p_pack.add_argument("--out", required=True, type=Path)
    p_restore = sub.add_parser("restore", help="safely restore and verify a rollback archive")
    p_restore.add_argument("--release-dir", required=True, type=Path)
    p_restore.add_argument("--build-id", required=True)
    p_restore.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "pack":
            result = pack(args.site, args.out)
        else:
            result = restore(args.release_dir, args.build_id, args.out)
        print(json.dumps(result, indent=2))
        return 0
    except (IntegrityError, OSError) as exc:
        print(f"archive {args.command} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
