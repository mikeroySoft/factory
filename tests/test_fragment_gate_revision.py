"""Focused edge coverage for the changelog-fragment gate."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, gate
from tests.test_changelog_fragments import commit, git, init_repo

ROOT = Path(__file__).resolve().parents[1]


def run_gate(root: Path, *args: str) -> tuple[int, str]:
    environment = {**os.environ, "PYTHONPATH": str(ROOT), "XDG_CONFIG_HOME": str(root / "xdg")}
    environment.pop("FACTORY_LIFECYCLE_CONTEXT", None)
    process = subprocess.run(
        [sys.executable, "-m", "factory", "gate", *args], cwd=root, env=environment,
        capture_output=True, text=True, check=False,
    )
    report = root / ".factory" / "gate-report.md"
    return process.returncode, report.read_text() if report.exists() else process.stdout + process.stderr


class FragmentGateRevisionTest(unittest.TestCase):
    def repo(self, unreleased: str = "") -> tuple[tempfile.TemporaryDirectory, Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        init_repo(root, unreleased)
        return temporary, root

    def test_current_changelog_requires_exactly_one_unreleased_heading(self) -> None:
        for replacement in ("## Pending", "## Unreleased\n\n## Unreleased"):
            with self.subTest(replacement=replacement):
                _, root = self.repo()
                changelog = root / "CHANGELOG.md"
                changelog.write_text(changelog.read_text().replace("## Unreleased", replacement, 1))
                passed, detail = gate.check_changelog_fragments("origin/main", root)
                self.assertFalse(passed)
                self.assertEqual(detail, "CHANGELOG.md must contain exactly one ## Unreleased heading")

    def test_migration_compares_raw_newline_bytes(self) -> None:
        _, root = self.repo()
        changelog = root / "CHANGELOG.md"
        changelog.write_bytes(
            b"# Changelog\r\n\r\n## Unreleased\r\n\r\n- legacy\r\n"
            b"## 0.1.0 - 2026-01-01\r\n\r\n- old\r\n"
        )
        commit(root, "CRLF base")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        changelog.write_bytes(changelog.read_bytes().replace(b"\r\n- legacy\r\n## 0.1", b"\r\n## 0.1"))
        (root / "changelog.d" / "migrated.md").write_bytes(b"- legacy\r\n")

        self.assertEqual(gate.check_changelog_fragments("origin/main", root), (True, ""))

    def test_existing_migration_bundle_is_immutable(self) -> None:
        _, root = self.repo()
        legacy = root / "changelog.d" / "migrated.md"
        legacy.write_text("- legacy\n")
        commit(root, "migration")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        legacy.write_text("- edited\n")

        passed, detail = gate.check_changelog_fragments("origin/main", root)
        self.assertFalse(passed)
        self.assertEqual(detail, "the migrated Unreleased bundle must not be edited")

    def test_removed_migration_bundle_must_be_preserved_in_a_release(self) -> None:
        for preserve, expected in ((True, True), (False, False)):
            with self.subTest(preserve=preserve):
                _, root = self.repo()
                legacy = root / "changelog.d" / "migrated.md"
                legacy.write_text("- legacy bundle\n")
                commit(root, "migration")
                git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
                legacy.unlink()
                if preserve:
                    changelog = root / "CHANGELOG.md"
                    changelog.write_text(changelog.read_text().replace(
                        "## 0.1.0", "## 0.2.0\n\n- legacy bundle\n## 0.1.0", 1,
                    ))

                passed, detail = gate.check_changelog_fragments("origin/main", root)
                self.assertEqual(passed, expected, detail)

    def test_invalid_first_migration_fails(self) -> None:
        for unreleased, migrated in (("- legacy\n", "- changed\n"), ("", "")):
            with self.subTest(unreleased=unreleased, migrated=migrated):
                _, root = self.repo(unreleased)
                if unreleased:
                    changelog = root / "CHANGELOG.md"
                    changelog.write_text(changelog.read_text().replace(unreleased, "", 1))
                (root / "changelog.d" / "migrated.md").write_text(migrated)

                passed, detail = gate.check_changelog_fragments("origin/main", root)
                self.assertFalse(passed)
                self.assertEqual(detail, "migration must preserve the exact pre-change Unreleased text")

    def test_git_errors_fail_closed_with_diagnostics(self) -> None:
        _, root = self.repo()
        passed, detail = gate.check_changelog_fragments("refs/heads/missing-fragment-base", root)
        self.assertFalse(passed)
        self.assertTrue(detail.strip())
        self.assertIn("missing-fragment-base", detail)

    def test_non_opted_repo_is_not_registered_but_deleted_opt_in_directory_fails(self) -> None:
        _, root = self.repo()
        (root / "changelog.d" / ".gitkeep").unlink()
        (root / "changelog.d").rmdir()
        commit(root, "remove opt-in before baseline")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")

        code, report = run_gate(root, "--skip", "conflict-markers,leak-scan")
        self.assertEqual(code, 0, report)
        self.assertNotIn("changelog-fragments", report)
        self.assertEqual(gate.check_changelog_fragments("origin/main", root), (True, ""))

        (root / "changelog.d").mkdir()
        (root / "changelog.d" / ".gitkeep").write_text("")
        commit(root, "opt in")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        (root / "changelog.d" / ".gitkeep").unlink()
        (root / "changelog.d").rmdir()
        code, report = run_gate(root, "--skip", "conflict-markers,leak-scan")
        self.assertEqual(code, 1, report)
        self.assertIn("- changelog-fragments: FAIL", report)
        self.assertIn("changelog.d must retain its .gitkeep", report)

    def test_registration_git_error_cannot_bypass_fragment_check(self) -> None:
        _, root = self.repo()
        (root / "changelog.d" / ".gitkeep").unlink()
        (root / "changelog.d").rmdir()
        commit(root, "remove fragments")

        code, report = run_gate(
            root, "--base", "refs/heads/missing-fragment-base", "--protected-override",
            "--skip", "conflict-markers,leak-scan",
        )
        self.assertEqual(code, 1, report)
        self.assertIn("- changelog-fragments: FAIL", report)
        self.assertIn("missing-fragment-base", report)

    def test_lexically_earlier_linked_worktree_is_the_checked_root(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        parent = Path(temporary.name)
        main = parent / "z-main"
        linked = parent / "a-linked"
        main.mkdir()
        init_repo(main)
        git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
        (linked / "changelog.d" / "973.md").write_text("malformed local fragment\n")

        code, report = run_gate(linked, "--skip", "conflict-markers,leak-scan")
        self.assertEqual(code, 1, report)
        self.assertIn("- changelog-fragments: FAIL", report)
        self.assertIn("973.md must be one bullet", report)
        self.assertFalse((main / "changelog.d" / "973.md").exists())

    def test_worktree_resolution_error_fails_the_gate_caller(self) -> None:
        _, root = self.repo()
        elsewhere = root.parent
        fixture = config.Config(root=root, repo="acme/widgets")
        tools = {"rocm": "unavailable", "kernel": "test", "amdgpu": "unavailable"}
        with contextlib.chdir(elsewhere), mock.patch.object(config, "load", return_value=fixture), \
                mock.patch.object(config, "repo_root", return_value=root), \
                mock.patch.object(config, "git", side_effect=config.ConfigError("worktree unavailable")), \
                mock.patch.object(gate, "toolchain", return_value=tools):
            with self.assertRaisesRegex(config.ConfigError, "worktree unavailable"):
                gate.main(["--protected-override"])


if __name__ == "__main__":
    unittest.main()
