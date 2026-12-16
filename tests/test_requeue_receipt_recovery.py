"""Repeated owner releases and interruption recovery remain independent of receipts."""
import copy
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import actions, decisions, generation
from tests import test_requeue_receipt_boundaries


class RequeueReceiptRecoveryTest(unittest.TestCase):
    setUp = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.setUp
    dispatcher = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.dispatcher
    launch = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.launch
    transport = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.transport
    requeue = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.requeue
    assert_held = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.assert_held
    same_login_requeue = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.same_login_requeue
    post_escalations = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.post_escalations

    def repeat_requeue(self, instructions):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        first = self.same_login_requeue()
        self.assert_held("host claim (ultron)")
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.timeline.append({"event": "labeled", "label": {"name": "ready-for-human"},
                              "actor": {"login": "alice"}})
        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            with mock.patch.object(decisions, "_run", side_effect=self.transport):
                preview = actions.prepare(self.module.cfg, "requeue_agent", {
                    "number": 7, "intent": "resume", "comment": instructions,
                }, caller="mcp")
                receipt = decisions.apply(self.module.cfg, preview["proposal_id"],
                                          preview["confirmation"])
            self.assertEqual(receipt["status"], "success", receipt)
            shared = generation.shared_requeue(self.github.comments, self.timeline,
                                                self.module.REPO, 7)
            self.assertIsNotNone(shared)
            self.assertNotEqual(shared["decision"], first["decision"])
            self.assertEqual(shared["decision"], preview["proposal_id"])
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            with mock.patch.object(self.module, "worker_round",
                                   wraps=self.module.worker_round) as worker:
                self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["ultron"])
        self.assertIn(instructions, [row["body"] for row in worker.call_args.kwargs["comments"]])
        self.assertNotIn(self.old, self.github.comments)

    def test_second_unassigned_verify_only_requeue_resumes_held_draft(self):
        self.repeat_requeue("Verify-only: resume the existing branch without edits.")

    def test_second_unassigned_revise_requeue_resumes_held_draft(self):
        self.repeat_requeue("REVISE: fix the reviewer findings on the existing branch.")

    def interrupted_with_bad_intent(self, *, unassigned=False, pinned=False, unavailable=False):
        live = self.github.add_claim("ultron", datetime.now(UTC))
        nonce = live["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="unfinished")
        receipt = self.requeue()
        if not pinned:
            self.github.issue["labels"] = [{"name": "ready-for-agent"}]
        if unassigned:
            self.github.issue["assignees"] = []
        provider = self.module.gh_json
        if not unavailable:
            receipt["body"] = generation.SHARED_PREFIX + "not JSON"

        def read(args):
            if unavailable and any(arg.endswith("/timeline") for arg in args):
                raise subprocess.CalledProcessError(1, args, stderr="timeline unavailable")
            return provider(args)

        wt = self.module.FACTORY / "wt-7"
        (wt / ".git").touch()
        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock, \
                mock.patch.object(self.module, "gh_json", side_effect=read), \
                self.post_escalations(self.module):
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        [escalation] = [row["body"] for row in self.github.comments
                        if row["body"].startswith("Factory dispatcher escalating:")]
        self.assertIn(f"Factory requeue: nonce={nonce}", escalation)
        self.assertIn("unfinished attempt with an open PR", escalation)
        self.assertIn("local HEAD", escalation)
        self.assertIn("remote agent/7", escalation)
        self.assertIn("local commits not on remote", escalation)
        self.assertTrue((wt / ".git").exists())
        self.assertEqual(self.github.open_prs, [self.pr])

    def test_malformed_receipt_preserves_assigned_interruption_recovery(self):
        self.interrupted_with_bad_intent()

    def test_malformed_receipt_preserves_unassigned_interruption_recovery(self):
        self.interrupted_with_bad_intent(unassigned=True)

    def test_malformed_receipt_preserves_pinned_interruption_recovery(self):
        self.interrupted_with_bad_intent(pinned=True)

    def test_unavailable_timeline_preserves_assigned_interruption_recovery(self):
        self.interrupted_with_bad_intent(unavailable=True)

    def test_unavailable_timeline_preserves_unassigned_interruption_recovery(self):
        self.interrupted_with_bad_intent(unassigned=True, unavailable=True)

    def test_unavailable_timeline_preserves_pinned_interruption_recovery(self):
        self.interrupted_with_bad_intent(pinned=True, unavailable=True)

    def test_unconfigured_requeue_retaining_earlier_assignee_publishes_receipt(self):
        self.module.cfg.host_name = None
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.github.issue["assignees"] = [{"login": "aaron"}]
        with mock.patch.object(decisions, "_run", side_effect=self.transport):
            preview = actions.prepare(self.module.cfg, "requeue_agent",
                                      {"number": 7, "intent": "resume"}, caller="mcp")
            receipt = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        self.assertEqual(self.github.issue["assignees"], [{"login": "aaron"}])
        shared = generation.shared_requeue(self.github.comments, self.timeline, self.module.REPO, 7)
        self.assertIsNotNone(shared)
        self.assertEqual(shared["decision"], preview["proposal_id"])

    def test_lexically_later_foreign_host_cannot_release_owner_hold(self):
        foreign = self.dispatcher("zeta")
        provider = foreign.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        self.requeue()
        before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
        with mock.patch.object(foreign, "gh_json", side_effect=read):
            [issue] = foreign.frontier()
            self.assertEqual(issue.get("held"), "open PR")
            foreign.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)


if __name__ == "__main__":
    unittest.main()
