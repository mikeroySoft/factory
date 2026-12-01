from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, pass_profile, release, stats


class IdlePassProfileTest(unittest.TestCase):
    def test_summary_includes_failed_gh_child_cost(self) -> None:
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            gh = Path(temporary) / "gh"
            gh.write_text(f"#!{sys.executable}\nraise SystemExit(7)\n")
            gh.chmod(0o755)
            with (
                contextlib.redirect_stderr(stderr),
                pass_profile.stage("dispatch", detailed=True),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                dispatch.run([str(gh)])
        summary = json.loads(stderr.getvalue().removeprefix("[pass-profile] "))
        self.assertEqual(summary["stage"], "dispatch")
        self.assertEqual(summary["gh"]["count"], 1)
        self.assertGreater(summary["wall_seconds"], 0)
        self.assertGreater(summary["child_cpu_seconds"], 0)
        self.assertGreater(summary["gh"]["child_cpu_seconds"], 0)

    def test_stats_and_release_gh_adapters_count_success_and_failure(self) -> None:
        success = subprocess.CompletedProcess(["gh"], 0, "[]", "")
        failure = subprocess.CompletedProcess(["gh"], 1, "", "fixture failure")
        with tempfile.TemporaryDirectory() as temporary:
            cfg = config.Config(root=Path(temporary), repo="fixture/idle")
            with mock.patch.dict(stats.__dict__), mock.patch(
                "subprocess.run", side_effect=[success, success, success, failure],
            ):
                stats.configure(cfg)
                with pass_profile.stage("dispatch", detailed=True, emit=False):
                    self.assertEqual(stats.gh("issue", "list"), [])
                    self.assertEqual(release._gh(cfg, "repos/fixture/idle/pulls"), [])
                    self.assertIs(release._gh_release(cfg, "view"), success)
                    with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                        release._gh(cfg, "repos/fixture/idle/failure")
        summary = pass_profile.take_last()
        self.assertIsNotNone(summary)
        self.assertAlmostEqual(
            summary["total_cpu_seconds"],
            summary["self_cpu_seconds"] + summary["child_cpu_seconds"],
        )
        self.assertEqual(summary["gh"]["count"], 4)


    def test_harness_runs_all_real_idle_stage_mains_and_emits_json(self) -> None:
        completed = subprocess.run(
            [sys.executable, "scripts/profile_idle_pass.py",
             "--baseline", "--rows", "100", "--prs", "3"],
            capture_output=True, text=True, check=True,
        )
        result = json.loads(completed.stdout)
        self.assertEqual((result["mode"], result["rows"], result["open_prs"]),
                         ("uncached", 100, 3))
        self.assertEqual(set(result["stages"]), {"triage", "dispatch", "watch"})
        for name, summary in result["stages"].items():
            with self.subTest(stage=name):
                self.assertEqual(summary["stage"], name)
                self.assertGreater(summary["wall_seconds"], 0)
                self.assertAlmostEqual(
                    summary["total_cpu_seconds"],
                    summary["self_cpu_seconds"] + summary["child_cpu_seconds"],
                )
        self.assertEqual(result["stages"]["triage"]["gh"]["count"], 1)
        self.assertGreaterEqual(result["stages"]["dispatch"]["gh"]["count"], 3)
        self.assertGreater(result["stages"]["watch"]["journal"]["count"], 0)
        self.assertEqual(result["stages"]["watch"]["gh"]["count"], 0)
        self.assertGreaterEqual(result["stages"]["dispatch"]["journal"]["count"], 3)


if __name__ == "__main__":
    unittest.main()
