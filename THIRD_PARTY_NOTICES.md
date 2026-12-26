# Third-party notices and attribution

`pdf-viewer` is an **unofficial self-hosted mirror** of Darkline's prebuilt web application. It is
not affiliated with, sponsored by, or endorsed by Anomaly Innovations, Inc. "Darkline" and
"Anomaly" are names/marks of their respective owners; the MIT and Apache-2.0 copyright licences
do not grant trademark rights (Apache-2.0 §6).

This file records the licences and notices for the software and assets distributed by this
repository. It is a practical engineering compilation, not legal advice. The deployed
`version.json` and the sync provenance in the GitHub Actions logs record which upstream build and
release the mirrored bytes came from.

SHA-256 values recorded here and in `version.json` are integrity checks (byte equality with the
upstream manifest or local content), not digital signatures or independent attestations.

## 1. Upstream project: Darkline

- Source: <https://github.com/anomalyco/darkline>
- Licence: **MIT OR Apache-2.0**, at the recipient's option
  (`README.md`, `Cargo.toml`, `LICENSE-MIT`, `LICENSE-APACHE`).
- The two upstream licence texts are reproduced byte-for-byte at
  [`licenses/upstream/LICENSE-MIT`](licenses/upstream/LICENSE-MIT) and
  [`licenses/upstream/LICENSE-APACHE`](licenses/upstream/LICENSE-APACHE).
- Initial verified upstream production build: `1.6.0+ef2f808b8ca7` (the suffix is a SHA-256
  content digest of the web files, **not** a Git commit). Matching formal release `v1.6.0`
  (tag commit `bcbc83be3ab753d9f101e68c66ba2096475ed6da`), production promotion commit
  `d4bd02a789ddebfe1c923f39f21e9c05a9ecb884`, inspected on 2026-12-26. Later syncs record
  their own evidence in `version.json`.

### Modifications made by this mirror

Only the following web files are adapted; everything else in the web tree, including
`app.js`, `app.data`, `app_bg.wasm`, the plugin/sign/spell WASM modules, fonts, locales and
upstream licence files, is byte-identical to the synced upstream build:

- `pwa.js` — added `__readerPwa.launch(name, bytes)`, an entry point for the existing
  `launched` queue used by PWA file launches. Existing launchQueue, update and cache logic is
  untouched.
- `drive.js` — Google OAuth is restricted to Anomaly's own hosts; on this self-hosted origin
  Drive operations reject locally with a clear message before any Google request. See §7.
- `ocr/ocr-storage.js` — the OCR model base is changed from
  `https://anoma.ly/release/darkline/files/` to the same-origin `../models/`. OCR models are not
  distributed here; see §6.
- `index.html` — loads the new `remote-pdf.js` module, replaces the first-visit notice's Drive /
  `../privacy/` fine print with an unofficial-copy notice and links to upstream privacy and these notices, and is
  re-stamped with the local build ID.
- Added: `remote-pdf.js` (URL loader and error UI), `.nojekyll`, `version.json` (provenance and
  integrity record). `sw.js` is re-generated with the new file hashes and local build ID.

The remaining files in this repository (`scripts/`, `patches/remote-pdf.js`, `tests/`, docs)
are original to `pdf-viewer` and are licensed MIT (see [`LICENSE`](LICENSE)); where they modify
upstream code they do so under the upstream MIT OR Apache-2.0 terms as well. The exception is
`licenses/sources/`, which contains upstream Rune/spellbook source included for MPL-2.0
compliance (see §4), not original `pdf-viewer` code.

## 2. Fonts, font-derived assets and PDF data

The web build carries the following notices; the six marked "(in web build)" are served
unchanged under `assets/` or `fonts/` and are also listed in `sw.js`. Copies kept in
`licenses/fonts/` and `licenses/assets/` ensure the repository itself carries the notices even
if the generated site directory is not committed.

| Shipped asset(s) | Licence / notice | Local copy |
|---|---|---|
| `Inter-Regular.ttf`, `Inter-Medium.ttf`, `Inter-SemiBold.ttf` | SIL OFL 1.1; Copyright (c) 2016 The Inter Project Authors | [`licenses/fonts/Inter-LICENSE.txt`](licenses/fonts/Inter-LICENSE.txt) |
| IBM Plex Mono (embedded in `app.data`) | SIL OFL 1.1, Reserved Font Name "Plex"; Copyright © 2017 IBM Corp. | [`licenses/fonts/IBMPlexMono-LICENSE.txt`](licenses/fonts/IBMPlexMono-LICENSE.txt) |
| `assets/DancingScript.ttf`, `assets/DancingScript-OFL.txt` (in web build) | SIL OFL 1.1; Copyright 2016 The Dancing Script Project Authors | [`licenses/fonts/DancingScript-OFL.txt`](licenses/fonts/DancingScript-OFL.txt) |
| `fonts/Caladea-*.ttf.z` + `fonts/LICENSE-Caladea.txt` (in web build) | SIL OFL 1.1 | [`licenses/fonts/LICENSE-Caladea.txt`](licenses/fonts/LICENSE-Caladea.txt) |
| `fonts/Carlito-*.ttf.z` + `fonts/LICENSE-Carlito.txt` (in web build) | SIL OFL 1.1 | [`licenses/fonts/LICENSE-Carlito.txt`](licenses/fonts/LICENSE-Carlito.txt) |
| `fonts/Liberation*.ttf.z` + `fonts/LICENSE-Liberation.txt` (in web build) | SIL OFL 1.1 | [`licenses/fonts/LICENSE-Liberation.txt`](licenses/fonts/LICENSE-Liberation.txt) |
| Five signature script faces derived into `.ink` paths embedded in `app.data` | SIL OFL 1.1 — Mr Dafoe, Alex Brush, Allura, Playball and Dancing Script | [`licenses/fonts/OFL-MrDafoe.txt`](licenses/fonts/OFL-MrDafoe.txt), [`OFL-AlexBrush.txt`](licenses/fonts/OFL-AlexBrush.txt), [`OFL-Allura.txt`](licenses/fonts/OFL-Allura.txt), [`OFL-Playball.txt`](licenses/fonts/OFL-Playball.txt), [`OFL-DancingScript-ink.txt`](licenses/fonts/OFL-DancingScript-ink.txt) |
| 14 Foxit standard fonts packed in `assets/standard-fonts.bin` + `assets/LICENSE_FOXIT` (in web build) | Foxit/PDFium BSD-3-Clause-style notice | [`licenses/assets/LICENSE_FOXIT`](licenses/assets/LICENSE_FOXIT) |
| Adobe CMap resources in `assets/cmaps.brotli` + `assets/LICENSE-cmaps.txt` (in web build) | Adobe BSD-3-Clause-style notice | [`licenses/assets/LICENSE-cmaps.txt`](licenses/assets/LICENSE-cmaps.txt) |

## 3. Rune runtime

The web application is built with **Rune** (`anomalyco/rune`, pinned by upstream at
`892bf014b868f1ff94fcc1f7cd89a0034f00f3ae`), a separate MIT work. Its MIT licence and its own
third-party notices are included here:

- [`licenses/rune/LICENSE`](licenses/rune/LICENSE) — Rune MIT licence
- [`licenses/rune/THIRD_PARTY_NOTICES.md`](licenses/rune/THIRD_PARTY_NOTICES.md)
- [`licenses/rune/rune-a11y-THIRD_PARTY_NOTICES.md`](licenses/rune/rune-a11y-THIRD_PARTY_NOTICES.md)
- [`licenses/rune/rune-svg-LICENSE-BSD-3-CLAUSE`](licenses/rune/rune-svg-LICENSE-BSD-3-CLAUSE)

Some Rune native-only assets named in its general notices (for example Chromium cursor PNGs and
KaTeX fonts) are not part of this wasm web build; they are included in the notice file for
completeness and are not claimed as shipped here.

## 4. `spell.06bf3b3954bf.wasm` and MPL-2.0 source

`spell.06bf3b3954bf.wasm` (SHA-256
`06bf3b3954bfc3e1cb9c308fe35df6369350efb4cb5e8cd3503945ac247a36bf`, 201,919 bytes) is an
upstream web side-module. It is built from Rune's MIT-licensed `tools/spell-wasm` wrapper and the
**MPL-2.0** crate `spellbook` 0.4.2. The web output did not carry an MPL notice or a source link;
the first-visit notice in new builds links here. The source is available below.

- Licence: [`licenses/third-party/MPL-2.0.txt`](licenses/third-party/MPL-2.0.txt)
- Rune wrapper source: [`licenses/sources/spell-wasm/`](licenses/sources/spell-wasm/)
- spellbook 0.4.2 source: the original crate archive
  [`licenses/sources/spellbook-0.4.2.crate`](licenses/sources/spellbook-0.4.2.crate) (checksum
  `0d204abc…` matching Rune's `tools/spell-wasm/Cargo.lock`) and an
  extracted source tree under [`licenses/sources/spellbook-0.4.2/`](licenses/sources/spellbook-0.4.2/)
  (the archive additionally contains the crate's own tests/fixtures).
- Upstream source URLs: <https://github.com/anomalyco/rune/tree/892bf014b868f1ff94fcc1f7cd89a0034f00f3ae/tools/spell-wasm>
  and <https://crates.io/crates/spellbook/0.4.2> / <https://github.com/helix-editor/spellbook>

The module bytes are unmodified. The source offer addresses [MPL-2.0 §§3.1–3.2](https://www.mozilla.org/en-US/MPL/2.0/).
The source association rests on the upstream dependency lock and the module hash. We have
not reproduced the binary from source. Production sync stops when the module digest changes.
If you redistribute a modified spell module, keep the MPL notice and make your modified source
available in the same way.

## 5. Other JS/WASM crates

The upstream app embeds an acknowledgements list generated from its pinned `Cargo.lock`; the
same list is displayed in the upstream About → Acknowledgements screen and is preserved in
`app.data`. A machine-readable copy extracted from this build is at
[`licenses/acknowledgements.tsv`](licenses/acknowledgements.tsv): **355 unique crate/version
pairs**, each with its SPDX expression. The raw entries (including cargo-tree repeats) are 492
lines; duplicates were collapsed.

The 355 crates are overwhelmingly MIT/Apache-2.0 variants. Canonical texts for the other
families that appear in this build are included:

- MIT / Apache-2.0 — [`licenses/upstream/`](licenses/upstream/)
- BSD-3-Clause — [`licenses/third-party/BSD-3-Clause.txt`](licenses/third-party/BSD-3-Clause.txt)
  and the Rune SVG notice above
- ISC — [`licenses/third-party/ISC.txt`](licenses/third-party/ISC.txt)
- Unicode-3.0 — [`licenses/third-party/Unicode-3.0.txt`](licenses/third-party/Unicode-3.0.txt)
- Zlib — [`licenses/third-party/Zlib.txt`](licenses/third-party/Zlib.txt)
- IJG — [`licenses/third-party/IJG.txt`](licenses/third-party/IJG.txt) (for `jpeg-encoder 0.6.1`)
- CDLA-Permissive-2.0 — [`licenses/third-party/CDLA-Permissive-2.0.txt`](licenses/third-party/CDLA-Permissive-2.0.txt)
  (for `webpki-roots 1.0.12`)
- MPL-2.0 — §4 above
- OFL-1.1 — §2 above
- Vendored families (hayro-*, vello_*, zune-jpeg, pkcs12) — [`licenses/vendor/`](licenses/vendor/)

`0BSD`, `CC0-1.0`, `Unlicense`, `MIT-0` and `Apache-2.0 WITH LLVM-exception` appear in the
acknowledgements only as alternatives beside MIT/Apache-2.0 (for example `Unlicense OR MIT` or
`0BSD OR MIT OR Apache-2.0`); this distribution relies on the MIT/Apache-2.0 option, so no
separate text is reproduced for those alternatives.

Notes on specific entries:

- `self_cell 1.3.0` is `Apache-2.0 OR GPL-2.0-only`; this distribution elects **Apache-2.0**.
- `jpeg-encoder 0.6.1` is `(MIT OR Apache-2.0) AND IJG`; the IJG text is included.
- `ring 0.17.14` and `rustls-webpki` / `untrusted` carry ISC terms; ISC is included.
- `rune-svg 0.0.1` is `MIT AND BSD-3-Clause`; Rune's MIT and BSD-3-Clause notices are included.
- `rune-text-fonts 0.0.1` is `MIT AND OFL-1.1`; the Inter and IBM Plex Mono OFL notices are included.

**Known gaps.** The ISC and BSD-3-Clause templates contain placeholder copyright lines.
They do not supply the individual authors’ notices. Neither Darkline nor Rune ships a full per-crate NOTICE bundle with copyright
lines and every licence file for the prebuilt web output. We did not rebuild the WASM to
regenerate one. The crate list above, the standard licences, and the bundled notices are
reproduced; for a specific crate's copyright line or additional notice, consult that exact
crate/version in the upstream locked source (`anomalyco/darkline` at the mapped production
commit, and `anomalyco/rune` at the pinned revision). The separately built
`ocr_bg.wasm`, `plugins_bg.wasm` and `sign_bg.wasm` dependency graphs are not covered by the
embedded reader-desktop list; upstream's `deny.toml` explicitly says licences are not checked.
The `p12-keystore` crate declares MIT/Apache-2.0 in metadata but carries no licence file in its
published package at the pinned version.

## 6. OCR runtime and models

The five OCR runtime files under `ocr/` (`ocr.js`, `ocr_bg.wasm`, `ocr-worker.js`,
`ocr-bridge.js`, `ocr-storage.js`) are on-demand files from the same upstream web deployment;
they are not in the upstream service-worker precache. They are recorded separately in
`version.json` (`integrity.extras`, with source URLs and hashes) and are **not** claimed to be
certified by the upstream `sw.js` manifest. `ocr-storage.js` is locally adapted (see §1).

The PaddlePaddle PP-OCR ONNX **models are not mirrored**. Upstream's `models/ocr/NOTICE.txt`
states they are Apache-2.0 (FP16 files being deterministic conversions of Apache-2.0 exports),
but they are large, are served by Anomaly's release service, and are not part of the web build
snapshot. Because the local runtime points at `models/` beside `ocr/` (`/pdf-viewer/models/`
for this deployment), which is empty, OCR attempts fail locally with a model 404 and do not
leak a request to Anomaly. No OCR-model
licence obligation arises from this distribution; if you add models, add their NOTICE,
manifest, Apache-2.0 text, and the OCR module's dependency notices.

## 7. Google Drive

The original `drive.js` falls back to Anomaly's public Google OAuth client on any hostname. This
mirror does not use it on a third-party origin: `clientId()` returns empty outside
`anoma.ly`/`www.anoma.ly`/`dev.anoma.ly`, and sign-in/open/upload fail locally with "Google Drive is not
available in this self-hosted viewer." before loading any Google script. Google Drive is a
separate optional service, not a third-party asset distributed here. The `google-client-id`
meta is pinned empty and checked by patch/verification; enabling Drive would require a deliberate
fork with your own OAuth client and adapters (the original Google scopes `drive.file` and
`drive.install` and Google's terms would then apply to your deployment).

## 8. Evidence and attribution hygiene

- All web LICENSE/NOTICE files shipped by upstream are preserved unchanged; do not delete
  `assets/LICENSE_*`, `assets/LICENSE-cmaps.txt`, `assets/DancingScript-OFL.txt` or
  `fonts/LICENSE-*.txt` from the mirrored site.
- The acknowledgements and dependency versions above describe `1.6.0+ef2f808b8ca7`.
  Automatic sync preserves files listed in the upstream manifest but does not regenerate
  this inventory, verify every licence or copy this repository’s full notice bundle into
  the site archive. Keep this notice and the linked sources available with any redistribution.
- No claim of endorsement by Anomaly is made. Do not imply that Anomaly operates or supports
  this deployment.
