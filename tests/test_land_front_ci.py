"""Caller coverage for front-of-line CI decisions during landing."""
from __future__ import annotations

import subprocess
import sys
import unittest
from unittest import mock

from factory import config, dispatch
from tests import test_land_front


class LandFrontCITest(unittest.TestCase):
    def setUp(self):
        self.front = test_land_front.LandFrontTest("runTest")
        self.front.setUp()
        self.addCleanup(self.front.doCleanups)

    def make_front_current(self) -> None:
        test_land_front.git(self.front.origin, "checkout", "-q", "agent/1")
        test_land_front.git(self.front.origin, "rebase", "main")
        test_land_front.git(self.front.origin, "checkout", "-q", "main")
        self.front.proof(1)

    def merge_decisions(self, chosen: str) -> list[dict]:
        return [
            row for row in self.front.rows("decision")
            if row.get("stage") == "merge" and row.get("chosen") == chosen
        ]

    def test_first_check_runner_outage_dry_run_real_run_and_open_escalation(self):
        starved = [{"name": "ci", "bucket": "infra", "run": 77}]

        def checks(pr, _head):
            return starved if pr == 101 else [{"name": "ci", "bucket": "pending"}]

        before = dispatch.EVENTS.read_bytes()
        with (
            mock.patch.object(dispatch, "pr_checks", side_effect=checks),
            mock.patch.object(
                dispatch, "runner_unavailable", wraps=dispatch.runner_unavailable,
            ) as unavailable,
        ):
            self.front.land(True)
            self.assertEqual(dispatch.EVENTS.read_bytes(), before)
            self.assertEqual(self.front.rows("escalate"), [])
            self.assertEqual(self.merge_decisions("ci-infra"), [])

            self.front.land()
            report = self.front.rows("land-pass")[-1]
            self.assertEqual((report["front_pr"], report["deferred_prs"]), (102, [103]))
            self.assertEqual(
                [(row["ticket"], row["code"]) for row in self.front.rows("escalate")],
                [(1, "ci_runner")],
            )
            self.assertEqual(len(self.merge_decisions("ci-infra")), 1)

            self.front.land()

        self.assertEqual(
            [(call.args[0], call.args[1], call.args[3]) for call in unavailable.call_args_list],
            [(1, 101, True), (1, 101, False), (1, 101, False)],
        )
        self.assertEqual(len(self.front.rows("escalate")), 1)
        self.assertEqual(len(self.merge_decisions("ci-infra")), 1)
        report = self.front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (102, [103]))
        self.assertIn(config.LABEL_APPROVED, self.front.labels[1])
        self.front.assert_untouched(2, 3)

    def test_final_check_runner_outage_uses_real_mode_and_reassigns_front(self):
        self.make_front_current()
        starved = [{"name": "ci", "bucket": "infra", "run": 88}]
        front_reads = 0

        def checks(pr, _head):
            nonlocal front_reads
            if pr == 101:
                front_reads += 1
                return [{"name": "ci", "bucket": "pass"}] if front_reads == 1 else starved
            return [{"name": "ci", "bucket": "pending"}]

        with (
            mock.patch.object(dispatch, "pr_checks", side_effect=checks),
            mock.patch.object(
                dispatch, "runner_unavailable", wraps=dispatch.runner_unavailable,
            ) as unavailable,
        ):
            self.front.land()

        unavailable.assert_called_once_with(1, 101, starved, False)
        self.assertEqual(front_reads, 2)
        self.assertEqual(self.front.closed, set())
        self.assertEqual(len(self.merge_decisions("ci-infra")), 1)
        self.assertEqual(
            [(row["ticket"], row["code"]) for row in self.front.rows("escalate")],
            [(1, "ci_runner")],
        )
        report = self.front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (102, [103]))
        self.assertIn(config.LABEL_APPROVED, self.front.labels[1])

    def test_all_runner_outages_report_last_considered_front(self):
        def checks(pr, _head):
            return [{"name": f"ci-{pr}", "bucket": "infra", "run": pr}]

        with mock.patch.object(dispatch, "pr_checks", side_effect=checks):
            self.front.land()

        self.assertEqual(
            [(row["ticket"], row["code"]) for row in self.front.rows("escalate")],
            [(1, "ci_runner"), (2, "ci_runner"), (3, "ci_runner")],
        )
        self.assertEqual(len(self.merge_decisions("ci-infra")), 3)
        report = self.front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (103, []))
        self.assertEqual(self.front.closed, set())
        self.front.assert_untouched(1, 2, 3)

    def test_dynamically_decoded_pending_at_final_check_prevents_merge(self):
        self.make_front_current()
        pending = bytearray(b"pending").decode()
        self.assertEqual(pending, "pending")
        self.assertIsNot(pending, "pending")
        front_reads = 0

        def checks(pr, _head):
            nonlocal front_reads
            if pr == 101:
                front_reads += 1
                return [{"name": "ci", "bucket": "pass" if front_reads == 1 else pending}]
            return [{"name": "ci", "bucket": "pass"}]

        with mock.patch.object(dispatch, "pr_checks", side_effect=checks):
            self.front.land()

        self.assertEqual(front_reads, 2)
        self.assertEqual(self.front.closed, set())
        self.assertFalse(any(cmd[1:3] == ["pr", "merge"] for cmd in self.front.calls))
        eligibility = [
            row for row in self.front.rows("lifecycle")
            if row.get("stage") == "merge-eligibility"
            and row.get("kind") == "exit"
            and row.get("ticket") == 1
        ]
        self.assertEqual(
            [(row["outcome"], row["reason"]) for row in eligibility],
            [("not_eligible", "ci_pending")],
        )
        report = self.front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (101, [102, 103]))
        self.front.gate.assert_not_called()

    def test_orphan_label_removal_failure_is_best_effort(self):
        dispatch.record(
            "refresh-start", ticket=1, pr=101,
            main_head=test_land_front.git(self.front.origin, "rev-parse", "main"),
        )
        removals = []

        def fail_orphan_removal(cmd, **kwargs):
            if cmd[:4] == ["gh", "pr", "edit", "101"] and "--remove-label" in cmd:
                removals.append((cmd, kwargs))
                if kwargs.get("check") is not False:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "label removal failed")
            return self.front.run_command(cmd, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=fail_orphan_removal):
            self.front.land()

        self.assertEqual(len(removals), 1)
        self.assertIs(removals[0][1]["check"], False)
        self.assertEqual(
            [(row["ticket"], row["code"]) for row in self.front.rows("escalate")],
            [(1, "dispatcher_error")],
        )
        report = self.front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (101, [102, 103]))
        self.assertIn(config.LABEL_APPROVED, self.front.labels[1])
        self.assertEqual(self.front.closed, set())
        self.front.gate.assert_not_called()
        self.front.assert_untouched(2, 3)

    def test_same_tip_label_failure_still_records_nonprogress_escalation(self):
        front = self.front
        tip = test_land_front.git(front.origin, "rev-parse", "main")
        dispatch.record("refresh-start", ticket=1, pr=101, main_head=tip)
        front.proof(1)  # A worker reapproved the stale head after its admission.

        def fail_label_removal(cmd, **kwargs):
            if cmd[:4] == ["gh", "pr", "edit", "101"] and "--remove-label" in cmd:
                return front.real_run(
                    [sys.executable, "-c", "raise SystemExit('label removal unavailable')"],
                    **kwargs,
                )
            return front.run_command(cmd, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=fail_label_removal):
            front.land()

        self.assertEqual(
            [(row["ticket"], row["code"]) for row in front.rows("escalate")],
            [(1, "refresh_head")],
        )
        self.assertEqual(
            [(row["pr"], row["main_head"]) for row in front.rows("refresh-start")],
            [(101, tip)],
        )
        report = front.rows("land-pass")[-1]
        self.assertEqual((report["front_pr"], report["deferred_prs"]), (101, [102, 103]))
        self.assertEqual(report["refresh_counts"], [{"pr": 101, "main_head": tip, "count": 1}])
        self.assertEqual(front.closed, set())
        front.assert_untouched(1, 2, 3)
        front.gate.assert_not_called()
        front.reviewer.assert_not_called()

    def test_every_deferred_pr_retains_read_only_ci_diagnostics(self):
        def checks(pr, _head):
            bucket = {101: "pending", 102: "pass", 103: "infra"}[pr]
            return [{"name": "ci", "bucket": bucket}]

        with mock.patch.object(dispatch, "pr_checks", side_effect=checks):
            output = self.front.land()

        eligibility = [
            (row["ticket"], row["outcome"], row["reason"])
            for row in self.front.rows("lifecycle")
            if row.get("stage") == "merge-eligibility" and row.get("kind") == "exit"
        ]
        self.assertEqual(eligibility, [
            (1, "not_eligible", "ci_pending"),
            (2, "not_eligible", "front_of_line"),
            (3, "not_eligible", "ci_pending"),
        ])
        self.assertIn("PR #103: deferred behind front PR #101 (ci_pending)", output)
        self.assertEqual(self.front.rows("escalate"), [])
        self.assertEqual(self.front.rows("refresh-start"), [])
        self.assertEqual(self.front.closed, set())
        self.front.assert_untouched(1, 2, 3)
        self.front.gate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
