Neurodesk in-browser runtime for the pages in books/interactive.yml.

Built files; do not edit. Source: neurodesk/neurodesktop.wasm, directory edu/,
branch edu-kernel at commit 88bd49f636e03ed09524070f53009d3c4a6a0ec8
(building on https://github.com/neurodesk/neurodesktop.wasm/pull/1).
Rebuild with "npm ci && npm run build" in that repository's root and in edu/,
then copy edu/dist/ here.

unkernel.wasm and sql-wasm.wasm are not included: the bundle loads them from
jsDelivr at the exact versions it was built with.
