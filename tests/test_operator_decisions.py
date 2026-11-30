"""Ticketless exact-head approval through the durable decision API."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, decisions, lifecycle


class OperatorDecisionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cfg = config.Config(root=Path(temporary.name), repo="acme/widgets", manager="manager", manager_review="all")
        self.pr = {
            "number": 17, "title": "Update configuration", "state": "OPEN",
            "isDraft": False, "headRefName": "operator/config", "headRefOid": "a" * 40,
            "baseRefName": "main", "labels": [], "reviewDecision": "",
            "updatedAt": "2026-10-09T00:00:01Z",
        }
        self.mutations = []
        patch = mock.patch.object(decisions, "_run", side_effect=self.transport)
        patch.start()
        self.addCleanup(patch.stop)

    def transport(self, argv, **kwargs):
        if argv[:2] == ["gh", "api"]:
            output = "alice\n"
        elif argv[:3] == ["gh", "pr", "view"]:
            output = json.dumps(self.pr)
        elif argv[:3] == ["gh", "pr", "edit"]:
            self.mutations.append(argv)
            self.pr["labels"] = [{"name": config.LABEL_APPROVED}]
            output = "ok"
        else:
            self.fail(f"Unexpected provider call: {argv}")
        return subprocess.CompletedProcess(argv, 0, output, "")

    def evidence(self, head=None):
        head = head or self.pr["headRefOid"]
        lifecycle.append(self.cfg.factory / "events.jsonl", {
            "event": "operator-gate", "pr": 17, "head": head,
            "gate": "PASS", "actual_head": head, "overrides": [], "base": "c" * 40,
        })
        lifecycle.append(self.cfg.factory / "events.jsonl", {
            "event": "review-result", "pr": 17, "head": head, "verdict": "APPROVE",
        })

    def prepare(self):
        return decisions.prepare(self.cfg, [{"op": "pr", "number": 17, "add": [config.LABEL_APPROVED]}])

    def test_exact_head_approval_is_ticketless_and_replay_safe(self):
        self.evidence()
        preview = self.prepare()
        self.assertIsNone(preview["targets"][0]["ticket"])
        with mock.patch("factory.results.retain") as retain:
            receipt = decisions.apply(self.cfg, preview["proposal_id"], preview["confirmation"])
            retain.assert_not_called()
        self.assertEqual(receipt["status"], "success")
        self.assertEqual(decisions.receipt(self.cfg, preview["proposal_id"]), receipt)
        self.assertEqual(decisions.apply(self.cfg, preview["proposal_id"], preview["confirmation"]), receipt)
        self.assertEqual(len(self.mutations), 1)
        approved = [e for e in lifecycle.read_events(self.cfg.factory / "events.jsonl") if e.get("event") == "approved"]
        self.assertEqual(approved[0]["pr"], 17)
        self.assertEqual(approved[0]["head"], self.pr["headRefOid"])
        self.assertNotIn("ticket", approved[0])

    def test_missing_or_other_head_evidence_refuses_approval(self):
        for head in (None, "b" * 40):
            with self.subTest(head=head):
                if head:
                    self.evidence(head)
                with self.assertRaises(decisions.DecisionError) as caught:
                    self.prepare()
                self.assertEqual(caught.exception.code, "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_head_moving_after_prepare_refuses_mutation(self):
        self.evidence()
        preview = self.prepare()
        self.pr["headRefOid"] = "b" * 40
        with self.assertRaises(decisions.DecisionError) as caught:
            decisions.apply(self.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(caught.exception.code, "stale_target")
        self.assertEqual(self.mutations, [])

    def test_evidence_revoked_after_prepare_refuses_mutation(self):
        self.evidence()
        preview = self.prepare()
        lifecycle.append(self.cfg.factory / "events.jsonl", {
            "event": "operator-gate", "pr": 17, "head": self.pr["headRefOid"],
            "gate": "FAIL", "actual_head": self.pr["headRefOid"], "overrides": [],
        })
        with self.assertRaises(decisions.DecisionError) as caught:
            decisions.apply(self.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(caught.exception.code, "approval_evidence")
        self.assertEqual(self.mutations, [])
