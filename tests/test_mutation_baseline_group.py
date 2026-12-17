"""A baseline deadline must terminate the whole real subprocess tree."""
from __future__ import annotations

import contextlib
import io
import os
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts import mutation


@contextlib.contextmanager
def subreaper():
    """Reap this test's orphan on Linux instead of depending on the host's PID 1."""
    if sys.platform != "linux":
        yield
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    previous = ctypes.c_int()
    if libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_GET_CHILD_SUBREAPER")
    if libc.prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
    try:
        yield
    finally:
        if libc.prctl(36, previous.value, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "restore PR_SET_CHILD_SUBREAPER")


class MutationBaselineGroupTest(unittest.TestCase):
    def test_baseline_timeout_kills_child_and_pipe_holding_grandchild_before_return(self):
        temporary_root = Path(os.environ.get("TMPDIR") or ".tmp")
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory, subreaper():
            directory = Path(directory).resolve()
            child_pidfile = directory / "child.pid"
            grandchild_pidfile = directory / "grandchild.pid"
            read_fd, write_fd = os.pipe()
            processes = []
            grandchild_pid = None
            grandchild_reaped = False
            observer = select.kqueue() if sys.platform != "linux" else None
            real_popen, real_run = subprocess.Popen, subprocess.run
            # The alarm only bounds a broken implementation that leaves the pipe open;
            # successful termination must be SIGKILL, well before this safety net.
            source = f"""
import os
import signal
from pathlib import Path
Path({str(child_pidfile)!r}).write_text(str(os.getpid()))
child = os.fork()
signal.alarm(3)
if child == 0:
    Path({str(grandchild_pidfile)!r}).write_text(str(os.getpid()))
    os.write({write_fd}, b'R')
os.close({write_fd})
signal.pause()
"""
            command = shlex.join([sys.executable, "-c", source])
            with os.fdopen(read_fd, "rb", buffering=0) as reader, \
                    os.fdopen(write_fd, "wb", buffering=0) as writer:
                def launch(*args, **kwargs):
                    nonlocal grandchild_pid
                    process = real_popen(*args, pass_fds=(writer.fileno(),), **kwargs)
                    processes.append(process)
                    writer.close()
                    # Readiness comes from the grandchild itself, after both PID files
                    # exist. Never spend the deadline hoping a startup sleep was enough.
                    readable, _, _ = select.select([reader], [], [], 1)
                    self.assertTrue(readable, "baseline grandchild never became ready")
                    self.assertEqual(reader.read(1), b"R")
                    grandchild_pid = int(grandchild_pidfile.read_text())
                    if observer is not None:
                        observer.control([select.kevent(
                            grandchild_pid, filter=select.KQ_FILTER_PROC,
                            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                            fflags=select.KQ_NOTE_EXIT,
                        )], 0, 0)
                    return process

                def run(args, **kwargs):
                    if args[:2] == ["git", "clone"]:
                        return subprocess.CompletedProcess(args, 0)
                    return real_run(args, **kwargs)

                mutate = mock.Mock()
                modules = {
                    "attrs": SimpleNamespace(evolve=mock.Mock()),
                    "cosmic_ray": SimpleNamespace(),
                    "cosmic_ray.mutating": SimpleNamespace(mutate_and_test=mutate),
                    "cosmic_ray.work_item": SimpleNamespace(TestOutcome=SimpleNamespace()),
                }
                outcome = {}
                try:
                    with mock.patch.dict(sys.modules, modules), \
                            mock.patch.object(mutation, "load_equivalents", return_value={}), \
                            mock.patch.object(mutation, "changed_lines",
                                              return_value={"factory/example.py": {1}}), \
                            mock.patch.object(mutation, "sample", return_value=([object()], 1)), \
                            mock.patch.object(mutation, "gate_timeout", return_value=61), \
                            mock.patch.object(mutation, "test_command", return_value=command), \
                            mock.patch.object(mutation.shutil, "copytree"), \
                            mock.patch.object(mutation.subprocess, "run", side_effect=run), \
                            mock.patch.object(mutation.subprocess, "Popen", side_effect=launch), \
                            contextlib.redirect_stdout(io.StringIO()):
                        started = time.monotonic()
                        code = mutation._main([], outcome, mutation.BASE)
                        elapsed = time.monotonic() - started
                        # Capture termination immediately, with no post-return grace
                        # period that could hide a leaked descendant.
                        if observer is None:
                            ended_pid, status = os.waitpid(grandchild_pid, os.WNOHANG)
                            grandchild_reaped = ended_pid == grandchild_pid
                        else:
                            exits = observer.control([], 1, 0)
                    if observer is None:
                        self.assertTrue(grandchild_reaped,
                                        "grandchild was still running at baseline return")
                        self.assertTrue(os.WIFSIGNALED(status))
                        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
                    else:
                        self.assertEqual([event.ident for event in exits], [grandchild_pid],
                                         "grandchild had not exited at baseline return")
                    self.assertLess(elapsed, 2)
                    self.assertEqual(int(child_pidfile.read_text()), processes[0].pid)
                    self.assertEqual(processes[0].returncode, -signal.SIGKILL)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(processes[0].pid, 0)
                    self.assertEqual(code, 1)
                    self.assertEqual(outcome["reason"], "baseline-deadline")
                    self.assertEqual(outcome["status"], "incomplete")
                    mutate.assert_not_called()
                finally:
                    # Also clean up if startup, the runner, or an assertion fails.
                    for process in processes:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            if process.poll() is None:
                                process.kill()
                    if grandchild_pid is None and grandchild_pidfile.exists():
                        value = grandchild_pidfile.read_text()
                        grandchild_pid = int(value) if value else None
                    if grandchild_pid is not None and not grandchild_reaped:
                        try:
                            os.kill(grandchild_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    for process in processes:
                        process.communicate(timeout=1)
                    if sys.platform == "linux" and grandchild_pid is not None \
                            and not grandchild_reaped:
                        try:
                            os.waitpid(grandchild_pid, 0)
                        except ChildProcessError:
                            pass
                    if observer is not None:
                        observer.close()
