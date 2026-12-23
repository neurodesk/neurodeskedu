import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from review_intake import (
    _write_json,
    escape_gha_command,
    extract_frontmatter_review_id,
    extract_frontmatter_review_id_checked,
    inject_review_ids,
    scan_books,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))
import generate_reviews_registry as registry  # noqa: E402

UUID_1 = "11111111-1111-4111-8111-111111111111"
UUID_2 = "22222222-2222-4222-8222-222222222222"
UUID_3 = "33333333-3333-4333-8333-333333333333"
UUID_4 = "44444444-4444-4444-8444-444444444444"


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


class ReviewIntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        git(self.repo, "init")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "books").mkdir()

    def add_file(self, rel: str, content: str, *, track: bool = True, bom: bool = False):
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        encoding = "utf-8-sig" if bom else "utf-8"
        target.write_text(content, encoding=encoding)
        if track:
            git(self.repo, "add", "--", rel)

    def commit(self, msg: str = "init"):
        git(self.repo, "commit", "-m", msg)

    def test_frontmatter_parser_and_gha_escaping(self):
        self.assertEqual(
            extract_frontmatter_review_id(f"---\ntitle: Demo\nnd_review_id: '{UUID_1}' # comment\n---\n"),
            UUID_1,
        )
        # Quoted keys, indented keys, next-line values, flow mappings, and block scalars
        self.assertEqual(
            extract_frontmatter_review_id(f'---\n"nd_review_id": {UUID_1}\n---\n'),
            UUID_1,
        )
        self.assertEqual(
            extract_frontmatter_review_id(f"---\n  nd_review_id:\n    {UUID_1}\n---\n"),
            UUID_1,
        )
        self.assertEqual(
            extract_frontmatter_review_id(f"---\n{{title: Demo, nd_review_id: '{UUID_2}'}} # trailing comment\n---\n"),
            UUID_2,
        )
        # Nested nd_review_id inside a flow mapping must NOT shadow the top-level nd_review_id
        self.assertEqual(
            extract_frontmatter_review_id(
                f"---\n{{meta: {{title: Demo, nd_review_id: {UUID_2}}}, nd_review_id: {UUID_1}}}\n---\n"
            ),
            UUID_1,
        )
        self.assertIsNone(
            extract_frontmatter_review_id(f"---\n{{meta: {{nd_review_id: {UUID_2}}}}}\n---\n")
        )
        # Multiline flow with comments, mid-scalar apostrophes/quotes, column-0 comments, CRLF, duplicate keys
        flow_cases = [
            (f"---\n{{\n  title: Demo,  # the title\n  nd_review_id: {UUID_1}\n}}\n---\n", UUID_1),
            (f"---\n{{\n  # the review id\n  nd_review_id: {UUID_1}\n}}\n---\n", UUID_1),
            (f"---\n{{\n  title: Demo, # a, b\n  nd_review_id: {UUID_1}\n}}\n---\n", UUID_1),
            (f"---\n{{title: Kyle's demo, nd_review_id: {UUID_1}}}\n---\n", UUID_1),
            (f'---\n{{title: 5" disk, nd_review_id: {UUID_1}}}\n---\n', UUID_1),
            (f"---\n{{\n  title: Demo, # don't touch }}\n  nd_review_id: {UUID_1}\n}}\n---\n", UUID_1),
            (f"---\n{{\n  nd_review_id: {UUID_1}\n# trailing\n}}\n---\n", UUID_1),
            (f"---\r\n{{\r\n  title: Kyle's, # note\r\n  nd_review_id: {UUID_2}\r\n}}\r\n---\r\n", UUID_2),
            (f"---\n{{nd_review_id: {UUID_1}, nd_review_id: {UUID_2}}}\n---\n", UUID_2),
            (f"---\nnd_review_id: {UUID_1}\nnd_review_id: {UUID_2}\n---\n", UUID_2),
            (f"---\n{{nd_review_id:{UUID_1}}}\n---\n", None),
            (f"---\nnd_review_id:{UUID_1}\n---\n", None),
        ]
        for raw_fm, expected in flow_cases:
            with self.subTest(raw_fm=raw_fm):
                val, err = extract_frontmatter_review_id_checked(raw_fm)
                self.assertIsNone(err)
                self.assertEqual(val, expected)
        self.assertEqual(
            extract_frontmatter_review_id(f"---\n'nd_review_id': |-\n  {UUID_2}\n---\n"),
            UUID_2,
        )
        # Unclosed quote must surface an error rather than looking missing
        val, err = extract_frontmatter_review_id_checked('---\nnd_review_id: "TODO\n---\n')
        self.assertIsNone(val)
        self.assertIsNotNone(err)
        self.assertIsNone(extract_frontmatter_review_id("---\nnd_review_id: null\n---\n"))
        self.assertIsNone(extract_frontmatter_review_id("---\nnd_review_id: ~\n---\n"))
        self.assertIsNone(extract_frontmatter_review_id("---\nnd_review_id: \"   \"\n---\n"))
        self.assertEqual(escape_gha_command("a\n::error::b%c\r"), "a%0A::error::b%25c%0D")

    def test_scan_builds_full_owners_incl_spaces_and_flags_malformed_ids_and_structures(self):
        # Cell-0 frontmatter ID + UTF-8 BOM
        self.add_file(
            "books/examples/frontmatter.ipynb",
            json.dumps({
                "metadata": {},
                "cells": [{"cell_type": "markdown", "source": [f"---\nnd_review_id: {UUID_1}\n---\n# Hi\n"]}],
            }),
            bom=True,
        )
        # Markdown page WITH SPACES in filename and quoted YAML key (must still be indexed in owners!)
        self.add_file("books/tutorials/my guide.md", f'---\n"nd_review_id": {UUID_2}\n---\n# Guide\n')
        # Valid missing notebooks (whitespace ID & null metadata)
        self.add_file(
            "books/examples/needs_id.ipynb",
            json.dumps({"metadata": {"nd_review_id": "   "}, "cells": []}),
        )
        self.add_file(
            "books/examples/null_meta.ipynb",
            json.dumps({"metadata": None, "cells": []}),
        )
        # Malformed notebooks: empty dict, non-list cells, invalid primary ID, invalid secondary ID, unclosed frontmatter quote, invalid JSON
        self.add_file("books/examples/empty_obj.ipynb", "{}")
        self.add_file("books/examples/bad_cells.ipynb", json.dumps({"cells": "x", "metadata": {}}))
        self.add_file("books/examples/bad_id.ipynb", '{"cells": [], "metadata": {"nd_review_id": "TODO\\ud800"}}')
        self.add_file(
            "books/examples/bad_secondary.ipynb",
            json.dumps({
                "metadata": {"nd_review_id": "BAD"},
                "cells": [{"cell_type": "markdown", "source": [f"---\nnd_review_id: {UUID_1}\n---\n"]}],
            }),
        )
        self.add_file(
            "books/examples/unclosed_fm.ipynb",
            json.dumps({
                "metadata": {},
                "cells": [{"cell_type": "markdown", "source": ['---\nnd_review_id: "TODO\n---\n']}],
            }),
        )
        self.add_file("books/examples/broken.ipynb", "{not valid json")
        # Skipped patterns + excluded dirs
        self.add_file("books/examples/template.ipynb", json.dumps({"metadata": {}, "cells": []}))
        self.add_file("books/examples/intro.ipynb", json.dumps({"metadata": {}, "cells": []}))
        self.add_file("books/contribute/helper.ipynb", json.dumps({"metadata": {}, "cells": []}))
        self.add_file("books/_build/copied.ipynb", json.dumps({"metadata": {}, "cells": []}))
        # Untracked notebook on disk (must be ignored completely)
        self.add_file(
            "books/examples/untracked.ipynb",
            json.dumps({"metadata": {}, "cells": []}),
            track=False,
        )
        self.commit()

        # Simulate a git symlink entry (mode 120000) directly in the git index
        blob_proc = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            input="/etc/passwd",
            text=True,
            capture_output=True,
            check=True,
        )
        blob = blob_proc.stdout.strip()
        git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},books/examples/link.ipynb")
        self.commit("add git symlink")

        seq = iter([UUID_3, UUID_4])
        res = scan_books(self.repo, uuid_factory=lambda: next(seq))

        self.assertEqual(
            [item["source_path"] for item in res["missing"]],
            ["examples/needs_id.ipynb", "examples/null_meta.ipynb"],
        )
        self.assertEqual(res["owners"][UUID_1], ["examples/bad_secondary.ipynb", "examples/frontmatter.ipynb"])
        self.assertEqual(res["owners"][UUID_2], ["tutorials/my guide.md"])
        self.assertEqual(res["owners"]["TODO\ud800"], ["examples/bad_id.ipynb"])
        # Manifest writer must serialize lone surrogates cleanly to UTF-8 without crashing
        _write_json(self.repo / ".tmp-owners.json", res["owners"])
        self.assertIn("TODO\ud800", json.loads((self.repo / ".tmp-owners.json").read_text(encoding="utf-8")))
        self.assertEqual(
            sorted(item["source_path"] for item in res["malformed"]),
            [
                "examples/bad_cells.ipynb",
                "examples/bad_id.ipynb",
                "examples/bad_secondary.ipynb",
                "examples/broken.ipynb",
                "examples/empty_obj.ipynb",
                "examples/link.ipynb",
                "examples/unclosed_fm.ipynb",
            ],
        )

    def test_inject_initializes_null_metadata_stages_literal_paths_and_rejects_dirty_state(self):
        # Include filename with parentheses + lone JSON surrogate escape in a cell
        self.add_file(
            "books/examples/nb_(1).ipynb",
            '{"metadata": null, "cells": [{"cell_type": "code", "source": "x = 1.0\\n\\ud800"}]}',
        )
        self.add_file(
            "books/examples/untouched.ipynb",
            json.dumps({"metadata": {}, "cells": []}),
        )
        self.commit()

        # Unstaged edit to an UNRELATED notebook must NOT block or enter the staged commit
        (self.repo / "books/examples/untouched.ipynb").write_text(
            json.dumps({"metadata": {"other": 1}, "cells": []}), encoding="utf-8"
        )

        # Unstaged edit to a CONFIRMED target MUST fail closed
        with self.assertRaises(RuntimeError):
            inject_review_ids(
                self.repo,
                [{"source_path": "examples/untouched.ipynb", "review_id": UUID_2}],
            )

        modified = inject_review_ids(
            self.repo,
            [{"source_path": "examples/nb_(1).ipynb", "review_id": UUID_1}],
        )
        self.assertEqual(len(modified), 1)
        staged = git(self.repo, "diff", "--cached", "--name-only").splitlines()
        self.assertEqual(staged, ["books/examples/nb_(1).ipynb"])

        written = json.loads((self.repo / "books/examples/nb_(1).ipynb").read_text(encoding="utf-8"))
        self.assertEqual(written["metadata"]["nd_review_id"], UUID_1)

        # Calling inject again with a dirty index MUST fail closed
        with self.assertRaises(RuntimeError):
            inject_review_ids(
                self.repo,
                [{"source_path": "examples/nb_(1).ipynb", "review_id": UUID_1}],
            )

    def test_inject_refuses_to_overwrite_existing_different_review_id(self):
        self.add_file(
            "books/examples/already.ipynb",
            json.dumps({"metadata": {"nd_review_id": UUID_1}, "cells": []}),
        )
        self.commit()

        with self.assertRaises(ValueError):
            inject_review_ids(
                self.repo,
                [{"source_path": "examples/already.ipynb", "review_id": UUID_2}],
            )

    def test_cross_script_parity_every_reuse_is_published_by_registry_generator(self):
        """Run a shared issue fixture through both review_issues.cjs and generate_reviews_registry.py."""
        issues = [
            {
                "number": 1,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/1",
                "labels": [{"name": "review:queued"}],
                "body": f"<!-- nd-review\nreview_id: {UUID_1}\nsource_path: examples/a.ipynb\n-->",
            },
            {
                "number": 2,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/2",
                "labels": [{"name": "tutorial-review:queued"}],
                "body": f"<!-- nd-review\nreview_id: {UUID_2}\nsource_path: examples/b.ipynb\n-->",
            },
            {
                "number": 3,
                "state": "closed",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/3",
                "labels": [{"name": "reviewed"}],
                "body": f"<!-- nd-review\nreview_id: {UUID_3}\nsource_path: examples/c.ipynb\n-->",
            },
            {
                "number": 4,
                "state": "open",
                "author_association": "NONE",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/4",
                "labels": [{"name": "tutorial-review:queued"}],
                "body": f"<!-- nd-review\nreview_id: {UUID_4}\nsource_path: examples/d.ipynb\n-->",
            },
            {
                "number": 5,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/5",
                "labels": [{"name": "review:queued"}],
                "body": f"<!-- nd-review-checklist -->\n<!-- nd-review\nreview_id: review-shadow-5\nsource_path: examples/e.ipynb\n-->",
            },
            {
                "number": 6,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/6",
                "labels": [{"name": "review:queued"}],
                "body": "<!-- nd-review\nReview_ID: review-case-6\nsource_path: examples/f.ipynb\n-->",
            },
            {
                "number": 7,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/7",
                "labels": [{"name": "review:queued"}],
                "body": "<!-- nd-review checklist -->\n<!-- nd-review\nreview_id: review-ws-shadow-7\nsource_path: examples/g.ipynb\n-->",
            },
            {
                "number": 8,
                "state": "open",
                "author_association": "MEMBER",
                "created_at": "2026-12-22T11:55:00Z",
                "html_url": "https://github.com/org/reviews/issues/8",
                "labels": [{"name": "review:queued"}],
                "body": "<!-- nd-review\nreviewers: alice\n-->\n<!-- nd-review\nreview_id: review-split-8\nsource_path: examples/h.ipynb\n-->",
            },
        ]
        candidates = [
            {"source_path": f"examples/{name}.ipynb", "review_id": f"fresh-uuid-{idx:04d}"}
            for idx, name in enumerate(("a", "b", "c", "d", "e", "f", "g", "h"), 1)
        ]

        js = """
const { reconcileCandidates } = require(process.argv[1]);
const payload = JSON.parse(process.argv[2]);
const res = reconcileCandidates({
  candidates: payload.candidates,
  issues: payload.issues,
  owners: {},
  nowMs: Date.parse('2026-12-22T12:00:00Z'),
});
process.stdout.write(JSON.stringify(res.reconciled));
"""
        proc = subprocess.run(
            [
                "node",
                "-e",
                js,
                str(REPO_ROOT / ".github/scripts/review_issues.cjs"),
                json.dumps({"candidates": candidates, "issues": issues}),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        reconciled = json.loads(proc.stdout)
        published = registry.build_registry(issues, "org/reviews")["reviews"]

        reused = [item for item in reconciled if item["disposition"] == "reuse"]
        self.assertEqual([item["source_path"] for item in reused], ["examples/a.ipynb", "examples/b.ipynb", "examples/c.ipynb"])
        expected_states = {
            UUID_1: "queued",
            UUID_2: "unreviewed",  # trusted tutorial-review:queued stays preserved and renders unreviewed
            UUID_3: "reviewed",
        }
        for item in reused:
            self.assertIn(item["review_id"], published)
            self.assertEqual(published[item["review_id"]]["source_path"], item["source_path"])
            self.assertEqual(published[item["review_id"]]["state"], expected_states[item["review_id"]])

        # Issues 4-8 (untrusted tutorial, shadowed comments, casing, split blocks) must NOT be reused
        non_reused = {item["source_path"]: item["disposition"] for item in reconciled if item["disposition"] != "reuse"}
        self.assertEqual(non_reused, {
            "examples/d.ipynb": "quarantine",
            "examples/e.ipynb": "quarantine",
            "examples/f.ipynb": "quarantine",
            "examples/g.ipynb": "quarantine",
            "examples/h.ipynb": "quarantine",
        })


if __name__ == "__main__":
    unittest.main()
