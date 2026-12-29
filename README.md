# pdf-viewer

An unofficial, self-hosted PDF viewer built on [Darkline](https://github.com/anomalyco/darkline)'s
prebuilt web application. It adds one feature — opening a same-origin PDF from `?file=` — and
synchronizes itself from the official production deployment weekly, with no Rust build, backend,
proxy or database.

> **Unofficial adaptation.** Not affiliated with, sponsored by, or endorsed by Anomaly
> Innovations, Inc. "Darkline" and "Anomaly" are names/marks of their respective owners. See
> [Upstream and licences](#upstream-and-licences).

## [Open the viewer](https://tortrixx.github.io/pdf-viewer/)

Open a local file from the native home screen, or link to a PDF on the same origin.
Paths resolve from the origin root. For example, both links open the same slides.

```text
https://tortrixx.github.io/pdf-viewer/?file=/slides/26-09-30.pdf
https://tortrixx.github.io/pdf-viewer/?file=https%3A%2F%2Ftortrixx.github.io%2Fslides%2F26-09-30.pdf
```

- Use `URLSearchParams` to encode one `file` value. Avoid credentials, redirects, query
  strings, fragments, dot segments and encoded path separators in the target URL.
- The loader requests HTTP(S) without cookies or referrer. It requires a streaming HTTP 200
  response, `application/pdf`, `application/x-pdf` or `application/octet-stream` and a `%PDF-`
  marker in the first 1024 bytes. The limits
  are 100 MiB and 60 seconds. A matching header cannot guarantee a readable document.
- The loader does not persist PDF bytes. Reloading fetches the file again. The error
  panel’s direct link opens a normal browser tab, where cookies and redirects can apply.
- Use an origin you trust. The viewer runs upstream code with access to that origin.
  The Service Worker uses a path-specific cache. Sites on the same origin share browser storage.

## Updates and recovery

[Actions](https://github.com/tortrixx/pdf-viewer/actions/workflows/deploy.yml) checks for
updates on Mondays at 09:00 Beijing time and on manual dispatch. Changed builds pass offline,
static and Chromium checks before publication. After live verification, the
[rollback archives](https://github.com/tortrixx/pdf-viewer/releases/tag/builds) keep the
last synced build and the two most recently uploaded other builds. Rollback leaves them unchanged.
Repeat deployments reuse a matching rollback archive. If GitHub cannot confirm the
archive status during an unchanged check, the check fails before deployment.
A changed spell module requires review of the corresponding MPL source.

Set the Actions repository variable `AUTO_UPDATE=false` to pause scheduled updates.
Paused runs skip checkout, Python setup, tests and site checks. The weekly keepalive still runs.
To restore a build, run **Sync and deploy PDF Viewer** on main with its `rollback_to` build ID.
Restoring an adapter 1 build also restores its original OCR runtime without models.
Keep updates paused to stay on that build. Manual runs still work.

GitHub can [disable scheduled workflows](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)
after 60 days of repository inactivity. Each weekly run requests re-enablement without
creating a commit. GitHub does not guarantee that this resets the inactivity timer. If scheduling stops
due to inactivity, open **Actions → Sync and deploy PDF Viewer → Enable workflow**.

A failed live check may leave the new build online. Recovery is manual. Use `force=true`
to rerun synchronization or retry archive cleanup. See the [recovery guide](AGENTS.md#failure-handling-and-recovery).

## Self-hosting

Use a public repository with a `main` branch and GitHub Actions enabled.

1. Edit `SITE_URL` in `.github/workflows/deploy.yml` and `DEFAULT_SITE_URL` in `scripts/core.py`;
   replace the `github.repository == 'tortrixx/pdf-viewer'` guards; keep `ARCHIVE_RELEASE`
   (`builds`) consistent. Update the `PROJECT_REPO` fallback and keep the notices URL in
   `scripts/patch.py` and `scripts/verify.py` aligned with the sources you distribute.
2. Set **Settings → Pages → Source** to **GitHub Actions**; allow the `github-pages` environment
   if it requires approval.
3. Run the workflow once by `workflow_dispatch` (`force` redeploys an unchanged build).

Local checks and the full runbook are in [AGENTS.md](AGENTS.md).

## Known limitations

- Scanned pages remain readable as images. OCR controls may still appear, but the mirror
  omits the recognition runtime and models. Search and selection require embedded text.
- Google Drive is disabled on this origin. The adapter blocks use of Anomaly’s OAuth client.
- Desktop installs the upstream offline cache, including signing and plugin files.
  Mobile uses the browser’s HTTP cache. Large app files may download again on repeat visits.
- The viewer receives a complete PDF before opening it. Large documents can still require
  substantial memory for decoding and rendering.
- Browser tests use Chromium (desktop and touch mobile emulation). Firefox, Safari, plugins,
  signing, OCR/editing workflows and PWA install/file handling are not end-to-end tested.
- GitHub Pages supplies no custom headers (upstream CSP/cache are not replicated).
- Prebuilt-WASM licensing gaps are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Upstream and licences

- Source: <https://github.com/anomalyco/darkline>; releases: <https://github.com/anomalyco/darkline/releases>.
  Sync uses production web bytes validated by their own manifest; the formal release is matched at
  version level only, not as a cryptographic source-to-build proof.
- Upstream is **MIT OR Apache-2.0** ([`licenses/upstream/`](licenses/upstream/)); original code here
  is MIT ([`LICENSE`](LICENSE)).
- Fonts, Rune, MPL-2.0 `spellbook`/`spell.wasm` source, crate acknowledgements and the full
  no-affiliation statement are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); in-build licence files are preserved.
