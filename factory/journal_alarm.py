"""Out-of-band warnings for journal operations stuck waiting for or holding flock."""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from contextlib import contextmanager, suppress
from time import monotonic

DEFAULT_THRESHOLD = 5 * 60
_PROCESS_SIGNALS = {
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGUSR1", "SIGUSR2", "SIGALRM")
    if hasattr(signal, name)
}


class _Watch:
    def __init__(self, monitor, path, threshold):
        self.monitor = monitor
        self.path = path
        self.threshold = threshold
        self.phase = "waiting"
        self.since = monotonic()
        self.reported = False

    def acquired(self):
        """Begin measuring the held phase after the caller's flock succeeds."""
        if self.monitor._pid != os.getpid():
            return  # A forked child must not touch its parent's inherited condition.
        with self.monitor._condition:
            self.phase = "held"
            self.since = monotonic()
            self.reported = False
            self.monitor._condition.notify()


class _Watchdog:
    def __init__(self):
        self._pid = os.getpid()
        self._condition = threading.Condition()
        self._active = set()
        self._thread = None

    def start(self, path, threshold):
        watch = _Watch(self, path, threshold)
        with self._condition:
            self._active.add(watch)
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="journal-alarm", daemon=True)
                try:
                    if hasattr(signal, "pthread_sigmask"):
                        # Inherit the mask at birth so a process-directed signal can
                        # interrupt the caller's flock instead of reaching this daemon.
                        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _PROCESS_SIGNALS)
                        try:
                            thread.start()
                            self._thread = thread
                        finally:
                            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
                    else:
                        thread.start()
                        self._thread = thread
                except BaseException as exc:
                    self._active.discard(watch)
                    if self._thread is not None or not isinstance(exc, (OSError, RuntimeError)):
                        raise
            self._condition.notify()
        return watch

    def stop(self, watch):
        if self._pid != os.getpid():
            return
        with self._condition:
            self._active.discard(watch)
            self._condition.notify()

    def _run(self):
        while True:
            with self._condition:
                alarms = []
                delay = None
                now = monotonic()
                for watch in self._active:
                    if watch.reported:
                        continue
                    remaining = watch.threshold - (now - watch.since)
                    if remaining <= 0:
                        watch.reported = True
                        alarms.append(
                            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                            f"factory: journal lock stalled: pid={os.getpid()} "
                            f"path={str(watch.path)!r} phase={watch.phase} "
                            f"elapsed={now - watch.since:.0f}s threshold={watch.threshold:g}s"
                        )
                    else:
                        delay = remaining if delay is None else min(delay, remaining)
                if not alarms:
                    self._condition.wait(delay)
                    continue
            # Never contend on the journal or block its caller behind stderr I/O.
            for alarm in alarms:
                with suppress(OSError, ValueError):
                    print(alarm, file=sys.stderr, flush=True)


_watchdog = _Watchdog()


def _after_fork():
    global _watchdog
    _watchdog = _Watchdog()


os.register_at_fork(after_in_child=_after_fork)


@contextmanager
def watch_lock(path, *, threshold=DEFAULT_THRESHOLD):
    """Watch an existing flock operation without acquiring or releasing any lock.

    Enter before flock, call the yielded watch's acquired() after it succeeds,
    and exit when the existing locked operation finishes. Each phase warns once.
    One shared daemon observes all operations, including a blocked flock caller.
    """
    monitor = _watchdog
    watch = monitor.start(path, threshold)
    try:
        yield watch
    finally:
        monitor.stop(watch)
