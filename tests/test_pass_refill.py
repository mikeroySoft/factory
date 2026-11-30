"""#927: refill admission happens before slow siblings finish, without exceeding capacity."""
from __future__ import annotations

import fcntl
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from tests.test_schedule import REPO, ticket

WAIT = 2


class PassRefillTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        cfg = config.Config(root=Path(temp.name), repo=REPO, max_active=4)
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=REPO, FACTORY=cfg.factory,
            EVENTS=cfg.factory / "events.jsonl", MAX_ACTIVE=4, WATCH_POLL=0.01,
        ))
        self.enterContext(patch.object(dispatch, "fairness_session", return_value={}))
        self.enterContext(patch.object(dispatch, "log"))
        self.started = {n: threading.Event() for n in range(1, 10)}
        self.release = {n: threading.Event() for n in range(1, 10)}
        self.finished = {n: threading.Event() for n in range(1, 10)}
        self.observed = []
        self.errors = []
        self.guard = threading.Lock()

    def rows(self, *numbers):
        return [ticket(n, f"2026-01-{n:02d}", body="unbound") for n in numbers]

    def hold(self, n):
        lock = self.enterContext(dispatch.ticket_lock(n).open("w"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock

    def work(self, issue, budget_min, dry_run):
        n = issue["number"]
        with dispatch.ticket_lock(n).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            dispatch.record("claimed", ticket=n, priority=None,
                            experiment=any(label["name"] == "experiment" for label in issue["labels"]))
            with self.guard:
                self.observed.append((n, set(dispatch.active_tickets())))
            issue["_factory_admitted"].set()
            self.started[n].set()
            if not self.release[n].wait(WAIT):
                raise AssertionError(f"ticket {n} was not released")
        self.finished[n].set()

    def start_pass(self, rows, *, limit=2, work=None):
        self.enterContext(patch.object(dispatch, "MAX_ACTIVE", limit))
        self.enterContext(patch.object(dispatch, "frontier", side_effect=rows if callable(rows) else lambda: rows))
        self.enterContext(patch.object(dispatch, "process_ticket", side_effect=work or self.work))

        def run():
            try:
                dispatch.ticket_pass(1, False)
            except BaseException as error:  # noqa: BLE001 - surface thread failures in assertions
                self.errors.append(error)

        self.runner = threading.Thread(target=run, daemon=True)
        self.addCleanup(self.stop_pass)
        self.runner.start()

    def stop_pass(self):
        for release in self.release.values():
            release.set()
        self.runner.join(WAIT)

    def admitted(self, n):
        self.assertTrue(self.started[n].wait(WAIT / 2), f"ticket {n} was not admitted while siblings ran")

    def finish(self, limit):
        self.stop_pass()
        self.assertFalse(self.runner.is_alive(), "pass did not finish after its pipelines")
        self.assertEqual(self.errors, [])
        self.assertTrue(all(len(active) <= limit for _, active in self.observed), self.observed)

    def test_short_ticket_refills_before_slow_sibling_finishes(self):
        self.start_pass(self.rows(1, 2, 3, 4))
        self.admitted(1)
        self.admitted(2)
        self.assertFalse(self.started[3].wait(0.03), "admitted beyond max_active")
        self.release[1].set()
        self.admitted(3)
        self.assertFalse(self.finished[2].is_set())
        self.assertFalse(self.started[4].wait(0.03), "refill exceeded max_active")
        self.release[3].set()
        self.admitted(4)
        self.assertFalse(self.finished[2].is_set())
        self.assertEqual([n for n, _ in self.observed], [1, 2, 3, 4])
        self.assertEqual(self.observed[-1][1], {2, 4})
        self.finish(2)

    def test_more_than_two_slots_refill_without_double_counting_local_locks(self):
        self.start_pass(self.rows(1, 2, 3, 4, 5, 6), limit=4)
        for n in (1, 2, 3, 4):
            self.admitted(n)
        self.assertFalse(self.started[5].wait(0.03))
        self.release[2].set()
        self.admitted(5)
        self.assertEqual(self.observed[-1][1], {1, 3, 4, 5})
        self.assertFalse(self.started[6].wait(0.03))
        self.release[3].set()
        self.admitted(6)
        self.assertFalse(self.finished[1].is_set())
        self.assertEqual(self.observed[-1][1], {1, 4, 5, 6})
        self.finish(4)

    def test_external_lock_keeps_its_slot_during_refill(self):
        self.hold(9)
        self.start_pass(self.rows(1, 2, 3, 4), limit=3)
        self.admitted(1)
        self.admitted(2)
        self.assertFalse(self.started[3].wait(0.03))
        self.release[1].set()
        self.admitted(3)
        self.assertEqual(self.observed[-1][1], {2, 3, 9})
        self.assertFalse(self.started[4].wait(0.03))
        self.assertFalse(self.finished[2].is_set())
        self.finish(3)

    def test_external_lock_released_while_sibling_runs_opens_a_slot(self):
        holder = self.hold(9)
        self.start_pass(self.rows(1, 2), limit=2)
        self.admitted(1)
        self.assertFalse(self.started[2].wait(0.03))
        holder.close()
        self.admitted(2)
        self.assertFalse(self.finished[1].is_set())
        self.assertEqual(self.observed[-1][1], {1, 2})
        self.finish(2)

    def test_capacity_exhausted_by_external_locks_does_not_admit(self):
        self.hold(8)
        self.hold(9)
        with patch.object(dispatch, "MAX_ACTIVE", 2), \
                patch.object(dispatch, "frontier") as frontier, \
                patch.object(dispatch, "process_ticket") as work:
            dispatch.ticket_pass(1, False)
        frontier.assert_not_called()
        work.assert_not_called()
        self.assertEqual(set(dispatch.active_tickets()), {8, 9})

    def test_newly_eligible_frontier_is_picked_while_sibling_runs(self):
        eligible = threading.Event()
        held = {**self.rows(2)[0], "held": "blocked by #99"}
        refreshed = threading.Event()

        def frontier():
            if eligible.is_set():
                refreshed.set()
                return self.rows(1, 2)
            return [*self.rows(1), held]

        self.start_pass(frontier)
        self.admitted(1)
        self.assertFalse(self.started[2].wait(0.03))
        eligible.set()
        self.admitted(2)
        self.assertTrue(refreshed.is_set())
        self.assertFalse(self.finished[1].is_set())
        self.assertEqual(self.observed[-1][1], {1, 2})
        self.finish(2)

    def test_running_pipeline_reserves_slot_after_its_lock_is_released(self):
        unlocked = threading.Event()

        def work(issue, budget_min, dry_run):
            n = issue["number"]
            if n != 1:
                return self.work(issue, budget_min, dry_run)
            with dispatch.ticket_lock(n).open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                issue["_factory_admitted"].set()
                self.started[n].set()
            unlocked.set()
            if not self.release[n].wait(WAIT):
                raise AssertionError("unlocked pipeline was not released")

        self.start_pass(self.rows(1, 2, 3), work=work)
        self.admitted(1)
        self.admitted(2)
        self.assertTrue(unlocked.wait(WAIT))
        self.assertFalse(self.started[3].wait(0.03), "unfinished pipeline lost its reservation")
        self.release[1].set()
        self.admitted(3)
        self.assertFalse(self.finished[2].is_set())
        self.finish(2)

    def test_external_lock_acquired_during_initial_admission_reduces_capacity(self):
        holder = self.enterContext(dispatch.ticket_lock(9).open("w"))

        def work(issue, budget_min, dry_run):
            if issue["number"] == 1:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.work(issue, budget_min, dry_run)

        self.start_pass(self.rows(1, 2, 3, 4), limit=3, work=work)
        self.admitted(1)
        self.admitted(2)
        self.assertFalse(self.started[3].wait(0.03), "initial capacity ignored a new external lock")
        self.release[1].set()
        self.admitted(3)
        self.assertEqual(self.observed[-1][1], {2, 3, 9})
        self.assertFalse(self.started[4].wait(0.03))
        self.finish(3)

    def test_refill_preserves_and_then_releases_the_experiment_slot(self):
        rows = self.rows(1, 2, 3, 4)
        for row in (rows[0], rows[2]):
            row["labels"].append({"name": "experiment"})
        self.start_pass(rows)
        self.admitted(1)
        self.admitted(2)
        self.release[2].set()
        self.admitted(4)
        self.assertFalse(self.started[3].wait(0.03), "two experiments admitted at once")
        self.assertFalse(self.finished[1].is_set())
        self.release[1].set()
        self.admitted(3)
        self.assertFalse(self.finished[4].is_set())
        self.assertEqual(self.observed[-1][1], {3, 4})
        self.finish(2)

    def test_failed_pipeline_refills_but_raises_only_after_siblings_finish(self):
        error = RuntimeError("short pipeline failed")

        def work(issue, budget_min, dry_run):
            self.work(issue, budget_min, dry_run)
            if issue["number"] == 1:
                raise error

        self.start_pass(self.rows(1, 2, 3), work=work)
        self.admitted(1)
        self.admitted(2)
        self.release[1].set()
        self.admitted(3)
        self.assertTrue(self.runner.is_alive())
        self.assertEqual(self.errors, [])
        self.assertFalse(self.finished[2].is_set())
        self.stop_pass()
        self.assertFalse(self.runner.is_alive())
        self.assertEqual(self.errors, [error])

    def test_skipped_pick_is_not_retried_during_refill(self):
        calls = []

        def work(issue, budget_min, dry_run):
            calls.append(issue["number"])
            if issue["number"] != 1:
                return self.work(issue, budget_min, dry_run)

        self.start_pass(self.rows(1, 2, 3), work=work)
        self.admitted(2)
        self.admitted(3)
        self.assertEqual(calls, [1, 2, 3])
        self.finish(2)


if __name__ == "__main__":
    unittest.main()
