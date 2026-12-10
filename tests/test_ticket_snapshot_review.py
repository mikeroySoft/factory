"""Reviewer evidence on hosts without launch state and dispatch boundaries (#1207)."""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from unittest import mock

from factory import binding, dispatch, ticket_snapshot
from tests import test_ticket_snapshot


class TicketSnapshotReviewTest(unittest.TestCase):
    setUp = test_ticket_snapshot.TicketSnapshotTest.setUp
    github = test_ticket_snapshot.TicketSnapshotTest.github
    launch_snapshot = test_ticket_snapshot.TicketSnapshotTest.launch_snapshot

    def test_review_without_launch_snapshot_has_offline_current_evidence(self):
        for bound in (False, True):
            for role in ("primary", "second"):
                with self.subTest(bound=bound, role=role):
                    accepted = {"issue": {**self.issue, "body": "Pinned scope"}, "baseline": {}}
                    captured = {}

                    def reviewer(wt, prompt, head, captured=captured, **kwargs):
                        captured["prompt"] = prompt
                        script = """
import os
from pathlib import Path
assert not list(Path(os.environ['GH_CONFIG_DIR']).iterdir())
assert not any(k in os.environ for k in ('GH_TOKEN', 'GITHUB_TOKEN'))
p = Path(os.environ['FACTORY_ISSUE_SNAPSHOT'])
assert p.parent == Path.cwd()
print(p.with_suffix('.md').read_text())
"""
                        proc = dispatch._run_reviewer(
                            [sys.executable, "-c", script], env_overrides=kwargs["env"],
                        )
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        captured["local"] = proc.stdout
                        return {"verdict": "APPROVE", "findings": "VERDICT: APPROVE", "usage": None,
                                "accepted": True, "reason": "APPROVE", "returncode": 0, "parsed": True,
                                "actual_head": head, "counts": {}, "rejection_reason": None}

                    self.fetches.clear()
                    with mock.patch.object(binding, "accepted", return_value=accepted if bound else None), \
                            mock.patch.dict(os.environ, {"GH_TOKEN": "dispatcher", "GITHUB_TOKEN": "dispatcher"}), \
                            mock.patch.object(dispatch, "run_reviewer", side_effect=reviewer):
                        verdict, _ = dispatch.review(self.wt, 7, "PASS", "head", role=role)
                    self.assertEqual(verdict, "APPROVE")
                    for text in captured.values():
                        self.assertIn(self.comments[0]["body"], text)
                        self.assertIn("Source comment id: 7537429848", text)
                        self.assertIn("Fetched at:", text)
                        self.assertIn(self.issue["body"], text)
                        self.assertNotIn("Ticket ruling drift", text)
                    if bound:
                        self.assertIn("Pinned scope", captured["prompt"])
                        self.assertNotIn("Pinned scope", captured["local"])
                    self.assertTrue(any(args[:2] == ["issue", "view"] for args in self.fetches))
                    self.assertFalse((self.cfg.factory / "ticket-snapshots/7/launch.json").exists())

    def test_bound_worker_and_review_compare_live_rulings_not_pinned_issue(self):
        accepted = {"issue": copy.deepcopy(self.issue), "baseline": {}}
        accepted["issue"]["body"] = "Pinned scope"
        with mock.patch.object(binding, "accepted", return_value=accepted):
            prompt = self.launch_snapshot()
            launch = json.loads((self.wt / ".factory/issue-7.json").read_text())
            self.assertEqual(launch["body"], self.issue["body"])
            self.assertIn("Pinned scope", prompt)
            self.issue["body"] = "A new live ruling"
            result = {"verdict": "APPROVE", "findings": "VERDICT: APPROVE", "usage": None,
                      "accepted": True, "reason": "APPROVE", "returncode": 0, "parsed": True,
                      "actual_head": "head", "counts": {}, "rejection_reason": None}
            with mock.patch.object(dispatch, "run_reviewer", return_value=result) as reviewer:
                dispatch.review(self.wt, 7, "PASS", "head")
        self.assertIn("body edited", reviewer.call_args.args[1])
        self.assertIn("A new live ruling", reviewer.call_args.args[1])
        self.assertIn("Pinned scope", reviewer.call_args.args[1])

    def test_new_first_attempt_replaces_previous_run_snapshot(self):
        self.launch_snapshot()
        self.comments[0]["body"] = "Ruling for a new run"
        self.launch_snapshot()
        current = json.loads((self.wt / ".factory/issue-7.json").read_text())
        self.assertEqual(current["comments"][0]["body"], "Ruling for a new run")

    def test_nonfirst_attempt_keeps_existing_launch_snapshot(self):
        self.launch_snapshot()
        original = json.loads((self.wt / ".factory/issue-7.json").read_text())
        self.comments[0]["body"] = "Later ruling"
        dispatch.build_prompt(7, self.wt, attempt=0)
        self.assertEqual(json.loads((self.wt / ".factory/issue-7.json").read_text()), original)

    def test_reviewer_does_not_inherit_unrequested_worker_snapshot(self):
        self.launch_snapshot()
        with mock.patch.dict(os.environ, {
            ticket_snapshot.ENV: str(self.wt / ".factory/issue-7.json"),
        }):
            proc = dispatch._run_reviewer([
                sys.executable, "-c", "import os; assert 'FACTORY_ISSUE_SNAPSHOT' not in os.environ",
            ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
