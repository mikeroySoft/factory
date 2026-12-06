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

    def test_admission_records_count_available_slots_with_external_locks(self):
        self.hold(9)
        self.start_pass(self.rows(1, 2, 3, 4, 5), limit=4)
        for n in (1, 2, 3):
            self.admitted(n)
        self.release[2].set()
        self.admitted(4)
        self.assertFalse(self.started[5].wait(0.03))
        rows = [row for row in lifecycle.read_events(dispatch.EVENTS)
                if row.get("event") == "scheduling" and "capacity" in row]
        self.assertGreaterEqual(len(rows), 4)
        for row in rows:
            self.assertGreater(row["capacity"], 0)
            self.assertEqual(row["capacity"], 4 - len(set(row["active"])))
        self.finish(4)

    def test_external_experiment_blocks_refill_until_its_lock_is_released(self):
        holder = self.hold(9)
        dispatch.record("claimed", ticket=9, priority=None, experiment=True)
        rows = self.rows(1, 2, 3)
        rows[1]["labels"].append({"name": "experiment"})
        self.start_pass(rows, limit=3)
        self.admitted(1)
        self.admitted(3)
        self.release[3].set()
        self.assertTrue(self.finished[3].wait(WAIT))
        self.assertFalse(self.started[2].wait(0.03), "external experiment slot was ignored")
        holder.close()
        self.admitted(2)
        self.assertFalse(self.finished[1].is_set())
        self.finish(3)

    def test_overfull_capacity_waits_without_querying_the_frontier(self):
        holders = [self.enterContext(dispatch.ticket_lock(n).open("w")) for n in (8, 9)]
        queried, polled = threading.Event(), threading.Event()
        scans = 0
        active_tickets = dispatch.active_tickets

        def active():
            nonlocal scans
            rows = active_tickets()
            if len(rows) > 2:
                scans += 1
                if scans >= 2:
                    polled.set()
            return rows

        calls = 0

        def frontier():
            nonlocal calls
            calls += 1
            if calls > 1:
                queried.set()
            return self.rows(1, 2, 3)

        self.enterContext(patch.object(dispatch, "active_tickets", side_effect=active))
        self.start_pass(frontier)
        self.admitted(1)
        self.admitted(2)
        for holder in holders:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertTrue(polled.wait(WAIT), "full pipelines were not rechecked")
        self.assertFalse(queried.is_set(), "overfull capacity queried the ready frontier")
        for holder in holders:
            holder.close()
        self.release[1].set()
        self.admitted(3)
        self.assertFalse(self.finished[2].is_set())
        self.finish(2)

    def test_multiple_freed_slots_refill_before_the_next_poll(self):
        holder = self.hold(9)
        self.enterContext(patch.object(dispatch, "WATCH_POLL", WAIT * 2))
        self.start_pass(self.rows(1, 2, 3, 4, 5, 6), limit=4)
        for n in (1, 2, 3):
            self.admitted(n)
        holder.close()
        self.release[2].set()
        self.admitted(4)
        self.admitted(5)
        self.assertFalse(self.finished[1].is_set())
        self.assertFalse(self.finished[3].is_set())
        self.assertEqual(self.observed[-1][1], {1, 3, 4, 5})
        self.assertFalse(self.started[6].wait(0.03))
        self.finish(4)

    def test_dry_run_prints_a_decision_for_each_frontier_ticket(self):
        rows = self.rows(1, 2)
        rows[1]["held"] = "blocked by #99"
        with patch.object(dispatch, "frontier", return_value=rows), \
                patch.object(dispatch, "process_ticket"):
            dispatch.ticket_pass(1, True)
        lines = [call.args[0] for call in dispatch.log.call_args_list]
        for n in (1, 2):
            self.assertTrue(any(line.startswith(f"#{n}: ") for line in lines),
                            f"dry run omitted ticket {n}'s admission explanation")

    def test_idle_polls_cache_frontier_until_coarse_refresh_deadline(self):
        clock = [0.0]
        reads = []
        polls = 0
        real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "WATCH_POLL", 5.0))
        self.enterContext(patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]))

        def frontier():
            reads.append(clock[0])
            rows = self.rows(1, 2, 3)
            if clock[0] < 300:
                for row in rows[1:]:
                    row["held"] = "blocked by #99"
            return rows

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            if polls <= 3:
                self.assertEqual(reads, [0.0], "idle polls repeated GitHub frontier reads")
                clock[0] = (5.0, 299.0, 300.0)[polls - 1]
                self.assertFalse(self.started[2].is_set())
                return set(), pending
            self.assertEqual(reads, [0.0, 300.0], "one refresh must serve all free slots")
            self.admitted(2)
            self.admitted(3)
            self.assertFalse(self.finished[1].is_set())
            if polls == 4:
                clock[0] = 301.0
                return set(), pending
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(frontier, limit=4)
        self.runner.join(WAIT)
        self.assertEqual(polls, 5)
        self.finish(4)

    def test_completion_refreshes_once_for_multiple_admissions_before_deadline(self):
        reads = []
        polls = 0
        real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch.time, "monotonic", return_value=0.0))

        def frontier():
            reads.append(None)
            return self.rows(1, 2, 3, 4, 5) if self.finished[1].is_set() else self.rows(1, 2)

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.assertEqual(len(reads), 1)
                self.release[1].set()
                return real_wait(pending, timeout=WAIT, return_when=dispatch.FIRST_COMPLETED)
            self.assertEqual(len(reads), 2, "completion refreshed separately for each free slot")
            for n in (2, 3, 4, 5):
                self.admitted(n)
            self.assertFalse(self.finished[2].is_set())
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(frontier, limit=4)
        self.runner.join(WAIT)
        self.assertEqual(polls, 2)
        self.finish(4)

    def test_external_lock_release_refreshes_once_before_deadline(self):
        holder = self.hold(9)
        reads = []
        polls = 0
        real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch.time, "monotonic", return_value=0.0))

        def frontier():
            reads.append(None)
            return self.rows(1, 2, 3, 4) if holder.closed else self.rows(1)

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.assertEqual(len(reads), 1)
                holder.close()
                return set(), pending
            self.assertEqual(len(reads), 2, "released lock refreshed separately for each free slot")
            for n in (2, 3, 4):
                self.admitted(n)
            self.assertFalse(self.finished[1].is_set())
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(frontier, limit=4)
        self.runner.join(WAIT)
        self.assertEqual(polls, 2)
        self.finish(4)

    def test_empty_refill_does_not_repeat_experiment_or_binding_explanations(self):
        self.hold(9)
        dispatch.record("claimed", ticket=9, priority=None, experiment=True)
        rows = self.rows(1, 2, 3)
        rows[1]["labels"].append({"name": "experiment"})
        rows[2]["body"] = "Initiative: #50\n\nno baseline"
        polls = 0
        real_wait = dispatch.wait

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            self.admitted(1)
            events = [row for row in lifecycle.read_events(dispatch.EVENTS)
                      if row.get("event") == "scheduling" and "capacity" in row]
            self.assertEqual(len(events), 1, "empty refill repeated the scheduling journal")
            self.assertEqual([row["decision"] for row in events[0]["explained"]],
                             ["selected", "deferred", "held"])
            lines = [call.args[0] for call in dispatch.log.call_args_list
                     if call.args[0].startswith("#")]
            self.assertEqual(len(lines), 3, "empty refill repeated frontier explanations")
            self.assertFalse(self.started[2].is_set())
            self.assertFalse(self.started[3].is_set())
            if polls < 3:
                return set(), pending
            self.release[1].set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(rows, limit=3)
        self.runner.join(WAIT)
        self.finish(3)
        self.assertEqual(polls, 3)

    def test_initial_no_selection_still_explains_experiment_and_invalid_binding(self):
        self.hold(9)
        dispatch.record("claimed", ticket=9, priority=None, experiment=True)
        rows = self.rows(1, 2)
        rows[0]["labels"].append({"name": "experiment"})
        rows[1]["body"] = "Initiative: #50\n\nno baseline"
        with patch.object(dispatch, "frontier", return_value=rows), \
                patch.object(dispatch, "process_ticket") as work:
            dispatch.ticket_pass(1, False)
        work.assert_not_called()
        events = [row for row in lifecycle.read_events(dispatch.EVENTS)
                  if row.get("event") == "scheduling" and "capacity" in row]
        self.assertEqual(len(events), 1)
        self.assertEqual([row["decision"] for row in events[0]["explained"]], ["deferred", "held"])
        lines = [call.args[0] for call in dispatch.log.call_args_list if call.args[0].startswith("#")]
        self.assertEqual(len(lines), 2)

    def test_external_locks_overfill_capacity_before_first_pick_without_journaling(self):
        def frontier():
            for n in (7, 8, 9):
                self.hold(n)
            return self.rows(1, 2)

        with patch.object(dispatch, "MAX_ACTIVE", 2), \
                patch.object(dispatch, "frontier", side_effect=frontier), \
                patch.object(dispatch, "process_ticket") as work:
            dispatch.ticket_pass(1, False)
        work.assert_not_called()
        self.assertEqual(set(dispatch.active_tickets()), {7, 8, 9})
        self.assertFalse(any(row.get("event") == "scheduling" and "capacity" in row
                             for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_refreshed_deadline_admits_new_frontier_at_boundary_not_before(self):
        clock = [0.0]
        reads = []
        polls = 0
        real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "WATCH_POLL", 5.0))
        self.enterContext(patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]))

        def frontier():
            reads.append(clock[0])
            rows = self.rows(1, 2)
            if clock[0] < 600:
                rows[1]["held"] = "blocked by #99"
            return rows

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            expected = {1: [0.0], 2: [0.0], 3: [0.0, 300.0],
                        4: [0.0, 300.0], 5: [0.0, 300.0, 600.0]}
            self.assertEqual(reads, expected[polls], "frontier refresh missed its deadline")
            if polls < 5:
                self.assertFalse(self.started[2].is_set())
                clock[0] = (299.999, 300.0, 599.999, 600.0)[polls - 1]
                return set(), pending
            self.admitted(2)
            self.assertFalse(self.finished[1].is_set())
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(frontier)
        self.runner.join(WAIT)
        self.finish(2)
        self.assertEqual(polls, 5)

    def test_external_locks_fill_capacity_before_first_pick_without_journaling(self):
        def frontier():
            for n in (8, 9):
                self.hold(n)
            return self.rows(1, 2)

        with patch.object(dispatch, "MAX_ACTIVE", 2), \
                patch.object(dispatch, "frontier", side_effect=frontier), \
                patch.object(dispatch, "process_ticket") as work:
            dispatch.ticket_pass(1, False)
        work.assert_not_called()
        self.assertEqual(set(dispatch.active_tickets()), {8, 9})
        self.assertFalse(any(row.get("event") == "scheduling" and "capacity" in row
                             for row in lifecycle.read_events(dispatch.EVENTS)),
                         "exactly full capacity journaled an admission plan")

    def test_full_capacity_defers_deadline_refresh_until_a_pipeline_finishes(self):
        clock = self.enterContext(patch.object(dispatch.time, "monotonic", return_value=0.0))
        reads = []
        polls = 0
        real_wait = dispatch.wait

        def frontier():
            reads.append(clock.return_value)
            return self.rows(1, 2, 3)

        def poll(pending, **kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.admitted(1)
                self.admitted(2)
                clock.return_value = 300.0
                return set(), pending
            if polls == 2:
                self.assertEqual(reads, [0.0], "full capacity refreshed the ready frontier")
                self.assertFalse(self.started[3].is_set())
                self.release[1].set()
                return real_wait(pending, timeout=WAIT, return_when=dispatch.FIRST_COMPLETED)
            self.assertEqual(reads, [0.0, 300.0])
            self.admitted(3)
            self.assertFalse(self.finished[2].is_set())
            for release in self.release.values():
                release.set()
            return real_wait(pending, timeout=WAIT)

        self.enterContext(patch.object(dispatch, "wait", side_effect=poll))
        self.start_pass(frontier)
        self.runner.join(WAIT)
        self.finish(2)
        self.assertEqual(polls, 3)


if __name__ == "__main__":
    unittest.main()
