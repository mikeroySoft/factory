"""Mutation CLI timeouts must close pipes inherited by descendants."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.mutation_cli_helpers import run_mutation_cli


class MutationCliTimeoutTest(unittest.TestCase):
    def test_pipe_holding_grandchild_is_killed_within_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile = Path(directory) / "grandchild.pid"
            grandchild = "import time; time.sleep(3)"
            child = (
                "import subprocess, sys, time; from pathlib import Path; "
                f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
                f"Path({str(pidfile)!r}).write_text(str(p.pid)); "
                "time.sleep(30)"
            )
            started = time.monotonic()
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    run_mutation_cli(
                        [sys.executable, "-c", child], timeout=0.5,
                        capture_output=True, text=True, check=False,
                    )
                self.assertLess(time.monotonic() - started, 2)
                pid = int(pidfile.read_text())
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.01)
                else:
                    self.fail(f"grandchild {pid} still exists after timeout")
            finally:
                if pidfile.exists():
                    try:
                        os.kill(int(pidfile.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
