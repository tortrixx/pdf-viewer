# Engineering guide for pdf-viewer

This file is the operating manual for maintainers and coding agents. The README is the user-facing
overview; this file records the rules that keep the mirror small, reproducible and safe.

## Scope and hard constraints

- `pdf-viewer` is an unofficial static mirror of Darkline's **prebuilt** production web app with
  one added feature: `?file=<same-origin PDF>` auto-load. It is not a Darkline fork or rebuild.
- Never compile Rust/WASM, install Rust/Cargo/wasm-bindgen/Binaryen, or fetch a source tree to build
  it. Do not add a frontend framework, bundler, backend, database, PDF proxy, CORS relay or file
  upload/storage service. No paid runners or cloud services; use the standard `ubuntu-24.04`
  GitHub-hosted runner.
- Only production `https://anoma.ly/darkline/app/` is synchronized. Never follow `dev.anoma.ly` or
  dev preview builds. Release assets (native installers) are not mirrored.
- Never commit the generated site, WASM, fonts, upstream application/site source or browser
  artifacts to git. `dist/`, `.work/`, `.venv/`, archives and test outputs are ignored. The only
  upstream source text in git is the small MPL-2.0 compliance bundle under `licenses/sources/`.
  Large durable rollback archives are bounded GitHub Release assets, not git history.
- Do not modify sibling projects (`slides`, `blog`, etc.). Do not create a remote repository,
  push, publish a Release, or deploy Pages without explicit authorization from the owner. Local
  commits are fine.
- Preserve upstream native UI and functionality. The only user-facing addition is the URL loader
  and its failure UI; the only degradations are Google Drive (unavailable on our origin) and OCR
  models (not mirrored).

## Repository map

| Path | Role |
|---|---|
| `scripts/core.py` | Constants, path/URL safety, SW manifest parse, build-ID/artifact-digest rules, adapter fingerprint. |
| `scripts/sync.py` | `check` (update decision + deployed record) and `sync` (safe, two-phase download into a raw tree + `upstream.json`). |
| `scripts/patch.py` | Exact-anchor adaptation of the raw tree and upstream-compatible re-stamping. |
| `patches/remote-pdf.js` | The only new runtime module: URL validation, fetch, PDF checks, error UI, bridge call. |
| `scripts/verify.py` | `static` verification of a built tree; `live` verification of every SW precached file, `sw.js`, OCR runtime and `.nojekyll` on GitHub Pages, with a full-tree digest bound to the candidate. |
| `scripts/archive.py` | Deterministic rollback `pack` and safe `restore` (filename digest + internal digest + static verify). |
| `scripts/browser_check.py` | Self-contained local server + Chromium desktop/mobile/SW/security/render tests (generated PDFs, pixel proof). |
| `tests/` | Offline `unittest` fixtures and tests for update decisions, sync, patch, verify, archive and workflow guardrails. |
| `.github/workflows/deploy.yml` | Weekly/manual sync → verify → test → deploy → live verify → bounded archive. |
| `licenses/`, `THIRD_PARTY_NOTICES.md`, `LICENSE` | Attribution, upstream terms, MPL source. |

## Build/integrity rules (must stay in sync with upstream)

Upstream `scripts/web.sh` (production v1.6.0) defines the rules reproduced by `core.py`:

Formal Darkline Releases publish native installers only; no official downloadable complete web
build archive was found. The mirror therefore starts from the official production web deployment
(`/darkline/app/`) and validates its prebuilt files against the deployment's own `sw.js` hashes.
These SHA-256 values are integrity checks, not independent digital signatures; there is no
signing key or third-party attestation. The formal Release tag association is version-level only.

1. `FILES` = `./` first, then every served file sorted by POSIX path. Per path: `{"path", "sha256",
   "type"}`. Excluded from precache and from the build hash: root `index.html`, `sw.js`,
   `reload.js`, hidden paths, `*.d.ts`, and everything under `ocr/` or `models/` (plus
   `*.onnx*`, `*.rten`). Our local `version.json`, `.nojekyll` and `ocr/` are likewise excluded.
   `remote-pdf.js` is a new served file and **is** in `FILES`.
2. `type` = `.html` text/html; charset=utf-8, `.js` text/javascript; charset=utf-8, `.wasm`
   application/wasm, `.png` image/png, `.webmanifest` application/manifest+json, `.ttf` font/ttf,
   `.woff2` font/woff2, `.json` application/json, `.css` text/css; charset=utf-8, `.svg`
   image/svg+xml; everything else `application/octet-stream`.
3. The build digest is computed over: the **un-stamped** SW template (with `%VERSION%` and
   `%PRECACHE%` placeholders) + NUL + the **pre-version** HTML (still containing `%VERSION%`),
   then for each sorted served file NUL + path + NUL + sha256. The build ID is
   `<app-version>+<first 12 hex of that SHA-256>`.
4. Only after that: stamp HTML `<meta name="build-version">`; hash the **stamped** HTML as the
   `./` FILES entry; stamp SW `VERSION` and the JSON `FILES` array with `json.dumps(..., indent=2)`
   (Python defaults). `sw.js` is not in its own `FILES`.
5. `sw.js` `VERSION` and HTML `build-version` must remain equal. `pwa.js` reads the HTML meta; the
   updater reads the SW version. A wrong order produces a mismatched or broken update.

Verified against the live build: reconstructing the SW template and pre-version page from
`1.6.0+ef2f808b8ca7` reproduced the exact build ID; re-stamping the production template produced
byte-identical `sw.js`. `scripts/patch.py` independently re-parses its own output and
`scripts/verify.py` repeats the rule on every build.

`assets.json` is stale pre-optimization metadata from upstream; it is still a precached file and
must be mirrored/hashed, but never use it as the source of truth for hashes. Always use `sw.js`.

## Sync process (`scripts/sync.py`)

- **Discovery:** fetch the production `index.html` and `sw.js` with cache-busting, parse the
  `FILES` array as JSON (never `eval`/execute downloaded JS). The path, SHA-256 and type are
  validated. `index.html` must match the `./` entry, the wasm path must be
  `wasm/<sha256>/app_bg.wasm` with matching `wasm-bytes`, and the whole build digest is
  recomputed before trusting the snapshot.
- **Coverage:** all manifest entries (app, snippets, fonts, locales, plugins, sign, spell, icons,
  licenses, assets) plus `sw.js` and the five on-demand OCR runtime files in
  `core.EXTRA_RESOURCES`. Required critical paths/prefixes are asserted; missing coverage fails.
  OCR models are intentionally not fetched. Upstream `reload.js`/`.d.ts`/`.stamp` do not exist
  on the live site and are not mirrored.
- **Safe download:** only HTTPS `anoma.ly` under `/darkline/app/`; redirects must stay on that
  origin/path; no credentials; 45 s timeout, 4 bounded attempts; per-file 64 MiB (16 MiB for OCR
  extras), total 256 MiB, at most 256 entries. Paths reject absolute paths, `..`, dot/hidden
  segments, backslashes, `%`, query/fragment and reserved names. Files are written only under the
  staging tree after passing validation. No JS is executed.
- **Two-phase version consistency:** an initial snapshot (index + sw + extras) and a final
  snapshot bracket the full download. Hashes are checked against the initial manifest; any
  mismatch, 404/network failure during the attempt, or different final snapshot is treated as a
  moving upstream. The entire attempt is discarded and retried up to 3 times; if upstream never
  settles, sync fails and creates no output. `out` and `meta` are only moved into place after
  everything passes. All attempts use fresh temporary directories.
- **Upstream vs extras integrity:** upstream precached entries are certified by the upstream
  `sw.js` SHA-256. OCR runtime files are outside that manifest: their source URLs and actual
  hashes are recorded, `upstream_manifest: false`, and they are never described as
  upstream-SW-certified. `extras_sha256` is part of the update fingerprint, so an OCR-only
  upstream change still triggers a rebuild.
- **Release mapping:** best effort via GitHub API. Only a formal (non-draft, non-prerelease)
  release whose tag exactly matches the app version is recorded. The release's tag commit,
  production branch head, and note are stored; a build ID is never called a commit SHA. A newer
  formal release that does not match the live app version is reported as `latest_formal_tag` but
  never mixed into the downloaded build. GitHub API failure records `status: unavailable` and
  does not block syncing the verified production build.
- `check` reads the live site's `version.json`, `index.html` and `sw.js`, verifies they are
  mutually consistent, and compares upstream build ID, SW/index/manifest hashes, OCR extras
  digest, adapter version and adapter fingerprint. Only if all match **and** the exact deployed
  artifact (`build_id` + `artifact_digest`) has its rollback archive in the `builds` release does
  it return `changed=false`. The archive is written only after deploy + live verification, so a
  missing marker means a previous post-deploy check/archive failed; the next run rebuilds and
  redeploys to heal it. Force, missing/deployed-mismatch, or any difference rebuilds. This check is
  deliberately cheap: it reads the live record/index/SW and release asset list, not every live
  file (see "Skip semantics and accepted limits" below).

## Adaptation rules (`scripts/patch.py`, `patches/remote-pdf.js`)

Every textual hunk is an exact literal replacement and must match **exactly once**; a changed
anchor raises `PatchError` and produces no output. Never replace this with fuzzy matching,
regex over bundled JS, or a silent fallback. When upstream changes an anchor:

1. Read the new upstream source at the matching production commit and understand the change.
2. Update the anchor and the corresponding fixture in `tests/support.py` (the fixture uses the
   real anchor text deliberately).
3. Bump `ADAPTER_VERSION` in `scripts/core.py` only for a meaningful adapter compatibility
   change; the content fingerprint (remote-pdf.js + patch.py + core.py) always triggers rebuilds.
4. Re-run the full local pipeline + tests. Do not disable a test to make sync pass.

Anchors and intended edits:

- `pwa.js`: insert a `launch(name, bytes)` method after `takeLaunched` in `__readerPwa`. It
  pushes `[name, Uint8Array]` onto the existing `launched` array and calls `tell()`. Do not call
  `listen()` (it is a single listener slot owned by the app); do not change `takeLaunched`,
  launchQueue, updater state, SW registration or `beforeunload`.
- `index.html`: add `<script type="module" src="./remote-pdf.js"></script>` **between** pwa.js
  and boot.js; replace the first-visit notice fine print. Module order matters: pwa.js defines
  `__readerPwa`, remote-pdf.js starts its fetch, boot.js then begins WASM startup.
- `drive.js`: gate `clientId()` on `anoma.ly`/`www.anoma.ly`/`dev.anoma.ly`; `prepare`, `signIn`,
  `open`, `upload` reject locally when `clientId()` is empty. `index.html`'s
  `google-client-id` meta must remain empty; `patch.py` refuses a non-empty upstream value and
  `verify.py` re-asserts it. Enabling Drive is out of scope and would require a deliberate fork
  with your own OAuth client plus matching verification/test changes.
- `ocr/ocr-storage.js`: `DEFAULT_MODEL_BASE = new URL("../models/", import.meta.url).href`.
  It is not in the SW manifest; changing it changes only our extras list and artifact digest.
  Never re-add a call to Anomaly's release service.
- Add `remote-pdf.js` byte-for-byte from `patches/remote-pdf.js`, `.nojekyll`, then `version.json`.

`remote-pdf.js` requirements (keep in sync with browser tests):

- One-shot per page load (`started` guard); absent/empty? `file` absent keeps native startup;
  empty `file=` is an explicit invalid-link error.
- Raw query parsing validates percent escapes and duplicates before decoding; accepts `+`/`%20`
  as space, valid UTF-8/Unicode, and filenames containing literal `%` when properly encoded as
  `%25`. The decoded target value is parsed as a URL, so a literal sequence that looks like a
  valid escape must itself be encoded in that value (`report%2520.pdf` for the literal
  `report%20.pdf`; the query layer then encodes `%` as `%25`).
- Resolves relative values against the site root (`location.origin + "/"`). Target must be HTTP(S)
  same-origin, no credentials, no search/hash, no dot segments (literal or `%2e`), no encoded
  `/`/`\` in the decoded target value (a raw query `%2F` is normal query encoding of a path
  separator; only a still-encoded `%252F` is rejected), filename non-empty/≤255 chars. A `.pdf`
  suffix is not required: content type and `%PDF-` magic decide; non-PDF responses are rejected
  with a clear error.
- Fetch: GET, `credentials: "omit"`, `cache: "no-store"`, `redirect: "error"`,
  `referrerPolicy: "no-referrer"`, `signal` with 60 s timeout. Status must be exactly 200;
  redirects are rejected; response URL origin is checked again; content type must be
  `application/pdf`, `application/x-pdf` or `application/octet-stream`; `%PDF-` must occur in
  the first 1024 bytes (checked as soon as that window arrives, so octet-stream non-PDFs are not
  buffered). 100 MiB maximum is enforced from Content-Length and while reading the body; actual
  bytes are counted.
- On success call `globalThis.__readerPwa.launch(name, bytes)`. The native desktop/mobile polls
  drain `takeLaunched()` and open the file. No SW cache, IndexedDB, localStorage of PDF bytes or
  backend is involved. Do not mutate the URL on success/failure; reload/deep links re-fetch.
- Error overlay is isolated in a shadow root, has role=alert, clear message, retry, a direct link
  only for a validated same-origin target, and a viewer escape link. Never put untrusted values
  into `innerHTML`; use `textContent`.

## Service Worker and GitHub Pages

- SW registration is inside upstream `pwa.js` (`./sw.js`, scope `./`, `updateViaCache: "none"`);
  only the desktop app calls `__readerPwa.start()` via the upstream updater. Mobile view does not
  register a SW (upstream behavior) — do not force it without addressing the missing mobile
  update UI.
- Cache name `reader-app:<scope pathname>:<build ID>`; activation deletes only keys with that
  prefix except the current build. Never clear unrelated caches. The fetch handler serves only
  `BY_URL` entries and ignores query strings; PDF URLs outside the scope are untouched.
- Keep the upstream SHA-256 verification, `SKIP_WAITING`/`GET_VERSION`, waiting-update behavior
  and unsaved-change gating intact. Do not weaken `sw.js` to make installs pass; fix hashes.
- Everything is relative. Do not add root-absolute paths. GitHub Pages supplies `application/wasm`
  for `.wasm`; test it. No `_headers`, Cloudflare worker, R2, or custom response headers: do not
  depend on CSP/HSTS/cache headers. `.nojekyll` is added at the site root.
- `manifest.webmanifest` must keep `id`, `start_url`, `scope` as `./`. `notice.js` and app storage
  keys are scoped by the viewer path.
- Test everything under `/pdf-viewer/`; also test SW registration scope, cache isolation, offline
  boot, 404/non-PDF URLs, redirect refusal and mobile.

## Version record, failure protection, rollback

- **Single success record:** `version.json` inside the deployed artifact. It contains the local
  build ID, adapter version/fingerprint, upstream build ID/release/production evidence, upstream
  hashes/sizes, local SW/index/manifest hashes, extras provenance and `artifact_digest` (over the
  whole tree excluding `version.json`; `.nojekyll` is included). It is generated only after
  patch/static checks, travels with the artifact, and is authoritative only after the deploy job
  proves that the live tree matches the candidate and the archive job records the exact
  `pdf-viewer-<build_id>-<artifact_digest>.tar.gz`. That exact asset is the durable verification
  marker used by `check` on later runs. There is no separate mutable deployment state file and no
  auto-commit.
- **End-to-end digest binding:** the build job outputs `build_id` and `artifact_digest` only after
  static and browser verification. The deploy job downloads the candidate, re-runs static
  verification and refuses to publish unless both values equal the recorded build outputs. It
  then passes both to `verify.py live --expected-build ... --expected-artifact-digest ...`. The
  live verifier requires the live `version.json` to declare both expected values and the exact
  five `core.EXTRA_RESOURCES` entries/`extras_sha256`, fetches every SW precached file, `sw.js`,
  every OCR runtime file and `.nojekyll`, verifies each hash (and wasm magic), and recomputes
  `artifact_digest` from the bytes it actually fetched via `core.artifact_digest_from_hashes`; it
  fails unless that equals the candidate digest. The archive job re-runs static verification
  through `archive.py pack` and refuses to upload unless the packed name equals
  `pdf-viewer-<build_id>-<artifact_digest>.tar.gz`. Thus a same-build OCR-only revision (same
  build ID, different tree digest) or a modified OCR list cannot be accepted or archived as the
  candidate.
- **Skip semantics and accepted limits:** `sync.py check` reads the upstream snapshot twice and
  the live `version.json`/`index.html`/`sw.js` plus the release asset list; it does not re-fetch
  the whole live tree. A matching record plus archived marker proves that the exact artifact
  passed full live verification and was archived once; it is not a fresh byte recheck of the CDN
  on every skip. If a previously archived tree is later corrupted in place, or a forced redeploy
  of an already-archived artifact fails live verification, the old marker remains and a no-change
  check will not detect it. Recovery is a manual `force=true` run or `rollback_to` (below).
- **No automatic rollback:** a failed Action never swaps an older archive back by itself.
  GitHub's failed-run notification is the alert; deploy/archive failure steps write a summary
  with the expected build/digest and manual recovery commands. Automatic rollback would need
  another deployment loop and more state; the verified archive + manual `rollback_to` path is the
  supported recovery.
- **Trust boundaries:** same-origin `?file=` can read any same-origin PDF the browser could
  already request; it is not an access-control boundary, and the Service Worker scope is not a
  sandbox around upstream code. Upstream bytes are trusted as the application runtime after the
  manifest/build checks; SHA-256 values are integrity checks, not signatures. The `builds`
  release is trusted deployment state: an actor with repository `contents: write` can replace its
  assets, and `rollback_to` selects the newest archive for that build ID. Archive digests and
  static verification detect corruption/accidental mismatch, not an authorized malicious
  replacement; treat write access to `main` and Releases as deployment authority.
- **Rollback:** after a successful normal sync deploy, the archive job (needs build + deploy)
  packs the tested site into `pdf-viewer-<build_id>-<artifact_digest>.tar.gz`, uploads it to the
  `builds` release, and keeps the newest 3 builds (one archive per build ID; older same-build
  OCR revisions are removed). `workflow_dispatch` with `rollback_to` selects the newest matching
  asset, downloads it into a clean directory, and `archive.py restore` checks path safety, regular
  files only, compressed-archive, per-file, total-size and member-count limits, filename digest,
  `version.json`, recomputed tree digest and full static verification before browser tests/deploy.
  It never re-downloads old upstream resources.
  **A rollback is not sticky by itself:** unless the older hash is still the current upstream
  snapshot, the next scheduled run sees a mismatch and redeploys the newer build. Set Repository
  Variable `AUTO_UPDATE=false` to pause scheduled updates before/after the rollback; manual
  `workflow_dispatch` (normal/`force`/`rollback_to`) is unaffected. Unset/`true` resumes weekly
  updates. Retention means very old builds are not promised as a rollback source.
- Never store large archives as Actions artifacts as the only copy (they expire); the release is
  durable and bounded. Do not commit archives or wasm to git.

### Failure handling and recovery

| Point of failure | Live site and marker | Outcome / recovery |
|---|---|---|
| Plan, sync, patch, static/browser tests, candidate preflight, or artifact upload | Pages unchanged; no archive job runs; prior site/marker unchanged. | Run fails before publication. Fix and rerun (or manual rollback if the live site needs restoring). |
| `Deploy to GitHub Pages` action fails | Publication did not complete; Pages state is unverified. No archive job runs. | Rerun; inspect `$SITE_URL/version.json`; manual `rollback_to` restores a known-good archive if needed. |
| Pages deploy succeeds, live verification fails | New or partially propagated tree may already be live. No new marker is recorded for the candidate (unless an identical build+digest was already archived). | Run fails and archive job is skipped; **not** an automatic rollback. Inspect the failure summary; dispatch `rollback_to=<known-good build>` (set `AUTO_UPDATE=false` to pin it) or fix and retry with `force=true`. A later check rebuilds/redeploys when the live record differs from upstream or the exact marker is missing. |
| Live verification succeeds, archive pack/upload fails | Verified candidate is live; the exact marker is missing (unless the same build+digest name already existed). | Archive job fails and writes a recovery summary. Next scheduled/manual check rebuilds/redeploys because the exact marker is missing; `force=true` retries immediately. |
| Archive uploaded (marker exists), retention cleanup fails | Verified site is live; marker present; extra old assets may remain. | Run fails. A no-change run skips and does **not** retry pruning; retry with `workflow_dispatch force=true` or at the next actual sync. |

- Failure summaries never claim automatic rollback; they list the expected candidate
  build/digest and explain how to inspect the site, use `rollback_to`, pin with
  `AUTO_UPDATE=false`, or retry with `force=true`.

## Workflow rules (`.github/workflows/deploy.yml`)

- Triggers: Monday `0 1 * * 1` (09:00 Beijing) and `workflow_dispatch` (`force`, `rollback_to`).
  No `push`/`pull_request` trigger; no auto-commit; no loop.
- **Pause automatic updates:** the plan step checks Repository Variable `vars.AUTO_UPDATE` only for
  `schedule` runs; when it equals `false` (case-insensitive), it outputs `mode=skip` and
  `skip_kind=auto-update-paused` before any upstream or deployed-site read. Unset/`true` enables
  weekly updates. The `rollback_to` branch is evaluated first, and `workflow_dispatch` is never
  paused, so manual update and rollback remain available. The paused skip summary is distinct from
  the unchanged-site summary and must not claim the live archive was verified.
- **Concurrency:** the top-level `pdf-viewer-pages` group with `cancel-in-progress: false`
  serializes all runs of this workflow, so manual and scheduled runs (including rollback restore
  and archive pruning) never overlap. A running run is not cancelled; a newer pending run may
  replace an older pending one.
- Top-level `permissions: {}`. Jobs only run for `tortrixx/pdf-viewer` on `main`. Build/test has
  `contents: read` only. Deploy gets `pages: write`, `id-token: write`, `actions: read`,
  `contents: read`. Archive gets `contents: write`, `actions: read`; it runs only after build +
  deploy succeed. Deploy uses the `github-pages` environment.
- All third-party Actions are pinned to full commit SHAs with version comments; update them
  deliberately. Use `astral-sh/setup-uv` (pinned) to create the Python 3.13 venv, then pinned
  `requirements-dev.txt`. No Rust toolchain or paid runners.
- The workflow sets top-level `defaults.run.shell: bash` so GitHub runs bash with `-eo pipefail`.
  Many steps pipe verifiers/browser tests into `tee`; without pipefail a failure would be masked.
  Keep this default (or set `shell: bash` on every piped step) and keep `set -euo pipefail` in
  multi-line shell steps.
- The deploy and archive jobs deliberately use the runner's stdlib `python3` (3.12 on Ubuntu
  24.04) for `verify.py live` and `archive.py`; those modules and `core.py` are standard-library
  only and 3.12-compatible. Build/test uses the uv-managed Python 3.13 venv.
- Build job order: checkout → uv → venv → offline tests → plan (rollback/sync/skip) → Playwright
  install (not on skip) → sync or restore → patch → static verify → browser tests → record
  candidate outputs → upload `pdf-viewer-site` artifact. Browser failure uploads evidence and
  stops; deploy cannot see an untested artifact.
- Deploy order: checkout helper scripts → download artifact → re-run static verify and require
  candidate build/digest to match build outputs → configure-pages → upload-pages-artifact →
  deploy-pages → full live verification of build ID + full artifact digest (with `.nojekyll` and
  recomputed tree digest) → summary. On live-verification failure a step summary says the site
  may already be new, that no automatic rollback happens, and how to use `rollback_to`; a failure
  before live verification gets a separate incomplete-deployment summary. Archive job runs only
  for `mode == sync`; rollback runs don't disturb retention.
- Archive job order: pack with static verification → require packed filename to equal the
  candidate build/digest → upload/replace the exact release asset → list and prune to the newest 3
  builds. Failure after upload leaves the valid marker; a no-change run will skip, so pruning is
  only retried by a later sync-mode run (`force=true`). A failure summary states these cases and
  the manual recovery path.
- A skip run exits successfully with a job summary; no full sync, Playwright install or deploy
  occurs. A paused scheduled skip performs no upstream or deployed-site reads; an unchanged skip
  reads the upstream snapshot twice (index, sw.js and the five OCR runtime files), the live
  version/index/sw record and the release archive list.
- Bump `ADAPTER_VERSION` when appropriate; the fingerprint covers `patches/remote-pdf.js`,
  `scripts/patch.py`, `scripts/core.py`, so edits there trigger a rebuild automatically.

## Tests and review checklist

```bash
.venv/bin/python -m unittest discover -s tests -v          # offline, fast (workflow step)
.venv/bin/python scripts/verify.py --site .work/site --repo-root .
.venv/bin/python scripts/browser_check.py --site .work/site --artifacts .work/browser-artifacts
.venv/bin/actionlint -shellcheck "$PWD/.venv/bin/shellcheck" .github/workflows/deploy.yml
```

- Offline tests cover: unchanged skip, adapter-only rebuild, upstream change, OCR-only change,
  broken deployed record, hash mismatch, mid-sync switch retry and persistent switch failure,
  release mapping (not fabricated), anchor failure (pwa/drive), tampered raw tree, patch
  restamp + only-intended-files, duplicate-extra rejection, static tamper detection, archive
  roundtrip/tamper/path traversal/compressed-size and member-count caps, live verification
  candidate-digest binding (same build ID with changed OCR runtime), recomputed tree digest with
  `.nojekyll`, OCR-list validation, and workflow guardrails (digest binding, AUTO_UPDATE, failure
  summaries). The current suite has 42 tests.
- Browser tests cover: native home + notice, local file open via Mod+O, SW install/cache count,
  stale same-scope cleanup, sibling cache preservation, offline boot, relative/full URL auto-load,
  refresh/reload one-shot behavior, slow-fetch listener race, real rendered pixels and native
  open log, Unicode/space/%/accented/uppercase names, extensionless + octet-stream valid PDFs,
  error UI + direct link, 404/HTML/fake magic/text-plain, cross-origin + same-origin redirect
  refusal with other-origin hit count 0, dangerous URLs, credentials, duplicates/empty/malformed
  params, Content-Length and streamed size limits, Drive/OCR same-origin degradation, mobile
  auto-load + native home + error.
- When changing anything, re-run tests, static verify, browser check and actionlint. Update
  tests/fixtures with the code. Independent review should check for over-engineering, stale
  docs, unverified claims, secret/token exposure and excessive permissions.

## Licensing / release checklist

- Keep upstream LICENSE-MIT/APACHE texts, all bundled web licence files, Inter/IBM Plex font
  notices, Rune notices, MPL-2.0 + spellbook/spell-wasm source, acknowledgements list and
  THIRD_PARTY_NOTICES accurate. Do not claim full per-crate texts where upstream does not ship
  them. Do not distribute OCR models without Apache-2.0 NOTICE/manifest/attribution; do not
  re-enable Anomaly's OAuth client.
- Before publishing anything new: verify terms still permit redistribution; if upstream changes
  assets/licences, update notices and the source/notices bundle before deploying.

## Initial verified snapshot (2026-12-26)

- Upstream live web build: `1.6.0+ef2f808b8ca7`; formal Release `v1.6.0`; tag commit
  `bcbc83be…`; production commit `d4bd02a…`. 104 precache entries + `sw.js` + 5 OCR runtime
  files; upstream download 50,434,525 bytes (48.10 MiB raw tree) in ~34.5 s locally.
- Local adapter build for that snapshot: `1.6.0+e1c154c73240`; 113 files / 50,483,279 bytes
  (48.14 MiB), 105 precache entries; `app_bg.wasm` SHA-256
  `e67a472ace2dd1cf8ef99a4568096dfe1a4b28846e5bd15e54ee454f047b300d` unchanged; `app.data`
  SHA-256 `d51ec539…` unchanged; artifact digest `4278618c…`. Offline tests: 35 pass. Browser
  suite: 30 records pass in ~31 s (Chromium). Archive pack: 21,384,036 bytes (~20.4 MiB).
- Deployed on 2026-12-26 via GitHub Actions run `51959268141` (workflow_dispatch on commit
  `ad74ff0`), all jobs green. Independent `verify.py live` verified 111 fetched resources
  (50,455,691 bytes) against the live `version.json`; live Chromium checks passed for native
  boot, SW install (105 cached entries, wasm `application/wasm`), relative and full encoded
  `?file=` auto-load using `/slides/26-09-30.pdf`, 404 error UI, and mobile
  `?view=mobile&file=/slides/template.pdf`. The `builds` release asset was downloaded, restored
  and statically verified. A subsequent `sync.py check` returned `changed=false` because the
  exact archive marker exists.
- The no-change and rollback paths were then exercised on real Actions (both on commit
  `f50cc06`): run `51959924584` returned `changed=false`, skipped Playwright/sync/static/browser,
  and left deploy+archive skipped; run `51960038470` with `rollback_to=1.6.0+e1c154c73240`
  restored the archived asset, re-ran the browser suite, redeployed the same verified artifact,
  passed full live verification, and left the `builds` release untouched (newest 3 retention).
- The previous deployed artifact `1.6.0+e1c154c73240` / digest `4278618c…` (commits `ad74ff0`,
  `f50cc06`, `8103a80`) was superseded by run `51965772748`; its archive remains in the release
  as the older rollback build.
- The stabilization audit (merged commits `7bb0386` and `3d70a9d`) was pushed to `origin/main` and
  validated by real Actions run `51965772748` on 2026-12-26 (workflow_dispatch on `3d70a9d`), all
  jobs green: build-and-test, deploy and archive. The preflight reported `changed=true` only
  because the adapter fingerprint changed. Candidate: `1.6.0+7ace08038c1b`, digest
  `55dc246eb35bcc61ef5be04fdc3af85710b30a06f3f5b46b29341e74b52c55ec`, 113 files / 50,483,293
  bytes (105 precache, 5 OCR extras), adapter fingerprint `1f01a4a8…`; its `adapter.modified`
  lists `sw.js`. The build job ran 42 offline tests and 30 Chromium records (58.1 s in CI);
  deploy preflight matched the recorded outputs, and live verification fetched 112 resources /
  50,455,690 bytes including `.nojekyll` and reproduced the candidate digest. The archive job
  recorded `pdf-viewer-1.6.0+7ace08038c1b-55dc246e…tar.gz` (21,384,078 bytes; GitHub asset
  digest `sha256:250adc2…`) beside the previous archive in the `builds` release. The new asset
  was downloaded and `archive.py restore` passed (113 files / 50,483,293 bytes, static verify
  included). `AUTO_UPDATE` remains unset (weekly updates enabled); the paused-schedule path and
  the failure-recovery paths have not yet been exercised on real Actions.
- These numbers are historical evidence, not constants; future syncs derive their own
  `version.json` and logs.
