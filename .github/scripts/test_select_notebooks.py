"""Unit tests for safe notebook matrix selection."""

import tempfile
import unittest
from pathlib import Path

from select_notebooks import select_notebooks, validate_notebook_path


class SelectNotebooksTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.books = self.root / "books"
        self.skip = self.root / "skip.txt"
        for rel in (
            "examples/functional/demo.ipynb",
            "examples/structural/demo_extra.ipynb",
            "examples/template.ipynb",
        ):
            target = self.books / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}", encoding="utf-8")
        self.skip.write_text("# comment\nexamples/template.ipynb\n", encoding="utf-8")

    def test_rejects_shell_metacharacters_traversal_and_symlinks(self):
        symlink = self.books / "examples/link.ipynb"
        symlink.symlink_to(self.books / "examples/functional/demo.ipynb")
        for bad in (
            "examples/$(id).ipynb",
            "examples/`id`.ipynb",
            "examples/a;b.ipynb",
            "../outside.ipynb",
            "/etc/passwd.ipynb",
            "examples/missing.ipynb",
            "examples/link.ipynb",
            "examples/not_a_notebook.md",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_notebook_path(bad, self.books)

    def test_selects_changed_notebooks_and_applies_skip_list(self):
        result = select_notebooks(
            books_dir=self.books,
            skip_file=self.skip,
            changed_files="examples/functional/demo.ipynb examples/template.ipynb examples/functional/demo.ipynb",
        )
        self.assertEqual(result, ["examples/functional/demo.ipynb"])

    def test_selector_matches_exact_path_before_substring_and_rejects_ambiguity(self):
        self.assertEqual(
            select_notebooks(
                books_dir=self.books,
                skip_file=self.skip,
                notebook_selector="books/examples/functional/demo.ipynb",
            ),
            ["examples/functional/demo.ipynb"],
        )
        with self.assertRaisesRegex(ValueError, "Multiple notebooks"):
            select_notebooks(
                books_dir=self.books,
                skip_file=self.skip,
                notebook_selector="demo",
            )

    def test_force_and_drift_select_all_non_skipped(self):
        expected = [
            "examples/functional/demo.ipynb",
            "examples/structural/demo_extra.ipynb",
        ]
        self.assertEqual(
            select_notebooks(books_dir=self.books, skip_file=self.skip, force_execution=True),
            expected,
        )
        self.assertEqual(
            select_notebooks(books_dir=self.books, skip_file=self.skip, drift_check=True),
            expected,
        )


if __name__ == "__main__":
    unittest.main()
