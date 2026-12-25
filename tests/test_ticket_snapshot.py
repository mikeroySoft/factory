"""Credential-free ticket evidence and pre-review decision drift (#1207)."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import binding, config, dispatch


class TicketSnapshotTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cfg = config.Config(self.root, "acme/widgets")
        dispatch.configure(self.cfg)
        self.cfg.factory.mkdir()
        self.wt = self.root / "worktree"
        (self.wt / ".factory").mkdir(parents=True)
        self.issue = {"title": "Authorized work", "body": "Acceptance: implement the ruling.",
                      "comments": [{"id": "IC_node", "body": "older window", "author": {"login": "pm"}}]}
        self.comments = [{"id": 7537429848, "body": "Factory PM ruling: supersedes the old scope.",
                          "user": {"login": "pm"}, "updated_at": "2026-12-10T12:00:00Z"}]
        self.fetches = []
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.github))
        self.enterContext(mock.patch.object(dispatch, "admit_plan", return_value=None))
        self.enterContext(mock.patch.object(dispatch.brief, "ensure", return_value=""))
        self.enterContext(mock.patch.object(binding, "accepted", return_value=None))

    def github(self, args, **kwargs):
        self.fetches.append(args)
        if args[:2] == ["issue", "view"]:
            return copy.deepcopy(self.issue)
        if args[:3] == ["api", "--paginate", "--slurp"]:
            return [[], copy.deepcopy(self.comments)]
        self.fail(f"Unexpected GitHub read: {args}")

    def launch_snapshot(self):
        return dispatch.build_prompt(7, self.wt, attempt=1)

    def test_worker_with_empty_gh_config_sees_cited_ruling(self):
        prompt = self.launch_snapshot()
        script = """
import json, os
from pathlib import Path
assert not list(Path(os.environ['GH_CONFIG_DIR']).iterdir())
assert not any(k in os.environ for k in ('GH_TOKEN', 'GITHUB_TOKEN'))
p = Path(os.environ['FACTORY_ISSUE_SNAPSHOT'])
print(p.with_suffix('.md').read_text())
"""
        log = self.root / "worker.log"
        with mock.patch.dict(os.environ, {"GH_TOKEN": "dispatcher", "GITHUB_TOKEN": "dispatcher"}), \
                mock.patch.object(dispatch, "_activity", return_value=()), \
                mock.patch.object(dispatch, "_watch", side_effect=lambda proc, *a: (proc.wait(), None)[1]):
            code, fired = dispatch.run_worker(
                [sys.executable, "-c", script], self.wt, log, self.wt / ".factory/handoff-7.md",
                journal=False,
            )
        self.assertEqual((code, fired), (0, None), log.read_text())
        for text in (prompt, log.read_text()):
            self.assertIn(self.comments[0]["body"], text)
            self.assertIn("7537429848", text)
            self.assertIn("Fetched at:", text)
        self.assertTrue(any("--paginate" in args for args in self.fetches))

    def test_rulings_added_edited_deleted_and_body_changes_flagged_before_review(self):
        for change in ("added", "edited", "deleted", "body"):
            with self.subTest(change=change):
                self.comments = [{"id": 7537429848, "body": "Original PM ruling", "user": {"login": "pm"}}]
                self.launch_snapshot()
                if change == "added":
                    self.comments.append({"id": 99, "body": "New owner decision", "user": {"login": "owner"}})
                elif change == "edited":
                    self.comments[0]["body"] = "Superseding PM ruling"
                elif change == "deleted":
                    self.comments = []
                else:
                    self.issue["body"] += "\nChanged acceptance."
                report = self.wt / ".factory/gate-report-7.md"
                report.write_text("# Gate: PASS\n")
                result = {"verdict": "APPROVE", "findings": "VERDICT: APPROVE", "usage": None,
                          "accepted": True, "reason": "APPROVE", "returncode": 0, "parsed": True,
                          "actual_head": "head", "counts": {}, "rejection_reason": None}
                with mock.patch.object(dispatch, "run_reviewer", return_value=result) as reviewer:
                    dispatch.review(self.wt, 7, report.read_text(), "head")
                prompt = reviewer.call_args.args[1]
                for text in (prompt, report.read_text()):
                    self.assertIn("Ticket ruling drift", text)
                    self.assertIn("body edited" if change == "body" else f"comment {99 if change == 'added' else 7537429848}: {change}", text)
                    self.assertIn("Fetched at:", text)
                # Deleted rulings remain in the launch evidence for the reviewer.
                self.assertIn("Original PM ruling", prompt)
                if self.comments:
                    self.assertIn(self.comments[-1]["body"], prompt)

    def test_review_refresh_failure_does_not_launch_reviewer(self):
        self.launch_snapshot()
        with mock.patch.object(dispatch, "gh_json", side_effect=subprocess.CalledProcessError(1, ["gh"])), \
                mock.patch.object(dispatch, "run_reviewer") as reviewer, \
                self.assertRaises(subprocess.CalledProcessError):
            dispatch.review(self.wt, 7, "PASS", "head")
        reviewer.assert_not_called()

    def test_unchanged_rulings_do_not_report_drift(self):
        self.launch_snapshot()
        from factory import ticket_snapshot

        before = json.loads((self.wt / ".factory/issue-7.json").read_text())
        after = ticket_snapshot.fetch(7, self.cfg.repo, dispatch.gh_json)
        self.assertEqual(ticket_snapshot.drift(before, after), "")

    def test_gate_retry_preserves_launch_evidence_for_drift_comparison(self):
        from factory import ticket_snapshot

        self.launch_snapshot()
        original = json.loads((self.wt / ".factory/issue-7.json").read_text())
        self.comments[0]["body"] = "Owner revised the ruling during the first attempt"
        prompt = dispatch.build_prompt(7, self.wt, attempt=2)
        retained = json.loads((self.wt / ".factory/issue-7.json").read_text())
        self.assertEqual(retained, original)
        self.assertIn(original["comments"][0]["body"], prompt)
        latest = ticket_snapshot.fetch(7, self.cfg.repo, dispatch.gh_json)
        self.assertIn("comment 7537429848: edited", ticket_snapshot.drift(retained, latest))

    def test_manager_fix_refreshes_previous_run_but_retains_same_run_retries(self):
        from factory import lifecycle, ticket_snapshot

        with lifecycle.scope(dispatch.EVENTS, "ticket", ticket=7):
            self.launch_snapshot()
        self.comments.append({"id": 99, "body": "Owner decision: authorize Manager FIX",
                              "user": {"login": "owner"}})
        with lifecycle.scope(dispatch.EVENTS, "manager", ticket=7):
            prompt = dispatch.build_prompt(7, self.wt, attempt=4)
            baseline = json.loads((self.wt / ".factory/issue-7.json").read_text())
            self.assertIn("Owner decision: authorize Manager FIX", prompt)
            latest = ticket_snapshot.fetch(7, self.cfg.repo, dispatch.gh_json)
            self.assertEqual(ticket_snapshot.drift(baseline, latest), "")
            self.comments[-1]["body"] = "Owner decision: changed during FIX"
            dispatch.build_prompt(7, self.wt, attempt=5)
            retained = json.loads((self.wt / ".factory/issue-7.json").read_text())
            self.assertEqual(retained, baseline)
            latest = ticket_snapshot.fetch(7, self.cfg.repo, dispatch.gh_json)
            self.assertIn("comment 99: edited", ticket_snapshot.drift(retained, latest))


if __name__ == "__main__":
    unittest.main()
