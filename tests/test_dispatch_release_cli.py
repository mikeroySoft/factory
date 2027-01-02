"""Real CLI passes: approval releases the assignment, then the open PR holds the ticket."""
from __future__ import annotations

import json
import os
import unittest
from contextlib import chdir
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_dispatch_lifecycle as support

# The shared stand-in reports no assignees; this one keeps what the dispatcher edits.
GH = support.GH.replace('"assignees": []', '"assignees": [{"login": x} for x in s.get("assignees", [])]').replace(
    '[{"name": "factory-approved"}]', '([{"name": "factory-approved"}] if s.get("approved") else [])',
).replace(
    'if a[:2] == ["issue", "view"]:', '''if a[:2] == ["pr", "edit"] and "--add-label" in a:
    s["approved"] = True
    p.write_text(json.dumps(s))
if a[:2] == ["issue", "edit"] or a[:2] == ["issue", "create"]:
    s.setdefault("gh", []).append(a)
    if "--add-assignee" in a or "--assignee" in a:
        s["assignees"] = list(dict.fromkeys([*s.get("assignees", []), "runner"]))
    if "--remove-assignee" in a:
        login = a[a.index("--remove-assignee") + 1]
        s["assignees"] = [value for value in s.get("assignees", []) if value != login]
    p.write_text(json.dumps(s))
if a[:2] == ["issue", "view"]:''', 1)


class DispatchReleaseCLI(unittest.TestCase):
    git = support.LocalCLI.git
    write_config = support.LocalCLI.write_config
    cli = support.LocalCLI.cli

    def setUp(self):
        support.LocalCLI.setUp(self)
        (self.bin / "gh").write_text(GH)

    def test_newly_filed_sync_issue_has_no_assignee(self):
        with chdir(self.repo), mock.patch.dict(os.environ, {**self.env, lifecycle.CONTEXT_ENV: ""}):
            dispatch.configure(config.load(self.repo))
            dispatch.FACTORY.mkdir(exist_ok=True)
            self.assertEqual(dispatch.sync_issue("a" * 40, "1", "is staged", "evidence"), 7)
            filed = dispatch.gh_json(["issue", "view", "7", "--repo", "local/smoke", "--json", "assignees"])
        self.assertEqual(filed["assignees"], [])
        [create] = [call for call in json.loads(self.state.read_text())["gh"] if call[1] == "create"]
        self.assertNotIn("--assignee", create)

    def test_approval_releases_the_assignment_and_the_open_pr_holds_the_next_hand_run(self):
        first = self.cli("dispatch", "--ticket", "7")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        state = json.loads(self.state.read_text())
        self.assertTrue(any("--add-assignee" in call for call in state["gh"]))
        self.assertEqual((state["pr"], state["assignees"]), (True, []))
        rows = lifecycle.read_events(self.events)
        self.assertEqual([(row["ticket"], row["login"], row["exit_path"]) for row in rows
                          if row.get("event") == "assignee-cleared"], [(7, "runner", "done")])
        remote = self.git("ls-remote", "origin", "refs/heads/agent/7").stdout

        second = self.cli("dispatch", "--ticket", "7")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("open agent PR #70", second.stdout)
        self.assertEqual(json.loads(self.state.read_text())["assignees"], [])
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent/7").stdout, remote)
        attempts = [sum(row.get("event") == "attempt" for row in journal)
                    for journal in (rows, lifecycle.read_events(self.events))]
        self.assertEqual(attempts[0], attempts[1])

    def test_next_pass_settles_a_killed_runs_assignment_but_a_dry_run_only_reports(self):
        self.events.parent.mkdir(exist_ok=True)
        lifecycle.append(self.events, {"at": "2026-12-01T00:00:00Z", "event": "assignment",
                                       "ticket": 7, "owner": "factory", "login": "runner"})
        state = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**state, "assignees": ["runner"]}))
        for args in (("--dry-run", "--ticket", "7"), ("--land-only",)):
            result = self.cli("dispatch", *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(self.state.read_text())["assignees"], ["runner"])
        result = self.cli("dispatch", "--ticket", "7")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.state.read_text())["assignees"], [])
        self.assertEqual([(row["login"], row["exit_path"]) for row in lifecycle.read_events(self.events)
                          if row.get("event") == "assignee-cleared"], [("runner", "settled"), ("runner", "done")])


    def test_hand_run_settles_only_its_ticket_with_the_original_login(self):
        self.events.parent.mkdir(exist_ok=True)
        for ticket, login in ((7, "old-runner"), (8, "other-runner")):
            lifecycle.append(self.events, {"at": "2026-12-01T00:00:00Z", "event": "assignment",
                                           "ticket": ticket, "owner": "factory", "login": login})
        self.state.write_text(json.dumps({"assignees": ["old-runner", "runner", "other-runner"]}))
        result = self.cli("dispatch", "--ticket", "7")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.state.read_text())["assignees"], ["runner", "other-runner"])
        events = lifecycle.read_events(self.events)
        self.assertEqual([(row["ticket"], row["login"]) for row in events if row["event"] == "assignee-cleared"],
                         [(7, "old-runner")])

if __name__ == "__main__":
    unittest.main()
