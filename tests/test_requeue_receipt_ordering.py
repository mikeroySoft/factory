"""Shared-intent failures must not preempt recovery or abort unrelated admission."""
import copy
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import generation, lifecycle, manage
from tests import test_requeue_receipt_boundaries


class RequeueReceiptOrderingTest(unittest.TestCase):
    setUp = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.setUp
    dispatcher = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.dispatcher
    launch = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.launch
    transport = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.transport
    requeue = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.requeue
    post_escalations = test_requeue_receipt_boundaries.RequeueReceiptBoundariesTest.post_escalations

    def manager_pass(self, module):
        # The manager visits non-draft PRs before the ticket stage. Admission below
        # still sees the original held draft, which must retain its vetoes.
        pr = {**self.pr, "baseRefName": "main", "isCrossRepository": False,
              "isDraft": False, "labels": [], "reviewDecision": "",
              "headRefOid": "a" * 40, "updatedAt": datetime.now(UTC).isoformat()}
        provider = module.gh_json

        def read(args):
            if args[:2] == ["pr", "list"]:
                return [copy.deepcopy(pr)]
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        observation = {"schema_version": 1, "owner": {"relation": "factory_issue"},
                       "items": [], "coverage": {}, "observation_id": "current-head"}
        with mock.patch.object(manage, "dispatch", module), \
                mock.patch.object(module, "gh_json", side_effect=read), \
                mock.patch.object(manage, "observe_pr", return_value=observation), \
                mock.patch.object(module, "pr_checks", return_value=[{"bucket": "pending"}]):
            manage.frontier_pass()

    def interrupted_after_manager(self, *, unavailable=False):
        live = self.github.add_claim("ultron", datetime.now(UTC))
        nonce = live["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="unfinished")
        receipt = self.requeue()
        self.github.issue["labels"] = [{"name": "ready-for-agent"}]
        self.github.issue["assignees"] = []
        if not unavailable:
            receipt["body"] = generation.SHARED_PREFIX + "not JSON"
        provider = self.module.gh_json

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
            self.manager_pass(self.module)
            self.assertIn({"name": "ready-for-agent"}, self.github.issue["labels"])
            self.assertFalse(any(row.get("event") == "escalate"
                                 for row in lifecycle.read_events(self.module.EVENTS)))
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        [escalation] = [row["body"] for row in self.github.comments
                        if row["body"].startswith("Factory dispatcher escalating:")]
        self.assertIn(f"Factory requeue: nonce={nonce}", escalation)
        self.assertIn("unfinished attempt with an open PR", escalation)
        self.assertIn("local HEAD", escalation)
        self.assertIn("remote agent/7", escalation)
        self.assertIn("local commits not on remote", escalation)
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertTrue((wt / ".git").exists())
        self.assertEqual(self.github.open_prs, [self.pr])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])
        self.assertFalse(any(row.get("event") == "generation"
                             for row in lifecycle.read_events(self.module.EVENTS)))

    def actionable_manager_pass(self, module, *, feedback=False):
        pr = {**self.pr, "baseRefName": "main", "isCrossRepository": False,
              "isDraft": False, "labels": [], "reviewDecision": "",
              "headRefOid": "a" * 40, "updatedAt": datetime.now(UTC).isoformat()}
        provider = module.gh_json

        def read(args):
            if args[:2] == ["pr", "list"]:
                return [copy.deepcopy(pr)]
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        observation = {"schema_version": 1, "owner": {"relation": "factory_issue"},
                       "items": [], "coverage": {}, "observation_id": "current-head"}
        late = [{"kind": "review_comment", "evidence_id": "review-1",
                 "source_revision": "revision-1"}] if feedback else []
        with mock.patch.object(manage, "dispatch", module), \
                mock.patch.object(module, "gh_json", side_effect=read), \
                mock.patch.object(manage, "observe_pr", return_value=observation), \
                mock.patch.object(manage, "undelivered", return_value=late), \
                mock.patch.object(manage, "feedback_packet", return_value="Unresolved review"), \
                mock.patch.object(manage, "released_at", return_value=""), \
                mock.patch.object(module, "pr_checks", return_value=(
                    [] if feedback else [{"bucket": "fail", "name": "test"}])):
            manage.frontier_pass()

    def test_manager_bad_comment_pages_do_not_preempt_unrelated_admission(self):
        provider = self.module.gh_json

        def read(args):
            if any(arg.endswith("/issues/7/comments") for arg in args):
                return [[None]]
            return provider(args)

        with mock.patch.object(self.module, "gh_json", side_effect=read):
            self.manager_pass(self.module)
            self.github.issue = {**self.github.issue, "number": 8, "assignees": [],
                                 "labels": [{"name": "ready-for-agent"}], "comments": []}
            self.github.comments = []
            self.github.open_prs = []
            self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, ["ultron"])

    def test_failing_ci_does_not_preempt_interruption_recovery(self):
        with mock.patch.object(self, "manager_pass", side_effect=self.actionable_manager_pass):
            self.interrupted_after_manager()

    def test_unresolved_feedback_does_not_preempt_interruption_recovery(self):
        with mock.patch.object(
            self, "manager_pass",
            side_effect=lambda module: self.actionable_manager_pass(module, feedback=True),
        ):
            self.interrupted_after_manager(unavailable=True)

    def test_manager_before_ticket_preserves_interruption_with_malformed_receipt(self):
        self.interrupted_after_manager()

    def test_manager_before_ticket_preserves_interruption_with_unavailable_timeline(self):
        self.interrupted_after_manager(unavailable=True)

    def test_manager_before_ticket_preserves_live_claim_with_malformed_receipt(self):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        self.requeue()["body"] = generation.SHARED_PREFIX + "not JSON"
        before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
        with self.post_escalations(self.module):
            self.manager_pass(self.module)
            [issue] = self.module.frontier()
            self.assertEqual(issue.get("held"), "host claim (ultron)")
            self.module.process_ticket(issue, 1, False)
        self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)
        self.assertEqual(self.launched, [])

    def test_manager_before_ticket_preserves_foreign_claim_with_malformed_receipt(self):
        foreign = self.dispatcher("tank")
        provider = foreign.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        self.enterContext(mock.patch.object(foreign, "gh_json", side_effect=read))
        self.requeue()["body"] = generation.SHARED_PREFIX + "not JSON"
        before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
        self.manager_pass(foreign)
        [issue] = foreign.frontier()
        self.assertEqual(issue.get("held"), "open PR")
        foreign.process_ticket(issue, 1, False)
        self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)
        self.assertEqual(self.launched, [])

    def unassigned_shared_failure(self, failure):
        receipt = self.requeue()
        self.github.issue["labels"] = [{"name": "ready-for-agent"}]
        self.github.issue["assignees"] = []
        if failure == "receipt":
            receipt["body"] = generation.SHARED_PREFIX + "not JSON"
        provider = self.module.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                if failure == "timeline":
                    raise OSError("timeline unavailable")
                if failure == "timeline_shape":
                    return [[None]]
            return provider(args)

        with mock.patch.object(self.module, "gh_json", side_effect=read), \
                self.post_escalations(self.module):
            self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn(self.old, self.github.comments)
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertTrue(any(row.get("event") == "escalate" and
                            "shared requeue decision unavailable" in row.get("reason", "")
                            for row in lifecycle.read_events(self.module.EVENTS)))
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])
        # A shared-intent failure must return to the pass, leaving another ticket runnable.
        self.github.issue = {**self.github.issue, "number": 8, "assignees": [],
                             "labels": [{"name": "ready-for-agent"}], "comments": []}
        self.github.comments = []
        self.github.open_prs = []
        self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, ["ultron"])

    def test_unpinned_unassigned_malformed_receipt_does_not_abort_admission_pass(self):
        self.unassigned_shared_failure("receipt")

    def test_unpinned_unassigned_unavailable_timeline_does_not_abort_admission_pass(self):
        self.unassigned_shared_failure("timeline")

    def test_unpinned_unassigned_malformed_timeline_does_not_abort_admission_pass(self):
        self.unassigned_shared_failure("timeline_shape")

    def discovery_with_bad_rows(self, endpoint):
        self.requeue()
        provider = self.module.gh_json
        other = {**copy.deepcopy(self.github.issue), "number": 8, "assignees": [],
                 "labels": [{"name": "ready-for-agent"}]}
        before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
        for malformed in ({"message": "unavailable"}, [None], [[None]]):
            with self.subTest(endpoint=endpoint, response=malformed):
                def read(args, malformed=malformed):
                    if any(arg.endswith("/issues/8/comments") for arg in args):
                        return [[]]
                    if any(arg.endswith(f"/issues/7/{endpoint}") for arg in args):
                        return malformed
                    return provider(args)

                with mock.patch.object(self.module, "gh_json", side_effect=read), \
                        mock.patch.object(self.module, "list_issues", side_effect=lambda *a: [
                            copy.deepcopy(self.github.issue), copy.deepcopy(other),
                        ]):
                    bad, good = self.module.frontier()
                self.assertIn("held", bad)
                if endpoint == "timeline":
                    self.assertEqual(bad["held"], "open PR")
                self.assertNotIn("held", good)
                self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)
        self.assertEqual(self.launched, [])

    def test_malformed_timeline_pages_hold_only_affected_frontier_ticket(self):
        self.discovery_with_bad_rows("timeline")

    def test_malformed_comment_pages_hold_only_affected_frontier_ticket(self):
        self.discovery_with_bad_rows("comments")

    def test_deeply_nested_receipt_holds_only_affected_frontier_ticket(self):
        receipt = self.requeue()
        receipt["body"] = generation.SHARED_PREFIX + "[" * 10000 + "0" + "]" * 10000
        other = {**copy.deepcopy(self.github.issue), "number": 8, "assignees": [],
                 "labels": [{"name": "ready-for-agent"}]}
        provider = self.module.gh_json

        def read(args):
            if any(arg.endswith("/issues/8/comments") for arg in args):
                return [[]]
            return provider(args)

        with mock.patch.object(self.module, "gh_json", side_effect=read), \
                mock.patch.object(self.module, "list_issues", return_value=[
                    copy.deepcopy(self.github.issue), other,
                ]):
            bad, good = self.module.frontier()
        self.assertIn("held", bad)
        self.assertNotIn("held", good)
        self.assertEqual(good["number"], 8)
        self.assertEqual(self.launched, [])


if __name__ == "__main__":
    unittest.main()
