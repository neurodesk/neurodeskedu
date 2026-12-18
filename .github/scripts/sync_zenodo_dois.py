#!/usr/bin/env python3
"""Reconcile NeurodeskEDU notebooks and tutorials against Zenodo DOIs.

Compares every tracked notebook under ``books/`` (excluding
``.github/skip-notebooks.txt``) and every tutorial markdown page under
``books/tutorials/`` against ``doi-mapping.json`` (stored on the ``ci-data``
branch).

For notebooks, executed outputs live on HuggingFace (``outputs/<rel>``) along
with their pre-execution source snapshot (``books/<rel>``). Because
``publish_to_hf.py`` can rewrite cell sources (replacing local data paths with
HuggingFace URLs) before Zenodo publication, a notebook is considered up to
date when either:

1. ``doi-mapping.json`` already matches the git source checksum, or
2. the HuggingFace source snapshot matches git (confirming the cached execution
   came from the current ``main`` source) AND ``doi-mapping.json`` matches the
   checksum of the HuggingFace executed notebook.

Only when the HuggingFace executed notebook matches the current git source but
differs from (or is missing in) ``doi-mapping.json`` is it uploaded to Zenodo
via ``publish-zenodo.py``. Partial progress is saved after every successful
upload so transient Zenodo errors never lose minted DOIs.

Exit codes:
    0 - All eligible items are in sync (or dry-run succeeded with no errors)
    1 - One or more Zenodo uploads or remote verifications failed
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path


def _load_publisher():
    """Load sibling ``publish-zenodo.py`` (hyphenated filename)."""
    script_path = Path(__file__).with_name("publish-zenodo.py")
    spec = importlib.util.spec_from_file_location("publish_zenodo", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


publisher = _load_publisher()

EXCLUDED_DIRS = {"_build", ".ipynb_checkpoints", ".git"}


def _retry(fn, description: str = "operation", max_attempts: int = 3, backoff: int = 5):
    """Retry a callable with exponential backoff on transient HTTP/network failures."""
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            transient = status in (403, 429, 500, 502, 503, 504) or any(
                token in type(exc).__name__ for token in ("ConnectionError", "Timeout")
            )
            if transient and attempt < max_attempts:
                wait = backoff * (2 ** (attempt - 1))
                print(
                    f"  Retry {attempt}/{max_attempts} for {description} "
                    f"({str(exc)[:120]}), waiting {wait}s..."
                )
                time.sleep(wait)
            else:
                raise


def load_skip_notebooks(repo_dir: Path) -> set[str]:
    """Read notebook paths (relative to ``books/``) from ``.github/skip-notebooks.txt``."""
    skip_file = repo_dir / ".github" / "skip-notebooks.txt"
    skipped: set[str] = set()
    if not skip_file.is_file():
        return skipped
    for raw_line in skip_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line:
            skipped.add(line.removeprefix("books/").lstrip("/"))
    return skipped


def discover_notebooks(repo_dir: Path, skip_set: set[str], selector: str = "") -> list[str]:
    """Return canonical ``books/...`` keys for all eligible notebooks."""
    books_dir = repo_dir / "books"
    if not books_dir.is_dir():
        return []
    normalized_selector = selector.strip().removeprefix("books/").lstrip("/")
    results: list[str] = []
    for path in sorted(books_dir.rglob("*.ipynb")):
        if any(part in EXCLUDED_DIRS for part in path.parts):
            continue
        rel = path.relative_to(books_dir).as_posix()
        if rel in skip_set:
            continue
        if normalized_selector and rel != normalized_selector:
            continue
        results.append(f"books/{rel}")
    return results


def discover_tutorials(repo_dir: Path, selector: str = "") -> list[str]:
    """Return canonical ``books/tutorials/...`` keys for all tutorial markdown files."""
    tutorials_dir = repo_dir / "books" / "tutorials"
    if not tutorials_dir.is_dir():
        return []
    normalized_selector = selector.strip().removeprefix("books/").lstrip("/")
    results: list[str] = []
    for path in sorted(tutorials_dir.rglob("*.md")):
        if any(part in EXCLUDED_DIRS for part in path.parts):
            continue
        if path.name == "intro.md":
            continue
        rel = path.relative_to(repo_dir / "books").as_posix()
        if normalized_selector and rel != normalized_selector:
            continue
        results.append(f"books/{rel}")
    return results


class HFNotebookStore:
    """Lazy HuggingFace dataset accessor for source snapshots and executed notebooks."""

    def __init__(self, repo_id: str, branch: str = "main"):
        self.repo_id = repo_id
        self.branch = branch
        self._files: set[str] | None = None

    def _ensure_index(self) -> set[str]:
        if self._files is None:
            from huggingface_hub import list_repo_files

            files = _retry(
                lambda: list_repo_files(
                    self.repo_id, repo_type="dataset", revision=self.branch
                ),
                description=f"list HF files on {self.repo_id}@{self.branch}",
            )
            self._files = set(files)
        return self._files

    def fetch(self, repo_path: str) -> Path | None:
        """Download ``repo_path`` from HuggingFace if present, else return ``None``."""
        if repo_path not in self._ensure_index():
            return None
        from huggingface_hub import hf_hub_download

        local = _retry(
            lambda: hf_hub_download(
                self.repo_id,
                repo_path,
                repo_type="dataset",
                revision=self.branch,
            ),
            description=f"download {repo_path} from HF",
        )
        return Path(local)


def check_remote_record(api_url: str, record_id: str, zenodo_token: str | None) -> bool:
    """Return True if ``record_id`` exists on Zenodo, False if 404/410.

    Raises on transient/unexpected HTTP or network errors so callers never drop
    a valid ``record_id`` due to a temporary outage.
    """
    try:
        publisher.api_request(
            f"{api_url.rstrip('/')}/api/records/{record_id}",
            method="GET",
            token=zenodo_token or None,
        )
        return True
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return False
        raise


@dataclass
class ReconcileReport:
    published: list[str] = field(default_factory=list)
    would_publish: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    stale_hf: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.published or self.pruned)

    def to_dict(self) -> dict:
        return {
            "changed": self.changed,
            "published": self.published,
            "would_publish": self.would_publish,
            "skipped_count": len(self.skipped),
            "stale_hf": self.stale_hf,
            "deferred": self.deferred,
            "pruned": self.pruned,
            "failed": self.failed,
        }


def _load_mapping(mapping_path: Path) -> dict:
    if mapping_path.is_file():
        return json.loads(mapping_path.read_text(encoding="utf-8"))
    return {}


def _save_mapping(mapping_path: Path, mapping: dict) -> None:
    mapping_path.write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")


def _stage_with_filename(src_path: Path, filename: str, stage_dir: Path) -> Path:
    """Copy ``src_path`` to ``stage_dir / filename`` so basename matches canonical name."""
    dest = stage_dir / filename
    shutil.copy2(src_path, dest)
    return dest


def reconcile(
    *,
    repo_dir: Path,
    doi_mapping_path: Path,
    hf_store: HFNotebookStore,
    zenodo_token: str | None = None,
    api_url: str = "https://zenodo.org",
    site_base_url: str = "https://neurodesk.org/edu",
    dry_run: bool = False,
    verify_remote: bool = False,
    prune_stale: bool = True,
    max_uploads: int = 0,
    selector: str = "",
) -> ReconcileReport:
    """Reconcile all eligible notebooks and tutorials against Zenodo."""
    report = ReconcileReport()
    mapping = _load_mapping(doi_mapping_path)
    skip_set = load_skip_notebooks(repo_dir)

    notebooks = discover_notebooks(repo_dir, skip_set, selector=selector)
    tutorials = discover_tutorials(repo_dir, selector=selector)
    print(f"Found {len(notebooks)} notebook(s) and {len(tutorials)} tutorial(s) to check.")

    uploads_done = 0

    def _remote_record_is_missing(canonical_key: str, existing: dict | None) -> bool | None:
        """Return True if remote record is 404/410, False if present/unchecked, None on error."""
        if not verify_remote or not existing or not existing.get("record_id"):
            return False
        record_id = str(existing["record_id"])
        try:
            exists = check_remote_record(api_url, record_id, zenodo_token)
        except Exception as exc:
            print(f"  ::warning::Could not verify Zenodo record {record_id} for {canonical_key}: {exc}")
            report.failed.append(canonical_key)
            return None
        if not exists:
            print(f"  Remote Zenodo record {record_id} for {canonical_key} is missing (404/410).")
            return True
        return False

    def _attempt_publish(upload_path: Path, canonical_key: str, remote_missing: bool) -> None:
        nonlocal uploads_done, mapping
        if dry_run:
            print(f"  [DRY RUN] Would publish {canonical_key} from {upload_path.name}")
            report.would_publish.append(canonical_key)
            return
        if max_uploads > 0 and uploads_done >= max_uploads:
            print(f"  Deferring {canonical_key} (reached --max-uploads={max_uploads})")
            report.deferred.append(canonical_key)
            return
        if not zenodo_token:
            raise ValueError("--zenodo-token is required when not running with --dry-run")

        if remote_missing and canonical_key in mapping:
            # Drop the stale record_id before calling publish_content so it creates
            # a fresh deposition instead of hitting 404 on /records/<id>/versions.
            mapping = _load_mapping(doi_mapping_path)
            mapping.pop(canonical_key, None)
            _save_mapping(doi_mapping_path, mapping)

        try:
            result = publisher.publish_content(
                content_path=str(upload_path),
                content_key=canonical_key,
                doi_mapping_path=str(doi_mapping_path),
                output_mapping_path=str(doi_mapping_path),
                zenodo_token=zenodo_token,
                api_url=api_url,
                site_base_url=site_base_url,
            )
            mapping = _load_mapping(doi_mapping_path)
            if result is None:
                report.skipped.append(canonical_key)
            else:
                uploads_done += 1
                report.published.append(canonical_key)
        except Exception as exc:
            print(f"  ::warning::Failed to publish DOI for {canonical_key}: {exc}")
            report.failed.append(canonical_key)

    with tempfile.TemporaryDirectory(prefix="zenodo-sync-") as tmp:
        stage_dir = Path(tmp)

        for canonical_key in notebooks:
            local_path = repo_dir / canonical_key
            rel = canonical_key.removeprefix("books/")
            git_checksum = publisher.compute_content_checksum(str(local_path))
            existing = mapping.get(canonical_key)

            remote_missing = _remote_record_is_missing(canonical_key, existing)
            if remote_missing is None:
                continue

            if existing and existing.get("checksum") == git_checksum and not remote_missing:
                report.skipped.append(canonical_key)
                continue

            # Candidate needs inspection against HuggingFace executed cache.
            hf_outputs_path = f"outputs/{rel}"
            try:
                hf_outputs = hf_store.fetch(hf_outputs_path)
            except Exception as exc:
                print(f"  ::warning::Failed to fetch {hf_outputs_path} from HF for {canonical_key}: {exc}")
                report.failed.append(canonical_key)
                continue

            if hf_outputs is None:
                print(f"  Skipping {canonical_key}: no executed notebook on HF ({hf_outputs_path})")
                report.stale_hf.append(canonical_key)
                continue

            try:
                hf_source = hf_store.fetch(canonical_key)
            except Exception as exc:
                print(f"  ::warning::Failed to fetch {canonical_key} snapshot from HF: {exc}")
                report.failed.append(canonical_key)
                continue

            staged_outputs = _stage_with_filename(hf_outputs, local_path.name, stage_dir)
            executed_checksum = publisher.compute_content_checksum(str(staged_outputs))
            if hf_source is not None:
                staged_source = _stage_with_filename(hf_source, f"src_{local_path.name}", stage_dir)
                hf_source_checksum = publisher.compute_content_checksum(str(staged_source))
                if hf_source_checksum != git_checksum:
                    print(
                        f"  Skipping {canonical_key}: HF source snapshot ({hf_source_checksum[:8]}) "
                        f"does not match git main ({git_checksum[:8]})"
                    )
                    report.stale_hf.append(canonical_key)
                    continue
            elif executed_checksum != git_checksum:
                print(
                    f"  Skipping {canonical_key}: no HF source snapshot and HF executed checksum "
                    f"({executed_checksum[:8]}) does not match git main ({git_checksum[:8]})"
                )
                report.stale_hf.append(canonical_key)
                continue

            if existing and existing.get("checksum") == executed_checksum and not remote_missing:
                report.skipped.append(canonical_key)
                continue

            print(f"\n--- Notebook needs Zenodo sync: {canonical_key} ---")
            _attempt_publish(staged_outputs, canonical_key, remote_missing)

        for canonical_key in tutorials:
            local_path = repo_dir / canonical_key
            tutorial_checksum = publisher.compute_content_checksum(str(local_path))
            existing = mapping.get(canonical_key)

            remote_missing = _remote_record_is_missing(canonical_key, existing)
            if remote_missing is None:
                continue

            if existing and existing.get("checksum") == tutorial_checksum and not remote_missing:
                report.skipped.append(canonical_key)
                continue

            print(f"\n--- Tutorial needs Zenodo sync: {canonical_key} ---")
            _attempt_publish(local_path, canonical_key, remote_missing)

    if prune_stale and not selector:
        mapping = _load_mapping(doi_mapping_path)
        stale_keys = sorted(
            key for key in mapping if not (repo_dir / key).is_file()
        )
        if stale_keys:
            for key in stale_keys:
                doi_url = mapping[key].get("doi_url", "")
                if dry_run:
                    print(f"  [DRY RUN] Would prune stale DOI entry: {key} ({doi_url})")
                else:
                    print(f"Removing stale DOI entry: {key} ({doi_url})")
                    mapping.pop(key, None)
                    report.pruned.append(key)
            if not dry_run and report.pruned:
                _save_mapping(doi_mapping_path, mapping)

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan notebooks and tutorials against doi-mapping.json and upload missing/outdated ones to Zenodo."
    )
    parser.add_argument("--repo-dir", default=".", help="Repository root directory")
    parser.add_argument("--doi-mapping", required=True, help="Path to doi-mapping.json (updated in place)")
    parser.add_argument(
        "--hf-repo",
        default=os.environ.get("HF_REPO", "neurodeskorg/neurodeskedu"),
        help="HuggingFace dataset repo holding executed notebooks",
    )
    parser.add_argument(
        "--hf-branch",
        default=os.environ.get("HF_BRANCH", "main"),
        help="HuggingFace branch to read executed notebooks from",
    )
    parser.add_argument("--zenodo-token", default=os.environ.get("ZENODO_TOKEN", ""), help="Zenodo API token")
    parser.add_argument("--api-url", default="https://zenodo.org", help="Zenodo API base URL")
    parser.add_argument(
        "--site-base-url",
        default="https://neurodesk.org/edu",
        help="Public base URL for published notebook/tutorial pages",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report what would be published without uploading")
    parser.add_argument(
        "--verify-remote",
        action="store_true",
        help="Verify existing record_ids resolve on Zenodo and re-publish any returning 404/410",
    )
    parser.add_argument(
        "--no-prune-stale",
        action="store_true",
        help="Keep doi-mapping.json entries whose source files were deleted",
    )
    parser.add_argument(
        "--max-uploads",
        type=int,
        default=0,
        help="Maximum number of Zenodo uploads in one run (0 = unlimited)",
    )
    parser.add_argument(
        "--notebook-selector",
        default="",
        help="Optional single path relative to books/ to reconcile",
    )
    parser.add_argument("--summary-json", default="", help="Optional path to write JSON reconciliation summary")
    args = parser.parse_args(argv)

    hf_store = HFNotebookStore(args.hf_repo, branch=args.hf_branch)
    report = reconcile(
        repo_dir=Path(args.repo_dir),
        doi_mapping_path=Path(args.doi_mapping),
        hf_store=hf_store,
        zenodo_token=args.zenodo_token or None,
        api_url=args.api_url,
        site_base_url=args.site_base_url,
        dry_run=args.dry_run,
        verify_remote=args.verify_remote,
        prune_stale=not args.no_prune_stale,
        max_uploads=args.max_uploads,
        selector=args.notebook_selector,
    )

    print("\n========== ZENODO RECONCILIATION SUMMARY ==========")
    print(f"Published:      {len(report.published)}")
    if args.dry_run:
        print(f"Would publish:  {len(report.would_publish)}")
    print(f"Up to date:     {len(report.skipped)}")
    print(f"Waiting on HF:  {len(report.stale_hf)}")
    if report.deferred:
        print(f"Deferred:       {len(report.deferred)}")
    print(f"Pruned stale:   {len(report.pruned)}")
    print(f"Failed:         {len(report.failed)}")
    print("===================================================")

    if args.summary_json:
        Path(args.summary_json).write_text(
            json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8"
        )

    if report.failed:
        print(f"\n::error::Zenodo reconciliation failed for {len(report.failed)} item(s):")
        for item in report.failed:
            print(f" - {item}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
