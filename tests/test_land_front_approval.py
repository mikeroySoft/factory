"""Durable approval identity is enforced by the front-of-line landing caller."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_land_front
from tests.test_refresh_conflict import build_fork, git


class ApprovalIdentityLandingTest(unittest.TestCase):
    def setUp(self):
        self.front = test_land_front.LandFrontTest("runTest")
        self.front.setUp()
        self.addCleanup(self.front.doCleanups)

    def completed_refresh_without_current_approval(self) -> tuple[str, bytes]:
        self.front.land()
        head = self.front.head(1)
        rows = lifecycle.read_events(dispatch.EVENTS)
        exact = [
            row for row in rows
            if row.get("event") == "approved"
            and row.get("ticket") == 1
            and row.get("pr") == 101
            and row.get("head") == head
            and row.get("gate_head") == head
            and row.get("review_head") == head
        ]
        self.assertEqual(len(exact), 1)
        rows = [row for row in rows if row is not exact[0]]
        dispatch.EVENTS.write_text("".join(json.dumps(row) + "\n" for row in rows))

        # Keep the refresh durably complete while leaving only stale approval evidence.
        stale = self.front.original[1]
        dispatch.record(
            "approved", ticket=1, pr=101, head=stale,
            gate_head=stale, review_head=stale,
        )
        events = lifecycle.read_events(dispatch.EVENTS)
        self.assertTrue(dispatch._head_evidence_matches(events, 1, head, changed_paths=[]))
        self.assertTrue(any(
            row.get("event") == "refreshed"
            and row.get("ticket") == 1
            and row.get("gate_head") == head
            and row.get("actual_head") == head
            for row in events
        ))
        self.assertTrue(any(
            row.get("event") == "review"
            and row.get("ticket") == 1
            and row.get("head") == head
            and row.get("actual_head") == head
            and row.get("accepted") is True
            and row.get("verdict") == "APPROVE"
            for row in events
        ))
        return head, dispatch.EVENTS.read_bytes()

    def approval_missing(self) -> list[dict]:
        return [
            row for row in self.front.rows("escalate")
            if row.get("ticket") == 1 and row.get("code") == "approval_missing"
        ]

    def test_each_approval_identity_field_must_match_exactly(self):
        head, baseline = self.completed_refresh_without_current_approval()
        lower_sha, upper_sha = "0" * 40, "f" * 40
        self.assertLess(lower_sha, head)
        self.assertGreater(upper_sha, head)
        cases = [
            ("event below", "event", "aaa-other"),
            ("event attempt", "event", "attempt"),
            ("event zz-other", "event", "zz-other"),
            ("ticket below", "ticket", 0),
            ("ticket above", "ticket", 2),
            ("PR below", "pr", 100),
            ("PR above", "pr", 102),
            ("head below", "head", lower_sha),
            ("head above", "head", upper_sha),
            ("gate head below", "gate_head", lower_sha),
            ("gate head above", "gate_head", upper_sha),
            ("review head below", "review_head", lower_sha),
            ("review head above", "review_head", upper_sha),
        ]

        for name, field, wrong in cases:
            with self.subTest(name):
                dispatch.EVENTS.write_bytes(baseline)
                self.front.labels[1].add(config.LABEL_APPROVED)
                self.front.calls.clear()
                approval = {
                    "ticket": 1,
                    "pr": 101,
                    "head": head,
                    "gate_head": head,
                    "review_head": head,
                }
                event = "approved"
                if field == "event":
                    event = wrong
                else:
                    approval[field] = wrong
                if event == "attempt":
                    approval.update(gate="PASS", actual_head=head)
                dispatch.record(event, **approval)

                events = lifecycle.read_events(dispatch.EVENTS)
                self.assertTrue(dispatch._head_evidence_matches(
                    events, 1, head, changed_paths=[],
                ))
                self.front.land()

                self.assertEqual(len(self.approval_missing()), 1)
                self.assertNotIn(config.LABEL_APPROVED, self.front.labels[1])
                self.assertEqual(self.front.closed, set())
                self.assertFalse(any(cmd[1:3] == ["pr", "merge"] for cmd in self.front.calls))
                self.front.assert_untouched(2, 3)

    def test_missing_approval_after_completed_refresh_stops_before_later_mutations(self):
        self.completed_refresh_without_current_approval()
        self.front.calls.clear()

        self.front.land()

        self.assertEqual(len(self.approval_missing()), 1)
        self.assertEqual(self.front.closed, set())
        self.assertNotIn(config.LABEL_APPROVED, self.front.labels[1])
        self.front.assert_untouched(2, 3)
        self.assertEqual(
            [cmd[3] for cmd in self.front.calls if cmd[1:3] == ["pr", "edit"]],
            ["101"],
        )
        self.assertEqual([row["pr"] for row in self.front.rows("refresh-start")], [101])


class LargeApprovalIdentityLandingTest(unittest.TestCase):
    def test_equal_noninterned_large_ticket_and_pr_reach_the_merge_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root, origin = build_fork(Path(directory))
            branch_ticket = int("10000")
            recorded_ticket = int("10000")
            listed_pr = int("20000")
            recorded_pr = int("20000")
            self.assertIsNot(branch_ticket, recorded_ticket)
            self.assertIsNot(listed_pr, recorded_pr)

            branch = f"agent/{branch_ticket}"
            git(origin, "checkout", "-qB", branch, "main")
            (origin / "large-identity.txt").write_text("landed\n")
            git(origin, "add", ".")
            git(origin, "commit", "-qm", "large identity")
            head = git(origin, "rev-parse", "HEAD")
            git(origin, "checkout", "-q", "main")

            dispatch.configure(config.Config(root=root, repo="acme/widgets"))
            dispatch.record(
                "attempt", ticket=recorded_ticket, gate="PASS",
                head=head, actual_head=head,
            )
            dispatch.record(
                "review", ticket=recorded_ticket, verdict="APPROVE", accepted=True,
                head=head, actual_head=head,
            )
            dispatch.record(
                "approved", ticket=recorded_ticket, pr=recorded_pr, head=head,
                gate_head=head, review_head=head,
            )
            events = lifecycle.read_events(dispatch.EVENTS)
            approval = next(row for row in events if row.get("event") == "approved")
            self.assertIsNot(approval["ticket"], branch_ticket)
            self.assertIsNot(approval["pr"], listed_pr)
            self.assertTrue(dispatch._head_evidence_matches(
                events, branch_ticket, head, changed_paths=[],
            ))

            labels = {config.LABEL_APPROVED}
            merged: list[int] = []

            def pr() -> dict:
                return {
                    "number": listed_pr,
                    "state": "OPEN",
                    "headRefName": branch,
                    "headRefOid": head,
                    "baseRefName": "main",
                    "isDraft": False,
                    "labels": [{"name": label} for label in labels],
                    "reviewDecision": "",
                    "title": "large identity",
                    "files": [],
                }

            def query(args):
                if args[:2] == ["pr", "list"]:
                    return [pr()]
                if args[:2] == ["pr", "view"]:
                    return pr()
                if args[0] == "api" and "/compare/" in args[1]:
                    return {"behind_by": 0}
                raise AssertionError(args)

            real_run = dispatch.run

            def run_command(cmd, **kwargs):
                if cmd[0] != "gh":
                    return real_run(cmd, **kwargs)
                if cmd[1:3] == ["pr", "merge"]:
                    self.assertEqual(cmd[3], str(listed_pr))
                    self.assertEqual(cmd[cmd.index("--match-head-commit") + 1], head)
                    git(origin, "merge", "--squash", branch)
                    git(origin, "commit", "-qm", "merge large identity")
                    merged.append(int(cmd[3]))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch.object(dispatch, "run", side_effect=run_command),
                mock.patch.object(dispatch, "gh_json", side_effect=query),
                mock.patch.object(
                    dispatch, "pr_checks",
                    return_value=[{"name": "ci", "bucket": "pass"}],
                ),
                mock.patch.object(dispatch, "initiative_kind", return_value=None),
                mock.patch.object(dispatch, "retain_handoff", return_value=True),
                mock.patch("factory.learn.promote_pass"),
            ):
                dispatch.land_pass(False)

            self.assertEqual(merged, [listed_pr])
            self.assertEqual(git(origin, "show", "main:large-identity.txt"), "landed")
            self.assertFalse(any(
                row.get("event") == "escalate" and row.get("code") == "approval_missing"
                for row in lifecycle.read_events(dispatch.EVENTS)
            ))


if __name__ == "__main__":
    unittest.main()
