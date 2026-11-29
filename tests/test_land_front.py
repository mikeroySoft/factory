"""#972: later approved PRs keep their heads and labels while the front waits."""
from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests.test_refresh_conflict import build_fork, git


class LandFrontTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root, self.origin = build_fork(Path(temp.name))
        self.base = git(self.origin, "rev-parse", "main")
        self.labels = {n: {config.LABEL_APPROVED} for n in (1, 2, 3)}
        self.closed = set()
        self.pending = set()
        self.calls = []
        self.review_verdict = "APPROVE"
        for n in self.labels:
            git(self.origin, "checkout", "-qB", f"agent/{n}", self.base)
            (self.origin / f"feature-{n}.txt").write_text(f"feature {n}\n")
            git(self.origin, "add", ".")
            git(self.origin, "commit", "-qm", f"feature {n}")
        git(self.origin, "checkout", "-q", "main")
        dispatch.configure(config.Config(root=self.root, repo="acme/widgets"))
        for n in self.labels:
            self.proof(n)
        self.move_main()
        self.original = {n: self.head(n) for n in self.labels}
        self.real_run = dispatch.run
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.run_command))
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.query))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", side_effect=self.checks))
        self.enterContext(mock.patch.object(dispatch, "initiative_kind", return_value=None))
        self.enterContext(mock.patch("factory.learn.promote_pass"))
        self.gate = self.enterContext(mock.patch.object(
            dispatch, "run_gate", return_value=(True, "gate PASS")))
        self.reviewer = self.enterContext(mock.patch.object(
            dispatch, "review", side_effect=self.review))
        self.enterContext(mock.patch.object(dispatch, "retain_handoff", return_value=True))

    def head(self, n):
        return git(self.origin, "rev-parse", f"agent/{n}")

    def move_main(self):
        path = self.origin / "main.txt"
        path.write_text(path.read_text() + "moved\n" if path.exists() else "moved\n")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "move main")
        return git(self.origin, "rev-parse", "main")

    def proof(self, n):
        head = self.head(n)
        dispatch.record("attempt", ticket=n, gate="PASS", head=head, actual_head=head)
        dispatch.record("review", ticket=n, verdict="APPROVE", accepted=True,
                        head=head, actual_head=head)
        dispatch.record("approved", ticket=n, pr=n + 100, head=head,
                        gate_head=head, review_head=head)

    def pr(self, n):
        return {"number": n + 100, "state": "OPEN", "headRefName": f"agent/{n}",
                "headRefOid": self.head(n), "baseRefName": "main", "isDraft": False,
                "labels": [{"name": label} for label in self.labels[n]],
                "reviewDecision": "", "title": f"feature {n}"}

    def query(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr(n) for n in (3, 1, 2) if n not in self.closed]
        if args[:2] == ["pr", "view"]:
            n = int(args[2].removeprefix("agent/")) if args[2].startswith("agent/") else int(args[2]) - 100
            return self.pr(n)
        if args[:2] == ["issue", "view"]:
            return {"state": "OPEN", "labels": [], "body": "feature", "comments": []}
        if args[0] == "api" and "/compare/" in args[1]:
            head = args[1].rsplit("...", 1)[1]
            return {"behind_by": int(git(self.origin, "rev-list", "--count", f"{head}..main"))}
        raise AssertionError(args)

    def checks(self, pr, head):
        return [{"name": "ci", "bucket": "pending" if pr - 100 in self.pending else "pass"}]

    def run_command(self, cmd, **kwargs):
        if cmd[0] != "gh":
            return self.real_run(cmd, **kwargs)
        self.calls.append(cmd)
        if cmd[1:3] == ["pr", "edit"]:
            labels = self.labels[int(cmd[3]) - 100]
            if "--remove-label" in cmd:
                labels.discard(cmd[cmd.index("--remove-label") + 1])
            if "--add-label" in cmd:
                labels.add(cmd[cmd.index("--add-label") + 1])
        if cmd[1:3] == ["pr", "merge"]:
            n = int(cmd[3]) - 100
            self.assertEqual(cmd[cmd.index("--match-head-commit") + 1], self.head(n))
            git(self.origin, "merge", "--squash", f"agent/{n}")
            git(self.origin, "commit", "-qm", f"merge {n}")
            self.closed.add(n)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def review(self, wt, n, report, head):
        dispatch.record("review", ticket=n, verdict=self.review_verdict,
                        accepted=True, head=head, actual_head=head)
        return self.review_verdict, "review result"

    def land(self, dry_run=False):
        output = io.StringIO()
        with redirect_stdout(output):
            dispatch.land_pass(dry_run)
        return output.getvalue()

    def rows(self, event):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == event]

    def assert_untouched(self, *tickets):
        for n in tickets:
            self.assertEqual(self.head(n), self.original[n])
            self.assertEqual(self.labels[n], {config.LABEL_APPROVED})
            self.assertFalse(any(cmd[1:3] == ["pr", "edit"] and cmd[3] == str(n + 100)
                                 for cmd in self.calls))

    def test_pending_front_does_not_refresh_or_unapprove_later_prs(self):
        self.pending.add(1)
        self.land()
        self.assert_untouched(1, 2, 3)
        self.gate.assert_not_called()
        self.assertEqual(self.closed, set())

    def test_pending_front_blocks_refresh_of_other_approved_prs(self):
        self.pending.add(1)
        with mock.patch.object(dispatch, "refresh_pr_branch", return_value=False) as refresh:
            self.land()
        refresh.assert_not_called()
        self.assertEqual(self.head(2), self.original[2])
        self.assertEqual(self.labels[2], {config.LABEL_APPROVED})

    def test_only_front_refreshes_then_next_after_merge(self):
        self.land()
        self.assertNotEqual(self.head(1), self.original[1])
        self.assert_untouched(2, 3)
        self.pending.add(1)
        self.land()
        self.assert_untouched(2, 3)
        self.pending.clear()
        self.land()
        self.assertEqual(self.closed, {1})
        self.land()
        self.assertNotEqual(self.head(2), self.original[2])
        self.assert_untouched(3)
        self.assertEqual(self.gate.call_count, 2)
        self.assertEqual(self.reviewer.call_count, 2)
        starts = self.rows("refresh-start")
        self.assertEqual([row["pr"] for row in starts], [101, 102])
        self.assertNotEqual(starts[0]["main_head"], starts[1]["main_head"])

    def test_report_names_front_deferred_and_counts_by_main_tip(self):
        tip = git(self.origin, "rev-parse", "main")
        self.land()
        report = self.rows("land-pass")[-1]
        self.assertEqual(report["front_pr"], 101)
        self.assertEqual(report["deferred_prs"], [102, 103])
        self.assertEqual(report["refresh_counts"], [{"pr": 101, "main_head": tip, "count": 1}])

    def test_same_tip_is_not_refreshed_twice(self):
        self.land()
        def still_behind(args):
            if args[0] == "api" and "/compare/" in args[1]:
                return {"behind_by": 1}
            return self.query(args)
        with mock.patch.object(dispatch, "gh_json", side_effect=still_behind):
            self.land()
        self.assertEqual(self.gate.call_count, 1)
        self.assertEqual(len(self.rows("refresh-start")), 1)
        self.assert_untouched(2, 3)

    def test_unapproved_refresh_keeps_the_front_until_a_verdict(self):
        self.gate.side_effect = RuntimeError("interrupted refresh")
        with self.assertRaisesRegex(RuntimeError, "interrupted refresh"):
            self.land()
        self.gate.side_effect = None
        calls = self.gate.call_count
        self.move_main()
        self.land()
        self.assertEqual(self.gate.call_count, calls)
        self.assertEqual(len(self.rows("refresh-start")), 1)
        self.assert_untouched(2, 3)

    def test_new_head_without_gate_and_review_is_not_refreshed_or_merged(self):
        self.land()
        git(self.origin, "checkout", "-q", "agent/1")
        (self.origin / "feature-1.txt").write_text("changed without proofs\n")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "unreviewed change")
        git(self.origin, "checkout", "-q", "main")
        self.move_main()
        with mock.patch.object(dispatch, "refresh_pr_branch") as refresh:
            self.land()
            refresh.assert_not_called()
        self.assertEqual(self.closed, set())
        self.assert_untouched(2, 3)

    def test_changed_diff_reruns_gate_and_review_without_inheriting_approval(self):
        git(self.origin, "checkout", "-q", "main")
        (self.origin / "feature-1.txt").write_text("feature 1\n")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "main already contains part of feature")
        git(self.origin, "checkout", "-q", "agent/1")
        (self.origin / "remaining.txt").write_text("remaining feature\n")
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "remaining change")
        git(self.origin, "checkout", "-q", "main")
        self.proof(1)
        self.review_verdict = "REJECT"
        self.land()
        self.gate.assert_called_once()
        self.reviewer.assert_called_once()
        reviewed = self.reviewer.call_args.args[3]
        self.assertNotEqual(reviewed, self.original[1])
        self.assertNotIn(config.LABEL_APPROVED, self.labels[1])
        self.assertEqual(self.closed, set())
        self.assert_untouched(2, 3)

    def test_dry_run_reports_order_without_writes(self):
        before = dispatch.EVENTS.read_bytes()
        output = self.land(True)
        self.assertIn("front PR #101", output)
        self.assertIn("102", output)
        self.assertIn("103", output)
        self.assertEqual(dispatch.EVENTS.read_bytes(), before)
        self.assert_untouched(1, 2, 3)

    def test_deferred_red_ci_does_not_withdraw_approval_or_rerun_checks(self):
        with mock.patch.object(dispatch, "pr_checks", side_effect=lambda pr, head: [
            {"name": "ci", "bucket": "pending" if pr == 101 else "fail"}
        ]):
            self.land()
        self.assert_untouched(1, 2, 3)
        self.assertFalse(any(cmd[1:3] == ["run", "rerun"] for cmd in self.calls))
        self.gate.assert_not_called()
