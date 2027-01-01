"""#1160: a failed refill is visible before siblings drain, and admission retries."""
from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle, schedule
from tests.test_schedule import REPO, ticket


class RefillFailureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        cfg = config.Config(root=Path(temp.name), repo=REPO, max_active=4,
                            host_name="tank", mutation_slots=1)
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=REPO, FACTORY=cfg.factory,
            EVENTS=cfg.factory / "events.jsonl", MAX_ACTIVE=4, WATCH_POLL=0.01,
        ))
        self.enterContext(patch.object(dispatch, "fairness_session", return_value={}))
        self.enterContext(patch.object(dispatch, "log"))
        self.enterContext(patch.object(dispatch, "host_claims", return_value=[]))
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        self.enterContext(patch.object(dispatch, "open_blockers", return_value=[]))
        self.started = {n: threading.Event() for n in range(1, 7)}
        self.release = {n: threading.Event() for n in range(1, 7)}
        self.clock = 100.0
        self.enterContext(patch.object(dispatch.time, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.object(dispatch.time, "time", return_value=1000.0))

    def rows(self, *numbers):
        return [ticket(n, f"2026-01-{n:02d}", body="unbound",
                       labels=("ready-for-agent", "host:tank")) for n in numbers]

    def work(self, issue, *_args):
        n = issue["number"]
        self.assertIsNone(dispatch._REFILL_DEADLINE.get(), "refill deadline leaked into worker")
        with dispatch.ticket_lock(n).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            issue["_factory_admitted"].set()
            self.started[n].set()
            if not self.release[n].wait(2):
                raise AssertionError(f"worker {n} never released")

    def exercise_failure(self, fail, *, reason="refill_failed", reset=None, retry=100.01,
                         probe_error=None):
        reads, polls = [], []
        real_wait = dispatch.wait

        def github(args, **_kwargs):
            if args == ["api", "rate_limit"]:
                if probe_error:
                    raise probe_error
                return {"resources": {"graphql": {"remaining": 0, "reset": 1030},
                                      "core": {"remaining": 1000, "reset": 2000}}}
            self.assertEqual(args[:2], ["issue", "list"])
            reads.append(self.clock)
            if len(reads) == 2:
                fail()
            return self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)

        def poll(pending, **_kwargs):
            polls.append(self.clock)
            if len(polls) == 1:
                for n in (1, 2, 3, 4):
                    self.assertTrue(self.started[n].wait(1))
                self.release[1].set()
                self.release[2].set()
                completed = set()
                while len(completed) < 2:
                    done, _ = real_wait(pending - completed, timeout=1,
                                        return_when=dispatch.FIRST_COMPLETED)
                    self.assertTrue(done)
                    completed.update(done)
                return completed, pending - completed
            failures = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("reason") == reason]
            self.assertEqual(len(failures), 1, "refill failure vanished behind worker join")
            self.assertEqual(failures[0]["remaining"], 2, "mutation_slots reduced admission capacity")
            self.assertEqual(failures[0]["reset_at"], reset)
            self.assertFalse(self.release[3].is_set())
            self.assertFalse(self.release[4].is_set())
            if len(polls) == 2:
                self.assertEqual(reads, [100.0, 100.0])
                self.assertTrue(any("refill admission failed:" in c.args[0]
                                    for c in dispatch.log.call_args_list))
                self.clock = retry - 0.001
                return set(), pending
            if len(polls) == 3:
                self.assertEqual(reads, [100.0, 100.0], "retried before the backoff/reset")
                self.clock = retry
                return set(), pending
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(1), "free slots did not refill after backoff")
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=1)

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(reads, [100.0, 100.0, retry])
        rows = lifecycle.read_events(dispatch.EVENTS)
        self.assertTrue(any(r.get("event") == "scheduling" and r.get("capacity") == 2
                            and r["explained"][0]["ticket"] == 5 for r in rows))
        self.assertFalse(any(r.get("event") == "escalate" for r in rows))

    def test_rate_limited_issue_list_retries_after_reset_with_two_workers_running(self):
        reads, polls = [], []
        real_wait = dispatch.wait
        error = subprocess.CalledProcessError(
            1, ["gh", "issue", "list"],
            stderr="GraphQL: API rate limit already exceeded for user ID 123",
        )

        def github(args, **_kwargs):
            if args == ["api", "rate_limit"]:
                return {"resources": {"graphql": {"remaining": 0, "reset": 1030},
                                      "core": {"remaining": 1000, "reset": 2000}}}
            self.assertEqual(args[:2], ["issue", "list"])
            reads.append(self.clock)
            if len(reads) == 2:
                raise error
            return self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)

        def poll(pending, **_kwargs):
            polls.append(self.clock)
            if len(polls) == 1:
                for n in (1, 2, 3, 4):
                    self.assertTrue(self.started[n].wait(1))
                self.release[1].set()
                self.release[2].set()
                completed = set()
                for future in pending:
                    if future.done():
                        completed.add(future)
                while len(completed) < 2:
                    done, _ = real_wait(pending - completed, timeout=1,
                                        return_when=dispatch.FIRST_COMPLETED)
                    self.assertTrue(done)
                    completed.update(done)
                return completed, pending - completed
            failures = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("reason") == "github_rate_limit"]
            self.assertEqual(len(failures), 1, "refill failure vanished behind worker join")
            self.assertEqual(failures[0]["remaining"], 2, "mutation_slots reduced admission capacity")
            self.assertEqual(failures[0]["reset_at"], 1030)
            self.assertFalse(self.release[3].is_set())
            self.assertFalse(self.release[4].is_set())
            if len(polls) == 2:
                self.assertEqual(reads, [100.0, 100.0])
                self.clock = 129.999
                return set(), pending
            if len(polls) == 3:
                self.assertEqual(reads, [100.0, 100.0], "retried before the API reset")
                self.clock = 130.0
                return set(), pending
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(1), "free slots did not refill after reset")
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=1)

        with patch.object(dispatch, "gh_json", side_effect=github), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(reads, [100.0, 100.0, 130.0])
        self.assertFalse(any(r.get("event") == "escalate"
                             for r in lifecycle.read_events(dispatch.EVENTS)))

    def test_rate_limited_refill_logs_immediately_and_records_selected_ticket(self):
        def fail():
            raise subprocess.CalledProcessError(
                1, ["gh", "issue", "list"],
                stderr="GraphQL: API rate limit already exceeded for user ID 123",
            )

        self.exercise_failure(fail, reason="github_rate_limit", reset=1030, retry=130.0)

    def test_issue_list_failure_retries_on_next_tick_after_backoff(self):
        def fail():
            raise subprocess.CalledProcessError(1, ["gh", "issue", "list"], stderr="network unavailable")

        self.exercise_failure(fail)

    def test_admission_ranking_exception_retries_with_fresh_frontier(self):
        original = schedule.plan
        calls = 0

        def rank(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 5:
                raise RuntimeError("ranking unavailable")
            return original(*args, **kwargs)

        with patch.object(schedule, "plan", side_effect=rank):
            self.exercise_failure(lambda: None)

    def test_hung_refill_command_times_out_and_slots_retry(self):
        self.enterContext(patch.object(dispatch, "REFILL_TIMEOUT", 0.03))
        durations = []

        def fail():
            started = time.perf_counter()
            try:
                dispatch.run([sys.executable, "-c", "import time; time.sleep(1)"])
            finally:
                durations.append(time.perf_counter() - started)

        self.exercise_failure(fail)
        self.assertLess(durations[0], 0.5)

    def test_slow_frontier_cannot_admit_after_the_shared_deadline(self):
        def delayed():
            self.clock = 160.0

        self.exercise_failure(delayed, retry=160.01)

    def test_unreadable_rate_limit_reset_still_retries_after_bounded_backoff(self):
        def fail():
            raise subprocess.CalledProcessError(
                1, ["gh", "issue", "list"], stderr="GraphQL: API rate limit already exceeded",
            )

        self.exercise_failure(fail, reason="github_rate_limit",
                              probe_error=OSError("rate-limit endpoint unavailable"))

    def test_hung_rate_limit_reset_lookup_does_not_abort_refill(self):
        def fail():
            raise subprocess.CalledProcessError(
                1, ["gh", "issue", "list"], stderr="GraphQL: API rate limit already exceeded",
            )

        self.exercise_failure(fail, reason="github_rate_limit",
                              probe_error=subprocess.TimeoutExpired(["gh", "api", "rate_limit"], 1))

    def test_refill_commands_share_a_deadline_and_preserve_shorter_timeouts(self):
        token = dispatch._REFILL_DEADLINE.set(101.0)
        self.addCleanup(dispatch._REFILL_DEADLINE.reset, token)
        with patch.object(dispatch, "_run", return_value=subprocess.CompletedProcess([], 0)) as run:
            dispatch.run(["gh", "issue", "list"], timeout=5)
            self.assertEqual(run.call_args.args[-1], 1.0)
            self.clock = 100.75
            dispatch.run(["gh", "api", "comments"], timeout=5)
            self.assertEqual(run.call_args.args[-1], 0.25)
            dispatch.run(["gh", "api", "comments"], timeout=0.1)
            self.assertEqual(run.call_args.args[-1], 0.1)
            self.clock = 101.0
            with self.assertRaises(TimeoutError):
                dispatch.run(["gh", "api", "comments"])
            self.assertEqual(run.call_count, 3, "expired admission launched another command")

    def exercise_empty(self, unselected):
        rows = self.rows(1, 2) if unselected else self.rows(1)
        if unselected:
            for row in rows:
                row["labels"].append({"name": "experiment"})
        polls = []
        real_wait = dispatch.wait

        def poll(pending, **_kwargs):
            polls.append(None)
            self.assertTrue(self.started[1].wait(1))
            if len(polls) < 3:
                return set(), pending
            reason = "no_selection" if unselected else "frontier_empty"
            attempts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("reason") == reason]
            self.assertGreaterEqual(len(attempts), 2)
            self.assertTrue(all(r["remaining"] == 3 for r in attempts))
            self.release[1].set()
            return real_wait(pending, timeout=1)

        with patch.object(dispatch, "frontier", return_value=rows), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                self.release[1].set()

    def test_empty_refills_are_journaled_with_free_capacity(self):
        self.exercise_empty(False)

    def test_unselected_refills_are_journaled_with_free_capacity(self):
        self.exercise_empty(True)


if __name__ == "__main__":
    unittest.main()
