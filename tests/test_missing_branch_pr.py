"""Optional agent-branch PR reads must not report expected absence as a failed command."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from factory import config, dispatch, handoff, lifecycle, manage, plan


class MissingBranchPrTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = config.Config(Path(temp.name), "acme/widgets")
        dispatch.configure(self.cfg)
        self.cfg.factory.mkdir(exist_ok=True)
        self.route = {"status": "resolved", "owner": "owner", "candidates": []}
        self.paths = []
        self.pr = None
        self.code = 1
        self.error = None
        self.commands = []
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        mock.patch.object(plan.Reader, "route", autospec=True, side_effect=self.route_ticket).start()
        patcher = mock.patch.object(dispatch, "_run", side_effect=self.command)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}).start()

    def route_ticket(self, reader, n, reason, paths) -> None:
        self.paths.append((n, paths))
        reader.result["route"] = self.route

    def command(self, cmd, cwd, check, stdout, stderr, env, timeout):
        self.commands.append(cmd)
        # Keep lazy scopes visible so this fixture can inspect each ticket's final outcome.
        if execution := lifecycle.current():
            execution.commit()
        if cmd[:3] == ["gh", "pr", "view"]:
            if self.pr is None:
                err = self.error if self.error is not None else f'no pull requests found for branch "{cmd[3]}"\n'
                result = subprocess.CompletedProcess(cmd, self.code, "", err)
            else:
                result = subprocess.CompletedProcess(cmd, 0, json.dumps(self.pr), "")
        elif cmd[:3] == ["gh", "issue", "list"]:
            result = subprocess.CompletedProcess(cmd, 0, json.dumps([{"number": n} for n in (7, 8, 9)]), "")
        elif cmd[:2] == ["gh", "api"]:
            result = subprocess.CompletedProcess(cmd, 0, '{"ahead_by": 0}', "")
        else:
            result = subprocess.CompletedProcess(cmd, 0, "https://example.test/comment", "")
        if check:
            result.check_returncode()
        return result

    def test_observe_missing_pr_is_quiet(self) -> None:
        observed = handoff.observe(self.cfg, 7, {"code": "gate_failed"})
        self.assertEqual(observed, {"route": self.route, "pr_url": None})
        self.assertEqual(self.paths, [(7, [])])
        self.assertNotIn("command failed", self.output.getvalue())

    def test_parked_tickets_with_receipts_are_observed_without_noise_or_comments(self) -> None:
        for n in (7, 8, 9):
            lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": n, "round": 1,
                                             "packet": "unused", "reason": "gate failed"})
            lifecycle.append(dispatch.EVENTS, {"event": "comment", "ticket": n, "kind": "handoff",
                                             "request": f"{n}/1", "target": "@owner"})
        with mock.patch.object(dispatch, "initiative_kind", return_value=None):
            handoff.handoff_pass()
        self.assertEqual(self.paths, [(7, []), (8, []), (9, [])])
        self.assertFalse(any(cmd[:3] == ["gh", "issue", "comment"] for cmd in self.commands))
        self.assertNotIn("command failed", self.output.getvalue())
        exits = [e for e in lifecycle.read_events(dispatch.EVENTS) if e.get("kind") == "exit"]
        self.assertEqual([e["outcome"] for e in exits], ["completed", "completed", "completed"])

    def test_real_failures_are_still_logged(self) -> None:
        for error in ("authentication required", "error connecting to api.github.com",
                      "API rate limit exceeded", 'no pull requests found for branch "agent/8"',
                      'no pull requests found for branch "agent/7"\nnetwork error'):
            with self.subTest(error=error):
                self.error = error
                self.output.seek(0)
                self.output.truncate(0)
                self.assertIsNone(handoff.observe(self.cfg, 7, {})["pr_url"])
                self.assertIn("command failed (exit 1); stderr tail:\n" + error, self.output.getvalue())

    def test_missing_diagnostic_with_other_exit_status_is_logged(self) -> None:
        self.code = 2
        handoff.observe(self.cfg, 7, {})
        self.assertIn("command failed (exit 2); stderr tail:", self.output.getvalue())

    def test_existing_pr_supplies_url_and_routing_paths(self) -> None:
        self.pr = {"url": "https://example.test/pull/17", "files": [{"path": "src/auth.py"}]}
        self.assertEqual(handoff.observe(self.cfg, 7, {}),
                         {"route": self.route, "pr_url": self.pr["url"]})
        self.assertEqual(self.paths, [(7, ["src/auth.py"])])
        self.assertEqual(self.output.getvalue(), "")

    def test_optional_manager_lookups_are_quiet(self) -> None:
        for decision in ("RESOLVE", "CLOSE"):
            with self.subTest(decision=decision):
                self.commands.clear()
                self.output.seek(0)
                self.output.truncate(0)
                with mock.patch.object(dispatch, "comment_receipt"):
                    manage.apply(7, {"title": "Already fixed"}, decision, "Present on main.", None, Path("unused"))
                self.assertTrue(any(cmd[:3] == ["gh", "issue", "comment"] for cmd in self.commands))
                self.assertNotIn("command failed", self.output.getvalue())

    def test_required_fix_lookup_still_refuses_and_logs(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            manage.apply(7, {}, "FIX", "Fix it.", None, Path("unused"))
        self.assertIn("command failed (exit 1); stderr tail:", self.output.getvalue())
        self.assertEqual(len(self.commands), 1)

    def test_optional_read_does_not_quiet_later_required_lookup(self) -> None:
        for pr in (None, {"url": "https://example.test/pull/17", "files": []}):
            with self.subTest(pr=pr):
                self.pr = pr
                handoff.observe(self.cfg, 7, {})
                self.output.seek(0)
                self.output.truncate(0)
                self.pr = None
                with self.assertRaises(subprocess.CalledProcessError):
                    manage.apply(7, {}, "FIX", "Fix it.", None, Path("unused"))
                self.assertIn("command failed (exit 1); stderr tail:", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
