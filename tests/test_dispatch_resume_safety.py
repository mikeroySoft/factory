"""Recovery state survives failed queue transitions and approval receipts."""
import json
import unittest
from contextlib import nullcontext
from unittest import mock

from factory import dispatch, lifecycle, results
from tests import test_dispatch_exit_safety as fixtures


class ResumeSafetyTest(unittest.TestCase):
    setUp = fixtures.EscalationWriteSafetyTest.setUp
    data = fixtures.EscalationWriteSafetyTest.data
    inject_failure = fixtures.EscalationWriteSafetyTest.inject_failure

    def reset_ticket(self, labels):
        self.state.write_text(json.dumps({
            "labels": labels, "assigned": True,
            "comments": [], "calls": [], "history": [],
        }))

    def transition(self, *, check, assignee_last):
        dispatch.unclaim(
            7, "--add-label", "ready-for-human",
            "--remove-label", "ready-for-agent", "--remove-label", "factory-held",
            check=check, assignee_last=assignee_last,
        )

    def test_failed_queue_add_retains_assignment_and_original_queue(self):
        for check in (False, True):
            for assignee_last in (False, True):
                with self.subTest(check=check, assignee_last=assignee_last):
                    self.reset_ticket(["ready-for-agent", "factory-held"])
                    self.inject_failure("add")
                    failure = self.assertRaises(dispatch.GitHubWriteFailed) if check else nullcontext()
                    with failure:
                        self.transition(check=check, assignee_last=assignee_last)
                    state = self.data()
                    self.assertTrue(state["assigned"], "failed queue add released ownership")
                    self.assertEqual(set(state["labels"]), {"ready-for-agent", "factory-held"})
                    self.assertTrue(all(labels for labels in state["history"]))

    def test_failed_queue_removal_retains_assignment_and_replacement_queue(self):
        for check in (False, True):
            for assignee_last in (False, True):
                with self.subTest(check=check, assignee_last=assignee_last):
                    self.reset_ticket(["ready-for-agent", "factory-held"])
                    self.inject_failure("edit")
                    failure = self.assertRaises(dispatch.GitHubWriteFailed) if check else nullcontext()
                    with failure:
                        self.transition(check=check, assignee_last=assignee_last)
                    state = self.data()
                    self.assertTrue(state["assigned"], "failed queue removal released ownership")
                    self.assertIn("ready-for-human", state["labels"])
                    self.assertTrue(all(labels for labels in state["history"]))

    def test_missing_repository_held_label_does_not_block_completed_transition(self):
        state = self.data()
        state["repository_labels"] = ["ready-for-agent", "ready-for-human"]
        self.state.write_text(json.dumps(state))
        self.transition(check=True, assignee_last=False)
        state = self.data()
        self.assertEqual(state["labels"], ["ready-for-human"])
        self.assertFalse(state["assigned"])
        self.assertTrue(all(labels for labels in state["history"]))

    def test_failed_approval_receipt_preserves_sha_bound_approval_and_handoff(self):
        head = "a" * 40
        text = "Accepted change and verification details.\n"
        source = dispatch.FACTORY / "wt-7" / ".factory" / "handoff-7.md"
        source.parent.mkdir(parents=True)
        source.write_text(text, encoding="utf-8")
        pr = {
            "number": 70, "state": "OPEN", "headRefOid": head,
            "baseRefName": "main", "reviewDecision": "", "files": [], "labels": [],
        }
        real_query = dispatch.gh_json

        def query(args, **kwargs):
            if args[:2] == ["pr", "view"]:
                return pr
            return real_query(args, **kwargs)

        self.inject_failure("comment")
        with lifecycle.scope(dispatch.EVENTS, "ticket", ticket=7):
            dispatch.record("risk", ticket=7, head=head, tier="Low", matched_rules=[])
            dispatch.record(
                "attempt", ticket=7, head=head, actual_head=head, gate="PASS",
                handoff=results.source_metadata(dispatch.cfg, 7),
            )
            dispatch.record(
                "review", ticket=7, head=head, actual_head=head,
                verdict="APPROVE", accepted=True, parsed=True,
            )
            with mock.patch.object(dispatch, "gh_json", side_effect=query), \
                    self.assertRaises(dispatch.GitHubWriteFailed):
                dispatch.approve_pr(7, head)

        approved = [row for row in lifecycle.read_events(dispatch.EVENTS)
                    if row.get("event") == "approved" and row.get("ticket") == 7]
        self.assertEqual(len(approved), 1)
        self.assertEqual(
            (approved[0]["head"], approved[0]["gate_head"], approved[0]["review_head"]),
            (head, head, head),
        )
        self.assertEqual(self.data()["comments"], [])
        source.unlink()
        retained = results.read_result(dispatch.cfg, 7, head)
        self.assertEqual(retained["status"], "complete", retained["reason"])
        self.assertEqual(retained["manifest"]["accepted_head"], head)
        self.assertEqual(retained["manifest"]["source"]["head"], head)
        self.assertEqual(retained["text"], text)
        self.assertEqual(results.read_result(dispatch.cfg, 7, "b" * 40)["status"], "missing")
