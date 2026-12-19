#!/usr/bin/env python3
"""Upload executed notebook artifacts and trusted Git source snapshots to HuggingFace.

Runs in a clean GitHub-hosted job isolated from notebook execution containers so
executed notebook code can never access HF_TOKEN or tamper with source snapshots.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import sys
import time
from pathlib import Path


def resolve_canonical_notebook(artifact_name: str, books_dir: Path) -> Path:
    """Resolve an executed notebook basename to a unique regular file under books_dir."""
    if Path(artifact_name).name != artifact_name or not artifact_name.endswith(".ipynb"):
        raise ValueError(f"Invalid notebook artifact filename: {artifact_name!r}")
    books_root = books_dir.resolve()
    matches: list[Path] = []
    for candidate in sorted(books_dir.rglob(artifact_name)):
        rel = candidate.relative_to(books_dir)
        if any(part.startswith(("_", ".")) for part in rel.parts):
            continue
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if books_root in candidate.resolve().parents:
            matches.append(candidate)
    if not matches:
        raise ValueError(f"No matching source notebook under books/ for artifact: {artifact_name}")
    if len(matches) > 1:
        rels = ", ".join(m.relative_to(books_dir).as_posix() for m in matches)
        raise ValueError(f"Ambiguous notebook artifact {artifact_name}: matches {rels}")
    return matches[0]


def sha256_prefix(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def upload_artifacts(
    *,
    artifacts_dir: Path,
    books_dir: Path,
    hf_repo: str,
    hf_branch: str,
    dry_run: bool = False,
) -> list[str]:
    """Upload executed artifacts (outputs/...) and clean Git sources (books/...) to HF."""
    executed_files = sorted(
        p for p in artifacts_dir.rglob("*.ipynb")
        if p.is_file() and not p.is_symlink()
    )
    if not executed_files:
        print("No executed notebook artifacts found to upload.")
        return []

    pairs: list[tuple[Path, Path, str]] = []
    seen_rel: set[str] = set()
    for exec_path in executed_files:
        source_path = resolve_canonical_notebook(exec_path.name, books_dir)
        rel = source_path.relative_to(books_dir).as_posix()
        if rel in seen_rel:
            raise ValueError(f"Duplicate executed artifact for {rel}")
        seen_rel.add(rel)
        pairs.append((exec_path, source_path, rel))

    if dry_run:
        for exec_path, source_path, rel in pairs:
            print(f"[DRY RUN] Would upload outputs/{rel} ({exec_path}) and books/{rel} ({source_path})")
        return [rel for _, _, rel in pairs]

    from huggingface_hub import HfApi, file_exists, hf_hub_download, upload_file

    api = HfApi()
    if hf_branch != "main":
        refs = api.list_repo_refs(hf_repo, repo_type="dataset")
        if hf_branch not in {b.name for b in refs.branches}:
            print(f"Creating HF branch {hf_branch!r} from main...")
            api.create_branch(hf_repo, repo_type="dataset", branch=hf_branch)

    def file_exists_with_retry(hf_path: str, retries: int = 3) -> bool:
        for attempt in range(retries):
            try:
                return file_exists(hf_repo, hf_path, repo_type="dataset", revision=hf_branch)
            except Exception as exc:
                if attempt < retries - 1:
                    wait = 2 ** attempt + random.uniform(0, 1)
                    print(f"  [hf] file_exists retry {attempt + 1}/{retries} in {wait:.1f}s: {exc}")
                    time.sleep(wait)
                else:
                    raise
        return False

    def upload_if_changed(local_path: Path, hf_path: str, label: str) -> None:
        local_hash = sha256_prefix(local_path)
        if file_exists_with_retry(hf_path):
            try:
                remote_file = hf_hub_download(hf_repo, hf_path, repo_type="dataset", revision=hf_branch)
                remote_hash = sha256_prefix(Path(remote_file))
                if local_hash == remote_hash:
                    print(f"  [{label}] Unchanged ({local_hash}), skipping {hf_path}")
                    return
                print(f"  [{label}] Changed ({local_hash} != {remote_hash}) for {hf_path}")
            except Exception as exc:
                print(f"  [{label}] Could not compare {hf_path}: {exc}")

        print(f"  [{label}] Uploading {local_path} -> {hf_path} (branch: {hf_branch})")
        for attempt in range(5):
            try:
                upload_file(
                    path_or_fileobj=str(local_path),
                    path_in_repo=hf_path,
                    repo_id=hf_repo,
                    repo_type="dataset",
                    revision=hf_branch,
                    commit_message=f"Update {label}: {hf_path}",
                )
                return
            except Exception as exc:
                if "412" in str(exc) and attempt < 4:
                    wait = random.uniform(2, 8) * (attempt + 1)
                    print(f"  [{label}] Conflict (attempt {attempt + 1}/5), retrying in {wait:.1f}s...")
                    time.sleep(wait)
                else:
                    raise

    uploaded: list[str] = []
    for exec_path, source_path, rel in pairs:
        print(f"\n--- Uploading HF cache for {rel} ---")
        upload_if_changed(exec_path, f"outputs/{rel}", "outputs")
        upload_if_changed(source_path, f"books/{rel}", "source")
        uploaded.append(rel)

    print(f"\nUploaded cache for {len(uploaded)} notebook(s).")
    return uploaded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts-dir", type=Path, required=True)
    parser.add_argument("--books-dir", type=Path, default=Path("books"))
    parser.add_argument("--hf-repo", default=os.environ.get("HF_REPO", "neurodeskorg/neurodeskedu"))
    parser.add_argument("--hf-branch", default=os.environ.get("HF_BRANCH", "main"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.artifacts_dir.is_dir():
        print(f"No artifacts directory at {args.artifacts_dir}; nothing to upload.")
        return 0

    try:
        upload_artifacts(
            artifacts_dir=args.artifacts_dir,
            books_dir=args.books_dir,
            hf_repo=args.hf_repo,
            hf_branch=args.hf_branch,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"::error::HF cache upload failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
