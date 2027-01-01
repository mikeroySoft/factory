"""Manager outcomes cannot overwrite a claim acquired during the pass."""
from datetime import UTC, datetime
from unittest import TestCase, mock

from factory import dispatch, manage
from tests import test_frontier
from tests.test_frontier import H, claim_comment, pr_row


class ManagerOwnershipTest(TestCase):
    setUp = test_frontier.FrontierTest.setUp
    gh_json = test_frontier.FrontierTest.gh_json
    fake_run = test_frontier.FrontierTest.fake_run
    read = test_frontier.FrontierTest.read
    events = test_frontier.FrontierTest.events
    escalations = test_frontier.FrontierTest.escalations
    approved_head = test_frontier.FrontierTest.approved_head
    quiet_provider = test_frontier.FrontierTest.quiet_provider

    def acquire(self, host):
        self.claim_comments.append(claim_comment(1, host, datetime.now(UTC)))

    def test_live_claim_arriving_during_failing_ci_release_read_blocks_escalation(self):
        self.cfg.host_name = "ultron"
        dispatch.record("claimed", ticket=79)
        self.quiet_provider()

        def release(_):
            self.acquire("ultron")
            return ""

        with mock.patch.object(manage, "released_at", side_effect=release) as timeline, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "fail", "name": "gate"}]):
            manage.frontier_pass()
        timeline.assert_called_once_with(79)
        self.assertEqual(self.escalations(), [])
        self.assertEqual(self.mutations, [])

    def test_live_claim_arriving_with_unresolved_feedback_does_not_spend_delivery(self):
        self.cfg.host_name = "ultron"
        dispatch.record("claimed", ticket=79)
        self.quiet_provider()
        self.provider.thread["isResolved"] = False

        def checks(_, __):
            self.acquire("zeta")
            return []

        with mock.patch.object(dispatch, "pr_checks", side_effect=checks) as provider:
            manage.frontier_pass()
        provider.assert_called_once_with(80, H)
        self.assertEqual(self.escalations(), [])
        self.assertFalse(any(row.get("event") == "feedback-delivered" for row in self.events()))
        self.assertEqual(self.mutations, [])

    def test_live_claim_arriving_during_pr_model_discards_approval(self):
        self.cfg.host_name = "ultron"
        self.cfg.manager_review = "all"
        self.quiet_provider()
        self.approved_head(H)
        self.manager_output = "DECISION: APPROVE\nLooks right"

        def run(cmd, *args, **kwargs):
            if cmd[0] == "manager-stub":
                self.acquire("ultron")
            return self.fake_run(cmd, *args, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=run):
            manage.frontier_pass()
        self.assertTrue(self.claim_comments)
        self.assertFalse(any(row.get("event") == "manage" for row in self.events()))
        self.assertEqual(self.mutations, [])

    def ready_escalation(self):
        self.cfg.host_name = "ultron"
        self.issue_labels = ["ready-for-human"]
        packet = self.cfg.factory / "escalation.md"
        packet.write_text("Existing escalation packet")
        dispatch.record("escalate", ticket=79, packet=str(packet), round=1, reason="existing failure")
        self.enterContext(mock.patch.object(dispatch, "list_issues", return_value=[self.gh_json(["issue", "view"])]))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=None))
        self.enterContext(mock.patch.object(manage, "human_activity", return_value=False))
        return packet

    def test_live_claim_arriving_during_escalation_model_blocks_retry(self):
        self.ready_escalation()
        self.manager_output = "DECISION: RETRY\nTry again"

        def run(cmd, *args, **kwargs):
            if cmd[0] == "manager-stub":
                self.acquire("ultron")
            return self.fake_run(cmd, *args, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=run):
            manage.escalation_pass()
        self.assertTrue(self.claim_comments)
        self.assertFalse(any(row.get("event") == "manage" for row in self.events()))
        self.assertEqual(self.mutations, [])

    def test_claim_acquired_during_worker_check_leaves_escalation_fix_pending(self):
        packet = self.ready_escalation()
        dispatch.record("manage", ticket=79, round=1, decision="FIX", packet=str(packet))
        dispatch.record("manage-pending", ticket=79, round=1, decision="FIX", packet=str(packet),
                        worker="default", guidance="Address feedback")

        def fallback(_):
            self.acquire("ultron")
            return "default"

        with mock.patch.object(dispatch, "fallback_worker", side_effect=fallback) as worker, \
                mock.patch.object(manage, "apply_fix") as fix:
            manage.escalation_pass()
        worker.assert_called_once_with("default")
        fix.assert_not_called()
        self.assertIsNotNone(manage.pending_fix(self.events(), round=1, pr=None))

    def test_bad_ownership_pages_do_not_preempt_the_next_pr(self):
        self.cfg.host_name = "ultron"
        dispatch.record("claimed", ticket=79)
        self.quiet_provider()
        bad = {**pr_row(), "number": 82, "headRefName": "agent/81"}

        def read(args):
            if args[:2] == ["pr", "list"]:
                return [bad, self.pr]
            if args[-1] == "repos/example/project/issues/81/comments":
                return ["not a comment page"]
            return self.gh_json(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=read), \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "fail", "name": "gate"}]):
            manage.frontier_pass()
        self.assertEqual([row["ticket"] for row in self.escalations()], [79])
