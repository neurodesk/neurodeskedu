import json
from pathlib import Path
import tempfile
import unittest

from build_book import discover
from verify_book import verify_unique_review_ids


class UniqueReviewIdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.book = Path(self.temp.name)

    def notebook(self, name: str, review_id=None) -> Path:
        metadata = {"kernelspec": {"name": "python3"}}
        if review_id is not None:
            metadata["nd_review_id"] = review_id
        path = self.book / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": metadata, "cells": []}),
                        encoding="utf-8")
        return Path(name)

    def markdown(self, name: str, text: str) -> Path:
        path = self.book / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return Path(name)

    def test_unique_ids_pass(self):
        pages = [self.notebook("a/one.ipynb", "id-1"), self.notebook("b/two.ipynb", "id-2"),
                 self.markdown("three.md", "---\ntitle: Three\nnd_review_id: id-3\n---\n# Three\n")]
        verify_unique_review_ids(self.book, pages)

    def test_pages_without_ids_pass(self):
        pages = [
            self.notebook("one.ipynb"), self.notebook("two.ipynb"),
            self.notebook("empty.ipynb", ""), self.notebook("blank.ipynb", "   "),
            self.notebook("null.ipynb", None),
            self.markdown("plain.md", "# Plain\n"),
            self.markdown("other.md", "---\ntitle: Other\n---\n# Other\n"),
            self.markdown("empty.md", "---\nnd_review_id: ''\n---\n# Empty\n"),
            self.markdown("blank.md", "---\nnd_review_id: '  '\n---\n# Blank\n"),
            self.markdown("null.md", "---\nnd_review_id:\n---\n# Null\n"),
            self.markdown("body.md", "# Body\n\n---\nnd_review_id: id-1\n---\n"),
            self.markdown("body2.md", "# Body\n\n---\nnd_review_id: id-1\n---\n"),
        ]
        (self.book / "list.ipynb").write_text(json.dumps({"metadata": ["not", "a", "dict"], "cells": []}))
        pages.append(Path("list.ipynb"))
        verify_unique_review_ids(self.book, pages)

    def test_duplicate_ids_across_notebooks_fail_with_every_path(self):
        pages = [self.notebook("z/copy.ipynb", "shared-id"), self.notebook("a/original.ipynb", "shared-id"),
                 self.notebook("other.ipynb", "other-id")]
        with self.assertRaises(AssertionError) as raised:
            verify_unique_review_ids(self.book, pages)
        message = str(raised.exception)
        self.assertIn("shared-id: a/original.ipynb, z/copy.ipynb", message)
        self.assertNotIn("other-id", message)
        self.assertNotIn("other.ipynb", message)

    def test_whitespace_around_an_id_does_not_hide_a_duplicate(self):
        pages = [self.notebook("one.ipynb", "shared-id"), self.notebook("two.ipynb", " shared-id\n")]
        with self.assertRaisesRegex(AssertionError, "shared-id: one.ipynb, two.ipynb"):
            verify_unique_review_ids(self.book, pages)

    def test_duplicate_ids_across_notebook_and_markdown_fail(self):
        pages = [self.notebook("examples/page.ipynb", "shared-id"),
                 self.markdown("examples/page-copy.md", "---\r\nnd_review_id: shared-id\r\n---\r\n# Copy\r\n"),
                 self.notebook("examples/third.ipynb", "shared-id")]
        with self.assertRaisesRegex(
            AssertionError,
            "shared-id: examples/page-copy.md, examples/page.ipynb, examples/third.ipynb",
        ):
            verify_unique_review_ids(self.book, pages)

    def test_every_duplicate_id_is_reported(self):
        pages = [self.notebook("a.ipynb", "id-b"), self.notebook("b.ipynb", "id-b"),
                 self.notebook("c.ipynb", "id-a"), self.notebook("d.ipynb", "id-a")]
        with self.assertRaisesRegex(AssertionError, "id-a: c.ipynb, d.ipynb; id-b: a.ipynb, b.ipynb"):
            verify_unique_review_ids(self.book, pages)

    def test_duplicate_id_in_notebook_cell_frontmatter_fails(self):
        fm_nb = self.book / "fm.ipynb"
        fm_nb.write_text(json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{"cell_type": "markdown", "metadata": {}, "source": "---\nnd_review_id: shared-id\n---\n# Title\n"}],
        }), encoding="utf-8")
        pages = [self.notebook("meta.ipynb", "shared-id"), Path("fm.ipynb")]
        with self.assertRaisesRegex(AssertionError, "shared-id: fm.ipynb, meta.ipynb"):
            verify_unique_review_ids(self.book, pages)

    def test_published_book_has_no_duplicate_review_ids(self):
        book = Path("books")
        if not (book / "intro.md").exists():
            self.skipTest("Run from the repository root to check the real book")
        pages, _ = discover(book)
        verify_unique_review_ids(book, pages)


if __name__ == "__main__":
    unittest.main()
