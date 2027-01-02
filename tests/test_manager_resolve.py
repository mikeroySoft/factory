from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, manage
from tests.gh_helpers import owner_state_json


class ManagerResolveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        dispatch.configure(config.Config(Path(self.root.name), "acme/widgets"))

    def test_parse_is_escalation_only_and_requires_evidence(self) -> None:
        output = "DECISION: RESOLVE\nAlready shipped by PR #12 at abc123."
        self.assertEqual(manage.parse(output, {})[:2], (
            "RESOLVE", "Already shipped by PR #12 at abc123.",
        ))
        self.assertEqual(manage.parse("DECISION: RESOLVE\n", {})[0], "HUMAN")
        self.assertEqual(manage.parse(output, {}, approval=True)[0], "HUMAN")

    def test_apply_comments_before_close_and_does_not_requeue(self) -> None:
        result = subprocess.CompletedProcess([], 0, stdout="https://example.test/comment\n")
        no_pr = subprocess.CalledProcessError(1, ["gh"], stderr='no pull requests found for branch "agent/7"')
        no_branch = subprocess.CalledProcessError(1, ["gh"], stderr="gh: Not Found (HTTP 404)")
        with mock.patch.object(dispatch, "gh_json", side_effect=owner_state_json(side_effect=[no_pr, no_branch])), \
                mock.patch.object(dispatch, "run", return_value=result) as run, \
                mock.patch.object(dispatch, "comment_receipt"):
            manage.apply(
                7, {"title": "Already fixed"}, "RESOLVE",
                "Present on main in abc123 via PR #12.", None, Path("unused"),
            )

        commands = [call.args[0] for call in run.call_args_list]
        comment = next(i for i, command in enumerate(commands)
                       if command[1:3] == ["issue", "comment"])
        close = commands.index([
            "gh", "issue", "close", "7", "--repo", dispatch.REPO,
            "--reason", "completed",
        ])
        self.assertLess(comment, close)
        self.assertIn("Factory manager: Resolved without a code change.", commands[comment][-1])
        self.assertFalse(any("--add-label" in command and config.LABEL_AGENT in command
                             for command in commands))

    def test_apply_refuses_open_pr_with_changes(self) -> None:
        pr = {"number": 17, "state": "OPEN", "changedFiles": 2, "baseRefName": "main"}
        with mock.patch.object(dispatch, "gh_json", side_effect=owner_state_json(return_value=pr)), \
                mock.patch.object(dispatch, "run") as run, \
                self.assertRaisesRegex(ValueError, "with changes"):
            manage.apply(7, {"title": "Not fixed"}, "RESOLVE", "Claimed present on main.", None, Path("unused"))
        run.assert_not_called()

    def test_apply_refuses_pushed_branch_without_pr(self) -> None:
        no_pr = subprocess.CalledProcessError(1, ["gh"], stderr='no pull requests found for branch "agent/7"')
        with mock.patch.object(dispatch, "gh_json", side_effect=owner_state_json(side_effect=[no_pr, {"ahead_by": 2}])), \
                mock.patch.object(dispatch, "run") as run, \
                self.assertRaisesRegex(ValueError, "no PR"):
            manage.apply(7, {"title": "Already fixed"}, "RESOLVE", "Present on main.", None, Path("unused"))
        run.assert_not_called()

    def test_apply_refuses_empty_pr_on_another_base(self) -> None:
        pr = {"number": 17, "state": "OPEN", "changedFiles": 0, "baseRefName": "release"}
        with mock.patch.object(dispatch, "gh_json", side_effect=owner_state_json(return_value=pr)), \
                mock.patch.object(dispatch, "run") as run, \
                self.assertRaisesRegex(ValueError, "another base"):
            manage.apply(7, {"title": "Already fixed"}, "RESOLVE", "Present on main.", None, Path("unused"))
        run.assert_not_called()

    def test_apply_does_not_close_when_pr_lookup_fails_for_another_reason(self) -> None:
        error = subprocess.CalledProcessError(1, ["gh"], stderr="error connecting to api.github.com")
        with mock.patch.object(dispatch, "gh_json", side_effect=owner_state_json(side_effect=error)), \
                mock.patch.object(dispatch, "run") as run, \
                self.assertRaises(subprocess.CalledProcessError):
            manage.apply(7, {"title": "Already fixed"}, "RESOLVE", "Present on main.", None, Path("unused"))
        run.assert_not_called()

    def test_pr_close_journal_fields_failure_and_repeat(self) -> None:
        for decision in ("RESOLVE", "CLOSE"):
            for fails in (False, True):
                with self.subTest(decision=decision, fails=fails):
                    dispatch.EVENTS.unlink(missing_ok=True)
                    pr = {"number": 17, "state": "OPEN", "changedFiles": 0, "baseRefName": "main"}
                    pr["closedAt"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                    commands = []

                    def run(command, *, commands=commands, fails=fails, pr=pr, **kwargs):
                        commands.append(command)
                        if command[1:3] == ["pr", "close"] and fails:
                            raise subprocess.CalledProcessError(1, command, stderr="close failed")
                        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pr))

                    with mock.patch.object(dispatch, "gh_json", return_value=pr), \
                            mock.patch.object(dispatch, "run", side_effect=run), \
                            mock.patch.object(dispatch, "comment_receipt"), \
                            mock.patch.object(manage, "_record_wontfix"):
                        if fails:
                            with self.assertRaises(subprocess.CalledProcessError):
                                manage.apply(7, {}, decision, "Already handled.", None, Path("unused"))
                        else:
                            # Keep a stale OPEN response to exercise journal idempotency too.
                            for _ in range(2):
                                manage.apply(7, {}, decision, "Already handled.", None, Path("unused"))
                    closes = [row for row in manage.lifecycle.read_events(dispatch.EVENTS)
                              if row.get("event") == "pr-closed"]
                    self.assertEqual(len(closes), 0 if fails else 1)
                    if not fails:
                        self.assertEqual(closes[0], {
                            "at": closes[0]["at"], "event": "pr-closed", "pr": 17,
                            "ticket": 7, "by": "manager", "reason": "Already handled.",
                        })
                        self.assertRegex(closes[0]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                    self.assertEqual(sum(command[1:3] == ["pr", "close"] for command in commands),
                                     1 if fails else 2)

    def test_resolve_absent_or_closed_pr_has_no_close_row(self) -> None:
        missing = subprocess.CalledProcessError(1, ["gh"], stderr="no pull requests found")
        for lookup in ([{"number": 17, "state": "CLOSED"}],
                       [missing, {"ahead_by": 0}]):
            with self.subTest(lookup=lookup), \
                    mock.patch.object(dispatch, "gh_json", side_effect=lookup), \
                    mock.patch.object(dispatch, "run",
                                      return_value=subprocess.CompletedProcess([], 0, stdout="")), \
                    mock.patch.object(dispatch, "comment_receipt"), \
                    mock.patch.object(manage, "_record_wontfix"):
                manage.apply(7, {}, "RESOLVE", "Already handled.", None, Path("unused"))
                self.assertFalse(any(row.get("event") == "pr-closed"
                                     for row in manage.lifecycle.read_events(dispatch.EVENTS)))

    def test_reconciliation_waits_for_manager_close_and_rotation(self) -> None:
        from factory import stats

        now = datetime.now(UTC)
        stamp = now.isoformat().replace("+00:00", "Z")
        dispatch.record("pr-opened", pr=17, ticket=7)
        closing = threading.Event()
        release = threading.Event()
        fetched = threading.Event()
        reconciled = threading.Event()
        pr = {"number": 17, "state": "OPEN", "changedFiles": 0, "baseRefName": "main"}
        pr["closedAt"] = stamp

        def run(command, **kwargs):
            if command[1:3] == ["pr", "close"]:
                closing.set()
                if not release.wait(5):
                    raise TimeoutError("manager close was not released")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pr))

        def fetch(*args, **kwargs):
            fetched.set()
            return subprocess.CompletedProcess([], 0, stdout=json.dumps([
                {"number": 17, "closedAt": stamp, "mergedAt": None},
            ]))

        def reconcile():
            try:
                return stats.reconcile_pr_closes(
                    dispatch.EVENTS, now - timedelta(days=1), now + timedelta(days=1),
                )
            finally:
                reconciled.set()

        with mock.patch.object(dispatch, "gh_json", return_value=pr), \
                mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "comment_receipt"), \
                mock.patch.object(manage, "_record_wontfix"), \
                mock.patch.object(stats.subprocess, "run", side_effect=fetch), \
                mock.patch.object(manage.lifecycle, "MAX_BYTES", 1), \
                ThreadPoolExecutor(max_workers=2) as pool:
            manager = pool.submit(manage.apply, 7, {}, "CLOSE", "Already handled.", None, Path("unused"))
            try:
                self.assertTrue(closing.wait(5))
                reconciliation = pool.submit(reconcile)
                self.assertTrue(fetched.wait(5))
                self.assertFalse(reconciled.wait(0.1), "reconciliation bypassed the close lock")
            finally:
                release.set()
            manager.result(timeout=5)
            self.assertEqual(reconciliation.result(timeout=5), "available")
        self.assertTrue(dispatch.EVENTS.with_name(dispatch.EVENTS.name + ".1.gz").exists())
        closes = [row for row in manage.lifecycle.read_events(dispatch.EVENTS)
                  if row.get("event") == "pr-closed"]
        self.assertEqual([(row["pr"], row["by"], row["reason"]) for row in closes],
                         [(17, "manager", "Already handled.")])

    def test_reopened_pr_is_closed_despite_historical_close(self) -> None:
        for by in ("external", "manager"):
            with self.subTest(by=by):
                dispatch.EVENTS.unlink(missing_ok=True)
                dispatch.record("pr-closed", pr=17, ticket=7, by=by, reason="Earlier closure.")
                pr = {"number": 17, "state": "OPEN", "changedFiles": 0, "baseRefName": "main"}
                # Same provider closure observed again, not a distinct closedAt.
                pr["closedAt"] = manage.lifecycle.read_events(dispatch.EVENTS)[-1]["at"]
                with mock.patch.object(dispatch, "gh_json", return_value=pr), \
                        mock.patch.object(dispatch, "run",
                                          return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(pr))) as run, \
                        mock.patch.object(dispatch, "comment_receipt"), \
                        mock.patch.object(manage, "_record_wontfix"):
                    manage.apply(7, {}, "CLOSE", "Close the reopened PR.", None, Path("unused"))
                self.assertIn(mock.call(["gh", "pr", "close", "17", "--repo", dispatch.REPO]),
                              run.call_args_list)
                closes = [row for row in manage.lifecycle.read_events(dispatch.EVENTS)
                          if row.get("event") == "pr-closed"]
                self.assertEqual([(row["by"], row["reason"]) for row in closes],
                                 [(by, "Earlier closure.")])

    def test_pr_close_deduplicates_only_the_same_event_pr_and_timestamp(self) -> None:
        stamp = "2026-12-04T12:00:00Z"
        cases = (
            ("same-close", "pr-closed", 513, stamp, False),
            ("other-pr", "pr-closed", 514, stamp, True),
            ("lower-pr", "pr-closed", 512, stamp, True),
            ("non-close", "pr-opened", 513, stamp, True),
            ("future-close", "pr-closed", 513, "2026-12-05T12:00:00Z", True),
        )
        for decision in ("RESOLVE", "CLOSE"):
            for name, event, prior_pr, prior_at, records_close in cases:
                with self.subTest(decision=decision, case=name), \
                        mock.patch.object(dispatch, "EVENTS",
                                          Path(self.root.name) / f"{decision}-{name}.jsonl"), \
                        mock.patch.object(manage.lifecycle, "MAX_BYTES", 1):
                    dispatch.record(event, at=prior_at, pr=prior_pr, ticket=7,
                                    by="external", reason="Prior event.")
                    self.assertTrue(dispatch.EVENTS.with_name(dispatch.EVENTS.name + ".1.gz").exists())
                    # Provider and journal decode their PR numbers independently.
                    pr = json.loads('{"number":513,"state":"OPEN","changedFiles":0,'
                                    '"baseRefName":"main","closedAt":"2026-12-04T12:00:00Z"}')
                    with mock.patch.object(dispatch, "gh_json", return_value=pr), \
                            mock.patch.object(dispatch, "run",
                                              return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(pr))) as run, \
                            mock.patch.object(dispatch, "comment_receipt"), \
                            mock.patch.object(manage, "_record_wontfix"):
                        manage.apply(7, {}, decision, "Current closure.", None, Path("unused"))
                    self.assertIn(mock.call(["gh", "pr", "close", "513", "--repo", dispatch.REPO]),
                                  run.call_args_list)
                    closes = [row for row in manage.lifecycle.read_events(dispatch.EVENTS)
                              if row.get("event") == "pr-closed"]
                    expected = ([{
                        "event": "pr-closed", "at": prior_at, "pr": prior_pr,
                        "ticket": 7, "by": "external", "reason": "Prior event.",
                    }] if event == "pr-closed" else [])
                    if records_close:
                        expected.append({
                            "event": "pr-closed", "at": stamp, "pr": 513,
                            "ticket": 7, "by": "manager", "reason": "Current closure.",
                        })
                    self.assertEqual(closes, expected)


if __name__ == "__main__":
    unittest.main()
