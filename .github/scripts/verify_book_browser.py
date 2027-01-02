#!/usr/bin/env python3
"""Verify section lists, menus, downloads, redirects, and optional saved widgets."""

import argparse
import copy
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit
from playwright.sync_api import expect, sync_playwright

from build_book import strip_outputs


def verify_section_navigation(page, url: str, routes: dict[str, str]) -> None:
    """Section landing pages must list their own pages, not the whole project."""
    sections = [source for source in routes if source.endswith("/intro.md")
                and source not in {"examples/intro.md", "tutorials/intro.md"}]
    for source in sections:
        folder = PurePosixPath(source).parent
        expected = {urlsplit(url + "/" + route).path.rstrip("/")
                    for child, route in routes.items()
                    if child != source and PurePosixPath(child).parent == folder}
        page.goto(url + "/" + routes[source], wait_until="domcontentloaded")
        links = page.locator("article ul a")
        expect(links, f"{source} must list only its own pages").to_have_count(len(expected))
        actual = {urlsplit(href).path.rstrip("/")
                  for href in links.evaluate_all("els => els.map(el => el.href)")}
        assert actual == expected, f"{source} lists pages outside its section: {actual ^ expected}"

    # Exercise actual sidebar links and disclosure buttons at desktop and phone sizes.
    functional_source = "tutorials/functional_imaging/intro.md"
    functional_count = sum(child != functional_source
                           and PurePosixPath(child).parent == PurePosixPath(functional_source).parent
                           for child in routes)
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 1000})
        page.goto(url + "/" + routes["tutorials/intro.md"], wait_until="domcontentloaded")
        menu = page.get_by_role("button", name="Open Menu", exact=True)
        if menu.is_visible():
            menu.click()
        toc = page.locator(".myst-toc:visible")
        section = toc.get_by_role("link", name="Functional Imaging", exact=True)
        row = section.locator("..")
        toggle = row.get_by_role("button", name="Open Folder", exact=True)
        expect(toggle).to_have_attribute("aria-expanded", "false")
        before = page.url
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        assert page.url == before, "Opening a folder navigated away"
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(toc.get_by_role("link", name="Examples", exact=True).locator("..")
               .get_by_role("button")).to_have_attribute("aria-expanded", "false")
        section.click()
        expect(page).to_have_url(url + "/" + routes[functional_source])
        expect(page.locator("article ul a")).to_have_count(functional_count)
        if menu.is_visible():
            menu.click()
        toc.get_by_role("link", name="PhysIO", exact=True).click()
        expect(page).to_have_url(url + "/" + routes["tutorials/functional_imaging/physio.md"])
        expect(page.get_by_role("heading", name="PhysIO", exact=True)).to_be_visible()
        page.go_back(wait_until="domcontentloaded")
        expect(page.locator("article ul a")).to_have_count(functional_count)
    page.set_viewport_size({"width": 1440, "height": 1000})
    print(f"Verified {len(sections)} section lists and desktop/mobile sidebar navigation")


def verify(url: str, executable: str | None, widgets: bool, screenshot: str | None) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, args=["--enable-unsafe-swiftshader"])
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        response = page.request.get(url + "/neurodesk-pages.json")
        assert response.ok, "Missing page inventory"
        routes = response.json()
        verify_section_navigation(page, url, routes)
        # Exercise a page with lossless PNGs and SVG screenshot guides. Its server
        # markup must hydrate with the same image structure as client navigation.
        for source, count in [("tutorials/spectroscopy/fsl-mrs.md", 8),
                              ("tutorials/electrophysiology/EEG_mne-python.md", 9)]:
            page.goto(url + "/" + routes[source], wait_until="domcontentloaded")
            expect(page.locator("article img")).to_have_count(count)
            for image in page.locator("article img").all():
                expect(image).to_have_js_property("naturalWidth", 1280)
        source = "examples/structural_imaging/brain_extraction_different_tools.ipynb"
        notebook_url = url + "/" + routes[source]
        page.goto(notebook_url, wait_until="domcontentloaded")
        expect(page.locator(".nd-launch")).to_have_count(1)
        expect(page.locator(".myst-fm-launch-button")).to_be_hidden()
        page.locator(".myst-fm-block-header .nd-launch-menu summary").click()
        launches = page.locator('.nd-launch-menu a[href*="/hub/user-redirect/git-pull?"]')
        expect(launches).to_have_count(5)
        expect(page.locator(".nd-launch-menu .nd-launch-local")).to_have_count(0)
        expect(page.locator(".nd-launch")).to_be_hidden()
        for launch in launches.all():
            expect(launch).to_be_visible()

        page.get_by_role("button", name="Downloads").click()
        download = page.get_by_role("link", name="Download Download source notebook")
        expect(download).to_be_visible()
        raw_url = url + "/_sources/" + source
        assert download.evaluate("el => el.href") == raw_url, "Download menu points to the wrong source"
        fetched = page.request.get(raw_url)
        assert fetched.ok, "Raw download failed"
        raw = fetched.json()
        assert "nd-launch" not in str(raw), "Download includes generated controls"
        assert any(cell["cell_type"] == "code" for cell in raw["cells"]), "Download has no code cells"
        assert raw == strip_outputs(copy.deepcopy(raw)), "Download still contains saved outputs"
        page.keyboard.press("Escape")

        toc = page.locator(".myst-toc:visible")
        toc.get_by_role("link", name=re.compile("^Structural imaging$", re.IGNORECASE)).click()
        expect(page.locator(".nd-launch")).to_have_count(0)
        expect(page.locator(".nd-launch-menu")).to_have_count(0)
        expect(page.locator(".nd-review-badge")).to_have_count(0)
        page.go_back(wait_until="domcontentloaded")
        expect(page.locator(".nd-launch")).to_have_count(1)
        expect(page.locator(".nd-launch-menu")).to_have_count(1)

        if widgets:
            frames = page.locator('iframe[title="Interactive notebook output"]')
            expect(frames).to_have_count(5)
            for frame in frames.all():
                frame.scroll_into_view_if_needed()
                expect(frame.content_frame.locator("canvas")).to_be_visible(timeout=60000)
            frames.first.scroll_into_view_if_needed()
        if screenshot:
            page.screenshot(path=screenshot)
        assert not errors, errors

        if "tutorials/about_neurodesk/RISE_slideshow.ipynb" in routes:
            target = routes["tutorials/about_neurodesk/RISE_slideshow.ipynb"]
            page.goto(url + "/examples/workflows/RISE_slideshow.html?check=1#test", wait_until="domcontentloaded")
            page.wait_for_url(url + "/" + target + "?check=1#test")
            print("Verified the legacy RISE redirect with its query and fragment")

        # Verify interactive runtime assets, power-button visibility, sidebar navigation,
        # and service-worker cross-origin isolation (including widget iframes and cross-origin embeds).
        pages_manifest = page.request.get(url + "/_static/neurodesk/pages.json")
        expect_interactive = (Path(__file__).resolve().parents[2] / "books/interactive.yml").is_file()
        if expect_interactive:
            assert pages_manifest.ok, "books/interactive.yml exists but _static/neurodesk/pages.json is missing"
        if pages_manifest.ok:
            thebe_resp = page.request.get(url + "/thebe-lite.min.js")
            assert thebe_resp.ok and "neurodesk" in thebe_resp.text().lower(), "thebe-lite.min.js must be the Neurodesk loader"
            sw_resp = page.request.get(url + "/neurodesk-sw.js")
            assert sw_resp.ok and "/*__NEURODESK_ROUTES__*/" not in sw_resp.text(), "neurodesk-sw.js must have inlined routes"

            # Start from the homepage (non-interactive): Workspace button stays hidden and power button absent.
            page.goto(url + "/", wait_until="domcontentloaded")
            expect(page.locator(".nd-workspace-button")).to_be_attached(timeout=15000)
            expect(page.locator(".nd-workspace-button")).to_be_hidden()
            expect(page.locator(".myst-jp-nb-toolbar-power-btn")).to_have_count(0)

            # Navigate via sidebar (client-side SPA) into an interactive tutorial (PyBIDS).
            toc = page.locator(".myst-toc:visible")
            toc.get_by_role("link", name=re.compile("^Examples$", re.IGNORECASE)).click()
            toc.get_by_role("link", name=re.compile("^Workflows$", re.IGNORECASE)).click()
            toc.get_by_role("link", name=re.compile("PyBIDS", re.IGNORECASE)).click()
            expect(page.locator(".nd-interactive")).to_be_visible(timeout=15000)
            expect(page.locator(".myst-fm-launch-button")).to_be_hidden()
            expect(page.locator(".myst-jp-nb-toolbar-power-btn")).to_be_visible()
            expect(page.locator(".nd-workspace-button")).to_be_visible()
            page.locator(".myst-fm-block-header .nd-launch-menu summary").click()
            local_launch = page.locator(".nd-launch-menu .nd-launch-local")
            expect(local_launch).to_be_visible()
            expect(local_launch).to_have_text("Launch locally (in browser)")
            page.evaluate(
                """() => {
                    window.__ndPowerClicked = false;
                    const btn = document.querySelector(".myst-jp-nb-toolbar-power-btn");
                    btn.addEventListener("click", (e) => {
                        window.__ndPowerClicked = true;
                        e.preventDefault();
                        e.stopImmediatePropagation();
                    }, { capture: true, once: true });
                }"""
            )
            local_launch.click()
            expect(page.locator(".nd-launch-menu[open]")).to_have_count(0)
            assert page.evaluate("() => window.__ndPowerClicked") is True, (
                "Launch locally menu item must trigger the in-browser runtime power button"
            )

            # Navigate via sidebar out to a non-interactive page: both power button and Workspace button hide.
            toc.get_by_role("link", name=re.compile("^Structural imaging$", re.IGNORECASE)).click()
            expect(page.locator(".nd-interactive")).to_have_count(0)
            expect(page.locator(".nd-workspace-button")).to_be_hidden()
            expect(page.locator(".myst-jp-nb-toolbar-power-btn")).to_have_count(0)

            # Navigate back: both reappear cleanly.
            page.go_back(wait_until="domcontentloaded")
            expect(page.locator(".nd-interactive")).to_be_visible()
            expect(page.locator(".myst-jp-nb-toolbar-power-btn")).to_be_visible()
            expect(page.locator(".nd-workspace-button")).to_be_visible()

            # Register the isolation service worker on an interactive page, reload to enter
            # crossOriginIsolated mode, and verify SPA exit back to homepage marks YouTube credentialless.
            sw_scope = urlsplit(url + "/").path
            page.evaluate(
                """async (scope) => {
                    await navigator.serviceWorker.register(scope + "neurodesk-sw.js", { scope });
                    await navigator.serviceWorker.ready;
                }""",
                sw_scope,
            )
            page.reload(wait_until="domcontentloaded")
            assert page.evaluate("() => window.crossOriginIsolated") is True, "Expected interactive page to be crossOriginIsolated after SW reload"
            expect(page.locator(".nd-workspace-button")).to_be_visible(timeout=15000)

            # Verify page.js marks dynamically inserted cross-origin iframes credentialless while isolated.
            page.evaluate(
                """() => {
                    const frame = document.createElement("iframe");
                    frame.id = "nd-coep-test-frame";
                    frame.src = "https://www.youtube.com/embed/BffOZcV2oaY";
                    document.body.append(frame);
                }"""
            )
            expect(page.locator("#nd-coep-test-frame")).to_have_attribute("credentialless", "", timeout=5000)
            page.evaluate('() => document.getElementById("nd-coep-test-frame")?.remove()')

            # Navigating to the homepage must NOT be cross-origin isolated (SW scopes COEP to interactive pages).
            page.goto(url + "/", wait_until="domcontentloaded")
            assert page.evaluate("() => window.crossOriginIsolated") is False, "Homepage must not be crossOriginIsolated"
            expect(page.locator(".nd-workspace-button")).to_be_hidden()

            # Clean up service worker registration.
            page.evaluate(
                """async () => {
                    const regs = await navigator.serviceWorker.getRegistrations();
                    await Promise.all(regs.map((r) => r.unregister()));
                }"""
            )
            assert not errors, errors
            print("Verified interactive runtime loader, power button, Workspace dock, SW isolation, and YouTube credentialless")
        browser.close()
        print("Verified launch menu, raw download, page navigation, and Back")
        if widgets:
            print("Verified all five saved NiiVue canvases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--browser-executable")
    parser.add_argument("--widgets", action="store_true")
    parser.add_argument("--screenshot")
    args = parser.parse_args()
    verify(args.url.rstrip("/"), args.browser_executable, args.widgets, args.screenshot)
