"""#972: interrupted front-of-line work recovers without blocking later PRs forever."""
from __future__ import annotations

import unittest
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from factory import config, dispatch
from tests import test_land_front


class TestLandFrontRecovery(unittest.TestCase):
    def setUp(self):
        self.front = test_land_front.LandFrontTest("runTest")
        self.front.setUp()
        self.addCleanup(self.front.doCleanups)

    def escalations(self, ticket: int, code: str) -> list[dict]:
        return [
            row for row in self.front.rows("escalate")
            if row.get("ticket") == ticket and row.get("code") == code
        ]

    def assert_orphan_recovery(self, failure: str) -> None:
        front = self.front
        failure_context = nullcontext()
        if failure == "lookup":
            def query(args):
                if args[:3] == ["pr", "view", "101"] and args[-1] == "baseRefName":
                    raise RuntimeError("interrupted lookup")
                return front.query(args)

            failure_context = mock.patch.object(dispatch, "gh_json", side_effect=query)
        elif failure == "fetch":
            def command(cmd, **kwargs):
                if (
                    cmd == ["git", "fetch", "origin"]
                    and Path(kwargs["cwd"]).name == "wt-1"
                ):
                    raise RuntimeError("interrupted fetch")
                return front.run_command(cmd, **kwargs)

            failure_context = mock.patch.object(dispatch, "run", side_effect=command)
        else:
            front.gate.side_effect = RuntimeError("interrupted gate")

        try:
            with failure_context, self.assertRaisesRegex(RuntimeError, f"interrupted {failure}"):
                front.land()
        finally:
            front.gate.side_effect = None

        front.move_main()
        front.land()
        self.assertEqual(len(self.escalations(1, "dispatcher_error")), 1)
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual(front.closed, set())
        front.assert_untouched(2, 3)

        front.land()
        starts = front.rows("refresh-start")
        self.assertEqual([row["pr"] for row in starts], [101, 102])
        self.assertTrue(all(count == 1 for count in Counter(
            (row["pr"], row["main_head"]) for row in starts
        ).values()))
        self.assertNotEqual(front.head(2), front.original[2])

    def test_lookup_exception_is_recovered_on_the_next_pass(self):
        self.assert_orphan_recovery("lookup")

    def test_initial_fetch_exception_is_recovered_on_the_next_pass(self):
        self.assert_orphan_recovery("fetch")

    def test_gate_exception_is_recovered_on_the_next_pass(self):
        self.assert_orphan_recovery("gate")

    def test_refresh_start_left_by_process_death_is_escalated_before_advancing(self):
        front = self.front
        dispatch.record(
            "refresh-start", ticket=1, pr=101,
            main_head=test_land_front.git(front.origin, "rev-parse", "main"),
        )

        front.land()
        self.assertEqual(len(self.escalations(1, "dispatcher_error")), 1)
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual(front.closed, set())
        front.gate.assert_not_called()
        front.assert_untouched(2, 3)

        front.land()
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertNotEqual(front.head(2), front.original[2])

    def assert_continuation_waits(self, event: str, **fields) -> None:
        front = self.front
        dispatch.record(
            "refresh-start", ticket=1, pr=101,
            main_head=test_land_front.git(front.origin, "rev-parse", "main"),
        )
        front.labels[1].discard(config.LABEL_APPROVED)
        if event in {"risk-requeue", "review-rework", "mutation-proof-wait"}:
            test_land_front.git(front.origin, "checkout", "-q", "agent/1")
            test_land_front.git(front.origin, "rebase", "main")
            test_land_front.git(front.origin, "checkout", "-q", "main")
        dispatch.record(event, ticket=1, pr=101, head=front.head(1), **fields)

        front.land()
        front.move_main()
        front.land()

        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual([row["front_pr"] for row in front.rows("land-pass")[-2:]], [101, 101])
        self.assertEqual(self.escalations(1, "dispatcher_error"), [])
        self.assertEqual(front.closed, set())
        front.gate.assert_not_called()
        front.assert_untouched(2, 3)

    def test_conflict_requeue_keeps_the_interrupted_front(self):
        self.assert_continuation_waits(
            "conflict-requeue", verb="rebase", files=["feature-1.txt"], round=1,
        )

    def test_gate_requeue_keeps_the_interrupted_front(self):
        self.assert_continuation_waits(
            "gate-requeue", verb="rebase", reports=["gate failed"],
            changed_files=["feature-1.txt"], unrelated=False, round=1,
        )

    def test_risk_requeue_keeps_the_interrupted_front(self):
        self.assert_continuation_waits("risk-requeue", packet="risk disagreement", round=1)

    def test_review_rework_keeps_the_interrupted_front(self):
        self.assert_continuation_waits(
            "review-rework", findings="required fix", deferred=True, round=1,
        )

    def test_mutation_proof_wait_keeps_the_interrupted_front(self):
        self.assert_continuation_waits("mutation-proof-wait", source="refresh")

    def test_runner_escalation_releases_front_until_ci_recovers(self):
        front = self.front
        state = {"infra": True}

        def checks(pr, _head):
            if pr == 101 and state["infra"]:
                return [{"name": "ci", "bucket": "infra", "run": 77}]
            return [{"name": "ci", "bucket": "pass"}]

        with mock.patch.object(dispatch, "pr_checks", side_effect=checks):
            front.land()
            self.assertEqual(len(self.escalations(1, "ci_runner")), 1)
            self.assertIn(config.LABEL_APPROVED, front.labels[1])
            self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 102)
            self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [102])

            front.land()
            self.assertEqual(len(self.escalations(1, "ci_runner")), 1)
            self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 102)
            self.assertEqual(front.closed, {2})

            state["infra"] = False
            front.land()

        self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 101)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [102, 101])
        self.assertIn(config.LABEL_APPROVED, front.labels[1])

    def test_missing_eval_claim_releases_front_and_returns_after_evidence(self):
        front = self.front
        dispatch.cfg.eval_schedule = True

        def query(args):
            result = front.query(args)
            if args[:3] == ["pr", "view", "101"]:
                return {**result, "files": [{"path": config.LESSONS_NAME}]}
            return result

        dispatch.gh_json.side_effect = query
        front.land()
        front.land()
        self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 102)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertIn(config.LABEL_APPROVED, front.labels[1])

        dispatch.record(
            "eval-summary", run="recovery", profile=dispatch.cfg.eval_profile,
            candidate=front.head(1), status="completed", verdict="keep",
        )
        front.land()

        self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 101)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertEqual(front.closed, {1})
        self.assertEqual(self.escalations(1, "approval_missing"), [])

    def test_manual_head_after_refresh_is_unapproved_before_any_new_refresh(self):
        front = self.front
        front.land()
        test_land_front.git(front.origin, "checkout", "-q", "agent/1")
        (front.origin / "feature-1.txt").write_text("manual unreviewed head\n")
        test_land_front.git(front.origin, "add", ".")
        test_land_front.git(front.origin, "commit", "-qm", "manual unreviewed head")
        test_land_front.git(front.origin, "checkout", "-q", "main")
        front.move_main()

        front.land()
        self.assertEqual(len(self.escalations(1, "approval_missing")), 1)
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual(front.closed, set())
        front.assert_untouched(2, 3)

        front.land()
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertNotEqual(front.head(2), front.original[2])

    def assert_completed_approval_wait(self, *, held=False, move_main=False):
        front = self.front
        if held:
            def review(wt, n, report, head):
                front.labels[n].add("factory-held")
                return front.review(wt, n, report, head)
            front.reviewer.side_effect = review
        else:
            dispatch.cfg.manager = ["manager"]
            dispatch.cfg.manager_review = "all"

        front.land()
        head = front.head(1)
        self.assertNotEqual(head, front.original[1])
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertTrue(dispatch._head_evidence_matches(
            front.rows("refreshed") + front.rows("risk") + front.rows("review"), 1, head,
        ))
        self.assertFalse(any(row.get("head") == head for row in front.rows("approved")))
        if move_main:
            front.move_main()

        for _ in range(2):
            front.land()
        self.assertEqual(front.rows("escalate"), [])
        self.assertEqual(front.head(1), head)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual([row["front_pr"] for row in front.rows("land-pass")], [101] * 3)
        self.assertEqual(front.rows("land-pass")[-1]["deferred_prs"], [102, 103])
        self.assertEqual(front.closed, set())
        front.gate.assert_called_once()
        front.reviewer.assert_called_once()
        front.assert_untouched(2, 3)

        if not move_main:
            front.labels[1].discard("factory-held")
            dispatch.record("manage", ticket=1, head=head, decision="APPROVE")
            self.assertTrue(dispatch.approve_pr(1, head))
            front.land()
            self.assertEqual(front.closed, {1})
            self.assertEqual(len(front.rows("refresh-start")), 1)
            front.assert_untouched(2, 3)

    def test_completed_refresh_waits_for_manager_without_interruption_escalation(self):
        self.assert_completed_approval_wait()

    def test_completed_held_refresh_waits_without_interruption_escalation(self):
        self.assert_completed_approval_wait(held=True)

    def test_manager_wait_is_not_refreshed_again_after_main_moves(self):
        self.assert_completed_approval_wait(move_main=True)

    def test_held_wait_is_not_refreshed_again_after_main_moves(self):
        self.assert_completed_approval_wait(held=True, move_main=True)

    def test_closed_issue_gate_continuation_yields_to_next_front(self):
        front = self.front
        front.gate.return_value = (False, "gate failed")
        front.land()
        self.assertEqual(len(front.rows("gate-requeue")), 1)
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        front.gate.return_value = (True, "gate PASS")
        calls_before = len(front.calls)

        def query(args):
            result = front.query(args)
            if args[:3] == ["issue", "view", "1"]:
                return {**result, "state": "CLOSED"}
            return result

        with mock.patch.object(dispatch, "gh_json", side_effect=query):
            front.land()

        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101, 102])
        self.assertEqual(front.rows("land-pass")[-1]["front_pr"], 102)
        self.assertEqual(front.rows("land-pass")[-1]["deferred_prs"], [103])
        self.assertEqual(front.head(1), front.original[1])
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertFalse(any(
            cmd[1:3] == ["pr", "edit"] and cmd[3] == "101"
            for cmd in front.calls[calls_before:]
        ))
        self.assertEqual(front.rows("escalate"), [])
        self.assertEqual(front.closed, set())
        self.assertNotEqual(front.head(2), front.original[2])
        front.assert_untouched(3)

    def test_manager_policy_does_not_hide_interruption_before_gate(self):
        dispatch.cfg.manager = ["manager"]
        dispatch.cfg.manager_review = "all"
        self.assert_orphan_recovery("gate")

    def test_manager_policy_does_not_hide_interruption_before_review(self):
        front = self.front
        dispatch.cfg.manager = ["manager"]
        dispatch.cfg.manager_review = "all"
        front.reviewer.side_effect = RuntimeError("interrupted review")
        with self.assertRaisesRegex(RuntimeError, "interrupted review"):
            front.land()
        front.reviewer.side_effect = front.review

        front.land()
        self.assertEqual(len(self.escalations(1, "dispatcher_error")), 1)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertEqual(front.closed, set())
        self.assertTrue((dispatch.FACTORY / "wt-1").is_dir())
        front.assert_untouched(2, 3)

    def test_hold_does_not_hide_interruption_before_gate(self):
        self.front.labels[1].add("factory-held")
        self.assert_orphan_recovery("gate")

    def test_manager_wait_does_not_accept_an_unreviewed_replacement_head(self):
        front = self.front
        dispatch.cfg.manager = ["manager"]
        dispatch.cfg.manager_review = "all"
        front.land()
        test_land_front.git(front.origin, "checkout", "-q", "agent/1")
        (front.origin / "feature-1.txt").write_text("unreviewed replacement\n")
        test_land_front.git(front.origin, "add", ".")
        test_land_front.git(front.origin, "commit", "-qm", "unreviewed replacement")
        test_land_front.git(front.origin, "checkout", "-q", "main")

        front.land()
        self.assertEqual(len(self.escalations(1, "dispatcher_error")), 1)
        self.assertEqual([row["pr"] for row in front.rows("refresh-start")], [101])
        self.assertNotIn(config.LABEL_APPROVED, front.labels[1])
        self.assertEqual(front.closed, set())
        front.gate.assert_called_once()
        front.reviewer.assert_called_once()
        front.assert_untouched(2, 3)


if __name__ == "__main__":
    unittest.main()
