"""Approval completion messages bind the actual outcome to the gated head."""
from __future__ import annotations

import unittest

from tests import test_approval_outcomes as support


class ApprovalCompletionTest(unittest.TestCase):
    setUp = support.ApprovalOutcomeTest.setUp
    dispatch = support.ApprovalOutcomeTest.dispatch

    def test_initial_hold_logs_only_the_short_gated_head(self) -> None:
        output = self.dispatch(labels=["factory-held"], draft=True)
        self.assertRegex(
            output, rf"#7: held \(approval skipped, factory-held\) at {self.head[:12]}\r?\n",
        )
        self.assertNotIn("done (approved at", output)

    def test_racing_hold_logs_only_the_short_gated_head(self) -> None:
        output = self.dispatch(hold_during_edit=True)
        self.assertRegex(
            output, rf"#7: held \(approval skipped, factory-held\) at {self.head[:12]}\r?\n",
        )
        self.assertNotIn("done (approved at", output)
        self.assertNotIn("factory-approved", self.state["labels"])

    def test_manager_wait_is_not_approved_or_held_or_escalated(self) -> None:
        self.f.write_config(extra='[manager]\ncommand = ["manager-stub"]\nreview = "all"\n')
        self.f.commit_config()
        output = self.dispatch()
        self.assertRegex(
            output, rf"#7: waiting \(manager approval\) at {self.head[:12]}\r?\n",
        )
        self.assertNotIn("done (approved at", output)
        self.assertNotIn("held (approval skipped", output)
        self.assertFalse(any(row.get("event") in {"approved", "escalate"} for row in self.events))
        self.assertNotIn("factory-approved", self.state.get("labels", []))
        self.assertEqual(self.state.get("edits", []), [])
