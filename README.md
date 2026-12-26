# pdf-viewer

A lightweight, self-hosted PDF viewer powered by Darkline's prebuilt Web application, with
URL-based PDF loading and automated upstream synchronization.

This is an **unofficial** self-hosted adaptation. It is not affiliated with, sponsored by, or
endorsed by Anomaly Innovations, Inc. Darkline and Anomaly are names/marks of their respective
owners. See [Upstream and licences](#upstream-and-licences).

## Online viewer

<https://tortrixx.github.io/pdf-viewer/>

This URL is published by the workflow in this repository; a fresh clone/fork needs its first
authorized workflow run before it exists. Open it without a `file` parameter to get Darkline's
native home screen, local file picker and editing UI.

## Open a PDF by URL

```text
https://tortrixx.github.io/pdf-viewer/?file=/slides/notes.pdf
https://tortrixx.github.io/pdf-viewer/?file=https%3A%2F%2Ftortrixx.github.io%2Fslides%2Fnotes.pdf
```

Build links with the standard URL API:

```javascript
const viewer = new URL("https://tortrixx.github.io/pdf-viewer/");
viewer.searchParams.set("file", pdfUrl);
window.location.assign(viewer);
```

- **Same-origin only.** The PDF must be on the same origin as the viewer. Root-relative paths,
  full same-origin URLs, and origin-relative paths such as `slides/notes.pdf` are accepted.
  Other origins, protocols other than HTTP(S), credentials in URLs, query strings/fragments on
  the PDF, dot segments and encoded path separators are rejected before any fetch. There is no
  CORS proxy and arbitrary external PDFs are not supported.
- The file stays on its original site. This viewer fetches it directly in the browser
  (`credentials: "omit"`, `no-referrer`, `cache: "no-store"`), checks HTTP 200, an allowed PDF
  content type, PDF `%PDF-` magic and the same-origin response URL, then hands the bytes to
  Darkline's native WASM engine. Redirects are refused (`redirect: "error"`), so a redirect
  cannot cause a request to another origin. Maximum PDF size is 100 MiB (enforced against both
  Content-Length and received bytes); download timeout is 60 seconds.
- PDFs are never written to Service Worker Cache Storage or any other persistent store.
- On failure (404, non-PDF, timeout, blocked URL, etc.) a clear overlay appears with a retry
  button, a safe same-origin "Open PDF directly" link when the URL was valid, and a way back to
  the viewer without a file.
- Without `file`, the native startup is untouched. Local open, drag-and-drop, the PWA
  `launchQueue`, editing and the upstream UI are all still Darkline's own.

## Automatic upstream sync

The project does not build Rust, WASM or a frontend. It mirrors the **prebuilt production web
build** served at <https://anoma.ly/darkline/app/> and adds only a minimal adapter. Formal
Darkline Releases contain native installers only (no complete downloadable web archive), so the
sync uses the official production deployment's compiled artifacts and validates them against its
own `sw.js` manifest. SHA-256 values are integrity checks, not independent digital signatures:

- `scripts/sync.py` discovers resources from the official `sw.js` `FILES` manifest (parsed as
  untrusted JSON, never executed), downloads the 104 precached entries plus `sw.js` and the five
  on-demand OCR runtime files into a temporary tree, verifies every upstream SHA-256, checks the
  build ID against the upstream generation rule, and confirms two snapshots agree before
  accepting the tree. A hash mismatch or a mid-sync version switch rejects the attempt; if
  upstream will not stay still, nothing is published. The formal Release is matched by
  application version only; build IDs are content digests, not commits.
- `scripts/patch.py` applies `patches/remote-pdf.js`, the small `pwa.js` launch-queue bridge,
  Google Drive degradation and the same-origin OCR model base, then regenerates the HTML
  `build-version`, Service Worker `VERSION`, all affected SHA-256 entries and the provenance
  record `version.json`. Unchanged `app.js`, `app.data` and `app_bg.wasm` bytes keep their
  original content-addressed paths; `app.data` SRI is re-verified. Every patch anchor must match
  exactly once, so an incompatible upstream change fails the run.
- The workflow runs every Monday at 09:00 Beijing time (`0 1 * * 1`) and on manual dispatch. It
  skips when the upstream build, OCR runtime and local adapter are unchanged **and** the exact
  deployed artifact has a rollback archive recorded by the previous verified deployment.
  Otherwise it
  synchronizes, verifies integrity and runs real-browser smoke tests **before** uploading a
  candidate artifact. Only that validated artifact goes to the deploy job; the live site is then
  checked against its `version.json` (all SW precached files, `sw.js` and the OCR runtime), and a
  rollback archive is recorded only after that check passes. Failures before deploy prevent
  publication. If a post-deploy live check fails or the archive is not recorded, the next run
  sees the missing marker and rebuilds/redeploys instead of skipping. A retention-cleanup failure
  after a successful archive upload leaves the valid marker; the run fails and pruning is retried
  on the next sync.
- This repository stores no WASM, whole site tree or upstream application source; the generated site is
  ignored by git. (The only upstream source text in git is the small MPL-2.0 compliance bundle
  under `licenses/sources/`.) The single deployed-version record is `/pdf-viewer/version.json`
  inside the deployed artifact itself. Verified build archives for rollback are kept as GitHub
  Release assets (`builds`, newest three builds). Run **Actions → Sync and deploy PDF Viewer →
  Run workflow** with `rollback_to=<build ID>` to restore one; the archive is checksum-verified,
  statically checked, browser-tested and live-verified before it replaces the site.

See [AGENTS.md](AGENTS.md) for the exact rules, patch anchors, security model and recovery
procedure.

## Self-hosting

The site is plain static files and needs no backend, database, proxy or custom headers.

1. Create a new public repository from this tree (a fork also works, but GitHub usually disables
   scheduled workflows in forks and may restrict workflow write permissions; enable Actions and
   the workflow's `contents: write`/`pages: write` permissions if you use a fork).
2. Edit the deployment target in `scripts/core.py` (`DEFAULT_SITE_URL`) and in
   `.github/workflows/deploy.yml` (`SITE_URL`, and replace the three
   `github.repository == 'tortrixx/pdf-viewer'` job guards with your repository), and under
   **Settings → Pages** choose **GitHub Actions** as the source. If your Pages environment
   requires approval, allow the `github-pages` environment. Keep `ARCHIVE_RELEASE` (`builds`)
   the same in the workflow env and `scripts/core.py`; `PROJECT_REPO` in `scripts/core.py` is
   the local-CLI fallback (Actions supplies `GITHUB_REPOSITORY`).
3. Run the workflow manually once (`workflow_dispatch`; set `force` if re-deploying an unchanged
   build). Subsequent runs are scheduled and manual only; there is no push-triggered loop.

Local reproduction (Python standard library for the pipeline; Playwright only for browser tests):

```bash
export UV_CACHE_DIR="$PWD/.uv-cache"
uv venv .venv --python 3.13
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m playwright install chromium

.venv/bin/python -m unittest discover -s tests -v
rm -rf .work/raw .work/site
.venv/bin/python scripts/sync.py sync --out .work/raw --meta .work/upstream.json
.venv/bin/python scripts/patch.py --site .work/raw --upstream-meta .work/upstream.json --out .work/site
.venv/bin/python scripts/verify.py --site .work/site --repo-root .
.venv/bin/python scripts/browser_check.py --site .work/site --artifacts .work/browser-artifacts
```

Preview the built site under `/pdf-viewer/`; put test PDFs beside it under `/slides/` (or let
`scripts/browser_check.py` run its own local server and generated PDFs).

## Upstream and licences

- Upstream source: <https://github.com/anomalyco/darkline> (production branch; pin/provenance is
  recorded in `version.json`). Formal releases: <https://github.com/anomalyco/darkline/releases>.
- The release correspondence recorded by sync is a version-level association (a matching formal
  release tag), not a cryptographically proven source-to-build mapping; build IDs are content
  digests. SHA-256 manifests are checksums, not signatures.
- Upstream is dual-licensed **MIT OR Apache-2.0**; both texts are in
  [licenses/upstream](licenses/upstream/). The original code in this repository is MIT
  ([LICENSE](LICENSE)).
- Third-party fonts, Rune, the MPL-2.0 `spell.wasm`/`spellbook` source, crate
  acknowledgements, OCR notes and the full unofficial/no-affiliation statement are in
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Upstream's own licence files inside the web
  build are preserved unchanged.

## Known limitations

- Only direct same-origin `.pdf` URLs are auto-loaded; cross-origin PDFs and redirects are
  deliberately refused. A `.pdf` suffix is not required: a same-origin response is accepted
  when its content type and `%PDF-` marker identify it as a PDF. Local files still open through
  the native UI.
- OCR inference is not available: the OCR runtime is mirrored, but the large PaddlePaddle models
  are not. Its model base is same-origin so it fails locally instead of calling Anomaly; the
  runtime is not precached. Self-hosters may add models under `models/` beside `ocr/` (for this
  deployment `/pdf-viewer/models/`), with the applicable Apache-2.0 notices.
- Google Drive is disabled on this origin; Anomaly's OAuth client is never used.
- Upstream registers the Service Worker only in the desktop UI path; the mobile view works for
  reading and `?file=`, but does not install an offline SW. PWA install/file-handler behavior is
  preserved but not browser-automated.
- Browser tests use Chromium (desktop and touch-enabled mobile emulation); Firefox, Safari,
  plugins, signing and full OCR/editing workflows are not end-to-end tested. The app code for
  these upstream features is kept.
- GitHub Pages does not provide custom response headers, so the upstream Cloudflare CSP and
  cache headers are not replicated. GitHub can disable scheduled workflows after 60 days of
  repository inactivity; re-enable or manually run the workflow.
- Upstream does not ship a complete per-crate licence-text bundle for its prebuilt WASM; see the
  known gap in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
