"""Stage operation counters include the passive runtime-reader child."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import pass_profile, runtime_events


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

    def test_descendant_cost_is_child_cpu_without_inflating_stage_totals(self) -> None:
        code = """
import json, sys
from pathlib import Path
from unittest.mock import patch
from factory import pass_profile, runtime_events
with patch.object(pass_profile, '_cpu', side_effect=[5, 7, 13, 18]), \\
     patch.object(pass_profile.time, 'perf_counter', side_effect=[20, 29]):
    result = runtime_events.project(Path(sys.argv[1]))
print(json.dumps(result, sort_keys=True))
"""
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "events.jsonl"
            journal.write_text("")
            expected = runtime_events.project(journal)
            with (
                patch.object(pass_profile, "_cpu", side_effect=[2, 3, 5, 10]),
                patch.object(pass_profile.time, "perf_counter", side_effect=[40, 80]),
                pass_profile.stage("watch", detailed=True, emit=False),
            ):
                child = subprocess.run([sys.executable, "-c", code, str(journal)],
                                       capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(child.stdout), expected)
            self.assertEqual(child.stderr, "")
        summary = pass_profile.take_last()
        self.assertEqual(summary["journal"], {
            "count": 1, "wall_seconds": 9, "self_cpu_seconds": 0,
            "child_cpu_seconds": 19, "total_cpu_seconds": 19,
        })
        self.assertEqual(
            [summary[key] for key in ("wall_seconds", "self_cpu_seconds",
                                     "child_cpu_seconds", "total_cpu_seconds")],
            [40, 3, 7, 10],
        )

    def test_concurrent_children_and_grandchild_each_report_reads(self) -> None:
        code = (
            "import sys; from pathlib import Path; from factory import runtime_events; "
            "runtime_events.project(Path(sys.argv[1])); "
            "runtime_events.project(Path(sys.argv[1]))"
        )
        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "missing.jsonl"
            with pass_profile.stage("watch", detailed=True, emit=False):
                children = [subprocess.Popen([sys.executable, "-c", code, str(journal)],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                            for _ in range(2)]
                for child in children:
                    stdout, stderr = child.communicate(timeout=10)
                    self.assertEqual((child.returncode, stdout, stderr), (0, b"", b""))
                subprocess.run(
                    [sys.executable, "-c",
                     "import subprocess, sys; subprocess.run(sys.argv[1:], check=True)",
                     sys.executable, "-c", code, str(journal)], check=True,
                )
        summary = pass_profile.take_last()
        self.assertEqual(summary["journal"]["count"], 6)
        self.assertGreater(summary["journal"]["child_cpu_seconds"], 0)
        self.assertEqual(summary["journal"]["self_cpu_seconds"], 0)

    def test_failure_keeps_operation_and_restores_and_removes_sink(self) -> None:
        code = (
            "from factory import pass_profile; "
            "exec('with pass_profile.gh_call():\\n    raise SystemExit(9)')"
        )
        with patch.dict(os.environ, {"FACTORY_PASS_PROFILE_OPERATIONS": "original"}):
            with self.assertRaisesRegex(RuntimeError, "stage failed"), \
                    pass_profile.stage("dispatch", detailed=True, emit=False):
                sink = Path(os.environ["FACTORY_PASS_PROFILE_OPERATIONS"])
                self.assertNotEqual(str(sink), "original")
                child = subprocess.run([sys.executable, "-c", code], check=False)
                self.assertEqual(child.returncode, 9)
                raise RuntimeError("stage failed")
            self.assertEqual(os.environ["FACTORY_PASS_PROFILE_OPERATIONS"], "original")
            self.assertFalse(sink.exists())
        summary = pass_profile.take_last()
        self.assertEqual(summary["gh"]["count"], 1)
        self.assertGreater(summary["gh"]["child_cpu_seconds"], 0)
        # The completed stage must not leave a recorder active in this process.
        with pass_profile.journal_read():
            pass
        self.assertIsNone(pass_profile.take_last())


if __name__ == "__main__":
    unittest.main()
