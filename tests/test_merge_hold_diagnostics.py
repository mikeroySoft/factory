"""Hold refusals name the hold, not absent approval, at both merge boundaries."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, trace

HEAD = "eaaa277918584a468946bf5f8766aa623708be3d"


class MergeHoldDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = config.Config(root, "acme/widgets")
        self.enterContext(mock.patch.multiple(
            dispatch, cfg=cfg, ROOT=root, FACTORY=root / ".factory", REPO=cfg.repo,
            UPSTREAM=None, EVENTS=root / ".factory/events.jsonl", _ESCALATED=set(), create=True,
        ))
        self.enterContext(mock.patch.object(lifecycle, "current", return_value=None))
        self.enterContext(mock.patch.object(lifecycle, "_inherited", return_value={}))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=False))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[
            {"name": "ci", "bucket": "pass"},
        ]))
        self.enterContext(mock.patch.object(
            dispatch, "triage_cancelled", side_effect=lambda _pr, checks, *_args: checks,
        ))
        self.commands = self.enterContext(mock.patch.object(
            dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ))
        self.pr = {
            "number": 1028, "headRefName": "agent/889", "headRefOid": HEAD,
            "baseRefName": "main", "isDraft": False, "state": "OPEN",
            "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED",
            "title": "Held exact-head approval", "files": [{"path": "factory/brief.py"}],
        }
        self.issue = {"labels": []}
        self.views = 0
        self.final_change = lambda: None
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.github))

    def github(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr]
        if args[:2] == ["pr", "view"]:
            self.views += 1
            if self.views == 2:
                self.final_change()
            return self.pr
        if args[:2] == ["issue", "view"]:
            return self.issue
        if args[0] == "api":
            return {"behind_by": 0}
        self.fail(str(args))

    def evidence(self, *, approved=True):
        rows = [
            {"event": "risk", "tier": "Medium", "matched_rules": ["medium:fixture"]},
            {"event": "attempt", "gate": "PASS", "actual_head": HEAD},
            {"event": "review", "role": "primary", "accepted": True,
             "verdict": "APPROVE", "actual_head": HEAD},
        ]
        if approved:
            rows.append({"event": "approved", "pr": 1028, "gate_head": HEAD, "review_head": HEAD})
        for row in rows:
            dispatch.record(row.pop("event"), ticket=889, head=HEAD, **row)

    def assert_withdrawn_without_merge(self):
        commands = [call.args[0] for call in self.commands.call_args_list]
        self.assertNotIn(["gh", "pr", "merge"], [command[:3] for command in commands])
        self.assertIn(
            ["gh", "pr", "edit", "1028", "--repo", "acme/widgets", "--remove-label", config.LABEL_APPROVED],
            commands,
        )
        return lifecycle.read_events(dispatch.EVENTS)

    def assert_hold_refusal(self, *, final):
        dispatch.merge_pass_locked(False)
        rows = self.assert_withdrawn_without_merge()
        self.assertEqual(self.views, 2 if final else 1)
        merge = next(row for row in rows if row.get("event") == "decision" and row.get("stage") == "merge")
        self.assertIn("factory-held", merge["rationale"])
        execution = next(row for row in rows if row.get("event") == "lifecycle"
                         and row.get("stage") == "merge-eligibility" and row.get("kind") == "exit")
        self.assertEqual(execution["reason"], "factory_held")
        escalations = [row for row in rows if row.get("event") == "escalate"]
        if final:
            self.assertEqual(escalations, [])
            self.assertEqual(execution["outcome"], "not_eligible")
        else:
            self.assertEqual(execution["outcome"], "project_escalation")
            self.assertEqual(len(escalations), 1)
            self.assertEqual(escalations[0]["code"], "approval_drift")
            self.assertIn("factory-held", escalations[0]["reason"])
            self.assertNotIn("missing approval evidence", escalations[0]["reason"])
            self.assertIn("factory-held", Path(escalations[0]["packet"]).read_text())
            explanation = trace.explain(rows, 889)
            escalation = next(node for node in explanation["nodes"] if node.get("stage") == "escalate")
            self.assertEqual(escalation["chosen"], "approval_drift")
            self.assertIn("factory-held", escalation["rationale"])

    def test_initial_issue_hold_is_not_reported_as_missing_approval(self):
        self.evidence()
        self.issue["labels"].append({"name": "factory-held"})
        self.assert_hold_refusal(final=False)

    def test_initial_pr_hold_is_not_reported_as_missing_approval(self):
        self.evidence()
        self.pr["labels"].append({"name": "factory-held"})
        self.assert_hold_refusal(final=False)

    def test_final_issue_hold_names_the_hold_and_withdraws_approval(self):
        self.evidence()
        self.final_change = lambda: self.issue["labels"].append({"name": "factory-held"})
        self.assert_hold_refusal(final=True)

    def test_final_pr_hold_names_the_hold_and_withdraws_approval(self):
        self.evidence()
        self.final_change = lambda: self.pr["labels"].append({"name": "factory-held"})
        self.assert_hold_refusal(final=True)

    def test_unheld_missing_approval_still_reports_missing_evidence(self):
        self.evidence(approved=False)
        dispatch.merge_pass_locked(False)
        rows = self.assert_withdrawn_without_merge()
        escalation = next(row for row in rows if row.get("event") == "escalate")
        self.assertEqual(escalation["code"], "approval_missing")
        self.assertIn("missing approval evidence", escalation["reason"])
        self.assertNotIn("factory-held", escalation["reason"])
        self.assertEqual(self.views, 1)

    def test_unheld_final_review_loss_is_not_reported_as_a_hold(self):
        self.evidence()
        self.final_change = lambda: dispatch.record(
            "review", ticket=889, head=HEAD, actual_head=HEAD,
            role="primary", verdict="REVISE", accepted=True,
        )
        dispatch.merge_pass_locked(False)
        rows = self.assert_withdrawn_without_merge()
        execution = next(row for row in rows if row.get("event") == "lifecycle"
                         and row.get("stage") == "merge-eligibility" and row.get("kind") == "exit")
        self.assertEqual((execution["outcome"], execution["reason"]), ("not_eligible", "state_changed"))
        self.assertFalse(any(row.get("event") == "escalate" for row in rows))
        merge = next(row for row in rows if row.get("event") == "decision" and row.get("stage") == "merge")
        self.assertIn("reviews: 0 of 1", merge["rationale"])
        self.assertNotIn("factory-held", merge["rationale"])
