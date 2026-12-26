#!/usr/bin/env python3
"""Real-browser smoke verification for the built pdf-viewer site.

Runs a local static server that simulates GitHub Pages at /pdf-viewer/ with sibling /slides/
PDFs, then drives Chromium (desktop + mobile emulation). It verifies that the native Darkline
WASM UI boots, the SW installs and is isolated, local PDFs open, same-origin PDFs auto-load and
actually render (ARIA state + screenshot pixel colour), refresh works, errors are clear and safe,
cross-origin URLs and redirects are refused without hitting the other origin, and the PDF is not
written to Cache Storage.

Requires the dev dependency `playwright` (plus `playwright install chromium`). Usage:
    .venv/bin/python scripts/browser_check.py --site dist --artifacts /tmp/browser
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import core
import verify as static_verify


# ---------------------------------------------------------------------------------------------
# Deterministic small test PDFs (stdlib only, generated for this run)


def make_pdf(pages: list[tuple[tuple[float, float, float], str]]) -> bytes:
    """A tiny valid two-page-style PDF: solid colour pages and Helvetica marker text."""
    objs: list[bytes] = []
    n = len(pages)
    page_ids: list[int] = []
    content_ids: list[int] = []
    next_id = 4
    for _ in range(n):
        page_ids.append(next_id)
        content_ids.append(next_id + 1)
        next_id += 2
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"<< /Type /Pages /Kids [ " + " ".join(f"{i} 0 R" for i in page_ids).encode() + f" ] /Count {n} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, ((r, g, b), marker) in enumerate(pages):
        content = (
            f"q\n{r:.3f} {g:.3f} {b:.3f} rg\n0 0 595 842 re f\nQ\n"
            f"BT\n/F1 28 Tf\n1 1 1 rg\n54 748 Td\n({marker}) Tj\nET\n"
            f"BT\n/F1 16 Tf\n1 1 1 rg\n54 705 Td\n(Page {i + 1} of {n} - pdf-viewer generated smoke test) Tj\nET\n"
        ).encode("ascii")
        stream = f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_ids[i]} 0 R >>".encode())
        objs.append(stream)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def rgb255(r: float, g: float, b: float) -> tuple[int, int, int]:
    return (round(r * 255), round(g * 255), round(b * 255))


@dataclass
class PdfCase:
    filename: str
    data: bytes
    color: tuple[int, int, int]
    pages: int = 2


def build_pdfs() -> tuple[dict[str, PdfCase], dict[str, bytes]]:
    cases = [
        ("test.pdf", (0.08, 0.35, 0.28), "PDF-VIEWER-SMOKE-7F3A21"),
        ("中文 报告.pdf", (0.62, 0.27, 0.10), "PDF-VIEWER-UNICODE-91BC"),
        ("100% 通过.pdf", (0.31, 0.16, 0.48), "PDF-VIEWER-PERCENT-D02E"),
        ("café notes (final).pdf", (0.06, 0.42, 0.50), "PDF-VIEWER-ACCENT-4C0D"),
        ("UPPER.PDF", (0.58, 0.12, 0.16), "PDF-VIEWER-UPPER-7B10"),
        ("local-open.pdf", (0.38, 0.25, 0.54), "PDF-VIEWER-LOCAL-55A1"),
        ("slow.pdf", (0.10, 0.22, 0.48), "PDF-VIEWER-SLOW-RACE-33C1"),
        ("no-extension", (0.12, 0.33, 0.42), "PDF-VIEWER-NOEXT-19E0"),
    ]
    pdfs: dict[str, PdfCase] = {}
    for name, rgb, marker in cases:
        pdfs[name] = PdfCase(name, make_pdf([(rgb, marker), (rgb, marker)]), rgb255(*rgb))
    return pdfs, {}


# ---------------------------------------------------------------------------------------------
# Minimal 8-bit PNG decoder for pixel evidence (Playwright screenshots are RGB/RGBA, non-interlaced)


def decode_png(data: bytes) -> tuple[int, int, int, bytes]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos = 8
    width = height = bit_depth = color_type = interlace = None
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            idat += chunk
        elif kind == b"IEND":
            break
    if width is None or bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
        raise ValueError(f"unsupported PNG format: {bit_depth=} {color_type=} {interlace=}")
    channels = 3 if color_type == 2 else 4
    stride = width * channels
    raw = zlib.decompress(bytes(idat))
    out = bytearray(height * stride)
    prev = bytearray(stride)
    src = 0
    for y in range(height):
        ftype = raw[src]
        src += 1
        row = bytearray(raw[src:src + stride])
        src += stride
        if ftype == 1:
            for i in range(channels, stride):
                row[i] = (row[i] + row[i - channels]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = row[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pred) & 0xFF
        elif ftype != 0:
            raise ValueError(f"unsupported PNG filter {ftype}")
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return width, height, channels, bytes(out)


def count_colour(png: bytes, needle: tuple[int, int, int], tolerance: int = 20) -> int:
    width, height, channels, pixels = decode_png(png)
    nr, ng, nb = needle
    count = 0
    for i in range(0, len(pixels), channels):
        if abs(pixels[i] - nr) <= tolerance and abs(pixels[i + 1] - ng) <= tolerance and abs(pixels[i + 2] - nb) <= tolerance:
            count += 1
    return count


# ---------------------------------------------------------------------------------------------
# Local test web server: /pdf-viewer/ from the built site, /slides/ from generated fixtures


@dataclass
class ServerState:
    site: Path
    pdfs: dict[str, PdfCase]
    other_origin: str = ""
    hits: dict[str, int] = field(default_factory=dict)
    pdf_gets: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def hit(self, key: str) -> None:
        with self.lock:
            self.hits[key] = self.hits.get(key, 0) + 1

    def get_hits(self, key: str) -> int:
        with self.lock:
            return self.hits.get(key, 0)

    def reset(self) -> None:
        with self.lock:
            self.hits.clear()
            self.pdf_gets.clear()

    def count_pdf(self, url_path: str) -> int:
        with self.lock:
            return self.pdf_gets.count(url_path)


MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".wasm": "application/wasm",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ttf": "font/ttf",
    ".css": "text/css; charset=utf-8",
    ".pdf": "application/pdf",
}


class TestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "pdf-viewer-test/1"
    state: ServerState

    def log_message(self, *_args) -> None:  # keep CI output clean
        pass

    def _send(self, code: int, body: bytes, ctype: str, *, headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _not_found(self) -> None:
        self._send(404, b"<!doctype html><title>404</title><p>not found</p>", "text/html; charset=utf-8")

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        state = self.state
        with state.lock:
            state.hits[path] = state.hits.get(path, 0) + 1
        if path == "/other-origin/other-origin.pdf":
            state.hit("other-origin.pdf")
            pdf = state.pdfs["test.pdf"].data
            self._send(200, pdf, "application/pdf")
            return
        if path == "/other-app/" or path == "/other-app/index.html":
            self._send(200, b"<!doctype html><title>Other app</title><p>isolated sibling app</p>", "text/html; charset=utf-8")
            return
        if path == "/pdf-viewer":
            self.send_response(301)
            self.send_header("Location", "/pdf-viewer/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/pdf-viewer/"):
            rel = path[len("/pdf-viewer/"):] or "index.html"
            if "\x00" in rel or rel.startswith("/") or ".." in rel.split("/"):
                self._not_found()
                return
            target = (state.site / rel).resolve()
            if not target.is_relative_to(state.site.resolve()) or not target.is_file():
                self._not_found()
                return
            ctype = MIME.get(target.suffix.lower(), "application/octet-stream")
            self._send(200, target.read_bytes(), ctype)
            return
        if path.startswith("/slides/"):
            name = path[len("/slides/"):]
            if name == "not-a-pdf.pdf":
                self._send(200, b"<!doctype html><html><body>This is an HTML error page.</body></html>", "text/html; charset=utf-8")
                return
            if name == "fake-magic.pdf":
                self._send(200, b"<!doctype html><html><body>Not actually PDF bytes.</body></html>", "application/pdf")
                return
            if name == "not-a-pdf.txt":
                self._send(200, b"plain text, not a PDF", "text/plain; charset=utf-8")
                return
            if name == "missing.pdf":
                self._not_found()
                return
            if name == "redirect-cross.pdf":
                self.send_response(302)
                self.send_header("Location", f"{state.other_origin}/other-origin/other-origin.pdf")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if name == "redirect-same.pdf":
                self.send_response(302)
                self.send_header("Location", "/slides/test.pdf")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if name == "oversize-header.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(100 * 1024 * 1024 + 100_000))
                self.end_headers()
                try:
                    self.wfile.write(b"%PDF-1.4\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if name == "oversize-stream.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                sent = 0
                try:
                    first = b"%PDF-1.4\n" + b"0" * (1024 * 1024 - 9)
                    self.wfile.write(f"{len(first):x}\r\n".encode() + first + b"\r\n")
                    self.wfile.flush()
                    sent += len(first)
                    block = b"0" * (1024 * 1024)
                    while sent <= 101 * 1024 * 1024:
                        self.wfile.write(f"{len(block):x}\r\n".encode() + block + b"\r\n")
                        self.wfile.flush()
                        sent += len(block)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with state.lock:
                        state.hits["oversize-stream-sent-bytes"] = sent
                    self.close_connection = True
                return
            if name == "octet-stream.pdf":
                self._send(200, state.pdfs["test.pdf"].data, "application/octet-stream")
                return
            if name in state.pdfs:
                if name == "slow.pdf":
                    # Let the native app boot and install its listener before the bytes arrive;
                    # exercises the late-fetch branch of the launched queue race.
                    time.sleep(3.0)
                with state.lock:
                    state.pdf_gets.append(path)
                case = state.pdfs[name]
                self._send(200, case.data, "application/pdf")
                return
            if name in ("test.pdf",):
                with state.lock:
                    state.pdf_gets.append(path)
                self._send(200, state.pdfs[name].data, "application/pdf")
                return
            self._not_found()
            return
        self._not_found()


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        # The over-size stream test aborts the fetch on purpose; the resulting reset is expected.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


# ---------------------------------------------------------------------------------------------
# Test harness


class CheckFailure(AssertionError):
    pass


class Runner:
    def __init__(self, site: Path, artifacts: Path | None):
        self.site = site.resolve()
        self.artifacts = artifacts
        self.results: list[dict] = []
        self.started = time.monotonic()
        if artifacts is not None:
            artifacts.mkdir(parents=True, exist_ok=True)
            self.artifacts = artifacts.resolve()
        self.tmp = Path(tempfile.mkdtemp(prefix="pdf-viewer-browser-"))
        self.pdfs, _ = build_pdfs()
        # Local test PDFs on disk for the native file-chooser test.
        self.tmp_pdfs = self.tmp / "pdfs"
        self.tmp_pdfs.mkdir()
        for name, case in self.pdfs.items():
            (self.tmp_pdfs / name).write_bytes(case.data)
        self.other_state = ServerState(site=self.site, pdfs=self.pdfs)
        self.other_server = QuietServer(("127.0.0.1", 0), type("OtherHandler", (TestHandler,), {"state": self.other_state}))
        self.other_thread = threading.Thread(target=self.other_server.serve_forever, daemon=True)
        self.other_thread.start()
        other_port = self.other_server.server_address[1]
        self.other_port = other_port
        self.other_origin = f"http://127.0.0.1:{other_port}"
        self.state = ServerState(site=self.site, pdfs=self.pdfs, other_origin=self.other_origin)
        self.server = QuietServer(("127.0.0.1", 0), type("MainHandler", (TestHandler,), {"state": self.state}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.base = f"{self.origin}/pdf-viewer/"
        self.build_id = json.loads((self.site / "version.json").read_text())["build_id"]
        self.manifest_count = json.loads((self.site / "version.json").read_text())["integrity"]["manifest_count"]
        self.all_requests: list[str] = []
        self.external_requests: list[str] = []
        self.console: list[tuple[str, str]] = []
        self.page_errors: list[str] = []
        self.screenshots: list[str] = []

    # -- helpers -----------------------------------------------------------------------------

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        if not cond:
            raise CheckFailure(f"{name}: {detail or 'failed'}")

    def record(self, name: str, detail: str = "") -> None:
        self.results.append({"name": name, "ok": True, "detail": detail})
        print(f"PASS  {name}" + (f" — {detail}" if detail else ""), flush=True)

    def artifact(self, name: str, data: bytes) -> str | None:
        if self.artifacts is None:
            return None
        path = self.artifacts / name
        path.write_bytes(data)
        self.screenshots.append(str(path))
        return str(path)

    def viewer_url(self, file_value: str | None = None, *, extra: str = "") -> str:
        if file_value is None:
            return self.base + (("?" + extra) if extra else "")
        query = urllib.parse.urlencode({"file": file_value})
        if extra:
            query += "&" + extra
        return self.base + "?" + query

    def pdf_url(self, name: str) -> str:
        return f"{self.origin}/slides/{urllib.parse.quote(name, safe='')}"

    def local_path(self, name: str) -> Path:
        return self.tmp_pdfs / name

    def new_context(self, browser, *, mobile: bool = False, dismiss_notice: bool = True):
        if mobile:
            ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
                color_scheme="light",
                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
            )
        else:
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, color_scheme="light")
        if dismiss_notice:
            ctx.add_init_script("try { localStorage.setItem('reader-app:/pdf-viewer/:notice:v1', '1'); } catch (_) {}")
        ctx.set_default_timeout(20_000)
        return ctx

    def attach(self, page) -> None:
        def on_request(req):
            self.all_requests.append(req.url)
            parsed = urllib.parse.urlsplit(req.url)
            if parsed.scheme in ("http", "https") and f"{parsed.scheme}://{parsed.netloc}" not in (self.origin, self.other_origin):
                self.external_requests.append(req.url)
            if f"{parsed.scheme}://{parsed.netloc}" == self.other_origin:
                self.external_requests.append(req.url)
        page.on("request", on_request)
        page.on("console", lambda m: self.console.append((m.type, m.text)))
        page.on("pageerror", lambda e: self.page_errors.append(str(e)))

    def ar(self, page) -> str:
        return page.locator("body").aria_snapshot()

    def wait_ar(self, page, predicate: Callable[[str], bool], *, timeout: float = 30.0, label: str = "") -> str:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                last = self.ar(page)
                if predicate(last):
                    return last
            except Exception:
                pass
            page.wait_for_timeout(200)
        raise CheckFailure(f"timed out waiting for UI state {label}: last ARIA={last[:500]!r}")

    def sw_ready(self, page, timeout: float = 30.0) -> None:
        page.evaluate(
            """() => Promise.race([
                navigator.serviceWorker.ready.then(() => true),
                new Promise((_, reject) => setTimeout(() => reject(new Error('SW ready timeout')), %d)),
            ])""" % int(timeout * 1000)
        )

    def wait_controller(self, page, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if page.evaluate("() => Boolean(navigator.serviceWorker.controller)"):
                return
            page.wait_for_timeout(200)
        raise CheckFailure("service worker never gained control of the page")

    def shadow_text(self, page) -> str:
        if page.locator("#pdf-viewer-remote").count() == 0:
            return ""
        return page.locator("#pdf-viewer-remote").evaluate("e => e.shadowRoot ? e.shadowRoot.textContent : ''")

    def error_card(self, page, expected_code: str, *, timeout: float = 20.0) -> dict:
        """Wait for the adapter's shadow-DOM error card and return its facts."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                info = page.evaluate(
                    """() => {
                        const host = document.querySelector('#pdf-viewer-remote');
                        if (!host || !host.shadowRoot) return null;
                        const card = host.shadowRoot.querySelector('.card[role=alert]');
                        if (!card) return null;
                        const direct = card.querySelector('a[data-action=direct]');
                        const viewer = card.querySelector('a[data-action=viewer]');
                        const retry = card.querySelector('button[data-action=retry]');
                        return {
                            code: card.dataset.code || '',
                            text: card.textContent || '',
                            detail: (card.querySelector('code') || {}).textContent || '',
                            direct: direct ? direct.getAttribute('href') : null,
                            directTarget: direct ? direct.getAttribute('target') : null,
                            viewer: viewer ? viewer.getAttribute('href') : null,
                            retry: Boolean(retry),
                        };
                    }"""
                )
                if info and info["code"]:
                    last = info
                    if info["code"] == expected_code:
                        # The overlay must actually be painted on top (not hidden behind the notice).
                        visible = page.locator("#pdf-viewer-remote").evaluate(
                            "e => { const c = e.shadowRoot.querySelector('.overlay'); if (!c) return false; const r = c.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(c).display !== 'none'; }"
                        )
                        if not visible:
                            raise CheckFailure("error overlay is not visible")
                        return info
            except CheckFailure:
                raise
            except Exception:
                pass
            page.wait_for_timeout(150)
        raise CheckFailure(f"error card code {expected_code!r} did not appear; last={last}")

    def screenshot_and_count(self, page, filename: str, color: tuple[int, int, int], *, threshold: int = 5000) -> tuple[int, str | None]:
        """Capture the window and prove the expected PDF background is actually painted."""
        png = page.screenshot(full_page=False)
        path = self.artifact(filename, png)
        count = count_colour(png, color)
        if count < threshold:
            # Give the renderer another moment (first frame can still be landing).
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and count < threshold:
                page.wait_for_timeout(300)
                png = page.screenshot(full_page=False)
                count = count_colour(png, color)
            if path is not None:
                Path(path).write_bytes(png)
        self.check("rendered pixels", count >= threshold, f"only {count} pixels of {color} (threshold {threshold}) in {filename}")
        return count, path

    def dismiss_notice(self, page, *, timeout: float = 30.0) -> None:
        try:
            page.locator("#notice-go").wait_for(state="visible", timeout=int(timeout * 1000))
            page.locator("#notice-go").click()
            page.locator("#notice").wait_for(state="hidden", timeout=5000)
        except Exception:
            pass

    def assert_no_error_overlay(self, page) -> None:
        txt = self.shadow_text(page)
        self.check("no error overlay", "Couldn't open this PDF" not in txt and "Try again" not in txt, f"unexpected error overlay: {txt[-300:]}")


def test_native_ui_local_open(r: Runner, browser) -> None:
    ctx = r.new_context(browser, dismiss_notice=False)
    page = ctx.new_page()
    r.attach(page)
    r.state.reset()
    page.goto(r.base, wait_until="load", timeout=60_000)
    page.locator("#notice.ready").wait_for(state="visible", timeout=30_000)
    snap = r.ar(page)
    r.check("native notice says unofficial copy", "unofficial self-hosted copy" in snap and "Google Drive is disabled" in snap, snap[:500])
    r.check("native notice has upstream privacy link", "https://anoma.ly/darkline/privacy/" in snap, snap[:500])
    page.screenshot(path=str(r.artifacts / "desktop-notice.png")) if r.artifacts else None
    page.locator("#notice-go").click()
    page.locator("#notice").wait_for(state="hidden", timeout=10_000)
    snap = r.wait_ar(page, lambda s: "Open a PDF" in s and "Open…" in s, label="native home")
    r.check("native UI booted", True, "Open a PDF home screen")
    r.check("no adapter overlay without ?file", page.locator("#pdf-viewer-remote").count() == 0 or "Couldn't open" not in r.shadow_text(page))
    r.check("no PDF fetched without ?file", not r.state.pdf_gets, str(r.state.pdf_gets))
    r.sw_ready(page)
    r.wait_controller(page)
    r.check("service worker registered and controlling desktop", page.evaluate("navigator.serviceWorker.controller !== null"))
    path = r.artifact("desktop-native-home.png", page.screenshot(full_page=False))
    r.record("desktop native UI without ?file", f"Open a PDF home screen; screenshot={path}")

    # Native local file open via the platform's Mod+O shortcut (must remain intact).
    mod = "Meta" if sys.platform == "darwin" else "Control"
    with page.expect_file_chooser(timeout=10_000) as chooser:
        page.keyboard.press(f"{mod}+O")
    chooser.value.set_files(str(r.local_path("local-open.pdf")))
    expected = "local-open.pdf"
    r.wait_ar(page, lambda s: expected in s and ("1 / 2" in s or "Page 1 of 2" in s), label="local PDF open")
    page.wait_for_timeout(800)
    count, shot = r.screenshot_and_count(page, "desktop-local-open.png", r.pdfs[expected].color)
    r.record("native local file open renders", f"local-open.pdf, {count} matching page pixels; screenshot={shot}")
    r.check("no page errors", not r.page_errors, "; ".join(r.page_errors))
    ctx.close()


def test_sw_isolation_offline(r: Runner, browser) -> None:
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    page.goto(r.origin + "/other-app/", wait_until="load")
    page.evaluate(
        """async () => {
            for (const name of ['reader-app:/other-app/:keep', 'unrelated-cache', 'reader-app:/pdf-viewer/:stale']) {
                const c = await caches.open(name);
                await c.put('/__seed__', new Response('x'));
            }
        }"""
    )
    page.goto(r.base, wait_until="load", timeout=60_000)
    r.wait_ar(page, lambda s: "Open a PDF" in s or "Back" in s, label="app boot for SW")
    r.sw_ready(page)
    r.wait_controller(page)
    deadline = time.monotonic() + 15
    keys: list[str] = []
    while time.monotonic() < deadline:
        keys = page.evaluate("() => caches.keys()")
        if f"reader-app:/pdf-viewer/:{r.build_id}" in keys:
            break
        page.wait_for_timeout(300)
    expected_cache = f"reader-app:/pdf-viewer/:{r.build_id}"
    r.check("build cache exists", expected_cache in keys, str(keys))
    r.check("stale cache for same scope removed", "reader-app:/pdf-viewer/:stale" not in keys, str(keys))
    r.check("other app cache preserved", "reader-app:/other-app/:keep" in keys, str(keys))
    r.check("unrelated cache preserved", "unrelated-cache" in keys, str(keys))
    cached_urls = page.evaluate(f"async () => (await (await caches.open({json.dumps(expected_cache)})).keys()).map(x => x.url)")
    r.check("cache contains precache entry set", len(cached_urls) == r.manifest_count, f"{len(cached_urls)} cached, expected {r.manifest_count}")
    r.check("cache includes remote-pdf.js", any(u.endswith("/remote-pdf.js") for u in cached_urls), "remote-pdf.js absent from cache")
    r.check("cache includes wasm", any(u.endswith("/app_bg.wasm") for u in cached_urls), "wasm absent from cache")
    r.check("cache has no PDFs", not any("/slides/" in u for u in cached_urls), "a PDF appeared in Cache Storage")
    r.record("service worker precache + cache namespace isolation", f"{len(cached_urls)} entries in {expected_cache}; sibling caches preserved")

    # Offline cold reload: the app shell (but no remote PDF) must boot from the SW cache.
    ctx.set_offline(True)
    try:
        page.reload(wait_until="load", timeout=60_000)
        r.wait_ar(page, lambda s: "Open a PDF" in s or "Back" in s or "New tab" in s, timeout=30, label="offline app boot")
        r.record("offline app boot from service worker cache", "native UI appeared with network offline")
    finally:
        ctx.set_offline(False)
    ctx.close()


def open_and_verify_desktop(
    r: Runner,
    page,
    url: str,
    name: str,
    *,
    label: str,
    artifact: str | None = None,
    color: tuple[int, int, int] | None = None,
) -> int:
    r.state.reset()
    page.goto(url, wait_until="load", timeout=60_000)
    snap = r.wait_ar(page, lambda s: name in s and ("1 / 2" in s or "Page 1 of 2" in s), timeout=40, label=label)
    r.check(f"{label}: no error overlay", "Couldn't open this PDF" not in r.shadow_text(page), r.shadow_text(page)[-300:])
    page.wait_for_timeout(900)
    count, shot = r.screenshot_and_count(page, artifact or f"desktop-{label}.png", color or r.pdfs[name].color)
    # The loading pill must be gone after the file reaches the native queue.
    host_state = page.evaluate(
        "() => { const h = document.querySelector('#pdf-viewer-remote'); if (!h || !h.shadowRoot) return {pill: 0, overlay: 0}; return {pill: h.shadowRoot.querySelectorAll('.pill').length, overlay: h.shadowRoot.querySelectorAll('.overlay').length}; }"
    )
    r.check(f"{label}: loading pill cleared", host_state["pill"] == 0 and host_state["overlay"] == 0, str(host_state))
    return count


def test_auto_load_desktop(r: Runner, browser) -> None:
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)

    # 1. Root-relative URL as in the primary documented call shape (unencoded slashes).
    url = r.base + "?file=/slides/test.pdf"
    r.state.reset()
    page.goto(url, wait_until="load", timeout=60_000)
    r.wait_ar(page, lambda s: "test.pdf" in s and "1 / 2" in s, timeout=40, label="relative auto-load")
    page.wait_for_timeout(900)
    count, shot = r.screenshot_and_count(page, "desktop-auto-test.png", r.pdfs["test.pdf"].color)
    r.check("auto-load: exactly one PDF request", r.state.count_pdf("/slides/test.pdf") == 1, str(r.state.pdf_gets))
    r.check("auto-load: no error overlay", "Couldn't open this PDF" not in r.shadow_text(page))
    # Opening logs are emitted by the native WASM app; collect them as extra evidence.
    opened = [t for (_, t) in r.console if "opened /test.pdf" in t and "(2 pages)" in t]
    r.check("native engine opened test.pdf", bool(opened), "no 'opened /test.pdf (2 pages)' console line")
    # The source PDF must not enter Cache Storage.
    r.sw_ready(page)
    r.wait_controller(page)
    cached_urls = page.evaluate(f"async () => (await (await caches.open({json.dumps(f'reader-app:/pdf-viewer/:{r.build_id}')})).keys()).map(x => x.url)")
    r.check("PDF not cached in SW Cache Storage", not any("/slides/" in u for u in cached_urls), "PDF present in cache")
    page.wait_for_timeout(900)
    r.check("auto-load: only one request after settle", r.state.count_pdf("/slides/test.pdf") == 1, str(r.state.pdf_gets))
    r.record("same-origin relative ?file= auto-load + real render", f"test.pdf; {count} matching pixels; opened log={opened[0]}; screenshot={shot}")
    # Refresh must auto-load exactly once again (not zero times, not twice).
    page.reload(wait_until="load", timeout=60_000)
    r.wait_ar(page, lambda s: "test.pdf" in s and "1 / 2" in s, timeout=40, label="refresh auto-load")
    page.wait_for_timeout(800)
    r.check("refresh auto-loads exactly once more", r.state.count_pdf("/slides/test.pdf") == 2, str(r.state.pdf_gets))
    r.record("refresh re-opens link exactly once", "PDF GET count 1 -> 2 across refresh")
    ctx.close()

    # 2. Absolute same-origin URL (URLSearchParams-style encoding) as documented.
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    full_url = r.pdf_url("test.pdf")
    url = r.viewer_url(full_url)
    r.check("full URL is encoded in query", "http%3A%2F%2F" in url, url)
    count = open_and_verify_desktop(r, page, url, "test.pdf", label="full-url", artifact="desktop-auto-full-url.png")
    r.check("full URL: exactly one PDF request", r.state.count_pdf("/slides/test.pdf") == 1, str(r.state.pdf_gets))
    r.record("same-origin full URL ?file= auto-load + real render", f"{count} matching pixels")
    ctx.close()

    # 3. Unicode/space, literal-percent and accented filenames; distinct PDF colours prove the right file.
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    for name, label in (
        ("中文 报告.pdf", "unicode"),
        ("100% 通过.pdf", "percent"),
        ("café notes (final).pdf", "accent"),
    ):
        full_url = r.pdf_url(name)
        url = r.viewer_url(full_url)
        count = open_and_verify_desktop(r, page, url, name, label=f"filename-{label}", artifact=f"desktop-auto-{label}.png")
        r.record(f"filename {name!r} auto-load + render", f"{count} pixels of its unique page colour")
    # Uppercase extension and application/octet-stream response are accepted.
    count = open_and_verify_desktop(r, page, r.viewer_url(r.pdf_url("UPPER.PDF")), "UPPER.PDF", label="uppercase-pdf", artifact="desktop-auto-upper.png")
    r.record("uppercase .PDF filename accepted and rendered", f"{count} pixels")
    count = open_and_verify_desktop(
        r, page, r.viewer_url("/slides/octet-stream.pdf"), "octet-stream.pdf",
        label="octet-stream", artifact="desktop-auto-octet.png", color=r.pdfs["test.pdf"].color,
    )
    # Served with application/octet-stream and valid PDF magic/body (path name differs from the source PDF's name).
    r.record("application/octet-stream valid PDF accepted", f"{count} pixels")
    # Relative-to-origin form without leading slash (documented extension).
    count = open_and_verify_desktop(r, page, r.viewer_url("slides/test.pdf"), "test.pdf", label="relative-no-slash", artifact="desktop-auto-relative.png")
    r.record("root-relative no-leading-slash ?file= accepted", f"{count} pixels")
    count = open_and_verify_desktop(r, page, r.viewer_url(r.pdf_url("no-extension")), "no-extension", label="no-extension", artifact="desktop-auto-no-extension.png")
    r.record("extensionless same-origin PDF accepted (content-based validation)", f"no-extension; {count} pixels")
    ctx.close()

    # Slow PDF: the app boots and installs its listener while the download is still in flight.
    # (Fast local PDFs above exercise the other order: bytes queued before listen() replays them.)
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    r.state.reset()
    slow_url = r.viewer_url(r.pdf_url("slow.pdf"))
    page.goto(slow_url, wait_until="load", timeout=60_000)
    home_seen = False
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        snap = r.ar(page)
        if "slow.pdf" in snap and "1 / 2" in snap:
            break
        if "Open a PDF" in snap:
            home_seen = True
        page.wait_for_timeout(100)
    r.wait_ar(page, lambda s: "slow.pdf" in s and "1 / 2" in s, timeout=30, label="slow PDF after listener")
    page.wait_for_timeout(800)
    count, shot = r.screenshot_and_count(page, "desktop-auto-slow-race.png", r.pdfs["slow.pdf"].color)
    r.check("slow PDF: error overlay absent", "Couldn't open this PDF" not in r.shadow_text(page))
    r.record("slow fetch racing listener still opens the PDF", f"home visible before file={home_seen}; {count} pixels; screenshot={shot}")
    ctx.close()


def error_case(r: Runner, page, url: str, code: str, *, target: str | None, direct: bool, label: str, reset: bool = True) -> dict:
    if reset:
        r.state.reset()
    page.goto(url, wait_until="load", timeout=60_000)
    info = r.error_card(page, code)
    r.check(f"{label}: clear title/message", "Couldn't open this PDF" in info["text"] and len(info["text"].strip()) > 40, info["text"][:300])
    r.check(f"{label}: retry control present", info["retry"] is True)
    r.check(f"{label}: viewer escape link safe", info["viewer"] == r.base, str(info["viewer"]))
    if direct:
        r.check(f"{label}: direct source link present", info["direct"] == target, f"expected {target}, got {info['direct']}")
        r.check(f"{label}: direct link is same-origin https/http and new-tab safe", info["direct"] is not None and info["direct"].startswith(r.origin + "/") and info["directTarget"] == "_blank", str(info))
    else:
        r.check(f"{label}: no direct link for unsafe target", info["direct"] is None, str(info["direct"]))
    r.check(f"{label}: no cross-origin request", not r.external_requests, str(r.external_requests[-5:]))
    r.check(f"{label}: other origin untouched", r.other_state.hits.get("other-origin.pdf", 0) == 0, str(r.other_state.hits))
    return info


def test_errors_and_security(r: Runner, browser) -> None:
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)

    # 404, HTML error page, and HTML masquerading with PDF content type.
    error_case(r, page, r.viewer_url("/slides/missing.pdf"), "http-status", target=r.origin + "/slides/missing.pdf", direct=True, label="404")
    r.check("404 reached the server", r.state.count_pdf("/slides/missing.pdf") == 0 and r.state.hits.get("/slides/missing.pdf", 0) >= 1)
    error_case(r, page, r.viewer_url("/slides/not-a-pdf.pdf"), "not-pdf", target=r.origin + "/slides/not-a-pdf.pdf", direct=True, label="text/html response")
    info = error_case(r, page, r.viewer_url("/slides/fake-magic.pdf"), "not-pdf", target=r.origin + "/slides/fake-magic.pdf", direct=True, label="HTML with PDF content-type")
    r.check("fake magic error mentions not a PDF", "not a PDF" in info["text"], info["text"])
    info = error_case(r, page, r.viewer_url("/slides/not-a-pdf.txt"), "not-pdf", target=r.origin + "/slides/not-a-pdf.txt", direct=True, label="text/plain non-PDF response")
    r.check("non-PDF response error explains the PDF rejection", "did not return a PDF" in info["text"] or "not a PDF" in info["text"], info["text"])
    shot = r.artifact("desktop-error-fake-magic.png", page.screenshot(full_page=False))
    r.record("404 / HTML / fake-PDF errors handled with safe direct links", f"screenshot={shot}")

    # Redirects: neither cross-origin nor same-origin redirects are followed. redirect:error prevents
    # the browser from issuing the redirected request at all.
    r.state.reset()
    r.other_state.reset()
    page.goto(r.viewer_url("/slides/redirect-cross.pdf"), wait_until="load", timeout=60_000)
    info = r.error_card(page, "network")
    r.check("cross-origin redirect refused", info["code"] == "network" and r.other_state.hits.get("other-origin.pdf", 0) == 0, f"other hits={r.other_state.hits}")
    r.check("cross-origin redirect had direct same-origin link", info["direct"] == r.origin + "/slides/redirect-cross.pdf", str(info["direct"]))
    r.state.reset()
    page.goto(r.viewer_url("/slides/redirect-same.pdf"), wait_until="load", timeout=60_000)
    info = r.error_card(page, "network")
    r.check("same-origin redirect refused without following", info["code"] == "network" and r.state.count_pdf("/slides/test.pdf") == 0, str(r.state.pdf_gets))
    r.record("redirects rejected (redirect: error); other origin never contacted", "cross-origin + same-origin redirect cases")

    # URLs rejected before fetch.
    cases = [
        ("cross-origin absolute", r.other_origin + "/other-origin/other-origin.pdf", "cross-origin"),
        ("protocol-relative cross-origin", "//" + r.other_origin.split("//", 1)[1] + "/other-origin/other-origin.pdf", "cross-origin"),
        ("javascript: URL", "javascript:alert(document.domain)", "protocol"),
        ("data: URL", "data:application/pdf;base64,JVBERi0xLjQ=", "protocol"),
        ("file: URL", "file:///etc/passwd", "protocol"),
        ("credentials in URL", r.origin.replace("http://", "http://user:pass@") + "/slides/test.pdf", "credentials"),
        ("target query string", "/slides/test.pdf?download=1", "query-or-hash"),
        ("target fragment", "/slides/test.pdf#page=2", "query-or-hash"),
        ("encoded slash in path", "/slides/a%2Fb.pdf", "bad-path"),
        ("encoded dot-dot segment", "/slides/%2e%2e/test.pdf", "bad-path"),
    ]
    for label, value, code in cases:
        if "%2F" in value or "%2e" in value:
            # The value here already contains the literal percent-escape to be decoded by ?file=.
            url = r.base + "?file=" + urllib.parse.quote(value, safe="")
        else:
            url = r.viewer_url(value)
        error_case(r, page, url, code, target=None, direct=False, label=label)
    error_case(r, page, r.viewer_url("/slides/test.pdf").replace("file=", "file=/slides/test.pdf&file="), "duplicate-file-parameter", target=None, direct=False, label="duplicate file parameter")
    error_case(r, page, r.base + "?file=", "invalid-file", target=None, direct=False, label="empty file parameter")
    error_case(r, page, r.base + "?file=/slides/%ZZ.pdf", "invalid-file", target=None, direct=False, label="malformed percent encoding")
    r.check("invalid targets caused no PDF request", r.state.pdf_gets == [], str(r.state.pdf_gets))
    r.record("dangerous URLs, credential URLs, duplicate/empty/malformed params rejected before fetch", f"{len(cases) + 3} cases; no request reached a PDF")

    # Size limits: Content-Length alone and actual streamed bytes (no Content-Length).
    error_case(r, page, r.viewer_url("/slides/oversize-header.pdf"), "too-large", target=r.origin + "/slides/oversize-header.pdf", direct=True, label="oversize Content-Length")
    page.goto(r.viewer_url("/slides/oversize-stream.pdf"), wait_until="load", timeout=60_000)
    info = r.error_card(page, "too-large", timeout=45)
    r.check("streamed oversize PDF aborted by received bytes", info["code"] == "too-large" and info["direct"] == r.origin + "/slides/oversize-stream.pdf", info["text"][:300])
    r.record("PDF size limit enforced by Content-Length and by streamed byte count", "oversize-header + oversize-stream rejected")

    r.check("no page errors during error handling", not r.page_errors, "; ".join(r.page_errors[:3]))
    r.check("no external requests during error handling", not r.external_requests, str(r.external_requests[-5:]))
    ctx.close()


def test_mobile(r: Runner, browser) -> None:
    ctx = r.new_context(browser, mobile=True, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    # Mobile UI selected explicitly (upstream supports ?view=mobile; touch/coarse viewport selects it too).
    name = "中文 报告.pdf"
    url = r.viewer_url(r.pdf_url(name), extra="view=mobile")
    r.state.reset()
    page.goto(url, wait_until="load", timeout=60_000)
    snap = r.wait_ar(page, lambda s: name in s and ("Page 1 of 2" in s or "1 / 2" in s), timeout=45, label="mobile auto-load")
    r.check("mobile view selected", "Reading mode" in snap or "Back" in snap, snap[:600])
    r.check("mobile: no error overlay", "Couldn't open this PDF" not in r.shadow_text(page))
    page.wait_for_timeout(1000)
    count, shot = r.screenshot_and_count(page, "mobile-auto-unicode.png", r.pdfs[name].color, threshold=5000)
    r.check("mobile: exactly one PDF request", r.state.count_pdf(f"/slides/{name}") == 1, str(r.state.pdf_gets))
    r.record("mobile (390x844 touch, ?view=mobile) ?file= auto-load + real render", f"中文 报告.pdf; {count} matching pixels; screenshot={shot}")

    # Mobile error surface: clear error + direct link must be reachable on a narrow viewport.
    page.goto(r.viewer_url("/slides/missing.pdf", extra="view=mobile"), wait_until="load", timeout=60_000)
    info = r.error_card(page, "http-status")
    r.check("mobile error card visible with direct link", info["direct"] == r.origin + "/slides/missing.pdf" and info["retry"], str(info)[:300])
    r.artifact("mobile-error-404.png", page.screenshot(full_page=False))
    r.record("mobile error overlay", "404 shows clear error + safe direct PDF entry")

    # No-parameter mobile visit preserves the native home.
    page.goto(r.base + "?view=mobile", wait_until="load", timeout=60_000)
    snap = r.wait_ar(page, lambda s: "Back" in s or "Recent" in s or "Open" in s, timeout=30, label="mobile home")
    r.check("no-param mobile native UI", "Couldn't open this PDF" not in r.shadow_text(page), snap[:400])
    r.record("mobile native UI starts without ?file", "no adapter overlay")
    r.check("mobile: no external requests", not r.external_requests, str(r.external_requests[-5:]))
    r.check("mobile: no page errors", not r.page_errors, "; ".join(r.page_errors[:3]))
    r.artifact("mobile-home.png", page.screenshot(full_page=False))
    ctx.close()


def test_on_demand_degradation(r: Runner, browser) -> None:
    """OCR runtime resolves locally without models; Drive refuses locally without touching Google.

    This exercises the critical loading paths of the two optional upstream services. It does not
    claim OCR inference (models intentionally not mirrored) or Google Drive (disabled) work.
    """
    ctx = r.new_context(browser, dismiss_notice=True)
    page = ctx.new_page()
    r.attach(page)
    r.state.reset()
    page.goto(r.base, wait_until="load", timeout=60_000)
    r.wait_ar(page, lambda s: "Open a PDF" in s or "Back" in s, label="app for degradation checks")
    info = page.evaluate(
        """async () => {
            const storage = await import('./ocr/ocr-storage.js');
            const pack = storage.resolvePack({pack: 'tiny'});
            const runtime = {};
            for (const path of ['ocr/ocr.js', 'ocr/ocr_bg.wasm', 'ocr/ocr-worker.js', 'ocr/ocr-bridge.js', 'ocr/ocr-storage.js']) {
                const res = await fetch('./' + path, {cache: 'no-store'});
                runtime[path] = {status: res.status, type: res.headers.get('content-type') || ''};
            }
            let modelStatus = null, modelError = null;
            try {
                const res = await fetch(pack.files[0].url, {cache: 'no-store'});
                modelStatus = res.status;
            } catch (e) { modelError = String(e); }
            return {
                base: storage.DEFAULT_MODEL_BASE,
                files: pack.files.map(f => f.url),
                runtime, modelStatus, modelError,
            };
        }"""
    )
    expected_base = r.base + "models/"
    r.check("OCR model base is same-origin", info["base"] == expected_base, f"{info['base']} != {expected_base}")
    r.check("OCR model URLs are all under /models/", all(u.startswith(expected_base) for u in info["files"]), str(info["files"]))
    r.check("OCR runtime files load from the mirror", all(v["status"] == 200 for v in info["runtime"].values()), str(info["runtime"]))
    r.check("OCR wasm served with application/wasm", "application/wasm" in info["runtime"]["ocr/ocr_bg.wasm"]["type"], str(info["runtime"]["ocr/ocr_bg.wasm"]))
    r.check("OCR model request fails locally (404), not at Anomaly", info["modelStatus"] == 404 and info["modelError"] is None, str(info)[:300])
    r.record("OCR runtime + models degrade locally", f"5 runtime files 200; model base {info['base']}; first model URL -> 404")

    drive = page.evaluate(
        """async () => {
            const m = await import('./drive.js');
            const out = {clientId: m.clientId(), scripts: []};
            for (const [name, fn] of [
                ['prepare', () => m.prepare()],
                ['signIn', () => m.signIn()],
                ['open', () => m.open('file-id', '', false)],
                ['upload', () => m.upload(null, null, '', 'x.pdf', new Uint8Array([1]))],
            ]) {
                try { await fn(); out[name] = 'resolved'; }
                catch (e) { out[name] = {code: e.code || '', message: e.message || String(e)}; }
            }
            out.googleScripts = [...document.scripts].filter(s => (s.src || '').includes('accounts.google.com')).length;
            out.allScripts = [...document.scripts].map(s => s.src).filter(Boolean).filter(u => !u.startsWith(location.origin));
            return out;
        }"""
    )
    r.check("Drive clientId disabled on self-hosted origin", drive["clientId"] == "", str(drive["clientId"]))
    for op in ("prepare", "signIn", "open", "upload"):
        err = drive.get(op)
        r.check(f"Drive {op} fails locally with clear message", isinstance(err, dict) and "not available in this self-hosted viewer" in err.get("message", ""), str(err))
    r.check("Drive did not load Google sign-in script", drive["googleScripts"] == 0 and not drive["allScripts"], f"google={drive['googleScripts']} all={drive['allScripts']}")
    r.check("no external requests from Drive/OCR paths", not r.external_requests, str(r.external_requests[-5:]))
    r.check("no page errors from Drive/OCR paths", not r.page_errors, "; ".join(r.page_errors[:3]))
    r.record("Google Drive disabled without any external Google request", "clientId=''; prepare/signIn/open/upload reject with clear message; no accounts.google.com script")
    ctx.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site", required=True, type=Path, help="built site directory (contains version.json)")
    parser.add_argument("--artifacts", type=Path, help="optional directory for screenshots + report.json")
    parser.add_argument("--skip-static", action="store_true", help="skip the quick static verify first")
    args = parser.parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("browser test dependency missing: install playwright (see requirements-dev.txt) and run 'playwright install chromium'", file=sys.stderr)
        return 2
    if not args.skip_static:
        try:
            static = static_verify.verify_static(args.site)
        except core.IntegrityError as exc:
            print(f"browser check refused: static verification failed: {exc}", file=sys.stderr)
            return 1
    else:
        static = {}
    runner = Runner(args.site, args.artifacts)
    report: dict = {"ok": False, "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "site": str(runner.site), "static": static}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
            try:
                for name, fn in (
                    ("native_ui_local_open", test_native_ui_local_open),
                    ("sw_isolation_offline", test_sw_isolation_offline),
                    ("auto_load_desktop", test_auto_load_desktop),
                    ("errors_and_security", test_errors_and_security),
                    ("on_demand_degradation", test_on_demand_degradation),
                    ("mobile", test_mobile),
                ):
                    t0 = time.monotonic()
                    fn(runner, browser)
                    runner.results.append({"name": f"suite:{name}", "ok": True, "detail": f"{time.monotonic() - t0:.1f}s"})
                    print(f"SUITE {name} ok ({time.monotonic() - t0:.1f}s)", flush=True)
            finally:
                browser.close()
        runner.check("no external network requests in any test", not runner.external_requests, str(runner.external_requests[:5]))
        runner.check("no uncaught page errors in any test", not runner.page_errors, "; ".join(runner.page_errors[:5]))
        report.update({
            "ok": True,
            "duration_seconds": round(time.monotonic() - runner.started, 1),
            "build_id": runner.build_id,
            "checks": runner.results,
            "external_requests": runner.external_requests,
            "page_errors": runner.page_errors,
            "screenshots": runner.screenshots,
            "console_opened": [t for (_, t) in runner.console if "opened " in t][:20],
        })
        print(f"BROWSER CHECKS PASSED: {len([x for x in runner.results if x.get('ok')])} records, {report['duration_seconds']}s, build {runner.build_id}", flush=True)
        exit_code = 0
    except Exception as exc:
        report.update({
            "ok": False,
            "duration_seconds": round(time.monotonic() - runner.started, 1),
            "error": f"{type(exc).__name__}: {exc}",
            "checks": runner.results,
            "external_requests": runner.external_requests,
            "page_errors": runner.page_errors,
            "screenshots": runner.screenshots,
            "console_opened": [t for (_, t) in runner.console if "opened " in t][:20],
        })
        print(f"BROWSER CHECK FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        try:
            if runner.artifacts is not None:
                (runner.artifacts / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass
        try:
            runner.server.shutdown()
            runner.other_server.shutdown()
        except Exception:
            pass
        shutil.rmtree(runner.tmp, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
