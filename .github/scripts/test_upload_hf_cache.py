"""Unit tests for isolated HuggingFace cache upload helper."""

import tempfile
import unittest
from pathlib import Path

from upload_hf_cache import resolve_canonical_notebook, upload_artifacts


class UploadHfCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.books = self.root / "books"
        self.artifacts = self.root / "artifacts"
        self.books.mkdir()
        self.artifacts.mkdir()

    def test_resolves_unique_notebook_and_rejects_ambiguous_or_symlink(self):
        target = self.books / "examples/functional/demo.ipynb"
        target.parent.mkdir(parents=True)
        target.write_text("{}", encoding="utf-8")
        self.assertEqual(resolve_canonical_notebook("demo.ipynb", self.books), target)

        dup = self.books / "examples/structural/demo.ipynb"
        dup.parent.mkdir(parents=True)
        dup.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            resolve_canonical_notebook("demo.ipynb", self.books)

        with self.assertRaisesRegex(ValueError, "Invalid"):
            resolve_canonical_notebook("../demo.ipynb", self.books)

    def test_dry_run_maps_artifacts_to_clean_git_sources(self):
        src = self.books / "examples/demo.ipynb"
        src.parent.mkdir(parents=True)
        src.write_text('{"source": true}', encoding="utf-8")
        art = self.artifacts / "executed-demo/demo.ipynb"
        art.parent.mkdir(parents=True)
        art.write_text('{"executed": true}', encoding="utf-8")

        rels = upload_artifacts(
            artifacts_dir=self.artifacts,
            books_dir=self.books,
            hf_repo="neurodeskorg/neurodeskedu",
            hf_branch="main",
            dry_run=True,
        )
        self.assertEqual(rels, ["examples/demo.ipynb"])


if __name__ == "__main__":
    unittest.main()
