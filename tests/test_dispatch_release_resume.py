"""A released assignment leaves the claim comment able to prove the election it belongs to."""
from __future__ import annotations

import copy
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest import mock

from factory import actions, decisions
from tests import test_host_claims, test_requeue_held_pr


class ReleasedElectionResumeTest(unittest.TestCase):
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def setUp(self):
        test_host_claims.HostClaimRaceTest.setUp(self)
        self.label_events, self.timeline = [], []
        self.github.issue.update({"updatedAt": "2026-12-14T00:00:00Z",
                                  "url": "https://github.com/local/claims/issues/7"})
        self.pr = {"number": 70, "title": "Fix", "headRefName": "agent/7", "headRefOid": "a" * 40,
                   "baseRefName": "main", "state": "OPEN", "isDraft": False, "reviewDecision": "",
                   "isCrossRepository": False,
                   "updatedAt": "2026-12-14T00:00:00Z", "labels": [{"name": "factory-held"}]}
        self.module = module = self.dispatcher("tank")
        provider = module.gh_json

        def read(args):
            if args[0] == "api" and any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        def publish(*args, **kwargs):
            self.github.open_prs = [self.pr]
            return True

        self.enterContext(mock.patch.object(module, "gh_json", side_effect=read))
        self.enterContext(mock.patch.object(module, "push_and_pr", side_effect=publish))
        with mock.patch.object(module, "approve_pr", return_value=module.ApprovalOutcome.HELD):
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [])
        [self.claim] = self.github.comments
        self.claim["author_association"] = "MEMBER"
        # The claim's TTL has passed by the time a person lifts the hold.
        nonce, at = self.claim["body"].split("nonce=")[1].split("\n")[0].split(" at=")
        past = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        self.claim.update(body=self.claim["body"].replace(at, past), created_at=past)
        self.nonce = nonce

    def transport(self, argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), "")
        if argv[:3] == ["gh", "pr", "edit"]:
            self.pr["labels"] = []
            return subprocess.CompletedProcess(argv, 0, "", "")
        if any(arg.endswith("/timeline") for arg in argv):
            rows = self.timeline if "page=1" in argv else []
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        if argv[:3] == ["gh", "issue", "edit"] and "--remove-label" in argv and "--add-label" not in argv:
            self.timeline.append({"event": "unlabeled", "label": {"name": "ready-for-agent"},
                                  "actor": {"login": "alice"}})
        return test_requeue_held_pr.RequeueHeldPRTest.transport(self, argv, **kwargs)

    def decide(self, action, **args):
        with mock.patch.object(decisions, "_run", side_effect=self.transport):
            preview = actions.prepare(self.module.cfg, action, args, caller="mcp")
            receipt = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        return [change for effect in preview["effects"] for change in effect["changes"]]

    def resumes(self):
        with redirect_stdout(StringIO()):
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["tank", "tank"])
        self.assertEqual(self.github.issue["assignees"], [])

    def test_lifting_a_held_completed_pr_resumes_it_on_the_owning_host(self):
        self.assertEqual(self.module.frontier()[0]["held"], "open PR")
        changes = self.decide("lift_pr_hold", number=70)
        self.assertFalse(any("Skip issue resume" in change for change in changes), changes)
        self.assertEqual(self.pr["labels"], [])
        self.resumes()

    def test_requeue_resumes_it_even_when_only_the_deciding_actor_is_assigned(self):
        for assignees in ([], [{"login": "alice"}]):
            with self.subTest(assignees=assignees):
                self.setUp()
                self.github.issue["labels"] = [{"name": "ready-for-human"}, {"name": "host:tank"}]
                self.github.issue["assignees"] = list(assignees)
                self.decide("requeue_agent", number=7, intent="resume")
                self.resumes()

    def test_fresh_decision_can_resume_an_open_pr_after_its_claim_expires(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}, {"name": "host:tank"}]
        self.decide("requeue_agent", number=7, intent="fresh")
        with mock.patch.object(self.module, "restart_worktree",
                               return_value=self.module.FACTORY / "wt-7") as restart, \
                mock.patch.object(self.module, "approve_pr", wraps=self.module.approve_pr) as approve:
            self.resumes()
        restart.assert_called_once_with(7, 1)
        approve.assert_called_once_with(7, "a" * 40)

    def test_single_host_can_requeue_an_open_pr_without_a_host_election(self):
        self.github.comments.clear()
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.module = self.dispatcher(None)
        read = self.module.gh_json
        with mock.patch.object(self.module, "gh_json", side_effect=lambda args: (
                [self.timeline] if args[0] == "api" and any(arg.endswith("/timeline") for arg in args)
                else read(args))):
            self.decide("requeue_agent", number=7, intent="resume")
            [candidate] = self.module.frontier()
            self.assertNotIn("held", candidate)
            self.module.process_ticket(candidate, 1, False)
            self.assertIn("held", self.module.frontier()[0])
        self.assertEqual(self.launched, ["tank", None])

    def test_single_host_can_lift_a_held_pr_and_resume_the_linked_issue(self):
        self.github.comments.clear()
        self.github.issue["labels"] = [{"name": "ready-for-agent"}]
        self.module = self.dispatcher(None)
        read = self.module.gh_json
        with mock.patch.object(self.module, "gh_json", side_effect=lambda args: (
                [self.timeline] if args[0] == "api" and any(arg.endswith("/timeline") for arg in args)
                else read(args))):
            changes = self.decide("lift_pr_hold", number=70)
            self.assertFalse(any("Skip issue resume" in change for change in changes))
            self.assertEqual(self.pr["labels"], [])
            [candidate] = self.module.frontier()
            self.assertNotIn("held", candidate)
            self.module.process_ticket(candidate, 1, False)
            self.assertIn("held", self.module.frontier()[0])
        self.assertEqual(self.launched, ["tank", None])

    def test_untrusted_or_ambiguous_released_claims_prove_no_election(self):
        def election(*comments):
            self.github.comments = list(comments)
            with mock.patch.object(decisions, "_run", side_effect=self.transport):
                return decisions._resume_election(
                    self.module.cfg, 7, [], float("inf"), expired_only=True)
        genuine = self.claim
        unassigned = (None, "linked issue does not have exactly one assignee")
        for trusted in ("OWNER", "MEMBER", "COLLABORATOR"):
            self.assertEqual(election({**genuine, "author_association": trusted}), (self.nonce, None))
        outsider = {**genuine, "id": 99, "user": {"login": "mallory"}, "author_association": "NONE"}
        self.assertEqual(election(genuine, outsider), (self.nonce, None))
        remark = {**outsider, "author_association": "MEMBER",
                  "body": "Factory claim: looks wrong\nFactory assignment: released"}
        self.assertEqual(election(genuine, remark), (self.nonce, None))
        for comments in (
            [outsider],
            [{**genuine, "body": genuine["body"].partition("\n")[0]}],
            [{**genuine, "body": "quoted " + genuine["body"]}], [{**genuine, "body": None}], [],
        ):
            self.assertEqual(election(*comments), unassigned, comments)
        self.assertEqual(election(genuine, {**outsider, "author_association": "MEMBER"}),
                         (None, "linked issue has ambiguous released-claim authors"))

    def test_current_approval_vetoes_an_authenticated_resume_and_push(self):
        self.decide("lift_pr_hold", number=70)
        [candidate] = self.module.frontier()
        self.assertNotIn("held", candidate)
        self.pr["labels"] = [{"name": "factory-approved"}]
        self.assertEqual(self.module.frontier()[0]["held"], "open agent PR #70")
        for forced in (False, True):
            self.module.process_ticket(candidate, 1, False, forced=forced)
        self.assertEqual(self.launched, ["tank"])
        self.assertIsNone(self.module.push_agent(self.module.FACTORY / "wt-7", 7, "a" * 40, check=False))
        self.assertFalse(any(args[:2] == ["git", "push"] for _, args in self.github.calls))

    def test_lift_cannot_resume_a_different_pr_on_the_same_branch(self):
        self.decide("lift_pr_hold", number=70)
        self.pr["number"] = 71
        self.assertEqual(self.module.frontier()[0]["held"], "open PR")
        self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
        self.assertEqual(self.launched, ["tank"])


if __name__ == "__main__":
    unittest.main()
