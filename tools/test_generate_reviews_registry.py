"""Offline tests for the review registry generator and its publication guard."""

import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import generate_reviews_registry as registry


REPO = "org/reviews"


def issue(number, label="reviewed", *, review_id=None, path="source.ipynb",
          association="MEMBER", state="open", extra=""):
    return {
        "number": number,
        "author_association": association,
        "state": state,
        "labels": [{"name": label}],
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "body": (f"<!-- nd-review\nreview_id: {review_id or f'review-{number}'}\n"
                 f"source_path: {path}\n{extra}\n-->"),
    }


def notebook(review_id, code="x = 1\n", text="About"):
    return json.dumps({
        "metadata": {"nd_review_id": review_id},
        "cells": [
            {"cell_type": "code", "source": code, "outputs": [], "execution_count": 1},
            {"cell_type": "markdown", "source": text},
        ],
    })


def response(items, links=""):
    result = io.BytesIO(json.dumps(items).encode())
    result.headers = {"Link": links}
    return result


class GitHubTests(unittest.TestCase):
    @patch("urllib.request.urlopen")
    def test_follows_next_only_and_omits_pull_requests(self, get):
        first = f"https://api.github.com/repos/{REPO}/issues?state=all&per_page=100&direction=asc"
        second, third = (first + f"&page={n}" for n in (2, 3))
        rows = [{"number": n} for n in range(213)]
        for n in (0, 105, 212):
            rows[n]["pull_request"] = {}
        get.side_effect = [
            response(rows[:100], f'<{third}>; rel="last", <{second}>; rel="next"'),
            response(rows[100:200], f'<{third}>; rel="next", <{first}>; rel="prev"'),
            response(rows[200:], f'<{second}>; rel="prev"'),
        ]
        actual = registry.load_issues_from_github(REPO, "unit-test")
        self.assertEqual(actual, [row for row in rows if "pull_request" not in row])
        requests = [call.args[0] for call in get.call_args_list]
        self.assertEqual([req.full_url for req in requests], [first, second, third])
        for req in requests:
            self.assertEqual(req.get_header("Authorization"), "Bearer unit-test")

    @patch("urllib.request.urlopen")
    def test_never_returns_partial_results_on_failure(self, get):
        for error in (urllib.error.URLError("offline"),
                      urllib.error.HTTPError("url", 403, "denied", {}, None)):
            with self.subTest(error=error):
                get.side_effect = [response([issue(1)], '<?page=2>; rel="next"'), error]
                with self.assertRaises(type(error)):
                    registry.load_issues_from_github(REPO, None)

    @patch("urllib.request.urlopen")
    def test_rejects_unexpected_response_and_cross_host_link(self, get):
        for page in (response({"items": []}), response([], '<https://other.test/>; rel="next"')):
            get.return_value = page
            with self.assertRaises(ValueError):
                registry.load_issues_from_github(REPO, "unit-test")
        self.assertEqual(get.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_retries_unauthenticated_when_token_is_rejected_on_first_page(self, get):
        get.side_effect = [
            urllib.error.HTTPError("url", 401, "unauthorized", {}, None),
            response([issue(1)]),
        ]
        actual = registry.load_issues_from_github(REPO, "revoked-token")
        self.assertEqual(len(actual), 1)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].args[0].get_header("Authorization"), "Bearer revoked-token")
        self.assertIsNone(get.call_args_list[1].args[0].get_header("Authorization"))

    @patch.object(registry, "MAX_PAGES", 2)
    @patch("urllib.request.urlopen")
    def test_pagination_cap_fails_closed(self, get):
        get.side_effect = lambda *a, **kw: response([], '<?page=2>; rel="next"')
        with self.assertRaises(RuntimeError):
            registry.load_issues_from_github(REPO, None)
        self.assertEqual(get.call_count, 2)


class RegistryTests(unittest.TestCase):
    def test_author_association_is_required_and_pull_requests_are_excluded(self):
        roles = ["OWNER", "MEMBER", "COLLABORATOR", "NONE", "CONTRIBUTOR"]
        issues = [issue(n, label="review:queued", association=role) for n, role in enumerate(roles, 1)]
        missing = issue(6, label="review:queued")
        del missing["author_association"]
        # Private org members (association NONE without org-scoped token) stay accepted
        # once an editor applies a collaborator-only lifecycle label.
        blessed = [
            issue(8, label="reviewed", association="NONE"),
            issue(9, label="review:in-progress", association="NONE"),
            issue(10, label="review:stale", association="NONE"),
        ]
        # Non-review meta-issues without an nd-review block are silently ignored, not flagged untrusted.
        meta = {"number": 46, "author_association": "NONE", "state": "closed",
                "labels": [], "html_url": f"https://github.com/{REPO}/issues/46", "body": "meta"}
        audit = registry.IssueAudit()
        result = registry.build_registry(
            issues + [missing, dict(issue(7), pull_request={}), *blessed, meta],
            REPO, audit=audit,
        )
        self.assertEqual(
            list(result["reviews"]),
            ["review-1", "review-10", "review-2", "review-3", "review-8", "review-9"],
        )
        self.assertEqual(audit.untrusted, [4, 5, 6])

    def test_closed_reviews_keep_only_reviewed_and_stale(self):
        rows = [issue(n, label, state="CLOSED") for n, label in [
            (56, "review:in-progress"), (49, "review:queued"), (1, "other"),
            (2, "reviewed"), (3, "review:accepted"), (4, "review:stale"),
        ]]
        audit = registry.IssueAudit()
        reviews = registry.build_registry(rows, REPO, audit=audit)["reviews"]
        self.assertEqual({key: value["state"] for key, value in reviews.items()},
                         {"review-2": "reviewed", "review-3": "reviewed", "review-4": "stale"})
        self.assertEqual(audit.closed_unreviewed, [56, 49, 1])

    def test_paths_are_strict_and_invalid_values_are_dropped(self):
        for path in ("a+b/@test_(1).ipynb", "a..b.ipynb", ".file.md", "ok/file.md"):
            with self.subTest(path=path):
                entry = registry.build_registry([issue(1, path=path)], REPO)["reviews"]["review-1"]
                self.assertEqual(entry["source_path"], path)
        for path in ("", "/abs.ipynb", "-flag.ipynb", "../escape.ipynb", "a//b.ipynb",
                     "./a.ipynb", "a/../b.md", "a/./b.md", "notes.txt", "a.IPYNB",
                     "a b.md", "a\\b.md", "x$().md", "x;echo.md", "a'quote.md",
                     "x<script>.md", "x%2f.md", "a|b.md", "C:/drive.md"):
            with self.subTest(path=path):
                audit = registry.IssueAudit()
                result = registry.build_registry([issue(1, path=path)], REPO, audit=audit)
                self.assertNotIn("source_path", result["reviews"]["review-1"])
                self.assertEqual(audit.invalid_paths, [1])

    def test_identifier_and_doi_validation(self):
        for bad in ("short", "x" * 129, "space here", "<script>", "example/123"):
            self.assertFalse(registry.build_registry([issue(1, review_id=bad)], REPO)["reviews"])
        valid_doi = "https://doi.org/10.5281/zenodo.12345"
        for url, expected in (
            (valid_doi, valid_doi),
            ("https://doi.org/not-a-doi", None),
            ("http://doi.org/10.5281/zenodo.12345", None),
            ("https://example.org/10.5281/zenodo.12345", None),
            ("javascript:alert(1)", None),
            ("//bad", None),
        ):
            with self.subTest(url=url):
                row = issue(1, extra=f"doi_url: {url}")
                entry = registry.build_registry([row], REPO)["reviews"]["review-1"]
                self.assertEqual(entry.get("doi_url"), expected)

    def test_untrusted_post_label_body_edits_cannot_spoof_fields_or_hijack_trusted_review(self):
        tampered = {
            **issue(
                99,
                label="reviewed",
                review_id="review-blessed",
                path="examples/spoofed.ipynb",
                association="NONE",
                extra=(
                    "doi_url: https://doi.org/10.5281/zenodo.99999\n"
                    "reviewers: @fake-reviewer\n"
                    "reviewed_at: 2026-01-01\n"
                    "review_commit_sha: deadbeef"
                ),
            ),
            "assignees": [{"login": "real-assignee"}],
        }
        hijack = issue(100, label="reviewed", review_id="review-trusted", association="NONE")
        trusted_queued = issue(10, label="review:queued", review_id="review-trusted", association="MEMBER")
        for order in ([tampered, hijack, trusted_queued], [trusted_queued, hijack, tampered]):
            reviews = registry.build_registry(order, REPO)["reviews"]
            blessed_entry = reviews["review-blessed"]
            self.assertEqual(blessed_entry["state"], "reviewed")
            self.assertNotIn("doi_url", blessed_entry)
            self.assertNotIn("source_path", blessed_entry)
            self.assertNotIn("reviewed_at", blessed_entry)
            self.assertNotIn("review_commit_sha", blessed_entry)
            self.assertEqual(blessed_entry["reviewers"], ["real-assignee"])
            # Trusted issue wins over untrusted issue even when untrusted has a higher-precedence label.
            self.assertEqual(reviews["review-trusted"]["state"], "queued")
            self.assertEqual(reviews["review-trusted"]["review_issue_url"], trusted_queued["html_url"])

    def test_duplicate_winners_and_key_order_are_independent_of_api_order(self):
        rows = [issue(50, "review:queued", review_id="review-z"),
                issue(2, review_id="review-z"), issue(3, review_id="review-z"),
                issue(99, review_id="review-z", association="NONE"),
                issue(4, review_id="review-a"), issue(1, "review:stale", review_id="review-a")]
        for order in (rows, rows[::-1]):
            reviews = registry.build_registry(order, REPO)["reviews"]
            self.assertEqual(list(reviews), ["review-a", "review-z"])
            self.assertEqual(reviews["review-a"]["state"], "stale")
            self.assertEqual(reviews["review-z"]["review_issue_url"], issue(3)["html_url"])


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.books = self.root / "books"
        self.books.mkdir()
        self.audit = registry.IssueAudit()

    def write(self, path, text):
        target = self.books / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def build(self, *rows):
        return registry.build_registry(list(rows), REPO, self.root, self.audit)

    def test_resolved_paths_must_remain_strictly_inside_books(self):
        # Simulate a symlink even on Windows runners without symlink privileges.
        self.write("link.md", "---\nnd_review_id: review-1\n---")
        resolve = Path.resolve
        for destination in (self.books, self.root / "outside.md"):
            def resolve_link(path):
                return resolve(destination if path == self.books / "link.md" else path)

            with patch.object(Path, "resolve", resolve_link), patch.object(Path, "read_text") as read:
                result = self.build(issue(1, path="link.md", extra="review_sha: abcdef0"))
                registry.apply_staleness(result, self.root)
                registry.audit_registry(result, self.root, self.audit)
                self.assertNotIn("source_path", result["reviews"]["review-1"])
                read.assert_not_called()

    def test_markdown_frontmatter_and_duplicate_ids(self):
        self.write("new/doc.md", "---\ntitle: Example\nnd_review_id: 'review-1' # ok\n---\n")
        self.write("body.md", "---\ntitle: Body\n---\nnd_review_id: review-1\n")
        # Build artifacts and checkpoints under books/ must be ignored so local runs don't report fake duplicates.
        self.write("_build/myst-source/new/doc.md", "---\nnd_review_id: 'review-1'\n---\n")
        self.write(".ipynb_checkpoints/copy.ipynb", notebook("review-1"))
        self.write("first.md", "---\nnd_review_id: review-2\n---\n")
        self.write("second.ipynb", notebook("review-2"))
        self.write("no-path/doc.md", "---\nnd_review_id: review-4\n---\n")
        self.write("blessed/doc.md", "---\nnd_review_id: review-5\n---\n")
        omitted_path = {
            **issue(4),
            "body": "<!-- nd-review\nreview_id: review-4\n-->",
        }
        blessed_untrusted = issue(5, label="reviewed", path="spoofed.md", association="NONE")
        reviews = self.build(
            issue(1, path="old.md"),
            issue(2, path="first.md"),
            issue(3, review_id="review-1", path="../bad.md"),
            omitted_path,
            blessed_untrusted,
        )["reviews"]
        self.assertEqual(reviews["review-1"]["source_path"], "new/doc.md")
        self.assertEqual(reviews["review-2"]["source_path"], "first.md")
        self.assertEqual(reviews["review-4"]["source_path"], "no-path/doc.md")
        self.assertEqual(reviews["review-5"]["source_path"], "blessed/doc.md")
        self.assertEqual(self.audit.duplicate_ids, {"review-2": ["first.md", "second.ipynb"]})
        self.assertEqual(self.audit.moved, {1: ("old.md", "new/doc.md")})
        self.assertEqual(self.audit.invalid_paths, [3])

    @patch("subprocess.check_output")
    def test_audit_reports_moves_orphans_exclusions_and_drift_without_mutation(self, show):
        self.write("new/file.ipynb", notebook("review-37"))
        self.write("same.ipynb", notebook("review-38"))
        sha = "a" * 40
        result = self.build(
            issue(37, path="old.ipynb", extra=f"review_commit_sha: {sha}"),
            issue(38, path="same.ipynb", extra=f"review_commit_sha: {sha}"),
            issue(53, "other", path="orphan.md"), issue(56, "review:in-progress", state="closed"),
            issue(4, "review:queued", association="NONE"), issue(5, path="../bad.md"),
        )
        moved = result["reviews"]["review-37"]
        moved["review_content_hash"] = "old"
        self.assertEqual(registry.apply_staleness(result, self.root), 0)
        self.assertEqual(moved["state"], "reviewed")
        self.assertEqual(moved["source_path"], "new/file.ipynb")
        self.assertRegex(moved["review_content_hash"], "^[0-9a-f]{64}$")
        original = deepcopy(result)
        same = json.loads(notebook("other-id", code=["x = ", "1\r\n"]))
        same["cells"][0].update(outputs=["old"], execution_count=42)
        show.side_effect = [notebook("review-37", text="Earlier").encode(), json.dumps(same).encode()]
        report = registry.audit_registry(result, self.root, self.audit)
        self.assertEqual(result, original)
        self.assertEqual(show.call_args_list[0].args[0], ["git", "show", f"{sha}:books/new/file.ipynb"])
        self.assertEqual(report["moved"], {37: ("old.ipynb", "new/file.ipynb")})
        self.assertEqual(report["orphans"], {53: "orphan.md"})
        self.assertEqual(report["closed_unreviewed"], [56])
        self.assertEqual(report["untrusted"], [4])
        self.assertEqual(report["invalid_paths"], [5])
        self.assertEqual(report["drifted"], ["review-37"])
        self.assertEqual(report["unchanged"], ["review-38"])

    @patch("subprocess.check_output")
    def test_unavailable_history_and_invalid_sha(self, show):
        self.write("source.ipynb", notebook("review-1"))
        result = self.build(issue(1, extra="review_commit_sha: 123abcd"))
        for error in (FileNotFoundError(), subprocess.CalledProcessError(128, "git")):
            show.side_effect = error
            report = registry.audit_registry(result, self.root, self.audit)
            self.assertEqual(report["unavailable"], ["review-1"])
        show.reset_mock()
        result["reviews"]["review-1"]["review_commit_sha"] = "--help"
        self.assertEqual(registry.audit_registry(result, self.root, self.audit)["unavailable"],
                         ["review-1"])
        show.assert_not_called()

    def test_guarded_fixture_cli_keeps_original_bytes_and_rejects_empty_result(self):
        fixture, out = self.root / "fixture.json", self.root / "reviews.json"
        fixture.write_text(json.dumps({"items": [issue(1)]}), encoding="utf-8")
        args = ["--fixture", str(fixture), "--out", str(out), "--reviews-repo", REPO,
                "--repo-dir", str(self.root), "--audit", "--guard-update"]
        with redirect_stdout(io.StringIO()) as log:
            self.assertEqual(registry.main(args), 0)
            original = json.loads(out.read_bytes())
            self.assertEqual(original["source"], {"type": "github-issues", "repo": REPO})
            original["generated_at"] = "earlier"
            previous = json.dumps(original).encode()
            out.write_bytes(previous)
            self.assertEqual(registry.main(args), 0)
            self.assertIn("No semantic changes to reviews.json — skipping commit", log.getvalue())
            self.assertEqual(out.read_bytes(), previous)
            fixture.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                registry.main(args)
            self.assertEqual(out.read_bytes(), previous)
            # Corrupted previous file with non-dict reviews must not crash --guard-update.
            out.write_text(json.dumps({"version": 2, "source": {}, "reviews": None}), encoding="utf-8")
            fixture.write_text(json.dumps({"items": [issue(1)]}), encoding="utf-8")
            self.assertEqual(registry.main(args), 0)
            self.assertIn("review-1", json.loads(out.read_text(encoding="utf-8"))["reviews"])

    def test_notebook_frontmatter_review_id_is_resolved(self):
        self.write("frontmatter/moved.ipynb", json.dumps({
            "metadata": {"nd_review_id": "fallback-id"},
            "cells": [{"cell_type": "markdown", "source": ["---\n", "nd_review_id: review-10\n", "---\n", "# Title\n"]}],
        }))
        reviews = self.build(issue(10, path="old.ipynb"))["reviews"]
        self.assertEqual(reviews["review-10"]["source_path"], "frontmatter/moved.ipynb")
        self.assertEqual(self.audit.moved, {10: ("old.ipynb", "frontmatter/moved.ipynb")})


class PublicationTests(unittest.TestCase):
    def test_only_semantic_changes_trigger_update(self):
        old = registry.build_registry([issue(1), issue(2)], REPO)
        old["reviews"]["review-1"]["review_content_hash"] = "aaa"
        new = dict(old, generated_at="later", reviews={
            "review-2": dict(old["reviews"]["review-2"]),
            "review-1": dict(old["reviews"]["review-1"], review_content_hash="bbb"),
        })
        self.assertTrue(registry.semantically_equal(old, new))
        for key, value in (("version", 3), ("source", {}), ("reviews", {"review-1": {}})):
            self.assertFalse(registry.semantically_equal(old, dict(new, **{key: value})))

    def test_guard_accepts_exactly_twenty_percent_and_rejects_larger_losses(self):
        def build(count):
            return registry.build_registry([issue(n) for n in range(count)], REPO)

        self.assertTrue(registry.should_update(build(4), build(5)))
        self.assertTrue(registry.should_update(build(1), None))
        self.assertTrue(registry.should_update(build(1), {"version": 2, "source": {}, "reviews": None}))
        self.assertTrue(registry.should_update(build(1), build(5), allow_shrink=True))
        for current, old in [(4, 6), (47, 59), (0, 1)]:
            with self.assertRaises(ValueError):
                registry.should_update(build(current), build(old))
        with self.assertRaises(ValueError):
            registry.should_update(build(0), build(1), allow_shrink=True)


if __name__ == "__main__":
    unittest.main()
