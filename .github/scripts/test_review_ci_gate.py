import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review_ci_gate
from review_ci_gate import LOOKBACK_RUNS, ci_runs, evaluate, merge_trigger_run, skip_listed


def run(n, sha="new", *, run_number=None, created_at=None):
    data = {"id": n, "head_sha": sha, "html_url": f"run/{n}"}
    if run_number is not None:
        data["run_number"] = run_number
    if created_at is not None:
        data["created_at"] = created_at
    return data


def job(conclusion):
    return {"conclusion": conclusion, "html_url": "job"}


class GateTests(unittest.TestCase):
    def evaluate(self, candidates, results, blob_at=None, skipped=frozenset()):
        """results: list of (run, {path: job}) newest first."""
        jobs = {r["id"]: j for r, j in results}
        return evaluate(
            candidates,
            (r for r, _ in results),
            lambda r: jobs[r["id"]],
            blob_at or (lambda sha, path: "same-blob"),
            skipped=skipped,
        )

    def test_cancelled_job_waits_quietly(self):
        gated, held = self.evaluate(
            [{"source_path": "a.ipynb", "disposition": "create_new"}],
            [(run(1), {"a.ipynb": job("cancelled")})],
        )
        self.assertEqual(gated, [])
        self.assertFalse(held[0]["notify"])

    def test_failed_job_notifies(self):
        _, held = self.evaluate(
            [{"source_path": "a.ipynb", "disposition": "create_new"}],
            [(run(1), {"a.ipynb": job("failure")})],
        )
        self.assertTrue(held[0]["notify"])

    def test_reuse_disposition_skips_the_gate(self):
        candidate = {"source_path": "a.ipynb", "disposition": "reuse", "review_id": "review-1"}
        gated, held = self.evaluate([candidate], [])
        self.assertEqual((gated, held), ([candidate], []))

    def test_defer_and_quarantine_are_excluded_from_gated_and_held(self):
        candidates = [
            {"source_path": "deferred.ipynb", "disposition": "defer_pending_metadata"},
            {"source_path": "quarantined.ipynb", "disposition": "quarantine"},
        ]
        gated, held = self.evaluate(candidates, [])
        self.assertEqual((gated, held), ([], []))

    def test_unknown_disposition_fails_closed(self):
        with self.assertRaises(ValueError):
            self.evaluate([{"source_path": "a.ipynb", "disposition": "bogus"}], [])

    def test_result_older_than_the_first_page_is_found(self):
        results = [(run(n), {}) for n in range(150)] + [(run(150), {"a.ipynb": job("success")})]
        gated, _ = self.evaluate([{"source_path": "a.ipynb"}], results)
        self.assertEqual([c["source_path"] for c in gated], ["a.ipynb"])
        self.assertGreater(LOOKBACK_RUNS, 150)

    def test_runs_stop_being_read_once_every_notebook_has_a_result(self):
        read = []

        def runs():
            for n in range(10):
                read.append(n)
                yield run(n)

        evaluate(
            [{"source_path": "a.ipynb"}],
            runs(),
            lambda r: {"a.ipynb": job("success")},
            lambda sha, path: "same-blob",
        )
        self.assertEqual(read, [0, 1])

    def test_both_none_blob_lookup_is_held_not_passed(self):
        gated, held = self.evaluate(
            [{"source_path": "a.ipynb", "disposition": "create_new"}],
            [(run(1), {"a.ipynb": job("success")})],
            blob_at=lambda sha, path: None,
        )
        self.assertEqual(gated, [])
        self.assertEqual(len(held), 1)
        self.assertFalse(held[0]["notify"])
        self.assertIn("could not verify notebook revision", held[0]["reason"])

    def test_out_of_order_older_trigger_run_does_not_override_newer_failure(self):
        older_trigger = run(100, sha="same", run_number=100, created_at="2026-12-22T01:00:00Z")
        newer_failed = run(101, sha="same", run_number=101, created_at="2026-12-22T02:00:00Z")
        older_other = run(99, sha="same", run_number=99, created_at="2026-12-22T00:30:00Z")

        merged = list(merge_trigger_run(older_trigger, [[newer_failed, older_other]]))
        self.assertEqual([r["id"] for r in merged], [101, 100, 99])

        jobs = {
            101: {"a.ipynb": job("failure")},
            100: {"a.ipynb": job("success")},
            99: {},
        }
        gated, held = evaluate(
            [{"source_path": "a.ipynb", "disposition": "create_new"}],
            merged,
            lambda r: jobs[r["id"]],
            lambda sha, path: "same-blob",
        )
        self.assertEqual(gated, [])
        self.assertEqual(len(held), 1)
        self.assertTrue(held[0]["notify"])
        self.assertEqual(held[0]["reason"], "CI failed")

    def test_stale_trigger_beyond_truncated_lookback_is_not_appended(self):
        stale_trigger = run(100, sha="same", run_number=100, created_at="2026-12-01T00:00:00Z")
        window = [run(402 - i, sha="same", run_number=402 - i, created_at="2026-12-22T00:00:00Z") for i in range(100)]

        # Truncated history: trigger older than window must NOT be yielded
        self.assertEqual(
            [r["id"] for r in merge_trigger_run(stale_trigger, [window], truncated=True)],
            [r["id"] for r in window],
        )

        # End-to-end via ci_runs() when lookback hits full page cap
        with patch.object(review_ci_gate, "LOOKBACK_RUNS", 100), patch.object(
            review_ci_gate,
            "get_json",
            side_effect=[stale_trigger, {"workflow_runs": window}],
        ):
            streamed = list(ci_runs("neurodesk/neurodeskedu", trigger_run_id="100"))
        self.assertNotIn(100, [r["id"] for r in streamed])

        # Non-truncated history (exhausted): older trigger IS yielded safely
        short_window = [run(102, run_number=102, created_at="2026-12-22T00:00:00Z")]
        self.assertEqual(
            [r["id"] for r in merge_trigger_run(stale_trigger, [short_window], truncated=False)],
            [102, 100],
        )

    def test_merge_trigger_run_deduplicates_when_already_listed_and_places_newest_first(self):
        newest_trigger = run(105, run_number=105, created_at="2026-12-22T03:00:00Z")
        existing = [
            run(104, run_number=104, created_at="2026-12-22T02:00:00Z"),
            run(103, run_number=103, created_at="2026-12-22T01:00:00Z"),
        ]
        self.assertEqual(
            [r["id"] for r in merge_trigger_run(newest_trigger, [existing])],
            [105, 104, 103],
        )

        dup_trigger = run(104, run_number=104, created_at="2026-12-22T02:00:00Z")
        self.assertEqual(
            [r["id"] for r in merge_trigger_run(dup_trigger, [existing])],
            [104, 103],
        )

    def test_skip_listed_strips_books_prefix_and_indented_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            skip_file = Path(tmp) / "skip-notebooks.txt"
            skip_file.write_text(
                "  # indented comment\n\nbooks/examples/template.ipynb\nexamples/other.ipynb\n",
                encoding="utf-8",
            )
            self.assertEqual(
                skip_listed(skip_file),
                {"examples/template.ipynb", "examples/other.ipynb"},
            )


if __name__ == "__main__":
    unittest.main()
