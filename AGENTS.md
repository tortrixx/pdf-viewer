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
  (runtime and models excluded).

## Synchronization and integrity

- `scripts/sync.py` reads production HTML and parses the JSON `FILES` array in `sw.js` without
  running downloaded JS. Ignore stale `assets.json` metadata. Verify the stamped HTML hash,
  build ID, sorted paths, MIME types, required asset groups and content-addressed WASM.
  Keep production redirects under the same HTTPS app path. Reject credentials, ambiguous
  paths, symlinks and non-regular files.
- Bound each request to four attempts and a 45 s socket timeout. See `scripts/core.py` for
  size and count limits. A full download must match its manifest and have identical
  index/SW snapshots on both sides. Retry transient failures or drift in fresh staging
  directories up to three times. Use a fresh output directory and separate metadata path.
- Download the production precache plus `sw.js` only. Keep fonts, CMaps, spell, signing and
  plugins in the upstream manifest. Desktop SW installation precaches all of them. Mobile
  relies on HTTP caching and must not opt into that installation just to speed up reloads.
- A GitHub Release tag is optional version-level evidence. The production branch head may
  differ from the deployed web bytes. Never mix installations or treat hashes as signatures.
- When upstream changes, compare `scripts/web.sh` with `core.py`. Reconstruct the worker
  template with `%VERSION%` and `%PRECACHE%`, then hash template + NUL + pre-version HTML
  and each sorted served file as NUL + path + NUL + SHA-256 hex. Use the app version plus
  `+` and the first 12 digest hex digits. Stamp HTML first, hash it as `./`, then stamp
  the worker with that same ID and `json.dumps(entries, indent=2)`. Preserve exact round-trip
  validation. See `core.is_served_asset` and `core.TYPES` for exclusions and content types.

## Adaptation rules (`scripts/patch.py`, `patches/remote-pdf.js`)

Every textual hunk is an exact literal replacement and must match **exactly once**; a changed
anchor raises `PatchError` and produces no output. Never replace this with fuzzy matching,
regex over bundled JS, or a silent fallback. Anchor insertions to the required queue property,
function signatures and module tags. Keep unrelated comments, OAuth ID values and function
bodies out of those anchors. When upstream changes an anchor:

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
  and boot.js; replace the first-visit fine print, retaining the privacy and MPL source links.
  Module order matters. pwa.js defines
  `__readerPwa`, remote-pdf.js starts its fetch, boot.js then begins WASM startup.
- `drive.js`: gate `clientId()` on `anoma.ly`/`www.anoma.ly`/`dev.anoma.ly`; `prepare`, `signIn`,
  `open`, `upload` reject locally when `clientId()` is empty. `index.html`'s
  `google-client-id` meta must remain empty; `patch.py` refuses a non-empty upstream value and
  `verify.py` re-asserts it. Enabling Drive is out of scope and would require a deliberate fork
  with your own OAuth client plus matching verification/test changes.
- Locate the unique desktop `inline*.js` binding by the literal `export function readerOcrLoad() {`
  declaration. Module numbers differ across releases. Keep the WASM imports and replace exactly one
  dynamic OCR import with a local rejection handled by its existing `loadFailed` catch.
  Never load the bridge, worker, side WASM or model URLs. Check the event path and scan
  rendering when the upstream binding changes. Static verification reverses the edit
  and checks the original hash.
- Add `remote-pdf.js` byte-for-byte from `patches/remote-pdf.js`, `.nojekyll`, then `version.json`.

`remote-pdf.js` requirements (keep in sync with browser tests):

- One-shot per page load (`started` guard); an absent `file` keeps native startup;
  empty `file=` is an explicit invalid-link error.
- Raw query parsing validates percent escapes and duplicates before decoding; accepts `+`/`%20`
  as space, valid UTF-8/Unicode, and filenames containing literal `%` when properly encoded as
  `%25`. The decoded target value is parsed as a URL, so a literal sequence that looks like a
  valid escape must itself be encoded in that value (`report%2520.pdf` for the literal
  `report%20.pdf`; the query layer then encodes `%` as `%25`).
- Resolves relative values against the site root (`location.origin + "/"`). Target must be HTTP(S)
  same-origin, no credentials, no search/hash, no dot segments (literal or `%2e`), no encoded
  `/`/`\` in the decoded target value (a raw query `%2F` is normal query encoding of a path
  separator; only a still-encoded `%252F` is rejected), filename non-empty and at most 255 UTF-16 code units.
  Validate MIME and the PDF header without requiring a `.pdf` suffix. Parsing remains native.
- Fetch: GET, `credentials: "omit"`, `cache: "no-store"`, `redirect: "error"`,
  `referrerPolicy: "no-referrer"`, `signal` with 60 s timeout. Status must be exactly 200;
  redirects are rejected; response URL origin is checked again; content type must be
  `application/pdf`, `application/x-pdf` or `application/octet-stream`; `%PDF-` must occur in
  the first 1024 bytes (checked as soon as that window arrives, before buffering the full body).
  Require streaming support. Enforce 100 MiB by Content-Length and received bytes.
  Abort on rejection, including failures before the first read. For known, unencoded
  lengths a BYOB reader fills one transferable buffer and verifies EOF. Keep chunked
  reading for compressed or unknown lengths and browsers without BYOB fetch support.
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
- Everything is relative. Do not add root-absolute paths. Check the deployed WASM MIME type separately.
  No `_headers`, Cloudflare worker, R2, or custom response headers. Do not
  depend on CSP/HSTS/cache headers. `.nojekyll` is added at the site root.
- `manifest.webmanifest` must keep `id`, `start_url`, `scope` as `./`. `notice.js` and app storage
  keys are scoped by the viewer path.
- Test everything under `/pdf-viewer/`; also test SW registration scope, cache isolation, offline
  boot, 404/non-PDF URLs, redirect refusal and mobile.

## Deployment and rollback

- Triggers: Monday `0 1 * * 1` (09:00 Beijing) and `workflow_dispatch` (`force`, `rollback_to`).
  No `push`/`pull_request` trigger; no auto-commit; no loop.
- **Pause automatic updates:** the build job sets `PAUSED` only for scheduled runs with
  `vars.AUTO_UPDATE` equal to `false` (case-insensitive). It skips checkout, uv setup,
  virtual environment creation and offline tests. The plan step outputs `mode=skip` and
  `skip_kind=auto-update-paused` before any upstream or deployed-site read. Unset/`true` enables
  weekly updates. The `rollback_to` branch is evaluated first, and `workflow_dispatch` is never
  paused, so manual update and rollback remain available. The paused skip summary is distinct from
  the unchanged-site summary and must not claim the live archive was verified.
- **Keepalive:** only the independent scheduled `keepalive` job gets `actions: write`.
  It uses the built-in token without checkout to [enable deploy.yml](https://docs.github.com/en/rest/actions/workflows#enable-a-workflow)
  even when updates are paused or unchanged. GitHub does not guarantee an inactivity timer
  reset. A failed request fails the run but does not block deployment or archiving.
- **Concurrency:** the top-level `pdf-viewer-pages` group with `cancel-in-progress: false`
  serializes all runs of this workflow, so manual and scheduled runs (including rollback restore
  and archive pruning) never overlap. A running run is not cancelled; a newer pending run may
  replace an older pending one.
- Top-level `permissions: {}`. Jobs only run for `tortrixx/pdf-viewer` on `main`. Build/test has
  `contents: read` only. Deploy gets `pages: write`, `id-token: write` and
  `contents: read`. Archive gets `contents: write` only. It runs only after build +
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

- Unless paused, build runs offline tests before planning. An unchanged run checks two upstream snapshots,
  live `version.json`, HTML and SW, adapter fingerprint and an uploaded, nonempty asset
  (at most 300 MiB) named `pdf-viewer-<build_id>-<artifact_digest>.tar.gz` in `builds`.
  A missing release (404) or missing usable asset triggers recovery. Other release lookup
  errors stop planning before deployment. Skip Playwright installation,
  full download and deployment on either skip path.
- For a sync, validate raw bytes, patch and write `version.json`. For rollback, select the
  newest complete archive for the exact build ID. `scripts/archive.py` enforces compressed
  size, member count, path, regular-file and size limits, filename and internal digests,
  and static checks before moving the restored tree into place. Never patch old archives
  or compare them to the current adapter fingerprint.
- Keep version record schema 1. Adapter 2 omits `extras` and `extras_sha256` from both
  upstream and local integrity records. The adapter version and fingerprint force the
  transition. Only adapter 1 rollback archives include five OCR files. Verify their exact
  paths, hashes and local model base before deployment, and include them in live checks.
- Gate both paths on static verification and real Chromium tests. Transfer the tested tree
  including `.nojekyll`. Deploy rechecks static integrity against the build job's ID and
  digest. Live verification fetches all precache entries, SW, legacy extras and `.nojekyll`
  and recomputes the digest. Only `version.json` itself is excluded. Its metadata is not
  authenticated by the digest.
- Only a live-verified sync can pack and upload a matching archive. Reuse an uploaded
  exact match within the size limit, including its original `version.json`. Replace only
  incomplete or oversized matches. Retain the current archive and the two most recently
  uploaded other builds, one revision per ID. Rollback leaves retention alone. Set `AUTO_UPDATE=false`
  to keep a rollback pinned. Treat write access to main and Releases as deployment authority.
- A marker proves prior verification under that trust assumption. Skips cannot detect later
  CDN corruption or a failed redeploy of an already archived tree. Service Worker scope
  does not isolate same-origin data. Upstream JS and WASM remain trusted runtime code.

### Failure handling and recovery

| Point of failure | Live site and marker | Outcome / recovery |
|---|---|---|
| Plan, sync, patch, static/browser tests, candidate preflight, or artifact upload | Pages unchanged; no archive job runs; prior site/marker unchanged. | Run fails before publication. Fix and rerun (or manual rollback if the live site needs restoring). |
| `Deploy to GitHub Pages` action fails | Publication status is uncertain. No archive job runs. | Rerun; inspect `$SITE_URL/version.json`; manual `rollback_to` restores a known-good archive if needed. |
| Pages deploy succeeds, live verification fails | New or partially propagated tree may already be live. No new marker is recorded for the candidate (unless an identical build+digest was already archived). | Run fails and archive job is skipped; **not** an automatic rollback. Inspect the failure summary; dispatch `rollback_to=<known-good build>` (set `AUTO_UPDATE=false` to pin it) or fix and retry with `force=true`. A later check rebuilds/redeploys when the live record differs from upstream or the exact marker is missing. |
| Live verification succeeds, archive pack/upload fails | Verified candidate is live. Check the exact uploaded asset after a failed replacement. | A missing or incomplete marker triggers a rebuild on the next check. Use `force=true` to retry immediately. |
| Archive uploaded (marker exists), retention cleanup fails | Verified site is live; marker present; extra old assets may remain. | Run fails. A no-change run skips and does **not** retry pruning; retry with `workflow_dispatch force=true` or at the next actual sync. |

- Failure summaries never claim automatic rollback; they list the expected candidate
  build/digest and explain how to inspect the site, use `rollback_to`, pin with
  `AUTO_UPDATE=false`, or retry with `force=true`.

## Local verification

Run from the repository root. Skip environment setup if the uv environment and Chromium are ready.

```bash
uv venv .venv --python 3.13
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m playwright install chromium
.venv/bin/python -m unittest discover -s tests -v
mkdir -p .work
stage=$(mktemp -d .work/check.XXXXXX)
.venv/bin/python scripts/sync.py sync --out "$stage/raw" --meta "$stage/upstream.json"
.venv/bin/python scripts/patch.py --site "$stage/raw" --upstream-meta "$stage/upstream.json" --out "$stage/site" --repo-root .
.venv/bin/python scripts/verify.py static --site "$stage/site" --repo-root .
.venv/bin/python scripts/browser_check.py --site "$stage/site" --artifacts "$stage/browser"
.venv/bin/python scripts/archive.py pack --site "$stage/site" --out "$stage/release"
```

Run `actionlint -shellcheck "$(command -v shellcheck)" .github/workflows/deploy.yml` with
actionlint and ShellCheck on PATH. Workflow text checks catch structural regressions only.
Exercise changed shell branches with stubbed GitHub commands before any authorized dispatch.
Check real pixels and network activity in addition to UI and source markers. Review the
final diff for unrelated changes, secrets, unnecessary permissions and documentation drift.

Trace releases through [Actions](https://github.com/tortrixx/pdf-viewer/actions/workflows/deploy.yml),
[commits](https://github.com/tortrixx/pdf-viewer/commits/main/) and
[archives](https://github.com/tortrixx/pdf-viewer/releases/tag/builds).

## Licensing / release checklist

- Keep upstream LICENSE-MIT/APACHE texts, all bundled web licence files, Inter/IBM Plex font
  notices, Rune notices, MPL-2.0 + spellbook/spell-wasm source, acknowledgements list and
  THIRD_PARTY_NOTICES accurate. Do not claim full per-crate texts where upstream does not ship
  them. Do not distribute OCR models without Apache-2.0 NOTICE/manifest/attribution; do not
  re-enable Anomaly's OAuth client.
- Before publishing anything new: verify terms still permit redistribution; if upstream changes
  assets/licences, update notices and the source/notices bundle before deploying.
- Production snapshot discovery rejects a changed spell WASM hash. Review its corresponding
  wrapper, locked dependencies and MPL source before updating the hash in `sync.py`.
  Preserve old source availability for distributed builds. Other licence changes still need
  manual review. Pause scheduled updates if review is pending.
