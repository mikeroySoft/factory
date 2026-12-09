"""Promotion failures retain product bookkeeping unless storage is exhausted."""
from __future__ import annotations

import errno
import subprocess
import unittest
from unittest import mock

import test_storage_recovery as storage_tests

from factory import dispatch, learn, runner


class PromotionErrorBookkeepingTest(unittest.TestCase):
    patch = storage_tests.StorageRecoveryTest.patch
    github = storage_tests.StorageRecoveryTest.github
    command_result = storage_tests.StorageRecoveryTest.command_result
    work = storage_tests.StorageRecoveryTest.work
    setUp = storage_tests.StorageRecoveryTest.setUp
    events = storage_tests.StorageRecoveryTest.events

    def exercise_failure(self, trigger, error, storage):
        branch = "agent/lessons-errors"
        pr = {**self.pr, "headRefName": branch}
        head = pr["headRefOid"]
        events = [{"event": "review-result", "pr": pr["number"],
                   "head": head, "verdict": "APPROVE"}]
        if trigger != "gate":
            events.append({"event": "gate", "branch": branch, "head": head, "gate": "PASS"})

        def github(args):
            if args[0] == "api" and "/compare/" in args[1]:
                return {"behind_by": int(trigger == "behind"), "files": []}
            return self.github(args)

        def command(args, **kwargs):
            if args[:3] == ["gh", "pr", "merge"]:
                raise subprocess.CalledProcessError(1, args, stderr="head not up to date")
            return self.command_result(args, **kwargs)

        target = "_gate_pr_head" if trigger == "gate" else "refresh"
        with mock.patch.object(learn, target, side_effect=error) as operation, \
                mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "run", side_effect=command):
            if storage:
                self.assertIsNone(learn.promote(self.cfg, pr, events, False))
            else:
                with self.assertRaises(OSError) as caught:
                    learn.promote(self.cfg, pr, events, False)
                self.assertIs(caught.exception, error)
        operation.assert_called_once()
        blocked = self.events("promotion-blocked")
        if storage:
            self.assertEqual(blocked, [])
            self.assertEqual(self.events("runner-infra")[-1]["reason"], "runner_storage_low")
        else:
            reason = "gate failed" if trigger == "gate" else "refresh failed"
            self.assertEqual([row["reason"] for row in blocked], [reason])
            self.assertEqual([row["reason"] for row in events if row["event"] == "promotion-blocked"],
                             [reason])
            self.assertEqual(self.events("runner-infra"), [])
        self.assertEqual(self.events("approved"), [])
        self.assertEqual(self.events("merged"), [])

    def test_gate_ordinary_errors_preserve_blocker(self):
        self.exercise_failure("gate", OSError(errno.EIO, "gate read failed"), False)

    def test_behind_refresh_ordinary_errors_preserve_blocker(self):
        self.exercise_failure("behind", OSError(errno.ENOTEMPTY, "refresh cleanup failed"), False)

    def test_strict_base_refresh_ordinary_errors_preserve_blocker(self):
        self.exercise_failure("strict_base", OSError(errno.EIO, "refresh read failed"), False)

    def test_gate_storage_exhaustion_does_not_block(self):
        self.exercise_failure("gate", OSError(errno.ENOSPC, "gate disk full"), True)

    def test_behind_refresh_storage_exhaustion_does_not_block(self):
        self.exercise_failure("behind", runner.RunnerStorageLow("refresh disk full"), True)

    def test_strict_base_refresh_storage_exhaustion_does_not_block(self):
        self.exercise_failure("strict_base", OSError(errno.ENOSPC, "refresh disk full"), True)
