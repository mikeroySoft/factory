"""#564: the hard wall-clock cap, the inputs it journals, and recovery once it ran out."""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from factory import budget, config, dispatch, gate, lifecycle, manage, settings
from tests import test_dispatch_lifecycle as fixtures
from tests import test_host_config, test_manager_fix_outcomes, test_settings

MONOTONIC = time.monotonic
COMMUNICATE = subprocess.Popen.communicate


class TicketTest(unittest.TestCase):
    """One real dispatcher pass; GitHub, the worker and the reviewer are local stand-ins."""

    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def dispatch(self, *patches, floor=90, **settings):
        with contextlib.ExitStack() as stack:
            stack.enter_context(chdir(self.repo))
            stack.enter_context(mock.patch.dict(os.environ, self.env))
            stack.enter_context(mock.patch.object(
                dispatch.risk, "classify", return_value=("Medium", ["medium:fixture"])))
            for patch in patches:
                stack.enter_context(patch)
            cfg = config.load(self.repo)
            for key, value in settings.items():
                setattr(cfg, key, value)
            dispatch.configure(cfg)
            dispatch.process_ticket(dispatch.gh_json(["issue", "view", "7"]), floor, False, forced=True)

    def journaled(self, name):
        return [row for row in lifecycle.read_events(self.events)
                if row.get("event") == name]

    def pr_check(self, *argv):
        return '\n[[gate.check]]\nname = "mutation"\nwhen = "pr"\nrun = ' + json.dumps([sys.executable, *argv]) + "\n"


class HungStageTest(TicketTest):
    def hang(self, stage):
        """Hang `stage`; the clock jumps past the cap once the hung process has started."""
        pid = self.base / "hung.pid"
        sleeper = (
            "import os, time\nfrom pathlib import Path\n"
            f"tmp = Path({str(pid)!r} + '.tmp')\ntmp.write_text(str(os.getpid()))\n"
            f"os.replace(tmp, {str(pid)!r})\ntime.sleep(120)\n"
        )
        script = self.base / "sleeper.py"
        script.write_text(sleeper)
        if stage in {"worker", "review"}:
            getattr(self, {"review": "reviewer"}.get(stage, stage)).write_text(sleeper)
        else:
            self.write_config(
                check=[sys.executable, str(script)] if stage == "attempt" else None,
                extra=self.pr_check(str(script)) if stage == "pr" else "",
            )
            self.commit_config()

        def communicate(process, input=None, timeout=None):
            while timeout is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return COMMUNICATE(process, input, 0.05)
                if pid.exists():
                    raise subprocess.TimeoutExpired(process.args, timeout)
            return COMMUNICATE(process, input)

        original_run = dispatch._run

        def run(cmd, *args, **kwargs):
            if cmd[4:6] == ["factory", "gate"]:
                # `-P -E` runs the installed engine; the gate under test is this revision's.
                root = str(Path(gate.__file__).resolve().parents[1])
                code = f"import sys; sys.path.insert(0, {root!r}); from factory.cli import main; sys.exit(main())"
                cmd = [sys.executable, "-c", code, *cmd[5:]]
            return original_run(cmd, *args, **kwargs)

        started = MONOTONIC()
        self.dispatch(
            mock.patch.object(dispatch, "_run", side_effect=run),
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: 1e6 if pid.exists() else 0.0),
            mock.patch.object(subprocess.Popen, "communicate", communicate),
            mock.patch.object(dispatch, "WATCH_POLL", 0.05),
        )
        self.assertLess(MONOTONIC() - started, 60)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        escalation, = self.journaled("escalate")
        self.assertEqual(escalation["code"], "budget")
        self.assertEqual(escalation["reason"], "hard wall-clock cap (1440 min) exceeded; "
                         f"worktree kept at {self.repo / '.factory' / 'wt-7'}")
        self.assertEqual(self.journaled("approved"), [])
        self.assertIsNone(budget.CURRENT.get())
        attempt, = self.journaled("attempt")
        return attempt, self.journaled("dispatch-budget")[-1]

    def test_hung_worker_is_stopped_at_the_cap(self):
        attempt, row = self.hang("worker")
        self.assertEqual((attempt["gate"], attempt["timeout"]), (None, "budget_min"))
        self.assertEqual(sum(row["measured_seconds"].values()), 0)

    def test_hung_attempt_gate_is_stopped_at_the_cap_with_its_check(self):
        attempt, row = self.hang("attempt")
        self.assertEqual((attempt["gate"], attempt["timeout"], attempt["reason"]),
                         (None, "budget_cap_min", "budget_exceeded"))
        self.assertEqual(row["measured_seconds"]["attempt_gate"], 1e6)
        self.assertEqual(row["effective_seconds"], 1440 * 60)

    def test_hung_mutation_check_is_stopped_at_the_cap(self):
        attempt, row = self.hang("pr")
        self.assertEqual(attempt["gate"], "PASS")
        measured = row["measured_seconds"]
        self.assertGreater(measured["mutation"], 0)
        self.assertEqual(measured["mutation"] + measured["pr_gate"], 1e6)

    def test_hung_review_is_stopped_at_the_cap(self):
        attempt, row = self.hang("review")
        self.assertEqual(attempt["gate"], "PASS")
        self.assertEqual(row["measured_seconds"]["review"], 1e6)


class JournaledInputsTest(TicketTest):
    def test_every_attempt_journals_its_effective_budget_and_inputs(self):
        self.worker.write_text(
            fixtures.WORKER + "import subprocess, sys\n"
            "subprocess.run([sys.executable, '-m', 'factory', 'gate', '--report', '.factory/own.md'], check=True)\n"
        )
        self.write_config(extra=self.pr_check("-c", "import time; time.sleep(0.2)"))
        self.commit_config()
        self.dispatch()
        rows = self.journaled("dispatch-budget")
        # One row before each worker, then after it and after each gate and review.
        self.assertEqual([row["attempt"] for row in rows], [1] * 5 + [3] * 5)
        first, last = rows[0], rows[-1]
        self.assertEqual(
            (first["ticket"], first["floor_seconds"], first["cap_seconds"], first["effective_seconds"]),
            (7, 90 * 60, 1440 * 60, 90 * 60))
        self.assertEqual(first["measured_seconds"], dict.fromkeys(budget.INPUTS, 0))
        for name in budget.INPUTS:
            self.assertGreater(last["measured_seconds"][name], 0, name)
        self.assertGreaterEqual(last["measured_seconds"]["mutation"], 0.4)
        self.assertAlmostEqual(last["effective_seconds"], 90 * 60 + sum(last["measured_seconds"].values()))
        self.assertGreater(last["elapsed_seconds"], sum(last["measured_seconds"].values()))


class LaterPassTest(TicketTest):
    """Review rework moved to a later pass continues the ticket's clock."""

    def passes(self, cap):
        self.worker.write_text(
            fixtures.WORKER + "import subprocess\n"
            "subprocess.run(['git', 'add', 'change.txt'], check=True)\n"
            "subprocess.run(['git', 'commit', '-qm', 'done'], check=True)\n"
            "Path('.factory').mkdir(exist_ok=True)\n"
            "Path('.factory/handoff-7.md').write_text('## Still unverified\\nNone.\\n')\n"
        )
        clock = [0.0]
        original_run, original_worker = dispatch._run, dispatch.run_worker

        def run(cmd, *args, **kwargs):
            result = original_run(cmd, *args, **kwargs)
            clock[0] += 60 * (30 if cmd[4:6] == ["factory", "gate"] else 10 if str(self.reviewer) in cmd else 0)
            return result

        def worker(*args, **kwargs):
            result = original_worker(*args, **kwargs)
            clock[0] += 100 * 60
            return result

        for _ in range(2):
            self.dispatch(
                mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(dispatch, "_run", side_effect=run),
                mock.patch.object(dispatch, "run_worker", side_effect=worker),
                budget_cap_min=cap,
            )
            clock[0] += 1e6  # waiting for the next pass
        self.assertEqual([row["deferred"] for row in self.journaled("review-rework")], [True])
        rows = self.journaled("dispatch-budget")
        return next(row for row in rows[1:] if row["attempt"] == 1 and row["earlier_work_seconds"])

    def test_later_pass_keeps_measured_time_and_gets_its_own_floor(self):
        start = self.passes(cap=1440)
        self.assertEqual(start["elapsed_seconds"], 140 * 60)
        self.assertEqual(start["measured_seconds"],
                         {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 1800, "review": 600})
        self.assertEqual(start["earlier_work_seconds"], 100 * 60)
        self.assertEqual(start["effective_seconds"], (140 + 90) * 60)
        self.assertEqual(self.journaled("escalate"), [])
        self.assertEqual(len(self.journaled("approved")), 1)

    def test_cap_is_not_renewed_by_a_later_pass(self):
        start = self.passes(cap=200)
        self.assertEqual(start["effective_seconds"], 200 * 60)
        escalation, = self.journaled("escalate")
        self.assertTrue(escalation["reason"].startswith("hard wall-clock cap (200 min) exceeded;"), escalation)
        self.assertEqual(self.journaled("approved"), [])


class RecoveryTest(TicketTest):
    def test_terminal_recovery_runs_after_the_cap_expired(self):
        lease = dispatch.LeaseRefused(subprocess.CompletedProcess(["git", "push"], 1), "remote moved")
        for failure, code in (
            (lease, "lease_refused"),
            (dispatch.WorkerUnavailable("no worker"), None),
            (FileNotFoundError("omp"), None),
            (RuntimeError("unexpected"), "dispatcher_error"),
            (budget.BudgetExceeded("1440"), "budget"),
        ):
            with self.subTest(failure=type(failure).__name__):
                self.events.unlink(missing_ok=True)
                clock = [0.0]
                commands = []
                original = dispatch._run

                def run(cmd, *args, commands=commands, original=original, **kwargs):
                    commands.append((cmd, args[-1]))
                    return original(cmd, *args, **kwargs)

                def fail(*_args, clock=clock, commands=commands, failure=failure, **_kwargs):
                    clock[0] = 1e6
                    commands.clear()
                    raise failure

                raises = self.assertRaises(RuntimeError) if code == "dispatcher_error" else contextlib.nullcontext()
                with raises:
                    self.dispatch(
                        mock.patch.object(dispatch.time, "monotonic", side_effect=lambda clock=clock: clock[0]),
                        mock.patch.object(dispatch, "_run", side_effect=run),
                        mock.patch.object(dispatch, "worker_round", side_effect=fail),
                    )
                released = [cmd for cmd, _ in commands if "--remove-assignee" in cmd]
                self.assertEqual(len(released), 1, "the claim must be given back")
                self.assertEqual({timeout for _, timeout in commands}, {None}, "recovery has no time limit")
                self.assertEqual([row["code"] for row in self.journaled("escalate")], [code] if code else [])
                self.assertIsNone(budget.CURRENT.get())


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.journal = self.root / "events.jsonl"
        self.now = 0.0
        self.enterContext(mock.patch.object(budget.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(budget.time, "time", side_effect=lambda: 1e9 + self.now))

    def budget(self, floor=1, cap=100, rows=()):
        return budget.Budget(7, floor, cap, self.journal, self.record, list(rows))

    def record(self, event, **fields):
        lifecycle.append(self.journal, {"event": event, **fields})

    def gate(self, kind, *, execution="g", parent="w", stage="gate", ticket=7):
        self.record("lifecycle", stage=stage, kind=kind, execution_id=execution, parent_execution_id=parent,
                    ticket=ticket,
                    at=datetime.fromtimestamp(1e9 + self.now, UTC).isoformat())

    def test_worker_is_not_killed_for_time_its_own_gates_take(self):
        self.now = 1000.0
        allowance = self.budget()
        reads = []
        read_tail = lifecycle.read_tail

        class Process:
            def wait(_self, timeout):
                self.now += 7
                if (kind := {1028: "enter", 1147: "exit"}.get(self.now)) is not None:
                    self.gate(kind)
                    for other in ("a-worker", "z-worker"):
                        self.gate(kind, execution=other, parent=other)
                    # Rows a busy journal also holds: none is a gate of this worker.
                    self.gate(kind, execution="c", stage="gate-check")
                    self.gate("result")
                    self.record("attempt")
                    self.record("review")
                raise subprocess.TimeoutExpired("worker", timeout)

        cfg = SimpleNamespace(exit_grace=0, idle_timeout=0)
        with budget.active(allowance), allowance.worker("w"), \
                mock.patch.object(dispatch, "cfg", cfg, create=True), \
                mock.patch.object(lifecycle, "read_tail",
                                  side_effect=lambda *args: reads.append(self.now) or read_tail(*args)), \
                mock.patch.object(dispatch, "_activity", return_value=(None,) * 4):
            fired = dispatch._watch(Process(), self.root, self.root, self.root, allowance.deadline(), (None,) * 4)
            self.assertEqual(fired, "budget_min")
        self.assertEqual(self.now, 1182, "first poll past 60 s of work plus the 119 s gate")
        self.assertEqual(reads[0], 1063, "the journal is not read before the deadline")
        row = budget.latest(lifecycle.read_events(self.journal))
        self.assertEqual(row["measured_seconds"]["worker_gate"], 119)
        # A second worker adds to the first one's gates.
        with allowance.worker("w2"):
            self.gate("enter", execution="g2", parent="w2")
            self.now += 5
        self.assertEqual(allowance.measured["worker_gate"], 124)

    def test_gate_running_when_the_deadline_strikes_moves_it(self):
        allowance = self.budget()
        polls = []

        class Process:
            def wait(_self, timeout):
                self.now += 60  # exactly the deadline, again and again
                polls.append(self.now)
                if len(polls) < 4:
                    raise subprocess.TimeoutExpired("worker", timeout)

        cfg = SimpleNamespace(exit_grace=0, idle_timeout=0)
        with budget.active(allowance), allowance.worker("w"), \
                mock.patch.object(dispatch, "cfg", cfg, create=True), \
                mock.patch.object(dispatch, "_activity", return_value=(None,) * 4):
            self.gate("enter")
            self.assertIsNone(
                dispatch._watch(Process(), self.root, self.root, self.root, allowance.deadline(), (None,) * 4))
        self.assertEqual(polls, [60, 120, 180, 240])

    def test_gates_a_worker_runs_side_by_side_count_once(self):
        self.now = 500.0
        allowance = self.budget()
        with allowance.worker("w"):
            self.gate("enter", execution="a")
            self.gate("enter", execution="b")
            self.now = 540
        self.assertEqual(allowance.measured["worker_gate"], 40)

    def test_only_the_tickets_mutation_check_in_a_pr_gate_counts_as_mutation(self):
        allowance = self.budget()
        for stage in budget.INPUTS[1:]:
            # Not the interned literal: callers build the name from the gate tier.
            with self.subTest(stage=stage), budget.active(allowance), \
                    budget.measured("".join(list(stage))):
                for ticket, check, execution in ((7, "mutation", "m"), (6, "mutation", "t6"), (8, "mutation", "t8"),
                                                 (7, "lint", "l"), (7, "ruff", "r"), (None, "mutation", "n")):
                    self.record("lifecycle", stage="gate-check", kind="check", check=check, ticket=ticket,
                                execution_id=f"{stage}-{execution}", parent_execution_id="g", at="")
                    self.gate("enter", execution=f"{stage}-{execution}", stage="gate-check", ticket=ticket)
                self.now += 40
                self.gate("exit", execution=f"{stage}-m", stage="gate-check", ticket=7)
                self.now += 60
        self.assertEqual(allowance.measured, {
            "worker_gate": 0, "attempt_gate": 100, "pr_gate": 60, "mutation": 140, "review": 100})

    def test_later_pass_deadline_starts_at_the_pass_not_at_the_claim(self):
        self.now = 300.0
        allowance = self.budget(rows=[{"event": "dispatch-budget", "elapsed_seconds": 200,
                                       "measured_seconds": {"review": 50}}])
        self.assertEqual(allowance.deadline(), 360)
        self.assertEqual(allowance.effective(), 260)
        self.assertEqual(allowance.remaining(), 100 * 60 - 200)

    def test_callers_own_timeout_still_applies_and_is_measured(self):
        allowance = self.budget()
        with budget.active(allowance):
            with self.assertRaises(subprocess.TimeoutExpired), budget.measured("review", 30) as limit:
                self.assertEqual(limit, 30)
                self.now = 30
                raise subprocess.TimeoutExpired("review", 30)
            with budget.measured("review", 1e9) as limit:
                self.assertEqual(limit, 100 * 60 - 30)
        self.assertEqual(allowance.measured["review"], 30)
        with budget.measured("review", 5) as limit:
            self.assertEqual(limit, 5, "no ticket budget: the caller's timeout is unchanged")

    def test_cap_ends_exactly_at_its_last_second(self):
        allowance = self.budget(cap=2)
        self.now = 119
        self.assertEqual(allowance.remaining(), 1)
        self.now = 120
        with self.assertRaisesRegex(budget.BudgetExceeded, "^2$"):
            allowance.begin_attempt(1)
        self.assertEqual(lifecycle.read_events(self.journal), [])

    def test_stage_that_outlasts_the_cap_raises_and_is_still_recorded(self):
        allowance = self.budget(cap=2)
        with budget.active(allowance), self.assertRaises(budget.BudgetExceeded), budget.measured("attempt_gate"):
            self.now = 121
        row = budget.latest(lifecycle.read_events(self.journal))
        self.assertEqual((row["measured_seconds"]["attempt_gate"], row["elapsed_seconds"]), (121, 121))

    def test_rotated_journal_is_read_from_its_start(self):
        self.record("old", detail="x" * 200)
        offset = lifecycle.journal_size(self.journal)
        self.assertEqual(lifecycle.read_tail(self.journal, offset), [])
        self.record("new")
        self.assertEqual([row["event"] for row in lifecycle.read_tail(self.journal, offset)], ["new"])
        self.journal.write_text('{"event":"kept"}\n')
        self.assertEqual([row["event"] for row in lifecycle.read_tail(self.journal, offset)], ["kept"])
        missing = self.root / "missing.jsonl"
        self.assertEqual((lifecycle.journal_size(missing), lifecycle.read_tail(missing, 0)), (0, []))


class EscalationTextTest(TicketTest):
    def test_budget_escalations_name_the_effective_budget_not_the_floor(self):
        """A worker that overruns floor plus gate time, on the first attempt and on a bounce."""
        for reviews, bounce in ((1, False), (0, True)):
            with self.subTest(bounce=bounce):
                self.events.unlink(missing_ok=True)
                self.state.write_text(json.dumps({"reviews": reviews}))
                self.write_config(check=[sys.executable, "-c", f"raise SystemExit({int(not bounce)})"])
                self.commit_config()
                clock = [0.0]
                workers = []
                original_run, original_worker = dispatch._run, dispatch.run_worker

                def run(cmd, *args, clock=clock, original=original_run, **kwargs):
                    result = original(cmd, *args, **kwargs)
                    clock[0] += 1800 if cmd[4:6] == ["factory", "gate"] else 0
                    return result

                def worker(*args, clock=clock, workers=workers, original=original_worker, **kwargs):
                    workers.append(args)
                    if len(workers) == 1:
                        return original(*args, **kwargs)
                    clock[0] += 91 * 60
                    return 143, "budget_min"

                self.dispatch(
                    mock.patch.object(dispatch.time, "monotonic", side_effect=lambda clock=clock: clock[0]),
                    mock.patch.object(dispatch, "_run", side_effect=run),
                    mock.patch.object(dispatch, "run_worker", side_effect=worker),
                )
                escalation, = self.journaled("escalate")
                self.assertEqual(escalation["code"], "budget")
                self.assertIn("effective budget 120 min" if bounce else "wall-clock budget (120 min) exceeded",
                              escalation["reason"])


class DeadlineTest(TicketTest):
    def passes(self, *, gates_fail=0, worker_minutes=90, own_gate=0, reviews=1):
        """Workers that take `worker_minutes`, of which `own_gate` ran their own gate."""
        self.state.write_text(json.dumps({"reviews": reviews}))
        runs = self.base / "runs"
        runs.write_text("")
        self.write_config(check=[sys.executable, "-c", (
            f"from pathlib import Path; p = Path({str(runs)!r}); p.write_text(p.read_text() + 'x'); "
            f"raise SystemExit(len(p.read_text()) <= {gates_fail})")])
        self.commit_config()
        clock = [0.0]
        original = dispatch.run_worker
        workers = []

        def worker(*args, **kwargs):
            result = original(*args, **kwargs)
            workers.append(args)
            if len(workers) == 1:
                clock[0] += worker_minutes * 60
                budget.CURRENT.get().measured["worker_gate"] += own_gate * 60
            return result

        self.dispatch(
            mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(dispatch, "run_worker", side_effect=worker),
        )
        return len(workers)

    def test_a_deadline_reached_exactly_still_allows_another_attempt(self):
        self.assertEqual(self.passes(gates_fail=1), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_a_failed_gate_with_time_left_is_retried(self):
        self.assertEqual(self.passes(gates_fail=1, worker_minutes=10), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_a_deadline_reached_exactly_still_allows_a_review_bounce(self):
        self.assertEqual(self.passes(reviews=0), 2)
        self.assertEqual(self.journaled("escalate"), [])

    def test_time_a_finished_worker_spent_on_its_own_gate_does_not_expire_it(self):
        self.assertEqual(self.passes(worker_minutes=100, own_gate=20), 1)
        self.assertEqual([row["gate"] for row in self.journaled("attempt")], ["PASS"])
        self.assertEqual(len(self.journaled("approved")), 1)


class CommandTimeoutTest(unittest.TestCase):
    def test_a_timed_out_command_gets_sigterm_and_ten_seconds_before_sigkill(self):
        process = mock.MagicMock(pid=4242)
        process.__enter__.return_value = process
        process.communicate.side_effect = subprocess.TimeoutExpired("gate", 1)
        process.wait.side_effect = [subprocess.TimeoutExpired("gate", 10), 0]
        with mock.patch.object(dispatch.subprocess, "Popen", return_value=process), \
                mock.patch.object(lifecycle, "current", return_value=mock.MagicMock()), \
                self.assertRaises(subprocess.TimeoutExpired):
            dispatch.run(["gate"], timeout=1)
        calls = [call for call in process.method_calls if call[0] in {"terminate", "wait", "kill"}]
        self.assertEqual(calls, [mock.call.terminate(), mock.call.wait(timeout=10), mock.call.kill(), mock.call.wait()])


class ManagerFixTest(unittest.TestCase):
    setUp = test_manager_fix_outcomes.ManagerFixOutcomeTest.setUp
    patched = test_manager_fix_outcomes.ManagerFixOutcomeTest.patched
    events = test_manager_fix_outcomes.ManagerFixOutcomeTest.events
    prepare_fix = test_manager_fix_outcomes.ManagerFixOutcomeTest.prepare_fix

    def fix(self, labels, owned=True):
        # `gh` returns fresh strings, never the constants the code compares them with.
        issue = {**self.github.issue(), "labels": json.loads(json.dumps([{"name": label} for label in labels]))}
        with self.patched(), mock.patch.object(dispatch, "escalate") as escalate, \
                mock.patch.object(manage, "_manager_owns_ticket", side_effect=[True] + [owned] * 9):
            manage.apply_fix(9, issue, {"worker": "default", "guidance": "Repair"}, self.packet)
        self.assertIsNone(budget.CURRENT.get())
        return escalate

    def test_fix_runs_on_the_tickets_remaining_cap(self):
        reason = "hard wall-clock cap (1440 min) exceeded during manager FIX"
        self.prepare_fix()
        dispatch.record("dispatch-budget", ticket=9, attempt=1, effective_seconds=0, elapsed_seconds=1440 * 60,
                        measured_seconds={})
        escalate = self.fix([])
        escalate.assert_called_once_with(9, reason, None, code="budget")
        self.fix([], owned=False).assert_not_called()
        cause = str(uuid.uuid4())
        with mock.patch.object(dispatch, "_latest_decision_id", return_value=cause):
            self.fix([config.LABEL_HUMAN]).assert_not_called()
        receipt = self.events("decision")[-1]
        self.assertEqual(receipt["causes"], [{"decision_id": cause, "relation": "follows"}])
        self.assertEqual(receipt["options"],
                         [{"option": "FIX_FAILED", "eligible": True, "reason": f"budget: {reason}"}])
        self.assertEqual((receipt["chosen"], receipt["rationale"]), ("FIX_FAILED", f"budget: {reason}"))
        self.assertEqual(self.events("attempt"), [])

    def test_fix_attempt_journals_its_budget(self):
        self.prepare_fix()
        self.cfg.budget_min = 30
        with mock.patch.object(dispatch, "pr_gate_and_review", return_value=("REVISE", "no", False)):
            self.fix([])
        rows = self.events("dispatch-budget")
        self.assertEqual({row["floor_seconds"] for row in rows}, {1800})
        self.assertGreater(rows[-1]["measured_seconds"]["attempt_gate"], 0)


class GateTerminationTest(unittest.TestCase):
    def test_sigterm_kills_the_running_command_and_unwinds(self):
        for run in (
            lambda: gate.timed(["check"]),
            lambda: gate._provision_trusted_uv_environment("uv", [], Path(self.root), Path(self.root) / "venv"),
        ):
            self.root = self.enterContext(tempfile.TemporaryDirectory())
            process = mock.Mock(pid=4242)
            process.communicate.side_effect = lambda *_, **__: gate._terminated(signal.SIGTERM, None)
            with self.subTest(run=run), mock.patch.object(gate.subprocess, "Popen", return_value=process), \
                    mock.patch.object(gate.os, "killpg", side_effect=ProcessLookupError) as killpg, \
                    self.assertRaises(SystemExit) as stopped:
                run()
            self.assertEqual(stopped.exception.code, 143)
            killpg.assert_called_once_with(4242, signal.SIGKILL)
            process.wait.assert_called_once_with()

    def test_gate_restores_the_callers_sigterm_handler(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        seen = []
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(gate.config, "load", return_value=config.Config(root, "acme/widgets")), \
                mock.patch.object(gate, "execute",
                                  side_effect=lambda *_: seen.append(signal.getsignal(signal.SIGTERM)) or 0):
            with mock.patch.dict(os.environ, {budget.STOP_GATE_ENV: "1"}):
                self.assertEqual(gate.main([]), 0)
                self.assertNotIn(budget.STOP_GATE_ENV, os.environ, "a check's own gates must not inherit it")
            self.assertIs(signal.getsignal(signal.SIGTERM), before)
            self.assertEqual(gate.main([]), 0)
        self.assertEqual(seen, [gate._terminated, before])
        self.assertIs(signal.getsignal(signal.SIGTERM), before)


class ConfigurationTest(unittest.TestCase):
    load = test_host_config.HostDispatchCapTest.load
    doctor_rows = test_host_config.HostDispatchCapTest.doctor_rows

    def config(self, settings):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        return self.load(root, {}, '[repo]\nslug = "acme/widgets"\n[dispatch]\n' + settings)

    def test_floor_and_cap(self):
        for text, expected in (("", (90, 1440)), ("budget_min = 1440\n", (1440, 1440)),
                               ("budget_min = 1\nbudget_cap_min = 1\n", (1, 1))):
            with self.subTest(text=text):
                cfg = self.config(text)
                self.assertEqual((cfg.budget_min, cfg.budget_cap_min), expected)
                self.assertEqual(config.unknown_keys(cfg.raw_repo), [])
        for value in ("0", "-1", "1.5", "true", '"90"'):
            with self.subTest(value=value), self.assertRaisesRegex(
                    config.ConfigError, "dispatch.budget_cap_min must be a positive integer$"):
                self.config(f"budget_cap_min = {value}\n")
        with self.assertRaisesRegex(config.ConfigError, r"budget_min \(1441\) must not exceed .*budget_cap_min \(1440\)"):
            self.config("budget_min = 1441\n")

    def test_doctor_shows_the_effective_budget_and_the_cap(self):
        cfg = self.config("budget_min = 300\nbudget_cap_min = 2000\n")
        row = self.doctor_rows(cfg, {})["dispatch budget"]
        self.assertEqual(row["status"], "INFO")
        self.assertEqual(row["detail"], "effective 300 min, no attempt measured yet; "
                         "floor 300 min (budget_min); hard cap 2000 min (budget_cap_min)")
        for effective in (60, 372.44 * 60):
            lifecycle.append(cfg.factory / "events.jsonl", {
                "event": "dispatch-budget", "ticket": 7, "attempt": 2, "effective_seconds": effective,
                "earlier_work_seconds": 120,
                "measured_seconds": {**dict.fromkeys(budget.INPUTS, 0), "attempt_gate": 1740, "mutation": 2604},
            })
        self.assertEqual(
            self.doctor_rows(cfg, {})["dispatch budget"]["detail"],
            "effective 372.4 min for #7 attempt 2 (measured min: worker_gate 0, attempt_gate 29, pr_gate 0, "
            "mutation 43.4, review 0; earlier passes' work 2); "
            "floor 300 min (budget_min); hard cap 2000 min (budget_cap_min)")
        lifecycle.append(cfg.factory / "events.jsonl", {
            "event": "dispatch-budget", "ticket": 8, "attempt": None, "effective_seconds": 60,
            "earlier_work_seconds": 0, "measured_seconds": dict.fromkeys(budget.INPUTS, 0),
        })
        self.assertIn("min for #8 (measured", self.doctor_rows(cfg, {})["dispatch budget"]["detail"])

    def test_command_line_floor_is_checked_once_against_the_cap(self):
        cfg = config.Config(Path("/nonexistent"), "acme/widgets")
        for minutes, code in ((1441, 2), (1440, None), (1439, None)):
            with self.subTest(minutes=minutes), mock.patch.object(dispatch.config, "load", return_value=cfg), \
                    mock.patch.object(dispatch, "configure"), \
                    mock.patch.object(dispatch, "cfg", cfg, create=True), \
                    mock.patch.object(dispatch, "github_preflight", return_value=75) as preflight, \
                    contextlib.redirect_stderr(io.StringIO()):
                argv = ["--dry-run", "--ticket", "7", "--budget-min", str(minutes)]
                if code is None:
                    self.assertEqual(dispatch.main(argv), 75)
                    continue
                with self.assertRaises(SystemExit) as stopped:
                    dispatch.main(argv)
                self.assertEqual(stopped.exception.code, code)
                preflight.assert_not_called()

    def test_settings_refuse_a_floor_above_the_cap_without_writing(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(test_settings.isolated_xdg(base))
        repo = test_settings.make_repo(base, "[dispatch]\nbudget_cap_min = 180\n")
        revision = settings.snapshot(repo)["revision"]
        refused = settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 181}})
        self.assertEqual(refused, {
            "ok": False, "error": "dispatch.budget_min must be at most 180 (dispatch.budget_cap_min)",
            "errors": {"dispatch.budget_min": "must be at most 180 (dispatch.budget_cap_min)"},
        })
        self.assertEqual(config.load(repo).budget_min, 90)
        self.assertTrue(settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 180}})["ok"])
        self.assertEqual(config.load(repo).budget_min, 180)
        revision = settings.snapshot(repo)["revision"]
        self.assertTrue(settings.save(repo, {"revision": revision, "changes": {"dispatch.budget_min": 179}})["ok"])


if __name__ == "__main__":
    unittest.main()
