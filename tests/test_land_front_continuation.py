"""#972: a completed but stale continuation yields without losing pass evidence."""
from __future__ import annotations

import unittest
from unittest import mock

from factory import config, dispatch
from tests import test_land_front


class LandFrontContinuationTest(unittest.TestCase):
    def setUp(self):
        self.front = test_land_front.LandFrontTest("runTest")
        self.front.setUp()
        self.addCleanup(self.front.doCleanups)

    def test_same_tip_stale_worker_approval_escalates_then_next_front_advances(self):
        front = self.front
        tip = test_land_front.git(front.origin, "rev-parse", "main")
        front.gate.return_value = (False, "gate failed")
        front.land()
        self.assertEqual(len(front.rows("gate-requeue")), 1)
        self.assertEqual(front.head(1), front.original[1])
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])

        # The worker fixes the gate on the restored branch, but omits the rebase.
        test_land_front.git(front.origin, "checkout", "-q", "agent/1")
        (front.origin / "feature-1.txt").write_text("worker gate fix\n")
        test_land_front.git(front.origin, "add", ".")
        test_land_front.git(front.origin, "commit", "-qm", "worker fix without rebase")
        test_land_front.git(front.origin, "checkout", "-q", "main")
        front.proof(1)
        front.labels[1].add(config.LABEL_APPROVED)
        worker_head = front.head(1)
        front.gate.return_value = (True, "gate PASS")
        gate_calls = front.gate.call_count

        front.land()
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertEqual(front.head(1), worker_head)
        self.assertEqual(front.gate.call_count, gate_calls)
        self.assertEqual([(row["pr"], row["main_head"]) for row in front.rows("refresh-start")],
                         [(101, tip)])
        self.assertEqual([row["code"] for row in front.rows("escalate")], ["refresh_head"])
        self.assertTrue((dispatch.FACTORY / "wt-1").is_dir())
        self.assertEqual(front.closed, set())
        front.assert_untouched(2, 3)

        front.land()
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertNotEqual(front.head(2), front.original[2])
        front.assert_untouched(3)

    def test_approval_on_main_tip_is_not_a_refresh_admission(self):
        front = self.front
        head = front.head(1)
        tip = test_land_front.git(front.origin, "rev-parse", "main")
        dispatch.record(
            "approved", ticket=1, pr=101, head=head, gate_head=head,
            review_head=head, main_head=tip,
        )
        front.land()
        self.assertNotEqual(front.head(1), head)
        self.assertEqual([(row["pr"], row["main_head"]) for row in front.rows("refresh-start")],
                         [(101, tip)])
        self.assertEqual(front.rows("escalate"), [])
        front.assert_untouched(2, 3)

    def assert_yield_report(self, tickets, *, eval_missing=False):
        front = self.front
        front.closed.update({1, 2, 3} - set(tickets))
        dispatch.cfg.eval_schedule = eval_missing

        def query(args):
            if args[0] == "api" and "/compare/" in args[1]:
                return {"behind_by": 0}
            result = front.query(args)
            if args[:2] == ["pr", "view"]:
                return {**result, "files": [{"path": config.LESSONS_NAME}]}
            return result

        def checks(_pr, _head):
            return [{"name": "ci", "bucket": "pass" if eval_missing else "infra", "run": 77}]

        with (
            mock.patch.object(dispatch, "gh_json", side_effect=query),
            mock.patch.object(dispatch, "pr_checks", side_effect=checks),
        ):
            front.land()
            front.land()  # Already-escalated runner outages must still produce a report.
        reports = front.rows("land-pass")
        self.assertEqual(len(reports), 2)
        for report in reports:
            self.assertEqual(report["front_pr"], max(tickets) + 100)
            self.assertEqual(report["deferred_prs"], [])
            self.assertEqual(report["refresh_counts"], [])
        front.assert_untouched(*tickets)
        self.assertEqual(front.rows("refresh-start"), [])
        self.assertEqual(front.closed, {1, 2, 3} - set(tickets))
        front.gate.assert_not_called()

    def test_sole_runner_blocked_candidate_still_reports(self):
        self.assert_yield_report([1])

    def test_all_runner_blocked_candidates_still_report(self):
        self.assert_yield_report([1, 2, 3])

    def test_sole_missing_eval_candidate_still_reports(self):
        self.assert_yield_report([1], eval_missing=True)

    def test_all_missing_eval_candidates_still_report(self):
        self.assert_yield_report([1, 2, 3], eval_missing=True)
