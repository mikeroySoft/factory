"""Parked tickets follow main without earning approval or consuming review rounds."""
from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, manage
from tests.test_gate import gate
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class WaitingGitHub(FakeGitHub):
    def pr(self) -> dict:
        return {**super().pr(), "isCrossRepository": False}


class WaitingRefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        scratch = Path(subprocess.run(
            ["mktemp", "-d"], capture_output=True, text=True, check=True,
        ).stdout.strip())
        self.addCleanup(shutil.rmtree, scratch)
        self.root, self.origin = build_fork(scratch)
        git(self.origin, "checkout", "-qb", "agent/9")
        (self.origin / "feature.txt").write_text("agent change\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "agent change")
        self.old_head = git(self.origin, "rev-parse", "HEAD")
        git(self.origin, "checkout", "-q", "main")
        for number in range(4):
            (self.origin / "main.txt").write_text(f"main change {number}\n")
            git(self.origin, "add", "-A")
            git(self.origin, "commit", "-qm", f"main change {number}")
        self.main_head = git(self.origin, "rev-parse", "main")
        dispatch.configure(config.Config(root=self.root, repo="acme/widgets", main="main", review_rounds=3))
        self.github = WaitingGitHub(self.origin, dispatch.run)
        self.waiting_labels = {config.LABEL_HUMAN, "chore"}
        self.github.issue_labels = self.waiting_labels.copy()
        self.initial_assignees = self.github.assignees.copy()
        self.enterContext(mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=self.github.run))
        self.gate = self.enterContext(mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")))
        self.review = self.enterContext(mock.patch.object(dispatch, "review", return_value=("APPROVE", "approved")))
        self.pr_review = self.enterContext(mock.patch.object(
            dispatch, "pr_gate_and_review", return_value=("APPROVE", "approved", False),
        ))
        self.approve = self.enterContext(mock.patch.object(dispatch, "approve_pr", return_value=True))
        self.escalate = self.enterContext(mock.patch.object(dispatch, "escalate"))
        self.manager = self.enterContext(mock.patch.object(manage, "escalation_pass"))

    def events(self, name: str) -> list[dict]:
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == name]

    def assert_no_review_or_merge(self) -> None:
        for operation in (self.review, self.pr_review, self.approve, self.escalate, self.manager):
            operation.assert_not_called()
        self.assertFalse(self.github.merged)
        self.assertEqual(self.github.pr()["state"], "OPEN")
        self.assertEqual(self.github.issue()["state"], "OPEN")
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.main_head)
        self.assertFalse(any(cmd[1:3] in (["pr", "merge"], ["pr", "close"], ["issue", "close"])
                             for cmd in self.github.calls))
        for event in ("review", "approved", "review-rework", "risk-requeue", "escalate", "manage", "merged"):
            self.assertEqual(self.events(event), [])

    def assert_untouched(self) -> None:
        self.assertEqual(self.github.head(), self.old_head)
        self.assertEqual(self.github.pr_labels, {config.LABEL_APPROVED})
        self.assertEqual(self.github.assignees, self.initial_assignees)
        self.assertFalse(any(
            cmd[1] in {"pr", "issue"} and cmd[2] not in {"list", "view", "checks"}
            for cmd in self.github.calls
        ))
        self.assertEqual(self.events("refreshed"), [])
        self.gate.assert_not_called()
        self.assert_no_review_or_merge()

    def assert_refreshed(self) -> None:
        self.gate.assert_called_once()
        new_head = self.github.head()
        self.assertNotEqual(new_head, self.old_head)
        self.assertEqual(git(self.origin, "merge-base", "main", new_head), self.main_head)
        self.assertEqual(git(self.origin, "show", "agent/9:feature.txt"), "agent change")
        self.assertEqual(git(self.origin, "rev-list", "--count", "main..agent/9"), "1")
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assertEqual(self.github.assignees, self.initial_assignees)
        self.assertEqual(self.github.pr_labels, set())
        self.assertFalse(any(cmd[1:3] == ["issue", "edit"] for cmd in self.github.calls))
        [refreshed] = self.events("refreshed")
        self.assertEqual((refreshed["head"], refreshed["gate"]), (new_head, "PASS"))
        for event in ("conflict-requeue", "gate-requeue"):
            self.assertEqual(self.events(event), [])
        self.assert_no_review_or_merge()

    def test_waiting_pr_four_commits_behind_uses_shared_refresh_without_review(self) -> None:
        self.assertEqual(git(self.origin, "rev-list", "--count", "agent/9..main"), "4")
        with mock.patch.object(dispatch, "refresh_pr_branch", wraps=dispatch.refresh_pr_branch) as refresh:
            dispatch.merge_pass_locked(False)

        refresh.assert_called_once_with(9, 102, False, waiting=True)
        self.assert_refreshed()

    def test_unapproved_waiting_pr_is_refreshed_without_earning_approval(self) -> None:
        self.github.pr_labels.clear()

        dispatch.merge_pass_locked(False)

        self.assert_refreshed()

    def test_waiting_refresh_passes_real_gate_and_pushes_only_the_refreshed_branch(self) -> None:
        command = [
            sys.executable, "-c",
            ("from pathlib import Path; "
             "assert Path('main.txt').read_text() == 'main change 3\\n'; "
             "assert Path('feature.txt').read_text() == 'agent change\\n'"),
        ]
        (self.root / ".factory.toml").write_text(
            '[repo]\nslug = "acme/widgets"\n'
            '[[gate.check]]\nname = "refreshed-content"\n'
            f"run = {json.dumps(command)}\n"
        )

        def real_gate(wt: Path, _n: int, **_flags) -> tuple[bool, str]:
            self.assertFalse((wt / ".factory.toml").exists())
            code, output, report = gate(wt)
            self.assertEqual(code, 0, output + report)
            self.assertIn("gate PASS", output)
            self.assertIn("- refreshed-content: PASS", report)
            return code == 0, report

        self.gate.side_effect = real_gate
        dispatch.merge_pass_locked(False)

        self.assert_refreshed()

    def test_fork_with_agent_branch_name_is_not_refreshed(self) -> None:
        fork = {**self.github.pr(), "isCrossRepository": True}
        with mock.patch.object(self.github, "pr", return_value=fork):
            dispatch.merge_pass_locked(False)
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def assert_fresh_refused(self, change: dict) -> None:
        listed = self.github.pr()
        original_query = self.github.gh_json

        def query(args):
            if args[:2] == ["pr", "list"]:
                return [listed]
            if args[:2] == ["pr", "view"]:
                return {**listed, **change}
            return original_query(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=query):
            dispatch.merge_pass_locked(False)
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def test_fresh_fork_with_agent_branch_name_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({"isCrossRepository": True})

    def test_fresh_closed_pr_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({"state": "CLOSED"})

    def test_fresh_head_drift_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({"headRefOid": self.main_head})

    def test_fresh_held_pr_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({
            "labels": [{"name": config.LABEL_APPROVED}, {"name": "factory-held"}],
        })

    def test_fresh_draft_pr_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({"isDraft": True})

    def test_fresh_wrong_base_pr_is_not_refreshed(self) -> None:
        self.assert_fresh_refused({"baseRefName": "release"})

    def test_issue_label_changes_before_lock_leave_waiting_pr_untouched(self) -> None:
        original_query = self.github.gh_json
        for labels in (
            {"chore"},
            self.waiting_labels | {"factory-held"},
            self.waiting_labels | {"initiative"},
        ):
            with self.subTest(labels=labels):
                self.github.issue_labels = self.waiting_labels.copy()
                reads = 0

                def query(args, labels=labels):
                    nonlocal reads
                    if args[:2] == ["issue", "view"]:
                        reads += 1
                        if reads == 2:
                            self.github.issue_labels = labels.copy()
                    return original_query(args)

                with mock.patch.object(dispatch, "gh_json", side_effect=query):
                    dispatch.merge_pass_locked(False)

                self.assertEqual(reads, 2)
                self.assertEqual(self.github.issue_labels, labels)
                self.assert_untouched()

    def test_issue_closed_before_lock_leaves_waiting_pr_untouched(self) -> None:
        original_issue = self.github.issue
        reads = 0
        state = "OPEN"

        def issue():
            nonlocal reads, state
            reads += 1
            if reads == 2:
                state = "CLOSED"
            return {**original_issue(), "state": state}

        with mock.patch.object(self.github, "issue", side_effect=issue):
            dispatch.merge_pass_locked(False)
            self.assertEqual(self.github.issue()["state"], "CLOSED")
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def test_invalid_fresh_pr_does_not_block_later_waiting_sibling(self) -> None:
        git(self.origin, "branch", "agent/8", self.old_head)
        invalid = {**self.github.pr(), "number": 101, "headRefName": "agent/8"}
        original_query = self.github.gh_json

        def query(args):
            if args[:2] == ["pr", "list"]:
                return [invalid, self.github.pr()]
            if args[:3] == ["pr", "view", "101"]:
                return {**invalid, "isDraft": True}
            if args[:3] == ["issue", "view", "8"]:
                return {**self.github.issue(), "number": 8}
            return original_query(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=query):
            dispatch.merge_pass_locked(False)

        self.assertEqual(git(self.origin, "rev-parse", "agent/8"), self.old_head)
        self.assertFalse(any(
            cmd[1:4] == ["pr", "edit", "101"] for cmd in self.github.calls
        ))
        self.assert_refreshed()

    def make_up_to_date(self) -> None:
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "rebase", "main")
        self.old_head = self.github.head()
        git(self.origin, "checkout", "-q", "main")

    def test_up_to_date_waiting_pr_without_current_approval_is_untouched(self) -> None:
        self.make_up_to_date()

        dispatch.merge_pass_locked(False)

        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def test_up_to_date_manager_fix_approval_still_merges(self) -> None:
        self.make_up_to_date()
        for row in (
            {"event": "manage", "ticket": 9, "decision": "FIX", "round": 1},
            {"event": "attempt", "ticket": 9, "head": self.old_head,
             "actual_head": self.old_head, "gate": "PASS"},
            {"event": "review", "ticket": 9, "head": self.old_head,
             "actual_head": self.old_head, "verdict": "APPROVE", "accepted": True},
            {"event": "approved", "ticket": 9, "pr": 102, "head": self.old_head,
             "gate_head": self.old_head, "review_head": self.old_head},
        ):
            lifecycle.append(dispatch.EVENTS, row)

        dispatch.merge_pass_locked(False)

        self.assertTrue(self.github.merged)
        [merged] = self.events("merged")
        self.assertEqual((merged["pr"], merged["head"]), (102, self.old_head))
        self.assertEqual(git(self.origin, "show", "main:feature.txt"), "agent change")
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assertEqual(self.github.assignees, self.initial_assignees)
        self.gate.assert_not_called()
        for operation in (self.review, self.pr_review, self.approve, self.escalate, self.manager):
            operation.assert_not_called()
        self.assertEqual(len(self.events("manage")), 1)
        self.assertEqual(self.events("refreshed"), [])

    def test_behind_main_manager_fix_approval_is_reviewed_again_then_merges(self) -> None:
        dispatch.record("manage", ticket=9, decision="FIX", round=1)
        dispatch.record("approved", ticket=9, pr=102, head=self.old_head,
                        gate_head=self.old_head, review_head=self.old_head)

        def reviewed(_wt, n, _report, head):
            dispatch.record("review", ticket=n, head=head, actual_head=head,
                            verdict="APPROVE", accepted=True)
            return "APPROVE", "fresh independent approval"

        def approved(n, head):
            self.github.pr_labels.add(config.LABEL_APPROVED)
            dispatch.record("approved", ticket=n, pr=102, head=head,
                            gate_head=head, review_head=head)
            return True

        self.review.side_effect = reviewed
        self.approve.side_effect = approved
        dispatch.merge_pass_locked(False)

        refreshed = self.github.head()
        self.assertNotEqual(refreshed, self.old_head)
        self.assertEqual([row["head"] for row in self.events("approved")],
                         [self.old_head, refreshed])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertFalse(self.github.merged)
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.github.merged)
        self.assertEqual(self.events("merged")[0]["head"], refreshed)
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assertEqual(self.github.assignees, self.initial_assignees)
        self.assertEqual(len(self.events("manage")), 1)
        self.escalate.assert_not_called()

    def test_land_host_refreshes_waiting_pr_pinned_to_worker_host(self) -> None:
        dispatch.cfg.host_name = "tank"
        dispatch.cfg.land_host = "tank"
        self.waiting_labels.add("host:ultron")
        self.github.issue_labels = self.waiting_labels.copy()
        with mock.patch.object(dispatch, "host_claims", return_value=[]):
            dispatch.merge_pass_locked(False)
        self.assert_refreshed()

    def test_elected_foreign_claim_blocks_waiting_refresh_even_after_expiry(self) -> None:
        dispatch.cfg.host_name = "tank"
        dispatch.cfg.land_host = "tank"
        now = dispatch.datetime.now(dispatch.UTC)
        for age in (0, dispatch.cfg.claim_ttl_seconds * 2):
            with self.subTest(age=age):
                heartbeat = now - timedelta(seconds=age)
                claim = {"id": 123, "host": "ultron", "created": heartbeat,
                         "heartbeat": heartbeat}
                with mock.patch.object(dispatch, "host_claims", return_value=[claim]):
                    dispatch.merge_pass_locked(False)
                self.assertEqual(self.github.issue_labels, self.waiting_labels)
                self.assert_untouched()

    def test_active_ticket_is_untouched(self) -> None:
        with dispatch.ticket_lock(9).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            dispatch.merge_pass_locked(False)
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def test_held_ticket_is_untouched(self) -> None:
        self.github.issue_labels.add("factory-held")

        dispatch.merge_pass_locked(False)

        self.assertEqual(self.github.issue_labels, self.waiting_labels | {"factory-held"})
        self.assert_untouched()

    def test_draft_pr_is_untouched(self) -> None:
        pr = {**self.github.pr(), "isDraft": True}
        with mock.patch.object(self.github, "pr", return_value=pr):
            dispatch.merge_pass_locked(False)
        self.assertEqual(self.github.issue_labels, self.waiting_labels)
        self.assert_untouched()

    def assert_requeued(self, name: str) -> dict:
        self.assertEqual(self.github.head(), self.old_head)
        self.assertEqual(self.github.pr_labels, set())
        self.assertEqual(self.github.issue_labels, {config.LABEL_AGENT, "chore"})
        self.assertEqual(self.github.assignees, [])
        self.assert_no_review_or_merge()
        [requeue] = self.events(name)
        self.assertEqual((requeue["pr"], requeue["head"], requeue["round"]), (102, self.old_head, 1))
        return requeue

    def test_waiting_refresh_conflict_requeues_to_worker(self) -> None:
        (self.origin / "feature.txt").write_text("conflicting main change\n")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "conflict with agent")
        self.main_head = git(self.origin, "rev-parse", "main")

        dispatch.merge_pass_locked(False)

        requeue = self.assert_requeued("conflict-requeue")
        self.assertEqual(requeue["files"], ["feature.txt"])
        self.gate.assert_not_called()
        self.assertEqual(git(dispatch.FACTORY / "wt-9", "rev-parse", "HEAD"), self.old_head)

    def test_waiting_refresh_repeated_gate_failure_requeues_to_worker(self) -> None:
        reports = ["tests/test_flaky.py:7 failed", "tests/test_flaky.py:7 failed again"]
        self.gate.side_effect = [(False, report) for report in reports]

        dispatch.merge_pass_locked(False)

        requeue = self.assert_requeued("gate-requeue")
        self.assertEqual(self.gate.call_count, 2)
        self.assertEqual(requeue["reports"], reports)
        self.assertNotEqual(requeue["refreshed_head"], self.old_head)
        self.assertEqual(git(self.root, "rev-parse", requeue["evidence_ref"]), requeue["refreshed_head"])
        self.assertEqual(git(dispatch.FACTORY / "wt-9", "rev-parse", "HEAD"), self.old_head)
