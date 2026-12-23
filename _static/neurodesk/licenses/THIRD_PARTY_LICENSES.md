# Third-Party Licenses & GPL Source Offer

`neurodesktop.wasm`'s own source code is licensed under the MIT License
([LICENSE](LICENSE)). Built site distributions and bundles incorporate
third-party software under their respective licenses, including GPL-2.0
components that carry corresponding-source obligations.

## Unkernel Runtime (`unkernel`)

- **Pinned release:** `unkernel@0.3.0-neurodesk-range.654d4ee`
  - Release asset: <https://github.com/Vbitz/unkernel/releases/tag/neurodesk-sdk-654d4ee>
  - Pinned fork source revision: <https://github.com/Vbitz/unkernel/tree/654d4ee27a8e40b8d9021ef6047c7c1ebbc48c8b>
  - Upstream repository: <https://github.com/pithings/unkernel>
  - Local patch applied at install: `patches/unkernel+0.3.0-neurodesk-range.654d4ee.patch`
- **Declared package license:** `MIT AND GPL-2.0-only` (SDK JavaScript wrappers
  are MIT; the compiled kernel and renderer modules are GPL-2.0 / GPL-2.0-or-later).
- **Embedded GPL components inside `unkernel.wasm` and renderer assets:**
  - **Linux 7.3** (`GPL-2.0-only`): kernel.org stable source + `kernel/patches/linux`
    in the pinned Unkernel fork revision above.
  - **BusyBox 1.37.0** (`GPL-2.0-only`): built from Alpine Linux `busybox-static`
    inside the pinned Unkernel fork's initramfs build (see `node_modules/unkernel/THIRD-PARTY.md`
    and the pinned fork revision above for the exact build recipe).
  - **Guest GL renderer (`virgl.mjs`, `virgl.wasm`)** (`GPL-2.0-or-later` glue
    over MIT `virglrenderer` 1.3.0, Emscripten runtime, musl, Apache-2.0 WITH
    LLVM-exception `compiler-rt`).
  - **Guest Vulkan translator (`kwvk-naga.wasm`) & ICD (`libvulkan_kw.so`)**
    (`GPL-2.0-or-later` glue over MIT/Apache-2.0 `naga` crates and MPL-2.0 `wland`
    protocol interfaces).
- **Corresponding source obligation:** Vite builds copy `LICENSE`,
  `THIRD_PARTY_LICENSES.md`, and `node_modules/unkernel/{LICENSE,LICENSE-MIT,THIRD-PARTY.md}`
  into `dist/licenses/` so published GitHub Pages sites ship the license notices
  and pinned source links alongside `dist/assets/unkernel*.wasm`, `virgl*.wasm`,
  and `kwvk-naga*.wasm`. Any downstream redistribution (including mirrors or
  offline Electron bundles) MUST preserve `dist/licenses/` and accompany the
  distribution with the corresponding source location above (or a written
  GPL-2.0 source offer).

## Guest Desktop Image (`guest/Dockerfile`)

- Debian `trixie-slim` packages, Mesa (`virgl`/`softpipe`), Xorg, Openbox,
  Apptainer 1.6.0, `squashfuse`, `fuse-overlayfs`, and `lmod` retain their
  upstream package licenses (recorded in `/usr/share/doc/*/copyright` inside the
  image; corresponding Debian source packages are available from
  `https://snapshot.debian.org/` and upstream Debian `trixie` source archives,
  and this repo's `guest/Dockerfile` records the build recipe).

## Other Key Bundled & On-Demand Browser Runtimes

- **JupyterLite / JupyterLab / `@codingame/monaco-vscode-api`**: BSD-3-Clause / MIT.
- **`@niivue/niivue`, `@niivue/niimath`, `@niivue/dcm2niix`**: BSD-2-Clause / BSD-3-Clause.
- **`@neurodesk/registration` & `@neurodesk/n4` (ANTs / ITK WebAssembly, fetched on demand)**: Apache-2.0 / BSD-3-Clause (pinned commit in `neurodesk/webapps`).
- **`sql.js`**: MIT (SQLite is Public Domain).
- **`@xterm/xterm`, `codemirror`, `isomorphic-git`, `@noble/hashes`, `idb`, `dompurify`**: MIT / Apache-2.0 / MPL-2.0.
- **Self-hosted `Pyodide` & `Transformers.js` / `ONNX Runtime Web`** (optional): MPL-2.0 / Apache-2.0 / MIT.
