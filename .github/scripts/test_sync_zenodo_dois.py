"""Offline unit tests for .github/scripts/sync_zenodo_dois.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sync_zenodo_dois as sync_mod  # noqa: E402


def _make_notebook(cell_source: str, outputs: list | None = None) -> str:
    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": ["# Demo\n", "\n", "**Author**: Jane Doe\n"],
            },
            {
                "cell_type": "code",
                "execution_count": 1 if outputs else None,
                "metadata": {},
                "outputs": outputs or [],
                "source": [cell_source],
            },
        ],
    }
    return json.dumps(nb, indent=1) + "\n"


class FakeHFStore:
    """In-memory HuggingFace store mapping repo paths to local files."""

    def __init__(self, files: dict[str, Path]):
        self.files = dict(files)
        self.requested: list[str] = []

    def fetch(self, repo_path: str) -> Path | None:
        self.requested.append(repo_path)
        return self.files.get(repo_path)


class SyncZenodoDoisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.hf_dir = self.root / "hf"
        self.hf_dir.mkdir(parents=True)
        (self.repo / ".github").mkdir(parents=True)
        (self.repo / "books" / "examples" / "structural_imaging").mkdir(parents=True)
        (self.repo / "books" / "tutorials" / "spectroscopy").mkdir(parents=True)

        (self.repo / ".github" / "skip-notebooks.txt").write_text(
            "# comment\nexamples/template.ipynb\n", encoding="utf-8"
        )
        (self.repo / "books" / "examples" / "template.ipynb").write_text(
            _make_notebook("print('template')"), encoding="utf-8"
        )
        (self.repo / "books" / "tutorials" / "intro.md").write_text(
            "# Intro\n", encoding="utf-8"
        )

        self.mapping_path = self.root / "doi-mapping.json"
        self.mapping_path.write_text("{}\n", encoding="utf-8")

    def _write_repo_file(self, rel: str, content: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _write_hf_file(self, name: str, content: str) -> Path:
        # Deliberately use a non-canonical filename on disk to verify staging restores basename.
        path = self.hf_dir / name
        path.write_text(content, encoding="utf-8")
        return path

    def _fake_publish(self, content_path, content_key, doi_mapping_path,
                      output_mapping_path, zenodo_token, api_url, site_base_url):
        mapping = json.loads(Path(doi_mapping_path).read_text(encoding="utf-8"))
        checksum = sync_mod.publisher.compute_content_checksum(content_path)
        if mapping.get(content_key, {}).get("checksum") == checksum:
            return None
        entry = {
            "doi_url": f"https://doi.org/10.5281/zenodo.{len(mapping) + 1000}",
            "website_url": f"{site_base_url}/page.html",
            "concept_recid": str(len(mapping) + 1000),
            "record_id": str(len(mapping) + 2000),
            "content_type": sync_mod.publisher.detect_content_type(content_path),
            "checksum": checksum,
            "authors": ["Jane Doe"],
            "updated_at": "2026-12-18T00:00:00Z",
        }
        mapping[content_key] = entry
        Path(output_mapping_path).write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")
        return entry

    def test_fast_path_skips_hf_when_git_checksum_matches_mapping(self):
        nb_key = "books/examples/structural_imaging/histo2mri.ipynb"
        nb_path = self._write_repo_file(nb_key, _make_notebook("print('v2')"))
        checksum = sync_mod.publisher.compute_content_checksum(str(nb_path))
        self.mapping_path.write_text(
            json.dumps({nb_key: {"record_id": "100", "checksum": checksum}}),
            encoding="utf-8",
        )
        hf_store = FakeHFStore({})

        with patch.object(sync_mod.publisher, "publish_content") as mock_pub:
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.skipped, [nb_key])
        self.assertEqual(report.published, [])
        self.assertEqual(hf_store.requested, [])
        mock_pub.assert_not_called()

    def _notebook_checksum(self, content: str) -> str:
        probe = self.root / "_probe.ipynb"
        probe.write_text(content, encoding="utf-8")
        return sync_mod.publisher.compute_content_checksum(str(probe))

    def test_hf_transformed_notebook_matching_doi_is_not_republished(self):
        nb_key = "books/examples/structural_imaging/bet.ipynb"
        src_text = _make_notebook("path = 'local.nii.gz'")
        exec_text = _make_notebook("path = 'https://huggingface.co/datasets/.../local.nii.gz'", outputs=[{"output_type": "stream"}])
        self._write_repo_file(nb_key, src_text)
        hf_src = self._write_hf_file("blob_src", src_text)
        hf_out = self._write_hf_file("blob_out", exec_text)
        exec_checksum = self._notebook_checksum(exec_text)
        self.mapping_path.write_text(
            json.dumps({nb_key: {"record_id": "200", "checksum": exec_checksum}}),
            encoding="utf-8",
        )
        hf_store = FakeHFStore({
            nb_key: hf_src,
            "outputs/examples/structural_imaging/bet.ipynb": hf_out,
        })

        with patch.object(sync_mod.publisher, "publish_content") as mock_pub:
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.skipped, [nb_key])
        self.assertEqual(report.published, [])
        self.assertEqual(report.stale_hf, [])
        mock_pub.assert_not_called()

    def test_drifted_notebook_publishes_staged_hf_executed_copy_with_canonical_basename(self):
        nb_key = "books/examples/structural_imaging/histo2mri.ipynb"
        src_text = _make_notebook("print('v0.2.0')")
        exec_text = _make_notebook("print('v0.2.0')", outputs=[{"output_type": "stream", "text": ["v0.2.0\n"]}])
        self._write_repo_file(nb_key, src_text)
        hf_src = self._write_hf_file("opaque_hf_source_hash", src_text)
        hf_out = self._write_hf_file("opaque_hf_output_hash", exec_text)
        self.mapping_path.write_text(
            json.dumps({nb_key: {"record_id": "24915443", "checksum": "old-v0.1.0-hash"}}),
            encoding="utf-8",
        )
        hf_store = FakeHFStore({
            nb_key: hf_src,
            "outputs/examples/structural_imaging/histo2mri.ipynb": hf_out,
        })
        seen_paths: list[Path] = []

        def record_and_publish(**kwargs):
            seen_paths.append(Path(kwargs["content_path"]))
            return self._fake_publish(**kwargs)

        with patch.object(sync_mod.publisher, "publish_content", side_effect=record_and_publish):
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.published, [nb_key])
        self.assertTrue(report.changed)
        self.assertEqual(len(seen_paths), 1)
        self.assertEqual(seen_paths[0].name, "histo2mri.ipynb")
        updated = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        self.assertEqual(
            updated[nb_key]["checksum"],
            self._notebook_checksum(exec_text),
        )

    def test_stale_hf_source_snapshot_is_not_published(self):
        nb_key = "books/examples/structural_imaging/histo2mri.ipynb"
        self._write_repo_file(nb_key, _make_notebook("print('new main')"))
        hf_src = self._write_hf_file("old_src", _make_notebook("print('old main')"))
        hf_out = self._write_hf_file("old_out", _make_notebook("print('old main')", outputs=[{"output_type": "stream"}]))
        hf_store = FakeHFStore({
            nb_key: hf_src,
            "outputs/examples/structural_imaging/histo2mri.ipynb": hf_out,
        })

        with patch.object(sync_mod.publisher, "publish_content") as mock_pub:
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.stale_hf, [nb_key])
        self.assertEqual(report.published, [])
        mock_pub.assert_not_called()

    def test_missing_hf_outputs_is_skipped_without_failure(self):
        nb_key = "books/examples/structural_imaging/brand_new.ipynb"
        self._write_repo_file(nb_key, _make_notebook("print('new')"))
        hf_store = FakeHFStore({})

        with patch.object(sync_mod.publisher, "publish_content") as mock_pub:
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.stale_hf, [nb_key])
        self.assertEqual(report.failed, [])
        mock_pub.assert_not_called()

    def test_partial_failure_preserves_succeeded_uploads_and_publishes_tutorials(self):
        nb_ok = "books/examples/structural_imaging/a_ok.ipynb"
        nb_fail = "books/examples/structural_imaging/b_fail.ipynb"
        tut_key = "books/tutorials/spectroscopy/lcmodel.md"
        ok_text = _make_notebook("print('ok')")
        fail_text = _make_notebook("print('fail')")
        self._write_repo_file(nb_ok, ok_text)
        self._write_repo_file(nb_fail, fail_text)
        self._write_repo_file(tut_key, "# LCModel\n\n**Author**: Jane Doe\n")

        hf_store = FakeHFStore({
            nb_ok: self._write_hf_file("ok_src", ok_text),
            "outputs/examples/structural_imaging/a_ok.ipynb": self._write_hf_file("ok_out", ok_text),
            nb_fail: self._write_hf_file("fail_src", fail_text),
            "outputs/examples/structural_imaging/b_fail.ipynb": self._write_hf_file("fail_out", fail_text),
        })

        def flaky_publish(**kwargs):
            if kwargs["content_key"] == nb_fail:
                raise urllib.error.HTTPError("https://zenodo.org", 500, "Server Error", {}, None)
            return self._fake_publish(**kwargs)

        with patch.object(sync_mod.publisher, "publish_content", side_effect=flaky_publish):
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
            )

        self.assertEqual(report.published, [nb_ok, tut_key])
        self.assertEqual(report.failed, [nb_fail])
        self.assertTrue(report.changed)
        saved = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        self.assertIn(nb_ok, saved)
        self.assertIn(tut_key, saved)
        self.assertNotIn(nb_fail, saved)

    def test_dry_run_and_max_uploads_and_stale_pruning(self):
        nb1 = "books/examples/structural_imaging/a.ipynb"
        nb2 = "books/examples/structural_imaging/b.ipynb"
        t1 = _make_notebook("print(1)")
        t2 = _make_notebook("print(2)")
        self._write_repo_file(nb1, t1)
        self._write_repo_file(nb2, t2)
        self.mapping_path.write_text(
            json.dumps({"books/deleted_page.ipynb": {"record_id": "9", "doi_url": "https://doi.org/10.5281/zenodo.9"}}),
            encoding="utf-8",
        )
        hf_store = FakeHFStore({
            nb1: self._write_hf_file("s1", t1),
            "outputs/examples/structural_imaging/a.ipynb": self._write_hf_file("o1", t1),
            nb2: self._write_hf_file("s2", t2),
            "outputs/examples/structural_imaging/b.ipynb": self._write_hf_file("o2", t2),
        })

        dry_report = sync_mod.reconcile(
            repo_dir=self.repo,
            doi_mapping_path=self.mapping_path,
            hf_store=hf_store,
            dry_run=True,
        )
        self.assertEqual(dry_report.would_publish, [nb1, nb2])
        self.assertFalse(dry_report.changed)
        self.assertIn("books/deleted_page.ipynb", json.loads(self.mapping_path.read_text()))

        with patch.object(sync_mod.publisher, "publish_content", side_effect=self._fake_publish):
            capped = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=hf_store,
                zenodo_token="tok",
                max_uploads=1,
            )
        self.assertEqual(capped.published, [nb1])
        self.assertEqual(capped.deferred, [nb2])
        self.assertEqual(capped.pruned, ["books/deleted_page.ipynb"])
        self.assertNotIn("books/deleted_page.ipynb", json.loads(self.mapping_path.read_text()))

    def test_verify_remote_republishes_on_404_and_preserves_mapping_on_500(self):
        tut_404 = "books/tutorials/spectroscopy/a_missing.md"
        tut_500 = "books/tutorials/spectroscopy/b_flaky.md"
        p404 = self._write_repo_file(tut_404, "# Missing\n\n**Author**: Jane Doe\n")
        p500 = self._write_repo_file(tut_500, "# Flaky\n\n**Author**: Jane Doe\n")
        cs404 = sync_mod.publisher.compute_content_checksum(str(p404))
        cs500 = sync_mod.publisher.compute_content_checksum(str(p500))
        self.mapping_path.write_text(
            json.dumps({
                tut_404: {"record_id": "4040", "checksum": cs404},
                tut_500: {"record_id": "5000", "checksum": cs500},
            }),
            encoding="utf-8",
        )

        def fake_remote_check(api_url, record_id, token):
            if record_id == "4040":
                return False
            raise urllib.error.HTTPError(api_url, 500, "Server Error", {}, None)

        with (
            patch.object(sync_mod, "check_remote_record", side_effect=fake_remote_check),
            patch.object(sync_mod.publisher, "publish_content", side_effect=self._fake_publish),
        ):
            report = sync_mod.reconcile(
                repo_dir=self.repo,
                doi_mapping_path=self.mapping_path,
                hf_store=FakeHFStore({}),
                zenodo_token="tok",
                verify_remote=True,
            )

        self.assertEqual(report.published, [tut_404])
        self.assertEqual(report.failed, [tut_500])
        saved = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        # 404 entry was replaced with a newly minted record_id; 500 entry stayed intact.
        self.assertNotEqual(saved[tut_404]["record_id"], "4040")
        self.assertEqual(saved[tut_500]["record_id"], "5000")


if __name__ == "__main__":
    unittest.main()
