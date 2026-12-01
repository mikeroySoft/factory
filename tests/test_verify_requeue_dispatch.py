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

    def test_revise_never_starts_a_review_bounce(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "review", return_value=("REVISE", "required fix")), \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "review_revise")

    def test_non_green_exact_head_ci_prevents_approval(self):
        head = self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "pending"}]) as ci:
            self.process()
        worker.assert_not_called()
        ci.assert_called_once_with(102, head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "ci_failed")

    def test_head_changed_during_gate_refuses_reviews_and_approval(self):
        self.requeue()

        def changed(*args, **kwargs):
            fixture.git(self.origin, "checkout", "-q", "agent/9")
            fixture.git(self.origin, "commit", "-q", "--allow-empty", "-m", "racing push")
            fixture.git(self.origin, "checkout", "-q", "main")
            return True, "gate ok"

        with self.patched(), mock.patch.object(dispatch, "run_gate", side_effect=changed), \
                mock.patch.object(dispatch, "review") as review, \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        review.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_verify_does_not_require_an_available_worker(self):
        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "gate failed")) as gate, \
                mock.patch.object(dispatch, "fallback_worker", side_effect=AssertionError("worker selection forbidden")):
            self.process()
        gate.assert_called_once()
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")

    def test_verify_generation_never_refreshes_to_a_new_head(self):
        self.requeue()
        with self.patched():
            dispatch.observe_owner_requeue(9, self.github.issue())
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")

    def test_manager_fix_refuses_a_failed_verify_generation(self):
        from factory import manage

        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "failed")):
            self.process()
        packet = self.cfg.factory / "manager-packet.md"
        packet.write_text("Repair the gate")
        with self.patched(), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "push_agent") as push:
            with self.assertRaisesRegex(ValueError, "verify"):
                manage.apply(9, self.github.issue(), "FIX", "", {
                    "worker": "default", "guidance": "Repair the gate",
                }, packet)
        worker.assert_not_called()
        push.assert_not_called()
        self.assertEqual(self.events("attempt"), [])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_manager_fix_refuses_verify_before_a_generation_is_opened(self):
        from factory import manage

        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "worker_round") as worker:
            with self.assertRaisesRegex(ValueError, "verify"):
                manage.apply(9, self.github.issue(), "FIX", "", {
                    "worker": "default", "guidance": "Repair the gate",
                }, self.cfg.factory / "unused-packet.md")
        worker.assert_not_called()
        self.assertEqual(self.events("generation"), [])

    def test_verify_without_escalation_history_cannot_fall_back_to_a_worker(self):
        self.requeue()
        [decision] = self.events("human-decision")
        dispatch.EVENTS.unlink()
        lifecycle.append(dispatch.EVENTS, decision)
        with self.patched(), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_owner_requeue_none_cannot_downgrade_verify_to_resume(self):
        from factory import generation

        self.requeue()
        with self.patched(), mock.patch.object(generation, "owner_requeue", return_value=None), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_skipped_checks_do_not_block_passing_exact_head_ci(self):
        head = self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[
                    {"name": "ci", "bucket": "pass"}, {"name": "optional", "bucket": "skipping"},
                ]) as ci:
            self.process()
        worker.assert_not_called()
        ci.assert_called_once_with(102, head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertTrue(self.events("verify-ci")[-1]["passed"])

    def test_only_skipped_checks_are_not_green_ci(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "skipping"}]):
            self.process()
        worker.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "ci_failed")
