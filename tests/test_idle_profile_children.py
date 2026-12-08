"""Stage operation counters include the passive runtime-reader child."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest


class IdleProfileChildrenTest(unittest.TestCase):
    def test_watch_counts_passive_runtime_reader(self) -> None:
        completed = subprocess.run(
            [sys.executable, "scripts/profile_idle_pass.py", "--rows", "100", "--prs", "3"],
            capture_output=True, text=True, check=True,
        )
        summary = json.loads(completed.stdout)["stages"]["watch"]
        # watch's full lifecycle read and dashboard --runtime-json's bounded read.
        self.assertEqual(summary["journal"]["count"], 2)
        self.assertGreater(summary["journal"]["child_cpu_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
