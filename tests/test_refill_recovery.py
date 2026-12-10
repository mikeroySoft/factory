"""#1160: initial admissions recover and single-host dependency scans progress."""
from __future__ import annotations

import fcntl
import json
import subprocess
import unittest
from unittest.mock import patch

from factory import dispatch, lifecycle, schedule
from factory.dispatch import open_blockers
from tests import test_refill_failures as failure_fixtures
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

    def exercise_retry(self, *, completed=(1, 2), resources=None, detail="offline",
                       retry=100.01, reset=None, external=()):
        self.real_wait = dispatch.wait
        reads = 0
        polls = 0
        holders = [self.enterContext(dispatch.ticket_lock(n).open("w")) for n in external]
        remaining = max(len(completed) - len(external), 0)

        def github(args, **_kwargs):
            nonlocal reads
            if args == ["api", "rate_limit"]:
                return {"resources": resources}
            reads += 1
            if reads == 2:
                for holder in holders:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise subprocess.CalledProcessError(1, ["gh", "issue", "list"], stderr=detail)
            return self.rows(1, 2, 3, 4) if reads == 1 else self.rows(5, 6)

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return self.complete(pending, *completed)
            events = lifecycle.read_events(dispatch.EVENTS)
            failures = [r for r in events if r.get("reason") in {"refill_failed", "github_rate_limit"}]
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["remaining"], remaining)
            self.assertEqual(failures[0]["retry_at"], retry)
            self.assertEqual(failures[0]["reset_at"], reset)
            if polls == 2:
                self.clock = retry - 0.001
                return set(), pending
            if polls == 3:
                backoffs = [r for r in events if r.get("reason") == "refill_backoff"]
                self.assertEqual([r["remaining"] for r in backoffs],
                                 [remaining] if remaining else [])
                self.assertEqual(reads, 2, "retried before its deadline")
                for holder in holders:
                    fcntl.flock(holder, fcntl.LOCK_UN)
                self.clock = retry
                return set(), pending
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(1))
            return self.complete(pending, *(set(range(1, 7)) - set(completed)))

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(reads, 3)

    def test_backoff_with_two_occupied_slots(self):
        self.exercise_retry()

    def test_backoff_with_one_occupied_slot(self):
        self.exercise_retry(completed=(1, 2, 3))

    def test_backoff_with_no_free_slot_writes_no_attempt(self):
        self.exercise_retry(external=(7, 8))

    def test_backoff_with_external_overcapacity_writes_no_attempt(self):
        self.exercise_retry(external=(7, 8, 9))

    def test_rest_limit_uses_latest_exhausted_resource_reset(self):
        self.exercise_retry(
            resources={"core": {"remaining": 0, "reset": 1030},
                       "graphql": {"remaining": 0, "reset": 1040}},
            detail="HTTP 429: rate limit", retry=140.0, reset=1040)

    def test_graphql_error_uses_reset_even_if_probe_shows_positive_budget(self):
        self.exercise_retry(
            resources={"core": {"remaining": 100, "reset": 1050},
                       "graphql": {"remaining": 100, "reset": 1030}},
            detail="GraphQL: rate limit", retry=130.0, reset=1030)

    def test_past_reset_keeps_poll_backoff(self):
        self.exercise_retry(
            resources={"core": {"remaining": 0, "reset": 999},
                       "graphql": {"remaining": 100, "reset": 1030}},
            detail="HTTP 429: rate limit", reset=999)

    def test_no_exhausted_resource_keeps_poll_backoff(self):
        self.exercise_retry(
            resources={"core": {"remaining": 1, "reset": 1030},
                       "graphql": {"remaining": 1, "reset": 1040}},
            detail="HTTP 429: rate limit")

    def test_negative_budget_also_waits_for_reset(self):
        self.exercise_retry(
            resources={"core": {"remaining": -1, "reset": 1030},
                       "graphql": {"remaining": 1, "reset": 1040}},
            detail="HTTP 429: rate limit", retry=130.0, reset=1030)

    def test_dependency_read_renews_before_and_after_success(self):
        token = dispatch._REFILL_DEADLINE.set(101.0)
        self.addCleanup(dispatch._REFILL_DEADLINE.reset, token)
        self.clock = 170.0
        timeouts = []

        def command(cmd, *_args):
            timeouts.append(_args[-1])
            self.clock += 45
            return subprocess.CompletedProcess(cmd, 0, stdout="[]")

        with patch.object(dispatch, "_run", side_effect=command):
            self.assertEqual(open_blockers(5, ""), [])
            dispatch.run(["gh", "api", "comments"])
        self.assertEqual(timeouts, [60.0, 60.0])

    def test_non_refill_dependency_read_does_not_create_deadline(self):
        with patch.object(dispatch, "_run", return_value=subprocess.CompletedProcess([], 0, stdout="[]")) as command:
            self.assertEqual(open_blockers(5, ""), [])
        self.assertIsNone(command.call_args.args[-1])
        self.assertIsNone(dispatch._REFILL_DEADLINE.get())

    def test_refresh_past_deadline_fails_before_admission(self):
        def slow():
            self.clock += 61
        failure_fixtures.RefillFailureTest.exercise_failure(self, slow, retry=161.01)

    def test_initial_pending_claim_is_bounded_and_reserves_one_slot(self):
        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "REFILL_TIMEOUT", 0.01))
        polls = 0

        def work(issue, *args):
            if issue["number"] != 1:
                return self.work(issue, *args)
            self.started[1].set()
            if not self.release[1].wait(2):
                raise AssertionError("pending initial claim never released")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "claim_pending"]
                self.assertEqual([r["remaining"] for r in receipts], [3])
                self.assertTrue(self.started[1].is_set())
                return set(), pending
            for n in (2, 3, 4):
                self.assertTrue(self.started[n].wait(1))
            return self.complete(pending, 1, 2, 3, 4)

        with patch.object(dispatch, "frontier", return_value=self.rows(1, 2, 3, 4)), \
                patch.object(dispatch, "process_ticket", side_effect=work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()

    def test_local_journal_scan_renews_the_subsequent_claim_wait(self):
        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "WATCH_POLL", 5))
        real_read = lifecycle.read_events
        timeouts = []
        polls = 0

        class Pool(dispatch.ThreadPoolExecutor):
            def submit(pool, fn, *args, **kwargs):
                admitted = args[-1]["_factory_admitted"]
                original_wait = admitted.wait

                def wait(timeout=None):
                    timeouts.append(timeout)
                    return original_wait(timeout)

                admitted.wait = wait
                return super().submit(fn, *args, **kwargs)

        def read_events(path):
            self.clock += 61
            return real_read(path)

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return self.complete(pending, 1, 2)
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(1))
            return self.complete(pending, 3, 4, 5, 6)

        frontiers = iter((self.rows(1, 2, 3, 4), self.rows(5, 6)))
        with patch.object(dispatch, "frontier", side_effect=lambda: next(frontiers)), \
                patch.object(lifecycle, "read_events", side_effect=read_events), \
                patch.object(dispatch, "ThreadPoolExecutor", Pool), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(timeouts, [60.0] * 6)

    def test_dry_run_refresh_does_not_create_deadline_or_journal_rows(self):
        calls = 0

        def active():
            nonlocal calls
            calls += 1
            if calls > 1:
                self.clock = 401.0
            return []

        with patch.object(dispatch, "active_tickets", side_effect=active), \
                patch.object(dispatch, "frontier", return_value=self.rows(1)), \
                patch.object(dispatch, "process_ticket", return_value=None):
            dispatch.ticket_pass(1, True)
        self.assertIsNone(dispatch._REFILL_DEADLINE.get())
        self.assertEqual(lifecycle.read_events(dispatch.EVENTS), [])
