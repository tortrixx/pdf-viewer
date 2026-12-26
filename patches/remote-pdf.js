// pdf-viewer's only user-facing addition to Darkline's prebuilt web app. It reads the same-origin
// PDF named by ?file=, fetches it in the browser and hands [name, bytes] to the native file queue
// exposed by pwa.js (globalThis.__readerPwa.launch). Everything after that is upstream Darkline:
// the queue is the same one used by the PWA's launchQueue and it is drained by the WASM app.
//
// The adapter deliberately uses no persistent storage, no server/proxy and no third-party code.
// Only direct, same-origin .pdf responses are accepted. Redirects are refused with
// redirect: "error" so a redirect can never make the browser issue an off-origin request; the
// final response origin is checked again as defence in depth. The PDF is never put in Cache
// Storage (cache: "no-store"), and fetch omits cookies and referrer.

const MAX_FILE_BYTES = 100 * 1024 * 1024;
const FETCH_TIMEOUT_MS = 60_000;
const MAX_PARAM_RAW_LENGTH = 4096;
const MAX_PARAM_DECODED_LENGTH = 2048;
const PDF_HEADER = [0x25, 0x50, 0x44, 0x46, 0x2d]; // %PDF-
const PDF_HEADER_WINDOW = 1024;
const PDF_TYPES = new Set(["application/pdf", "application/x-pdf", "application/octet-stream"]);

let started = false;

class PdfLoadError extends Error {
  constructor(code, message, detail = "") {
    super(message);
    this.name = "PdfLoadError";
    this.code = code;
    this.detail = detail;
  }
}

/** The raw query value(s) for `file`, decoded only after checking their % escapes. Working from
 *  the raw search string lets us reject duplicate, malformed or overlong parameters instead of
 *  letting URLSearchParams silently repair them. */
function rawFileParameters(search) {
  const query = search.startsWith("?") ? search.slice(1) : search;
  const found = [];
  for (const piece of query.split("&")) {
    if (!piece) continue;
    const eq = piece.indexOf("=");
    const rawKey = eq < 0 ? piece : piece.slice(0, eq);
    const rawValue = eq < 0 ? "" : piece.slice(eq + 1);
    let key;
    try {
      key = decodeURIComponent(rawKey.replace(/\+/g, " "));
    } catch {
      continue;
    }
    if (key === "file") found.push(rawValue);
  }
  return found;
}

function decodeFileParameter(raw) {
  if (raw === "") throw new PdfLoadError("invalid-file", "The file parameter is empty.");
  if (raw.length > MAX_PARAM_RAW_LENGTH) {
    throw new PdfLoadError("invalid-file", "The file parameter is too long.");
  }
  if (/%(?![0-9A-Fa-f]{2})/.test(raw)) {
    throw new PdfLoadError("invalid-file", "The file parameter contains an invalid percent encoding.");
  }
  let value;
  try {
    value = decodeURIComponent(raw.replace(/\+/g, " "));
  } catch {
    throw new PdfLoadError("invalid-file", "The file parameter is not valid UTF-8.");
  }
  if (value.length > MAX_PARAM_DECODED_LENGTH) {
    throw new PdfLoadError("invalid-file", "The file parameter is too long.");
  }
  if (value !== value.trim()) {
    throw new PdfLoadError("invalid-file", "The file parameter must not start or end with whitespace.");
  }
  if (/[\u0000-\u001f\u007f\\]/.test(value)) {
    throw new PdfLoadError("invalid-file", "The file parameter contains characters that are not allowed.");
  }
  return value;
}

/** Resolve and validate the target before any network request. Relative values are resolved
 *  against this site's root (so `slides/a.pdf` means `/slides/a.pdf`), not against the viewer's
 *  query string. */
function resolveTarget(value) {
  // Refuse dot segments explicitly, before WHATWG URL normalization collapses them. This keeps
  // "an unusual path" a clear bad-path error instead of silently resolving to some other file.
  if (/(?:^|\/)(?:\.|%2e){1,2}(?=\/|$)/i.test(value)) {
    throw new PdfLoadError("bad-path", "The PDF path must not contain dot segments.");
  }
  let parsed;
  try {
    parsed = new URL(value, `${location.origin}/`);
  } catch {
    throw new PdfLoadError("invalid-url", "The file parameter is not a valid URL.");
  }
  if (parsed.username || parsed.password) {
    throw new PdfLoadError("credentials", "PDF links with a username or password are not allowed.");
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new PdfLoadError("protocol", "Only HTTP(S) links to this site are allowed.");
  }
  if (parsed.origin !== location.origin) {
    throw new PdfLoadError("cross-origin", "This viewer only opens PDFs from its own origin.");
  }
  if (parsed.search || parsed.hash) {
    throw new PdfLoadError("query-or-hash", "A PDF link must not include a query string or fragment.");
  }
  if (/%2f|%5c/i.test(parsed.pathname)) {
    throw new PdfLoadError("bad-path", "The file link contains an encoded path separator.");
  }
  // URL keeps a stray '%' in a pathname. Callers that URL-encode a filename containing '%' turn
  // it into a valid %25 escape here; encode any remaining stray percent signs so the request asks
  // for the literal name instead of sending malformed URL syntax.
  const pathname = parsed.pathname.replace(/%(?![0-9A-Fa-f]{2})/g, "%25");
  let decodedPath;
  try {
    decodedPath = decodeURIComponent(pathname);
  } catch {
    throw new PdfLoadError("invalid-url", "The PDF path contains an invalid percent encoding.");
  }
  if (/[\u0000-\u001f\u007f\\]/.test(decodedPath)) {
    throw new PdfLoadError("bad-path", "The PDF path contains characters that are not allowed.");
  }
  const segments = decodedPath.split("/");
  if (segments.some((part) => part === "." || part === "..")) {
    throw new PdfLoadError("bad-path", "The PDF path must not contain dot segments.");
  }
  const displayName = segments[segments.length - 1];
  if (!displayName || displayName.length > 255) {
    throw new PdfLoadError("bad-path", "The PDF filename is empty or too long.");
  }
  // Rebuild from the normalized pathname, dropping any non-default formatting URL added.
  let target;
  try {
    target = new URL(pathname, parsed.origin);
  } catch {
    throw new PdfLoadError("invalid-url", "The file parameter is not a valid URL.");
  }
  if (target.origin !== location.origin) {
    throw new PdfLoadError("cross-origin", "This viewer only opens PDFs from its own origin.");
  }
  return { target, name: displayName };
}

function hasPdfHeader(bytes) {
  const end = Math.min(bytes.length, PDF_HEADER_WINDOW);
  outer: for (let i = 0; i <= end - PDF_HEADER.length; i++) {
    for (let j = 0; j < PDF_HEADER.length; j++) {
      if (bytes[i + j] !== PDF_HEADER[j]) continue outer;
    }
    return true;
  }
  return false;
}

async function readLimited(body, controller) {
  const reader = body.getReader();
  const chunks = [];
  let head = new Uint8Array(0);
  let headerChecked = false;
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      total += value.byteLength;
      if (total > MAX_FILE_BYTES) {
        controller.abort();
        throw new PdfLoadError(
          "too-large",
          `The PDF is larger than the ${MAX_FILE_BYTES / (1024 * 1024)} MiB limit.`,
        );
      }
      chunks.push(value);
      if (!headerChecked) {
        // The %PDF- marker (if valid) must lie in the first 1024 bytes. Reject an octet-stream
        // non-PDF as soon as that window is available instead of buffering a huge non-PDF.
        const take = Math.min(value.byteLength, PDF_HEADER_WINDOW - head.length);
        if (take > 0) {
          const next = new Uint8Array(head.length + take);
          next.set(head);
          next.set(value.subarray(0, take), head.length);
          head = next;
        }
        if (head.length >= PDF_HEADER_WINDOW) {
          headerChecked = true;
          if (!hasPdfHeader(head)) {
            controller.abort();
            throw new PdfLoadError("not-pdf", "The server response is not a PDF document.");
          }
        }
      }
    }
  } catch (error) {
    if (error instanceof PdfLoadError) throw error;
    throw error;
  } finally {
    reader.releaseLock?.();
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  if (!headerChecked && !hasPdfHeader(bytes)) {
    throw new PdfLoadError("not-pdf", "The server response is not a PDF document.");
  }
  return bytes;
}

async function fetchPdf(target) {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, FETCH_TIMEOUT_MS);
  try {
    let response;
    try {
      response = await fetch(target.href, {
        method: "GET",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        referrerPolicy: "no-referrer",
        headers: { Accept: "application/pdf" },
        signal: controller.signal,
      });
    } catch (error) {
      if (timedOut) {
        throw new PdfLoadError("timeout", `Downloading the PDF took longer than ${FETCH_TIMEOUT_MS / 1000} seconds.`);
      }
      throw new PdfLoadError(
        "network",
        "The PDF could not be downloaded. Check that the link exists and try again.",
        error?.message ? String(error.message) : "",
      );
    }
    if (response.status !== 200) {
      const status = response.statusText ? `${response.status} ${response.statusText}` : String(response.status);
      throw new PdfLoadError("http-status", `The PDF server answered ${status}.`);
    }
    if (response.redirected) {
      throw new PdfLoadError("redirect", "Redirects are not allowed for PDF links.");
    }
    // Redirects are already refused above; check the URL fetch actually answered, too.
    let finalOrigin = location.origin;
    try {
      finalOrigin = new URL(response.url || target.href).origin;
    } catch {
      throw new PdfLoadError("invalid-response", "The PDF response had an invalid URL.");
    }
    if (finalOrigin !== location.origin) {
      throw new PdfLoadError("cross-origin", "The PDF response came from a different origin.");
    }
    const contentType = (response.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
    if (!PDF_TYPES.has(contentType)) {
      throw new PdfLoadError(
        "not-pdf",
        "The server did not return a PDF file.",
        contentType ? `Content-Type: ${contentType}` : "Missing Content-Type",
      );
    }
    const lengthHeader = response.headers.get("content-length");
    if (lengthHeader !== null && /^\d+$/.test(lengthHeader.trim())) {
      const declared = Number(lengthHeader.trim());
      if (declared > MAX_FILE_BYTES) {
        throw new PdfLoadError(
          "too-large",
          `The PDF is larger than the ${MAX_FILE_BYTES / (1024 * 1024)} MiB limit.`,
          `Content-Length: ${declared}`,
        );
      }
    }
    let bytes;
    if (response.body && typeof response.body.getReader === "function") {
      bytes = await readLimited(response.body, controller);
    } else {
      bytes = new Uint8Array(await response.arrayBuffer());
      if (bytes.byteLength > MAX_FILE_BYTES) {
        throw new PdfLoadError(
          "too-large",
          `The PDF is larger than the ${MAX_FILE_BYTES / (1024 * 1024)} MiB limit.`,
        );
      }
    }
    if (bytes.byteLength === 0) {
      throw new PdfLoadError("not-pdf", "The server returned an empty file.");
    }
    if (!hasPdfHeader(bytes)) {
      throw new PdfLoadError("not-pdf", "The server response is not a PDF document.");
    }
    return bytes;
  } catch (error) {
    if (error instanceof PdfLoadError) throw error;
    if (timedOut || error?.name === "AbortError") {
      throw new PdfLoadError("timeout", `Downloading the PDF took longer than ${FETCH_TIMEOUT_MS / 1000} seconds.`);
    }
    throw new PdfLoadError("network", "The PDF could not be downloaded. Check that the link exists and try again.", String(error?.message ?? error));
  } finally {
    clearTimeout(timer);
  }
}

// The small status/error layer lives in a shadow root so Darkline's global CSS and canvas keep
// their own layout. It only appears when ?file= is present and never replaces the native viewer.
const UI = (() => {
  let host = null;
  let shadow = null;
  let status = null;

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .pill, .overlay {
      font: 13px/18px ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
      -webkit-font-smoothing: antialiased; color: #18181b;
    }
    .pill {
      position: fixed; left: 50%; bottom: max(20px, env(safe-area-inset-bottom)); transform: translateX(-50%);
      display: flex; align-items: center; gap: 9px; max-width: min(92vw, 420px);
      padding: 9px 15px; border-radius: 999px; background: #ffffff; border: 1px solid rgba(0,0,0,.1);
      box-shadow: 0 6px 24px -10px rgba(0,0,0,.35); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .spinner {
      flex: none; width: 12px; height: 12px; border-radius: 50%;
      border: 2px solid rgba(10,118,89,.22); border-top-color: #0a7659; animation: spin .8s linear infinite;
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    .overlay {
      position: fixed; inset: 0; display: grid; place-items: center; overflow-y: auto;
      padding: max(24px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) max(24px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
      background: rgba(24,24,27,.24); touch-action: pan-y; pointer-events: auto;
    }
    .card {
      width: min(100%, 440px); background: #ffffff; border: 1px solid rgba(0,0,0,.09); border-radius: 16px;
      padding: 24px; box-shadow: 0 1px 2px rgba(0,0,0,.05), 0 18px 48px -18px rgba(0,0,0,.38);
    }
    h2 { margin: 0 0 8px; font-size: 18px; line-height: 24px; font-weight: 600; letter-spacing: -.01em; }
    p { margin: 0 0 10px; font-size: 14px; line-height: 21px; color: #52525b; overflow-wrap: anywhere; }
    code { display: block; margin: 12px 0 0; padding: 8px 10px; border-radius: 8px; background: #f4f4f5;
      color: #52525b; font: 11px/16px ui-monospace, SFMono-Regular, Menlo, monospace; overflow-wrap: anywhere; white-space: pre-wrap; }
    .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 18px; padding-top: 16px; border-top: 1px solid rgba(0,0,0,.09); }
    button, a.btn { appearance: none; display: inline-flex; align-items: center; justify-content: center; height: 36px;
      padding: 0 14px; border-radius: 18px; font: inherit; font-weight: 600; text-decoration: none; cursor: pointer; }
    button { border: 1px solid #0a7659; background: #0a7659; color: #fff; }
    a.btn { border: 1px solid rgba(0,0,0,.12); background: transparent; color: #18181b; }
    button:focus-visible, a.btn:focus-visible { outline: 2px solid #0a7659; outline-offset: 2px; }
    a { color: #0a7659; text-underline-offset: 2px; }
    @media (prefers-color-scheme: dark) {
      .pill { background: #161618; border-color: rgba(255,255,255,.1); color: #f3f3f1; }
      .overlay { background: rgba(0,0,0,.55); }
      .card { background: #161618; border-color: rgba(255,255,255,.1); }
      h2 { color: #f3f3f1; } p { color: #a1a1aa; }
      code { background: #222226; color: #a1a1aa; }
      .actions { border-top-color: rgba(255,255,255,.1); }
      a.btn { border-color: rgba(255,255,255,.15); color: #f3f3f1; }
      button { border-color: #3fcfa4; background: #3fcfa4; color: #07130f; }
      a { color: #3fcfa4; }
    }
  `;

  function ensure() {
    if (host?.isConnected) return;
    host = document.createElement("div");
    host.id = "pdf-viewer-remote";
    host.style.cssText = "position:fixed;inset:0;z-index:2147483647;pointer-events:none;";
    shadow = host.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = CSS;
    shadow.append(style);
    (document.body || document.documentElement).append(host);
  }

  function clear() {
    status?.remove();
    status = null;
  }

  function showLoading(name) {
    ensure();
    clear();
    status = document.createElement("div");
    status.className = "pill";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    spinner.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.textContent = `Opening ${name}...`;
    status.append(spinner, text);
    shadow.append(status);
  }

  function showError(error, target) {
    ensure();
    clear();
    shadow.querySelector(".overlay")?.remove();
    const overlay = document.createElement("div");
    overlay.className = "overlay";
    const card = document.createElement("div");
    card.className = "card";
    card.setAttribute("role", "alert");
    card.setAttribute("aria-live", "assertive");
    card.dataset.code = error?.code || "error";
    const heading = document.createElement("h2");
    heading.textContent = "Couldn't open this PDF";
    const message = document.createElement("p");
    message.textContent = error?.message || "The PDF could not be opened.";
    card.append(heading, message);
    if (error?.detail) {
      const detail = document.createElement("code");
      detail.textContent = error.detail;
      card.append(detail);
    }
    const actions = document.createElement("div");
    actions.className = "actions";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = "Try again";
    retry.dataset.action = "retry";
    retry.addEventListener("click", () => location.reload());
    actions.append(retry);
    if (target) {
      const direct = document.createElement("a");
      direct.className = "btn";
      direct.href = target.href;
      direct.target = "_blank";
      direct.rel = "noopener noreferrer";
      direct.textContent = "Open PDF directly";
      direct.dataset.action = "direct";
      actions.append(direct);
    }
    const viewer = document.createElement("a");
    viewer.href = `${location.origin}${location.pathname}`;
    viewer.textContent = "Open viewer without a file";
    viewer.dataset.action = "viewer";
    actions.append(viewer);
    card.append(actions);
    overlay.append(card);
    shadow.append(overlay);
  }

  return { showLoading, showError, clear };
})();

async function start(rawValues) {
  let target = null;
  try {
    if (rawValues.length > 1) {
      throw new PdfLoadError("duplicate-file-parameter", "The link contains more than one file parameter.");
    }
    const value = decodeFileParameter(rawValues[0]);
    const resolved = resolveTarget(value);
    target = resolved.target;
    UI.showLoading(resolved.name);
    const bytes = await fetchPdf(target);
    const bridge = globalThis.__readerPwa;
    if (!bridge || typeof bridge.launch !== "function") {
      throw new PdfLoadError("bridge", "The viewer's file bridge is not available. Reload the page and try again.");
    }
    bridge.launch(resolved.name, bytes);
    UI.clear();
  } catch (error) {
    const failure = error instanceof PdfLoadError
      ? error
      : new PdfLoadError("unexpected", "The PDF could not be opened.", String(error?.message ?? error));
    if (target) failure.detail ||= target.href;
    UI.showError(failure, target);
  }
}

function main() {
  if (started) return;
  const rawValues = rawFileParameters(location.search);
  if (rawValues.length === 0) return;
  started = true;
  void start(rawValues);
}

main();
