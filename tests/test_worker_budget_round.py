"""Worker-round deadlines and journals charge worker runtime, not Factory overhead."""
from __future__ import annotations

import os
import sys
import unittest
from contextlib import chdir
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_dispatch_lifecycle as fixtures


class WorkerBudgetRoundTest(unittest.TestCase):
    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config

    def run_round(
        self,
        *,
        attempt: int,
        anchor: float,
        elapsed: float,
        deadline: float,
        code: int = 1,
        fired: str | None = None,
    ) -> tuple[tuple, dict, list[float]]:
        clock = [anchor]
        gate_calls: list[float] = []

        def worker(_argv, _wt, logfile, _handoff, worker_deadline, **_kwargs):
            logfile.touch()
            clock[0] += elapsed
            return code, fired

        def gate(*_args, **_kwargs):
            gate_calls.append(clock[0])
            return True, "gate ok"

        with chdir(self.repo), mock.patch.dict(os.environ, self.env):
            dispatch.configure(config.load(self.repo))
            dispatch.LOGS.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]), \
                    mock.patch.object(dispatch, "run_worker", side_effect=worker), \
                    mock.patch.object(dispatch, "run_gate", side_effect=gate):
                result = dispatch.worker_round(
                    7, self.repo, set(), "ticket", "", attempt, deadline,
                )

        row = next(
            row for row in lifecycle.read_events(self.events)
            if row.get("event") == "attempt" and row["attempt"] == attempt
        )
        return result, row, gate_calls

    def test_fallback_deadline_charges_only_cumulative_worker_runtime(self) -> None:
        clock = [100.0]
        add_overhead_after_worker = [False]
        deadlines = []
        launches = [0]

        def monotonic():
            value = clock[0]
            if add_overhead_after_worker[0]:
                add_overhead_after_worker[0] = False
                clock[0] += 7
            return value

        def worker(_argv, _wt, logfile, _handoff, deadline, **_kwargs):
            deadlines.append(deadline)
            launches[0] += 1
            if launches[0] == 1:
                logfile.write_text("Authentication failed\n")
                clock[0] += 10
                add_overhead_after_worker[0] = True
                return 1, None
            clock[0] += 8
            return 0, None

        with chdir(self.repo), mock.patch.dict(os.environ, self.env):
            loaded = config.load(self.repo)
            loaded.workers["droid"] = [sys.executable, "-c", ""]
            dispatch.configure(loaded)
            dispatch.LOGS.mkdir(parents=True, exist_ok=True)
            budget = dispatch._WorkerBudget(30)
            with mock.patch.object(dispatch.time, "monotonic", side_effect=monotonic), \
                    mock.patch.object(dispatch, "run_worker", side_effect=worker), \
                    mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                    budget.working():
                ok, _report, _logfile, _head = dispatch.worker_round(
                    7, self.repo, {"droid"}, "ticket", "", 1, budget=budget,
                )

        self.assertTrue(ok)
        self.assertEqual(deadlines, [130, 137])
        row = next(row for row in lifecycle.read_events(self.events) if row.get("event") == "attempt")
        self.assertEqual(
            (row["seconds"], row["worker_seconds"], row["factory_check_seconds"]),
            (25, 18, 0),
        )
        self.assertNotIn("timeout", row)
        self.assertNotIn("reason", row)
        infra = next(row for row in lifecycle.read_events(self.events) if row.get("event") == "worker-infra")
        self.assertEqual((infra["worker"], infra["reason"]), ("droid", "auth_failed"))

    def test_unfired_deadline_boundary_controls_gate_and_timeout_journal(self) -> None:
        for attempt, elapsed, expired in ((1, 9, False), (2, 10, False), (3, 11, True)):
            with self.subTest(elapsed=elapsed):
                result, row, gate_calls = self.run_round(
                    attempt=attempt,
                    anchor=1_000,
                    elapsed=elapsed,
                    deadline=1_010,
                )
                self.assertEqual(bool(gate_calls), not expired)
                self.assertEqual(result[0], not expired)
                if expired:
                    self.assertEqual(
                        (row["gate"], row["timeout"], row["reason"]),
                        (None, "budget_min", "budget_exceeded"),
                    )
                else:
                    self.assertEqual(row["gate"], "PASS")
                    self.assertNotIn("timeout", row)
                    self.assertNotIn("reason", row)

    def test_cutoff_journals_elapsed_worker_time_and_never_runs_gate(self) -> None:
        budget_timeout = bytearray(b"budget_min").decode()
        cases = (
            (1, "idle_timeout", 6, "stuck", "worker stuck"),
            (2, budget_timeout, 6, "budget_exceeded", "budget exceeded before gate"),
        )
        for attempt, fired, elapsed, reason, report in cases:
            with self.subTest(fired=fired):
                result, row, gate_calls = self.run_round(
                    attempt=attempt,
                    anchor=5,
                    elapsed=elapsed,
                    deadline=5_010,
                    code=-15,
                    fired=fired,
                )
                self.assertFalse(result[0])
                self.assertIn(report, result[1])
                self.assertEqual(gate_calls, [])
                self.assertEqual(
                    (
                        row["gate"], row["timeout"], row["reason"], row["seconds"],
                        row["worker_seconds"], row["factory_check_seconds"],
                    ),
                    (None, fired, reason, elapsed, elapsed, 0),
                )


if __name__ == "__main__":
    unittest.main()
