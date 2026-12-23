#!/usr/bin/env python3
"""Scan books/ for missing nd_review_id metadata and inject confirmed UUIDs.

Used by detect-new-notebooks.yml:
  - `scan` walks tracked files under books/ deterministically, builds a full
    UUID ownership map across all regular tracked Markdown and notebook pages
    (cell-0 frontmatter + notebook metadata, separated from intake path
    restrictions so existing owners with unusual filenames or quoted YAML keys
    are never missed), reports malformed/symlinked/invalid-ID notebooks cleanly
    without treating them as missing IDs, and emits manifests to temp files.
  - `inject` asserts a clean git index and clean confirmed target files,
    validates every confirmed target, writes nd_review_id atomically
    (preserving file mode and safely initializing null/missing metadata),
    stages exact paths via `git --literal-pathspecs add --`, and verifies the
    staged path set matches the modified set.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

SKIP_BOOK_DIRS = {"_build", "_static", ".ipynb_checkpoints"}
SKIP_PATTERNS = (
    re.compile(r"/intro\.md$"),
    re.compile(r"/intro\.ipynb$"),
    re.compile(r"/contribute/"),
    re.compile(r"template\.ipynb$"),
)
REVIEW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
SAFE_SOURCE_PATH_RE = re.compile(r"^[A-Za-z0-9._+()@/-]+$")
YAML_NULL_LITERALS = {"null", "Null", "NULL", "~"}
FRONTMATTER_KEY_RE = re.compile(
    r"""^(?:nd_review_id(?::[ \t]+|:[ \t]*$)|(?:'nd_review_id'|"nd_review_id")[ \t]*:[ \t]*)(.*)$"""
)
YAML_BLOCK_SCALAR_RE = re.compile(r"^([|>])([+-]?\d?|\d?[+-]?)[ \t]*(?:#.*)?$")


def escape_gha_command(text: str) -> str:
    """Escape characters that can terminate or inject GitHub Actions workflow commands."""
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def should_skip_intake(rel_posix: str) -> bool:
    """Return True for notebooks excluded from automatic review intake."""
    prefixed = f"books/{rel_posix}"
    return any(pat.search(prefixed) for pat in SKIP_PATTERNS)


def is_safe_relative_book_path(rel_posix: str, *, suffix: str | None = None) -> bool:
    if not rel_posix or "\\" in rel_posix or not SAFE_SOURCE_PATH_RE.fullmatch(rel_posix):
        return False
    if rel_posix.startswith(("/", "-")):
        return False
    if suffix is not None and not rel_posix.endswith(suffix):
        return False
    parts = rel_posix.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return True


def _is_basic_relative_path(rel_posix: str) -> bool:
    """Minimum path traversal check used for ownership discovery across all tracked books/ pages."""
    if not rel_posix or "\\" in rel_posix or "\x00" in rel_posix or rel_posix.startswith("/"):
        return False
    parts = rel_posix.split("/")
    return not any(part in {"", ".", ".."} for part in parts)


def _has_symlink_component(books_dir: Path, rel_posix: str) -> bool:
    current = books_dir
    for part in PurePosixPath(rel_posix).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _is_regular_file_inside_books(books_dir: Path, rel_posix: str) -> bool:
    if not _is_basic_relative_path(rel_posix) or _has_symlink_component(books_dir, rel_posix):
        return False
    candidate = books_dir / rel_posix
    try:
        books_root = books_dir.resolve()
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return False
    return books_root in resolved.parents and resolved.is_file()


def _parse_yaml_quoted_scalar(val: str) -> tuple[str | None, str | None]:
    """Parse a single- or double-quoted YAML scalar on one line; report unclosed/trailing syntax."""
    quote = val[0]
    chars: list[str] = []
    i = 1
    while i < len(val):
        ch = val[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < len(val) and val[i + 1] == "'":
                    chars.append("'")
                    i += 2
                    continue
                rest = val[i + 1:].strip()
                if rest and not rest.startswith("#"):
                    return None, "malformed single-quoted nd_review_id in frontmatter"
                return ("".join(chars).strip() or None), None
            chars.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < len(val):
                nxt = val[i + 1]
                escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
                chars.append(escapes.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                rest = val[i + 1:].strip()
                if rest and not rest.startswith("#"):
                    return None, "malformed double-quoted nd_review_id in frontmatter"
                return ("".join(chars).strip() or None), None
            chars.append(ch)
            i += 1
    return None, "unterminated quoted nd_review_id in frontmatter"


def _parse_yaml_scalar_value(val: str) -> tuple[str | None, str | None]:
    if not val or val.startswith("#"):
        return None, None
    if val[0] in ("'", '"'):
        return _parse_yaml_quoted_scalar(val)
    unquoted = re.split(r"(?:^|\s+)#", val, maxsplit=1)[0].strip()
    if not unquoted or unquoted in YAML_NULL_LITERALS:
        return None, None
    return unquoted, None


def _parse_yaml_flow_mapping_review_id(body: str) -> tuple[bool, str | None, str | None]:
    """Parse top-level nd_review_id from a YAML flow mapping ({...}).

    Handles multiline flow mappings, YAML # comments, mid-scalar apostrophes/quotes,
    nested objects/arrays, trailing comments, and last-wins duplicate keys.
    """
    lines = body.splitlines()
    start_idx = 0
    while start_idx < len(lines) and (not lines[start_idx].strip() or lines[start_idx].lstrip(" ").startswith("#")):
        start_idx += 1
    trimmed = "\n".join(lines[start_idx:]).lstrip()
    if not trimmed.startswith("{"):
        return False, None, None

    # Walk characters at nesting depth 1 to collect top-level entries up to the matching '}'
    depth = 0
    quote: str | None = None
    at_token_start = True
    entries: list[str] = []
    cur: list[str] = []
    close_pos: int | None = None
    i = 0
    n = len(trimmed)
    while i < n:
        ch = trimmed[i]
        if quote is not None:
            cur.append(ch)
            if quote == "'":
                if ch == "'":
                    if i + 1 < n and trimmed[i + 1] == "'":
                        cur.append("'")
                        i += 2
                        continue
                    quote = None
                    at_token_start = False
            else:
                if ch == "\\" and i + 1 < n:
                    cur.append(trimmed[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                    at_token_start = False
            i += 1
            continue

        # YAML comment outside quotes: '#' at start of text/line or preceded by whitespace
        if ch == "#" and (i == 0 or trimmed[i - 1] in " \t\r\n"):
            while i < n and trimmed[i] != "\n":
                i += 1
            if depth >= 1 and cur:
                cur.append(" ")
            continue

        if ch in ("'", '"') and at_token_start:
            quote = ch
            at_token_start = False
            if depth >= 1:
                cur.append(ch)
        elif ch in ("{", "["):
            if depth >= 1:
                cur.append(ch)
            depth += 1
            at_token_start = True
        elif ch in ("}", "]"):
            depth -= 1
            at_token_start = False
            if depth == 0 and ch == "}":
                if cur:
                    entries.append("".join(cur))
                close_pos = i
                break
            if depth < 0:
                return True, None, "malformed flow mapping in frontmatter"
            cur.append(ch)
        elif ch == "," and depth == 1:
            entries.append("".join(cur))
            cur = []
            at_token_start = True
        elif ch in " \t\r\n":
            if depth >= 1:
                cur.append(ch)
        else:
            if depth >= 1:
                cur.append(ch)
            if ch in (":", ","):
                at_token_start = True
            else:
                at_token_start = False
        i += 1

    if close_pos is None:
        return True, None, "unterminated flow mapping in frontmatter"

    for rem_line in trimmed[close_pos + 1:].splitlines():
        rem = rem_line.strip()
        if rem and not rem.startswith("#"):
            return True, None, "unexpected trailing content after flow mapping in frontmatter"

    found = False
    last_val: str | None = None
    last_err: str | None = None
    for entry in entries:
        segment = entry.strip()
        if not segment:
            continue
        # Find first ':' outside quotes at top level of this entry
        colon_pos: int | None = None
        q: str | None = None
        tok_start = True
        j = 0
        seg_len = len(segment)
        while j < seg_len:
            c = segment[j]
            if q is not None:
                if q == "'" and c == "'":
                    if j + 1 < seg_len and segment[j + 1] == "'":
                        j += 2
                        continue
                    q = None
                    tok_start = False
                elif q == '"':
                    if c == "\\" and j + 1 < seg_len:
                        j += 2
                        continue
                    if c == '"':
                        q = None
                        tok_start = False
            elif c in ("'", '"') and tok_start:
                q = c
                tok_start = False
            elif c == ":":
                colon_pos = j
                break
            elif c not in " \t\r\n":
                tok_start = False
            j += 1
        if colon_pos is None:
            continue
        key = segment[:colon_pos].strip()
        if key == "nd_review_id":
            # Unquoted YAML keys require whitespace or EOL after ':'
            if colon_pos + 1 < seg_len and segment[colon_pos + 1] not in " \t\r\n":
                continue
        elif key not in {"'nd_review_id'", '"nd_review_id"'}:
            continue
        val, err = _parse_yaml_scalar_value(segment[colon_pos + 1:].strip())
        found = True
        last_val, last_err = val, err

    return True, (last_val if found else None), (last_err if found else None)


def extract_frontmatter_review_id_checked(raw: str) -> tuple[str | None, str | None]:
    """Extract top-level nd_review_id from YAML frontmatter.

    Supports bare/quoted keys, uniform top-level indentation, next-line scalar
    values, flow mappings (with comments, mid-scalar quotes, and nested objects),
    block scalars (|/>), and last-wins duplicate keys. Stdlib-only so it runs
    without PyYAML. Returns (review_id, error_message).
    """
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    front = re.match(r"\A---[ \t]*\n(.*?)^(?:---|\.\.\.)[ \t]*$", text, re.M | re.S)
    if not front:
        return None, None
    body = front.group(1)
    is_flow, flow_val, flow_err = _parse_yaml_flow_mapping_review_id(body)
    if is_flow:
        return flow_val, flow_err

    lines = body.splitlines()
    non_empty = [ln for ln in lines if ln.strip() and not ln.lstrip(" ").startswith("#")]
    if not non_empty:
        return None, None
    base_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)

    found = False
    last_val: str | None = None
    last_err: str | None = None

    for idx, line in enumerate(lines):
        if not line.strip() or line.lstrip(" ").startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent != base_indent:
            continue
        match = FRONTMATTER_KEY_RE.match(line[base_indent:])
        if not match:
            continue
        val = match.group(1).strip()

        if not val or val.startswith("#"):
            # Check for a next-line indented scalar value (valid YAML, e.g.
            # "nd_review_id:\n  <uuid>").
            found = True
            last_val, last_err = None, None
            for sub in lines[idx + 1:]:
                if not sub.strip() or sub.lstrip(" ").startswith("#"):
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" "))
                if sub_indent <= base_indent:
                    break
                sub_val = sub.strip()
                if re.match(r"""^[^'"\s][^:]*:[ \t]""", sub_val) or sub_val.startswith("- "):
                    break
                last_val, last_err = _parse_yaml_scalar_value(sub_val)
                break
            continue

        block_match = YAML_BLOCK_SCALAR_RE.match(val)
        if block_match:
            style = block_match.group(1)
            collected: list[str] = []
            block_indent: int | None = None
            for sub in lines[idx + 1:]:
                if not sub.strip():
                    if collected:
                        collected.append("")
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" "))
                if sub_indent <= base_indent:
                    break
                if block_indent is None:
                    block_indent = sub_indent
                if sub_indent < block_indent:
                    break
                collected.append(sub[block_indent:])
            joiner = "\n" if style == "|" else " "
            combined = joiner.join(part.strip() if style == ">" else part for part in collected).strip()
            found = True
            last_val, last_err = (combined or None), None
            continue

        found = True
        last_val, last_err = _parse_yaml_scalar_value(val)

    return (last_val if found else None), (last_err if found else None)


def extract_frontmatter_review_id(raw: str) -> str | None:
    """Return top-level nd_review_id from YAML frontmatter, or None."""
    value, _ = extract_frontmatter_review_id_checked(raw)
    return value


def _extract_notebook_review_ids(nb: dict[str, Any]) -> tuple[str | None, list[str], str | None]:
    """Return (primary_id, all_ids, error_message) for a parsed notebook dict."""
    cells = nb.get("cells")
    struct_error: str | None = None
    cell_id: str | None = None
    if not isinstance(cells, list):
        struct_error = "notebook must contain a JSON array 'cells' field"
    elif cells and isinstance(cells[0], dict) and cells[0].get("cell_type") == "markdown":
        source = cells[0].get("source")
        if isinstance(source, list):
            first_text = "".join(part for part in source if isinstance(part, str))
        elif isinstance(source, str):
            first_text = source
        else:
            first_text = ""
        cell_id, fm_err = extract_frontmatter_review_id_checked(first_text)
        if fm_err:
            struct_error = fm_err

    meta = nb.get("metadata")
    if meta is not None and not isinstance(meta, dict):
        return cell_id, ([cell_id] if cell_id else []), "notebook metadata must be a JSON object or null"

    meta_id: str | None = None
    if isinstance(meta, dict) and "nd_review_id" in meta:
        raw_val = meta["nd_review_id"]
        if raw_val is None:
            meta_id = None
        elif isinstance(raw_val, str):
            meta_id = raw_val.strip() or None
        elif isinstance(raw_val, int) and not isinstance(raw_val, bool):
            meta_id = str(raw_val).strip() or None
        else:
            return cell_id, ([cell_id] if cell_id else []), (
                f"notebook metadata.nd_review_id has unsupported type {type(raw_val).__name__}"
            )

    all_ids: list[str] = []
    for rid in (cell_id, meta_id):
        if rid and rid not in all_ids:
            all_ids.append(rid)
    primary = cell_id or meta_id
    return primary, all_ids, struct_error


def git_tracked_book_entries(repo_dir: Path) -> list[tuple[str, str]]:
    """Return sorted (git_mode, rel_posix) tuples for git-tracked files under books/."""
    proc = subprocess.run(
        ["git", "ls-files", "-s", "-z", "--", "books"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    entries: list[tuple[str, str]] = []
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        decoded = raw_entry.decode("utf-8", errors="strict")
        meta, sep, rel_repo = decoded.partition("\t")
        if not sep or not rel_repo.startswith("books/"):
            continue
        mode = meta.split(" ", 1)[0]
        entries.append((mode, rel_repo.removeprefix("books/")))
    entries.sort(key=lambda item: item[1])
    return entries


def scan_books(
    repo_dir: Path,
    *,
    uuid_factory=lambda: str(uuid.uuid4()),
) -> dict[str, Any]:
    """Scan git-tracked books/ pages for missing IDs, UUID owners, and malformed notebooks."""
    books_dir = repo_dir / "books"
    missing: list[dict[str, str]] = []
    owners: dict[str, list[str]] = {}
    malformed: list[dict[str, str]] = []

    for mode, rel in git_tracked_book_entries(repo_dir):
        posix = PurePosixPath(rel)
        if posix.suffix not in {".ipynb", ".md"}:
            continue
        if any(part in SKIP_BOOK_DIRS for part in posix.parts[:-1]):
            continue

        is_intake_notebook = posix.suffix == ".ipynb" and not should_skip_intake(rel)

        # Separate ownership discovery from intake filename restrictions: any
        # regular non-symlink tracked file inside books/ contributes to owners.
        if mode == "120000" or not _is_regular_file_inside_books(books_dir, rel):
            if is_intake_notebook:
                malformed.append({
                    "source_path": rel,
                    "error": "symlink, unsafe path, or missing regular file under books/",
                })
            continue

        file_path = books_dir / rel
        try:
            raw = file_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            if is_intake_notebook:
                malformed.append({"source_path": rel, "error": f"could not read file: {exc}"})
            continue

        if posix.suffix == ".md":
            md_id, _ = extract_frontmatter_review_id_checked(raw)
            if md_id:
                owners.setdefault(md_id, []).append(rel)
            continue

        # Notebook (.ipynb)
        try:
            nb = json.loads(raw)
        except json.JSONDecodeError as exc:
            if is_intake_notebook:
                malformed.append({"source_path": rel, "error": f"invalid JSON: {exc}"})
            continue

        if not isinstance(nb, dict):
            if is_intake_notebook:
                malformed.append({"source_path": rel, "error": "notebook JSON root must be an object"})
            continue

        primary_id, all_ids, struct_err = _extract_notebook_review_ids(nb)
        for rid in all_ids:
            owners.setdefault(rid, []).append(rel)

        if not is_intake_notebook:
            continue

        if struct_err:
            malformed.append({"source_path": rel, "error": struct_err})
            continue

        invalid_ids = [rid for rid in all_ids if not REVIEW_ID_RE.fullmatch(rid)]
        if invalid_ids:
            malformed.append({
                "source_path": rel,
                "error": f"invalid nd_review_id format {invalid_ids[0]!r} (expected 8-128 [A-Za-z0-9_-])",
            })
            continue

        if primary_id:
            continue

        if not is_safe_relative_book_path(rel, suffix=".ipynb"):
            malformed.append({
                "source_path": rel,
                "error": "notebook path contains characters unsupported by review intake",
            })
            continue

        missing.append({"source_path": rel, "review_id": uuid_factory()})

    sorted_owners = {rid: sorted(set(paths)) for rid, paths in sorted(owners.items())}
    return {
        "missing": missing,
        "owners": sorted_owners,
        "malformed": malformed,
    }


def _git_name_only_z(repo_dir: Path, args: list[str]) -> list[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return sorted(
        entry.decode("utf-8", errors="strict")
        for entry in proc.stdout.split(b"\x00")
        if entry
    )


def _staged_paths(repo_dir: Path) -> list[str]:
    return _git_name_only_z(repo_dir, ["diff", "--cached", "--name-only", "-z"])


def _unstaged_paths_for(repo_dir: Path, repo_paths: list[str]) -> list[str]:
    if not repo_paths:
        return []
    return _git_name_only_z(
        repo_dir,
        ["--literal-pathspecs", "diff", "--name-only", "-z", "--", *repo_paths],
    )


def _dump_json_utf8_safe(data: Any, *, indent: int) -> str:
    rendered = json.dumps(data, indent=indent, ensure_ascii=False) + "\n"
    try:
        rendered.encode("utf-8")
        return rendered
    except UnicodeEncodeError:
        # Preserve valid UTF-8 output if a value contains an isolated JSON surrogate escape.
        return json.dumps(data, indent=indent, ensure_ascii=True) + "\n"


def _atomic_write_text(target: Path, content: str) -> None:
    mode = stat.S_IMODE(target.stat().st_mode)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".nd-inject-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def inject_review_ids(repo_dir: Path, confirmed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Inject confirmed review IDs into tracked notebooks and stage exact modified paths."""
    existing_staged = _staged_paths(repo_dir)
    if existing_staged:
        raise RuntimeError(
            f"Refusing to inject review IDs into a dirty git index: {', '.join(existing_staged)}"
        )

    if not confirmed:
        return []

    books_dir = repo_dir / "books"
    tracked = {rel: mode for mode, rel in git_tracked_book_entries(repo_dir)}

    seen_paths: set[str] = set()
    seen_ids: set[str] = set()
    validated_repo_paths: list[str] = []
    plan: list[tuple[dict[str, Any], Path, str]] = []

    for item in confirmed:
        source_path = item.get("source_path")
        review_id = item.get("review_id")
        if not isinstance(source_path, str) or not is_safe_relative_book_path(source_path, suffix=".ipynb"):
            raise ValueError(f"Unsafe or non-notebook confirmed source_path: {source_path!r}")
        if not isinstance(review_id, str) or not REVIEW_ID_RE.fullmatch(review_id):
            raise ValueError(f"Invalid confirmed review_id for {source_path}: {review_id!r}")
        if source_path in seen_paths:
            raise ValueError(f"Duplicate confirmed source_path: {source_path}")
        if review_id in seen_ids:
            raise ValueError(f"Duplicate confirmed review_id: {review_id}")
        seen_paths.add(source_path)
        seen_ids.add(review_id)

        mode = tracked.get(source_path)
        if mode is None:
            raise ValueError(f"Confirmed notebook is not git-tracked under books/: {source_path}")
        if mode == "120000" or not _is_regular_file_inside_books(books_dir, source_path):
            raise ValueError(f"Confirmed notebook is a symlink or outside books/: {source_path}")

        validated_repo_paths.append(f"books/{source_path}")

    dirty_targets = _unstaged_paths_for(repo_dir, sorted(validated_repo_paths))
    if dirty_targets:
        raise RuntimeError(
            f"Refusing to inject into notebook(s) with pre-existing unstaged changes: {', '.join(dirty_targets)}"
        )

    for item in confirmed:
        source_path = item["source_path"]
        review_id = item["review_id"]
        target = books_dir / source_path
        nb = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(nb, dict):
            raise ValueError(f"Notebook JSON root must be an object: {source_path}")

        primary_id, _, err = _extract_notebook_review_ids(nb)
        if err:
            raise ValueError(f"Cannot inject into malformed notebook {source_path}: {err}")
        if primary_id == review_id:
            print(f"books/{source_path} already has nd_review_id={review_id}; skipping.")
            continue
        if primary_id is not None:
            raise ValueError(
                f"Refusing to overwrite existing nd_review_id ({primary_id}) in books/{source_path} with {review_id}"
            )

        meta = nb.get("metadata")
        if meta is None:
            nb["metadata"] = {}
        elif not isinstance(meta, dict):
            raise ValueError(f"Notebook metadata must be a JSON object or null: {source_path}")
        nb["metadata"]["nd_review_id"] = review_id
        plan.append((item, target, _dump_json_utf8_safe(nb, indent=1)))

    if not plan:
        return []

    modified: list[dict[str, Any]] = []
    expected_repo_paths: list[str] = []
    for item, target, rendered in plan:
        _atomic_write_text(target, rendered)
        modified.append(item)
        repo_rel = f"books/{item['source_path']}"
        expected_repo_paths.append(repo_rel)
        print(f"Injected {item['review_id']} into {repo_rel}")

    expected_sorted = sorted(expected_repo_paths)
    subprocess.run(
        ["git", "--literal-pathspecs", "add", "--", *expected_sorted],
        cwd=repo_dir,
        check=True,
    )

    staged = _staged_paths(repo_dir)
    if staged != expected_sorted:
        raise RuntimeError(
            f"Staged path set mismatch after inject (expected {expected_sorted}, got {staged})"
        )

    return modified


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_dump_json_utf8_safe(data, indent=2), encoding="utf-8")


def _write_outputs(pairs: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            fh.write(f"{k}={v}\n")


def _append_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path or not lines:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def cmd_scan(args: argparse.Namespace) -> int:
    result = scan_books(args.repo_dir)
    missing = result["missing"]
    owners = result["owners"]
    malformed = result["malformed"]

    _write_json(args.missing_out, missing)
    _write_json(args.owners_out, owners)
    _write_json(args.malformed_out, malformed)

    if missing:
        print(f"Found {len(missing)} file(s) without nd_review_id:")
        for item in missing:
            print(f"  - {item['source_path']} -> {item['review_id']}")
    else:
        print("All scannable content notebooks have nd_review_id.")

    if malformed:
        for item in malformed:
            msg = escape_gha_command(
                f"Skipping malformed or unsafe notebook books/{item['source_path']}: {item['error']}"
            )
            print(f"::warning::{msg}")
        cell = lambda s: str(s).replace("`", "").replace("|", "\\|").replace("\r", "").replace("\n", " ")
        _append_summary([
            "",
            "### Malformed or unsafe notebooks skipped",
            "",
            "| Notebook | Error |",
            "|---|---|",
            *[f"| `{cell(item['source_path'])}` | {cell(item['error'])} |" for item in malformed],
        ])

    _write_outputs({
        "count": str(len(missing)),
        "malformed_count": str(len(malformed)),
        "missing_file": str(args.missing_out),
        "owners_file": str(args.owners_out),
        "malformed_file": str(args.malformed_out),
    })
    return 0


def cmd_inject(args: argparse.Namespace) -> int:
    confirmed = json.loads(args.confirmed_file.read_text(encoding="utf-8"))
    if not isinstance(confirmed, list):
        raise ValueError("Confirmed manifest must be a JSON array")

    modified = inject_review_ids(args.repo_dir, confirmed)
    if args.modified_out:
        _write_json(args.modified_out, modified)

    outputs = {"count": str(len(modified))}
    if args.modified_out:
        outputs["modified_file"] = str(args.modified_out)
    _write_outputs(outputs)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="Scan books/ for missing review IDs and UUID owners.")
    scan_p.add_argument("--repo-dir", type=Path, default=Path("."))
    scan_p.add_argument("--missing-out", type=Path, required=True)
    scan_p.add_argument("--owners-out", type=Path, required=True)
    scan_p.add_argument("--malformed-out", type=Path, required=True)
    scan_p.set_defaults(func=cmd_scan)

    inj_p = sub.add_parser("inject", help="Inject confirmed review IDs and stage exact paths.")
    inj_p.add_argument("--repo-dir", type=Path, default=Path("."))
    inj_p.add_argument("--confirmed-file", type=Path, required=True)
    inj_p.add_argument("--modified-out", type=Path, default=None)
    inj_p.set_defaults(func=cmd_inject)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
