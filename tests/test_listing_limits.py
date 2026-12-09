"""Queue scans must see work older than gh's default 30 newest results (#1005)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, runtime_events, triage
from tests.gh_helpers import owner_state_default


class ListingLimitsTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = config.Config(Path(temp), "acme/widgets", signoff=False)
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(mock.patch.dict(dispatch.__dict__, {
            "cfg": self.cfg, "ROOT": self.cfg.root, "REPO": self.cfg.repo,
            "UPSTREAM": None, "FACTORY": self.cfg.factory, "EVENTS": self.events,
        }))
        self.enterContext(mock.patch.dict(triage.__dict__, {"cfg": self.cfg}))
        self.enterContext(mock.patch("factory.learn.promote_pass"))

    @staticmethod
    def listed(args, items):
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
        return items[:limit]

    def test_merge_chooses_oldest_approved_pr_beyond_default_limit(self):
        prs = [{
            "number": n, "headRefName": f"agent/{n}", "headRefOid": f"{n:040x}",
            "baseRefName": "main", "isDraft": False,
            "labels": [{"name": config.LABEL_APPROVED}], "reviewDecision": "APPROVED",
            "state": "OPEN", "title": f"Change {n}",
        } for n in range(31, 0, -1)]
        for pr in prs:
            n, head = pr["number"], pr["headRefOid"]
            for row in (
                {"event": "attempt", "gate": "PASS", "actual_head": head},
                {"event": "review", "verdict": "APPROVE", "accepted": True,
                 "actual_head": head},
                {"event": "approved", "pr": n, "gate_head": head, "review_head": head,
                 "at": "2026-10-30T17:00:00Z"},
            ):
                lifecycle.append(self.events, {**row, "ticket": n, "head": head})

        def run(args, **kwargs):
            if args[:3] == ["gh", "pr", "list"]:
                result = self.listed(args, prs)
            elif args[:3] == ["gh", "pr", "view"]:
                result = next(pr for pr in prs if pr["number"] == int(args[3]))
            elif args[:3] == ["gh", "issue", "view"]:
                result = {"labels": []}
            elif args[0] == "gh" and (default := owner_state_default(args[1:])) is not NotImplemented:
                result = default
            elif args[:2] == ["gh", "api"]:
                result = {"behind_by": 0}
            elif args[:3] == ["gh", "pr", "merge"] or args[:2] == ["git", "fetch"]:
                result = None
            else:
                raise AssertionError(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

        with mock.patch.object(dispatch, "run", side_effect=run) as command, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]), \
                mock.patch.object(dispatch, "cleanup_after_merge"):
            dispatch.merge_pass_locked(False)
        merges = [call.args[0][3] for call in command.call_args_list
                  if call.args[0][:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merges, ["1"])
        self.assertEqual([row["pr"] for row in lifecycle.read_events(self.events)
                          if row.get("event") == "merged"], [1])

    def test_needs_triage_lists_oldest_issue_beyond_default_limit(self):
        issues = [{"number": n} for n in range(31, 0, -1)]
        with mock.patch.object(triage, "gh", side_effect=lambda *args, **kw:
                               json.dumps(self.listed(args, issues))):
            self.assertEqual(triage.list_needs_triage(), list(range(31, 0, -1)))

    def test_merge_warns_and_journals_only_at_full_limit(self):
        for count in (0, 999, 1000):
            with self.subTest(count=count):
                self.events.unlink(missing_ok=True)
                prs = [{"headRefName": "other", "isDraft": True} for _ in range(count)]
                output = io.StringIO()
                with mock.patch.object(dispatch, "gh_json", return_value=prs), \
                        contextlib.redirect_stdout(output):
                    dispatch.merge_pass_locked(False)
                warnings = [row for row in lifecycle.read_events(self.events)
                            if row.get("event") == "listing-saturated"]
                self.assertEqual(len(warnings), int(count == 1000))
                self.assertEqual("WARN" in output.getvalue(), count == 1000)
                if warnings:
                    self.assertEqual(warnings[0]["listing"], "merge")
                    self.assertEqual(warnings[0]["limit"], 1000)

    def test_triage_warns_and_journals_only_at_full_limit(self):
        for count in (0, 999, 1000):
            with self.subTest(count=count):
                self.events.unlink(missing_ok=True)
                issues = [{"number": n} for n in range(count, 0, -1)]
                output = io.StringIO()
                with mock.patch.object(triage, "gh", return_value=json.dumps(issues)), \
                        contextlib.redirect_stderr(output), \
                        lifecycle.scope(self.events, "triage", lazy=True) as execution:
                    numbers = triage.list_needs_triage(execution=execution)
                self.assertEqual(numbers, list(range(count, 0, -1)))
                warnings = [row for row in lifecycle.read_events(self.events)
                            if row.get("kind") == "warning"
                            and row.get("code") == "listing_saturated"]
                self.assertEqual(len(warnings), int(count == 1000))
                self.assertEqual("WARN" in output.getvalue(), count == 1000)
                if warnings:
                    self.assertEqual(warnings[0]["listing"], "needs-triage")
                    self.assertEqual(warnings[0]["limit"], 1000)

    def test_triage_saturation_preserves_runtime_history(self):
        issues = [{"number": n} for n in range(1000, 0, -1)]
        with mock.patch.object(triage, "gh", return_value=json.dumps(issues)), \
                contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(runtime_events._Observation, "process_state", return_value="alive"):
            with lifecycle.scope(self.events, "worker") as worker, \
                    lifecycle.scope(self.events, "triage", lazy=True) as execution:
                triage.list_needs_triage(execution=execution)
                active = runtime_events.project(self.events)
            completed = runtime_events.project(self.events)

        self.assertTrue(active["history"]["complete"], active["history"])
        self.assertEqual([row["kind"] for row in active["events"]].count("warning"), 1)
        runs = {row["execution_id"]: row for row in active["executions"]}
        for identity in (worker.execution_id, execution.execution_id):
            self.assertEqual(runs[identity]["state"], "active")
            self.assertEqual(runs[identity]["observation"], "fresh")
        self.assertTrue(completed["history"]["complete"], completed["history"])
        self.assertEqual([row["state"] for row in completed["executions"]],
                         ["completed", "completed"])
