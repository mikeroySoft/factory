"""Real gate contention and interruption, confined to disposable repositories/locks."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import lifecycle

try:
    from interrupts import LAUNCHER_MODES, deliverable_sigint, detached_launcher_sigint
except ImportError:  # full-suite discovery imports tests as a package
    from tests.interrupts import LAUNCHER_MODES, deliverable_sigint, detached_launcher_sigint
try:
    from lock_attribution import (
        assert_unattributed_hold,
        flock_blocked,
        lock_holders_attributable,
    )
except ImportError:  # full-suite discovery imports tests as a package
    from tests.lock_attribution import (
        assert_unattributed_hold,
        flock_blocked,
        lock_holders_attributable,
    )

CHECK = '''import os, sys, time
from pathlib import Path
control = Path(os.environ["GATE_CONTROL"])
step = sys.argv[1]
ready = control / (step + ".ready")
ready.with_suffix(".tmp").write_text(str(os.getpid()))
ready.with_suffix(".tmp").replace(ready)
deadline = time.monotonic() + 30
while not (control / (step + ".go")).exists():
    if time.monotonic() >= deadline:
        raise SystemExit("disposable check control timed out")
    time.sleep(0.01)
(control / (step + ".done")).touch()
print(step + " output")
raise SystemExit(int(os.environ.get("GATE_FAILURE", "0")) if step == "exclusive" else 0)
'''

# A raw (helper-less) gate under a hostile launcher must still not have emitted
# exit this long after SIGINT: GateResourcesTest.wait_timeout, the bound within
# which the positive control (test_uninstrumented_holder_..., via event(..., "exit"))
# must see the helper-spawned gate's exit.
UNDELIVERED_WINDOW = 60
# The disposable holder must outlive that window, or its own safety timeout
# would release the lock and let the raw gate finish for an unrelated reason.
HOLDER_TIMEOUT = UNDELIVERED_WINDOW * 2


def runner_sigint() -> tuple[object, bool]:
    return (signal.getsignal(signal.SIGINT),
            signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set()))


HOLDER = '''import fcntl, select, sys
from pathlib import Path
with open(sys.argv[1], "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path(sys.argv[2]).touch()
    if not select.select([sys.stdin], [], [], float(sys.argv[3]))[0]:
        raise SystemExit("disposable holder control timed out")
    sys.stdin.readline()
    fcntl.flock(lock, fcntl.LOCK_UN)
'''


class GateResourcesTest(unittest.TestCase):
    wait_timeout = UNDELIVERED_WINDOW

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.environment = patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop(lifecycle.CONTEXT_ENV, None)
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.lock = self.base / "exclusive.lock"
        self.events = self.repo / ".factory" / "events.jsonl"
        self.check = self.base / "check.py"
        self.check.write_text(CHECK)
        self.env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                    "XDG_CONFIG_HOME": str(self.base / "config"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        self.env["TMPDIR"] = str(self.base)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo,
                       env=self.env, check=True, capture_output=True, timeout=10)
        checks = "".join(
            '[[gate.check]]\nname = ' + json.dumps(name) + '\nrun = '
            + json.dumps([sys.executable, str(self.check), name])
            + '\nexclusive = ' + str(name == "exclusive").lower() + '\n'
            for name in ("exclusive", "later")
        )
        (self.repo / ".factory.toml").write_text(
            '[repo]\nslug = "local/gate-resources"\n[leak_scan]\npattern = ""\n'
            '[gate]\ntimeout = 30\nlock = ' + json.dumps(str(self.lock)) + '\n' + checks
        )

    def pid_of(self, row: dict) -> int:
        """A journal row's process pid; a row without process identity fails clearly."""
        process = row.get("process")
        self.assertIsInstance(process, dict,
                              f"{row.get('kind')} row has no process identity: {row!r}")
        return process["pid"]

    def test_row_without_process_fails_clearly(self) -> None:
        for row in ({"kind": "exit", "process": None}, {"kind": "exit"}):
            with self.subTest(row=row), \
                    self.assertRaisesRegex(self.failureException, "exit row has no process identity"):
                self.pid_of(row)
        self.assertEqual(self.pid_of({"kind": "exit", "process": {"pid": 7}}), 7)

    def rows(self) -> list[dict]:
        return lifecycle.read_events(self.events)

    def until(self, predicate, message: str):
        deadline = time.monotonic() + self.wait_timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.01)
        self.fail(message)

    def stop(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=self.wait_timeout)
        # gate.timed starts each check in its own session; do not leave it behind.
        children = [row["child_process"] for row in self.rows()
                    if row.get("kind") == "child_start" and self.pid_of(row) == proc.pid]
        for child in children:
            if lifecycle._process_state(child) == "alive":
                try:
                    os.killpg(child["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if proc.stdout is not None and not proc.stdout.closed:
            proc.communicate(timeout=self.wait_timeout)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def gate(self, label: str, failure: int = 0, *, deliverable: bool = True):
        control = self.base / label
        control.mkdir()
        # The gate inherits SIGINT from this runner; the interrupt tests need it
        # deliverable, but only the spawn is changed. ``deliverable=False`` is the
        # raw negative control.
        with deliverable_sigint() if deliverable else contextlib.nullcontext():
            proc = subprocess.Popen(
                [sys.executable, "-m", "factory", "gate", "--skip", "conflict-markers",
                 "--report", str(control / "report.md")], cwd=self.repo,
                env={**self.env, "GATE_CONTROL": str(control), "GATE_FAILURE": str(failure)},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
        self.addCleanup(self.stop, proc)
        return proc, control

    def external_holder(self):
        ready = self.base / "external.ready"
        ready.unlink(missing_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.lock), str(ready),
                                 str(HOLDER_TIMEOUT)],
                                env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, proc)
        self.until(ready.exists, "uninstrumented process did not acquire disposable lock")
        return proc

    def event(self, proc: subprocess.Popen, kind: str):
        return self.until(lambda: next((row for row in self.rows()
                          if row.get("stage") == "gate" and row.get("kind") == kind
                          and self.pid_of(row) == proc.pid), None),
                          f"gate {proc.pid} did not emit {kind}")

    def resource(self):
        observations = lifecycle.resources(self.events, paths=[(self.lock, "host")])
        self.assertEqual(len(observations), 1)
        return observations[0]

    def finish(self, proc: subprocess.Popen, control: Path, expected: int = 0) -> None:
        for step in ("exclusive", "later"):
            (control / (step + ".go")).touch()
        out, _ = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, expected, out)
        report = (control / "report.md").read_text()
        self.assertIn("- exclusive: " + ("FAIL" if expected else "PASS"), report)
        self.assertIn("- later: PASS", report)
        if expected:
            self.assertIn("exclusive output", report)
        terminal = self.event(proc, "exit")
        self.assertEqual(terminal["outcome"], "product_feedback" if expected else "completed")

    def test_requests_are_not_owners_and_lock_outlives_exclusive_check(self) -> None:
        attributed = lock_holders_attributable()
        first, a = self.gate("first")
        self.until((a / "exclusive.ready").exists, "first exclusive check did not start")
        acquired = self.event(first, "lock_acquired")
        held = self.resource()
        if attributed:
            self.assertEqual((held["state"], held["ownership"]), ("held", "confirmed"))
            self.assertEqual(held["owner"]["execution_id"], acquired["execution_id"])
        else:
            assert_unattributed_hold(self, held)
        self.assertTrue(flock_blocked(self.lock))

        second, b = self.gate("second", failure=3)
        self.assertNotEqual(second.pid, first.pid)
        requested = self.event(second, "resource_requested")
        waiting = self.event(second, "wait")
        self.assertNotEqual(requested["execution_id"], acquired["execution_id"])
        self.assertEqual((waiting["wait"]["reason"], waiting["wait"]["mode"]),
                         ("exclusive_resource", "blocking"))
        self.assertEqual(requested["resource"]["id"], acquired["resource"]["id"])
        self.assertEqual(waiting["wait"]["resource"]["id"], acquired["resource"]["id"])
        held = self.resource()
        if attributed:
            self.assertEqual(held["owner"]["execution_id"], acquired["execution_id"])
        else:
            assert_unattributed_hold(self, held)
        self.assertTrue(flock_blocked(self.lock))
        self.assertEqual([row["execution_id"] for row in held["requests"]], [requested["execution_id"]])
        self.assertTrue(held["requests"][0]["blocking"])
        state = next(row for row in lifecycle.observe(self.events)
                     if row["execution_id"] == requested["execution_id"])
        self.assertEqual(state["state"], "active")
        self.assertEqual(state["wait"]["reason"], "exclusive_resource")
        self.assertFalse((b / "exclusive.ready").exists())

        (a / "exclusive.go").touch()
        self.until((a / "later.ready").exists, "later ordinary check did not start")
        self.assertFalse((b / "exclusive.ready").exists())
        if attributed:
            self.assertEqual(self.resource()["owner"]["execution_id"], acquired["execution_id"])
        else:
            assert_unattributed_hold(self, self.resource())
        # The real lock, not only the journal, outlives the exclusive check.
        self.assertTrue(flock_blocked(self.lock))
        self.assertFalse((b / "exclusive.ready").exists())
        self.finish(first, a)
        self.until((b / "exclusive.ready").exists, "second gate did not acquire after unlock")
        next_acquired = self.event(second, "lock_acquired")
        released = self.event(first, "lock_released")
        self.assertEqual(released["acquisition_id"], acquired["acquisition_id"])
        self.assertNotEqual(next_acquired["acquisition_id"], acquired["acquisition_id"])
        rows = self.rows()
        # Removed as true by construction: acquired < requested (the second gate is
        # spawned only after acquired was read) and requested < released (release is
        # triggered only after requested was read). The real facts are held["requests"]
        # naming requested while flock_blocked, and released.acquisition_id above.
        # later_exit < next_acquired is kept: it orders two processes' independently
        # written rows and fails if the gate unlocks before its later check exits.
        later_exit = next(row for row in rows if row.get("stage") == "gate-check"
                          and row["kind"] == "exit" and self.pid_of(row) == first.pid
                          and any(event.get("check") == "later" and event["execution_id"] == row["execution_id"]
                                  for event in rows))
        self.assertLess(rows.index(later_exit), rows.index(next_acquired))
        ended_wait = self.event(second, "wait_end")
        self.assertGreater(ended_wait["sequence"], next_acquired["sequence"])
        self.assertEqual(next_acquired["execution_id"], requested["execution_id"])
        self.assertEqual(next_acquired["resource"]["id"], acquired["resource"]["id"])
        for _ in range(2):
            held = self.resource()
            self.assertEqual(held["resource"]["id"], acquired["resource"]["id"])
            if attributed:
                self.assertEqual(held["owner"]["execution_id"], next_acquired["execution_id"])
            else:
                assert_unattributed_hold(self, held)
            self.assertEqual(held["requests"], [])
        self.assertTrue(flock_blocked(self.lock))
        self.finish(second, b, expected=1)
        free = self.resource()
        self.assertEqual((free["state"], free["ownership"], free["owner"]), ("free", "none", None))
        self.assertFalse(flock_blocked(self.lock))

    def test_uninstrumented_holder_and_killed_requester_remain_distinct(self) -> None:
        holder = self.external_holder()
        held = self.resource()
        self.assertEqual((held["state"], held["ownership"], held["owner"]), ("held", "unknown", None))
        requester, control = self.gate("requester")
        wait = self.event(requester, "wait")
        held = self.resource()
        self.assertEqual(held["resource"]["id"], wait["wait"]["resource"]["id"])
        self.assertEqual(held["ownership"], "unknown")
        self.assertEqual(held["requests"][0]["execution_id"], wait["execution_id"])
        requester.kill()
        requester.wait(timeout=self.wait_timeout)
        states = lifecycle.observe(self.events)
        stopped = next(row for row in states if row["execution_id"] == wait["execution_id"])
        self.assertEqual(stopped["state"], "unknown")  # pre-check git children may have detached descendants
        self.assertIsNone(stopped["wait"])
        self.assertFalse((control / "exclusive.ready").exists())
        held = self.resource()
        self.assertEqual((held["state"], held["ownership"], held["owner"]), ("held", "unknown", None))
        self.assertEqual(held["requests"], [])
        before = self.rows()
        lifecycle.observe(self.events)
        self.resource()
        self.assertEqual(self.rows(), before)
        self.assertFalse(any(row.get("execution_id") == wait["execution_id"]
                             and row.get("kind") in {"lock_acquired", "lock_released"} for row in before))
        interrupted, _ = self.gate("interrupted-requester")
        interrupted_wait = self.event(interrupted, "wait")
        interrupted.send_signal(signal.SIGINT)
        self.event(interrupted, "exit")
        self.until(lambda: interrupted.poll() is not None,
                   "interrupted requester did not terminate after exit event")
        interrupted.communicate(timeout=self.wait_timeout)
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertFalse(any(row.get("execution_id") == interrupted_wait["execution_id"]
                             and row.get("kind") in {"lock_acquired", "lock_released"} for row in self.rows()))
        self.assertEqual(self.resource()["ownership"], "unknown")
        self.assertEqual(self.resource()["requests"], [])
        holder.stdin.write("release\n")
        holder.stdin.flush()
        self.assertEqual(holder.wait(timeout=self.wait_timeout), 0)
        self.assertEqual(self.resource()["state"], "free")

    def test_dead_holder_is_not_carried_into_external_or_new_gate_ownership(self) -> None:
        attributed = lock_holders_attributable()
        first, a = self.gate("killed-holder")
        self.until((a / "exclusive.ready").exists, "holding gate check did not start")
        acquired = self.event(first, "lock_acquired")
        if attributed:
            self.assertEqual(self.resource()["owner"]["execution_id"], acquired["execution_id"])
        else:
            assert_unattributed_hold(self, self.resource())
        self.assertTrue(flock_blocked(self.lock))
        self.stop(first)
        state = self.until(lambda: next((row for row in lifecycle.observe(self.events)
                           if row["execution_id"] == acquired["execution_id"] and row["state"] != "active"), None),
                           "dead gate and check remained stage-active")
        self.assertEqual(state["state"], "unknown")  # F01 cannot prove absence of scrubbed descendants.
        free = self.resource()
        self.assertEqual((free["state"], free["ownership"], free["owner"]), ("free", "none", None))
        self.assertFalse(flock_blocked(self.lock))
        holder = self.external_holder()
        self.assertNotEqual(holder.pid, first.pid)
        self.assertTrue(flock_blocked(self.lock))
        held = self.resource()
        self.assertEqual((held["state"], held["ownership"], held["owner"]), ("held", "unknown", None))
        if not attributed:
            assert_unattributed_hold(self, held)
        self.assertEqual(held["resource"]["id"], acquired["resource"]["id"])
        holder.stdin.write("release\n")
        holder.stdin.flush()
        self.assertEqual(holder.wait(timeout=self.wait_timeout), 0)
        self.assertFalse(flock_blocked(self.lock))
        second, b = self.gate("replacement")
        self.assertNotIn(second.pid, {first.pid, holder.pid})
        self.until((b / "exclusive.ready").exists, "replacement gate did not acquire")
        replacement = self.event(second, "lock_acquired")
        requested = self.event(second, "resource_requested")
        self.assertNotEqual(replacement["execution_id"], acquired["execution_id"])
        self.assertNotEqual(replacement["acquisition_id"], acquired["acquisition_id"])
        self.assertEqual(requested["execution_id"], replacement["execution_id"])
        rows = self.rows()
        # acquired < requested was true by construction (the replacement gate is
        # spawned after the first was stopped) and is removed; distinct execution and
        # acquisition ids above are the real check. The replacement's own
        # request < acquisition is the product's order and is kept.
        self.assertLess(rows.index(requested), rows.index(replacement))
        self.assertFalse(any(self.pid_of(row) == holder.pid for row in rows))
        self.assertTrue(flock_blocked(self.lock))
        for _ in range(2):
            held = self.resource()
            if attributed:
                self.assertEqual(held["owner"]["execution_id"], replacement["execution_id"])
            else:
                assert_unattributed_hold(self, held)
            self.assertEqual(held["resource"]["id"], acquired["resource"]["id"])
        self.assertFalse(any(row.get("execution_id") == acquired["execution_id"]
                             and row.get("kind") == "lock_released" for row in self.rows()))
        self.finish(second, b)
        self.assertFalse(flock_blocked(self.lock))

    def test_interrupted_requester_that_never_exits_hits_deadline(self) -> None:
        self.external_holder()
        requester, _ = self.gate("hung-requester")
        self.event(requester, "wait")
        requester.send_signal(signal.SIGSTOP)
        os.waitpid(requester.pid, os.WUNTRACED)
        try:
            requester.send_signal(signal.SIGINT)
            with patch.object(self, "wait_timeout", 0.1), \
                    self.assertRaisesRegex(self.failureException, "did not emit exit"):
                self.event(requester, "exit")
            self.assertIsNone(requester.poll())
        finally:
            requester.send_signal(signal.SIGCONT)

    def test_interrupted_requester_exit_tolerates_cpu_load(self) -> None:
        # Deterministically deschedule shutdown. The short communicate deadline
        # tests pipe draining only after bounded process termination is observed.
        communicate = subprocess.Popen.communicate
        send_signal = subprocess.Popen.send_signal
        paused = []

        def delayed_interrupt(proc, sig):
            if sig == signal.SIGINT:
                send_signal(proc, signal.SIGSTOP)
                os.waitpid(proc.pid, os.WUNTRACED)
                send_signal(proc, sig)
                resume = threading.Timer(0.2, send_signal, (proc, signal.SIGCONT))
                paused.append((proc, resume))
                resume.start()
            else:
                send_signal(proc, sig)

        def short_deadline(proc, input=None, timeout=None):
            return communicate(proc, input=input,
                               timeout=None if timeout is None else timeout / 100)

        try:
            with patch.object(subprocess.Popen, "send_signal", delayed_interrupt), \
                    patch.object(subprocess.Popen, "communicate", short_deadline):
                self.test_uninstrumented_holder_and_killed_requester_remain_distinct()
        finally:
            for proc, resume in paused:
                resume.cancel()
                resume.join()
                send_signal(proc, signal.SIGCONT)

    def test_interrupted_requester_exit_with_parallel_gate(self) -> None:
        other = GateResourcesTest()
        other.setUp()
        self.addCleanup(other.doCleanups)
        parallel, control = other.gate("parallel")
        other.until((control / "exclusive.ready").exists, "parallel gate did not start")
        startup = self.base / "startup"
        startup.mkdir()
        (startup / "sitecustomize.py").write_text(
            "import atexit, os, time\n"
            "if os.environ.get('GATE_CONTROL', '').endswith('/interrupted-requester'):\n"
            "    atexit.register(time.sleep, 1)\n"
        )
        self.env["PYTHONPATH"] = str(startup) + os.pathsep + self.env["PYTHONPATH"]
        self.test_interrupted_requester_exit_tolerates_cpu_load()
        self.assertIsNone(parallel.poll())
        other.finish(parallel, control)

    def test_interrupted_requester_exits_under_detached_launcher_sigint(self) -> None:
        # A detached launcher can hand the suite SIGINT ignored and blocked; the
        # interrupted gate must still receive the test's SIGINT and emit exit.
        self.enterContext(detached_launcher_sigint())
        self.test_uninstrumented_holder_and_killed_requester_remain_distinct()

    def test_interrupted_requester_exits_under_blocked_only_launcher_sigint(self) -> None:
        self.enterContext(detached_launcher_sigint("blocked"))
        self.test_uninstrumented_holder_and_killed_requester_remain_distinct()

    def test_interrupted_requester_exits_under_ignored_only_launcher_sigint(self) -> None:
        self.enterContext(detached_launcher_sigint("ignored"))
        self.test_uninstrumented_holder_and_killed_requester_remain_distinct()

    def test_deliverable_sigint_covers_only_the_gate_spawn(self) -> None:
        for mode in LAUNCHER_MODES:
            with self.subTest(mode), detached_launcher_sigint(mode):
                hostile = runner_sigint()
                self.gate("scope-" + mode)
                self.assertEqual(runner_sigint(), hostile)
                with patch.object(subprocess, "Popen", side_effect=OSError("spawn refused")), \
                        self.assertRaisesRegex(OSError, "spawn refused"):
                    self.gate("spawn-failure-" + mode)
                self.assertEqual(runner_sigint(), hostile)

    def assert_raw_interrupt_is_not_delivered(self, mode: str) -> None:
        # Negative control: the same interrupted requester, spawned without the
        # helper under the hostile launcher, never sees SIGINT and keeps waiting.
        holder = self.external_holder()
        with detached_launcher_sigint(mode):
            raw, _ = self.gate("raw-requester", deliverable=False)
        wait = self.event(raw, "wait")
        raw.send_signal(signal.SIGINT)
        with patch.object(self, "wait_timeout", UNDELIVERED_WINDOW), \
                self.assertRaisesRegex(self.failureException, "did not emit exit"):
            self.event(raw, "exit")
        self.assertIsNone(raw.poll())
        self.assertIsNone(holder.poll())
        self.assertTrue(flock_blocked(self.lock))
        self.assertFalse(any(row.get("execution_id") == wait["execution_id"]
                             and row.get("kind") in {"lock_acquired", "wait_end", "exit"} for row in self.rows()))

    def test_raw_interrupt_is_not_delivered_under_detached_launcher_sigint(self) -> None:
        self.assert_raw_interrupt_is_not_delivered("both")

    def test_raw_interrupt_is_not_delivered_under_blocked_only_launcher_sigint(self) -> None:
        self.assert_raw_interrupt_is_not_delivered("blocked")

    def test_raw_interrupt_is_not_delivered_under_ignored_only_launcher_sigint(self) -> None:
        self.assert_raw_interrupt_is_not_delivered("ignored")


if __name__ == "__main__":
    unittest.main()
