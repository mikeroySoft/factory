"""Interrupted claims without a PR must consume owner intent before launching."""
import copy
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import actions, decisions, generation, lifecycle, manage
from tests import test_requeue_receipt_ordering


class NoPRInterruptionTest(unittest.TestCase):
    setUp = test_requeue_receipt_ordering.RequeueReceiptOrderingTest.setUp
    dispatcher = test_requeue_receipt_ordering.RequeueReceiptOrderingTest.dispatcher
    launch = test_requeue_receipt_ordering.RequeueReceiptOrderingTest.launch
    transport = test_requeue_receipt_ordering.RequeueReceiptOrderingTest.transport
    post_escalations = test_requeue_receipt_ordering.RequeueReceiptOrderingTest.post_escalations

    def interrupted_fresh(self, malformed=False):
        claim = self.github.add_claim("ultron", datetime.now(UTC) - timedelta(hours=3))
        nonce = claim["body"].split("nonce=")[1].split()[0]
        self.module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="unfinished")
        self.github.open_prs = []
        with mock.patch.object(decisions, "_run", side_effect=self.transport):
            preview = actions.prepare(self.module.cfg, "requeue_agent",
                                      {"number": 7, "intent": "fresh"}, caller="mcp")
            result = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(result["status"], "success", result)
        if malformed:
            next(row for row in self.github.comments
                 if row["body"].startswith(generation.SHARED_PREFIX))["body"] = generation.SHARED_PREFIX + "invalid"
        return preview["proposal_id"]

    def test_fresh_intent_restarts_from_main_before_launch_after_manager(self):
        decision = self.interrupted_fresh()
        original_worker = self.module.worker_round
        launches = []

        def worker(*args, **kwargs):
            rows = lifecycle.read_events(self.module.EVENTS)
            opened = [row for row in rows if row.get("event") == "generation"]
            self.assertEqual([(row["intent"], row["decision"]) for row in opened], [("fresh", decision)])
            restart = [row for row in rows if row.get("event") == "generation-restart"]
            self.assertEqual([row["generation"] for row in restart], [opened[0]["generation"]])
            commands = [cmd for _, cmd in self.github.calls]
            self.assertIn(["git", "worktree", "add", "-B", "agent/7",
                           str(self.module.FACTORY / "wt-7"), "origin/main"], commands)
            launches.append(True)
            return original_worker(*args, **kwargs)

        with mock.patch.object(manage, "dispatch", self.module), \
                mock.patch.object(self.module, "worker_round", side_effect=worker), \
                mock.patch.object(self.module, "agent_lease", return_value="a" * 40):
            manage.frontier_pass()
            [issue] = self.module.frontier()
            self.assertNotIn("held", issue)
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(launches, [True])
        self.assertEqual(self.launched, ["ultron"])

    def test_malformed_intent_refuses_admission_after_manager_without_pr(self):
        self.interrupted_fresh(malformed=True)
        wt = self.module.FACTORY / "wt-7"
        retained = wt / "unfinished.txt"
        retained.write_text("unpublished work")
        with mock.patch.object(manage, "dispatch", self.module), self.post_escalations(self.module):
            manage.frontier_pass()
            [issue] = self.module.frontier()
            self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, [])
        self.assertEqual(retained.read_text(), "unpublished work")
        rows = lifecycle.read_events(self.module.EVENTS)
        self.assertFalse(any(row.get("event") in {"generation", "generation-restart"} for row in rows))
        self.assertTrue(any(row.get("event") == "escalate" and "refusing to resume" in row["reason"]
                            for row in rows))

    def test_manager_observation_consumes_fresh_intent_without_open_pr(self):
        decision = self.interrupted_fresh()
        self.assertTrue(self.module.observe_owner_requeue(7, copy.deepcopy(self.github.issue)))
        rows = lifecycle.read_events(self.module.EVENTS)
        self.assertEqual([(row["intent"], row["decision"]) for row in rows
                          if row.get("event") == "generation"], [("fresh", decision)])


if __name__ == "__main__":
    unittest.main()
