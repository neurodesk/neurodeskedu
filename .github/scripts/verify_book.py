#!/usr/bin/env python3
"""Check the exported site's page coverage, launch links, and raw downloads."""

import argparse
import copy
from html.parser import HTMLParser
import json
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import yaml

from build_book import (
    RUNTIME,
    SHARED_SCREENSHOT_PATTERN,
    SW_ROUTES_PLACEHOLDER,
    TURBO_STREAM_ENQUEUE,
    discover,
    frontmatter,
    load_interactive,
    merge_streams,
    strip_outputs,
)


class PageLinks(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.links = []
        self.refresh = None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and "href" in attrs:
            self.links.append(attrs["href"])
        if tag == "meta" and attrs.get("http-equiv") == "refresh":
            self.refresh = attrs["content"].split("url=", 1)[1]


class PageFormatting(HTMLParser):
    """Catch title and screenshot layout regressions in every exported article."""

    def __init__(self, text):
        super().__init__()
        self.article = False
        self.heading = None
        self.h1_count = 0
        self.paragraph = None
        self.problems = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article":
            self.article = True
        if not self.article:
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.heading = ""
            self.h1_count += tag == "h1"
        if tag == "p":
            self.paragraph = {"screenshot": False, "text": ""}
        if tag == "img":
            canonical = attrs.get("data-canonical-url", "")
            if SHARED_SCREENSHOT_PATTERN.match(canonical) and attrs.get("src") != canonical:
                self.problems.append(f"Shared screenshot was not externalized: {canonical}")
            if self.paragraph is not None:
                origin = canonical or attrs.get("src", "")
                self.paragraph["screenshot"] |= (
                    "/screenshots/neurodesk/" in origin or "/static/tutorials/" in origin
                )

    def handle_data(self, text):
        if self.heading is not None:
            self.heading += text
        if self.paragraph is not None:
            self.paragraph["text"] += text

    def handle_endtag(self, tag):
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and self.heading is not None:
            if not self.heading.replace("¶", "").strip():
                self.problems.append("Empty heading")
            self.heading = None
        if tag == "p" and self.paragraph is not None:
            if self.paragraph["screenshot"]:
                self.problems.append("Screenshot is inline inside a paragraph; use a standalone figure")
            self.paragraph = None
        if tag == "article":
            self.article = False


def _check_image_node(node: dict, context: str) -> None:
    if node.get("type") != "image":
        return
    origin = node.get("urlSource", "")
    if not isinstance(origin, str):
        return
    if SHARED_SCREENSHOT_PATTERN.match(origin):
        assert node.get("url") == origin, f"{context}: shared screenshot was not externalized ({origin})"
        assert not node.get("urlOptimized"), f"{context}: shared screenshot kept urlOptimized ({origin})"
    elif origin.startswith("/static/tutorials/") and origin.endswith(".png"):
        assert not node.get("urlOptimized"), f"{context}: tutorial PNG kept urlOptimized ({origin})"


def verify_json_images(value, context: str) -> None:
    if isinstance(value, dict):
        _check_image_node(value, context)
        for child in value.values():
            verify_json_images(child, context)
    elif isinstance(value, list):
        for child in value:
            verify_json_images(child, context)


def verify_hydration_images(html: str, context: str) -> None:
    """Verify React Router 8 turbo-stream hydration data matches the rewritten image policy."""
    matches = list(TURBO_STREAM_ENQUEUE.finditer(html))
    if not matches:
        return
    payload = "".join(json.loads(match[2]) for match in matches)
    for line in payload.split("\n"):
        if not line.startswith("["):
            continue
        arr = json.loads(line)
        if not isinstance(arr, list):
            continue
        key_for = {f"_{i}": item for i, item in enumerate(arr)
                   if isinstance(item, str) and item in {"type", "url", "urlSource", "urlOptimized"}}
        if not key_for:
            continue
        for item in arr:
            if not isinstance(item, dict):
                continue
            node = {}
            for key, val in item.items():
                name = key_for.get(key)
                if name and isinstance(val, int) and not isinstance(val, bool) and 0 <= val < len(arr):
                    node[name] = arr[val]
            _check_image_node(node, context)


def verify_unique_review_ids(book: Path, pages: list[Path]) -> None:
    """Fail when pages share an nd_review_id, e.g. a reviewed notebook copied instead of the template."""
    owners = {}
    for source in pages:
        text = (book / source).read_text(encoding="utf-8")
        if source.suffix == ".ipynb":
            nb = json.loads(text)
            cells = nb.get("cells") or []
            first = cells[0] if cells and isinstance(cells[0], dict) and cells[0].get("cell_type") == "markdown" else None
            first_src = first.get("source", "") if first else ""
            cell_meta, _ = frontmatter("".join(first_src) if isinstance(first_src, list) else str(first_src))
            nb_meta = nb.get("metadata")
            nb_meta = nb_meta if isinstance(nb_meta, dict) else {}
            candidates = (cell_meta.get("nd_review_id"), nb_meta.get("nd_review_id"))
        else:
            metadata, _ = frontmatter(text)
            candidates = (metadata.get("nd_review_id") if isinstance(metadata, dict) else None,)
        review_id = next(
            (str(val).strip() for val in candidates if val is not None and str(val).strip()),
            "",
        )
        if review_id:
            owners.setdefault(review_id, []).append(source.as_posix())
    duplicates = {review_id: sorted(paths) for review_id, paths in sorted(owners.items()) if len(paths) > 1}
    if duplicates:
        raise AssertionError("Pages share an nd_review_id; give each copy a new ID or remove it: " + "; ".join(
            f"{review_id}: {', '.join(paths)}" for review_id, paths in duplicates.items()
        ))


def verify_download(source: Path, download: Path) -> None:
    """Notebook downloads carry everything except saved results; other pages are exact copies."""
    if source.suffix == ".ipynb":
        expected = strip_outputs(json.loads(source.read_text(encoding="utf-8")))
        assert json.loads(download.read_text(encoding="utf-8")) == expected, f"Download differs from its source: {source}"
    else:
        assert download.read_bytes() == source.read_bytes(), f"Download differs from its source: {source}"


def verify(book: Path, raw: Path) -> None:
    pages, _ = discover(book)
    verify_unique_review_ids(book, pages)
    output = book / "_build/html"
    routes = json.loads((output / "neurodesk-pages.json").read_text())
    settings = yaml.safe_load((book / "publishing.yml").read_text())
    assert set(routes) == {p.as_posix() for p in pages}, "Exported page inventory differs from the sources"
    assert len(set(routes.values())) == len(pages), "Page routes collide"
    for path in output.rglob("*"):
        rel = path.relative_to(output)
        if rel.parts[0] in {"_sources", "_static"}:
            continue
        if path.is_dir() and path.name == "_static" and len(rel.parts) > 1:
            raise AssertionError(f"Duplicate static directory exported at {rel}")
        if path.is_file() and path.suffix == ".ipynb":
            raise AssertionError(f"Duplicate notebook exported at {rel}")
    for path in output.glob("*.json"):
        verify_json_images(json.loads(path.read_text()), path.name)
    for source in pages:
        html = (output / routes[source.as_posix()] / "index.html").read_text()
        page = PageLinks(html)
        layout = PageFormatting(html)
        assert layout.h1_count == 1, f"Expected one article title: {source}"
        assert not layout.problems, f"{source}: {layout.problems}"
        verify_hydration_images(html, str(source))
        editor = (settings["repository"].replace("://github.com/", "://github.dev/") + "/blob"
                  if source.suffix == ".ipynb" else settings["repository"] + "/edit")
        edit_url = f"{editor}/{settings['branch']}/books/{quote(source.as_posix())}"
        assert edit_url in page.links, f"Incorrect source edit link: {source}"
        hubs = [url for url in page.links if "/hub/user-redirect/git-pull?" in url]
        assert len(hubs) == (len(settings["hubs"]) if source.suffix == ".ipynb" else 0), source
        for url in hubs:
            query = parse_qs(urlparse(url).query)
            assert query["repo"] == [settings["repository"]], source
            assert query["branch"] == [settings["branch"]], source
            assert query["urlpath"] == [f"lab/tree/{settings['repository'].rsplit('/', 1)[1]}/books/{source.as_posix()}"], source
        verify_download(raw / source, output / "_sources" / source)
        if source.suffix == ".ipynb":
            original = json.loads((book / source).read_text())
            staged = json.loads((book / "_build/myst-source" / source).read_text())
            assert {k: v for k, v in original["metadata"].items() if k != "widgets"} == {
                k: v for k, v in staged["metadata"].items() if k != "widgets"
            }, source
            original_cells = [c for c in original["cells"] if c["cell_type"] != "markdown"]
            staged_cells = [c for c in staged["cells"] if c["cell_type"] != "markdown"]
            assert len(original_cells) == len(staged_cells), source
            for before, after in zip(original_cells, staged_cells):
                if "scroll-output" in before.get("metadata", {}).get("tags", []):
                    before = {**before, "metadata": {**before["metadata"], "class": "nd-scroll-output"}}
                assert {k: v for k, v in before.items() if k != "outputs"} == {
                    k: v for k, v in after.items() if k != "outputs"
                }, source
                expected = merge_streams(copy.deepcopy(before.get("outputs", [])))
                assert len(expected) == len(after.get("outputs", [])), source
                for old_output, new_output in zip(expected, after.get("outputs", [])):
                    if "widgets" in original["metadata"] and "application/vnd.jupyter.widget-view+json" in old_output.get("data", {}):
                        assert "_static/widgets/" in new_output["data"]["text/html"], source
                    else:
                        assert old_output == new_output, source
    aliases = {p.with_suffix("").as_posix(): p.as_posix() for p in pages}
    aliases.update(settings.get("redirects", {}))
    for old, source in aliases.items():
        alias = output / (old + ".html")
        redirect = PageLinks(alias.read_text()).refresh
        assert redirect, alias
        assert (alias.parent / redirect / "index.html").resolve() == (
            output / routes[source] / "index.html"
        ).resolve(), alias
    interactive = load_interactive(book)
    if interactive:
        bundle = output / RUNTIME
        thebe_lite = (output / "thebe-lite.min.js").read_text()
        assert "neurodesk" in thebe_lite.lower(), "thebe-lite.min.js was not replaced with the Neurodesk runtime"
        leftover_chunks = list(output.rglob("*.thebe-lite.min.js*"))
        assert not leftover_chunks, f"Stale Pyodide thebe-lite chunks remain: {leftover_chunks}"
        sw_text = (output / "neurodesk-sw.js").read_text()
        assert SW_ROUTES_PLACEHOLDER not in sw_text, "neurodesk-sw.js did not inline interactive routes"
        expected_routes = {routes[source] for source in interactive}
        for route in expected_routes:
            assert json.dumps(route) in sw_text, f"Missing interactive route in neurodesk-sw.js: {route}"
        manifest = json.loads((bundle / "pages.json").read_text())
        assert set(manifest.get("pages", {})) == expected_routes, "pages.json routes differ from interactive.yml"
        for route, entry in manifest["pages"].items():
            assert "static" not in entry, f"Static outputs should be split into staticFile for {route}"
            if "staticFile" in entry:
                static_path = bundle / entry["staticFile"]
                assert static_path.is_file(), f"Missing static outputs file for {route}: {static_path}"
                assert isinstance(json.loads(static_path.read_text()), list), f"Invalid staticFile JSON for {route}"
            data = entry.get("data") or {}
            for dst_url in (data.get("urls") or {}).values():
                if not urlparse(dst_url).scheme:
                    assert (output / dst_url).is_file(), f"Relative data.urls target not published for {route}: {dst_url}"
            for spec in (data.get("datalad") or {}).values():
                idx = spec.get("index")
                if idx and not urlparse(idx).scheme:
                    assert (output / idx).is_file(), f"Relative data.datalad index not published for {route}: {idx}"
        assert (bundle / "licenses/THIRD_PARTY_LICENSES.md").is_file(), "Missing third-party licenses in browser runtime"
        assert (bundle / "page.js").is_file(), "Missing _static/neurodesk/page.js"
        intro_html = (output / routes["intro.md"] / "index.html").read_text()
        assert f"{RUNTIME.as_posix()}/page.js" in intro_html, "Site-wide page.js loader missing from intro.md"
    print(f"Verified {len(pages)} pages and article layouts, raw downloads, saved notebook cells, and {len(aliases)} redirects")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--book", type=Path, default=Path("books"))
    parser.add_argument("--raw-books", type=Path)
    args = parser.parse_args()
    verify(args.book, args.raw_books or args.book)
