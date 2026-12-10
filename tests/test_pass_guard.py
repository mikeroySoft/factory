"""Scheduled-pass admission must happen before any Factory stage starts."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PassGuardTest(unittest.TestCase):
    def test_repo_pause_skips_all_stages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            guard = state / "factory-guard"
            guard.mkdir(parents=True)
            (guard / "benito-app.pause").touch()
            # No repository/config exists: admission must return before any stage
            # could load config, contact GitHub or start a worker.
            result = subprocess.run(
                [sys.executable, "-m", "factory", "pass", "benito-app"],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(ROOT), "XDG_STATE_HOME": str(state)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("skip: paused", result.stdout)
            self.assertFalse((root / ".factory").exists())


if __name__ == "__main__":
    unittest.main()
