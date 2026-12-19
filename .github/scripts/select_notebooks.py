#!/usr/bin/env python3
"""Select and validate notebooks for the CI matrix without shell interpolation or third-party actions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SAFE_NOTEBOOK_PATH = re.compile(r"^[A-Za-z0-9._/-]+\.ipynb$")
ZERO_SHA = "0" * 40


def validate_notebook_path(rel_path: str, books_dir: Path) -> str:
    """Validate that a relative notebook path is safe and exists under books_dir."""
    normalized = rel_path.strip().replace("\\", "/")
    if not normalized or not SAFE_NOTEBOOK_PATH.fullmatch(normalized):
        raise ValueError(f"Unsafe or unsupported notebook path: {rel_path!r}")
    parts = normalized.split("/")
    if normalized.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Path traversal or empty segment in notebook path: {rel_path!r}")
    books_root = books_dir.resolve()
    candidate = books_dir / normalized
    if candidate.is_symlink():
        raise ValueError(f"Symlink notebook path rejected: {rel_path!r}")
    resolved = candidate.resolve()
    if books_root not in resolved.parents or not resolved.is_file():
        raise ValueError(f"Notebook does not exist as a regular file under books/: {rel_path!r}")
    return normalized


def load_skip_list(skip_file: Path) -> set[str]:
    if not skip_file.is_file():
        return set()
    skipped: set[str] = set()
    for line in skip_file.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            skipped.add(entry.removeprefix("books/"))
    return skipped


def discover_all_notebooks(books_dir: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(books_dir.rglob("*.ipynb")):
        rel = path.relative_to(books_dir)
        if any(part.startswith(("_", ".")) for part in rel.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        found.append(validate_notebook_path(rel.as_posix(), books_dir))
    return found


def resolve_selector(selector: str, books_dir: Path) -> list[str]:
    term = selector.strip().replace("\\", "/")
    term = term.removeprefix("neurodeskedu/").removeprefix("books/").lstrip("/")
    if not term:
        raise ValueError("Notebook selector is empty")
    all_notebooks = discover_all_notebooks(books_dir)
    if term in all_notebooks:
        return [term]
    search_name = Path(term).name
    matches = [nb for nb in all_notebooks if search_name in Path(nb).name]
    if not matches:
        raise ValueError(f"No notebook found matching: {term}")
    if len(matches) > 1:
        raise ValueError(
            f"Multiple notebooks found matching '{term}': {', '.join(matches)}. "
            "Please provide a more specific path."
        )
    return matches


def _git_commit_exists(repo_dir: Path, rev: str) -> bool:
    if not rev or rev == ZERO_SHA:
        return False
    res = subprocess.run(
        ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
        cwd=repo_dir,
        capture_output=True,
    )
    return res.returncode == 0


def changed_notebooks_from_git(
    repo_dir: Path,
    books_dir: Path,
    before_sha: str = "",
    after_sha: str = "HEAD",
) -> list[str]:
    """Return validated books/-relative .ipynb paths added/copied/modified/renamed in git."""
    head = after_sha.strip() or "HEAD"
    base = before_sha.strip()

    if base and _git_commit_exists(repo_dir, base):
        cmd = ["git", "diff", "--diff-filter=ACMR", "-z", "--name-only", base, head, "--", "books"]
    elif _git_commit_exists(repo_dir, f"{head}~1"):
        cmd = ["git", "diff", "--diff-filter=ACMR", "-z", "--name-only", f"{head}~1", head, "--", "books"]
    else:
        cmd = ["git", "diff-tree", "--no-commit-id", "--root", "--diff-filter=ACMR", "-r", "-z", "--name-only", head, "--", "books"]

    proc = subprocess.run(cmd, cwd=repo_dir, check=True, capture_output=True)
    raw_paths = [
        item.decode("utf-8", errors="strict")
        for item in proc.stdout.split(b"\x00")
        if item
    ]

    results: list[str] = []
    for raw in raw_paths:
        if not raw.startswith("books/") or not raw.endswith(".ipynb"):
            continue
        rel = raw.removeprefix("books/")
        results.append(validate_notebook_path(rel, books_dir))
    return results


def select_notebooks(
    *,
    books_dir: Path,
    skip_file: Path,
    drift_check: bool = False,
    force_execution: bool = False,
    notebook_selector: str = "",
    changed_files: str = "",
    git_repo_dir: Path | None = None,
    git_before: str = "",
    git_after: str = "HEAD",
) -> list[str]:
    if drift_check or force_execution:
        candidates = discover_all_notebooks(books_dir)
    elif notebook_selector.strip():
        candidates = resolve_selector(notebook_selector, books_dir)
    elif changed_files.strip():
        candidates = []
        for token in changed_files.split():
            cleaned = token.strip().removeprefix("books/")
            if not cleaned:
                continue
            candidates.append(validate_notebook_path(cleaned, books_dir))
    elif git_repo_dir is not None:
        candidates = changed_notebooks_from_git(git_repo_dir, books_dir, git_before, git_after)
    else:
        candidates = []

    skip_set = load_skip_list(skip_file)
    seen: set[str] = set()
    selected: list[str] = []
    for nb in candidates:
        if nb in skip_set or nb in seen:
            continue
        seen.add(nb)
        selected.append(nb)
    return selected


def main() -> int:
    repo_dir = Path(os.environ.get("REPO_DIR", "."))
    books_dir = Path(os.environ.get("BOOKS_DIR", str(repo_dir / "books")))
    skip_file = Path(os.environ.get("SKIP_FILE", str(repo_dir / ".github/skip-notebooks.txt")))
    drift_check = os.environ.get("DRIFT_CHECK", "").lower() == "true"
    force_execution = os.environ.get("FORCE_EXECUTION", "").lower() == "true"
    notebook_selector = os.environ.get("NOTEBOOK_SELECTOR", "")
    changed_files = os.environ.get("ALL_CHANGED_FILES", "")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    git_before = os.environ.get("GIT_BEFORE_SHA", "")
    git_after = os.environ.get("GIT_AFTER_SHA", "HEAD")

    # On manual workflow_dispatch without force/selector, run no notebooks (preserves prior behavior).
    use_git = repo_dir if (event_name != "workflow_dispatch" and not changed_files.strip()) else None

    try:
        selected = select_notebooks(
            books_dir=books_dir,
            skip_file=skip_file,
            drift_check=drift_check,
            force_execution=force_execution,
            notebook_selector=notebook_selector,
            changed_files=changed_files,
            git_repo_dir=use_git,
            git_before=git_before,
            git_after=git_after,
        )
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1

    encoded = json.dumps(selected)
    print(f"notebook_list={encoded}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(f"notebook_list={encoded}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
