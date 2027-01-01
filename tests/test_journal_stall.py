"""Journal stall warnings must not depend on journal writes or wall-clock sleeps."""
import contextlib
import fcntl
import functools
import io
import signal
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


    def test_inherited_watch_does_not_touch_parent_condition(self):
        with journal_alarm.watch_lock(self.path) as watch:
            for pid in (self.monitor._pid + 1, self.monitor._pid - 1):
                with self.subTest(pid=pid), \
                        mock.patch.object(journal_alarm.os, "getpid", return_value=pid), \
                        mock.patch.object(self.monitor, "_condition", spec=[]) as condition:
                    watch.acquired()
                    self.monitor.stop(watch)
                    self.assertEqual(condition.mock_calls, [])
            self.assertIn(watch, self.monitor._active)
            self.assertEqual(watch.phase, "waiting")

    def test_start_failure_does_not_fail_append_and_can_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            for error in (RuntimeError("thread unavailable"), OSError("thread unavailable")):
                with self.subTest(error=error), \
                        mock.patch.object(threading.Thread, "start", side_effect=error):
                    lifecycle.append(path, {"event": "probe"})
                    self.assertIsNone(self.monitor._thread)
                    self.assertFalse(self.monitor._active)
            with journal_alarm.watch_lock(path):
                self.now = 301
                self.poll()
                self.assertIn("journal lock stalled", self.output.getvalue())
            self.assertEqual(lifecycle.read_events(path), [{"event": "probe"}] * 2)

    def test_stderr_failure_does_not_stop_watchdog(self):
        with journal_alarm.watch_lock(self.path, threshold=0) as watch:
            with mock.patch.object(self.output, "write", side_effect=BrokenPipeError):
                self.poll()
            watch.acquired()
            self.poll()
            self.assertIn("phase=held", self.output.getvalue())

    def test_lock_is_released_if_watch_acquired_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            with path.open("a+b") as owner, path.open("rb") as probe, \
                    mock.patch.object(journal_alarm._Watch, "acquired", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError), lifecycle._journal_lock(owner, fcntl.LOCK_EX):
                    self.fail("lock body ran after acquired() raised")
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


@unittest.skipUnless(hasattr(signal, "pthread_sigmask"), "requires POSIX signal masks")
class WatchdogStartupTest(unittest.TestCase):
    def test_start_propagates_keyboard_interrupt_and_discards_watch(self):
        monitor = journal_alarm._Watchdog()
        with mock.patch.object(threading.Thread, "start", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            monitor.start(Path("events.jsonl"), 300)
        self.assertEqual(monitor._active, set())
        self.assertIsNone(monitor._thread)

    def test_mask_restore_failure_propagates_and_preserves_started_thread(self):
        monitor = journal_alarm._Watchdog()
        path = Path("events.jsonl")
        sigmask = signal.pthread_sigmask
        old_mask = sigmask(signal.SIG_BLOCK, set())

        def fail_restore(how, mask):
            if how == signal.SIG_SETMASK:
                raise OSError("mask restore failed")
            return sigmask(how, mask)

        # A stand-in for the started daemon avoids leaving an immortal thread.
        with mock.patch.object(threading, "Thread") as thread:
            try:
                with mock.patch.object(signal, "pthread_sigmask", side_effect=fail_restore), \
                        self.assertRaisesRegex(OSError, "mask restore failed"):
                    monitor.start(path, 300)
            finally:
                sigmask(signal.SIG_SETMASK, old_mask)
            self.assertEqual(monitor._active, set())
            self.assertIs(monitor._thread, thread.return_value)

            watch = monitor.start(path, 300)
            try:
                self.assertIn(watch, monitor._active)
                self.assertIs(monitor._thread, thread.return_value)
                thread.assert_called_once()
                thread.return_value.start.assert_called_once()
            finally:
                monitor.stop(watch)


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
    @unittest.skipUnless(hasattr(signal, "pthread_sigmask"), "requires POSIX signal masks")
    def test_watchdog_inherits_blocked_signals_without_changing_caller_mask(self):
        monitor = journal_alarm._Watchdog()
        observed = []

        def capture_mask():
            observed.append(signal.pthread_sigmask(signal.SIG_BLOCK, set()))

        blocked = {signal.SIGINT, signal.SIGTERM}
        original = signal.pthread_sigmask(signal.SIG_UNBLOCK, blocked)
        try:
            with mock.patch.object(monitor, "_run", capture_mask), \
                    mock.patch.object(journal_alarm, "_watchdog", monitor), \
                    journal_alarm.watch_lock("signal-mask-probe"):
                self.assertEqual(
                    signal.pthread_sigmask(signal.SIG_BLOCK, set()), original - blocked
                )
                monitor._thread.join(2)
                self.assertFalse(monitor._thread.is_alive())
                (child_mask,) = observed
                self.assertTrue(blocked <= child_mask, child_mask)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, original)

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
