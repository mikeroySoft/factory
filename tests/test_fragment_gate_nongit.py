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

    def test_runtime_decoded_unavailable_head_does_not_register_fragment_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            (root / ".factory.toml").write_text('[repo]\nslug = "acme/widgets"\n')
            original_timed = gate.timed

            def input_command(command, *args, **kwargs):
                if command == ["git", "rev-parse", "--verify", "-q", "HEAD"]:
                    result = original_timed(
                        [sys.executable, "-c", 'print("unavailable")'], *args, **kwargs,
                    )
                    value = result.stdout.strip()
                    self.assertEqual(value, "unavailable")
                    self.assertIsNot(value, "unavailable")
                    return result
                return original_timed(command, *args, **kwargs)

            with contextlib.chdir(root), \
                    mock.patch.object(config, "repo_root", return_value=root), \
                    mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}), \
                    mock.patch.object(gate, "timed", side_effect=input_command), \
                    mock.patch.object(gate, "toolchain", return_value={"rocm": "n/a", "kernel": "test", "amdgpu": "n/a"}):
                result = gate.main(["--skip", "conflict-markers,leak-scan"])

            report = (root / ".factory/gate-report.md").read_text()
            self.assertEqual(result, 0, report)
            self.assertIn("Head SHA: unavailable", report)
            self.assertNotIn("changelog-fragments", report)

    def test_config_rejects_fragment_check_name_at_every_tier(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            for tier in config.CHECK_TIERS:
                with self.subTest(tier=tier):
                    (root / ".factory.toml").write_text(
                        '[repo]\nslug = "acme/widgets"\n[[gate.check]]\n'
                        'name = "changelog-fragments"\nrun = ["true"]\n'
                        f'when = "{tier}"\n'
                    )
                    with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}), \
                            self.assertRaisesRegex(config.ConfigError, "changelog-fragments"):
                        config.load(root)

    def test_config_accepts_large_unique_check_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            names = [f"check-{number}" for number in range(300)]
            (root / ".factory.toml").write_text(
                '[repo]\nslug = "acme/widgets"\n'
                + "".join(
                    f'[[gate.check]]\nname = "{name}"\nrun = ["true"]\n'
                    for name in names
                )
            )
            with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}):
                loaded = config.load(root)

            self.assertEqual([check.name for check in loaded.checks], names)

    def test_config_rejects_duplicate_non_builtin_check_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            (root / ".factory.toml").write_text(
                '[repo]\nslug = "acme/widgets"\n'
                '[[gate.check]]\nname = "local-check"\nrun = ["true"]\n'
                '[[gate.check]]\nname = "local-check"\nrun = ["false"]\n'
            )
            with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}), \
                    self.assertRaisesRegex(config.ConfigError, "unique"):
                config.load(root)
