"""Configured checks remain usable without opting into Git-backed fragments."""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, gate
from tests.test_changelog_fragments import git
from tests.test_fragment_gate_revision import run_gate


class NonGitFragmentGateTest(unittest.TestCase):
    def test_pr_check_runs_in_non_git_configured_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "checked"
            command = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('passed')"]
            (root / ".factory.toml").write_text(
                '[repo]\nslug = "acme/widgets"\n[[gate.check]]\n'
                'name = "local-check"\nwhen = "pr"\n'
                f"run = {json.dumps(command)}\n"
            )
            with contextlib.chdir(root), \
                    mock.patch.object(config, "repo_root", return_value=root), \
                    mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}), \
                    mock.patch.object(gate, "toolchain", return_value={"rocm": "n/a", "kernel": "test", "amdgpu": "n/a"}):
                result = gate.main(["--tier", "pr", "--report", str(root / "report.md")])

            self.assertEqual(result, 0)
            self.assertEqual(marker.read_text(), "passed")
            self.assertIn("- local-check: PASS", (root / "report.md").read_text())

    def test_unborn_repository_does_not_register_fragment_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            (root / ".factory.toml").write_text('[repo]\nslug = "acme/widgets"\n')

            code, report = run_gate(root, "--skip", "conflict-markers,leak-scan")

            self.assertEqual(code, 0, report)
            self.assertIn("Head SHA: unavailable", report)
            self.assertNotIn("changelog-fragments", report)
