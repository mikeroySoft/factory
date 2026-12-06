"""#1153: pass listings are metadata-only; selected work retains its body."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, handoff, learn, lifecycle, manage, stats, triage, watch


class LightweightListsTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root, "acme/widgets", manager=["manager-stub"], signoff=False)
        self.cfg.factory.mkdir()
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, EVENTS=self.cfg.factory / "events.jsonl",
            LOGS=self.cfg.factory / "logs", UPSTREAM=None,
        ))
        self.enterContext(patch.multiple(stats, create=True, cfg=self.cfg))

    def test_pass_list_calls_never_request_body_or_comments(self):
        calls = []

        def listing(args, **kwargs):
            calls.append(args)
            return []

        with patch.object(dispatch, "gh_json", side_effect=listing), \
                patch.object(learn, "promote_pass"), \
                patch.object(learn, "finished_since_learn", return_value=learn.AUTO_EVERY), \
                patch.object(stats, "gh", side_effect=lambda *args: listing(list(args))), \
                patch.object(stats, "audit_by_ticket", return_value={}), \
                patch.object(triage, "gh", side_effect=lambda *args, **kw: json.dumps(listing(list(args)))):
            dispatch.frontier()
            dispatch.open_sync_issue()
            dispatch.review_intake_pass(True)
            dispatch.merge_pass_locked(True)
            manage.manage_pass(True)
            handoff.handoff_pass(True)
            learn.auto_learn(self.cfg, True)
            stats.collect_rows()
            stats.escapes()
            triage.list_needs_triage()
            watch.open_filings(self.cfg.repo)
        for args in calls:
            with self.subTest(args=args):
                if args[:2] in (["issue", "list"], ["pr", "list"]):
                    fields = set(args[args.index("--json") + 1].split(","))
                    self.assertFalse(fields & {"body", "comments"}, args)

    def test_frontier_reads_bodies_only_for_schedulable_candidates(self):
        rows = [
            {"number": 1, "title": "initiative", "labels": [{"name": "initiative"}], "assignees": []},
            {"number": 2, "title": "assigned", "labels": [], "assignees": [{"login": "alice"}]},
            {"number": 3, "title": "candidate", "labels": [], "assignees": []},
        ]
        reads = []

        def github(args):
            if args[:2] == ["issue", "list"]:
                fields = args[args.index("--json") + 1].split(",")
                return [{k: v for k, v in row.items() if k in fields} for row in rows]
            self.assertEqual(args[:3], ["issue", "view", "3"])
            reads.append(3)
            return {"body": "Blocked by: #99"}

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "open_blockers", return_value=[99]) as blockers:
            result = dispatch.frontier()
        self.assertEqual(reads, [3])
        blockers.assert_called_once_with(3, "Blocked by: #99")
        self.assertEqual([row["held"] for row in result], ["initiative record", "assigned", "blocked by #99"])

    def test_escalation_fetches_body_only_after_selecting_actionable_round(self):
        packet = self.cfg.factory / "packet.md"
        packet.write_text("gate evidence")
        dispatch.record("escalate", ticket=3, round=1, packet=str(packet), reason="gate_failed")
        rows = [{"number": n, "title": f"ticket {n}", "labels": []} for n in (1, 3)]
        reads, prompts = [], []

        def github(args):
            if args[:2] == ["issue", "list"]:
                return rows
            self.assertEqual(args[:3], ["issue", "view", "3"])
            reads.append(3)
            return {"body": "selected ticket acceptance criteria"}

        def run(cmd, **kwargs):
            if cmd[0] == "manager-stub":
                prompts.append((self.cfg.factory / "manager-prompt-3.md").read_text())
                return subprocess.CompletedProcess(cmd, 0, "DECISION: HUMAN\nNeeds owner", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "initiative_kind", return_value=False), \
                patch.object(manage, "human_activity", return_value=False), \
                patch.object(manage, "apply"), \
                patch.object(manage, "record_manager_decision"), \
                patch.object(dispatch, "run", side_effect=run):
            manage.escalation_pass()
        self.assertEqual(reads, [3])
        self.assertEqual(len(prompts), 1)
        self.assertIn("selected ticket acceptance criteria", prompts[0])
