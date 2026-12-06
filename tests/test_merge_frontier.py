"""Selected CI policy applies to both the frontier summary and late feedback."""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch, manage
from tests import test_frontier as frontier
from tests.test_feedback import H


class MergeFrontierTest(unittest.TestCase):
    # Reuse the in-process transport without rediscovering the inherited suite.
    setUp = frontier.FrontierTest.setUp
    read = frontier.FrontierTest.read
    gh_json = frontier.FrontierTest.gh_json
    fake_run = frontier.FrontierTest.fake_run
    events = frontier.FrontierTest.events
    escalations = frontier.FrontierTest.escalations
    approved_head = frontier.FrontierTest.approved_head
    quiet_provider = frontier.FrontierTest.quiet_provider

    def prepare_approval(self):
        self.cfg.manager_review = "all"
        self.quiet_provider()
        self.approved_head(H)
        self.manager_output = "DECISION: APPROVE\nLooks right"

    def check_feedback(self, name="optional"):
        self.provider.checks = [{"node_id": "CR_1", "id": 1, "head_sha": H,
                                 "name": name, "status": "completed", "conclusion": "failure"}]

    def approval_rows(self):
        return [e for e in self.events() if e.get("event") == "approved"]

    def test_advisory_failed_check_feedback_does_not_preempt_manager_approval(self):
        self.prepare_approval()
        self.check_feedback()
        checks = [{"name": "gate", "bucket": "pass", "required": True},
                  {"name": "optional", "bucket": "advisory", "original_bucket": "fail", "required": False}]
        with mock.patch.object(dispatch, "pr_checks", return_value=checks):
            manage.frontier_pass()
        self.assertEqual([e["head"] for e in self.approval_rows()], [H])
        self.assertEqual(self.escalations(), [])

    def test_nonrequired_failed_status_feedback_does_not_preempt_manager_approval(self):
        self.prepare_approval()
        self.provider.statuses = [{"node_id": "CS_1", "id": 2, "context": "optional",
                                   "state": "failure", "sha": H}]
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "pass", "required": True}]):
            manage.frontier_pass()
        self.assertEqual([e["head"] for e in self.approval_rows()], [H])
        self.assertEqual(self.escalations(), [])

    def test_skipped_infra_feedback_does_not_preempt_manager_approval(self):
        self.prepare_approval()
        self.check_feedback()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "pass", "required": False},
                {"name": "optional", "bucket": "skipped-infra", "original_bucket": "fail", "required": False}]):
            manage.frontier_pass()
        self.assertEqual([e["head"] for e in self.approval_rows()], [H])
        self.assertEqual(self.escalations(), [])

    def test_required_failed_feedback_remains_blocking(self):
        self.prepare_approval()
        self.check_feedback("gate")
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "pass", "required": True}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_unknown_policy_failed_feedback_remains_blocking(self):
        self.prepare_approval()
        self.check_feedback()
        with mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "gate", "bucket": "pass"}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_empty_check_summary_does_not_hide_failed_feedback(self):
        self.prepare_approval()
        self.check_feedback()
        manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_unnamed_failed_feedback_remains_blocking_under_known_policy(self):
        self.prepare_approval()
        self.check_feedback("")
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "pass", "required": True}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_human_feedback_with_nonempty_summary_remains_blocking(self):
        self.prepare_approval()
        self.provider.thread["isResolved"] = False
        observation = manage.observe_pr(self.pr, 79, self.events())
        comment = next(i for i in observation["items"] if i["kind"] == "review_comment")
        comment["summary"] = "optional"
        with mock.patch.object(manage, "observe_pr", return_value=observation), \
                mock.patch.object(dispatch, "pr_checks", return_value=[
                    {"name": "gate", "bucket": "pass", "required": True}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])
        self.assertIn("factory/example.py:7", Path(self.escalations()[0]["packet"]).read_text())

    def test_ignored_checks_alone_do_not_supply_a_passing_check(self):
        self.prepare_approval()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "optional", "bucket": "advisory", "original_bucket": "pass", "required": False}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual(self.escalations(), [])
        self.assertTrue(any(e.get("wait", {}).get("reason") == "no_passing_ci" for e in self.events()))

    def test_required_starvation_waits_and_escalates_without_approving(self):
        self.prepare_approval()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "infra", "required": True, "run": 42}]):
            manage.frontier_pass()
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["ci_runner"])
        waits = [e["wait"] for e in self.events() if e.get("wait", {}).get("reason") == "ci_runner"]
        self.assertEqual([(w["mode"], w["details"]["pr"]) for w in waits], [("eligibility", 80)] * 2)
        self.assertFalse(any("--remove-label" in cmd and "factory-approved" in cmd for cmd in self.mutations))

    def test_cancelled_check_that_ran_steps_is_a_code_failure(self):
        self.prepare_approval()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "cancel", "required": True}]), \
                mock.patch.object(dispatch, "_infra_cancel", return_value=None):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["ci_failed"])

    def test_cancelled_check_with_a_pending_rerun_waits_instead_of_failing(self):
        self.prepare_approval()
        check = {"name": "gate", "bucket": "cancel", "required": True,
                 "link": "https://github.com/example/project/actions/runs/42/job/1"}
        infra = {"run": 42, "attempt": 1, "check": "gate", "steps_run": False,
                 "runner": None, "annotation": ""}
        with mock.patch.object(dispatch, "pr_checks", return_value=[check]), \
                mock.patch.object(dispatch, "_infra_cancel", return_value=infra), \
                mock.patch.object(dispatch, "_run_in_progress", return_value=True):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual(self.escalations(), [])
        self.assertTrue(any(e.get("wait", {}).get("reason") == "ci_pending" for e in self.events()))

    def test_dry_run_required_starvation_does_not_mutate(self):
        self.prepare_approval()
        before = self.events()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "infra", "required": True, "run": 42}]):
            manage.frontier_pass(dry_run=True)
        self.assertEqual(self.events(), before)
        self.assertEqual(self.mutations, [])

    def test_selected_fallback_check_feedback_remains_blocking(self):
        self.prepare_approval()
        self.check_feedback("gate")
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "gate", "bucket": "pass", "required": False}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_unreadable_policy_does_not_hide_failed_feedback_behind_pending(self):
        self.prepare_approval()
        self.check_feedback()
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "CI evidence unavailable", "bucket": "pending"}]):
            manage.frontier_pass()
        self.assertEqual(self.approval_rows(), [])
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])

    def test_required_failure_precedes_runner_starvation(self):
        self.prepare_approval()
        checks = [{"name": "unit", "bucket": "fail", "required": True},
                  {"name": "GPU", "bucket": "infra", "required": True, "run": 42}]
        with mock.patch.object(dispatch, "pr_checks", return_value=checks), \
                mock.patch.object(dispatch, "runner_unavailable") as runner:
            manage.frontier_pass()
        self.assertEqual([e["code"] for e in self.escalations()], ["ci_failed"])
        runner.assert_not_called()
        self.assertEqual(self.approval_rows(), [])

    def test_frontier_ci_rerun_does_not_claim_a_merge_stage_decision(self):
        self.prepare_approval()
        check = {"name": "gate", "bucket": "cancel", "required": True,
                 "link": "https://github.com/example/project/actions/runs/42/job/1"}
        infra = {"run": 42, "attempt": 1, "check": "gate", "steps_run": False,
                 "runner": None, "annotation": ""}
        with mock.patch.object(dispatch, "pr_checks", return_value=[check]), \
                mock.patch.object(dispatch, "_infra_cancel", return_value=infra), \
                mock.patch.object(dispatch, "_run_in_progress", return_value=False):
            manage.frontier_pass()
        self.assertEqual(sum(cmd[:3] == ["gh", "run", "rerun"] for cmd in self.mutations), 1)
        self.assertFalse(any(e.get("stage") == "merge" for e in self.events() if e.get("event") == "decision"))
        self.assertEqual(self.escalations(), [])
        self.assertTrue(any(e.get("wait", {}).get("reason") == "ci_pending" for e in self.events()))

    def test_human_feedback_precedes_runner_starvation(self):
        self.prepare_approval()
        self.provider.thread["isResolved"] = False
        with mock.patch.object(dispatch, "pr_checks", return_value=[
                {"name": "GPU", "bucket": "infra", "required": True, "run": 42}]), \
                mock.patch.object(dispatch, "runner_unavailable") as runner:
            manage.frontier_pass()
        self.assertEqual([e["code"] for e in self.escalations()], ["pr_feedback"])
        runner.assert_not_called()

    def test_dry_run_frontier_cancel_does_not_spend_a_rerun(self):
        self.prepare_approval()
        before = self.events()
        check = {"name": "gate", "bucket": "cancel", "required": True,
                 "link": "https://github.com/example/project/actions/runs/42/job/1"}
        infra = {"run": 42, "attempt": 1, "check": "gate", "steps_run": False,
                 "runner": None, "annotation": ""}
        with mock.patch.object(dispatch, "pr_checks", return_value=[check]), \
                mock.patch.object(dispatch, "_infra_cancel", return_value=infra), \
                mock.patch.object(dispatch, "_run_in_progress", return_value=False):
            manage.frontier_pass(dry_run=True)
        self.assertEqual(self.events(), before)
        self.assertEqual(self.mutations, [])
