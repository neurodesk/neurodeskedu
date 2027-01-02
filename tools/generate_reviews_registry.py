"""Generate NeurodeskEDU review registry JSON.

Converts GitHub Issues+Labels in the reviews repo into a single registry
file (reviews.json) used by build_book.py to render badges at build time.

Each review issue contains an HTML comment block with a stable review_id
(UUID). This same ID is embedded in the notebook/page source so moved
files can be matched to their reviews.

Issue body convention:
  <!-- nd-review
  review_id: 550e8400-e29b-41d4-a716-446655440000
  doi_url: https://doi.org/...
  review_commit_sha: <sha>  (used for read-only drift audits)
  reviewed_at: 2026-02-12
  reviewers: reviewer-a, reviewer-b
  -->

Labels -> state mapping:
  reviewed               => reviewed
  review:accepted        => reviewed
  review:in-progress     => in-progress
  review:queued          => queued
  tutorial-review:queued => queued
  review:stale           => stale

Precedence when multiple labels exist:
  stale > reviewed > in-progress > queued > unreviewed
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STATE_PRECEDENCE = ["stale", "reviewed", "in-progress", "queued", "unreviewed"]
VALID_STATES = set(STATE_PRECEDENCE)
TRUSTED_AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}
# Labels that only repo collaborators/editors can apply (unlike review:queued on the public form).
EDITOR_BLESSED_STATES = {"reviewed", "in-progress", "stale"}
# Body fields accepted only from trusted authors; sudden loss indicates token/org-visibility degradation.
TRUSTED_METADATA_FIELDS = ("doi_url", "reviewed_at", "review_commit_sha")
# Internal provenance/hash fields kept in reviews.json that never render on badges.
NON_SEMANTIC_FIELDS = {"review_content_hash", "author_trusted"}
SKIP_BOOK_DIRS = {"_build", "_static", ".ipynb_checkpoints"}
REVIEW_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
DOI_URL = re.compile(r"https://doi\.org/10\.\d{4,9}/[^\s<>\"']+")
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
COMMIT_SHA = re.compile(r"[0-9a-fA-F]{7,40}")
MAX_PAGES = 50

LABEL_TO_STATE: Dict[str, str] = {
    "reviewed": "reviewed",
    "review:accepted": "reviewed",
    "review:in-progress": "in-progress",
    "review:in progress": "in-progress",
    "review:queued": "queued",
    "tutorial-review:queued": "queued",
    "review:stale": "stale",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _http_get_json(url: str, token: Optional[str] = None) -> Tuple[Any, str]:
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "neurodeskedu-reviews-registry-generator")
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp), resp.headers.get("Link", "")


def valid_source_path(path: str, books_dir: Optional[Path] = None) -> bool:
    if (not re.fullmatch(r"[A-Za-z0-9._+()@/-]+", path)
            or path.startswith(("/", "-"))
            or not path.endswith((".ipynb", ".md"))
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        return False
    if books_dir is None:
        return True
    try:
        return books_dir.resolve() in (books_dir / path).resolve().parents
    except (OSError, RuntimeError):
        return False


def _extract_nd_review_block(body: str) -> Dict[str, str]:
    """Parse the <!-- nd-review ... --> HTML comment block."""
    if not body:
        return {}
    m = re.search(r"<!--\s*nd-review\s*(.*?)\s*-->", body, re.DOTALL | re.IGNORECASE)
    if not m:
        return {}
    out: Dict[str, str] = {}
    for raw in m.group(1).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        out[key.strip()] = value.strip()
    return out


def _infer_state(labels: List[str]) -> str:
    mapped = set()
    for label in labels:
        s = LABEL_TO_STATE.get(label.strip().lower())
        if s:
            mapped.add(s)
    for state in STATE_PRECEDENCE:
        if state in mapped:
            return state
    return "unreviewed"


def _labels_from_issue(issue: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for l in issue.get("labels") or []:
        if isinstance(l, dict) and "name" in l:
            out.append(str(l["name"]))
        elif isinstance(l, str):
            out.append(l)
    return out


def _reviewers_from_issue(
    issue: Dict[str, Any], nd: Dict[str, str], *, trust_body: bool = True
) -> List[str]:
    """Return reviewer GitHub handles, reading the body only for trusted authors."""
    if trust_body:
        raw = nd.get("reviewers")
        if raw:
            reviewers: List[str] = []
            for r in re.split(r"[\s,]+", raw.strip()):
                r = r.strip().lstrip("@")
                if r and GITHUB_LOGIN.fullmatch(r):
                    reviewers.append(r)
            if reviewers:
                return reviewers
    # Fallback (and sole source for untrusted issue authors): editor-managed assignees
    out: List[str] = []
    for a in issue.get("assignees") or []:
        login = a.get("login") if isinstance(a, dict) else None
        if login:
            out.append(str(login))
    return out


# ---------------------------------------------------------------------------
# Issue -> registry entry
# ---------------------------------------------------------------------------

@dataclass
class IssueAudit:
    """Diagnostics kept separate from the published registry."""

    untrusted: List[int] = field(default_factory=list)
    closed_unreviewed: List[int] = field(default_factory=list)
    invalid_paths: List[int] = field(default_factory=list)
    moved: Dict[int, Tuple[str, str]] = field(default_factory=dict)
    orphans: Dict[int, str] = field(default_factory=dict)
    duplicate_ids: Dict[str, List[str]] = field(default_factory=dict)
    stripped_metadata: List[int] = field(default_factory=list)
    untrusted_issues: Dict[str, Dict[str, int]] = field(default_factory=dict)
    untrusted_winners: Dict[str, int] = field(default_factory=dict)


def _has_trusted_metadata(nd: Dict[str, str]) -> bool:
    """Return True if an nd-review block contains any valid trusted-only metadata field."""
    return (
        any(DOI_URL.fullmatch(nd.get(key, "")) for key in ("doi_url", "doi"))
        or bool(ISO_DATE.fullmatch(nd.get("reviewed_at", "")))
        or any(COMMIT_SHA.fullmatch(nd.get(key, "")) for key in ("review_commit_sha", "review_sha"))
    )


def _issue_to_entry(
    issue: Dict[str, Any], books_dir: Optional[Path], paths: Dict[str, str], audit: IssueAudit
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Extract an eligible review, retaining exclusions only in the audit."""
    number = issue.get("number", 0)
    if "pull_request" in issue:
        return None, {}
    nd = _extract_nd_review_block(issue.get("body") or "")

    review_id = nd.get("review_id", "")
    if not REVIEW_ID.fullmatch(review_id):
        return None, {}

    state = _infer_state(_labels_from_issue(issue))
    if issue.get("state", "").lower() == "closed" and state not in {"reviewed", "stale"}:
        audit.closed_unreviewed.append(number)
        return None, {}
    trusted = issue.get("author_association") in TRUSTED_AUTHORS
    if not trusted:
        issue_url = issue.get("html_url")
        audit.untrusted_issues.setdefault(review_id, {})[
            issue_url if isinstance(issue_url, str) else ""
        ] = number
        if state not in EDITOR_BLESSED_STATES:
            audit.untrusted.append(number)
            return None, {}
    reviewers = _reviewers_from_issue(issue, nd, trust_body=trusted)

    entry: Dict[str, Any] = {
        "state": state,
        "review_issue_url": issue.get("html_url"),
        "author_trusted": trusted,
    }

    # Optional fields — only include when present. For untrusted issue authors
    # admitted via an editor-applied label, ignore body fields they can edit
    # after labelling (doi_url, reviewers, source_path, reviewed_at, review_commit_sha).
    if trusted:
        for key in ("doi_url", "doi"):
            if DOI_URL.fullmatch(nd.get(key, "")):
                entry["doi_url"] = nd[key]
                break
        if ISO_DATE.fullmatch(nd.get("reviewed_at", "")):
            entry["reviewed_at"] = nd["reviewed_at"]
        for key in ("review_commit_sha", "review_sha"):
            if COMMIT_SHA.fullmatch(nd.get(key, "")):
                entry["review_commit_sha"] = nd[key]
                break
    if reviewers:
        entry["reviewers"] = reviewers
    if not trusted:
        current = paths.get(review_id, "")
        if current:
            entry["source_path"] = current
    else:
        path = nd.get("source_path", "")
        if "source_path" in nd and not valid_source_path(path, books_dir):
            audit.invalid_paths.append(number)
            current = paths.get(review_id, "")
            if current:
                entry["source_path"] = current
        else:
            current = paths.get(review_id, path)
            if path and current != path:
                audit.moved[number] = (path, current)
            if current:
                entry["source_path"] = current
            if books_dir is not None and (not current or not (books_dir / current).is_file()):
                audit.orphans[number] = current

    return review_id, entry


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_issues_from_github(
    reviews_repo: str,
    token: Optional[str],
    *,
    require_auth: bool = False,
) -> List[Dict[str, Any]]:
    active_token = token.strip() if isinstance(token, str) and token.strip() else None
    if require_auth and not active_token:
        raise RuntimeError(
            f"GitHub token required to fetch {reviews_repo} "
            "(set GITHUB_TOKEN or GH_TOKEN, or pass --allow-unauthenticated for local unauthenticated runs)"
        )
    url = f"https://api.github.com/repos/{reviews_repo}/issues?state=all&per_page=100&direction=asc"
    issues = []
    for _ in range(MAX_PAGES):
        try:
            page, links = _http_get_json(url, token=active_token)
        except urllib.error.HTTPError as exc:
            if active_token and exc.code in {401, 403}:
                print(
                    f"::error::GitHub token rejected with HTTP {exc.code} while fetching {reviews_repo}; "
                    "refusing unauthenticated fallback.",
                    file=sys.stderr,
                )
            raise
        if not isinstance(page, list):
            raise ValueError("Expected an array from the GitHub Issues API")
        for issue in page:
            if "pull_request" in issue:
                continue
            issues.append(issue)
        match = re.search(r'<([^>]+)>\s*;\s*rel="next"', links)
        if not match:
            return issues
        url = urllib.parse.urljoin(url, match[1])
        # Never forward the token to another host.
        if not url.startswith("https://api.github.com/"):
            raise ValueError("Unexpected GitHub pagination URL")
    raise RuntimeError(f"GitHub Issues API exceeded {MAX_PAGES} pages")


def load_issues_from_fixture(path: str) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "items" in data:
        return list(data["items"])
    if isinstance(data, list):
        return data
    raise ValueError("Fixture must be a list of issues or a search response with 'items'.")


# ---------------------------------------------------------------------------
# Registry builder
# ---------------------------------------------------------------------------

def _frontmatter_review_id(raw: str) -> Optional[str]:
    """Read a top-level nd_review_id scalar from YAML frontmatter."""
    # The registry also runs before site dependencies are installed.
    front = re.match(r"\A---[ \t]*\n(.*?)^(?:---|\.\.\.)[ \t]*$", raw, re.M | re.S)
    if not front:
        return None
    match = re.search(
        rf"""^nd_review_id:[ \t]*(['"]?)({REVIEW_ID.pattern})\1[ \t]*(?:#.*)?$""",
        front[1], re.M,
    )
    return match[2] if match else None


def _file_review_id(path: Path) -> Optional[str]:
    """Read notebook cell-0 frontmatter/metadata or Markdown YAML frontmatter."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if path.suffix == ".ipynb":
            nb = json.loads(raw)
            cells = nb.get("cells") or []
            if cells and isinstance(cells[0], dict) and cells[0].get("cell_type") == "markdown":
                source = cells[0].get("source")
                first_text = "".join(source) if isinstance(source, list) else (source if isinstance(source, str) else "")
                first_id = _frontmatter_review_id(first_text.replace("\r\n", "\n"))
                if first_id:
                    return first_id
            metadata = nb.get("metadata")
            review_id = metadata.get("nd_review_id") if isinstance(metadata, dict) else None
            if isinstance(review_id, str):
                review_id = review_id.strip()
                if REVIEW_ID.fullmatch(review_id):
                    return review_id
        else:
            return _frontmatter_review_id(raw)
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, TypeError):
        pass
    return None


def _current_paths(books_dir: Path, audit: IssueAudit) -> Dict[str, str]:
    matches: Dict[str, List[str]] = {}
    for path in sorted(books_dir.rglob("*")):
        if path.suffix not in {".ipynb", ".md"}:
            continue
        rel_path = path.relative_to(books_dir)
        if any(part in SKIP_BOOK_DIRS for part in rel_path.parts[:-1]):
            continue
        relative = rel_path.as_posix()
        if not valid_source_path(relative, books_dir) or not path.is_file():
            continue
        review_id = _file_review_id(path)
        if review_id:
            matches.setdefault(review_id, []).append(relative)
    audit.duplicate_ids = {key: paths for key, paths in matches.items() if len(paths) > 1}
    return {key: paths[0] for key, paths in matches.items() if len(paths) == 1}


def build_registry(
    issues: List[Dict[str, Any]], reviews_repo: str,
    repo_dir: Optional[Path] = None, audit: Optional[IssueAudit] = None,
) -> Dict[str, Any]:
    audit = audit or IssueAudit()
    books_dir = repo_dir / "books" if repo_dir is not None else None
    paths = _current_paths(books_dir, audit) if books_dir is not None else {}
    entries: Dict[str, Any] = {}
    ranks: Dict[str, Tuple[int, int, int]] = {}
    winners: Dict[str, Dict[str, Any]] = {}

    for issue in issues:
        review_id, entry = _issue_to_entry(issue, books_dir, paths, audit)
        if not review_id:
            continue

        # Prefer trusted authors over untrusted ones (preventing post-label review_id hijacking),
        # then the strongest state, then the highest issue number.
        trusted_rank = 0 if issue.get("author_association") in TRUSTED_AUTHORS else 1
        rank = (trusted_rank, STATE_PRECEDENCE.index(entry["state"]), -issue.get("number", 0))
        if review_id not in ranks or rank < ranks[review_id]:
            entries[review_id] = entry
            ranks[review_id] = rank
            winners[review_id] = issue

    stripped_numbers = set(audit.stripped_metadata)
    for review_id, winning_issue in winners.items():
        if ranks[review_id][0] == 1:
            number = winning_issue.get("number", 0)
            audit.untrusted_winners[review_id] = number
            nd = _extract_nd_review_block(winning_issue.get("body") or "")
            if _has_trusted_metadata(nd):
                stripped_numbers.add(number)
        else:
            audit.untrusted_winners.pop(review_id, None)
    audit.stripped_metadata = sorted(stripped_numbers)

    return {
        "version": 2,
        "generated_at": _utc_now_iso(),
        "source": {
            "type": "github-issues",
            "repo": reviews_repo,
        },
        "reviews": dict(sorted(entries.items())),
    }


# ---------------------------------------------------------------------------
# Staleness detection
# ---------------------------------------------------------------------------

def _content_hash(filepath: Path) -> Optional[str]:
    """Hash only the scientific content of a file.

    For notebooks (.ipynb): hashes source cells and markdown cells only,
    ignoring outputs, execution counts, and cell metadata.
    For other files (.md, etc.): hashes the full file content.
    """
    try:
        raw = filepath.read_text(encoding="utf-8")
    except Exception:
        return None

    if filepath.suffix == ".ipynb":
        try:
            nb = json.loads(raw)
            sources = [c["source"] for c in nb.get("cells", [])
                       if c.get("cell_type") in ("code", "markdown")]
            content = json.dumps(sources, sort_keys=True)
        except Exception:
            content = raw
    else:
        content = raw

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def apply_staleness(registry: Dict[str, Any], repo_dir: Path) -> int:
    """Refresh current content hashes. Only issue labels determine badge state."""
    books_dir = repo_dir / "books"
    for entry in registry["reviews"].values():
        path = entry.get("source_path", "")
        if entry["state"] == "reviewed" and valid_source_path(path, books_dir):
            current_hash = _content_hash(books_dir / path)
            if current_hash:
                entry["review_content_hash"] = current_hash
    return 0


def _normalized_content(raw: str, path: str) -> Any:
    """Compare cell types and text, independent of source string/list encoding."""
    if not path.endswith(".ipynb"):
        return raw.replace("\r\n", "\n")
    return [
        (cell["cell_type"], "".join(cell["source"]).replace("\r\n", "\n"))
        for cell in json.loads(raw)["cells"]
        if cell["cell_type"] in ("code", "markdown")
    ]


def _drift_status(repo_dir: Path, path: str, sha: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
        return "unavailable"
    try:
        previous = subprocess.check_output(
            ["git", "show", f"{sha}:books/{path}"], cwd=repo_dir,
            stderr=subprocess.DEVNULL, timeout=30,
        ).decode("utf-8")
        current = (repo_dir / "books" / path).read_text(encoding="utf-8")
        if _normalized_content(previous, path) == _normalized_content(current, path):
            return "unchanged"
        return "drifted"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # Shallow checkouts and moves can leave the historical blob unavailable.
        return "unavailable"


def audit_registry(
    registry: Dict[str, Any], repo_dir: Optional[Path], issues: IssueAudit,
) -> Dict[str, Any]:
    """Combine issue diagnostics and Git comparisons without changing the registry."""
    report = asdict(issues)
    report.update(drifted=[], unchanged=[], unavailable=[])
    if repo_dir is None:
        return report
    books_dir = repo_dir / "books"
    for review_id, entry in registry["reviews"].items():
        path = entry.get("source_path", "")
        sha = entry.get("review_commit_sha")
        if (entry["state"] == "reviewed" and sha and valid_source_path(path, books_dir)
                and (books_dir / path).is_file()):
            status = _drift_status(repo_dir, path, sha)
            report[status].append(review_id)
    return report


def _print_audit(report: Dict[str, Any]) -> None:
    print("Review audit (read-only)")
    for key in ("untrusted", "stripped_metadata", "closed_unreviewed", "invalid_paths"):
        print(f"  {key}: " + (", ".join(f"#{n}" for n in sorted(report[key])) or "none"))
    for number, (old, current) in report["moved"].items():
        print(f"  moved #{number}: {old} -> {current}")
    for number, path in report["orphans"].items():
        print(f"  orphan #{number}: {path or '(no path)'}")
    for review_id, paths in report["duplicate_ids"].items():
        print(f"  duplicate {review_id}: {', '.join(paths)}")
    print("  reviewed: " + ", ".join(
        f"{len(report[key])} {key}" for key in ("drifted", "unchanged", "unavailable")
    ))


def _semantic_reviews(reviews: Any) -> Any:
    if not isinstance(reviews, dict):
        return reviews
    return {
        review_id: (
            {k: v for k, v in entry.items() if k not in NON_SEMANTIC_FIELDS}
            if isinstance(entry, dict) else entry
        )
        for review_id, entry in reviews.items()
    }


def semantically_equal(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    """Ignore generation timestamp, JSON key order, and non-badge internal fields."""
    return (
        left.get("version") == right.get("version")
        and left.get("source") == right.get("source")
        and _semantic_reviews(left.get("reviews")) == _semantic_reviews(right.get("reviews"))
    )


def _was_previously_trusted(prev_entry: Dict[str, Any]) -> bool:
    if "author_trusted" in prev_entry:
        return bool(prev_entry["author_trusted"])
    # Legacy baseline without author_trusted: non-blessed states and trusted-only
    # metadata fields can only be produced by trusted authors.
    return (
        prev_entry.get("state") not in EDITOR_BLESSED_STATES
        or any(prev_entry.get(field_name) for field_name in TRUSTED_METADATA_FIELDS)
    )


def _detect_degradation(
    cur_reviews: Dict[str, Any],
    prev_reviews: Dict[str, Any],
    audit: Optional[IssueAudit],
) -> List[str]:
    reasons: List[str] = []
    dropped_untrusted: List[str] = []
    demoted_entries: List[str] = []

    untrusted_issues = audit.untrusted_issues if audit is not None else {}
    untrusted_winners = audit.untrusted_winners if audit is not None else {}

    for review_id, prev_entry in sorted(prev_reviews.items()):
        if not isinstance(prev_entry, dict) or not _was_previously_trusted(prev_entry):
            continue
        prev_url = prev_entry.get("review_issue_url")
        prev_url_key = prev_url if isinstance(prev_url, str) else ""
        untrusted_for_id = untrusted_issues.get(review_id)
        prev_issue_untrusted_num = (
            untrusted_for_id[prev_url_key]
            if untrusted_for_id and prev_url_key in untrusted_for_id
            else None
        )

        if review_id not in cur_reviews:
            # Match against the previously published issue URL so unrelated external
            # spam issues sharing a review_id cannot block legitimate issue closure.
            if prev_issue_untrusted_num is not None:
                dropped_untrusted.append(f"#{prev_issue_untrusted_num} ({review_id})")
            continue

        cur_entry = cur_reviews[review_id]
        if not isinstance(cur_entry, dict):
            continue

        prev_trusted = [f for f in TRUSTED_METADATA_FIELDS if prev_entry.get(f)]
        missing_trusted = [f for f in prev_trusted if not cur_entry.get(f)]
        lost_all_trusted = bool(prev_trusted) and len(missing_trusted) == len(prev_trusted)
        cur_untrusted = (
            cur_entry.get("author_trusted") is False
            or review_id in untrusted_winners
        )

        # Check whether the exact previously trusted issue became untrusted (even if
        # a duplicate UUID survived under another issue), or the surviving entry itself
        # became untrusted.
        if prev_issue_untrusted_num is not None or cur_untrusted:
            if prev_issue_untrusted_num is not None:
                issue_ref = f"#{prev_issue_untrusted_num}"
            elif review_id in untrusted_winners:
                issue_ref = f"#{untrusted_winners[review_id]}"
            else:
                issue_ref = prev_url or review_id
            if missing_trusted:
                demoted_entries.append(f"{issue_ref} lost {', '.join(missing_trusted)}")
            else:
                demoted_entries.append(f"{issue_ref} ({review_id}) lost trusted author_association")
        elif audit is None and "author_trusted" not in cur_entry and lost_all_trusted:
            demoted_entries.append(f"{prev_url or review_id} lost {', '.join(missing_trusted)}")

    if dropped_untrusted:
        reasons.append(
            f"{len(dropped_untrusted)} previously published review(s) dropped as untrusted: "
            + ", ".join(dropped_untrusted)
        )
    if demoted_entries:
        reasons.append(
            f"{len(demoted_entries)} previously trusted review(s) degraded: "
            + ", ".join(demoted_entries)
        )
    return reasons


def _load_guarded_baseline(
    output: Path,
    *,
    allow_corrupt_baseline: bool = False,
) -> Optional[Dict[str, Any]]:
    if not output.exists():
        return None
    try:
        loaded = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        if allow_corrupt_baseline:
            return None
        raise ValueError(
            f"Existing baseline {output} is unreadable or invalid JSON ({exc}); "
            "refusing to bypass --guard-update"
        ) from exc
    error = validate_registry_structure(loaded)
    if error is not None:
        if allow_corrupt_baseline:
            return None
        raise ValueError(
            f"Existing baseline {output} is invalid ({error}); "
            "refusing to bypass --guard-update"
        )
    return loaded


def validate_registry_structure(data: Any) -> Optional[str]:
    """Return an error description if data is not a valid non-empty v2 registry."""
    if not isinstance(data, dict):
        return "root must be a JSON object"
    if not all(k in data for k in ("version", "source", "reviews")):
        return "missing required top-level keys (version, source, reviews)"
    if data.get("version") != 2 or not isinstance(data.get("source"), dict):
        return "version must be 2 and source must be a JSON object"
    reviews = data.get("reviews")
    if not isinstance(reviews, dict) or not reviews:
        return "reviews must be a non-empty JSON object"
    for review_id, entry in reviews.items():
        if not isinstance(review_id, str) or not REVIEW_ID.fullmatch(review_id):
            return f"invalid review_id key: {review_id!r}"
        if not isinstance(entry, dict):
            return f"entry {review_id} must be a JSON object"
        state = entry.get("state")
        if not isinstance(state, str) or state not in VALID_STATES:
            return f"entry {review_id} has invalid state: {state!r}"
        url = entry.get("review_issue_url")
        if not isinstance(url, str) or not url.strip():
            return f"entry {review_id} has missing or non-string review_issue_url"
        if "author_trusted" in entry and not isinstance(entry["author_trusted"], bool):
            return f"entry {review_id} has non-boolean author_trusted"
    return None


def _provenance_changed(registry: Dict[str, Any], prev_reviews: Dict[str, Any]) -> bool:
    """Return True if any surviving entry needs author_trusted persisted or updated."""
    for review_id, entry in registry["reviews"].items():
        prev_entry = prev_reviews.get(review_id)
        if not isinstance(prev_entry, dict):
            return True
        if prev_entry.get("author_trusted") != entry.get("author_trusted"):
            return True
    return False


def should_update(
    registry: Dict[str, Any],
    previous: Optional[Dict[str, Any]],
    allow_shrink: bool = False,
    *,
    audit: Optional[IssueAudit] = None,
    allow_degradation: bool = False,
) -> bool:
    candidate_error = validate_registry_structure(registry)
    if candidate_error is not None:
        raise ValueError(f"Refusing to publish invalid registry ({candidate_error})")
    count = len(registry["reviews"])
    prev_reviews: Optional[Dict[str, Any]] = None
    if previous is not None:
        error = validate_registry_structure(previous)
        if error is not None:
            if not (allow_shrink and allow_degradation):
                raise ValueError(f"Existing baseline is invalid ({error})")
        else:
            prev_reviews = previous["reviews"]
    before = len(prev_reviews) if prev_reviews is not None else 0
    if not allow_shrink and count * 5 < before * 4:
        raise ValueError(f"Refusing to publish {count} reviews (previously {before})")
    if prev_reviews is not None and not allow_degradation:
        reasons = _detect_degradation(registry["reviews"], prev_reviews, audit)
        if reasons:
            raise ValueError(
                "Refusing to publish degraded registry (possible token or org-visibility loss): "
                + "; ".join(reasons)
            )
    return (
        previous is None
        or prev_reviews is None
        or not semantically_equal(registry, previous)
        or _provenance_changed(registry, prev_reviews)
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="Generate NeurodeskEDU reviews registry.")
    parser.add_argument("--reviews-repo",
                        default=os.environ.get("ND_REVIEWS_REPO", "neurodesk/neurodeskedu-reviews"))
    parser.add_argument("--out",
                        default=os.environ.get("ND_REVIEWS_OUT", "books/_static/reviews.json"))
    parser.add_argument("--fixture", default=None,
                        help="Load issues from this JSON file instead of the GitHub API.")
    parser.add_argument("--repo-dir", type=Path, default=os.environ.get("ND_REPO_DIR"),
                        help="Checkout for path resolution, current hashes and drift checks.")
    parser.add_argument("--audit", action="store_true",
                        help="Report exclusions, path issues and review drift without changing badges.")
    parser.add_argument("--guard-update", action="store_true",
                        help="Reject empty or >20%% smaller registries and preserve unchanged output.")
    parser.add_argument("--allow-shrink", action="store_true",
                        help="Allow >20%% drops when used with --guard-update (e.g. intentional bulk close).")
    parser.add_argument("--allow-degradation", action="store_true",
                        help="Allow publishing when previously trusted reviews drop as untrusted or lose trusted metadata.")
    parser.add_argument("--allow-unauthenticated", action="store_true",
                        help="Allow unauthenticated GitHub API reads when GITHUB_TOKEN/GH_TOKEN is unset (local use).")
    args = parser.parse_args(argv)

    token = next(
        (v.strip() for v in (os.environ.get("GITHUB_TOKEN"), os.environ.get("GH_TOKEN")) if v and v.strip()),
        None,
    )

    if args.fixture:
        issues = load_issues_from_fixture(args.fixture)
    else:
        if not token and args.allow_unauthenticated:
            print(
                f"Warning: fetching {args.reviews_repo} without a GitHub token; "
                "private org membership will appear as author_association=NONE.",
                file=sys.stderr,
            )
        issues = load_issues_from_github(
            args.reviews_repo,
            token,
            require_auth=not args.allow_unauthenticated,
        )

    audit = IssueAudit()
    registry = build_registry(issues, args.reviews_repo, args.repo_dir, audit)
    if args.repo_dir:
        apply_staleness(registry, args.repo_dir)
    if args.audit:
        _print_audit(audit_registry(registry, args.repo_dir, audit))
        if audit.stripped_metadata:
            stripped = ",".join(f"#{n}" for n in sorted(audit.stripped_metadata))
            print(
                f"::warning::Review audit ignored trusted metadata on untrusted issue(s): {stripped}",
                file=sys.stderr,
            )

    if args.guard_update:
        output = Path(args.out)
        previous = _load_guarded_baseline(
            output,
            allow_corrupt_baseline=(args.allow_shrink and args.allow_degradation),
        )
        if not should_update(
            registry,
            previous,
            allow_shrink=args.allow_shrink,
            audit=audit,
            allow_degradation=args.allow_degradation,
        ):
            print("No semantic changes to reviews.json — skipping commit")
            return 0

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(registry, f, indent=2, sort_keys=False)
        f.write("\n")

    print(f"Wrote {args.out} — {len(registry['reviews'])} review(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
