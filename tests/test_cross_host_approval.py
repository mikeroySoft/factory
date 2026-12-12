"""Exact-head approval can consume the other host's trusted PR receipt."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from tests import test_mcp_approve_pr as approval

PREFIX = "<!-- factory-approval-evidence:v1\n"


class CrossHostApprovalTest(unittest.TestCase):
    setUp = approval.McpApprovePrTest.setUp
    call = approval.McpApprovePrTest.call
    prepare = approval.McpApprovePrTest.prepare
    apply = approval.McpApprovePrTest.apply

    def transport(self, argv, **kwargs):
        if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps([self.comments]), "")
        return approval.McpApprovePrTest.transport(self, argv, **kwargs)

    def other_host(self, *, head=approval.HEAD):
        remote = self.cfg.root / "ultron" / ".factory" / "events.jsonl"
        self.rows = [
            {"event": "risk", "ticket": approval.TICKET, "head": head,
             "tier": "Medium", "matched_rules": ["medium:default"]},
            {"event": "attempt", "ticket": approval.TICKET, "head": head,
             "actual_head": head, "gate": "PASS", "worker_model": "worker/model"},
            {"event": "review", "ticket": approval.TICKET, "head": head,
             "actual_head": head, "accepted": True, "verdict": "APPROVE",
             "role": "primary", "model": "primary/model"},
        ]
        for row in self.rows:
            lifecycle.append(remote, row)
        self.remote = remote
        (self.cfg.factory / "events.jsonl").unlink()
        self.share()

    def share(self):
        value = {"schema_version": 1, "repository": self.cfg.repo,
                 "ticket": approval.TICKET, "head": self.rows[0]["head"],
                 "host": "ultron", "events": self.rows}
        self.comments = [{"id": 1, "author_association": "COLLABORATOR",
                          "user": {"login": "factory-bot"},
                          "body": PREFIX + json.dumps(value) + "\n-->"}]

    def test_mcp_approves_exact_head_with_evidence_only_on_other_host(self):
        self.other_host()
        self.assertEqual(lifecycle.read_events(self.cfg.factory / "events.jsonl"), [])
        preview = self.prepare(ruling_id="r6-1540")
        self.assertNotIn("error", preview, preview)
        receipt = self.apply(preview)
        self.assertEqual(receipt["status"], "success", receipt)
        self.assertIn({"name": config.LABEL_APPROVED}, self.pr["labels"])
        approved = [row for row in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                    if row.get("event") == "approved"]
        self.assertEqual([(row["head"], row["source"]) for row in approved],
                         [(approval.HEAD, "mcp")])

    def test_mcp_refuses_when_no_host_has_exact_head_evidence(self):
        self.other_host(head="b" * 40)
        result = self.prepare()
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_untrusted_or_wrong_repository_receipt_does_not_authorize(self):
        self.other_host()
        for change in ("untrusted", "repository", "ticket"):
            with self.subTest(change=change):
                self.share()
                if change == "untrusted":
                    self.comments[0]["author_association"] = "NONE"
                else:
                    value = json.loads(self.comments[0]["body"][len(PREFIX):-4])
                    value[change] = "elsewhere" if change == "repository" else 1
                    self.comments[0]["body"] = PREFIX + json.dumps(value) + "\n-->"
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertEqual(self.mutations, [])

    def test_shared_evidence_is_rechecked_at_apply(self):
        self.other_host()
        preview = self.prepare()
        self.assertNotIn("error", preview, preview)
        self.rows[-1]["verdict"] = "REVISE"
        self.share()
        result = self.apply(preview)
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_high_risk_requires_bound_mutation_and_distinct_second_review(self):
        self.other_host()
        self.cfg.checks = [config.Check("mutation", ["mutation"], when="pr",
                                        proof=config.MUTATION_PROOF)]
        self.rows[0]["tier"] = "High"
        self.rows += [
            {**self.rows[-1], "role": "second", "model": "second/model"},
            {"event": "risk-check", "ticket": approval.TICKET, "head": approval.HEAD,
             "mutation": "PASS", "pr_gate": "PASS", "mutation_scope": "c" * 64,
             "mutation_proof": config.MUTATION_PROOF},
        ]
        complete = json.loads(json.dumps(self.rows))
        for failure in ("second", "model", "scope", "proof", "gate", "actual_head"):
            with self.subTest(failure=failure):
                self.rows = json.loads(json.dumps(complete))
                if failure == "second":
                    self.rows.pop(3)
                elif failure == "model":
                    self.rows[3]["model"] = "worker/model"
                elif failure in {"scope", "proof"}:
                    self.rows[-1].pop("mutation_" + failure)
                elif failure == "gate":
                    self.rows[1]["gate"] = "FAIL"
                else:
                    self.rows[2]["actual_head"] = "b" * 40
                self.share()
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertEqual(self.mutations, [])
        self.rows = complete
        self.share()
        self.assertEqual(self.apply(self.prepare())["status"], "success")

    def test_required_manager_evidence_must_also_cross_hosts(self):
        self.other_host()
        self.cfg.manager = ["manager"]
        self.cfg.manager_review = "all"
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.rows.append({"event": "manage", "ticket": approval.TICKET,
                          "head": approval.HEAD, "decision": "APPROVE"})
        self.share()
        self.assertEqual(self.apply(self.prepare())["status"], "success")

    def test_dispatcher_uses_the_same_shared_receipt(self):
        self.other_host()
        pr = {**self.pr, "files": []}
        def provider(args):
            return [self.comments] if args[0] == "api" else pr
        with patch.multiple(dispatch, cfg=self.cfg, REPO=self.cfg.repo,
                            EVENTS=self.cfg.factory / "events.jsonl", create=True), \
                patch.object(dispatch, "gh_json", side_effect=provider), \
                patch.object(dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                patch.object(dispatch, "record"), patch.object(dispatch, "retain_handoff"), \
                patch.object(dispatch, "_latest_decision_id", return_value=None):
            self.assertTrue(dispatch.approve_pr(approval.TICKET, approval.HEAD))
            run.assert_called_once_with([
                "gh", "pr", "edit", str(approval.NUMBER), "--repo", self.cfg.repo,
                "--add-label", config.LABEL_APPROVED,
            ], check=False)


if __name__ == "__main__":
    unittest.main()
