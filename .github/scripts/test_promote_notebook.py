import copy
import json
import os
import stat
from pathlib import Path
import tempfile
import unittest

from promote_notebook import extract_notebook_fingerprint, notebooks_match, promote_file, restore_tracking_metadata


class NotebookFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.notebook = {
            "nbformat": 4, "nbformat_minor": 5,
            "metadata": {
                "kernelspec": {"name": "python3", "display_name": "Python 3"},
                "authors": [{"name": "Example Author"}],
            },
            "cells": [
                {"cell_type": "markdown", "id": "intro", "metadata": {}, "source": "# Example\n"},
                {"cell_type": "code", "id": "run", "execution_count": 1,
                 "metadata": {"tags": ["hide-input"], "ExecuteTime": {"end_time": "2026-01-01"}},
                 "source": "print('hello')", "outputs": [{"output_type": "stream", "name": "stdout", "text": "hello\n"}]},
            ],
        }
        self.local = self.write("local.ipynb", self.notebook)

    def write(self, name: str, notebook: dict) -> str:
        path = self.root / name
        path.write_text(json.dumps(notebook), encoding="utf-8")
        return str(path)

    def variant(self, change) -> str:
        notebook = copy.deepcopy(self.notebook)
        change(notebook)
        return self.write("remote.ipynb", notebook)

    def test_review_id_does_not_change_the_fingerprint(self):
        changes = {
            "added": lambda nb: nb["metadata"].update(nd_review_id="new-id"),
            "empty": lambda nb: nb["metadata"].update(nd_review_id=""),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                remote = self.variant(change)
                self.assertTrue(notebooks_match(self.local, remote))
                self.assertTrue(notebooks_match(remote, self.local))
                self.assertNotIn("nd_review_id", extract_notebook_fingerprint(remote)["metadata"])
        self.notebook["metadata"]["nd_review_id"] = "old-id"
        self.local = self.write("local.ipynb", self.notebook)
        self.assertTrue(notebooks_match(self.local, self.variant(lambda nb: nb["metadata"].update(nd_review_id="other-id"))))
        self.assertTrue(notebooks_match(self.local, self.variant(lambda nb: nb["metadata"].pop("nd_review_id"))))
        # The fingerprint must not modify the notebook it reads.
        self.assertEqual(json.loads(Path(self.local).read_text(encoding="utf-8"))["metadata"]["nd_review_id"], "old-id")

    def test_execution_artifacts_do_not_change_the_fingerprint(self):
        def rerun(nb):
            nb["cells"][1].update(execution_count=7, id="other", outputs=[])
            nb["cells"][1]["metadata"]["ExecuteTime"] = {"end_time": "2026-12-17"}
        self.assertTrue(notebooks_match(self.local, self.variant(rerun)))

    def test_content_and_other_metadata_changes_do_not_match(self):
        changes = {
            "code cell": lambda nb: nb["cells"][1].update(source="print('changed')"),
            "markdown cell": lambda nb: nb["cells"][0].update(source="# Changed\n"),
            "cell tags": lambda nb: nb["cells"][1]["metadata"].update(tags=[]),
            "added cell": lambda nb: nb["cells"].append({"cell_type": "markdown", "metadata": {}, "source": "More"}),
            "kernelspec": lambda nb: nb["metadata"]["kernelspec"].update(name="ir"),
            "authors": lambda nb: nb["metadata"].update(authors=[{"name": "Someone Else"}]),
            "removed kernelspec": lambda nb: nb["metadata"].pop("kernelspec"),
            "other metadata": lambda nb: nb["metadata"].update(nd_review_id="id", language_info={"name": "python"}),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.assertFalse(notebooks_match(self.local, self.variant(change)))

    def test_missing_or_non_dict_metadata_is_handled(self):
        no_metadata = self.variant(lambda nb: nb.pop("metadata"))
        self.assertEqual(extract_notebook_fingerprint(no_metadata)["metadata"], {})
        self.assertTrue(notebooks_match(no_metadata, self.variant(lambda nb: nb.update(metadata={"nd_review_id": "x"}))))
        odd = self.variant(lambda nb: nb.update(metadata=["not", "a", "dict"]))
        self.assertEqual(extract_notebook_fingerprint(odd)["metadata"], ["not", "a", "dict"])
        self.assertFalse(notebooks_match(self.local, odd))

    def test_promoted_notebook_keeps_the_local_review_id(self):
        cached = copy.deepcopy(self.notebook)
        cached["cells"][1]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "cached\n"}]
        cases = {
            "cache predates the ID": ({"nd_review_id": "local-id"}, {}, {"nd_review_id": "local-id"}),
            "cache has another ID": ({"nd_review_id": "local-id"}, {"nd_review_id": "old-id"}, {"nd_review_id": "local-id"}),
            "local ID was removed": ({}, {"nd_review_id": "old-id"}, {}),
        }
        for name, (tracking, cached_meta, expected) in cases.items():
            with self.subTest(case=name):
                notebook = copy.deepcopy(cached)
                notebook["metadata"].update(cached_meta)
                path = self.write("promoted.ipynb", notebook)
                restore_tracking_metadata(path, tracking)
                promoted = json.loads(Path(path).read_text(encoding="utf-8"))
                self.assertEqual(promoted["metadata"], {**self.notebook["metadata"], **expected})
                self.assertEqual(promoted["cells"], cached["cells"])
        # Nothing to change leaves the cached bytes untouched.
        cached["metadata"]["nd_review_id"] = "same-id"
        path = self.write("promoted.ipynb", cached)
        before = Path(path).read_bytes()
        restore_tracking_metadata(path, {"nd_review_id": "same-id"})
        self.assertEqual(Path(path).read_bytes(), before)

    def test_promote_file_handles_read_only_cache_and_preserves_local_mode(self):
        local_nb = copy.deepcopy(self.notebook)
        local_nb["metadata"]["nd_review_id"] = "local-id"
        local_path = self.write("target.ipynb", local_nb)
        os.chmod(local_path, 0o644)

        cached = copy.deepcopy(self.notebook)
        cached["cells"][1]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "cached\n"}]
        cached_path = self.write("cached.ipynb", cached)
        os.chmod(cached_path, 0o444)
        self.addCleanup(lambda: os.path.exists(cached_path) and os.chmod(cached_path, 0o644))

        promote_file(cached_path, local_path)
        promoted = json.loads(Path(local_path).read_text(encoding="utf-8"))
        self.assertEqual(promoted["metadata"]["nd_review_id"], "local-id")
        self.assertEqual(promoted["cells"], cached["cells"])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(Path(local_path).stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
