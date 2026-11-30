from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class OperatorPRTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dispatch.configure(config.Config(root=Path(tmp.name), repo="acme/widgets"))
        dispatch.FACTORY.mkdir(exist_ok=True)
        (dispatch.FACTORY / "locks").mkdir(exist_ok=True)
        self.head = "a" * 40
        self.pr = dict(number=989, state="OPEN", headRefName="operator/config",
                       headRefOid=self.head, baseRefName="main", baseRefOid="b" * 40,
                       isDraft=False, isCrossRepository=False, labels=[{"name": "needs-review"}],
                       reviewDecision="", title="Adjust configuration", files=[])
        self.commands = []
        self.moved = False
        self.gate_ok = True
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.provider))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.command))
        self.enterContext(mock.patch.object(dispatch, "run_gate", side_effect=self.gate))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        dispatch.record("review-result", pr=989, head=self.head, verdict="APPROVE", reason=None)

    def provider(self, args, **kwargs):
        if args[:2] == ["pr", "list"]:
            return [dict(self.pr)]
        if args[:2] == ["pr", "view"]:
            return dict(self.pr)
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": 0}
        self.fail(f"Unexpected provider call: {args}")

    def command(self, args, **kwargs):
        self.commands.append(args)
        out = self.head if args[:3] == ["git", "rev-parse", "HEAD"] else ""
        if args[:3] == ["gh", "pr", "edit"] and "--add-label" in args:
            self.pr["labels"].append({"name": "factory-approved"})
        return subprocess.CompletedProcess(args, 0, out, "")

    def gate(self, wt, number, **kwargs):
        if self.moved:
            self.pr["headRefOid"] = "c" * 40
        return self.gate_ok, "gate report"

    def merges(self):
        return [cmd for cmd in self.commands if cmd[:3] == ["gh", "pr", "merge"]]

    def test_non_agent_lands_at_reviewed_head(self):
        dispatch.merge_pass_locked(False)
        self.assertEqual(len(self.merges()), 1)
        cmd = self.merges()[0]
        self.assertEqual(cmd[cmd.index("--match-head-commit") + 1], self.head)
        self.assertNotIn("Closes #989", " ".join(cmd))

    def test_push_during_gate_refuses_merge(self):
        self.moved = True
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])

    def test_failed_protected_gate_refuses_merge(self):
        self.gate_ok = False
        self.pr["files"] = [{"path": ".factory.toml"}]
        dispatch.merge_pass_locked(False)
        self.assertEqual(self.merges(), [])
        self.assertFalse(any(e.get("event") == "operator-approved" for e in lifecycle.read_events(dispatch.EVENTS)))
