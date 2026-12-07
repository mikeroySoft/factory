"""#1160: initial admissions recover and single-host dependency scans progress."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory import dispatch, lifecycle, schedule
from factory.dispatch import open_blockers
from tests import test_refill_revision as fixtures


class RefillRecoveryTest(unittest.TestCase):
    setUp = fixtures.RefillRevisionTest.setUp
    rows = fixtures.RefillRevisionTest.rows
    work = fixtures.RefillRevisionTest.work
    complete = fixtures.RefillRevisionTest.complete

    def test_initial_admission_failure_retries_before_running_siblings_join(self):
        self.real_wait = dispatch.wait
        original_plan = schedule.plan
        plans = 0
        polls = 0

        def plan(*args, **kwargs):
            nonlocal plans
            plans += 1
            if plans == 3:
                raise subprocess.CalledProcessError(1, ["gh", "issue", "list"], stderr="offline")
            return original_plan(*args, **kwargs)

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                for n in (1, 2):
                    self.assertTrue(self.started[n].wait(1))
                failures = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "refill_failed"]
                self.assertEqual([r["remaining"] for r in failures], [2])
                self.assertIn("offline", failures[0]["detail"])
                self.assertTrue(any("refill admission failed:" in c.args[0]
                                    for c in dispatch.log.call_args_list))
                self.clock += dispatch.WATCH_POLL
                return set(), pending
            for n in (3, 4):
                self.assertTrue(self.started[n].wait(1), "initial failure ended admission")
            return self.complete(pending, 1, 2, 3, 4)

        with patch.object(dispatch, "frontier", return_value=self.rows(1, 2, 3, 4)), \
                patch.object(schedule, "plan", side_effect=plan), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertIsNone(dispatch._REFILL_DEADLINE.get())

    def test_single_host_slow_dependencies_finish_one_refresh(self):
        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch.cfg, "host_name", None))
        reads, timeouts = [], []
        polls = 0

        def command(cmd, *_args):
            if cmd[:3] == ["gh", "issue", "list"]:
                reads.append(self.clock)
                rows = self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows))
            self.assertEqual(cmd[:2], ["gh", "api"])
            if len(reads) > 1:
                timeouts.append(_args[-1])
                if _args[-1] < 50:
                    raise subprocess.TimeoutExpired(cmd, _args[-1])
                self.clock += 45
            return subprocess.CompletedProcess(cmd, 0, stdout="[]")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return self.complete(pending, 1, 2)
            self.assertEqual(len(reads), 2, "aggregate-slow dependency scan restarted")
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(0.2), "dependency scan lost eligible picks")
            return self.complete(pending, 3, 4, 5, 6)

        with patch.object(dispatch, "_run", side_effect=command), \
                patch.object(dispatch, "open_blockers", side_effect=open_blockers), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(timeouts, [60.0, 60.0])
        self.assertEqual(self.clock - reads[-1], 90)
        self.assertFalse(any(r.get("reason") == "refill_failed"
                             for r in lifecycle.read_events(dispatch.EVENTS)))
