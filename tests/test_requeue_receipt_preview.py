"""Confirmed requeues expose their receipts and survive removing the factory actor."""
import json
import unittest
from unittest import mock

from factory import actions, config, decisions, generation
from tests import test_requeue_held_pr


class RequeueReceiptPreviewTest(unittest.TestCase):
    setUp = test_requeue_held_pr.RequeueHeldPRTest.setUp
    dispatcher = test_requeue_held_pr.RequeueHeldPRTest.dispatcher
    launch = test_requeue_held_pr.RequeueHeldPRTest.launch
    transport = test_requeue_held_pr.RequeueHeldPRTest.transport

    def prepare_requeue(self, cfg, intent):
        return actions.prepare(cfg, "requeue_agent", {
            "number": 7, "intent": intent,
            "comment": "Verify-only: resume the existing branch without edits.",
        }, caller="mcp")

    def test_unconfigured_sole_assignee_requeue_publishes_receipt_before_unassigning(self):
        self.github.issue["labels"] = [{"name": "ready-for-human"}]
        self.github.issue["assignees"] = [{"login": "alice"}]
        cfg = config.Config(root=self.module.cfg.root, repo=self.module.cfg.repo)
        with mock.patch.object(decisions, "_run", side_effect=self.transport) as run:
            preview = self.prepare_requeue(cfg, "resume")
            result = decisions.apply(cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(result["status"], "success", result)
        commands = [call.args[0] for call in run.call_args_list]
        [receipt_index] = [index for index, argv in enumerate(commands)
                           if argv[:3] == ["gh", "issue", "comment"]
                           and argv[argv.index("--body") + 1].startswith(generation.SHARED_PREFIX)]
        [(edit_index, edit)] = [(index, argv) for index, argv in enumerate(commands)
                               if argv[:3] == ["gh", "issue", "edit"]]
        self.assertIn("--remove-assignee", edit)
        self.assertLess(receipt_index, edit_index)
        self.assertEqual(self.github.issue["assignees"], [])
        receipts = [row for row in self.github.comments
                    if row["body"].startswith(generation.SHARED_PREFIX)]
        self.assertEqual(len(receipts), 1)
        payload = json.loads(receipts[0]["body"][len(generation.SHARED_PREFIX):])
        self.assertEqual(payload["actor"], "alice")
        self.assertEqual(payload["decision"], preview["proposal_id"])
        self.assertEqual(payload["intent"], "resume")
        [issue] = self.module.frontier()
        self.assertNotIn("held", issue)
        self.module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["ultron"])
        self.assertTrue(self.pr["isDraft"])
        self.assertEqual(self.pr["labels"], [{"name": "factory-held"}])

    def test_every_automatic_requeue_comment_is_visible_in_confirmed_preview(self):
        for intent in ("resume", "fresh"):
            with self.subTest(intent=intent), \
                    mock.patch.object(decisions, "_run", side_effect=self.transport):
                preview = self.prepare_requeue(self.module.cfg, intent)
                result = decisions.apply(self.module.cfg, preview["proposal_id"], preview["confirmation"])
                self.assertEqual(result["status"], "success", result)
                visible = json.dumps(preview)
                for row in self.github.comments:
                    if row["body"].startswith(generation.SHARED_PREFIX):
                        self.assertIn(json.dumps(row["body"]), visible)
                # Reset the provider snapshot for the second independent proposal.
                self.github.issue["labels"] = [{"name": "ready-for-human"}, {"name": "host:ultron"}]
                self.github.comments = [self.old]
                self.github.issue["comments"] = []
                self.timeline = []


if __name__ == "__main__":
    unittest.main()
