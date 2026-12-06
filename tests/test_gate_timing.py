"""Gate timing rows are paired, attributed, and retained in the root journal."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from factory import gate, lifecycle


class GateTimingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.old_cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.old_cwd)
        self.environment = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.root / "config"),
            lifecycle.CONTEXT_ENV: "",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.git("init", "-q", "-b", "agent/41")
        (self.repo / ".factory.toml").write_text(
            '[repo]\nslug = "local/gate-timing"\n[leak_scan]\npattern = ""\n'
        )
        self.git("add", ".factory.toml")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-q", "-m", "initial")
        self.events = self.repo / ".factory" / "events.jsonl"

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def timing_rows(self, path: Path | None = None) -> list[dict]:
        return [row for row in lifecycle.read_events(path or self.events)
                if row.get("gate_event") in {"gate-start", "gate-run"}]

    def assert_pair(self, start: dict, end: dict) -> None:
        self.assertEqual((start["gate_event"], end["gate_event"]), ("gate-start", "gate-run"))
        self.assertEqual(start["run_id"], end["run_id"])
        for key in ("started_at", "ticket", "head", "host", "tier", "rerun"):
            self.assertEqual(start[key], end[key])
        self.assertIsNone(start["ended_at"])
        self.assertIsNone(start["duration_seconds"])
        self.assertEqual((start["event"], start["kind"]), ("lifecycle", "result"))
        self.assertEqual((end["event"], end["kind"]), ("lifecycle", "result"))
        self.assertTrue(math.isfinite(end["duration_seconds"]))
        self.assertGreaterEqual(end["duration_seconds"], 0)
        started = datetime.fromisoformat(start["started_at"])
        ended = datetime.fromisoformat(end["ended_at"])
        self.assertEqual((started.tzinfo, ended.tzinfo), (UTC, UTC))
        self.assertGreaterEqual(ended, started)

    def test_public_main_tracks_repeat_attempt_and_first_pr_across_heads(self) -> None:
        with mock.patch.object(gate, "execute", return_value=0), \
                mock.patch("socket.gethostname", side_effect=["socket-a", "socket-b", "socket-c"]):
            self.assertEqual(gate.main([]), 0)
            lifecycle.append(self.events, {
                "event": "attempt", "ticket": 41, "head": self.git("rev-parse", "HEAD"),
                "gate": "PASS",
                "execution_id": self.timing_rows()[0]["run_id"],
            })
            (self.repo / "change.txt").write_text("next\n")
            self.git("add", "change.txt")
            self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                     "commit", "-q", "-m", "next")
            self.assertEqual(gate.main([]), 0)
            self.assertEqual(gate.main(["--tier", "pr"]), 0)

        rows = self.timing_rows()
        self.assertEqual(len(rows), 6)
        pairs = [rows[index:index + 2] for index in range(0, len(rows), 2)]
        for pair in pairs:
            self.assert_pair(*pair)
        starts = [pair[0] for pair in pairs]
        self.assertEqual([row["ticket"] for row in starts], [41, 41, 41])
        self.assertEqual([row["tier"] for row in starts], ["attempt", "attempt", "pr"])
        self.assertEqual([row["rerun"] for row in starts], [False, True, False])
        self.assertNotEqual(starts[0]["head"], starts[1]["head"])
        self.assertEqual(starts[1]["head"], starts[2]["head"])
        self.assertEqual([row["host"] for row in starts], ["socket-a", "socket-b", "socket-c"])
        execution_ids = {
            row["execution_id"] for row in lifecycle.read_events(self.events)
            if row.get("event") == "lifecycle" and row.get("kind") == "enter"
            and row.get("stage") == "gate"
        }
        self.assertEqual({row["run_id"] for row in starts}, execution_ids)

    def test_inherited_root_and_ticket_win_while_cli_ticket_can_override(self) -> None:
        inherited = self.root / "root-journal" / "events.jsonl"
        context = json.dumps({
            "schema_version": 1, "path": str(inherited), "ticket": 73, "attempt": 2,
        })
        loaded = gate.config.load()
        loaded.host_name = "configured-host"
        with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: context}), \
                mock.patch.object(gate.config, "load", return_value=loaded), \
                mock.patch.object(gate, "execute", return_value=0):
            self.assertEqual(gate.main([]), 0)
            self.assertEqual(gate.main(["--ticket", "74"]), 0)

        self.assertFalse(self.events.exists())
        rows = self.timing_rows(inherited)
        self.assertEqual(len(rows), 4)
        self.assert_pair(rows[0], rows[1])
        self.assert_pair(rows[2], rows[3])
        self.assertEqual((rows[0]["ticket"], rows[2]["ticket"]), (73, 74))
        self.assertEqual({row["host"] for row in rows}, {"configured-host"})

    def test_exception_still_completes_with_unknown_head(self) -> None:
        with mock.patch.object(gate, "execute", side_effect=RuntimeError("broken")), \
                mock.patch.object(gate, "_git_value", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "broken"):
            gate.main(["--ticket", "99"])

        rows = self.timing_rows()
        self.assertEqual(len(rows), 2)
        self.assert_pair(*rows)
        self.assertEqual((rows[0]["ticket"], rows[0]["head"], rows[0]["rerun"]),
                         (99, None, False))

    def test_legacy_untyped_gate_is_unknown_until_typed_evidence_exists(self) -> None:
        lifecycle.append(self.events, {
            "at": "2026-01-01T00:00:00Z", "event": "attempt", "ticket": 41,
            "gate": "PASS",
        })
        lifecycle.append(self.events, {
            "at": "2026-01-01T00:00:01Z", "event": "lifecycle", "kind": "enter",
            "stage": "gate", "ticket": 42,
        })
        with mock.patch.object(gate, "execute", return_value=0):
            for ticket in (41, 41, 42, 42):
                self.assertEqual(gate.main(["--ticket", str(ticket)]), 0)

        starts = [row for row in self.timing_rows() if row["gate_event"] == "gate-start"]
        by_ticket = {
            ticket: [row["rerun"] for row in starts if row["ticket"] == ticket]
            for ticket in (41, 42)
        }
        self.assertEqual(by_ticket, {41: [None, True], 42: [None, True]})

    def test_failed_git_query_with_stdout_does_not_attribute_ticket(self) -> None:
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if command == ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]:
                return subprocess.CompletedProcess(command, 1, "agent/900\n", "")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(gate.subprocess, "run", side_effect=run), \
                mock.patch.object(gate, "execute", return_value=0):
            self.assertEqual(gate.main([]), 0)

        start, end = self.timing_rows()
        self.assert_pair(start, end)
        self.assertEqual((start["ticket"], start["rerun"]), (None, None))

    def test_large_ticket_ignores_unrelated_lifecycle_before_rerun(self) -> None:
        lifecycle.append(self.events, {
            "event": "lifecycle", "kind": "enter", "stage": "dispatch",
            "tier": None, "ticket": 1000, "execution_id": "unrelated",
        })
        with mock.patch.object(gate, "execute", return_value=0):
            self.assertEqual(gate.main(["--ticket", "1000"]), 0)
            self.assertEqual(gate.main(["--ticket", "1000"]), 0)

        starts = [row for row in self.timing_rows() if row["gate_event"] == "gate-start"]
        self.assertEqual([row["ticket"] for row in starts], [1000, 1000])
        self.assertEqual([row["rerun"] for row in starts], [False, True])

    def test_partial_attempt_identity_cannot_hide_unknown_legacy_history(self) -> None:
        for ticket, tier, head in [(41, "pr", "pr-head"), (42, "attempt", None)]:
            lifecycle.append(self.events, {
                "event": "lifecycle", "gate_event": "gate-run",
                "execution_id": f"typed-{ticket}", "ticket": ticket,
                "tier": tier, "head": head,
            })
            lifecycle.append(self.events, {
                "event": "attempt", "ticket": ticket, "head": head, "gate": "PASS",
            })
            with mock.patch.object(gate, "execute", return_value=0):
                self.assertEqual(gate.main(["--ticket", str(ticket), "--tier", "release"]), 0)

        starts = [row for row in self.timing_rows() if row["gate_event"] == "gate-start"]
        self.assertEqual([(row["ticket"], row["tier"], row["rerun"]) for row in starts],
                         [(41, "release", None), (42, "release", None)])

    def test_duration_uses_elapsed_monotonic_seconds(self) -> None:
        clock = mock.Mock(return_value=10.0)

        def advance_clock(*_args) -> int:
            clock.return_value = 12.5
            return 0

        with mock.patch("time.monotonic", clock), \
                mock.patch.object(gate, "execute", side_effect=advance_clock):
            self.assertEqual(gate.main([]), 0)

        _start, end = self.timing_rows()
        self.assertEqual(end["duration_seconds"], 2.5)

    def test_real_parent_summaries_do_not_duplicate_measured_child_gates(self) -> None:
        from factory import dispatch, stats

        self.git("checkout", "-q", "-b", "agent/lessons")
        head = self.git("rev-parse", "HEAD")
        with mock.patch.object(dispatch, "EVENTS", self.events, create=True), \
                mock.patch.object(gate, "execute", return_value=0):
            for event, ticket, count in [("gate", 41, 1), ("gate-rerun", 42, 2), ("gate", None, 1)]:
                with lifecycle.scope(self.events, "worker", ticket=ticket, attempt=1):
                    args = ["--ticket", str(ticket)] if ticket is not None else []
                    for _ in range(count):
                        self.assertEqual(gate.main(args), 0)
                    fields = {"ticket": ticket} if ticket is not None else {"branch": "agent/lessons"}
                    dispatch.record(event, head=head, gate="PASS", **fields)
                    if ticket is not None:
                        self.assertEqual(gate.main([*args, "--tier", "pr"]), 0)

        rows = lifecycle.read_events(self.events)
        costs = stats.gate_cost_metrics(rows)["by_ticket"]
        for ticket, count, reruns in [("41", 2, 0), ("42", 3, 1)]:
            self.assertEqual(costs[ticket]["total_count"], count)
            self.assertEqual(costs[ticket]["rerun_count"], reruns)
            self.assertIsNotNone(costs[ticket]["total_wall_time_seconds"])
        self.assertEqual(costs["unknown"]["total_count"], 1)
        self.assertIsNotNone(costs["unknown"]["total_wall_time_seconds"])
        starts = [row for row in self.timing_rows()
                  if row["gate_event"] == "gate-start" and row["tier"] == "pr"]
        self.assertEqual([row["rerun"] for row in starts], [False, False])

    def test_same_head_cannot_hide_unmatched_legacy_history_at_other_tiers(self) -> None:
        head = self.git("rev-parse", "HEAD")
        with mock.patch.object(gate, "execute", return_value=0):
            for ticket, event in [(81, "gate"), (82, "gate-rerun"), (83, "attempt")]:
                lifecycle.append(self.events, {
                    "event": event, "ticket": ticket, "attempt": 1,
                    "head": head, "gate": "PASS",
                })
                lifecycle.append(self.events, {
                    "event": "lifecycle", "gate_event": "gate-run",
                    "execution_id": f"modern-{ticket}", "ticket": ticket,
                    "attempt": 2, "tier": "attempt", "head": head,
                })
                self.assertEqual(gate.main(["--ticket", str(ticket), "--tier", "pr"]), 0)
        starts = [row for row in self.timing_rows()
                  if row["gate_event"] == "gate-start" and row["tier"] == "pr"]
        self.assertEqual([(row["ticket"], row["rerun"]) for row in starts],
                         [(81, None), (82, None), (83, None)])

    def test_upstream_gate_is_attributed_after_ticket_creation_without_a_phantom_run(self) -> None:
        from factory import dispatch, stats

        self.git("checkout", "-q", "--detach")
        head = self.git("rev-parse", "HEAD")
        with mock.patch.object(dispatch, "EVENTS", self.events, create=True), \
                mock.patch.object(gate, "execute", return_value=0), \
                lifecycle.scope(self.events, "upstream-sync"):
            self.assertEqual(gate.main([]), 0)
            dispatch.record("attempt", ticket=91, attempt=0, head=head, gate="PASS")
            self.assertEqual(gate.main(["--ticket", "91", "--tier", "pr"]), 0)

        rows = lifecycle.read_events(self.events)
        costs = stats.gate_cost_metrics(rows)["by_ticket"]
        self.assertEqual(set(costs), {"91"})
        self.assertEqual(costs["91"]["total_count"], 2)
        self.assertEqual(costs["91"]["missing_duration_count"], 0)
        self.assertIsNotNone(costs["91"]["total_wall_time_seconds"])
        self.assertIsNone(costs["91"]["rerun_count"])
        starts = [row for row in self.timing_rows() if row["gate_event"] == "gate-start"]
        self.assertEqual([(row["ticket"], row["rerun"]) for row in starts],
                         [(None, None), (91, False)])

    def test_non_agent_branch_leaves_ticket_and_rerun_unknown(self) -> None:
        self.git("checkout", "-q", "-b", "agent/41-extra")
        with mock.patch.object(gate, "execute", return_value=0):
            self.assertEqual(gate.main([]), 0)
        start, end = self.timing_rows()
        self.assert_pair(start, end)
        self.assertEqual((start["ticket"], start["rerun"]), (None, None))

    def test_git_exit_status_controls_branch_and_head_even_with_stdout(self) -> None:
        real_run = subprocess.run
        head = self.git("rev-parse", "HEAD")
        for returncode in (1, -15, -9, 0):
            with self.subTest(returncode=returncode):
                self.events.unlink(missing_ok=True)

                def run(command, *args, returncode=returncode, **kwargs):
                    if command == ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]:
                        return subprocess.CompletedProcess(command, returncode, "agent/900\n", "")
                    if command == ["git", "rev-parse", "--verify", "HEAD"]:
                        return subprocess.CompletedProcess(command, returncode, head + "\n", "")
                    return real_run(command, *args, **kwargs)

                with mock.patch.object(gate.subprocess, "run", side_effect=run), \
                        mock.patch.object(gate, "execute", return_value=0):
                    self.assertEqual(gate.main([]), 0)
                start, end = self.timing_rows()
                self.assert_pair(start, end)
                self.assertEqual(
                    (start["ticket"], start["head"], start["rerun"]),
                    (900, head, False) if returncode == 0 else (None, None, None),
                )

    def test_recorded_history_is_independent_at_each_tier(self) -> None:
        with mock.patch.object(gate, "execute", return_value=0):
            for previous_tier in ("attempt", "pr", "release", None, "legacy"):
                for tier in ("attempt", "pr", "release"):
                    with self.subTest(previous_tier=previous_tier, tier=tier):
                        self.events.unlink(missing_ok=True)
                        lifecycle.append(self.events, {
                            "event": "lifecycle", "kind": "result",
                            "gate_event": "gate-run", "run_id": "previous-gate",
                            "execution_id": "previous-gate", "ticket": 41,
                            "tier": previous_tier,
                        })
                        self.assertEqual(gate.main(["--tier", tier]), 0)
                        start, end = self.timing_rows()[-2:]
                        self.assert_pair(start, end)
                        expected = (None if previous_tier in (None, "legacy")
                                    else previous_tier == tier)
                        self.assertIs(start["rerun"], expected)

    def test_gate_shaped_noise_and_other_tickets_do_not_create_history(self) -> None:
        for event, stage, ticket in [
            ("lifecycle", "worker", 41),
            ("lifecycle", "gate", 42),
            ("notification", "gate", 41),
            ("attempt", "gate", 41),
        ]:
            lifecycle.append(self.events, {
                "event": event, "kind": "enter", "stage": stage,
                "ticket": ticket, "execution_id": f"{event}-{stage}-{ticket}",
            })
        for event in ("notification", "attempt"):
            lifecycle.append(self.events, {
                "event": event, "kind": "result", "ticket": 41,
                "gate_event": "gate-run", "run_id": f"noise-{event}", "tier": "attempt",
            })
        with mock.patch.object(gate, "execute", return_value=0):
            self.assertEqual(gate.main([]), 0)
            self.assertEqual(gate.main([]), 0)
        starts = [row for row in self.timing_rows() if row["gate_event"] == "gate-start"]
        self.assertEqual([row["rerun"] for row in starts], [False, True])

    def test_zero_short_and_multi_tick_gate_elapsed_times_are_not_rounded(self) -> None:
        for elapsed in (0.0, 0.25, 3.25):
            with self.subTest(elapsed=elapsed):
                self.events.unlink(missing_ok=True)
                clock = mock.Mock(return_value=2.0)

                def execute(*_args, clock=clock, elapsed=elapsed):
                    clock.return_value += elapsed
                    return 0

                with mock.patch("time.monotonic", clock), \
                        mock.patch.object(gate, "execute", side_effect=execute):
                    self.assertEqual(gate.main([]), 0)
                start, end = self.timing_rows()
                self.assert_pair(start, end)
                self.assertEqual(end["duration_seconds"], elapsed)

    def test_concurrent_gate_starts_keep_first_and_rerun_accounting_known(self) -> None:
        from factory import stats

        script = """
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from factory import gate, lifecycle

original_scope = lifecycle.scope

@contextmanager
def simultaneous_enter(*args, **kwargs):
    with original_scope(*args, **kwargs) as execution:
        barrier = Path(sys.argv[1])
        (barrier / str(os.getpid())).touch()
        deadline = time.monotonic() + 10
        while len(list(barrier.iterdir())) < 2:
            if time.monotonic() > deadline:
                raise RuntimeError("concurrent gate did not enter")
            time.sleep(0.01)
        yield execution

with mock.patch.object(lifecycle, "scope", simultaneous_enter), \\
        mock.patch.object(gate, "execute", return_value=0), \\
        mock.patch("socket.gethostname", return_value=sys.argv[2]):
    raise SystemExit(gate.main(["--ticket", "41", "--tier", sys.argv[3]]))
"""
        for index, tiers in enumerate([("attempt", "attempt"), ("attempt", "pr")]):
            with self.subTest(tiers=tiers):
                self.events.unlink(missing_ok=True)
                barrier = self.root / f"barrier-{index}"
                barrier.mkdir()
                processes = [
                    subprocess.Popen(
                        [sys.executable, "-c", script, str(barrier), host, tier],
                        cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                        env={**os.environ, "PYTHONPATH": str(self.old_cwd)},
                    )
                    for host, tier in zip(("alpha", "beta"), tiers)
                ]
                try:
                    for process in processes:
                        stdout, stderr = process.communicate(timeout=20)
                        self.assertEqual(process.returncode, 0, stdout + stderr)
                finally:
                    for process in processes:
                        if process.poll() is None:
                            process.kill()
                            process.communicate()

                rows = self.timing_rows()
                starts = [row for row in rows if row["gate_event"] == "gate-start"]
                self.assertEqual([row["rerun"] for row in starts],
                                 [False, tiers[0] == tiers[1]])
                for start in starts:
                    end = next(row for row in rows
                               if row["run_id"] == start["run_id"]
                               and row["gate_event"] == "gate-run")
                    self.assert_pair(start, end)
                costs = stats.gate_cost_metrics(lifecycle.read_events(self.events))
                ticket = costs["by_ticket"]["41"]
                self.assertEqual(ticket["total_count"], 2)
                self.assertEqual(ticket["rerun_count"], int(tiers[0] == tiers[1]))
                self.assertEqual(ticket["missing_duration_count"], 0)
                self.assertIsNotNone(ticket["total_wall_time_seconds"])
                self.assertIsNotNone(ticket["rerun_wall_time_seconds"])
                self.assertEqual(ticket["rerun_share"], 0.5 if tiers[0] == tiers[1] else 0)
                for host in ("alpha", "beta"):
                    cell = ticket["by_host"][host]
                    self.assertEqual(cell["total_count"], 1)
                    self.assertEqual(cell["missing_rerun_count"], 0)
                    self.assertEqual(cell["total_wall_time_seconds"],
                                     costs["by_host"][host]["total_wall_time_seconds"])


if __name__ == "__main__":
    unittest.main()
