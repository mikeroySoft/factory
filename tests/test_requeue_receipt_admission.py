"""Owner receipts release only completed elections, never recovery or live ownership."""
import copy
import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import generation, lifecycle
from tests import test_host_claim_interruption, test_requeue_held_pr


class RequeueReceiptAdmissionTest(unittest.TestCase):
    setUp = test_requeue_held_pr.RequeueHeldPRTest.setUp
    dispatcher = test_requeue_held_pr.RequeueHeldPRTest.dispatcher
    launch = test_requeue_held_pr.RequeueHeldPRTest.launch
    transport = test_requeue_held_pr.RequeueHeldPRTest.transport
    requeue = test_requeue_held_pr.RequeueHeldPRTest.requeue
    assert_held = test_requeue_held_pr.RequeueHeldPRTest.assert_held
    assert_resume = test_requeue_held_pr.RequeueHeldPRTest.assert_resume
    post_escalations = test_host_claim_interruption.HostClaimInterruptionTest.post_escalations

    def test_malformed_trusted_receipts_do_not_abort_other_ticket_discovery(self):
        receipt = self.requeue()
        original = json.loads(receipt["body"][len(generation.SHARED_PREFIX):])
        invalid = ["not JSON", "{}", "null", "[]"]
        for field, value in (("repository", "other/repo"), ("ticket", 8),
                             ("actor", "bob"), ("intent", "restart")):
            invalid.append(json.dumps({**original, field: value}))
        provider = self.module.gh_json

        def read(args):
            if any(arg.endswith("/issues/8/comments") for arg in args):
                return [[]]
            return provider(args)

        other = {**copy.deepcopy(self.github.issue), "number": 8, "assignees": [],
                 "labels": [{"name": "ready-for-agent"}]}
        with mock.patch.object(self.module, "list_issues", side_effect=lambda *a: [
            copy.deepcopy(self.github.issue), copy.deepcopy(other),
        ]), mock.patch.object(self.module, "gh_json", side_effect=read):
            for body in invalid:
                with self.subTest(body=body):
                    receipt["body"] = generation.SHARED_PREFIX + body
                    bad, good = self.module.frontier()
                    self.assertEqual(bad.get("held"), "open PR")
                    self.assertNotIn("held", good)
        with self.post_escalations(self.module):
            self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertTrue(any(row.get("event") == "escalate" and
                            "shared requeue decision unavailable" in row.get("reason", "")
                            for row in lifecycle.read_events(self.module.EVENTS)))

    def test_malformed_receipt_refuses_admission_before_stale_claim_cleanup(self):
        self.requeue()["body"] = generation.SHARED_PREFIX + "not JSON"
        self.github.issue["assignees"] = []
        self.github.open_prs = []
        with self.post_escalations(self.module):
            self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn(self.old, self.github.comments)
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertTrue(any(row.get("event") == "escalate" and
                            "shared requeue decision unavailable" in row.get("reason", "")
                            for row in lifecycle.read_events(self.module.EVENTS)))

    def test_live_heartbeat_does_not_depend_on_requeue_timeline(self):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        self.requeue()["body"] = generation.SHARED_PREFIX + "not JSON"
        claim = self.module.HostClaim(7, {**self.old, "nonce": self.old["body"].split("nonce=")[1].split()[0]})
        provider = self.module.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                raise subprocess.CalledProcessError(1, args, stderr="timeline unavailable")
            return provider(args)

        with mock.patch.object(self.module, "gh_json", side_effect=read), \
                mock.patch.object(claim.stopped, "wait", side_effect=[False, True]):
            claim.heartbeat()
        self.assertEqual(self.github.patch_count, 1)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])

    def test_owner_requeue_during_live_attempt_still_escalates_after_interruption(self):
        live = self.github.add_claim("ultron", datetime.now(UTC))
        nonce = live["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="unfinished")
        self.requeue()
        self.assert_held("host claim (ultron)")
        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            with self.post_escalations(self.module):
                self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        [escalation] = [row["body"] for row in self.github.comments
                        if row["body"].startswith("Factory dispatcher escalating:")]
        self.assertIn(f"Factory requeue: nonce={nonce}", escalation)
        self.assertIn("unfinished attempt with an open PR", escalation)
        self.assertEqual(self.github.open_prs, [self.pr])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])

    def test_reposted_decision_cannot_release_a_later_completed_election(self):
        receipt = self.requeue()
        later = self.github.add_claim("ultron", datetime.now(UTC))
        nonce = later["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="later")
        self.module.record("approved", ticket=7, execution_id="later")
        repost = {**copy.deepcopy(receipt), "id": self.github.next_id}
        self.github.next_id += 1
        self.github.comments.append(repost)
        self.timeline.append({"event": "commented", "id": repost["id"]})
        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            self.assert_held()

    def test_unpinned_assigned_verify_only_requeue_resumes_held_draft(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.assert_resume("Verify-only: resume the existing branch without edits.")

    def test_unpinned_assigned_revise_requeue_resumes_held_draft(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.assert_resume("REVISE: apply the required fixes on the existing branch.")


if __name__ == "__main__":
    unittest.main()
