"""#1160 review regressions: useful slow refreshes and pending experiments."""
from __future__ import annotations

import fcntl
import json
import subprocess
import unittest
from unittest.mock import patch

from factory import dispatch, lifecycle
from factory.dispatch import open_blockers
from tests import test_refill_failures as fixtures


class RefillRevisionTest(unittest.TestCase):
    setUp = fixtures.RefillFailureTest.setUp
    rows = fixtures.RefillFailureTest.rows
    work = fixtures.RefillFailureTest.work

    def complete(self, pending, *numbers):
        for n in numbers:
            self.release[n].set()
        completed = set()
        while len(completed) < len(numbers):
            done, _ = self.real_wait(pending - completed, timeout=1,
                                     return_when=dispatch.FIRST_COMPLETED)
            self.assertTrue(done, "released worker did not complete")
            completed.update(done)
        return completed, pending - completed

    def test_slow_successful_github_refresh_admits_without_restarting(self):
        self.real_wait = dispatch.wait
        reads, timeouts = [], []
        polls = 0

        def command(cmd, *_args):
            timeout = _args[-1]
            timeouts.append(timeout)
            if cmd[:3] == ["gh", "issue", "list"]:
                reads.append(self.clock)
                rows = self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows))
            self.assertEqual(cmd[:2], ["gh", "api"])
            # Three bounded successful reads per candidate take >60s in aggregate.
            if len(reads) > 1:
                self.clock += 21
            return subprocess.CompletedProcess(cmd, 0, stdout="[]")

        def claims(n):
            dispatch.gh_json(["api", f"claims/{n}"])
            dispatch.gh_json(["api", f"claims/{n}/extra"])
            return []

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                for n in (1, 2, 3, 4):
                    self.assertTrue(self.started[n].wait(1))
                return self.complete(pending, 1, 2)
            self.assertEqual(len(reads), 2, "slow refresh was restarted")
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(0.2), "successful slow refresh lost its picks")
            receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("capacity") == 2]
            self.assertEqual(receipts[-1]["explained"][0]["ticket"], 5)
            self.assertFalse(self.release[3].is_set())
            self.assertFalse(self.release[4].is_set())
            return self.complete(pending, 3, 4, 5, 6)

        with patch.object(dispatch, "_run", side_effect=command), \
                patch.object(dispatch, "host_claims", side_effect=claims), \
                patch.object(dispatch, "open_blockers", side_effect=lambda n, _body: dispatch.gh_json(["api", f"blocks/{n}"])), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(self.clock - reads[1], 126)
        self.assertEqual(timeouts[13:], [60.0] * 7)
        self.assertFalse(any(r.get("reason") == "refill_failed"
                             for r in lifecycle.read_events(dispatch.EVENTS)))

    def test_pending_experiment_reserves_slot_across_sibling_completion(self):
        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "REFILL_TIMEOUT", 0.01))
        polls = 0
        reads = 0

        def frontier():
            nonlocal reads
            reads += 1
            rows = self.rows(1, 2, 3, 4) if reads == 1 else self.rows(5, 6)
            if reads > 1:
                for issue in rows:
                    issue["labels"].append({"name": "experiment"})
            return rows

        def work(issue, *args):
            n = issue["number"]
            if n != 5:
                return self.work(issue, *args)
            # No lock or claimed row yet: the submitted future owns the reservation.
            self.started[n].set()
            if not self.release[n].wait(2):
                raise AssertionError("pending experiment never released")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return self.complete(pending, 1)
            if polls == 2:
                self.assertTrue(self.started[5].wait(1))
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "claim_pending"]
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]["remaining"], 0)
                return self.complete(pending, 2)
            if polls == 3:
                self.assertFalse(self.started[6].is_set(), "pending experiment lost its reservation")
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "no_selection"]
                self.assertEqual(receipts[-1]["remaining"], 1)
                return self.complete(pending, 5)
            self.assertTrue(self.started[6].wait(1), "finished pending experiment kept its slot")
            return self.complete(pending, 3, 4, 6)

        with patch.object(dispatch, "frontier", side_effect=frontier), \
                patch.object(dispatch, "process_ticket", side_effect=work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()

    def test_expired_command_deadline_never_starts_a_process(self):
        token = dispatch._REFILL_DEADLINE.set(99.5)
        self.addCleanup(dispatch._REFILL_DEADLINE.reset, token)
        with patch.object(dispatch, "_run") as command, \
                self.assertRaisesRegex(TimeoutError, "refill admission deadline exceeded"):
            dispatch.run(["gh", "api", "comments"])
        command.assert_not_called()

    def test_backoff_and_retry_count_external_lock_and_unclaimed_future_once(self):
        self.real_wait = dispatch.wait
        reads, receipts = [], []
        polls = 0
        holder = self.enterContext(dispatch.ticket_lock(7).open("w"))

        def frontier():
            reads.append(self.clock)
            if len(reads) == 2:
                raise subprocess.CalledProcessError(1, ["gh", "issue", "list"], stderr="offline")
            return self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)

        def work(issue, *args):
            if issue["number"] != 4:
                return self.work(issue, *args)
            issue["_factory_admitted"].set()
            self.started[4].set()
            if not self.release[4].wait(2):
                raise AssertionError("unclaimed worker never released")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                completed, pending = self.complete(pending, 1, 2)
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return completed, pending
            if polls == 2:
                self.clock = 100.005
                return set(), pending
            if polls == 3:
                receipts.extend(r for r in lifecycle.read_events(dispatch.EVENTS)
                                if r.get("event") == "scheduling")
                self.clock = 100.01
                return set(), pending
            self.assertTrue(self.started[5].wait(1))
            self.assertFalse(self.started[6].is_set())
            return self.complete(pending, 3, 4, 5)

        with patch.object(dispatch, "frontier", side_effect=frontier), \
                patch.object(dispatch, "process_ticket", side_effect=work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(reads, [100.0, 100.0, 100.01])
        failures = [r for r in receipts if r.get("reason") == "refill_failed"]
        backoffs = [r for r in receipts if r.get("reason") == "refill_backoff"]
        self.assertEqual([r["remaining"] for r in failures], [1])
        self.assertEqual([r["remaining"] for r in backoffs], [1])
        picks = [r for r in lifecycle.read_events(dispatch.EVENTS)
                 if r.get("event") == "scheduling" and r.get("explained")
                 and r["explained"][0]["ticket"] == 5]
        self.assertEqual([r["capacity"] for r in picks], [1])

    def test_local_work_does_not_spend_the_next_github_read_timeout(self):
        token = dispatch._REFILL_DEADLINE.set(101.0)
        self.addCleanup(dispatch._REFILL_DEADLINE.reset, token)
        self.clock = 170.0  # Local parsing between successful GitHub reads.

        def command(cmd, *_args):
            if _args[-1] < 50:
                raise subprocess.TimeoutExpired(cmd, _args[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout='{"state": "OPEN"}')

        with patch.object(dispatch, "_run", side_effect=command):
            self.assertEqual(dispatch.gh_json(["issue", "view", "5"])["state"], "OPEN")

    def test_completed_github_read_does_not_spend_dependency_command_timeout(self):
        token = dispatch._REFILL_DEADLINE.set(101.0)
        self.addCleanup(dispatch._REFILL_DEADLINE.reset, token)

        def command(cmd, *_args):
            if cmd[1:3] == ["issue", "view"]:
                self.clock += 45
                return subprocess.CompletedProcess(cmd, 0, stdout='{"state": "OPEN"}')
            if _args[-1] < 50:
                raise subprocess.TimeoutExpired(cmd, _args[-1])
            return subprocess.CompletedProcess(cmd, 0, stdout="[]")

        with patch.object(dispatch, "_run", side_effect=command):
            self.assertEqual(dispatch.gh_json(["issue", "view", "5"])["state"], "OPEN")
            self.assertEqual(open_blockers(5, ""), [])


    def test_delayed_fairness_claim_carries_pick_order_into_the_next_pass(self):
        from factory import schedule

        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "REFILL_TIMEOUT", 0.01))
        dispatch.record("scheduling", fairness_session={})
        for n in (7, 8, 9):
            dispatch.record("claimed", ticket=n, priority="NEXT")
        polls = 0

        def work(issue, *_args):
            n = issue["number"]
            if n == 1:
                self.started[n].set()
                self.assertTrue(self.release[n].wait(2), "delayed claim never released")
            dispatch.record("claimed", ticket=n, priority=None if n == 1 else "NEXT",
                            admission_id=issue["_factory_admission_id"])
            issue["_factory_admitted"].set()
            self.started[n].set()
            self.assertTrue(self.release[n].wait(2), "claimed worker never released")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            self.assertLessEqual(polls, 2, "pending claim stopped free-slot admission")
            if polls == 1:
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "claim_pending"]
                self.assertEqual([r["remaining"] for r in receipts], [3])
                return set(), pending
            for n in (2, 3, 4):
                self.assertTrue(self.started[n].wait(1))
            return self.complete(pending, 1, 2, 3, 4)

        with patch.object(dispatch, "frontier", return_value=self.rows(1, 2, 3, 4)), \
                patch.object(schedule, "priority",
                             side_effect=lambda n, *_: (None if n in (1, 5) else "NEXT", "test")), \
                patch.object(dispatch, "process_ticket", side_effect=work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
            events = lifecycle.read_events(dispatch.EVENTS)
            claims = [r["ticket"] for r in events if r.get("event") == "claimed"]
            self.assertEqual(claims, [7, 8, 9, 2, 3, 4, 1])
            streak = schedule.explicit_streak(events, session={})
            self.assertEqual(streak, 3, "late unknown claim erased later explicit picks")
            next_pass = schedule.plan(self.rows(5, 6), 1, repo=dispatch.REPO,
                                      streak=streak, experiments=0)
            self.assertEqual([r["number"] for r in next_pass["selected"]], [5])

    def test_real_claim_receipt_links_to_its_admission_decision(self):
        import sys
        import threading

        from factory import config

        class Stop(BaseException):
            pass

        workers = config.Config(root=dispatch.ROOT, repo=dispatch.REPO,
                                workers={"default": [sys.executable, "{prompt}"]})
        admission_id = "00000000-0000-4000-8000-000000000001"
        issue = {**self.rows(1)[0], "_factory_admission_id": admission_id,
                 "_factory_admitted": threading.Event()}
        fresh = {**issue, "state": "OPEN", "comments": [], "labels": [{"name": "ready-for-agent"}]}
        done = subprocess.CompletedProcess([], 0, "abc123\n", "")
        with patch.multiple(
            dispatch, create=True, cfg=workers, MAX_ATTEMPTS=1, LOGS=workers.factory / "logs",
            gh_json=lambda *_: fresh, run=lambda *_args, **_kwargs: done,
            ensure_worktree=lambda *_args, **_kwargs: workers.factory / "wt-1",
            agent_lease=lambda *_args, **_kwargs: "", sync_staged=lambda *_: None,
            worker_round=unittest.mock.Mock(side_effect=Stop),
        ), self.assertRaises(Stop):
            dispatch.process_ticket(issue, 1, False)
        claims = [r for r in lifecycle.read_events(dispatch.EVENTS) if r.get("event") == "claimed"]
        self.assertEqual([r.get("admission_id") for r in claims], [admission_id])
        self.assertTrue(issue["_factory_admitted"].is_set())
        self.assertEqual(dispatch.active_tickets(), [])

    def test_refill_drain_returns_to_poll_after_an_empty_attempt(self):
        # A negated refill result must fail here, not consume the mutation timeout.
        class Spin(BaseException):
            pass

        self.real_wait = dispatch.wait
        record = dispatch.record
        empty = 0
        polls = 0

        def receipt(event, **payload):
            nonlocal empty
            if payload.get("reason") == "frontier_empty":
                empty += 1
                if empty > 1:
                    for release in self.release.values():
                        release.set()
                    raise Spin("refill repeated an empty attempt without polling")
            return record(event, **payload)

        def poll(pending, **_kwargs):
            nonlocal polls, empty
            polls += 1
            if polls == 1:
                empty = 0
                return self.complete(pending, 1)
            self.assertEqual(empty, 1)
            return self.complete(pending, 2)

        with patch.object(dispatch, "frontier", return_value=self.rows(1, 2)), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "record", side_effect=receipt), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertEqual(polls, 2)

    def test_fairness_counts_only_claims_and_keeps_legacy_and_session_boundaries(self):
        from factory import schedule

        decisions = [
            {"event": "decision", "stage": "admission", "decision_id": str(n)}
            for n in range(4)
        ]
        claims = [
            {"event": "claimed", "admission_id": "0", "priority": None},
            {"event": "claimed", "admission_id": "1", "priority": "NEXT"},
            {"event": "claimed", "admission_id": "2", "priority": None},
            {"event": "claimed", "admission_id": "3", "priority": "NEXT"},
        ]
        # Late explicit and unknown claims must both retain their pick positions.
        for order in ((3, 2, 1, 0), (0, 3, 2, 1), (2, 0, 1, 3)):
            rows = decisions + [claims[n] for n in order]
            self.assertEqual(schedule.explicit_streak(rows), 1)
        # An unclaimed admission (even an unknown-priority fairness pick) is not a claim.
        rows = decisions + [claims[1], claims[3]]
        self.assertEqual(schedule.explicit_streak(rows), 2)
        legacy = [{"event": "claimed", "priority": None},
                  {"event": "claimed", "priority": "NOW"}]
        self.assertEqual(schedule.explicit_streak(rows + legacy), 1)
        session = {"engine_commit": "current"}
        start = {"event": "scheduling", "fairness_session": session}
        self.assertEqual(schedule.explicit_streak([start] + rows, session=session), 2)
        restarted = [start] + rows + [
            {"event": "scheduling", "fairness_session": {"engine_commit": "old"}},
            *legacy, start, *legacy,
        ]
        self.assertEqual(schedule.explicit_streak(restarted, session=session), 1)

    def test_interleaved_decisions_and_events_preserve_next_pass_fairness(self):
        from factory import schedule, trace

        with patch.object(schedule, "priority",
                          side_effect=lambda n, *_: (None if n in (1, 5) else "NEXT", "test")):
            picks = schedule.plan(self.rows(1, 2, 3, 4), 4, repo=dispatch.REPO,
                                  streak=3, experiments=0)
            self.assertEqual([r["number"] for r in picks["selected"]], [1, 2, 3, 4])
            dispatch.record("scheduling", fairness_session={})
            for decision in picks["decisions"]:
                dispatch.record("decision", **decision)
            # Real trace IDs are unique across stages; only linked claims count.
            for stage in trace.ALL_STAGES:
                if stage != "admission":
                    dispatch.record("decision", **trace.decision(
                        ticket=1, stage=stage, inputs=[], options=[], chosen="continue",
                        rationale="unrelated pipeline decision", causes=[], cost=None,
                        actor={"kind": "deterministic", "name": "test"},
                    ))
            for n in (2, 3, 4, 1):
                dispatch.record("attempt", ticket=n, gate="PASS")
                dispatch.record("claimed", ticket=n, priority=None if n == 1 else "NEXT",
                                admission_id=picks["decisions"][n - 1]["decision_id"])
                dispatch.record("scheduling", fairness_session={})
            dispatch.record("approved", ticket=2)
            events = lifecycle.read_events(dispatch.EVENTS)
            streak = schedule.explicit_streak(events, session={})
            self.assertEqual(streak, 3)
            next_pass = schedule.plan(self.rows(5, 6), 1, repo=dispatch.REPO,
                                      streak=streak, experiments=0)
            self.assertEqual([r["number"] for r in next_pass["selected"]], [5])
            # Unlinked legacy claims still use their own journal positions.
            dispatch.record("claimed", ticket=5, priority=None)
            dispatch.record("claimed", ticket=6, priority="NEXT")
            events = lifecycle.read_events(dispatch.EVENTS)
            self.assertEqual(schedule.explicit_streak(events, session={}), 1)

if __name__ == "__main__":
    unittest.main()
