"""Unit tests for safe notebook matrix selection."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from select_notebooks import ZERO_SHA, changed_notebooks_from_git, select_notebooks, validate_notebook_path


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

    def test_git_diff_handles_adds_edits_renames_deletes_and_zero_or_missing_before(self):
        repo = self.root / "gitrepo"
        books = repo / "books"
        (books / "examples").mkdir(parents=True)

        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

        git("init")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")

        (books / "examples/a.ipynb").write_text("{}", encoding="utf-8")
        (books / "examples/b.ipynb").write_text("{}", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "root")
        c1 = git("rev-parse", "HEAD")

        # Root commit (no parent, zero before SHA)
        self.assertEqual(
            changed_notebooks_from_git(repo, books, ZERO_SHA, c1),
            ["examples/a.ipynb", "examples/b.ipynb"],
        )

        # Modify a, rename b -> c, add d, delete nothing yet
        (books / "examples/a.ipynb").write_text('{"v": 2}', encoding="utf-8")
        git("mv", "books/examples/b.ipynb", "books/examples/c.ipynb")
        (books / "examples/d.ipynb").write_text("{}", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "second")
        c2 = git("rev-parse", "HEAD")

        self.assertEqual(
            changed_notebooks_from_git(repo, books, c1, c2),
            ["examples/a.ipynb", "examples/c.ipynb", "examples/d.ipynb"],
        )

        # Delete d; deleted notebooks must be excluded
        git("rm", "books/examples/d.ipynb")
        git("commit", "-m", "delete d")
        c3 = git("rev-parse", "HEAD")
        self.assertEqual(changed_notebooks_from_git(repo, books, c2, c3), [])

        # Missing / force-pushed before SHA falls back cleanly to HEAD~1..HEAD
        (books / "examples/a.ipynb").write_text('{"v": 3}', encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "edit a")
        c4 = git("rev-parse", "HEAD")
        self.assertEqual(
            changed_notebooks_from_git(repo, books, "deadbeef" * 5, c4),
            ["examples/a.ipynb"],
        )


if __name__ == "__main__":
    unittest.main()
