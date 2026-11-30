"""Exact-head owner verification never launches implementation or repair workers."""
import unittest
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_refresh_conflict as fixture


class VerifyDispatchTest(unittest.TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def requeue(self, head=None):
        self.github.assignees = []
        self.github.pr_labels = set()
        head = head or self.github.head()
        lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": 9, "reason": "stop", "code": "review_revise"})
        lifecycle.append(dispatch.EVENTS, {"event": "human-decision", "ticket": 9, "status": "success",
            "action": {"name": "requeue_agent", "args": {"number": 9, "intent": "verify", "head": head}}})
        return head

    def process(self):
        return dispatch.process_ticket(self.github.issue(), 30, False)

    def test_verify_runs_fresh_gates_two_reviews_and_exact_head_ci_without_worker(self):
        head = self.requeue()
        self.cfg.checks = [config.Check(name="mutation", run=["true"], when="pr")]
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "- mutation: PASS")) as gate, \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "review", wraps=dispatch.review) as review, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]) as ci:
            self.process()
        worker.assert_not_called()
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(gate.call_args.kwargs["tier"], "pr")
        self.assertTrue(gate.call_args.kwargs["blocking_mutation"])
        self.assertEqual(review.call_count, 2)
        self.assertEqual([call.args[3] for call in review.call_args_list], [head, head])
        ci.assert_called_once_with(102, head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("attempt"), [])
        self.assertFalse(self.events("generation")[0]["worker_ran"])
        self.assertEqual(self.events("verify-gate")[0]["head"], head)

    def test_dispatch_refuses_changed_head_before_gate_or_worker(self):
        self.requeue("0" * 40)
        with self.patched(), mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")

    def test_failed_gate_never_repairs_or_bounces(self):
        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "failed")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "retry_gate_fixups") as repair:
            self.process()
        worker.assert_not_called()
        repair.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")
