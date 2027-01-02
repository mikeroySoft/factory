"""Ticket merges respect holds and drafts at every PR eligibility read."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle

HEAD = "a" * 40


class TicketMergeHoldsTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = config.Config(root=root, repo="acme/widgets", signoff=False)
        self.events = cfg.factory / "events.jsonl"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ))
        os.environ.pop(lifecycle.CONTEXT_ENV, None)
        self.stack.enter_context(mock.patch.multiple(
            dispatch, cfg=cfg, ROOT=root, REPO=cfg.repo, UPSTREAM=None,
            FACTORY=cfg.factory, EVENTS=self.events, create=True,
        ))
        self.pr = {
            "number": 70, "headRefName": "agent/7", "headRefOid": HEAD,
            "baseRefName": "main", "state": "OPEN", "isDraft": False,
            "labels": [{"name": config.LABEL_APPROVED}],
            "reviewDecision": "APPROVED", "title": "feature",
            "files": [{"path": "feature.txt"}],
        }
        for row in (
            {"event": "attempt", "ticket": 7, "head": HEAD,
             "actual_head": HEAD, "gate": "PASS"},
            {"event": "review", "ticket": 7, "head": HEAD,
             "actual_head": HEAD, "accepted": True, "verdict": "APPROVE"},
            {"event": "approved", "ticket": 7, "pr": 70, "head": HEAD,
             "gate_head": HEAD, "review_head": HEAD},
        ):
            lifecycle.append(self.events, row)
        self.snapshots = [dict(self.pr) for _ in range(3)]
        self.views = 0
        self.stack.enter_context(mock.patch.object(dispatch, "gh_json", side_effect=self.github))
        self.stack.enter_context(mock.patch.object(
            dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}],
        ))
        self.command = self.stack.enter_context(mock.patch.object(
            dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ))
        self.cleanup = self.stack.enter_context(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.escalate = self.stack.enter_context(mock.patch.object(dispatch, "escalate"))
        self.stack.enter_context(mock.patch("factory.learn.promote_pass"))

    def github(self, args: list[str]) -> object:
        if args[:2] == ["pr", "list"]:
            return [self.snapshots[0]]
        if args[:2] == ["pr", "view"]:
            if args[-1] == "mergeCommit":
                return {"mergeCommit": {"oid": "b" * 40}}
            self.views += 1
            return self.snapshots[self.views]
        if args[:2] == ["issue", "view"]:
            return {"labels": []}
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": 0}
        raise AssertionError(args)

    def assert_refused(self, read: int, *, draft: bool = False) -> None:
        # Only this read is blocked: later snapshots are ready, so each guard
        # must independently respect a hold/draft even if it is later cleared.
        blocked = self.snapshots[read]
        if draft:
            blocked["isDraft"] = True
        else:
            blocked["labels"] = [*blocked["labels"], {"name": "factory-held"}]
        dispatch.merge_pass_locked(False)
        self.assertEqual(
            [call.args[0] for call in self.command.call_args_list if call.args[0][0] == "gh"],
            [],
        )
        self.assertFalse(any(row.get("event") == "merged" for row in lifecycle.read_events(self.events)))
        self.cleanup.assert_not_called()
        self.escalate.assert_not_called()

    def test_held_at_opening_is_not_merged(self) -> None:
        self.assert_refused(0)

    def test_draft_at_opening_is_not_merged(self) -> None:
        self.assert_refused(0, draft=True)

    def test_hold_added_during_eligibility_is_not_merged(self) -> None:
        self.assert_refused(1)

    def test_draft_added_during_eligibility_is_not_merged(self) -> None:
        self.assert_refused(1, draft=True)

    def test_hold_added_at_final_read_is_not_merged(self) -> None:
        self.assert_refused(2)

    def test_draft_added_at_final_read_is_not_merged(self) -> None:
        self.assert_refused(2, draft=True)

    def test_unheld_ready_pr_merges_approved_head(self) -> None:
        dispatch.merge_pass_locked(False)
        self.assertEqual(
            [call.args[0] for call in self.command.call_args_list if call.args[0][0] == "gh"],
            [["gh", "pr", "merge", "70", "--repo", "acme/widgets", "--squash",
              "--match-head-commit", HEAD, "--subject", "feature", "--body", "Closes #7"]],
        )
        merged = [row for row in lifecycle.read_events(self.events) if row.get("event") == "merged"]
        self.assertEqual([(row["pr"], row["head"]) for row in merged], [(70, HEAD)])
        self.cleanup.assert_called_once_with(7, HEAD)
        self.escalate.assert_not_called()

    def test_unrelated_labels_do_not_block_ready_ticket(self) -> None:
        for snapshot in self.snapshots:
            snapshot["labels"] = [
                *snapshot["labels"], {"name": "bug"}, {"name": "factory-ready"},
            ]
        dispatch.merge_pass_locked(False)
        self.assertIn(
            ["gh", "pr", "merge", "70", "--repo", "acme/widgets", "--squash",
             "--match-head-commit", HEAD, "--subject", "feature", "--body", "Closes #7"],
            [call.args[0] for call in self.command.call_args_list],
        )
        self.cleanup.assert_called_once_with(7, HEAD)
