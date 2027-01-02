import json
import io
import hashlib
import shutil
import struct
import tarfile
import zlib
from contextlib import redirect_stdout
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import yaml

import build_book
import install_oxipng
from build_book import adapt_markdown, controls, discover, embed_widgets, externalize_shared_images, finish, merge_streams, prepare
from verify_book import PageFormatting, PageLinks, verify_download, verify_hydration_images, verify_json_images


class BookBuildTests(unittest.TestCase):
    def test_author_and_date_are_shown_once_without_removing_code_or_license(self):
        text = ('# Example\n\n**Authors:** First Author, Second Author\n'
                '**Last updated:** 21 October 2026\n**Date**: 2025-01-01\n'
                '**License:** MIT\nAuthor of this tutorial explains the method.\n'
                '```text\nAuthor: Git User\nDate: commit date\n```\n')
        result = build_book.streamline_header(text, True, True)
        self.assertNotIn('**Authors:**', result)
        self.assertNotIn('**Last updated:**', result)
        self.assertNotIn('**Date**:', result)
        self.assertIn('**License:** MIT', result)
        self.assertIn('Author of this tutorial', result)
        self.assertIn('Author: Git User\nDate: commit date', result)
        self.assertEqual(build_book.streamline_header(text, False, False), text)

    def test_tutorial_pngs_remain_lossless_after_client_navigation(self):
        built = self.root / "published"
        built.mkdir()
        png, webp = "/edu/_public/view.png", "/edu/_public/view.webp"
        record = {"children": [
            {"type": "image", "urlSource": "/static/tutorials/topic/view.png",
             "url": png, "urlOptimized": webp},
            {"type": "image", "urlSource": "/photo.jpg",
             "url": "/_public/photo.jpg", "urlOptimized": "/_public/photo.webp"},
        ]}
        (built / "page.json").write_text(json.dumps(record))
        turbo = [
            {"_1": 2, "_3": 4, "_5": 6, "_12": 13},
            "type", "image", "url", png, "urlOptimized", webp,
            {"_1": 2, "_3": 8, "_5": 9, "_10": 11},
            "/_public/photo.jpg", "/_public/photo.webp", "note", "<safe & sound>\u2028line\u2029sep",
            "urlSource", "/static/tutorials/topic/view.png",
            {"_1": 2, "_5": 15}, ["non-string-value"],
        ]
        stream = json.dumps(turbo, ensure_ascii=False, separators=(",", ":")) + "\n"
        split_at = len(stream) // 2
        enqueue = (
            "<script>window.__reactRouterContext.streamController.enqueue("
            + build_book._escape_script_json(stream[:split_at]) + ");</script>"
            "<script>window.__reactRouterContext.streamController.enqueue("
            + build_book._escape_script_json(stream[split_at:]) + ");</script>"
        )
        (built / "page.html").write_text(
            f'<picture><source srcSet="{webp}" type="image/webp"><img src="{png}"></picture>'
            f'<source srcset="{webp}.backup"><source srcset="/_public/photo.webp">'
            '<script>' + json.dumps(record) + '</script>' + enqueue)
        (built / "_sources").mkdir()
        raw = built / "_sources/raw.json"
        raw.write_text(json.dumps(record))
        with self.assertRaises(AssertionError):
            verify_hydration_images((built / "page.html").read_text(), "before")
        self.assertEqual(build_book.preserve_screenshot_pngs(built), 1)
        published = json.loads((built / "page.json").read_text())
        self.assertNotIn("urlOptimized", published["children"][0])
        self.assertEqual(published["children"][0]["url"], png)
        self.assertEqual(published["children"][1], record["children"][1])
        verify_json_images(published, "page.json")
        html_out = (built / "page.html").read_text()
        self.assertNotIn("<picture", html_out)
        self.assertNotIn(f'srcSet="{webp}"', html_out)
        self.assertIn(f'<source srcset="{webp}.backup">', html_out)
        self.assertIn("/_public/photo.webp", html_out)
        verify_hydration_images(html_out, "page.html")
        # Verify React Router 8 turbo-stream merged split chunks, escaped Unicode/HTML chars,
        # skipped non-string urlOptimized values, and removed urlOptimized only on the tutorial PNG.
        encoded = html_out.split("enqueue(", 1)[1].split(");", 1)[0]
        self.assertNotIn("<safe", encoded)
        self.assertNotIn("\u2028", encoded)
        self.assertNotIn("\u2029", encoded)
        decoded_turbo = json.loads(json.loads(encoded).strip())
        self.assertEqual(decoded_turbo[0], {"_1": 2, "_3": 4, "_12": 13})
        self.assertEqual(decoded_turbo[7], {"_1": 2, "_3": 8, "_5": 9, "_10": 11})
        self.assertEqual(decoded_turbo[11], "<safe & sound>\u2028line\u2029sep")
        self.assertEqual(decoded_turbo[14], {"_1": 2, "_5": 15})
        self.assertEqual(json.loads(raw.read_text()), record)

    def test_empty_headings_are_removed_without_changing_code_examples(self):
        text = "## Section\n\n##### \nParagraph\n```markdown\n###\n```\n~~~text\n##\n~~~\n"
        result = adapt_markdown(text, set())
        self.assertNotIn("#####", result)
        self.assertIn("```markdown\n###\n```", result)
        self.assertIn("~~~text\n##\n~~~", result)

    def test_layout_check_catches_inline_screenshots_and_empty_headings(self):
        html = ('<article><h1>Title</h1><h3>¶</h3><p><img '
                'src="https://raw.githubusercontent.com/neurodesk/media/main/screenshots/neurodesk/terminal.png">'
                '<em>Caption</em></p></article>')
        result = PageFormatting(html)
        self.assertEqual(result.h1_count, 1)
        self.assertEqual(len(result.problems), 2)
        good = PageFormatting('<article><h1>Title</h1><figure><img '
                              'src="/static/tutorials/terminal.jpg"><figcaption>Caption</figcaption>'
                              '</figure><p><img src="github-icon.svg"> GitHub</p></article>')
        self.assertEqual(good.problems, [])
        image_only = PageFormatting('<article><p><img src="/static/tutorials/batch.png"> </p></article>')
        self.assertEqual(len(image_only.problems), 1)
        cached = PageFormatting(
            '<article><h1>Title</h1><figure><img src="/edu/_public/cached.png" '
            'data-canonical-url="https://raw.githubusercontent.com/neurodesk/media/main/screenshots/neurodesk/menu.png">'
            '</figure></article>'
        )
        self.assertEqual(len(cached.problems), 1)
        self.assertIn("not externalized", cached.problems[0])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.book = self.root / "books"
        self.book.mkdir()
        self.settings = yaml.safe_load(Path("books/publishing.yml").read_text())
        self.settings["redirects"] = {"old/page": "examples/topic/Test_one.ipynb"}
        (self.book / "myst.yml").write_text(Path("books/myst.yml").read_text())
        for name in ["intro.md", "examples/intro.md", "examples/topic/intro.md"]:
            path = self.book / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Introduction\n")
        self.source = Path("examples/topic/Test_one.ipynb")
        self.notebook = {
            "nbformat": 4, "nbformat_minor": 5,
            "metadata": {"nd_review_id": "test-review", "widgets": {"saved": "state"}},
            "cells": [
                {"cell_type": "markdown", "id": "header", "metadata": {},
                 "source": "# Example\n\n**Author:** Example Author\n"},
                {"cell_type": "code", "id": "compute", "metadata": {"tags": ["hide-input"]},
                 "execution_count": 4, "source": "raise RuntimeError('must not execute')",
                 "outputs": [{"output_type": "stream", "name": "stdout", "text": ["saved output\n"]}]},
            ],
        }
        (self.book / self.source).write_text(json.dumps(self.notebook))

    def test_discovers_new_pages_at_every_depth_and_orders_sections(self):
        for name in ["tutorials", "contribute"]:
            (self.book / name).mkdir()
            (self.book / name / "intro.md").write_text(f"# {name}\n")
        for name in ["review", "tutorials", "examples"]:
            (self.book / "contribute" / f"{name}.md").write_text(f"# {name}\n")
        pages, toc = discover(self.book)
        self.assertEqual([item["file"] for item in toc],
                         ["intro.md", "examples/intro.md", "tutorials/intro.md", "contribute/intro.md"])
        self.assertEqual([item["file"] for item in toc[-1]["children"]],
                         ["contribute/examples.md", "contribute/tutorials.md", "contribute/review.md"])
        self.assertEqual(toc[1]["children"][0]["children"], [{"file": self.source.as_posix()}])
        self.assertIn(self.source, pages)

    def test_duplicate_stems_fail_before_build(self):
        (self.book / self.source.with_suffix(".md")).write_text("# Duplicate\n")
        with self.assertRaisesRegex(ValueError, "share a source stem"):
            discover(self.book)

    def test_shared_screenshots_stay_external_in_html_and_navigation_without_cached_copies(self):
        origin = "https://raw.githubusercontent.com/neurodesk/media/main/screenshots/neurodesk/launcher.png"
        for asset_dir in ("_public", "build"):
            with self.subTest(asset_dir=asset_dir):
                built = self.root / f"published-{asset_dir}"
                (built / asset_dir).mkdir(parents=True)
                png, webp = f"/edu/{asset_dir}/shared.png", f"/edu/{asset_dir}/shared.webp"
                other = f"/edu/{asset_dir}/other.png"
                prefix_sibling = f"{png}.backup"
                image = {"type": "image", "url": png, "urlSource": origin, "urlOptimized": webp}
                foreign = {"type": "image", "url": other, "urlSource": "https://example.org/other.png"}
                sibling = {"type": "image", "url": prefix_sibling, "urlSource": "https://example.org/backup.png"}
                record = {"children": [image, foreign, sibling]}
                (built / "page.json").write_text(json.dumps(record))
                turbo = [
                    {"_1": 2, "_3": 4, "_5": 6, "_7": 8},
                    "type", "image", "url", png, "urlOptimized", webp, "urlSource", origin,
                ]
                enqueue = "window.__reactRouterContext.streamController.enqueue(" + json.dumps(
                    json.dumps(turbo, separators=(",", ":")) + "\n"
                ) + ");"
                page = (f'<link rel="preload" as="image" href="{png}"/>'
                        f'<meta name="image" content="{webp}"><picture>'
                        f'<source srcSet="{webp}" type="image/webp"/><img src="{png}"/></picture>'
                        f'<source srcset="{other}"/><source srcset="{prefix_sibling}"/>'
                        f'<img src="{prefix_sibling}"/><script>window.page = '
                        + json.dumps(record) + f';</script><script>{enqueue}</script>')
                (built / "index.html").write_text(page)
                for name in ["shared.png", "shared.webp", "other.png", "shared.png.backup"]:
                    (built / asset_dir / name).write_bytes(b"image")
                (built / "_sources").mkdir()
                raw = built / "_sources/example.json"
                raw.write_text(json.dumps(record))
                original = raw.read_bytes()

                with self.assertRaises(AssertionError):
                    verify_json_images(record, "before")
                with self.assertRaises(AssertionError):
                    verify_hydration_images(page, "before")
                self.assertEqual(externalize_shared_images(built), 1)
                article = json.loads((built / "page.json").read_text())
                self.assertEqual(article["children"][0]["url"], origin)
                self.assertNotIn("urlOptimized", article["children"][0])
                self.assertEqual(article["children"][1], foreign)
                self.assertEqual(article["children"][2], sibling)
                verify_json_images(article, "page.json")
                result = (built / "index.html").read_text()
                self.assertNotIn(f'"{png}"', result)
                self.assertNotIn(webp, result)
                self.assertNotIn('type="image/webp"', result)
                self.assertNotIn("<picture", result)
                self.assertIn(f'<img src="{origin}"', result)
                self.assertIn(f'<link rel="preload" as="image" href="{origin}"/>', result)
                self.assertIn(f'<source srcset="{other}"/>', result)
                self.assertIn(f'<source srcset="{prefix_sibling}"/>', result)
                self.assertIn(f'<img src="{prefix_sibling}"/>', result)
                verify_hydration_images(result, "index.html")
                encoded = result.split("enqueue(", 1)[1].split(");", 1)[0]
                decoded_turbo = json.loads(json.loads(encoded).strip())
                self.assertEqual(decoded_turbo[0], {"_1": 2, "_3": 4, "_7": 8})
                self.assertEqual(decoded_turbo[4], origin)
                self.assertEqual(raw.read_bytes(), original)
                self.assertFalse((built / asset_dir / "shared.png").exists())
                self.assertFalse((built / asset_dir / "shared.webp").exists())
                self.assertTrue((built / asset_dir / "other.png").exists())
                self.assertTrue((built / asset_dir / "shared.png.backup").exists())

    def test_shared_screenshot_url_split_across_hydration_chunks_and_escaped_by_context(self):
        built = self.root / "published-split"
        (built / "_public").mkdir(parents=True)
        origin = "https://raw.githubusercontent.com/neurodesk/media/main/screenshots/neurodesk/menu.png?v=1&mode=raw"
        png = "/edu/_public/shared-split.png"
        record = {"type": "image", "url": png, "urlSource": origin}
        (built / "page.json").write_text(json.dumps(record))
        turbo = [{"_1": 2, "_3": 4, "_5": 6}, "type", "image", "url", png, "urlSource", origin]
        stream = json.dumps(turbo, ensure_ascii=False, separators=(",", ":")) + "\n"
        # Split right inside the cached URL itself with no urlOptimized property present.
        split_at = stream.index("shared-split") + len("shared-")
        page = (
            f'<article><h1>Title</h1><figure><img src="{png}" '
            f'data-canonical-url="{origin.replace("&", "&amp;")}"/></figure></article>'
            f'<script>window.page = {json.dumps(record)};</script>'
            '<script>window.__reactRouterContext.streamController.enqueue('
            + build_book._escape_script_json(stream[:split_at]) + ');</script>'
            '<script>window.__reactRouterContext.streamController.enqueue('
            + build_book._escape_script_json(stream[split_at:]) + ');</script>'
        )
        (built / "index.html").write_text(page)
        (built / "_public/shared-split.png").write_bytes(b"image")

        self.assertEqual(externalize_shared_images(built), 1)
        self.assertFalse((built / "_public/shared-split.png").exists())
        article = json.loads((built / "page.json").read_text())
        self.assertEqual(article["url"], origin)
        verify_json_images(article, "page.json")
        result = (built / "index.html").read_text()
        self.assertNotIn(png, result)
        self.assertIn(f'<img src="{origin.replace("&", "&amp;")}"', result)
        self.assertIn(r"?v=1\u0026mode=raw", result)
        self.assertEqual(PageFormatting(result).problems, [])
        verify_hydration_images(result, "index.html")

    def test_external_image_rewrite_handles_optimized_property_positions(self):
        built = self.root / "published"
        (built / "build").mkdir(parents=True)
        origin = "https://raw.githubusercontent.com/neurodesk/media/review-branch/screenshots/neurodesk/menu.png"
        for index, image in enumerate([
            {"urlOptimized": "/build/menu.webp", "type": "image", "url": "/build/menu.png", "urlSource": origin},
            {"type": "image", "urlOptimized": "/build/menu.webp", "url": "/build/menu.png", "urlSource": origin},
            {"type": "image", "url": "/build/menu.png", "urlSource": origin, "urlOptimized": "/build/menu.webp"},
        ]):
            (built / f"page{index}.json").write_text(json.dumps(image))
        self.assertEqual(externalize_shared_images(built), 1)
        for path in built.glob("*.json"):
            result = json.loads(path.read_text())
            self.assertEqual(result["url"], origin)
            self.assertNotIn("urlOptimized", result)

    def test_legacy_heading_links_and_social_handles_remain_readable(self):
        text = "[Step](#1.-Project-setup) [Other](#custom-ID)\n> Github: @example\n"
        self.assertEqual(adapt_markdown(text, {"id-1-project-setup"}),
                         "[Step](#id-1-project-setup) [Other](#custom-ID)\n> Github: \\@example\n")

    def test_preparation_preserves_code_outputs_widgets_and_original_sources(self):
        before = (self.book / self.source).read_bytes()
        stage = self.root / "stage"
        pages, toc = discover(self.book)
        prepare(self.book, stage, pages, toc, self.settings,
                {"books/" + self.source.as_posix(): {"doi_url": "https://doi.org/10.5281/zenodo.12345"}})
        after = json.loads((stage / self.source).read_text())
        self.assertEqual(after["cells"][1:], self.notebook["cells"][1:])
        self.assertEqual(after["metadata"], self.notebook["metadata"])
        self.assertEqual((self.book / self.source).read_bytes(), before)
        text = "".join(after["cells"][0]["source"])
        self.assertIn("doi: 10.5281/zenodo.12345", text)
        self.assertIn("execute:\n  skip: true", text)
        self.assertIn("/edu/_sources/examples/topic/Test_one.ipynb", text)
        meta = yaml.safe_load(text.split("---\n")[1])
        self.assertEqual(meta["edit_url"],
                         "https://github.dev/neurodesk/neurodeskedu/blob/main/books/examples/topic/Test_one.ipynb")
        self.assertEqual(yaml.safe_load((stage / "intro.md").read_text().split("---\n")[1])["edit_url"],
                         "https://github.com/neurodesk/neurodeskedu/edit/main/books/intro.md")
        self.assertIn("{admonition} Unreviewed", text)
        self.assertEqual(text.count("/hub/user-redirect/git-pull?"), 5)

    def test_interactive_pages_use_the_browser_kernel_and_list_static_cells(self):
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "host": "mne", "python": "/opt/miniconda-latest/envs/mne-*/bin/python", "data": {"maxFileMB": 1},
            "static": [
                {"match": "must not execute", "reason": "Needs a tool without an arm64 build."},
                {"match": "RuntimeError", "reason": "Duplicate rule matching the same cell should deduplicate."},
            ]}}}))
        stage = self.root / "stage"
        pages, toc = discover(self.book)
        runtime_pages = prepare(self.book, stage, pages, toc, self.settings, {}, build_book.load_interactive(self.book))
        config = yaml.safe_load((stage / "myst.yml").read_text())
        self.assertEqual(config["project"]["jupyter"], {"lite": True})
        self.assertFalse((stage / "interactive.yml").exists())
        after = json.loads((stage / self.source).read_text())
        self.assertEqual(after["metadata"], self.notebook["metadata"])
        self.assertIn(":class: nd-interactive", "".join(after["cells"][0]["source"]))
        digest = hashlib.sha256(b"raise RuntimeError('must not execute')").hexdigest()
        self.assertEqual(runtime_pages[self.source.as_posix()], {
            "host": "mne", "python": "/opt/miniconda-latest/envs/mne-*/bin/python", "data": {"maxFileMB": 1},
            "static": [{"sha256": digest, "reason": "Needs a tool without an arm64 build.",
                        "outputs": self.notebook["cells"][1]["outputs"]}]})
        # Other pages keep their kernels and get no note.
        pages, toc = discover(self.book)
        self.assertEqual(prepare(self.book, self.root / "plain", pages, toc, self.settings, {}), {})
        self.assertNotIn("nd-interactive", "".join(json.loads((self.root / "plain" / self.source).read_text())["cells"][0]["source"]))
        self.assertIn(".myst-jp-nb-toolbar-power-btn", Path("books/_static/review-badge.css").read_text())

    def test_interactive_static_cell_does_not_duplicate_multi_chunk_stream_outputs(self):
        self.notebook["cells"][1]["outputs"] = [
            {"output_type": "stream", "name": "stdout", "text": "chunk-1\n"},
            {"output_type": "stream", "name": "stdout", "text": "chunk-2\n"},
            {"output_type": "stream", "name": "stdout", "text": "chunk-3\n"},
        ]
        (self.book / self.source).write_text(json.dumps(self.notebook))
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "static": [{"match": "must not execute", "reason": "Static replay test."}]}}}))
        stage = self.root / "stage-multichunk"
        pages, toc = discover(self.book)
        runtime_pages = prepare(self.book, stage, pages, toc, self.settings, {}, build_book.load_interactive(self.book))
        expected_outputs = [{"output_type": "stream", "name": "stdout", "text": "chunk-1\nchunk-2\nchunk-3\n"}]
        staged = json.loads((stage / self.source).read_text())
        self.assertEqual(staged["cells"][1]["outputs"], expected_outputs)
        self.assertEqual(runtime_pages[self.source.as_posix()]["static"][0]["outputs"], expected_outputs)
        # Verify merge_streams() itself does not mutate caller dictionaries.
        raw_streams = [
            {"output_type": "stream", "name": "stdout", "text": "a\n"},
            {"output_type": "stream", "name": "stdout", "text": "b\n"},
        ]
        merged = build_book.merge_streams(raw_streams)
        self.assertEqual(merged, [{"output_type": "stream", "name": "stdout", "text": "a\nb\n"}])
        self.assertEqual(raw_streams[0]["text"], "a\n")

    def test_interactive_settings_validate_schema_and_relative_data_paths(self):
        (self.book / "interactive.yml").write_text("pages:\n  examples/missing.ipynb: {}\n")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {"bogus": 1}}}))
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "data": {"urls": {"https://example.org/a.tar.gz": "mirror/missing.tar.gz"}}}}}))
        with self.assertRaisesRegex(ValueError, "must live under '_static/'"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "data": {"urls": {"https://example.org/a.tar.gz": "/_static/missing.tar.gz"}}}}}))
        with self.assertRaisesRegex(ValueError, "without leading '/'"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "data": {"datalad": {"https://datasets.datalad.org/demo": {"index": "_static/mirror/demo/files.json"}}}}}}))
        with self.assertRaisesRegex(ValueError, "missing local file"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "python": "/opt/envs/mne-*; rm -rf /"}}}))
        with self.assertRaisesRegex(ValueError, "invalid python glob"):
            build_book.load_interactive(self.book)
        (self.book / "interactive.yml").write_text(yaml.safe_dump({"pages": {self.source.as_posix(): {
            "static": [{"match": "no such code", "reason": "x"}]}}}))
        pages, toc = discover(self.book)
        with self.assertRaisesRegex(ValueError, "no code cell matches"):
            prepare(self.book, self.root / "stage", pages, toc, self.settings, {}, build_book.load_interactive(self.book))

    def test_browser_runtime_replaces_thebe_lite_inlines_sw_routes_and_splits_static(self):
        built = self.root / "html"
        runtime_src = self.root / "runtime-src"
        (runtime_src / "licenses").mkdir(parents=True)
        (runtime_src / "thebe-lite.min.js").write_text("// neurodesk thebe-lite")
        (runtime_src / "neurodesk-sw.js").write_text("const R = /*__NEURODESK_ROUTES__*/ null;\n")
        (runtime_src / "edu.js").write_text("// edu.js")
        (runtime_src / "page.js").write_text("// page.js")
        (runtime_src / "licenses/THIRD_PARTY_LICENSES.md").write_text("MIT / GPL-2.0\n")
        (runtime_src / ".installed-sha256").write_text("abc\n")
        (built / "_public").mkdir(parents=True)
        (built / "thebe-lite.min.js").write_text("// pyodide")
        (built / "284.thebe-lite.min.js").write_text("// pyodide chunk")
        (built / "_public/999.thebe-lite.min.js").write_text("// pyodide public chunk")
        static_entries = [{"sha256": "deadbeef", "reason": "static", "outputs": []}]
        build_book.install_runtime(
            built,
            {self.source.as_posix(): "examples/topic/test-one/"},
            {self.source.as_posix(): {"host": "neurodesktop-lite", "static": static_entries}},
            runtime_source=runtime_src,
        )
        bundle = built / "_static/neurodesk"
        self.assertEqual((built / "thebe-lite.min.js").read_text(), "// neurodesk thebe-lite")
        self.assertFalse((bundle / ".installed-sha256").exists())
        self.assertTrue((bundle / "licenses/THIRD_PARTY_LICENSES.md").is_file())
        sw = (built / "neurodesk-sw.js").read_text()
        self.assertNotIn("/*__NEURODESK_ROUTES__*/", sw)
        self.assertIn('["examples/topic/test-one/"]', sw)
        self.assertFalse((built / "284.thebe-lite.min.js").exists())
        self.assertFalse((built / "_public/999.thebe-lite.min.js").exists())
        manifest = json.loads((bundle / "pages.json").read_text())
        page_entry = manifest["pages"]["examples/topic/test-one/"]
        self.assertNotIn("static", page_entry)
        self.assertTrue(page_entry["staticFile"].startswith("static/"))
        self.assertEqual(json.loads((bundle / page_entry["staticFile"]).read_text()), static_entries)
        build_book.install_runtime(built, {}, {})
        self.assertFalse(bundle.exists())

    def test_stream_outputs_are_merged_per_stream_like_jupyter_book_1(self):
        stream = lambda name, text: {"output_type": "stream", "name": name, "text": text}
        result = {"output_type": "execute_result", "execution_count": 4, "metadata": {}, "data": {"text/plain": "1"}}
        self.notebook["cells"][1]["outputs"] = [
            stream("stderr", ["[dipy] INFO: Downloading\n"]), stream("stderr", "[dipy] INFO: From: url\n"),
            stream("stdout", ["Data shape: (81, 106)\n"]), stream("stderr", "10%\r100%\n"), result,
        ]
        (self.book / self.source).write_text(json.dumps(self.notebook))
        pages, toc = discover(self.book)
        prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
        outputs = json.loads((self.root / "stage" / self.source).read_text())["cells"][1]["outputs"]
        self.assertEqual(outputs, [
            stream("stderr", "[dipy] INFO: Downloading\n[dipy] INFO: From: url\n100%\n"),
            stream("stdout", ["Data shape: (81, 106)\n"]), result,
        ])
        self.assertEqual(merge_streams([]), [])

    def test_scroll_output_tag_marks_the_cell_for_the_scroll_style(self):
        self.notebook["cells"][1]["metadata"]["tags"].append("scroll-output")
        (self.book / self.source).write_text(json.dumps(self.notebook))
        pages, toc = discover(self.book)
        prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
        cell = json.loads((self.root / "stage" / self.source).read_text())["cells"][1]
        self.assertEqual(cell["metadata"]["class"], "nd-scroll-output")
        self.assertIn(".nd-scroll-output", Path("books/_static/review-badge.css").read_text())

    def test_progress_bar_cleanup_matches_carriage_return_semantics_in_linear_time(self):
        import random, re, time
        def clean(text):
            return merge_streams([{"output_type": "stream", "name": "stdout", "text": text}])[0]["text"]
        rng = random.Random(0)
        for _ in range(2000):
            text = "".join(rng.choice("ab\r\n") for _ in range(rng.randint(1, 12)))
            expected = re.sub(r".*\r(?=[^\n])", "", text.replace("\r\n", "\n")) if "\r" in text else text
            self.assertEqual(clean(text), expected, repr(text))
        start = time.monotonic()
        self.assertEqual(clean("0%\r50%\r100%" + "x" * 1_000_000), "100%" + "x" * 1_000_000)
        self.assertLess(time.monotonic() - start, 2)
        chunks = [{"output_type": "stream", "name": "stdout", "text": "y" * 100 + "\n"} for _ in range(20_000)]
        start = time.monotonic()
        self.assertEqual(merge_streams(chunks)[0]["text"], ("y" * 100 + "\n") * 20_000)
        self.assertLess(time.monotonic() - start, 2)

    def test_frontmatter_cell_without_trailing_newline_keeps_its_metadata(self):
        self.notebook["cells"][0]["source"] = "---\ntitle: Front Title\nsubtitle: Sub\n---"
        (self.book / self.source).write_text(json.dumps(self.notebook))
        pages, toc = discover(self.book)
        prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
        text = "".join(json.loads((self.root / "stage" / self.source).read_text())["cells"][0]["source"])
        meta = yaml.safe_load(text.split("---\n")[1])
        self.assertEqual((meta["title"], meta["subtitle"]), ("Front Title", "Sub"))
        self.assertEqual(text.count("---\n"), 2)

    def test_controls_follow_a_title_only_first_cell(self):
        self.notebook["cells"][0]["source"] = "# Example"
        (self.book / self.source).write_text(json.dumps(self.notebook))
        pages, toc = discover(self.book)
        prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
        text = "".join(json.loads((self.root / "stage" / self.source).read_text())["cells"][0]["source"])
        self.assertLess(text.index("# Example"), text.index("{dropdown} Run this notebook"))

    def test_title_after_preamble_or_in_later_cell_is_only_published_once(self):
        for title_in_first in (True, False):
            with self.subTest(title_in_first=title_in_first):
                self.notebook["cells"][0]["source"] = "Introductory note.\n\n"
                if title_in_first:
                    self.notebook["cells"][0]["source"] += "# Example\n\nBody.\n"
                else:
                    self.notebook["cells"].insert(1, {"cell_type": "markdown", "metadata": {},
                                                     "source": "# Example\n\nBody.\n"})
                original = json.dumps(self.notebook)
                (self.book / self.source).write_text(original)
                pages, toc = discover(self.book)
                prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
                result = json.loads((self.root / "stage" / self.source).read_text())
                text = "".join(result["cells"][0]["source"])
                self.assertEqual(yaml.safe_load(text.split("---\n")[1])["title"], "Example")
                self.assertNotIn("# Example", "".join("".join(c["source"]) for c in result["cells"]))
                self.assertIn("Body.", "".join("".join(c["source"]) for c in result["cells"]))
                self.assertEqual((self.book / self.source).read_text(), original)

    def test_launch_urls_identify_original_notebook_and_branch(self):
        text = controls(self.source, None, {}, self.settings)
        for line in text.splitlines():
            if not line.startswith("- "):
                continue
            url = line.split("(<", 1)[1].split(">)", 1)[0]
            query = parse_qs(urlparse(url).query)
            self.assertEqual(query["repo"], [self.settings["repository"]])
            self.assertEqual(query["branch"], ["main"])
            self.assertEqual(query["urlpath"], ["lab/tree/neurodeskedu/books/" + self.source.as_posix()])
        self.assertNotIn("nd-launch", controls(Path("tutorial.md"), None, {}, self.settings))

    def test_review_states_and_reviewer_visibility(self):
        labels = {"queued": "Unreviewed", "reviewed": "Reviewed", "stale": "Review out-of-date",
                  "in-progress": "Under review"}
        for state, label in labels.items():
            with self.subTest(state=state):
                text = controls(Path("page.md"), "id", {"id": {"state": state, "reviewers": ["reviewer"]}}, self.settings)
                self.assertIn("{admonition} " + label, text)
                self.assertEqual("@reviewer" in text, state in {"reviewed", "stale"})
        self.assertEqual(controls(Path("page.md"), None, {}, self.settings), "")

    def test_review_id_wins_over_a_registry_entry_for_the_same_path(self):
        reviews = {
            "own-id": {"state": "in-progress", "source_path": "other/page.ipynb"},
            "other-id": {"state": "reviewed", "source_path": self.source.as_posix(), "reviewers": ["someone"]},
        }
        text = controls(self.source, "own-id", reviews, self.settings)
        self.assertIn("{admonition} Under review", text)
        self.assertNotIn("@someone", text)
        self.assertIs(build_book.find_review_entry(self.source, "own-id", reviews), reviews["own-id"])
        self.assertIs(build_book.find_review_entry(self.source, " own-id\n", reviews), reviews["own-id"])
        # An ID the registry does not know still shows Unreviewed rather than the path's entry.
        text = controls(self.source, "unknown-id", reviews, self.settings)
        self.assertIn("{admonition} Unreviewed", text)
        self.assertIn("nd-review-badge--unreviewed", text)
        self.assertNotIn("@someone", text)

    def test_page_without_review_id_uses_its_registry_entry_by_source_path(self):
        issue = "https://github.com/neurodesk/neurodeskedu-reviews/issues/7"
        cases = {"reviewed": "Reviewed", "in-progress": "Under review", "queued": "Unreviewed",
                 "stale": "Review out-of-date", "unknown": "Unreviewed"}
        for state, label in cases.items():
            with self.subTest(state=state):
                reviews = {
                    "elsewhere": {"state": "reviewed", "source_path": "examples/other.ipynb"},
                    "match": {"state": state, "source_path": self.source.as_posix(),
                              "review_issue_url": issue, "reviewers": ["reviewer"]},
                }
                for review_id in (None, "", "   "):
                    text = controls(self.source, review_id, reviews, self.settings)
                    self.assertIn("{admonition} " + label, text)
                    expected = state if state in {"reviewed", "in-progress", "stale"} else "unreviewed"
                    self.assertIn("nd-review-badge--" + expected, text)
                    self.assertIn(f"[review issue](<{issue}>)", text)
                    self.assertEqual("[@reviewer](<https://github.com/reviewer>)" in text,
                                     state in {"reviewed", "stale"})
                    self.assertIn("nd-launch", text)

    def test_duplicate_source_paths_pick_a_badge_by_state_precedence(self):
        order = ["stale", "reviewed", "in-progress", "queued", "unreviewed"]
        labels = {"stale": "Review out-of-date", "reviewed": "Reviewed", "in-progress": "Under review",
                  "queued": "Unreviewed", "unreviewed": "Unreviewed"}
        for index, winner in enumerate(order):
            with self.subTest(winner=winner):
                reviews = {f"id-{state}": {
                    "state": state, "source_path": "page.md",
                    "review_issue_url": f"https://example.org/issues/{state}",
                } for state in reversed(order[index:])}
                entry = build_book.find_review_entry(Path("page.md"), None, reviews)
                self.assertEqual(entry["state"], winner)
                self.assertIn("{admonition} " + labels[winner], controls(Path("page.md"), None, reviews, self.settings))
        # Equal states prefer the highest issue number, independent of registry order.
        tied = [
            {"state": "reviewed", "source_path": "page.md"},
            *[{"state": "reviewed", "source_path": "page.md", "review_issue_url": f"https://example.org/issues/{n}"}
              for n in (3, 10, 2)],
        ]
        for entries in (tied, list(reversed(tied))):
            reviews = {f"id-{n}": entry for n, entry in enumerate(entries)}
            entry = build_book.find_review_entry(Path("page.md"), None, reviews)
            self.assertEqual(entry["review_issue_url"], "https://example.org/issues/10")

    def test_pages_missing_from_the_registry_get_no_review_badge(self):
        reviews = {"id": {"state": "reviewed", "source_path": "examples/indexed.ipynb", "reviewers": ["reviewer"]}}
        for page in ("intro.md", "contribute/review.md", "examples/template.ipynb", "examples/Indexed.ipynb"):
            with self.subTest(page=page):
                self.assertIsNone(build_book.find_review_entry(Path(page), None, reviews))
                self.assertNotIn("nd-review-badge", controls(Path(page), None, reviews, self.settings))
        self.assertEqual(controls(Path("intro.md"), None, reviews, self.settings), "")
        self.assertEqual(controls(Path("intro.md"), None, {"id": {"state": "reviewed"}}, self.settings), "")

    def test_preparation_falls_back_to_source_path_without_a_review_id(self):
        (self.book / "_static").mkdir()
        (self.book / "_static/reviews.json").write_text(json.dumps({"version": 2, "reviews": {
            "registry-id": {"state": "reviewed", "source_path": "examples/topic/plain.md", "reviewers": ["reviewer"]},
        }}))
        (self.book / "examples/topic/plain.md").write_text("# Plain\n\nText.\n")
        pages, toc = discover(self.book)
        prepare(self.book, self.root / "stage", pages, toc, self.settings, {})
        self.assertIn("{admonition} Reviewed", (self.root / "stage/examples/topic/plain.md").read_text())
        self.assertNotIn("nd-review-badge", (self.root / "stage/examples/topic/intro.md").read_text())
        notebook = json.loads((self.root / "stage" / self.source).read_text())
        # The notebook's own ID is not in the registry, so it shows Unreviewed.
        self.assertIn("{admonition} Unreviewed", "".join(notebook["cells"][0]["source"]))

    def test_saved_widgets_embed_their_model_dependencies_without_unrelated_models(self):
        mime = "application/vnd.jupyter.widget-view+json"
        self.notebook["cells"][1]["outputs"] = [{"output_type": "display_data", "metadata": {},
                                               "data": {mime: {"model_id": "viewer", "version_major": 2}}}]
        models = {"viewer": {"state": {"volume": "IPY_MODEL_volume", "_esm": "</script>"}},
                  "volume": {"state": {"data": [1, 2, 3]}}, "unrelated": {"state": {}}}
        self.notebook["metadata"]["widgets"] = {"application/vnd.jupyter.widget-state+json": {
            "version_major": 2, "version_minor": 0, "state": models,
        }}
        stage = self.root / "stage"
        embed_widgets(self.notebook, stage, self.source, "/edu")
        assets = list((stage / "_static/widgets").glob("*.html"))
        self.assertEqual(len(assets), 1)
        self.assertEqual(json.loads(self.widget_state(assets[0]))["state"],
                         {k: models[k] for k in ["viewer", "volume"]})
        output = self.notebook["cells"][1]["outputs"][0]["data"]["text/html"]
        self.assertIn("/edu/_static/widgets/" + assets[0].name, output)
        self.assertNotIn("widgets", self.notebook["metadata"])

    def test_widget_javascript_is_stored_once_and_referenced(self):
        mime = "application/vnd.jupyter.widget-view+json"
        esm = "export default {}; // " + "x" * 2000
        self.notebook["cells"][1]["outputs"] = [{"output_type": "display_data", "data": {mime: {"model_id": m}}}
                                                for m in ["first", "second"]]
        models = {m: {"state": {"_esm": esm, "volume": m}} for m in ["first", "second"]}
        self.notebook["metadata"]["widgets"] = {"application/vnd.jupyter.widget-state+json": {
            "version_major": 2, "version_minor": 0, "state": models,
        }}
        stage = self.root / "stage"
        embed_widgets(self.notebook, stage, self.source, "/edu")
        folder = stage / "_static/widgets"
        [shared] = folder.glob("esm-*.js")
        self.assertEqual(shared.read_text(), esm)
        for page in folder.glob("*.html"):
            state = json.loads(self.widget_state(page))["state"]
            [model] = state.values()
            self.assertEqual(model["state"]["_esm"], "nd-esm:" + shared.name)
            self.assertNotIn(esm, self.widget_state(page))

    def test_widget_views_without_saved_state_keep_the_text_fallback(self):
        self.notebook["metadata"].pop("widgets")
        data = {"application/vnd.jupyter.widget-view+json": {"model_id": "missing"},
                "text/plain": "Widget output"}
        self.notebook["cells"][1]["outputs"] = [{"output_type": "display_data", "data": data}]
        embed_widgets(self.notebook, self.root / "stage", self.source, "/edu")
        self.assertEqual(self.notebook["cells"][1]["outputs"][0]["data"], data)

    def test_widget_views_with_unsaved_models_keep_the_text_fallback(self):
        mime = "application/vnd.jupyter.widget-view+json"
        data = {mime: {"model_id": "closed"}, "text/plain": "Progress"}
        self.notebook["cells"][1]["outputs"] = [{"output_type": "display_data", "data": dict(data)}]
        self.notebook["metadata"]["widgets"] = {"application/vnd.jupyter.widget-state+json": {
            "version_major": 2, "version_minor": 0, "state": {},
        }}
        embed_widgets(self.notebook, self.root / "stage", self.source, "/edu")
        self.assertEqual(self.notebook["cells"][1]["outputs"][0]["data"], {"text/plain": "Progress"})

    def widget_state(self, page: Path) -> str:
        parts = json.loads(page.read_text().split("Promise.all(")[1].split(".map(")[0])
        return "".join((page.parent / part).read_text() for part in parts)

    def test_large_widget_state_is_split_into_publishable_parts(self):
        mime = "application/vnd.jupyter.widget-view+json"
        self.notebook["cells"][1]["outputs"] = [{"output_type": "display_data", "metadata": {},
                                               "data": {mime: {"model_id": "viewer"}}}]
        models = {"viewer": {"state": {"volume": "é" * 200}}}
        self.notebook["metadata"]["widgets"] = {"application/vnd.jupyter.widget-state+json": {
            "version_major": 2, "version_minor": 0, "state": models,
        }}
        stage = self.root / "stage"
        with mock.patch.object(build_book, "WIDGET_PART_SIZE", 64):
            embed_widgets(self.notebook, stage, self.source, "/edu")
        folder = stage / "_static/widgets"
        parts = sorted(folder.glob("*.txt"))
        self.assertGreater(len(parts), 10)
        self.assertTrue(all(part.stat().st_size <= 64 for part in parts))
        page = next(folder.glob("*.html"))
        self.assertEqual(json.loads(self.widget_state(page))["state"], models)
        iframe_html = self.notebook["cells"][1]["outputs"][0]["data"]["text/html"]
        self.assertIn('sandbox="allow-scripts"', iframe_html)
        self.assertNotIn("allow-same-origin", iframe_html)
        self.assertIn("data-nd-widget=", iframe_html)
        wrapper = page.read_text()
        self.assertIn('if (self.origin !== "null")', wrapper)
        self.assertIn("nd-widget-height", wrapper)
        self.assertIn(f'integrity="{build_book.REQUIRE_JS_SRI}" crossorigin="anonymous"', wrapper)
        self.assertIn(f'embed.integrity = "{build_book.HTML_MANAGER_SRI}"; embed.crossOrigin = "anonymous";', wrapper)

    def test_published_pngs_shrink_without_changing_pixels(self):
        import io
        from PIL import Image

        figure = Image.new("RGBA", (64, 64))
        figure.putdata([((x * y) % 7 * 30, x * 4, y * 4, 255) for y in range(64) for x in range(64)])
        stored = io.BytesIO()
        figure.save(stored, "PNG", compress_level=0)
        stage = self.root / "stage"
        built = stage / "_build/html"
        content = stage / "_build/site/content"
        content.mkdir(parents=True)
        route = "examples/topic/test-one"
        (content / "page.json").write_text(json.dumps({"location": "/" + str(self.source),
                                                       "slug": route.replace("/", ".")}))
        (built / route).mkdir(parents=True)
        (built / route / "index.html").write_text("<html><head></head><body></body></html>")
        (built / "build").mkdir()
        (built / "build/figure.png").write_bytes(stored.getvalue())
        (built / "build/photo.png").write_bytes(b"\xff\xd8\xff\xe0 a JPEG with a .png name")
        output = self.root / "output"
        finish(stage, self.book, output, [self.source], self.settings)
        optimized = output / "build/figure.png"
        self.assertLess(optimized.stat().st_size, len(stored.getvalue()))
        self.assertEqual(Image.open(optimized).convert("RGBA").tobytes(), figure.tobytes())
        self.assertEqual((output / "build/photo.png").read_bytes(), b"\xff\xd8\xff\xe0 a JPEG with a .png name")

    def assert_stripped_download(self, output):
        raw = json.loads((self.book / self.source).read_text())
        download = json.loads((output / "_sources" / self.source).read_text())
        self.assertTrue(any(c.get("outputs") for c in raw["cells"]), "The fixture needs saved outputs")
        for cell in raw["cells"]:
            if cell["cell_type"] == "code":
                cell.update(outputs=[], execution_count=None)
        raw["metadata"].pop("widgets", None)
        self.assertEqual(download, raw)

    def test_downloads_drop_saved_results_and_nothing_else(self):
        notebook = {
            "nbformat": 4, "nbformat_minor": 5,
            "metadata": {"kernelspec": {"name": "python3"}, "nd_review_id": "id-1", "widgets": {"state": "é"}},
            "cells": [
                {"cell_type": "markdown", "id": "a", "metadata": {}, "source": "# Café",
                 "attachments": {"figure.png": {"image/png": "AAAA"}}},
                {"cell_type": "code", "id": "b", "metadata": {"tags": ["hide-input"]}, "source": ["x = 1\n", "x"],
                 "execution_count": 3, "outputs": [{"output_type": "stream", "name": "stdout", "text": "1"}]},
                {"cell_type": "raw", "id": "c", "metadata": {}, "source": "raw"},
            ],
        }
        source, download = self.root / "source.ipynb", self.root / "nested/download.ipynb"
        source.write_text(json.dumps(notebook), encoding="utf-8")
        before = source.read_bytes()
        build_book.export_source(source, download)
        self.assertEqual(source.read_bytes(), before)
        notebook["metadata"].pop("widgets")
        notebook["cells"][1].update(outputs=[], execution_count=None)
        self.assertEqual(json.loads(download.read_text(encoding="utf-8")), notebook)
        verify_download(source, download)

        for key, value in (("source", "x = 2"), ("outputs", [{"output_type": "stream"}])):
            with self.subTest(key=key):
                changed = json.loads(download.read_text(encoding="utf-8"))
                changed["cells"][1][key] = value
                other = self.root / "changed.ipynb"
                other.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaisesRegex(AssertionError, "Download differs"):
                    verify_download(source, other)

        page, copy = self.root / "page.md", self.root / "copy.md"
        page.write_bytes(b"# Page\r\n")
        build_book.export_source(page, copy)
        self.assertEqual(copy.read_bytes(), page.read_bytes())

    def test_export_requires_every_page_and_preserves_raw_downloads_and_aliases(self):
        stage = self.root / "stage"
        built = stage / "_build/html"
        content = stage / "_build/site/content"
        content.mkdir(parents=True)
        built.mkdir()
        pages = [self.source]
        output = self.root / "output"
        with self.assertRaisesRegex(ValueError, "Missing exported pages"):
            finish(stage, self.book, output, pages, self.settings)
        route = "examples/topic/test-one"
        (content / "page.json").write_text(json.dumps({"location": "/" + str(self.source),
                                                       "slug": route.replace("/", ".")}))
        (built / route).mkdir(parents=True)
        (built / "myst-theme.css").write_text("code { color: green; }")
        theme_url = self.settings["base_url"] + "/myst-theme.css"
        (built / route / "index.html").write_text(
            f'<html><head><link rel="stylesheet" href="{theme_url}"></head><body>saved output</body></html>')
        for copy in [
            built / "_static/widgets/w.html",
            built / "_public/_static/widgets/w.html",
            built / "build/_static/widgets/w.html",
        ]:
            copy.parent.mkdir(parents=True)
            copy.write_text("widget")
        (built / "_public/Test_one-0123.ipynb").write_text("{}")
        (built / "build/Test_one-0123.ipynb").write_text("{}")
        finish(stage, self.book, output, pages, self.settings)
        self.assertIn(f'href="{theme_url}"', (output / route / "index.html").read_text())
        self.assertNotIn('myst-theme.css?v=', (output / route / "index.html").read_text())
        self.assertTrue((output / "_static/widgets/w.html").exists())
        self.assertFalse((output / "_public/_static").exists())
        self.assertFalse((output / "build/_static").exists())
        self.assertEqual(list((output / "_public").glob("*.ipynb")), [])
        self.assertEqual(list((output / "build").glob("*.ipynb")), [])
        self.assert_stripped_download(output)
        self.assertIn('name="citation_author" content="Example Author"', (output / route / "index.html").read_text())
        self.assertIn('location.replace("https://neurodesk.org/edu/"', (output / route / "index.html").read_text())
        self.assertIn('<script src="/edu/_static/launch-menu.js" defer>', (output / route / "index.html").read_text())
        self.assertIn('<script src="/edu/_static/home-button.js" defer>', (output / route / "index.html").read_text())
        alias = (output / "old/page.html").read_text()
        self.assertIn("../examples/topic/test-one/", alias)
        self.assertIn("location.search + location.hash", alias)
        self.assertTrue((output / ".nojekyll").exists())

    @unittest.skipUnless(os.environ.get("BOOK_INTEGRATION_TEST"), "set BOOK_INTEGRATION_TEST=1 to run Jupyter Book")
    def test_real_engine_uses_saved_outputs_without_executing(self):
        (self.book / "publishing.yml").write_text(yaml.safe_dump(self.settings))
        (self.book / "_static").mkdir(exist_ok=True)
        (self.book / "_static/widget.txt").write_text("static asset")
        (self.book / "myst.yml").write_text(yaml.safe_dump({
            "version": 1, "project": {"static_files": ["_static"]},
            "site": {"template": "book-theme", "options": {"folders": True}},
        }))
        self.notebook["metadata"].pop("widgets")
        (self.book / self.source).write_text(json.dumps(self.notebook))
        subprocess.run([sys.executable, ".github/scripts/build_book.py", "--book", str(self.book)], check=True)
        output = self.book / "_build/html"
        page = output / "examples/topic/test-one/index.html"
        self.assertIn("saved output", page.read_text())
        self.assertIn(
            f"https://github.dev/neurodesk/neurodeskedu/blob/{self.settings['branch']}/books/{self.source}",
            PageLinks(page.read_text()).links,
        )
        self.assert_stripped_download(output)
        self.assertTrue((output / "_static/widget.txt").exists())
        for asset_dir in build_book.ASSET_DIRS:
            self.assertFalse((output / asset_dir / "_static").exists())
            self.assertEqual(list((output / asset_dir).glob("*.ipynb")), [])
        launches = [url for url in PageLinks(page.read_text()).links if "/hub/user-redirect/git-pull?" in url]
        self.assertEqual(len(launches), 5)
        article = json.loads((self.book / "_build/myst-source/_build/site/content/examples.topic.test-one.json").read_text())
        self.assertEqual(article["frontmatter"]["execute"], {"skip": True})
        subprocess.run([sys.executable, ".github/scripts/verify_book.py", "--book", str(self.book)], check=True)


class PngOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "figure.png"

    def write_png(self):
        from PIL import Image
        Image.new("RGBA", (64, 64), (15, 30, 45, 255)).save(self.path, compress_level=0)
        return self.path.read_bytes()

    def test_decoder_failures_warn_and_preserve_input(self):
        for data in (b"\xff\xd8\xff\xe0 a JPEG", self.write_png()[:40]):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                with redirect_stdout(io.StringIO()) as output:
                    build_book.optimize_png(self.path)
                self.assertIn("::warning::Left figure.png unoptimized:", output.getvalue())
                self.assertEqual(self.path.read_bytes(), data)

    def test_native_16_bit_rgb_samples_survive_optimization(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        width, height = 64, 64
        samples = bytes().join(struct.pack(">HHH", x * 997, y * 991, (x * y * 31) % 65536)
                              for y in range(height) for x in range(width))
        rows = b"".join(b"\0" + samples[y * width * 6:(y + 1) * width * 6] for y in range(height))
        original = (b"\x89PNG\r\n\x1a\n"
                    + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 16, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(rows, level=0)) + chunk(b"IEND", b""))
        self.path.write_bytes(original)
        build_book.optimize_png(self.path)
        optimized = self.path.read_bytes()
        self.assertLess(len(optimized), len(original))
        self.assertEqual(struct.unpack(">IIBBBBB", optimized[16:29]), (64, 64, 16, 2, 0, 0, 0))
        compressed = b""
        offset = 8
        while offset < len(optimized):
            length = struct.unpack(">I", optimized[offset:offset + 4])[0]
            if optimized[offset + 4:offset + 8] == b"IDAT":
                compressed += optimized[offset + 8:offset + 8 + length]
            offset += length + 12
        filtered = zlib.decompress(compressed)
        decoded = bytearray()
        previous = bytearray(width * 6)
        for y in range(height):
            offset = y * (width * 6 + 1)
            filter_type = filtered[offset]
            row = bytearray(filtered[offset + 1:offset + 1 + width * 6])
            for x in range(len(row)):
                left = row[x - 6] if x >= 6 else 0
                above = previous[x]
                upper_left = previous[x - 6] if x >= 6 else 0
                prediction = left + above - upper_left
                paeth = min((left, above, upper_left), key=lambda value: abs(prediction - value))
                predictors = (0, left, above, (left + above) // 2, paeth)
                row[x] = (row[x] + predictors[filter_type]) % 256
            decoded.extend(row)
            previous = row
        self.assertEqual(decoded, samples)

    def test_missing_input_fails(self):
        with self.assertRaisesRegex(RuntimeError, "oxipng failed"):
            build_book.optimize_png(self.path)

    def test_missing_tool_fails_before_build_and_during_optimization(self):
        self.write_png()
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}):
            with self.assertRaises(FileNotFoundError):
                build_book.optimize_png(self.path)
            result = subprocess.run([sys.executable, ".github/scripts/build_book.py", "--book", str(self.root)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("run python .github/scripts/install_oxipng.py", result.stderr)
            with self.assertRaisesRegex(FileNotFoundError, "oxipng is required"):
                finish(self.root, self.root, self.root, [], {})

    def test_nonexecutable_tool_fails(self):
        binary = self.root / "oxipng"
        shutil.copyfile(shutil.which("oxipng"), binary)
        binary.chmod(0o644)
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}):
            with self.assertRaises(PermissionError):
                build_book.optimize_png(self.path)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses file permissions")
    def test_file_access_failures_propagate_without_warning(self):
        original = self.write_png()
        for mode in (0o000, 0o444):
            with self.subTest(mode=mode):
                self.path.chmod(mode)
                try:
                    with redirect_stdout(io.StringIO()) as output:
                        with self.assertRaisesRegex(RuntimeError, "Failed to open file for reading|Permission denied"):
                            build_book.optimize_png(self.path)
                    self.assertEqual(output.getvalue(), "")
                finally:
                    self.path.chmod(0o600)
                self.assertEqual(self.path.read_bytes(), original)


class OxipngInstallerTests(unittest.TestCase):
    def test_archive_integrity_and_atomic_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            installed = destination / "oxipng"
            installed.write_bytes(b"previous installation")
            for scenario in ("checksum", "symlink", "version", "success", "success"):
                with self.subTest(scenario=scenario):
                    archive_bytes = io.BytesIO()
                    with tarfile.open(fileobj=archive_bytes, mode="w:gz") as archive:
                        member = tarfile.TarInfo(f"oxipng-{install_oxipng.VERSION}-test/oxipng")
                        version = "wrong" if scenario == "version" else install_oxipng.VERSION
                        executable = f"#!/bin/sh\necho oxipng {version}\n".encode()
                        if scenario == "symlink":
                            member.type = tarfile.SYMTYPE
                            member.linkname = "../../outside"
                        else:
                            member.size = len(executable)
                        archive.addfile(member, io.BytesIO(executable))
                    data = archive_bytes.getvalue()
                    digest = "wrong" if scenario == "checksum" else hashlib.sha256(data).hexdigest()
                    host = (install_oxipng.platform.system(), install_oxipng.platform.machine())
                    before = installed.read_bytes()
                    with mock.patch.object(install_oxipng, "ASSETS", {host: ("test", digest)}), \
                         mock.patch.object(install_oxipng, "urlopen", return_value=io.BytesIO(data)):
                        if scenario == "success":
                            self.assertEqual(install_oxipng.install(destination), installed)
                            self.assertEqual(installed.read_bytes(), executable)
                            self.assertTrue(os.access(installed, os.X_OK))
                        else:
                            with self.assertRaises(RuntimeError):
                                install_oxipng.install(destination)
                            self.assertEqual(installed.read_bytes(), before)
                    self.assertEqual(list(destination.iterdir()), [installed])


class LinkValidationTests(unittest.TestCase):
    def test_link_rejects_non_http_and_control_char_urls(self):
        self.assertEqual(
            build_book.link("DOI", "https://doi.org/10.5281/zenodo.12345"),
            "[DOI](<https://doi.org/10.5281/zenodo.12345>)",
        )
        for bad in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "//evil.example/path",
            "https://example.org/foo\nbar",
            "https:///missing-host",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    build_book.link("Label", bad)


if __name__ == "__main__":
    unittest.main()
