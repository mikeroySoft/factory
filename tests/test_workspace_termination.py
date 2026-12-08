"""Workspace reader cleanup across exited leaders and surviving descendants."""
from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from factory import config
from factory.workspace import Workspace
from tests.test_workspace import make_repo


class WorkspaceTerminationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        environment = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.base / "xdg")})
        environment.start()
        self.addCleanup(environment.stop)
        self.root = make_repo(self.base)
        self.workspace = Workspace(config.load(self.root))
        self.addCleanup(self.workspace.close)
        self.processes = []
        self.popen = subprocess.Popen
        self.killpg = os.killpg

    def spawn(self, *args, **kwargs):
        proc = self.popen(*args, **kwargs)
        if kwargs.get("start_new_session"):
            self.processes.append(proc)
            self.addCleanup(self.stop, proc)
        return proc

    def stop(self, proc) -> None:
        try:
            self.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin may still expose the killed, orphaned descendant as a
            # zombie. Verify every process this fixture created is dead.
            self.wait_until_dead(proc.pid)
            if hasattr(self, "pidfile") and self.pidfile.exists():
                self.wait_until_dead(int(self.pidfile.read_text()))
        proc.wait(timeout=3)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def state(self, pid: int) -> str:
        result = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2, check=False,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.stdout.strip()[:1]

    def wait_until_dead(self, pid: int) -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.state(pid) in ("", "Z"):
                return
            time.sleep(0.01)
        self.fail(f"reader process {pid} is still live")

    def run_reader(self, code: str):
        return self.workspace._run_json(
            [sys.executable, "-c", code], cwd=self.root, body=None,
            timeout=3, maximum=1, operation="observe",
        )

    def descendant_reader(self) -> str:
        self.pidfile = self.base / "descendant.pid"
        return f"""
import os, signal, time
from pathlib import Path
read_fd, write_fd = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(read_fd)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(write_fd, b'ready')
    os.close(write_fd)
    time.sleep(30)
    os._exit(0)
os.close(write_fd)
os.read(read_fd, 5)
os.close(read_fd)
Path({str(self.pidfile)!r}).write_text(str(pid))
os.write(1, b'{{"answer":42}}')
os._exit(0)
"""

    def test_overflow_reaps_zombie_group_before_treating_eperm_as_gone(self) -> None:
        def zombie_group(group, signum):
            proc = self.processes[0]
            self.assertEqual(group, proc.pid, "cleanup must not signal an unrelated group")
            if proc.returncode is None:
                self.wait_until_dead(proc.pid)
                # Darwin excludes zombies from killpg's eligible members and
                # reports EPERM while the unreaped leader still owns the group.
                raise PermissionError(errno.EPERM, "zombie-only process group")
            return self.killpg(group, signum)

        with mock.patch("factory.workspace.subprocess.Popen", side_effect=self.spawn), \
                mock.patch("factory.workspace.os.killpg", side_effect=zombie_group):
            value, error, returncode = self.run_reader("import os; os.write(1, b'{}')")
        self.assertIsNone(value)
        self.assertEqual(error["code"], "response_too_large")
        self.assertEqual(returncode, 0)
        self.assertEqual(self.processes[0].returncode, 0)

    def test_overflow_still_kills_descendant_after_reader_is_reaped(self) -> None:
        def exited_leader(group, signum):
            proc = self.processes[0]
            self.assertEqual(group, proc.pid, "cleanup must not signal an unrelated group")
            proc.wait(timeout=3)
            return self.killpg(group, signum)

        with mock.patch("factory.workspace.subprocess.Popen", side_effect=self.spawn), \
                mock.patch("factory.workspace.os.killpg", side_effect=exited_leader):
            value, error, _ = self.run_reader(self.descendant_reader())
        self.assertIsNone(value)
        self.assertEqual(error["code"], "response_too_large")
        self.wait_until_dead(int(self.pidfile.read_text()))

    def test_permission_denied_for_live_descendant_is_not_reported_as_cleaned(self) -> None:
        def denied_group(group, signum):
            proc = self.processes[0]
            self.assertEqual(group, proc.pid, "cleanup must not signal an unrelated group")
            proc.wait(timeout=3)
            if signum:
                raise PermissionError(errno.EPERM, "live process group is inaccessible")
            return self.killpg(group, signum)

        with mock.patch("factory.workspace.subprocess.Popen", side_effect=self.spawn), \
                mock.patch("factory.workspace.os.killpg", side_effect=denied_group):
            value, error, _ = self.run_reader(self.descendant_reader())
        self.assertIsNone(value)
        self.assertEqual(error["code"], "reader_unavailable")
        self.assertNotIn(self.state(int(self.pidfile.read_text())), ("", "Z"))


if __name__ == "__main__":
    unittest.main()
