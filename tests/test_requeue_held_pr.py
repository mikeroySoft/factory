"""Confirmed owner requeues resume held draft PRs without releasing live ownership."""
import copy
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import actions, decisions, generation, lifecycle, manage
from tests import test_host_claims, test_requeue_host_pin


class RequeueHeldPRTest(unittest.TestCase):
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def setUp(self):
        test_host_claims.HostClaimRaceTest.setUp(self)
        self.label_events = []
        self.timeline = []
        self.old = self.github.add_claim("ultron", datetime.now(UTC) - timedelta(hours=3))
        self.github.issue.update({
            "labels": [{"name": "ready-for-human"}, {"name": "host:ultron"}],
            "updatedAt": "2026-12-14T00:00:00Z",
            "url": "https://github.com/local/claims/issues/7",
        })
        self.pr = {"number": 70, "headRefName": "agent/7", "state": "OPEN",
                   "isDraft": True, "labels": [{"name": "factory-held"}]}
        self.github.open_prs = [self.pr]
        self.module = self.dispatcher("ultron")
        provider = self.module.gh_json

        def read(args):
            if args[0] == "api" and any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        self.enterContext(mock.patch.object(self.module, "gh_json", side_effect=read))

    def transport(self, argv, **kwargs):
        result = test_requeue_host_pin.RequeueHostPinTest.transport(self, argv, **kwargs)
        if argv[:3] == ["gh", "issue", "comment"]:
            comment = self.github.comments[-1]
            comment.update(user={"login": "alice"}, author_association="OWNER")
            self.timeline.append({"event": "commented", "id": comment["id"]})
            self.github.issue["comments"].append({
                "body": comment["body"], "author": {"login": "alice"},
            })
        elif argv[:3] == ["gh", "issue", "edit"] and "--add-label" in argv:
            self.timeline.append({"event": "labeled", "label": {"name": "ready-for-agent"},
                                  "actor": {"login": "alice"}})
        return result

    def requeue(self, comment="Verify-only: resume the existing branch without edits."):
        with mock.patch.object(decisions, "_run", side_effect=self.transport):
            preview = actions.prepare(self.module.cfg, "requeue_agent",
                                      {"number": 7, "intent": "resume", "comment": comment},
                                      caller="mcp")
            receipt = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        # Requeue unassigns its human actor, not the shared factory account.
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        return next(row for row in self.github.comments
                    if row["body"].startswith(generation.SHARED_PREFIX))

    def assert_held(self, reason="open PR"):
        before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
        [issue] = self.module.frontier()
        self.assertEqual(issue.get("held"), reason)
        self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)

    def test_verify_only_requeue_starts_with_stale_claim_and_held_draft_pr(self):
        self.assert_resume("Verify-only: resume the existing branch without edits.")

    def test_revise_requeue_starts_with_stale_claim_and_held_draft_pr(self):
        self.assert_resume("REVISE: address the required reviewer fixes on the existing branch.")

    def test_requeue_without_host_label_retains_factory_assignee_and_resumes(self):
        self.github.issue["labels"].remove({"name": "host:ultron"})
        self.assert_resume("Resume without a host label.")

    def test_already_consumed_requeue_cannot_release_next_election(self):
        self.assert_resume("Verify-only.")
        [receipt] = [row for row in self.github.comments
                     if row["body"].startswith(generation.SHARED_PREFIX)]
        later = self.github.add_claim("ultron", datetime.now(UTC) + timedelta(hours=3))
        nonce = later["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="later")
        self.module.record("approved", ticket=7, execution_id="later")
        self.github.comments.remove(receipt)
        self.repost(receipt)
        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=6)
            [issue] = self.module.frontier()
            self.assertEqual(issue.get("held"), "open PR")
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["ultron"])
        self.assertEqual(len([row for row in lifecycle.read_events(self.module.EVENTS)
                              if row.get("event") == "generation"]), 1)

    def assert_resume(self, instructions):
        self.requeue(instructions)
        [issue] = self.module.frontier()
        self.assertNotIn("held", issue)
        with mock.patch.object(self.module, "worker_round", wraps=self.module.worker_round) as worker, \
                mock.patch.object(self.module, "pr_gate_and_review",
                                  wraps=self.module.pr_gate_and_review) as review, \
                mock.patch.object(self.module, "restart_worktree") as restart:
            self.module.process_ticket(issue, 1, False)
        restart.assert_not_called()
        self.assertEqual(self.launched, ["ultron"])
        self.assertIn(instructions, [row["body"] for row in worker.call_args.kwargs["comments"]])
        review.assert_called_once()
        self.assertEqual(self.github.open_prs, [self.pr])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])
        self.assertNotIn(self.old, self.github.comments)
        rows = lifecycle.read_events(self.module.EVENTS)
        self.assertEqual([row["intent"] for row in rows if row.get("event") == "generation"], ["resume"])
        self.assertEqual(len([row for row in rows if row.get("event") == "claimed"]), 2)

    def test_requeue_does_not_release_live_claim(self):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        self.requeue()
        self.assert_held("host claim (ultron)")

    def test_manager_holds_live_claim_with_failing_ci(self):
        self.assert_manager_holds(feedback=False)

    def test_manager_holds_live_claim_with_unresolved_feedback(self):
        self.assert_manager_holds(feedback=True)

    def assert_manager_holds(self, *, feedback):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        self.github.issue["labels"][0] = {"name": "ready-for-agent"}
        self.assert_manager_unchanged(feedback=feedback)
        self.assert_held("host claim (ultron)")

    def test_manager_leaves_interrupted_claim_for_dispatch_even_with_bad_receipt(self):
        self.github.add_claim("ultron", datetime.now(UTC) - timedelta(minutes=30))
        self.requeue()["body"] = generation.SHARED_PREFIX + "{"
        provider = self.module.gh_json

        def no_timeline(args):
            if any(arg.endswith("/timeline") for arg in args):
                self.fail("interruption recovery must not read owner requeue evidence")
            return provider(args)

        with mock.patch.object(self.module, "datetime", wraps=datetime) as clock, \
                mock.patch.object(self.module, "gh_json", side_effect=no_timeline):
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            self.assert_manager_unchanged(feedback=False)
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            with mock.patch.object(self.module, "escalate") as escalate:
                self.module.process_ticket(issue, 1, False)
            escalate.assert_called_once()
            self.assertIn("unfinished attempt with an open PR", escalate.call_args.args[1])
        self.assertEqual(self.launched, [])

    def assert_manager_unchanged(self, *, feedback):
        pr = {**self.pr, "baseRefName": "main", "isCrossRepository": False,
              "isDraft": False, "labels": [], "reviewDecision": "",
              "headRefOid": "a" * 40, "updatedAt": datetime.now(UTC).isoformat()}
        provider = self.module.gh_json
        before = copy.deepcopy((self.github.issue, self.github.comments))
        with mock.patch.object(manage, "dispatch", self.module), \
                mock.patch.object(self.module, "gh_json", side_effect=lambda args: (
                    [pr] if args[:2] == ["pr", "list"] else provider(args)
                )), \
                mock.patch.object(manage, "observe_pr", return_value={
                    "owner": {"relation": "factory_issue"}, "observation_id": "current-head",
                }), \
                mock.patch.object(manage, "undelivered", return_value=[
                    {"kind": "review_comment", "evidence_id": "review-1", "source_revision": "rev-1"},
                ] if feedback else []), \
                mock.patch.object(manage, "feedback_packet", return_value="Unresolved review"), \
                mock.patch.object(manage, "released_at", return_value=""), \
                mock.patch.object(self.module, "pr_checks", return_value=(
                    [] if feedback else [{"bucket": "fail", "name": "test"}]
                )), \
                mock.patch.object(self.module, "escalate") as escalate:
            manage.frontier_pass()
        escalate.assert_not_called()
        self.assertEqual((self.github.issue, self.github.comments), before)

    def test_foreign_host_sorting_after_owner_cannot_resume(self):
        self.requeue()
        foreign = self.dispatcher("zeta")
        [issue] = foreign.frontier()
        self.assertEqual(issue.get("held"), "open PR")
        foreign.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])

    def test_foreign_host_label_holds_owner_recovery(self):
        self.requeue()
        self.github.issue["labels"].append({"name": "host:zeta"})
        self.assert_held("host label (zeta)")

    def test_without_requeue_completed_claim_keeps_open_pr_hold(self):
        self.github.issue["labels"][0] = {"name": "ready-for-agent"}
        self.assert_held()

    def test_untrusted_requeue_receipt_cannot_release_claim(self):
        self.requeue()["author_association"] = "NONE"
        self.assert_held()

    def test_unconfirmed_requeue_receipt_cannot_release_claim(self):
        self.requeue()
        self.timeline[-1]["actor"]["login"] = "someone-else"
        self.assert_held()

    def test_old_requeue_does_not_release_a_later_completed_election(self):
        receipt = self.requeue()
        later = self.github.add_claim("ultron", datetime.now(UTC) - timedelta(minutes=30))
        clock = self.enterContext(mock.patch.object(self.module, "datetime", wraps=datetime))
        clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
        nonce = later["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="later")
        self.module.record("approved", ticket=7, execution_id="later")
        self.assert_held()
        self.repost(receipt)
        self.assert_held()

    def repost(self, receipt):
        repost = {**receipt, "id": self.github.next_id}
        self.github.comments.append(repost)
        self.timeline.extend([
            {"event": "commented", "id": repost["id"]},
            {"event": "labeled", "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}},
        ])

    def test_bad_requeue_evidence_does_not_stop_unrelated_tickets(self):
        receipt = self.requeue()
        original = receipt["body"]
        provider = self.module.gh_json
        bad_pr = {**self.pr, "isDraft": False, "baseRefName": "main",
                  "isCrossRepository": False, "reviewDecision": ""}
        other_pr = {**bad_pr, "number": 80, "headRefName": "agent/8",
                    "headRefOid": "a" * 40, "updatedAt": datetime.now(UTC).isoformat()}
        other = {**self.github.issue, "number": 8, "labels": [{"name": "ready-for-agent"}],
                 "assignees": []}

        for failure in ("comments", "timeline", "json", "deep_json", "transport"):
            with self.subTest(failure=failure):
                malformed = {"json": "{", "deep_json": "[" * 10000}
                receipt["body"] = generation.SHARED_PREFIX + malformed[failure] if failure in malformed else original

                def read(args, failure=failure):
                    if args[:2] == ["pr", "list"] and "--head" not in args:
                        return [bad_pr, other_pr]
                    if any(arg.endswith("/issues/8/comments") for arg in args):
                        return [[]]
                    if args[:3] == ["issue", "view", "8"]:
                        return copy.deepcopy(other)
                    if any(arg.endswith(f"/issues/7/{failure}") for arg in args):
                        return [[None]]
                    if failure == "transport" and any(arg.endswith("/issues/7/timeline") for arg in args):
                        raise subprocess.CalledProcessError(1, args)
                    return provider(args)

                with mock.patch.object(self.module, "gh_json", side_effect=read), \
                        mock.patch.object(self.module, "list_issues", side_effect=lambda *a: [
                            copy.deepcopy(self.github.issue), copy.deepcopy(other)
                        ]), \
                        mock.patch.object(manage, "dispatch", self.module), \
                        mock.patch.object(manage, "observe_pr", return_value={
                            "owner": {"relation": "factory_issue"},
                        }) as observe, \
                        mock.patch.object(manage, "undelivered", return_value=[]), \
                        mock.patch.object(self.module, "pr_checks", return_value=[{"bucket": "pending"}]), \
                        mock.patch.object(self.module, "escalate") as escalate:
                    manage.frontier_pass()
                    bad, good = self.module.frontier()
                    self.module.process_ticket(bad, 1, False)
                observe.assert_called_once()
                self.assertEqual(observe.call_args.args[1], 8)
                escalate.assert_not_called()
                self.assertIn("held", bad)
                self.assertNotIn("held", good)
        self.assertEqual(self.launched, [])


if __name__ == "__main__":
    unittest.main()
