"""Round-2 requeue regressions: foreign recovery, same-login actions and sparse reads."""
import copy
import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import actions, decisions, generation, lifecycle
from tests import test_host_claim_interruption, test_requeue_held_pr


class RequeueReceiptBoundariesTest(unittest.TestCase):
    setUp = test_requeue_held_pr.RequeueHeldPRTest.setUp
    dispatcher = test_requeue_held_pr.RequeueHeldPRTest.dispatcher
    launch = test_requeue_held_pr.RequeueHeldPRTest.launch
    transport = test_requeue_held_pr.RequeueHeldPRTest.transport
    requeue = test_requeue_held_pr.RequeueHeldPRTest.requeue
    assert_held = test_requeue_held_pr.RequeueHeldPRTest.assert_held
    post_escalations = test_host_claim_interruption.HostClaimInterruptionTest.post_escalations

    def test_foreign_owner_receipt_keeps_interrupted_claim_for_owning_host(self):
        foreign = self.dispatcher("tank")
        provider = foreign.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        self.enterContext(mock.patch.object(foreign, "gh_json", side_effect=read))
        claim = self.github.add_claim("ultron", datetime.now(UTC))
        nonce = claim["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="interrupted")
        self.requeue()
        with mock.patch.object(foreign, "datetime", wraps=datetime) as other_clock, \
                mock.patch.object(self.module, "datetime", wraps=datetime) as owner_clock:
            other_clock.now.return_value = owner_clock.now.return_value = (
                datetime.now(UTC) + timedelta(hours=3)
            )
            before = copy.deepcopy((self.github.issue, self.github.comments, self.github.open_prs))
            [issue] = foreign.frontier()
            self.assertEqual(issue.get("held"), "open PR")
            foreign.process_ticket(issue, 1, False)
            self.assertEqual((self.github.issue, self.github.comments, self.github.open_prs), before)
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            with self.post_escalations(self.module):
                self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertTrue(any(f"Factory requeue: nonce={nonce}" in row["body"]
                            and "unfinished attempt with an open PR" in row["body"]
                            for row in self.github.comments))
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])

    def same_login_requeue(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.github.issue["assignees"] = [{"login": "factory-bot"}]
        self.old["user"]["login"] = "factory-bot"
        self.enterContext(mock.patch.object(self.module, "host_claim_login", return_value="factory-bot"))
        provider, run = self.github.json, self.github.run

        def json_read(host, args):
            result = provider(host, args)
            if args[0] == "api" and "--method" in args and args[args.index("--method") + 1] == "POST":
                result["user"]["login"] = "factory-bot"
            return result

        def run_as_bot(host, argv, *args, **kwargs):
            argv = list(argv)
            for flag in ("--add-assignee", "--remove-assignee"):
                if flag in argv and argv[argv.index(flag) + 1] == "@me":
                    argv[argv.index(flag) + 1] = "factory-bot"
            return run(host, argv, *args, **kwargs)

        self.enterContext(mock.patch.object(self.github, "json", side_effect=json_read))
        self.enterContext(mock.patch.object(self.github, "run", side_effect=run_as_bot))

        def transport(argv, **kwargs):
            if argv[:2] == ["gh", "api"] and "user" in argv:
                return subprocess.CompletedProcess(argv, 0, "factory-bot\n", "")
            result = self.transport(argv, **kwargs)
            if argv[:3] == ["gh", "issue", "comment"]:
                self.github.comments[-1]["user"]["login"] = "factory-bot"
                self.github.issue["comments"][-1]["author"]["login"] = "factory-bot"
            elif argv[:3] == ["gh", "issue", "edit"] and "--add-label" in argv:
                self.timeline[-1]["actor"]["login"] = "factory-bot"
            return result

        with mock.patch.object(decisions, "_run", side_effect=transport):
            preview = actions.prepare(self.module.cfg, "requeue_agent",
                                      {"number": 7, "intent": "resume"}, caller="mcp")
            receipt = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        self.assertEqual(self.github.issue["assignees"], [])
        shared = [row for row in self.github.comments
                  if row["body"].startswith(generation.SHARED_PREFIX)]
        self.assertEqual(len(shared), 1)
        return json.loads(shared[0]["body"][len(generation.SHARED_PREFIX):])

    def test_unconfigured_requeue_retaining_later_assignee_publishes_receipt(self):
        self.module.cfg.host_name = None
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.github.issue["assignees"] = [{"login": "zoe"}]
        with mock.patch.object(decisions, "_run", side_effect=self.transport):
            preview = actions.prepare(self.module.cfg, "requeue_agent",
                                      {"number": 7, "intent": "resume"}, caller="mcp")
            receipt = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        self.assertEqual(self.github.issue["assignees"], [{"login": "zoe"}])
        shared = generation.shared_requeue(self.github.comments, self.timeline, self.module.REPO, 7)
        self.assertEqual((shared["decision"], shared["intent"]), (preview["proposal_id"], "resume"))

    def test_same_login_unpinned_requeue_resumes_completed_held_draft(self):
        shared = self.same_login_requeue()
        [issue] = self.module.frontier()
        self.assertNotIn("held", issue)
        self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["ultron"])
        self.assertNotIn(self.old, self.github.comments)
        [opened] = [row for row in lifecycle.read_events(self.module.EVENTS)
                    if row.get("event") == "generation"]
        self.assertEqual(opened["decision"], shared["decision"])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])

    def test_same_login_unpinned_requeue_does_not_release_live_claim(self):
        self.old["body"] = self.old["body"].split(" at=")[0] + f" at={datetime.now(UTC).isoformat()}"
        self.same_login_requeue()
        self.assert_held("host claim (ultron)")

    def test_unavailable_timeline_holds_only_affected_ticket_during_discovery(self):
        self.requeue()
        provider = self.module.gh_json
        other = {**copy.deepcopy(self.github.issue), "number": 8, "assignees": [],
                 "labels": [{"name": "ready-for-agent"}]}
        for failure in (OSError("timeline unavailable"),
                        subprocess.CalledProcessError(1, ["gh", "api"], stderr="unavailable")):
            with self.subTest(failure=type(failure).__name__):
                def read(args, failure=failure):
                    if any(arg.endswith("/issues/8/comments") for arg in args):
                        return [[]]
                    if any(arg.endswith("/timeline") for arg in args):
                        raise failure
                    return provider(args)

                with mock.patch.object(self.module, "list_issues", side_effect=lambda *a: [
                    copy.deepcopy(self.github.issue), copy.deepcopy(other),
                ]), mock.patch.object(self.module, "gh_json", side_effect=read):
                    bad, good = self.module.frontier()
                self.assertEqual(bad.get("held"), "open PR")
                self.assertNotIn("held", good)
        self.assertIn(self.old, self.github.comments)
        self.assertEqual(self.launched, [])

    def test_unpinned_malformed_receipt_escalates_before_claim_cleanup(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.requeue()["body"] = generation.SHARED_PREFIX + "not JSON"
        with self.post_escalations(self.module):
            self.module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertIn(self.old, self.github.comments)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertIn({"name": "ready-for-human"}, self.github.issue["labels"])
        self.assertTrue(any(row.get("event") == "escalate" and
                            "shared requeue decision unavailable" in row.get("reason", "")
                            for row in lifecycle.read_events(self.module.EVENTS)))

    def test_sparse_first_observer_consumes_shared_intent_once(self):
        observer = self.dispatcher("observer")
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        receipt = self.requeue()
        # Model another host's journal: it has the escalation but not the guarded action.
        observer.record("escalate", ticket=7, reason="old gate failure", code="gate_failed")
        provider = observer.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [copy.deepcopy(self.timeline)]
            return provider(args)

        with mock.patch.object(observer, "gh_json", side_effect=read):
            # These are the projections used by landing and manager callers.
            for fields in (("state", "labels"), ("labels", "body", "comments"),
                           ("number", "title", "body", "labels", "state")):
                with self.subTest(fields=fields):
                    sparse = {field: copy.deepcopy(self.github.issue[field]) for field in fields}
                    self.assertTrue(observer.observe_owner_requeue(7, sparse))
            self.assertTrue(observer.observe_owner_requeue(7, copy.deepcopy(self.github.issue)))
        [opened] = [row for row in lifecycle.read_events(observer.EVENTS)
                    if row.get("event") == "generation"]
        shared = json.loads(receipt["body"][len(generation.SHARED_PREFIX):])
        self.assertEqual((opened["decision"], opened["source"], opened["intent"]),
                         (shared["decision"], "requeue_agent", "resume"))


if __name__ == "__main__":
    unittest.main()
