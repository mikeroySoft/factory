"""Merge admission uses required CI, not an advisory rollup."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class MergeChecksTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        dispatch.configure(config.Config(root=Path(temp.name), repo="acme/widgets", signoff=False))
        self.head = "a" * 40
        self.pr = {"number": 70, "headRefName": "agent/7", "headRefOid": self.head,
                   "baseRefName": "main", "isDraft": False, "state": "OPEN",
                   "labels": [{"name": "factory-approved"}], "reviewDecision": "APPROVED",
                   "title": "feature"}
        self.required = [{"name": "unit", "bucket": "pass", "link": ""}]
        self.all_checks = [*self.required, {"name": "GPU", "bucket": "pending", "link": ""}]
        self.commands = []
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.query))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.run_command))
        self.enterContext(mock.patch.object(dispatch, "_required_ci", return_value=[]))
        self.enterContext(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.escalate = self.enterContext(mock.patch.object(dispatch, "escalate"))
        for row in (
            {"event": "attempt", "gate": "PASS", "actual_head": self.head},
            {"event": "review", "verdict": "APPROVE", "accepted": True, "actual_head": self.head},
            {"event": "approved", "pr": 70, "gate_head": self.head, "review_head": self.head},
        ):
            lifecycle.append(dispatch.EVENTS, {"ticket": 7, "head": self.head, **row})

    def query(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr]
        if args[:2] == ["pr", "view"]:
            return self.pr
        if args[:2] == ["issue", "view"]:
            return {"labels": []}
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": 0}
        raise AssertionError(args)

    def run_command(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:3] == ["gh", "pr", "checks"]:
            if "--required" in cmd:
                if self.required is None:
                    return subprocess.CompletedProcess(cmd, 1, "", "no required checks reported on the 'main' branch")
                rows = self.required
            else:
                rows = self.all_checks
            code = 8 if any(c["bucket"] == "pending" for c in rows) else 0
            if code and kwargs.get("check", True):
                raise subprocess.CalledProcessError(code, cmd)
            return subprocess.CompletedProcess(cmd, code, json.dumps(rows), "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def merged(self):
        return any(cmd[:3] == ["gh", "pr", "merge"] for cmd in self.commands)

    def test_merge_uses_required_checks_and_ignores_pending_nonrequired(self):
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())
        self.escalate.assert_not_called()
