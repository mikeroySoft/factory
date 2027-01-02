"""Exercise manager CLOSE through real subprocesses and a stateful fake gh."""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_factory

from factory import config, dispatch, lifecycle, manage

TOKEN = "ghp_" + "a1B2c3D4e5" * 3

GH = r'''
import json, sys
from pathlib import Path
p = Path(__file__).with_name("state.json")
s = json.loads(p.read_text())
a = sys.argv[1:]
op = " ".join(a[:2])
if op == s.get("fail"):
    print(s["error"], file=sys.stderr)
    sys.exit(1)
if op == "pr list":
    print("[]")
elif op == "pr view":
    if s["pr"] is None:
        print('no pull requests found for branch "agent/7"', file=sys.stderr)
        sys.exit(1)
    print(json.dumps(s["pr"]))
elif op == "issue list":
    print(json.dumps([s["issue"]] if s["issue"]["state"] == "OPEN" else []))
elif op == "issue view":
    print(json.dumps(s["issue"]))
elif a[0] == "api":
    if a[1].endswith("/timeline"):
        print(json.dumps(s["timeline"]))
    else:
        print(json.dumps(s["issue"]))
elif a[1] == "comment":
    s["comments"].append({"subject": a[0], "body": a[a.index("--body") + 1]})
    print(f'https://github.com/acme/widgets/issues/7#issuecomment-{100 + len(s["comments"])}')
elif op == "issue edit":
    s["issue"]["labels"].append({"name": a[a.index("--add-label") + 1]})
elif op == "issue close":
    s["issue"].update(state="CLOSED", reason=a[a.index("--reason") + 1])
elif op == "pr close":
    s["pr"]["state"] = "CLOSED"
else:
    raise AssertionError(a)
p.write_text(json.dumps(s))
'''


class ManagerCloseJournalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        test_factory.host_file("")

    def scenario(self, code="no_change", pr=None, child=False, fail=None, error=""):
        repo, stubs, _ = test_factory.ManageTest.scenario(self)
        (repo / config.CONFIG_NAME).write_text(
            '[manager]\ncommand = ["printf", "DECISION: CLOSE\\nNo change should land."]\n'
        )
        journal = repo / ".factory/events.jsonl"
        rows = lifecycle.read_events(journal)
        rows[0].update(code=code, reason=code)
        if child:
            rows.insert(0, {"event": "issue-created", "ticket": 7, "parent": 1})
        journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
        gh = Path(stubs) / "gh"
        gh.write_text(f"#!{sys.executable}\n" + GH)
        state_path = Path(stubs) / "state.json"
        state_path.write_text(json.dumps({
            "pr": pr, "fail": fail, "error": error, "comments": [],
            "timeline": json.loads((repo / ".factory/timeline.json").read_text()),
            "issue": {"number": 7, "title": "Already handled", "body": "Original body",
                      "state": "OPEN", "labels": [{"name": config.LABEL_HUMAN}]},
        }))
        return repo, stubs, state_path

    def run_manager(self, repo, stubs, state_path):
        result = test_factory.factory(repo, "manage", path=stubs)
        self.assertEqual(result.returncode, 0, result.stderr)
        return lifecycle.read_events(repo / ".factory/events.jsonl"), json.loads(state_path.read_text())

    def test_close_without_open_pr_applies_each_escalation_and_provenance(self):
        for code, pr in (("no_change", None), ("pr_unpublished", None),
                         ("gate_failed", {"number": 9, "state": "CLOSED", "baseRefName": "main"})):
            for child in (False, True):
                with self.subTest(code=code, child=child):
                    rows, state = self.run_manager(*self.scenario(code, pr, child))
                    self.assertEqual(state["comments"], [
                        {"subject": "issue", "body": "Factory manager: No change should land."},
                    ])
                    if child:
                        self.assertEqual((state["issue"]["state"], state["issue"]["reason"]),
                                         ("CLOSED", "not planned"))
                    else:
                        self.assertEqual(state["issue"]["state"], "OPEN")
                        self.assertIn({"name": config.LABEL_WONTFIX}, state["issue"]["labels"])
                    decision = next(i for i, row in enumerate(rows) if row.get("event") == "manage")
                    receipt = next(i for i, row in enumerate(rows)
                                   if row.get("event") == "comment" and row.get("decision") == "CLOSE")
                    self.assertLess(decision, receipt)
                    self.assertFalse(any(row.get("outcome") == "mechanism_failure" for row in rows))
                    self.assertFalse(any(row.get("event") == "handoff" for row in rows))
                    terminal = next(row for row in rows if row.get("kind") == "exit" and row.get("stage") == "manage")
                    self.assertNotIn("error", terminal)

    def test_failed_apply_journals_redacted_stderr(self):
        for command in ("pr view", "pr comment", "pr close", "issue comment", "issue edit", "issue close"):
            with self.subTest(command=command):
                error = "discarded prefix\n" + "x " * 1200 + f"\nGraphQL denied {TOKEN}\n"
                rows, _ = self.run_manager(*self.scenario(
                    pr={"number": 9, "state": "OPEN", "baseRefName": "main"},
                    child=command == "issue close", fail=command, error=error,
                ))
                terminal = next(row for row in rows if row.get("kind") == "exit" and row.get("stage") == "manage")
                self.assertEqual((terminal["outcome"], terminal["reason"]),
                                 ("mechanism_failure", "github_command_failed"))
                self.assertIn("GraphQL denied [REDACTED]", terminal.get("error", ""))
                self.assertLessEqual(len(terminal["error"]), 2000)
                self.assertNotIn("discarded prefix", terminal["error"])
                self.assertNotIn(TOKEN, json.dumps(rows))

    def test_failed_apply_without_stderr_keeps_exception_diagnosis(self):
        rows, _ = self.run_manager(*self.scenario(fail="pr view"))
        terminal = next(row for row in rows if row.get("kind") == "exit" and row.get("stage") == "manage")
        self.assertEqual((terminal["outcome"], terminal["reason"]),
                         ("mechanism_failure", "github_command_failed"))
        self.assertTrue(terminal.get("error"))

    def test_merged_or_other_base_pr_requires_human_without_mutation(self):
        for pr in ({"number": 9, "state": "MERGED", "baseRefName": "main"},
                   {"number": 9, "state": "OPEN", "baseRefName": "stable"}):
            with self.subTest(pr=pr):
                rows, state = self.run_manager(*self.scenario("gate_failed", pr))
                terminal = next(row for row in rows if row.get("kind") == "exit" and row.get("stage") == "manage")
                self.assertEqual((terminal["outcome"], terminal["reason"]),
                                 ("mechanism_failure", "github_command_failed"))
                self.assertTrue(terminal.get("error"))
                self.assertEqual(state["pr"], pr)
                self.assertEqual(state["issue"]["state"], "OPEN")
                self.assertNotIn({"name": config.LABEL_WONTFIX}, state["issue"]["labels"])
                self.assertFalse(any(comment["body"] == "Factory manager: No change should land."
                                     for comment in state["comments"]))

    def test_close_receipt_is_written_only_for_a_successful_pr_close(self):
        for command in (None, "pr close", "issue comment", "issue edit", "issue close"):
            with self.subTest(command=command):
                pr = (
                    {"number": 9, "state": "OPEN", "baseRefName": "main"}
                    if command else {"number": 9, "state": "CLOSED", "baseRefName": "main"}
                )
                rows, _ = self.run_manager(*self.scenario(
                    pr=pr, child=command == "issue close", fail=command, error="denied",
                ))
                self.assertEqual(
                    [row["pr"] for row in rows if row.get("event") == "pr-closed"],
                    [9] if command in ("issue comment", "issue edit", "issue close") else [],
                )

    def stub_close_timestamp(self, state_path, stamp, *, fail_read=False):
        gh = state_path.with_name("gh")
        script = gh.read_text().replace(
            '    s["pr"]["state"] = "CLOSED"',
            f'    s["pr"].update(state="CLOSED", closedAt={stamp!r})',
        ).replace(
            'if op == "pr list":\n    print("[]")',
            'if op == "pr list":\n'
            '    print(json.dumps([dict(s["pr"], mergedAt=None)] '
            'if "--state" in a and a[a.index("--state") + 1] == "closed" else []))',
        ).replace(
            'elif op == "issue edit":\n    s["issue"]["labels"].append({"name": a[a.index("--add-label") + 1]})',
            'elif op == "issue edit":\n'
            '    if "--remove-label" in a:\n'
            '        label = a[a.index("--remove-label") + 1]\n'
            '        s["issue"]["labels"] = [row for row in s["issue"]["labels"] if row["name"] != label]\n'
            '    else:\n'
            '        s["issue"]["labels"].append({"name": a[a.index("--add-label") + 1]})',
        )
        if fail_read:
            script = script.replace('elif op == "pr view":\n', 'elif op == "pr view":\n'
                                    '    if a[-1] == "closedAt":\n        sys.exit(1)\n')
        gh.write_text(script)

    def test_successful_close_records_exactly_one_pr_close(self):
        scenario = self.scenario(pr={"number": 9, "state": "OPEN", "baseRefName": "main"})
        self.stub_close_timestamp(scenario[2], datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        rows, state = self.run_manager(*scenario)
        self.assertEqual(state["pr"]["state"], "CLOSED")
        closes = [row for row in rows if row.get("event") == "pr-closed"]
        self.assertEqual(len(closes), 1)
        self.assertEqual({key: closes[0][key] for key in ("pr", "ticket", "by", "reason")}, {
            "pr": 9, "ticket": 7, "by": "manager", "reason": "No change should land.",
        })
        self.assertRegex(closes[0]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        rows, _ = self.run_manager(*scenario)
        self.assertEqual([row for row in rows if row.get("event") == "pr-closed"], closes)

    def test_reopened_pr_settles_again_through_manager_and_weekly_cli(self):
        from factory import stats

        now = datetime.now(UTC).replace(microsecond=0)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        start = now - timedelta(days=7)
        for decision in ("RESOLVE", "CLOSE"):
            for rotate in (False, True):
                with self.subTest(decision=decision, rotate=rotate):
                    repo, stubs, state_path = self.scenario(
                        pr={"number": 9, "state": "OPEN", "changedFiles": 0, "baseRefName": "main"},
                        child=True,
                    )
                    (repo / config.CONFIG_NAME).write_text(
                        f'[manager]\ncommand = ["printf", "DECISION: {decision}\\nAlready handled."]\n'
                    )
                    self.stub_close_timestamp(state_path, stamp)
                    journal = repo / ".factory/events.jsonl"
                    opened = (now - timedelta(days=40)).isoformat()
                    old_close = (now - timedelta(days=30)).isoformat()
                    lifecycle.append(journal, {"event": "pr-opened", "at": opened, "pr": 9, "ticket": 7})
                    lifecycle.append(journal, {"event": "pr-closed", "at": old_close, "pr": 9,
                                               "ticket": 7, "by": "external", "reason": "Old closure"})
                    lifecycle.append(journal, {"event": "merged", "at": stamp, "pr": 10, "ticket": 8})
                    if rotate:
                        with mock.patch.object(lifecycle, "MAX_BYTES", 1):
                            lifecycle.append(journal, {"event": "fixture", "at": stamp})
                        self.assertTrue(journal.with_name("events.jsonl.1.gz").exists())
                    rows, _ = self.run_manager(repo, stubs, state_path)
                    closes = [row for row in rows if row.get("event") == "pr-closed"]
                    self.assertEqual([(row["at"], row["by"]) for row in closes],
                                     [(old_close, "external"), (stamp, "manager")])
                    metrics = stats.weekly_metrics(rows, start, now, None)
                    self.assertEqual((metrics["merge_rate"], metrics["closed_unmerged"],
                                      metrics["closed_unmerged_by"]), (0.5, 1, {"manager": 1}))
                    for flags in (("--week", "--json"), ("--week",)):
                        result = test_factory.factory(repo, "stats", *flags, path=stubs)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if "--json" in flags:
                            metrics = json.loads(result.stdout)
                            self.assertEqual((metrics["merge_rate"], metrics["closed_unmerged"],
                                              metrics["closed_unmerged_by"]), (0.5, 1, {"manager": 1}))
                        else:
                            self.assertIn("Merge rate: 0.5 (1/2)", result.stdout)
                            self.assertIn("Closed unmerged: 1 ({'manager': 1})", result.stdout)
                    self.assertEqual([row for row in lifecycle.read_events(journal)
                                      if row.get("event") == "pr-closed"], closes)

    def test_scheduled_dispatch_completes_manager_decision_when_close_metadata_fails(self):
        began = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
        closed_at = (began + timedelta(seconds=1)).isoformat()
        ended = began + timedelta(seconds=2)
        for decision, reason in (("RESOLVE", "completed"), ("CLOSE", "not planned")):
            with self.subTest(decision=decision):
                repo, stubs, state_path = self.scenario(
                    pr={"number": 9, "state": "OPEN", "changedFiles": 0, "baseRefName": "main"},
                    child=True,
                )
                (repo / config.CONFIG_NAME).write_text(
                    f'[manager]\ncommand = ["printf", "DECISION: {decision}\\nAlready handled."]\n'
                )
                self.stub_close_timestamp(state_path, closed_at, fail_read=True)
                cfg = config.load(repo)
                journal = cfg.factory / "events.jsonl"
                lifecycle.append(journal, {"at": began.isoformat(), "event": "merged", "pr": 10, "ticket": 8})
                with (
                    mock.patch.dict(os.environ, {"PATH": f"{stubs}:{os.environ['PATH']}"}),
                    mock.patch.object(config, "load", return_value=cfg),
                    mock.patch.object(dispatch, "pin_root", return_value=[]),
                    mock.patch.object(dispatch, "github_preflight", return_value=None),
                    mock.patch.multiple(
                        dispatch, worker_health_pass=mock.DEFAULT, observe_owner_requeues=mock.DEFAULT,
                        land_pass=mock.DEFAULT, review_intake_pass=mock.DEFAULT, ticket_pass=mock.DEFAULT,
                    ),
                    mock.patch("factory.learn.learn_pass"),
                    mock.patch.object(manage, "datetime") as clock,
                ):
                    clock.now.side_effect = [began, ended]
                    self.assertEqual(dispatch.main([]), 0)
                state = json.loads(state_path.read_text())
                self.assertEqual((state["pr"]["state"], state["issue"]["state"], state["issue"]["reason"]),
                                 ("CLOSED", "CLOSED", reason))
                if decision == "RESOLVE":
                    self.assertNotIn({"name": config.LABEL_HUMAN}, state["issue"]["labels"])
                rows = lifecycle.read_events(journal)
                manager_exit = next(row for row in rows if row.get("kind") == "exit"
                                    and row.get("stage") == "manage")
                self.assertNotEqual(manager_exit["outcome"], "mechanism_failure")
                initial = [row for row in rows if row.get("event") == "pr-closed"]
                self.assertEqual([(row["pr"], row["by"], row["ticket"]) for row in initial], [(9, "manager", 7)])
                reclosed_at = (ended + timedelta(seconds=1)).isoformat()
                for stamp, closer in ((closed_at, "manager"), (reclosed_at, "external")):
                    state["pr"]["closedAt"] = stamp
                    state_path.write_text(json.dumps(state))
                    result = test_factory.factory(repo, "stats", "--week", "--json", path=stubs)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["closed_pr_reconciliation"], "available")
                    self.assertEqual(report["merge_rate"], 0.5)
                    self.assertEqual(report["closed_unmerged_by"], {closer: 1})
                    rows = [row for row in lifecycle.read_events(journal) if row.get("event") == "pr-closed"]
                    self.assertEqual(rows[:1], initial)
                    self.assertEqual([row["by"] for row in rows],
                                     ["manager"] if closer == "manager" else ["manager", "external"])


if __name__ == "__main__":
    unittest.main()
