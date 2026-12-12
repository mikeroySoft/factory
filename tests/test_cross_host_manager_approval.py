"""Gate/reviews and the required manager decision may run on different hosts."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory import approval_evidence, config, dispatch, lifecycle, manage
from tests import test_cross_host_approval as cross
from tests import test_frontier as frontier
from tests import test_mcp_approve_pr as approval


class CrossHostManagerApprovalTest(unittest.TestCase):
    setUp = cross.CrossHostApprovalTest.setUp
    call = cross.CrossHostApprovalTest.call
    prepare = cross.CrossHostApprovalTest.prepare
    apply = cross.CrossHostApprovalTest.apply
    transport = cross.CrossHostApprovalTest.transport
    comment_page = cross.CrossHostApprovalTest.comment_page
    other_host = cross.CrossHostApprovalTest.other_host
    share = cross.CrossHostApprovalTest.share

    def manager_comment(self, *, head=approval.HEAD, decision="APPROVE"):
        remote_cfg = config.Config(self.cfg.root / "manager", self.cfg.repo, host_name="manager-host")
        body = approval_evidence.format_receipt(remote_cfg, approval.TICKET, [{
            "event": "manage", "ticket": approval.TICKET, "head": head, "decision": decision,
        }])
        return {"author_association": "COLLABORATOR", "body": body}

    def split_hosts(self):
        self.other_host()
        self.cfg.manager = ["manager"]
        self.cfg.manager_review = "all"
        self.comments.append(self.manager_comment())

    def local_gate_remote_manager(self):
        self.split_hosts()
        for row in self.rows:
            lifecycle.append(self.cfg.factory / "events.jsonl", row)
        self.comments.pop(0)

    def dispatcher_approve(self):
        def provider(args):
            return json.loads(self.transport(["gh", *args]).stdout)

        with patch.multiple(dispatch, cfg=self.cfg, REPO=self.cfg.repo,
                            EVENTS=self.cfg.factory / "events.jsonl", create=True), \
                patch.object(dispatch, "gh_json", side_effect=provider), \
                patch.object(dispatch, "run", side_effect=self.transport), \
                patch.object(dispatch, "record"), patch.object(dispatch, "retain_handoff"):
            return dispatch.approve_pr(approval.TICKET, approval.HEAD)

    def test_ticket_manager_decision_without_head_does_not_hide_review_receipt(self):
        self.other_host()
        rows = self.rows + [{"event": "manage", "ticket": approval.TICKET, "decision": "RETRY"}]
        body = approval_evidence.format_receipt(self.cfg, approval.TICKET, rows)
        shared, _ = approval_evidence.shared_receipt([[{
            "author_association": "COLLABORATOR", "body": body,
        }]], self.cfg, approval.TICKET, approval.HEAD)
        self.assertTrue(dispatch._head_evidence_matches(shared, approval.TICKET, approval.HEAD))

    def test_manager_only_receipt_combines_with_atomic_gate_snapshot_in_either_order(self):
        self.split_hosts()
        for comments in (self.comments, list(reversed(self.comments))):
            with self.subTest(manager_first=comments[0] is self.comments[-1]):
                rows, _ = approval_evidence.shared_receipt([comments], self.cfg, approval.TICKET, approval.HEAD)
                self.assertTrue(dispatch._head_evidence_matches(rows, approval.TICKET, approval.HEAD))
                self.assertTrue(dispatch.manager_approval(rows, approval.TICKET, approval.HEAD))
        self.assertEqual(self.apply(self.prepare())["status"], "success")

    def test_mcp_approves_local_gate_with_remote_manager_only_receipt(self):
        self.local_gate_remote_manager()
        self.assertEqual(self.apply(self.prepare())["status"], "success")
        self.assertIn({"name": config.LABEL_APPROVED}, self.pr["labels"])

    def test_dispatcher_approves_local_gate_with_remote_manager_only_receipt(self):
        self.local_gate_remote_manager()
        self.assertTrue(self.dispatcher_approve())
        self.assertIn({"name": config.LABEL_APPROVED}, self.pr["labels"])

    def test_dispatcher_withdraws_if_remote_manager_evidence_disappears_after_labelling(self):
        self.local_gate_remote_manager()
        original = self.transport

        def transport(argv, **kwargs):
            if "--remove-label" in argv:
                self.mutations.append(argv)
                self.pr["labels"] = [label for label in self.pr["labels"]
                                     if label["name"] != config.LABEL_APPROVED]
                return subprocess.CompletedProcess(argv, 0, "", "")
            result = original(argv, **kwargs)
            if "--add-label" in argv:
                self.comments = []
            return result

        with patch.object(self, "transport", side_effect=transport):
            self.assertFalse(self.dispatcher_approve())
        self.assertNotIn({"name": config.LABEL_APPROVED}, self.pr["labels"])
        self.assertEqual(len(self.mutations), 2)

    def test_missing_or_stale_manager_still_waits_without_labelling(self):
        self.local_gate_remote_manager()
        for comments in ([], [self.manager_comment(head="b" * 40)]):
            with self.subTest(stale=bool(comments)):
                self.comments = comments
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertTrue(self.dispatcher_approve())
                self.assertEqual(self.mutations, [])

    def test_local_failed_gate_cannot_be_replaced_by_remote_gate_and_manager(self):
        self.split_hosts()
        lifecycle.append(self.cfg.factory / "events.jsonl", {
            "event": "attempt", "ticket": approval.TICKET, "head": approval.HEAD,
            "actual_head": approval.HEAD, "gate": "FAIL",
        })
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.assertFalse(self.dispatcher_approve())
        self.assertEqual(self.mutations, [])

    def test_manager_receipt_cannot_restore_a_superseded_gate_snapshot(self):
        self.split_hosts()
        old_gate = self.comments[0]
        manager = self.comments[1]
        self.rows[-1]["verdict"] = "REVISE"
        self.share()
        self.comments = [old_gate, self.comments[0], manager]
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.assertFalse(self.dispatcher_approve())
        self.assertEqual(self.mutations, [])

    def test_manager_on_other_host_can_review_shared_gate_and_publish_its_own_receipt(self):
        fixture = frontier.FrontierTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.cfg.manager_review = "all"
        fixture.quiet_provider()
        fixture.approved_head(frontier.H)
        gate_rows = fixture.events()
        gate_comment = {"author_association": "COLLABORATOR", "body": approval_evidence.format_receipt(
            fixture.cfg, 79, gate_rows,
        )}
        dispatch.EVENTS.unlink()
        dispatch.record("claimed", ticket=79)
        fixture.manager_output = "DECISION: APPROVE\nLooks right"
        original = fixture.gh_json

        def provider(args):
            if "--json" in args and args[args.index("--json") + 1] == "comments":
                return {"comments": [gate_comment]}
            return original(args)

        with patch.object(dispatch, "gh_json", side_effect=provider):
            manage.frontier_pass()
        bodies = [argv[argv.index("--body") + 1] for argv in fixture.mutations
                  if argv[:3] == ["gh", "pr", "comment"]]
        self.assertEqual(len(bodies), 1)
        local = fixture.events()
        self.assertFalse(any(row.get("event") == "review" for row in local))
        self.assertTrue(any(row.get("event") == "approved" for row in local))
        rows, _ = approval_evidence.shared_receipt([[gate_comment, {
            "author_association": "COLLABORATOR", "body": bodies[0],
        }]], fixture.cfg, 79, frontier.H)
        self.assertTrue(dispatch._head_evidence_matches(rows, 79, frontier.H))
        self.assertTrue(dispatch.manager_approval(rows, 79, frontier.H))


if __name__ == "__main__":
    unittest.main()
