"""Manager consumers escalate approval drift, not approval-policy waits."""
from __future__ import annotations

import unittest
from unittest import mock

from factory import config, dispatch, manage
from tests import test_frontier as frontier_suite
from tests import test_manager_fix_outcomes as fix_suite


class ManagerFixApprovalTest(unittest.TestCase):
    setUp = fix_suite.ManagerFixOutcomeTest.setUp
    patched = fix_suite.ManagerFixOutcomeTest.patched
    events = fix_suite.ManagerFixOutcomeTest.events
    prepare_fix = fix_suite.ManagerFixOutcomeTest.prepare_fix
    apply_fix = fix_suite.ManagerFixOutcomeTest.apply_fix

    def test_real_approval_outcomes_preserve_fix_ownership_and_policy(self) -> None:
        self.prepare_fix()
        head = self.github.head()
        original_read = self.github.gh_json
        for human in (False, True):
            for policy, expected in (
                ("drift", dispatch.ApprovalOutcome.DRIFT),
                ("held", dispatch.ApprovalOutcome.HELD),
                ("manager", dispatch.ApprovalOutcome.WAITING_MANAGER),
                ("approved", dispatch.ApprovalOutcome.APPROVED),
            ):
                with self.subTest(human=human, policy=policy):
                    dispatch.EVENTS.unlink()
                    self.github.calls.clear()
                    self.github.issue_labels = {config.LABEL_HUMAN if human else config.LABEL_AGENT}
                    self.github.pr_labels = {"factory-held"} if policy == "held" else set()
                    self.cfg.manager = ["manager-stub"] if policy == "manager" else []
                    self.cfg.manager_review = "all" if policy == "manager" else "escalated"
                    dispatch.record("manage", ticket=9, decision="FIX", round=1)
                    dispatch.record("attempt", ticket=9, gate="PASS", head=head, actual_head=head)
                    dispatch.record("review", ticket=9, verdict="APPROVE", accepted=True,
                                    head=head, actual_head=head)

                    def read(args, policy=policy):
                        row = original_read(args)
                        if policy == "drift" and args[:2] == ["pr", "view"] and "files,labels" in args[-1]:
                            return {**row, "headRefOid": "f" * 40}
                        return row

                    with self.patched(), \
                            mock.patch.object(dispatch, "gh_json", side_effect=read), \
                            mock.patch.object(dispatch, "worker_round", return_value=(True, "gate passed", None, head)), \
                            mock.patch.object(dispatch, "push_agent"), \
                            mock.patch.object(dispatch, "record_risk"), \
                            mock.patch.object(dispatch, "pr_comment"), \
                            mock.patch.object(dispatch, "pr_gate_and_review", return_value=("APPROVE", "findings", False)), \
                            mock.patch.object(dispatch, "retain_handoff"), \
                            mock.patch.object(dispatch, "approve_pr", wraps=dispatch.approve_pr) as approve:
                        self.apply_fix()

                    approve.assert_called_once_with(9, head)
                    approved = self.events("approved")
                    self.assertEqual([(row["ticket"], row["head"]) for row in approved],
                                     [(9, head)] if expected == dispatch.ApprovalOutcome.APPROVED else [])
                    self.assertEqual(config.LABEL_APPROVED in self.github.pr_labels,
                                     expected == dispatch.ApprovalOutcome.APPROVED)
                    self.assertEqual("factory-held" in self.github.pr_labels, policy == "held")
                    escalations = self.events("escalate")
                    failures = [row for row in self.events("decision") if row.get("chosen") == "FIX_FAILED"]
                    if policy == "drift" and not human:
                        self.assertEqual([row["code"] for row in escalations], ["approval_drift"])
                        self.assertEqual(failures, [])
                        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
                    elif policy == "drift":
                        self.assertEqual(escalations, [])
                        self.assertEqual(len(failures), 1)
                        self.assertTrue(failures[0]["rationale"].startswith("approval_drift:"))
                    else:
                        self.assertEqual(escalations, [])
                        self.assertEqual(failures, [])
                        self.assertEqual(self.github.issue_labels,
                                         {config.LABEL_HUMAN if human else config.LABEL_AGENT})


class FrontierApprovalTest(unittest.TestCase):
    setUp = frontier_suite.FrontierTest.setUp
    read = frontier_suite.FrontierTest.read
    gh_json = frontier_suite.FrontierTest.gh_json
    fake_run = frontier_suite.FrontierTest.fake_run
    events = frontier_suite.FrontierTest.events
    escalations = frontier_suite.FrontierTest.escalations
    quiet_provider = frontier_suite.FrontierTest.quiet_provider
    approved_head = frontier_suite.FrontierTest.approved_head

    def prepare_approval(self) -> None:
        self.cfg.manager_review = "all"
        self.quiet_provider()
        self.approved_head(frontier_suite.H)
        self.manager_output = "DECISION: APPROVE\nLooks right"

    def assert_frontier_policy(self, *, drift: bool, approved: bool) -> None:
        self.assertEqual([row["code"] for row in self.escalations()],
                         ["approval_drift"] if drift else [])
        self.assertEqual([(row["pr"], row["head"], row["decision"]) for row in self.events()
                          if row.get("event") == "manage"], [(80, frontier_suite.H, "APPROVE")])
        self.assertEqual([row["head"] for row in self.events() if row.get("event") == "approved"],
                         [frontier_suite.H] if approved else [])
        labels = [cmd[cmd.index("--add-label") + 1] for cmd in self.mutations if "--add-label" in cmd]
        self.assertEqual(config.LABEL_APPROVED in labels, approved)
        self.assertEqual(config.LABEL_HUMAN in labels, drift)

    def test_real_remote_drift_after_manager_decision_escalates(self) -> None:
        self.prepare_approval()
        original_read = self.gh_json

        def read(args):
            row = original_read(args)
            if args[:2] == ["pr", "view"] and "files,labels" in args[-1]:
                return {**row, "headRefOid": frontier_suite.H2}
            return row

        with mock.patch.object(dispatch, "gh_json", side_effect=read):
            manage.frontier_pass()
        self.assert_frontier_policy(drift=True, approved=False)

    def test_real_held_approval_leaves_the_pr_held_without_escalating(self) -> None:
        self.prepare_approval()
        self.pr["labels"] = [{"name": "factory-held"}]
        manage.frontier_pass()
        self.assert_frontier_policy(drift=False, approved=False)
        self.assertFalse(any("--remove-label" in cmd and "factory-held" in cmd for cmd in self.mutations))

    def test_real_approval_records_and_labels_the_manager_approved_head(self) -> None:
        self.prepare_approval()
        with mock.patch.object(dispatch, "retain_handoff"):
            manage.frontier_pass()
        self.assert_frontier_policy(drift=False, approved=True)

    def test_manager_policy_wait_does_not_escalate(self) -> None:
        self.prepare_approval()
        with mock.patch.object(dispatch, "approve_pr", return_value=dispatch.ApprovalOutcome.WAITING_MANAGER) as approve:
            manage.frontier_pass()
        approve.assert_called_once_with(79, frontier_suite.H)
        self.assert_frontier_policy(drift=False, approved=False)

    def test_legacy_false_approval_result_still_escalates(self) -> None:
        self.prepare_approval()
        with mock.patch.object(dispatch, "approve_pr", return_value=False):
            manage.frontier_pass()
        self.assert_frontier_policy(drift=True, approved=False)

    def test_legacy_true_approval_result_does_not_escalate(self) -> None:
        self.prepare_approval()
        with mock.patch.object(dispatch, "approve_pr", return_value=True):
            manage.frontier_pass()
        self.assert_frontier_policy(drift=False, approved=False)


if __name__ == "__main__":
    unittest.main()
