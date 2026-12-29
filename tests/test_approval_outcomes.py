"""Approval completion logs distinguish policy holds from actual approval."""
from __future__ import annotations

import json
import unittest

from factory import dispatch, lifecycle
from tests import test_dispatch_lifecycle as support
from tests import test_held_approval as held_suite


class ApprovalOutcomeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.f = support.LocalCLI()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        gh = self.f.bin / "gh"
        gh.write_text(gh.read_text().replace(
            '"labels": [{"name": "factory-approved"}]',
            '"labels": [{"name": label} for label in s.get("labels", [])]',
        ).replace(
            '"isDraft": False', '"isDraft": s.get("draft", False)',
        ).replace(
            'elif a[0] == "api" and "/pulls/" in a[1]:',
            'elif a[:2] == ["pr", "edit"]:\n'
            '    labels = set(s.get("labels", []))\n'
            '    if "--add-label" in a:\n'
            '        labels.add(a[a.index("--add-label") + 1])\n'
            '        if s.get("hold_during_edit"):\n'
            '            labels.add("factory-held")\n'
            '    if "--remove-label" in a:\n'
            '        if s.get("withdrawal_fails"):\n'
            '            raise SystemExit(1)\n'
            '        labels.discard(a[a.index("--remove-label") + 1])\n'
            '    s["labels"] = sorted(labels)\n'
            '    s.setdefault("edits", []).append(a)\n'
            '    p.write_text(json.dumps(s))\n'
            'elif a[0] == "api" and "/pulls/" in a[1]:',
        ))

    def dispatch(self, **state):
        self.f.state.write_text(json.dumps({"reviews": 1, **state}))
        result = self.f.cli("dispatch", "--ticket", "7")
        self.events = lifecycle.read_events(self.f.events)
        [review] = [row for row in self.events if row.get("event") == "review"]
        self.head = review["head"]
        self.state = json.loads(self.f.state.read_text())
        return result.stdout + result.stderr

    def assert_held(self, output: str) -> None:
        self.assertIn(f"#7: held (approval skipped, factory-held) at {self.head[:12]}", output)
        self.assertNotIn("done (approved at", output)
        self.assertFalse(any(row.get("event") in {"approved", "escalate"} for row in self.events))
        self.assertNotIn("factory-approved", self.state["labels"])

    def test_held_pr_does_not_log_approved(self) -> None:
        self.assert_held(self.dispatch(labels=["factory-held"], draft=True))
        self.assertEqual(self.state.get("edits", []), [])

    def test_racing_hold_withdrawal_does_not_log_approved(self) -> None:
        output = self.dispatch(hold_during_edit=True)
        self.assertIn("approval withdrawn (factory-held)", output)
        self.assert_held(output)
        self.assertEqual(len(self.state["edits"]), 2)

    def test_unheld_pr_logs_real_approval(self) -> None:
        output = self.dispatch()
        self.assertIn(f"#7: done (approved at {self.head[:12]})", output)
        self.assertNotIn("held (approval skipped", output)
        self.assertEqual(
            [row["head"] for row in self.events if row.get("event") == "approved"],
            [self.head],
        )
        self.assertIn("factory-approved", self.state["labels"])
        self.assertFalse(any(row.get("event") == "escalate" for row in self.events))

    def test_failed_withdrawal_still_escalates_approval_drift(self) -> None:
        output = self.dispatch(hold_during_edit=True, withdrawal_fails=True)
        self.assertNotIn("done (approved at", output)
        self.assertNotIn("held (approval skipped", output)
        self.assertEqual(
            [row["code"] for row in self.events if row.get("event") == "escalate"],
            ["approval_drift"],
        )
        self.assertFalse(any(row.get("event") == "approved" for row in self.events))
        self.assertIn("factory-approved", self.state["labels"])


class ApprovalOutcomeContractTest(unittest.TestCase):
    setUp = held_suite.HeldApprovalTest.setUp
    evidence = held_suite.HeldApprovalTest.evidence
    view = held_suite.HeldApprovalTest.view
    edit = held_suite.HeldApprovalTest.edit

    def test_policy_waits_are_distinct_from_approval_and_drift(self) -> None:
        self.assertIs(dispatch.approve_pr(7, held_suite.HEAD), dispatch.ApprovalOutcome.HELD)
        self.labels.clear()
        self.assertIs(dispatch.approve_pr(7, held_suite.HEAD), dispatch.ApprovalOutcome.APPROVED)
        self.push_during_edit = True
        self.assertIs(dispatch.approve_pr(7, held_suite.HEAD), dispatch.ApprovalOutcome.DRIFT)
        dispatch.cfg.manager = ["manager-stub"]
        dispatch.cfg.manager_review = "all"
        self.assertIs(
            dispatch.approve_pr(7, held_suite.HEAD), dispatch.ApprovalOutcome.WAITING_MANAGER,
        )
