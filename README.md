# pdf-viewer

An unofficial, self-hosted PDF viewer built on [Darkline](https://github.com/anomalyco/darkline)'s
prebuilt web application. It adds one feature — opening a same-origin PDF from `?file=` — and
synchronizes itself from the official production deployment weekly, with no Rust build, backend,
proxy or database.

> **Unofficial adaptation.** Not affiliated with, sponsored by, or endorsed by Anomaly
> Innovations, Inc. "Darkline" and "Anomaly" are names/marks of their respective owners. See
> [Upstream and licences](#upstream-and-licences).

## Open the viewer

**Live:** <https://tortrixx.github.io/pdf-viewer/>

Without `file`, Darkline's native home screen, local file picker, editing UI and PWA behaviour are
unchanged. With `file`, a same-origin PDF is fetched into the native viewer; build links with `URLSearchParams`:

```text
https://tortrixx.github.io/pdf-viewer/?file=/slides/notes.pdf
https://tortrixx.github.io/pdf-viewer/?file=https%3A%2F%2Ftortrixx.github.io%2Fslides%2Fnotes.pdf
```

### Same-origin rules

- Must be same origin. Root-relative, origin-relative and full same-origin HTTP(S) values work.
  Cross-origin URLs, credentials, other protocols, target query/fragment, dot segments and encoded
  `/` or `\` in the decoded target value are refused before fetching (see [AGENTS.md](AGENTS.md)).
- **No `.pdf` suffix is required.** Accept only HTTP 200 with content type `application/pdf`,
  `application/x-pdf` or `application/octet-stream`, plus `%PDF-` in the first 1024 bytes.
- Redirects, bodies over 100 MiB (Content-Length and counted stream), and downloads over 60 s are
  refused. Requests omit credentials/referrer, use `no-store`, and PDFs never enter persistent
  storage or the Service Worker cache.
- Errors show an accessible shadow-DOM overlay with retry, a safe same-origin direct link (only
  when the target was valid), and a viewer escape link.

> Service Worker scope isolates the viewer's own precache; it is not a sandbox around same-origin
> pages you choose to open. Upstream code is the trusted runtime; SHA-256 hashes are integrity
> checks against the upstream manifest, not signatures.

## Automatic updates

Every **Monday at 09:00 Beijing time** (`0 1 * * 1`) and on manual dispatch, the workflow mirrors
Darkline's **prebuilt production web build**, validates it against upstream `sw.js` hashes, applies
the small adapter, and gates deployment on offline tests, static checks and Chromium tests. After
Pages deployment, it checks build ID, full artifact digest, every precached/OCR file and `.nojekyll`
live. Only then is a rollback archive recorded (newest three in [`builds`](https://github.com/tortrixx/pdf-viewer/releases/tag/builds));
no upstream site files are committed, and deployed `version.json` is the sole version record.

### Pause auto-updates and roll back

1. Set repository variable `AUTO_UPDATE=false` (Settings → Secrets and variables → Actions →
   Variables) to pause scheduled updates (enabled by default when unset or `true`). Paused runs skip before reading upstream; manual dispatches still work.
2. Dispatch **Actions → Sync and deploy PDF Viewer → Run workflow** with
   `rollback_to=<build ID>` from the archive release. Static checks and browser tests run before
   deployment; full live verification runs after it (a failure is not an automatic rollback).
3. Keep `AUTO_UPDATE=false` if the rollback should remain; otherwise the next scheduled run will
   normally redeploy the newer upstream. Archived builds are the rollback source.

A failed run is **not** an automatic rollback: Pages may already serve a newly deployed candidate
when live verification fails. Inspect the run summary and
[recovery rules](AGENTS.md#failure-handling-and-recovery). Archive cleanup failure can leave extra
assets; no-change runs skip, so retry pruning with a manual dispatch and `force=true`.

## Self-hosting

Static files; no backend, proxy or custom headers. Creating a new repository from this tree is
simpler than a fork (forks have restricted workflow permissions and Pages scheduling).

1. Edit `SITE_URL` in `.github/workflows/deploy.yml` and `DEFAULT_SITE_URL` in `scripts/core.py`;
   replace the `github.repository == 'tortrixx/pdf-viewer'` guards; keep `ARCHIVE_RELEASE`
   (`builds`) consistent. `PROJECT_REPO` is the local-CLI fallback.
2. Set **Settings → Pages → Source** to **GitHub Actions**; allow the `github-pages` environment
   if it requires approval.
3. Run the workflow once by `workflow_dispatch` (`force` redeploys an unchanged build).

Local checks and the full runbook are in [AGENTS.md](AGENTS.md).

## Known limitations

- OCR inference is unavailable: the five runtime files are mirrored, but models are not. The
  adapted runtime looks under same-origin `models/` and fails locally (no Anomaly request).
- Google Drive is disabled on this origin; Anomaly's OAuth client is never configured or used.
- Upstream registers a Service Worker only for desktop; mobile reading and `?file=` work without
  offline caching.
- Browser tests use Chromium (desktop and touch mobile emulation). Firefox, Safari, plugins,
  signing, OCR/editing workflows and PWA install/file handling are not end-to-end tested.
- GitHub Pages supplies no custom headers (upstream CSP/cache are not replicated), and GitHub can
  disable scheduled workflows after 60 days of repository inactivity.
- Prebuilt-WASM licensing gaps are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Upstream and licences

- Source: <https://github.com/anomalyco/darkline>; releases: <https://github.com/anomalyco/darkline/releases>.
  Sync uses production web bytes validated by their own manifest; the formal release is matched at
  version level only, not as a cryptographic source-to-build proof.
- Upstream is **MIT OR Apache-2.0** ([`licenses/upstream/`](licenses/upstream/)); original code here
  is MIT ([`LICENSE`](LICENSE)).
- Fonts, Rune, MPL-2.0 `spellbook`/`spell.wasm` source, crate acknowledgements and the full
  no-affiliation statement are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); in-build licence files are preserved.
