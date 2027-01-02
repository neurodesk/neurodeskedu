"""Offline tests for the review registry generator and its publication guard."""

import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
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
    def test_fails_closed_when_token_is_rejected_on_first_page(self, get):
        for code in (401, 403):
            with self.subTest(code=code):
                get.reset_mock()
                get.side_effect = [
                    urllib.error.HTTPError("url", code, "denied", {}, None),
                    response([issue(1)]),
                ]
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(urllib.error.HTTPError):
                    registry.load_issues_from_github(REPO, "revoked-token")
                self.assertEqual(get.call_count, 1)
                self.assertEqual(get.call_args_list[0].args[0].get_header("Authorization"), "Bearer revoked-token")
                self.assertIn(f"HTTP {code}", err.getvalue())

    @patch("urllib.request.urlopen")
    def test_fails_closed_when_token_is_rejected_on_later_page(self, get):
        for code in (401, 403):
            with self.subTest(code=code):
                get.reset_mock()
                get.side_effect = [
                    response([issue(1)], '<?page=2>; rel="next"'),
                    urllib.error.HTTPError("url", code, "denied", {}, None),
                ]
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(urllib.error.HTTPError):
                    registry.load_issues_from_github(REPO, "unit-test")
                self.assertEqual(get.call_count, 2)
                self.assertIn(f"HTTP {code}", err.getvalue())

    @patch("urllib.request.urlopen")
    def test_require_auth_rejects_missing_or_blank_token(self, get):
        for bad_token in (None, "", "   "):
            with self.subTest(token=bad_token):
                with self.assertRaises(RuntimeError):
                    registry.load_issues_from_github(REPO, bad_token, require_auth=True)
        get.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_cli_requires_auth_by_default_and_supports_allow_unauthenticated(self, get):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "reviews.json"
            with patch.dict(os.environ, {"GITHUB_TOKEN": "", "GH_TOKEN": "   "}, clear=False):
                with self.assertRaises(RuntimeError):
                    registry.main(["--reviews-repo", REPO, "--out", str(out)])
                get.assert_not_called()

                get.return_value = response([issue(1)])
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    self.assertEqual(
                        registry.main(["--reviews-repo", REPO, "--out", str(out), "--allow-unauthenticated"]),
                        0,
                    )
                self.assertIn("author_association=NONE", err.getvalue())
                self.assertIsNone(get.call_args_list[0].args[0].get_header("Authorization"))

            # Even with --allow-unauthenticated, an explicitly provided rejected token must fail closed.
            get.reset_mock()
            get.side_effect = urllib.error.HTTPError("url", 401, "unauthorized", {}, None)
            with patch.dict(os.environ, {"GITHUB_TOKEN": "bad-token", "GH_TOKEN": ""}, clear=False):
                with redirect_stderr(io.StringIO()), self.assertRaises(urllib.error.HTTPError):
                    registry.main(["--reviews-repo", REPO, "--out", str(out), "--allow-unauthenticated"])
                self.assertEqual(get.call_count, 1)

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
            (56, "review:in-progress"), (49, "review:queued"), (52, "tutorial-review:queued"),
            (1, "other"), (2, "reviewed"), (3, "review:accepted"), (4, "review:stale"),
        ]]
        audit = registry.IssueAudit()
        reviews = registry.build_registry(rows, REPO, audit=audit)["reviews"]
        self.assertEqual({key: value["state"] for key, value in reviews.items()},
                         {"review-2": "reviewed", "review-3": "reviewed", "review-4": "stale"})
        self.assertEqual(audit.closed_unreviewed, [56, 49, 52, 1])

    def test_tutorial_review_queued_maps_to_queued_with_same_guards(self):
        trusted_open = issue(52, label="tutorial-review:queued", path="tutorials/about_neurodesk/accessing_neurodesk_tools.ipynb")
        mixed_case = issue(54, label="Tutorial-Review:Queued", path="tutorials/phase_processing/unwrapping.ipynb")
        untrusted = issue(55, label="tutorial-review:queued", association="NONE")
        upgraded = {
            **issue(57, label="tutorial-review:queued"),
            "labels": [{"name": "tutorial-review:queued"}, {"name": "review:in-progress"}],
        }
        accepted = {
            **issue(58, label="tutorial-review:queued"),
            "labels": [{"name": "tutorial-review:queued"}, {"name": "reviewed"}],
        }
        audit = registry.IssueAudit()
        reviews = registry.build_registry(
            [trusted_open, mixed_case, untrusted, upgraded, accepted], REPO, audit=audit
        )["reviews"]
        self.assertEqual(
            {key: value["state"] for key, value in reviews.items()},
            {
                "review-52": "queued",
                "review-54": "queued",
                "review-57": "in-progress",
                "review-58": "reviewed",
            },
        )
        self.assertEqual(audit.untrusted, [55])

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

    def test_audit_records_stripped_metadata_for_untrusted_winner_only(self):
        untrusted_winner = issue(
            56,
            label="reviewed",
            review_id="review-56",
            association="NONE",
            extra="reviewed_at: 2026-12-18\nreview_commit_sha: abcdef1234",
        )
        trusted_winner = issue(10, label="reviewed", review_id="review-10", association="MEMBER")
        losing_untrusted = issue(
            99,
            label="reviewed",
            review_id="review-10",
            association="NONE",
            extra="reviewed_at: 2026-01-01\nreview_commit_sha: deadbeef",
        )
        audit = registry.IssueAudit()
        result = registry.build_registry([untrusted_winner, trusted_winner, losing_untrusted], REPO, audit=audit)
        self.assertEqual(audit.stripped_metadata, [56])
        self.assertEqual(audit.untrusted_winners, {"review-56": 56})
        self.assertFalse(result["reviews"]["review-56"]["author_trusted"])
        self.assertTrue(result["reviews"]["review-10"]["author_trusted"])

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
            # Corrupt, empty, or structurally invalid baselines (including invalid individual entries)
            # must fail closed under --guard-update unless both overrides are explicitly passed.
            fixture.write_text(json.dumps({"items": [issue(1)]}), encoding="utf-8")
            bad_payloads = (
                b"",
                b"{bad json",
                json.dumps({"version": 2, "source": {}, "reviews": None}).encode(),
                json.dumps({"version": 2, "source": {}, "reviews": {}}).encode(),
                json.dumps({"version": 2, "source": {}, "reviews": {"review-1": None}}).encode(),
                json.dumps({"version": 2, "source": {}, "reviews": {"review-1": {"state": "reviewed", "review_issue_url": "https://github.com/org/reviews/issues/1", "author_trusted": None}}}).encode(),
                json.dumps({"version": 2, "source": {}, "reviews": {"review-1": {"state": "bogus", "review_issue_url": "https://github.com/org/reviews/issues/1"}}}).encode(),
                json.dumps({"version": 2, "source": {}, "reviews": {"review-1": {"state": ["reviewed"], "review_issue_url": "https://github.com/org/reviews/issues/1"}}}).encode(),
            )
            for bad_payload in bad_payloads:
                out.write_bytes(bad_payload)
                with self.assertRaises(ValueError):
                    registry.main(args)
                self.assertEqual(out.read_bytes(), bad_payload)
                with self.assertRaises(ValueError):
                    registry.main([*args, "--allow-shrink"])
                with self.assertRaises(ValueError):
                    registry.main([*args, "--allow-degradation"])
                self.assertEqual(out.read_bytes(), bad_payload)
            self.assertEqual(registry.main([*args, "--allow-shrink", "--allow-degradation"]), 0)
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
            "review-1": dict(old["reviews"]["review-1"], review_content_hash="bbb", author_trusted=False),
        })
        self.assertTrue(registry.semantically_equal(old, new))
        # Even though author_trusted is non-semantic for badge deploys, losing trust still fails should_update,
        # and explicit allow_degradation persists the updated provenance so subsequent runs stay clean.
        with self.assertRaises(ValueError):
            registry.should_update(new, old)
        self.assertTrue(registry.should_update(new, old, allow_degradation=True))
        legacy = deepcopy(old)
        for entry in legacy["reviews"].values():
            entry.pop("author_trusted", None)
        self.assertFalse(registry.should_update(legacy, deepcopy(legacy)))
        self.assertTrue(registry.should_update(old, legacy))
        for key, value in (("version", 3), ("source", {}), ("reviews", {"review-1": {}})):
            self.assertFalse(registry.semantically_equal(old, dict(new, **{key: value})))

    def test_guard_accepts_exactly_twenty_percent_and_rejects_larger_losses(self):
        def build(count):
            return registry.build_registry([issue(n) for n in range(count)], REPO)

        self.assertTrue(registry.should_update(build(4), build(5)))
        self.assertTrue(registry.should_update(build(1), None))
        for invalid in (
            {"version": 2, "source": {}, "reviews": None},
            {"version": 2, "source": {}, "reviews": {}},
            {"version": 2, "source": {}, "reviews": {"review-1": None}},
            {"version": 2, "source": {}, "reviews": {"review-1": {"state": "reviewed", "review_issue_url": "https://example.org/1", "author_trusted": None}}},
            {"version": 2, "source": {}, "reviews": {"review-1": {"state": "reviewed", "review_issue_url": ""}}},
            {"version": 2, "source": {}, "reviews": {"review-1": {"state": ["reviewed"], "review_issue_url": "https://example.org/1"}}},
        ):
            with self.assertRaises(ValueError):
                registry.should_update(build(1), invalid)
            self.assertTrue(registry.should_update(build(1), invalid, allow_shrink=True, allow_degradation=True))
        # Structurally invalid candidate registries must always be refused, even with overrides.
        bad_candidate = build(1)
        bad_candidate["reviews"]["review-0"]["review_issue_url"] = None
        with self.assertRaises(ValueError):
            registry.should_update(bad_candidate, None, allow_shrink=True, allow_degradation=True)
        self.assertTrue(registry.should_update(build(1), build(5), allow_shrink=True))
        for current, old in [(4, 6), (47, 59), (0, 1)]:
            with self.assertRaises(ValueError):
                registry.should_update(build(current), build(old))
        with self.assertRaises(ValueError):
            registry.should_update(build(0), build(1), allow_shrink=True)

    def test_guard_refuses_previously_published_issue_dropped_as_untrusted(self):
        # 10 -> 8 passes the 20% shrink guard, mirroring the live 59 -> 57 regression.
        baseline_issues = [issue(n, label="reviewed") for n in range(1, 9)] + [
            issue(57, label="tutorial-review:queued"),
            issue(63, label="review:queued"),
        ]
        previous = registry.build_registry(baseline_issues, REPO)

        degraded_issues = [issue(n, label="reviewed") for n in range(1, 9)] + [
            issue(57, label="tutorial-review:queued", association="NONE"),
            issue(63, label="review:queued", association="NONE"),
        ]
        audit = registry.IssueAudit()
        degraded = registry.build_registry(degraded_issues, REPO, audit=audit)
        self.assertEqual(len(degraded["reviews"]), 8)

        with self.assertRaisesRegex(ValueError, r"#57.*#63|#63.*#57"):
            registry.should_update(degraded, previous, audit=audit)
        # allow_shrink alone must not bypass auth-degradation protection.
        with self.assertRaises(ValueError):
            registry.should_update(degraded, previous, allow_shrink=True, audit=audit)

    def test_guard_accepts_unreviewed_to_queued_upgrade_with_unchanged_trust(self):
        current = registry.build_registry([issue(57, label="tutorial-review:queued")], REPO)
        previous = deepcopy(current)
        previous["reviews"]["review-57"]["state"] = "unreviewed"
        self.assertEqual(current["reviews"]["review-57"]["state"], "queued")
        self.assertFalse(registry.semantically_equal(current, previous))
        self.assertTrue(registry.should_update(current, previous))
        self.assertTrue(registry.should_update(degraded, previous, audit=audit, allow_degradation=True))

    def test_guard_allows_legitimate_close_even_with_external_spam_collision(self):
        baseline_issues = [issue(n, label="reviewed") for n in range(1, 6)] + [
            issue(53, label="tutorial-review:queued"),
        ]
        previous = registry.build_registry(baseline_issues, REPO)

        updated_issues = [issue(n, label="reviewed") for n in range(1, 6)] + [
            issue(53, label="tutorial-review:queued", state="closed"),
            issue(999, label="review:queued", review_id="review-53", association="NONE"),
        ]
        audit = registry.IssueAudit()
        updated = registry.build_registry(updated_issues, REPO, audit=audit)
        self.assertTrue(registry.should_update(updated, previous, audit=audit))

    def test_guard_refuses_trusted_metadata_stripping_on_surviving_entries(self):
        meta = "reviewed_at: 2026-12-18\nreview_commit_sha: abcdef1234567"
        previous = registry.build_registry([
            issue(1, label="reviewed", extra=meta),
            issue(56, label="reviewed", extra=meta),
        ], REPO)

        audit = registry.IssueAudit()
        degraded = registry.build_registry([
            issue(1, label="reviewed", extra=meta),
            issue(56, label="reviewed", association="NONE", extra=meta),
        ], REPO, audit=audit)

        with self.assertRaisesRegex(ValueError, r"#56 lost reviewed_at, review_commit_sha"):
            registry.should_update(degraded, previous, audit=audit)
        # Standalone should_update without audit still catches degradation, including legacy baselines
        # that predate author_trusted.
        legacy_prev = deepcopy(previous)
        legacy_degraded = deepcopy(degraded)
        for entry in legacy_prev["reviews"].values():
            entry.pop("author_trusted", None)
        for entry in legacy_degraded["reviews"].values():
            entry.pop("author_trusted", None)
        with self.assertRaises(ValueError):
            registry.should_update(degraded, previous)
        with self.assertRaises(ValueError):
            registry.should_update(degraded, legacy_prev, audit=audit)
        with self.assertRaises(ValueError):
            registry.should_update(legacy_degraded, legacy_prev)
        with self.assertRaises(ValueError):
            registry.should_update(degraded, previous, allow_shrink=True, audit=audit)
        self.assertTrue(registry.should_update(degraded, previous, audit=audit, allow_degradation=True))

    def test_guard_catches_duplicate_uuid_replacement_and_in_progress_to_reviewed_degradation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            books = root / "books"
            books.mkdir()
            (books / "a.ipynb").write_text(notebook("review-dup"), encoding="utf-8")
            (books / "b.ipynb").write_text(notebook("review-62"), encoding="utf-8")

            # Duplicate UUID: previously trusted queued #10 replaced by external blessed #100
            # (or by a lower-priority trusted duplicate #20) when #10 loses author_association.
            trusted_10 = issue(10, label="review:queued", review_id="review-dup", path="a.ipynb")
            external_100 = issue(100, label="reviewed", review_id="review-dup", path="a.ipynb", association="NONE")
            trusted_20 = issue(20, label="review:queued", review_id="review-dup", path="a.ipynb")
            prev_ext_dup = registry.build_registry([trusted_10, external_100], REPO, root)
            self.assertEqual(prev_ext_dup["reviews"]["review-dup"]["review_issue_url"], trusted_10["html_url"])

            degraded_10 = issue(10, label="review:queued", review_id="review-dup", path="a.ipynb", association="NONE")
            audit_ext = registry.IssueAudit()
            cur_ext_dup = registry.build_registry([degraded_10, external_100], REPO, root, audit_ext)
            self.assertEqual(cur_ext_dup["reviews"]["review-dup"]["review_issue_url"], external_100["html_url"])
            with self.assertRaisesRegex(ValueError, r"#10"):
                registry.should_update(cur_ext_dup, prev_ext_dup, audit=audit_ext)

            prev_trusted_dup = registry.build_registry([
                issue(10, label="reviewed", review_id="review-dup", path="a.ipynb"),
                trusted_20,
            ], REPO, root)
            audit_trusted = registry.IssueAudit()
            cur_trusted_dup = registry.build_registry([
                issue(10, label="reviewed", review_id="review-dup", path="a.ipynb", association="NONE"),
                trusted_20,
            ], REPO, root, audit_trusted)
            self.assertEqual(cur_trusted_dup["reviews"]["review-dup"]["review_issue_url"], trusted_20["html_url"])
            with self.assertRaisesRegex(ValueError, r"#10"):
                registry.should_update(cur_trusted_dup, prev_trusted_dup, audit=audit_trusted)

            # Previously trusted in-progress #62 (no SHA/date yet) transitioning to reviewed under
            # degraded auth must be refused even with resolved source_path.
            prev_62 = registry.build_registry([
                issue(1, label="reviewed"),
                {**issue(62, label="review:in-progress", review_id="review-62", path="b.ipynb"), "assignees": [{"login": "rev"}]},
            ], REPO, root)
            audit_62 = registry.IssueAudit()
            degraded_62 = registry.build_registry([
                issue(1, label="reviewed"),
                {
                    **issue(
                        62,
                        label="reviewed",
                        review_id="review-62",
                        path="b.ipynb",
                        association="NONE",
                        extra="reviewed_at: 2026-12-23\nreview_commit_sha: abcdef1234",
                    ),
                    "assignees": [{"login": "rev"}],
                },
            ], REPO, root, audit_62)
            with self.assertRaisesRegex(ValueError, r"#62"):
                registry.should_update(degraded_62, prev_62, audit=audit_62)

    def test_guard_allows_normal_external_and_trusted_editorial_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            books = root / "books"
            books.mkdir()
            nb_path = books / "ext.ipynb"
            nb_path.write_text(notebook("review-70"), encoding="utf-8")

            # External (NONE) issue whose body names its actual previous assignee @bob must NOT
            # block assignee swap/removal, demotion to queued, closure, or notebook deletion.
            ext_in_progress = {
                **issue(70, label="review:in-progress", review_id="review-70", path="ext.ipynb", association="NONE", extra="reviewers: @bob"),
                "assignees": [{"login": "bob"}],
            }
            prev_ext = registry.build_registry([issue(1), issue(2), issue(3), issue(4), ext_in_progress], REPO, root)
            self.assertFalse(prev_ext["reviews"]["review-70"]["author_trusted"])

            for mutated in (
                {**ext_in_progress, "assignees": [{"login": "carol"}]},
                {**ext_in_progress, "assignees": []},
                {**issue(70, label="review:queued", review_id="review-70", path="ext.ipynb", association="NONE"), "assignees": []},
                {**issue(70, label="other", review_id="review-70", path="ext.ipynb", association="NONE", state="closed"), "assignees": []},
            ):
                ext_audit = registry.IssueAudit()
                cur_ext = registry.build_registry([issue(1), issue(2), issue(3), issue(4), mutated], REPO, root, ext_audit)
                self.assertTrue(registry.should_update(cur_ext, prev_ext, audit=ext_audit))
                if mutated["state"] == "closed":
                    self.assertEqual(ext_audit.closed_unreviewed, [70])
                    self.assertEqual(ext_audit.untrusted, [])

            # Deleting the notebook for an external in-progress issue drops source_path cleanly.
            nb_path.unlink()
            del_audit = registry.IssueAudit()
            cur_deleted_nb = registry.build_registry([issue(1), issue(2), issue(3), issue(4), ext_in_progress], REPO, root, del_audit)
            self.assertNotIn("source_path", cur_deleted_nb["reviews"]["review-70"])
            self.assertTrue(registry.should_update(cur_deleted_nb, prev_ext, audit=del_audit))

        # Trusted editorial updates (updating SHA/date, removing a lone doi_url on a reviewed or
        # queued issue while author remains MEMBER) must NOT fail.
        prev_trusted = registry.build_registry([
            issue(1, label="reviewed", extra="doi_url: https://doi.org/10.5281/zenodo.1\nreviewed_at: 2026-01-01\nreview_commit_sha: 1111111"),
            issue(2, label="reviewed", extra="doi_url: https://doi.org/10.5281/zenodo.2"),
            issue(3, label="review:queued", extra="doi_url: https://doi.org/10.5281/zenodo.3"),
        ], REPO)
        ok_audit = registry.IssueAudit()
        cur_trusted = registry.build_registry([
            issue(1, label="reviewed", extra="reviewed_at: 2026-12-23\nreview_commit_sha: 2222222"),
            issue(2, label="reviewed"),
            issue(3, label="review:queued"),
        ], REPO, audit=ok_audit)
        self.assertTrue(registry.should_update(cur_trusted, prev_trusted, audit=ok_audit))

    def test_cli_guard_update_preserves_output_on_degradation_and_honors_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture, out = root / "fixture.json", root / "reviews.json"
            meta = "reviewed_at: 2026-12-18\nreview_commit_sha: abcdef1234567"
            base = [
                issue(1, label="reviewed", extra=meta),
                issue(2, label="reviewed", extra=meta),
                issue(3, label="reviewed", extra=meta),
                issue(56, label="reviewed", extra=meta),
                issue(63, label="review:queued"),
            ]
            fixture.write_text(json.dumps(base), encoding="utf-8")
            common = ["--fixture", str(fixture), "--out", str(out), "--reviews-repo", REPO, "--audit", "--guard-update"]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(registry.main(common), 0)
            baseline_bytes = out.read_bytes()

            # 5 -> 4 passes the 20% shrink guard while dropping #63 as untrusted and stripping #56.
            degraded = [
                issue(1, label="reviewed", extra=meta),
                issue(2, label="reviewed", extra=meta),
                issue(3, label="reviewed", extra=meta),
                issue(56, label="reviewed", association="NONE", extra=meta),
                issue(63, label="review:queued", association="NONE"),
            ]
            fixture.write_text(json.dumps(degraded), encoding="utf-8")
            log = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(log), redirect_stderr(err), self.assertRaises(ValueError):
                registry.main(common)
            self.assertIn("stripped_metadata: #56", log.getvalue())
            self.assertIn("untrusted: #63", log.getvalue())
            self.assertIn("::warning::", err.getvalue())
            self.assertEqual(out.read_bytes(), baseline_bytes)

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
                registry.main([*common, "--allow-shrink"])
            self.assertEqual(out.read_bytes(), baseline_bytes)

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(registry.main([*common, "--allow-degradation"]), 0)
            updated = json.loads(out.read_text(encoding="utf-8"))
            self.assertNotIn("review-63", updated["reviews"])
            self.assertNotIn("reviewed_at", updated["reviews"]["review-56"])
            self.assertFalse(updated["reviews"]["review-56"]["author_trusted"])

    def test_cli_persists_legacy_provenance_and_clears_provenance_only_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            books = root / "books"
            books.mkdir()
            (books / "nb.ipynb").write_text(notebook("review-8"), encoding="utf-8")
            fixture, out = root / "fixture.json", root / "reviews.json"
            common = [
                "--fixture", str(fixture), "--out", str(out), "--reviews-repo", REPO,
                "--repo-dir", str(root), "--guard-update",
            ]

            # 1. Legacy baseline without author_trusted on an in-progress entry.
            trusted_8 = {
                **issue(8, label="review:in-progress", review_id="review-8", path="nb.ipynb"),
                "assignees": [{"login": "rev"}],
            }
            legacy = registry.build_registry([trusted_8], REPO, root)
            legacy["reviews"]["review-8"].pop("author_trusted")
            out.write_text(json.dumps(legacy), encoding="utf-8")
            fixture.write_text(json.dumps([trusted_8]), encoding="utf-8")

            # Healthy run against identical legacy data MUST persist author_trusted: true
            # while remaining semantically equal (no Pages redeploy needed).
            with redirect_stdout(io.StringIO()):
                self.assertEqual(registry.main(common), 0)
            persisted = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(persisted["reviews"]["review-8"]["author_trusted"])
            self.assertTrue(registry.semantically_equal(legacy, persisted))

            # 2. Subsequent degraded run (only author_trusted flips True -> False) is blocked.
            degraded_8 = {**trusted_8, "author_association": "NONE"}
            fixture.write_text(json.dumps([degraded_8]), encoding="utf-8")
            with redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
                registry.main(common)

            # 3. Explicit --allow-degradation rewrites the baseline with author_trusted: false,
            # so the next normal run returns 0 cleanly instead of looping red forever.
            with redirect_stdout(io.StringIO()):
                self.assertEqual(registry.main([*common, "--allow-degradation"]), 0)
            overridden = json.loads(out.read_text(encoding="utf-8"))
            self.assertFalse(overridden["reviews"]["review-8"]["author_trusted"])
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(registry.main(common), 0)
            self.assertIn("No semantic changes to reviews.json — skipping commit", log.getvalue())


if __name__ == "__main__":
    unittest.main()
