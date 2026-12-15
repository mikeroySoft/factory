"""Journal stall warnings must not depend on journal writes or wall-clock sleeps."""
import contextlib
import fcntl
import functools
import io
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from factory import journal_alarm, lifecycle


class _Idle(Exception):
    pass


class JournalStallTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.monitor = journal_alarm._Watchdog()
        self.output = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(journal_alarm, "_watchdog", self.monitor))
        self.stack.enter_context(mock.patch.object(journal_alarm, "monotonic", lambda: self.now))
        self.stack.enter_context(mock.patch.object(journal_alarm.time, "monotonic", lambda: self.now))
        self.stack.enter_context(mock.patch.object(journal_alarm.threading.Thread, "start"))
        self.stack.enter_context(contextlib.redirect_stderr(self.output))
        self.path = Path("/unavailable/events.jsonl")

    def poll(self):
        # Drive the real watchdog until it would sleep, using only a virtual clock.
        with mock.patch.object(self.monitor._condition, "wait", side_effect=_Idle), \
                self.assertRaises(_Idle):
            self.monitor._run()

    def test_waiting_lock_warns_after_five_minutes_without_using_journal(self):
        with journal_alarm.watch_lock(self.path):
            self.now = 299
            self.poll()
            self.assertEqual(self.output.getvalue(), "")
            self.now = 301
            self.poll()
            warning = self.output.getvalue()
            self.assertIn("journal lock stalled", warning)
            self.assertIn("waiting", warning)
            self.assertIn(str(self.path), warning)
            self.assertIn("301s", warning)
            self.assertIn("pid=", warning)
            self.now = 900
            self.poll()
            self.assertEqual(self.output.getvalue(), warning)

    def test_held_lock_warns_on_its_own_deadline(self):
        with journal_alarm.watch_lock(self.path) as watch:
            self.now = 290
            watch.acquired()
            self.now = 301
            self.poll()
            self.assertEqual(self.output.getvalue(), "")
            self.now = 591
            self.poll()
            warning = self.output.getvalue()
            self.assertIn("held", warning)
            self.assertIn("301s", warning)
            self.assertNotIn("waiting", warning)

    def test_acquiring_a_warned_wait_still_alarms_for_a_stalled_holder(self):
        with journal_alarm.watch_lock(self.path, threshold=60) as watch:
            self.now = 61
            self.poll()
            watch.acquired()
            self.now = 122
            self.poll()
        warnings = self.output.getvalue().splitlines()
        self.assertEqual(len(warnings), 2)
        self.assertIn("waiting", warnings[0])
        self.assertIn("held", warnings[1])

    def test_normal_completion_cancels_waiting_and_held_alarms(self):
        with journal_alarm.watch_lock(self.path):
            self.now = 1
        with journal_alarm.watch_lock(self.path) as watch:
            watch.acquired()
            self.now = 2
        self.now = 1000
        self.poll()
        self.assertEqual(self.output.getvalue(), "")

    def test_failure_cancels_alarm_without_swallowing_exception(self):
        with self.assertRaisesRegex(OSError, "flock failed"), journal_alarm.watch_lock(self.path):
            raise OSError("flock failed")
        self.now = 1000
        self.poll()
        self.assertEqual(self.output.getvalue(), "")


class _AlarmOutput(io.StringIO):
    def __init__(self):
        super().__init__()
        self.alarm = threading.Event()

    def write(self, text):
        count = super().write(text)
        if "journal lock stalled" in text:
            self.alarm.set()
        return count


class JournalStallIntegrationTest(unittest.TestCase):
    def test_blocked_append_warns_without_acquiring_or_releasing_the_lock(self):
        output = _AlarmOutput()
        errors = []
        watch_lock = functools.partial(journal_alarm.watch_lock, threshold=0.01)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            with path.open("a+b") as owner, contextlib.redirect_stderr(output), \
                 mock.patch.object(journal_alarm, "watch_lock", watch_lock):
                fcntl.flock(owner, fcntl.LOCK_EX)

                def append():
                    try:
                        lifecycle.append(path, {"event": "probe"})
                    except Exception as exc:  # noqa: BLE001 — relay thread failures to the test
                        errors.append(exc)

                waiter = threading.Thread(target=append, daemon=True)
                waiter.start()
                try:
                    self.assertTrue(output.alarm.wait(2), "blocked append produced no alarm")
                    self.assertTrue(waiter.is_alive(), "alarm must not bypass the owner's lock")
                    self.assertIn("phase=waiting", output.getvalue())
                finally:
                    fcntl.flock(owner, fcntl.LOCK_UN)
                    waiter.join(2)
                self.assertFalse(waiter.is_alive())
                self.assertEqual(errors, [])
            self.assertEqual(lifecycle.read_events(path), [{"event": "probe"}])

    def test_held_snapshot_warns_before_the_snapshot_finishes(self):
        output = _AlarmOutput()
        watch_lock = functools.partial(journal_alarm.watch_lock, threshold=0.01)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(output), \
             mock.patch.object(journal_alarm, "watch_lock", watch_lock):
            path = Path(tmp) / "events.jsonl"
            with lifecycle.journal_snapshot(path):
                self.assertTrue(output.alarm.wait(2), "held snapshot produced no alarm")
                self.assertIn("phase=held", output.getvalue())
                self.assertIn(str(path), output.getvalue())

    def test_fork_replaces_inherited_watchdog_even_when_its_condition_is_locked(self):
        # Isolate the actual fork and its daemon threads from the test runner.
        result = subprocess.run(
            [sys.executable, "-c", """
import contextlib
import io
import os
import signal
import threading
import traceback
from factory import journal_alarm

scope = journal_alarm.watch_lock("parent")
inherited = scope.__enter__()
monitor = journal_alarm._watchdog
ready, release = threading.Event(), threading.Event()

def hold_condition():
    with monitor._condition:
        ready.set()
        release.wait()

owner = threading.Thread(target=hold_condition)
owner.start()
assert ready.wait(2)
pid = os.fork()
if pid == 0:
    signal.alarm(3)
    try:
        inherited.acquired()
        scope.__exit__(None, None, None)
        alarm = threading.Event()
        class Output(io.StringIO):
            def write(self, text):
                count = super().write(text)
                if "journal lock stalled" in text:
                    alarm.set()
                return count
        output = Output()
        with contextlib.redirect_stderr(output):
            with journal_alarm.watch_lock("child", threshold=0):
                assert alarm.wait(2), "child watchdog never warned"
                assert "path='child'" in output.getvalue()
                assert "path='parent'" not in output.getvalue()
        os._exit(0)
    except BaseException:
        traceback.print_exc()
        os._exit(1)
release.set()
owner.join(2)
scope.__exit__(None, None, None)
_, status = os.waitpid(pid, 0)
assert os.waitstatus_to_exitcode(status) == 0, status
"""],
            capture_output=True, text=True, timeout=8, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
