from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_mutation_duration as mutation_duration
from tests.test_factory import gate, make_repo


class WorkerBudgetBoundsTest(unittest.TestCase):
    def test_configured_gate_timeout_kills_a_hung_check(self) -> None:
        script = (
            "from pathlib import Path; import os, time; "
            "Path('hung.pid').write_text(str(os.getpid())); "
            "time.sleep(10); Path('escaped').touch()"
        )
        toml = (
            "[gate]\ntimeout = 1\n"
            "[[gate.check]]\nname = \"hung\"\nrun = "
            + json.dumps([sys.executable, "-c", script])
            + "\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            repo = make_repo(Path(directory), toml)
            started = time.monotonic()
            code, output, report = gate(repo)
            elapsed = time.monotonic() - started

            self.assertEqual(code, 1, output)
            self.assertLess(elapsed, 5)
            self.assertIn("- hung: FAIL", report)
            self.assertIn("check timed out after 1s", report)
            self.assertFalse((repo / "escaped").exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(int((repo / "hung.pid").read_text()), 0)

    def test_mutation_deadline_keeps_each_mutant_inside_its_remaining_window(self) -> None:
        fixture = mutation_duration.RunnerDurationTest()
        self.addCleanup(fixture.doCleanups)
        fixture.build()

        code, output, _, _, record = fixture.explicit(
            ["--blocking", "--duration", "100"],
            sampled=([mutation_duration.SPEC, mutation_duration.SPEC2], 2),
            mutant_cost=41,
        )

        self.assertEqual(code, 0, output)
        self.assertIn("per-mutant timeout 10s, 40s left before the deadline", output)
        self.assertIn("incomplete: 1 mutants not started and 0 cut short by the 40s deadline", output)
        self.assertEqual(
            (record["status"], record["reason"], record["counts"]["ran"],
             record["counts"]["not_started"]),
            ("incomplete", "deadline", 1, 1),
        )

    def run_worker(self, script: str, *, idle_timeout: float, exit_grace: float):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = make_repo(Path(temporary.name))
        dispatch.configure(config.Config(
            root=repo,
            repo="acme/widgets",
            idle_timeout=idle_timeout,
            exit_grace=exit_grace,
        ))
        dispatch.FACTORY.mkdir()
        logfile = repo / ".factory" / "worker.log"
        handoff = repo / ".factory" / "handoff-7.md"
        started = time.monotonic()
        with mock.patch.object(dispatch, "WATCH_POLL", 0.01):
            code, fired = dispatch.run_worker(
                [sys.executable, "-c", script], repo, logfile, handoff,
            )
        elapsed = time.monotonic() - started
        return code, fired, elapsed, lifecycle.read_events(dispatch.EVENTS)

    def test_idle_timeout_still_stops_a_stuck_worker(self) -> None:
        code, fired, elapsed, rows = self.run_worker(
            "import time\nwhile True: time.sleep(1)",
            idle_timeout=0.001,
            exit_grace=5,
        )

        self.assertLess(code, 0)
        self.assertEqual(fired, "idle_timeout")
        self.assertLess(elapsed, 5)
        timeout = next(row for row in rows if row.get("stage") == "worker" and row["kind"] == "timeout")
        exit_row = next(row for row in rows if row.get("stage") == "worker" and row["kind"] == "exit")
        self.assertEqual(timeout["timeout"], "idle_timeout")
        self.assertEqual((exit_row["outcome"], exit_row["reason"]), ("interrupted", "stuck"))

    def test_exit_grace_still_stops_a_done_but_hung_worker(self) -> None:
        script = (
            "from pathlib import Path\nimport time\n"
            "Path('.factory/handoff-7.md').write_text('done')\n"
            "while True: time.sleep(1)\n"
        )
        code, fired, elapsed, rows = self.run_worker(
            script,
            idle_timeout=5,
            exit_grace=0.05,
        )

        self.assertLess(code, 0)
        self.assertEqual(fired, "exit_grace")
        self.assertLess(elapsed, 5)
        timeout = next(row for row in rows if row.get("stage") == "worker" and row["kind"] == "timeout")
        exit_row = next(row for row in rows if row.get("stage") == "worker" and row["kind"] == "exit")
        self.assertEqual(timeout["timeout"], "exit_grace")
        self.assertEqual(
            (exit_row["outcome"], exit_row["reason"]),
            ("interrupted", "hung_after_done"),
        )


if __name__ == "__main__":
    unittest.main()
