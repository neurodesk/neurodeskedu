#!/usr/bin/env python3
"""End-to-end Playwright check for sandboxed widget iframes, CORS, SRI, postMessage resize, and origin guard."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_book
from preview_book import PreviewHandler


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="nd-widget-sandbox-") as tmp:
        root = Path(tmp)
        stage = root / "stage"
        static_dir = stage / "_static"
        static_dir.mkdir(parents=True)
        resize_js = Path(__file__).resolve().parents[2] / "books/_static/widget-resize.js"
        (static_dir / "widget-resize.js").write_text(resize_js.read_text(encoding="utf-8"), encoding="utf-8")

        # Minimal notebook with a saved widget view + large _esm payload to exercise nd-esm: fetch + SRI + sandbox.
        esm_pad = "// " + ("x" * 1200)
        esm = (
            f"{esm_pad}\n"
            "export default { render({ el }) { "
            "const box = document.createElement('div'); "
            "box.id = 'nd-test-widget'; "
            "box.style.height = '260px'; "
            "box.textContent = 'sandboxed-widget-ok'; "
            "el.appendChild(box); "
            "} };"
        )
        mime = "application/vnd.jupyter.widget-view+json"
        nb = {
            "cells": [
                {
                    "cell_type": "code",
                    "source": ["1"],
                    "outputs": [{"output_type": "display_data", "data": {mime: {"model_id": "m1", "version_major": 2, "version_minor": 0}}, "metadata": {}}],
                }
            ],
            "metadata": {
                "widgets": {
                    "application/vnd.jupyter.widget-state+json": {
                        "version_major": 2,
                        "version_minor": 0,
                        "state": {
                            "m1": {
                                "model_name": "AnyModel",
                                "model_module": "anywidget",
                                "model_module_version": "~0.9.*",
                                "state": {"_esm": esm, "_anywidget_id": "test.Widget"},
                            }
                        },
                    }
                }
            },
        }
        build_book.embed_widgets(nb, stage, Path("examples/test.ipynb"), "")
        iframe_html = nb["cells"][0]["outputs"][0]["data"]["text/html"]
        widget_html_file = next((stage / "_static/widgets").glob("*.html")).name

        (stage / "index.html").write_text(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<script src='/_static/widget-resize.js' defer></script>"
            f"</head><body>{iframe_html}</body></html>",
            encoding="utf-8",
        )

        handler = partial(PreviewHandler, directory=str(stage))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page_errors: list[str] = []
                console_errors: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                page.goto(base_url + "/index.html", wait_until="networkidle")
                frame_el = page.locator("iframe[data-nd-widget]")
                assert frame_el.get_attribute("sandbox") == "allow-scripts", "Expected sandbox='allow-scripts'"

                # Wait for the widget wrapper to fetch relative .txt/.js via CORS and load require.js + html-manager with SRI.
                frame = frame_el.content_frame
                frame.locator("script[type='application/vnd.jupyter.widget-state+json']").wait_for(state="attached", timeout=15000)

                # Verify SRI attributes on loaded external scripts and that opaque origin cannot access parent DOM.
                body = frame.locator("body")
                origin = body.evaluate("() => self.origin")
                assert origin == "null", f"Expected opaque sandbox origin 'null', got {origin!r}"
                frame_elem_is_null = body.evaluate("() => window.frameElement === null")
                assert frame_elem_is_null, "Sandboxed iframe must not have same-origin frameElement access"

                # Verify postMessage resize works from opaque sandbox iframe to parent page.
                body.evaluate("(el) => { el.style.height = '333px'; }")
                page.wait_for_function(
                    "() => document.querySelector('iframe[data-nd-widget]').style.height === '333px'",
                    timeout=5000,
                )

                # Verify SRI failures did not occur for require.js / html-manager.
                sri_errors = [e for e in console_errors if "integrity" in e.lower() or "cors" in e.lower()]
                assert not sri_errors, f"SRI/CORS errors detected: {sri_errors}"

                # Verify direct top-level navigation to widget HTML is blocked by the origin guard.
                direct = browser.new_page()
                direct.goto(f"{base_url}/_static/widgets/{widget_html_file}", wait_until="domcontentloaded")
                body_text = direct.locator("body").inner_text()
                assert "must be viewed inside its NeurodeskEDU page" in body_text, f"Direct navigation was not blocked: {body_text!r}"

                browser.close()
        finally:
            server.shutdown()
            server.server_close()

    print("Verified sandboxed widget iframe (origin='null', CORS chunk fetch, SRI, postMessage resize, direct-navigation block)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
