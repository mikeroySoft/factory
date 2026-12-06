"""Acceptance coverage for conflict-free changelog and feature-map fragments."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from factory import changelog, config, dispatch, gate, release
from tests import test_release

ROOT = Path(__file__).resolve().parents[1]


def git(root: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=check, capture_output=True, text=True
    ).stdout.strip()


def commit(root: Path, message: str = "change") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


def init_repo(root: Path, unreleased: str = "") -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fragment Test")
    git(root, "config", "user.email", "fragment@example.invalid")
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## Unreleased\n\n{unreleased}## 0.1.0 — 2026-01-01\n\n- old\n"
    )
    (root / "changelog.d").mkdir()
    (root / "changelog.d" / ".gitkeep").write_text("")
    (root / ".factory.toml").write_text('[repo]\nslug = "acme/widgets"\n')
    commit(root, "base")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


class IndependentBranchTest(unittest.TestCase):
    def test_ticket_fragments_merge_without_shared_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            git(root, "init", "-q", "-b", "main")
            git(root, "config", "user.name", "Fragment Test")
            git(root, "config", "user.email", "fragment@example.invalid")
            for name in ("changelog.d", "feature-map.d"):
                (root / name).mkdir()
                (root / name / ".gitkeep").write_text("")
            commit(root, "base")

            for number in (1, 2):
                git(root, "switch", "-q", "-c", f"ticket-{number}", "main")
                (root / "changelog.d" / f"{number}.md").write_text(
                    f"- Ticket {number} shipped (#{number}).\n"
                )
                (root / "feature-map.d" / f"{number}.md").write_text(
                    f"| Ticket {number} | `factory/ticket_{number}.py` | `tests/test_{number}.py` | `test` |\n"
                )
                commit(root, f"ticket {number}")

            one = set(git(root, "diff", "--name-only", "main..ticket-1").splitlines())
            two = set(git(root, "diff", "--name-only", "main..ticket-2").splitlines())
            self.assertEqual(one & two, set())
            self.assertEqual(one, {"changelog.d/1.md", "feature-map.d/1.md"})
            self.assertEqual(two, {"changelog.d/2.md", "feature-map.d/2.md"})

            git(root, "switch", "-q", "main")
            git(root, "merge", "-q", "--no-edit", "ticket-1")
            git(root, "merge", "-q", "--no-edit", "ticket-2")
            self.assertTrue(all((root / path).is_file() for path in one | two))


class FragmentReaderTest(unittest.TestCase):
    def test_accepts_valid_fragments_in_numeric_order_after_legacy_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fragments = root / "changelog.d"
            fragments.mkdir()
            (fragments / ".gitkeep").write_text("")
            (fragments / "10.md").write_text("- Ten (#10)\n")
            (fragments / "migrated.md").write_text("- legacy one\n- legacy two\n")
            (fragments / "2.md").write_text("- Two (#2).\n")

            self.assertEqual(
                changelog.read_fragments(root),
                [
                    (fragments / "migrated.md", "- legacy one\n- legacy two\n"),
                    (fragments / "2.md", "- Two (#2).\n"),
                    (fragments / "10.md", "- Ten (#10)\n"),
                ],
            )

    def test_rejects_malformed_mismatched_noncanonical_and_duplicate_numbers(self) -> None:
        cases = {
            "malformed body": {"1.md": "two lines\nare invalid\n"},
            "ticket mismatch": {"1.md": "- Wrong ticket (#2).\n"},
            "missing newline": {"1.md": "- Missing newline (#1)."},
            "noncanonical name": {"01.md": "- Leading zero (#1).\n"},
            "duplicate number": {
                "1.md": "- Canonical (#1).\n",
                "01.md": "- Duplicate (#1).\n",
            },
        }
        for name, files in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fragments = root / "changelog.d"
                fragments.mkdir()
                for filename, text in files.items():
                    (fragments / filename).write_text(text)
                with self.assertRaises(ValueError):
                    changelog.read_fragments(root)


class RenderChangelogTest(unittest.TestCase):
    def test_stable_numeric_order_preserves_exact_suffix_and_reports_consumed_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suffix = "## 0.1.0 — 2026-01-01\n\n- old text exactly\n"
            (root / "CHANGELOG.md").write_text(f"# Changelog\n\n## Unreleased\n\n{suffix}")
            fragments = root / "changelog.d"
            fragments.mkdir()
            migrated = fragments / "migrated.md"
            two = fragments / "2.md"
            ten = fragments / "10.md"
            migrated.write_text("- legacy duplicate (#535).\n- legacy duplicate (#535).\n")
            ten.write_text("- ten (#10).\n")
            two.write_text("- two (#2).\n")

            rendered, consumed = changelog.render_changelog(root, "0.2.0", date(2026, 11, 30))

            self.assertEqual(
                rendered,
                "# Changelog\n\n## Unreleased\n\n"
                "## 0.2.0 — 2026-11-30\n\n"
                "- legacy duplicate (#535).\n- legacy duplicate (#535).\n"
                "- two (#2).\n- ten (#10).\n\n"
                + suffix,
            )
            self.assertEqual(consumed, [migrated, two, ten])


class ReleaseFragmentTest(unittest.TestCase):
    def release_fixture(self) -> test_release.ReleaseTest:
        fixture = test_release.ReleaseTest(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        changelog_file = fixture.repo / "CHANGELOG.md"
        changelog_file.write_text("# Changelog\n\n## Unreleased\n\n")
        fragments = fixture.repo / "changelog.d"
        fragments.mkdir()
        (fragments / ".gitkeep").write_text("")
        (fragments / "migrated.md").write_text("- shipped work\n")
        (fragments / "12.md").write_text("- added fragments (#12).\n")
        fixture.git(fixture.repo, "add", "-A")
        fixture.git(fixture.repo, "commit", "-q", "-m", "fragment fixture")
        return fixture

    def test_update_writes_notes_consumes_fragments_and_second_call_is_noop(self) -> None:
        fixture = self.release_fixture()
        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        text = (fixture.repo / "CHANGELOG.md").read_text()
        self.assertRegex(text, r"## Unreleased\n\n## 0\.0\.2 — \d{4}-\d{2}-\d{2}\n\n")
        self.assertIn("- shipped work\n- added fragments (#12).\n", text)
        self.assertFalse((fixture.repo / "changelog.d" / "migrated.md").exists())
        self.assertFalse((fixture.repo / "changelog.d" / "12.md").exists())
        before = {path: path.read_bytes() for path in (
            fixture.repo / "factory" / "__init__.py",
            fixture.repo / "CHANGELOG.md",
            fixture.repo / "README.md",
            fixture.repo / "docs" / "index.html",
        )}

        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_run_stages_fragment_deletions_on_release_branch(self) -> None:
        fixture = self.release_fixture()
        fixture.tag_and_advance({"human_rate": 0.0, "first_pass": 1.0, "tickets": 1})
        fixture.events()
        with mock.patch.object(release, "_pulls", return_value=[]), \
                mock.patch.object(release, "_open_pull", return_value={"number": 12}), \
                mock.patch.object(release, "ci_passes", return_value=True), \
                mock.patch.object(release, "gate_passes", return_value=True):
            result = release.run(fixture.cfg)

        self.assertIn("opened release PR #12", result)
        changed = fixture.git(
            fixture.origin, "diff-tree", "--no-commit-id", "--name-status", "-r", "release/v0.0.2"
        )
        self.assertIn("D\tchangelog.d/migrated.md", changed)
        self.assertIn("D\tchangelog.d/12.md", changed)
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(fixture.origin), "cat-file", "-e", "release/v0.0.2:changelog.d/12.md"],
                capture_output=True,
                check=False,
            ).returncode,
            0,
        )


class FeatureDocumentTest(unittest.TestCase):
    def test_documents_are_sorted_and_context_restores_after_exception(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            start, end = "<!-- feature-map:start -->", "<!-- feature-map:end -->"
            agents = root / "AGENTS.md"
            readme = root / "README.md"
            agents.write_text(f"# Agents\n\n## Feature map\n\n{start}\nstale\n{end}\n\n## End\n")
            readme.write_text(f"# Readme\n\n{start}\nstale\n{end}\n\nEnd\n")
            rows = root / "feature-map.d"
            rows.mkdir()
            second = "| Second | `factory/second.py` | `tests/test_second.py` | `test` |\n"
            first = "| First | `factory/first.py` | `tests/test_first.py` | `test` |\n"
            (rows / "20.md").write_text(second)
            (rows / "10.md").write_text(first)
            originals = {agents: agents.read_bytes(), readme: readme.read_bytes()}

            documents = changelog.feature_documents(root)
            self.assertEqual(set(documents), {agents, readme})
            for text in documents.values():
                self.assertLess(text.index(first.strip()), text.index(second.strip()))
                self.assertNotIn("stale", text)
                self.assertIn("| Feature | Entry files | Tests | Gate checks |", text)

            with self.assertRaisesRegex(RuntimeError, "fixture failure"), \
                    changelog.assembled_feature_maps(root):
                self.assertEqual({path: path.read_text() for path in originals}, documents)
                raise RuntimeError("fixture failure")
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_gate_assembles_new_feature_row_for_unchanged_existing_contract_and_restores_docs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root)
            start, end = "<!-- feature-map:start -->", "<!-- feature-map:end -->"
            table = f"{start}\nold generated content\n{end}"
            (root / "AGENTS.md").write_text(f"# Agents\n\n## Feature map\n\n{table}\n")
            (root / "README.md").write_text(f"# Readme\n\n{table}\n")
            (root / "factory").mkdir()
            (root / "factory" / "base.py").write_text("")
            (root / "feature-map.d").mkdir()
            (root / "feature-map.d" / "1.md").write_text(
                "| Base | `factory/base.py` | `tests/test_agents_map.py` | `test` |\n"
            )
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            (root / "tests" / "test_agents_map.py").write_bytes(
                (ROOT / "tests" / "test_agents_map.py").read_bytes()
            )
            (root / ".factory.toml").write_text(
                '[repo]\nslug = "acme/widgets"\n'
                '[[gate.check]]\nname = "test"\n'
                f"run = {json.dumps([sys.executable, '-m', 'unittest', 'tests.test_agents_map'])}\n"
            )
            commit(root, "feature map base")
            git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
            main_documents = {root / name: (root / name).read_bytes()
                              for name in ("AGENTS.md", "README.md")}
            linked = root / "linked"
            git(root, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
            root = linked
            (root / "factory" / "new.py").write_text("")
            (root / "feature-map.d" / "973.md").write_text(
                "| New | `factory/new.py` | `tests/test_agents_map.py` | `test` |\n"
            )
            (root / "changelog.d" / "973.md").write_text("- Add new feature (#973).\n")
            commit(root, "new feature")
            documents = (root / "AGENTS.md", root / "README.md")
            original = {path: path.read_bytes() for path in documents}
            environment = {
                **os.environ,
                "PYTHONPATH": str(ROOT),
                "XDG_CONFIG_HOME": str(root / "xdg"),
            }
            environment.pop("FACTORY_LIFECYCLE_CONTEXT", None)

            process = subprocess.run(
                [sys.executable, "-m", "factory", "gate", "--base", "origin/main"],
                check=False,
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
            )

            report = (root / ".factory" / "gate-report.md").read_text()
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr + report)
            self.assertIn("- test: PASS", report)
            self.assertIn("- changelog-fragments: PASS", report)
            self.assertEqual({path: path.read_bytes() for path in documents}, original)
            self.assertEqual({path: path.read_bytes() for path in main_documents}, main_documents)


class MigrationTest(unittest.TestCase):
    def test_migrated_bundle_or_released_changelog_preserves_prechange_body_byte_for_byte(self) -> None:
        old = subprocess.run(
            [
                "git",
                "show",
                "ebbf9ed2213b1db7201fa93b155298672b1c6e2b:CHANGELOG.md",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
        expected = re.search(rb"(?ms)^## Unreleased\n\n(.*?)(?=^## |\Z)", old)[1]
        migrated = ROOT / "changelog.d" / "migrated.md"
        if migrated.exists():
            self.assertEqual(migrated.read_bytes(), expected)
        else:
            self.assertIn(expected, (ROOT / "CHANGELOG.md").read_bytes())


class WorkerInstructionsTest(unittest.TestCase):
    def test_ticket_prompt_names_its_own_fragment_and_suffix(self) -> None:
        text = dispatch.STANDING_INSTRUCTIONS.format(
            n=973, commit_flag="", main="main", python=sys.executable
        )
        self.assertIn("changelog.d/973.md", text)
        self.assertIn("(#973).", text)


class GateFragmentTest(unittest.TestCase):
    def checked_repo(self, unreleased: str = "") -> tuple[tempfile.TemporaryDirectory, Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        init_repo(root, unreleased)
        patcher = mock.patch.object(
            gate, "cfg", config.Config(root=root, repo="acme/widgets"), create=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return temporary, root

    def test_validation_rejects_unreleased_edits_and_bad_fragments_but_accepts_valid_one(self) -> None:
        mutations = {
            "direct Unreleased edit": lambda root: (root / "CHANGELOG.md").write_text(
                (root / "CHANGELOG.md").read_text().replace("## Unreleased\n\n", "## Unreleased\n\n- direct (#1).\n")
            ),
            "malformed": lambda root: (root / "changelog.d" / "1.md").write_text("bad\n"),
            "mismatch": lambda root: (root / "changelog.d" / "1.md").write_text("- mismatch (#2).\n"),
            "duplicate": lambda root: [
                (root / "changelog.d" / name).write_text("- duplicate (#1).\n")
                for name in ("1.md", "01.md")
            ],
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                _, root = self.checked_repo()
                mutate(root)
                commit(root)
                passed, detail = gate.check_changelog_fragments("origin/main")
                self.assertFalse(passed, detail)
                self.assertTrue(detail)

        _, root = self.checked_repo()
        (root / "changelog.d" / "7.md").write_text("- valid fragment (#7).\n")
        commit(root)
        self.assertEqual(gate.check_changelog_fragments("origin/main"), (True, ""))

    def test_first_migration_requires_exact_old_unreleased_bytes_and_empty_current_section(self) -> None:
        for replacement, expected in (("- legacy\n", True), ("- changed\n", False)):
            with self.subTest(exact=expected):
                _, root = self.checked_repo("- legacy\n")
                (root / "CHANGELOG.md").write_text(
                    (root / "CHANGELOG.md").read_text().replace(
                        "## Unreleased\n\n- legacy\n", "## Unreleased\n\n"
                    )
                )
                (root / "changelog.d" / "migrated.md").write_text(replacement)
                commit(root, "migration")
                passed, _ = gate.check_changelog_fragments("origin/main")
                self.assertEqual(passed, expected)

    def test_uses_configured_root_and_actual_merge_base(self) -> None:
        _, root = self.checked_repo()
        git(root, "switch", "-q", "-c", "worker")
        (root / "changelog.d" / "8.md").write_text("- worker (#8).\n")
        commit(root, "worker")
        git(root, "switch", "-q", "main")
        (root / "CHANGELOG.md").write_text(
            (root / "CHANGELOG.md").read_text().replace(
                "## Unreleased\n\n", "## Unreleased\n\n- Upstream-only legacy note.\n",
            )
        )
        commit(root, "upstream")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "switch", "-q", "worker")

        previous = Path.cwd()
        try:
            os.chdir(root.parent)
            self.assertEqual(gate.check_changelog_fragments("origin/main"), (True, ""))
        finally:
            os.chdir(previous)

    def test_cli_report_includes_fragment_pass_and_failure(self) -> None:
        for filename, content, expected_code, status in (
            ("4.md", "- valid (#4).\n", 0, "PASS"),
            ("04.md", "- invalid (#4).\n", 1, "FAIL"),
        ):
            with self.subTest(status=status):
                _, root = self.checked_repo()
                (root / "changelog.d" / filename).write_text(content)
                commit(root)
                environment = {**os.environ, "PYTHONPATH": str(ROOT), "XDG_CONFIG_HOME": str(root / "xdg")}
                environment.pop("FACTORY_LIFECYCLE_CONTEXT", None)
                process = subprocess.run(
                    [sys.executable, "-m", "factory", "gate", "--base", "origin/main"],
                    check=False,
                    cwd=root,
                    env=environment,
                    capture_output=True,
                    text=True,
                )
                report = (root / ".factory" / "gate-report.md").read_text()
                self.assertEqual(process.returncode, expected_code, process.stdout + process.stderr + report)
                self.assertIn(f"- changelog-fragments: {status}", report)

    def test_removing_fragment_directory_cannot_disable_the_check(self) -> None:
        _, root = self.checked_repo()
        (root / "changelog.d" / ".gitkeep").unlink()
        (root / "changelog.d").rmdir()
        commit(root, "remove fragment directory")
        environment = {**os.environ, "PYTHONPATH": str(ROOT), "XDG_CONFIG_HOME": str(root / "xdg")}
        environment.pop("FACTORY_LIFECYCLE_CONTEXT", None)
        process = subprocess.run(
            [sys.executable, "-m", "factory", "gate", "--base", "origin/main"],
            cwd=root, env=environment, capture_output=True, text=True, check=False,
        )
        report = (root / ".factory" / "gate-report.md").read_text()
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr + report)
        self.assertIn("- changelog-fragments: FAIL", report)
        self.assertIn("changelog.d must retain its .gitkeep", report)

    def test_linked_worktree_checks_branch_local_fragments_not_main_checkout(self) -> None:
        _, main = self.checked_repo()
        linked = main / "linked"
        git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
        (linked / "changelog.d" / "973.md").write_text("malformed branch-local fragment\n")
        environment = {**os.environ, "PYTHONPATH": str(ROOT), "XDG_CONFIG_HOME": str(main / "xdg")}
        environment.pop("FACTORY_LIFECYCLE_CONTEXT", None)
        process = subprocess.run(
            [sys.executable, "-m", "factory", "gate", "--base", "origin/main"],
            cwd=linked, env=environment, capture_output=True, text=True, check=False,
        )
        report = (linked / ".factory" / "gate-report.md").read_text()
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr + report)
        self.assertIn("- changelog-fragments: FAIL", report)
        self.assertIn("973.md must be one bullet", report)
        self.assertFalse((main / "changelog.d" / "973.md").exists())


if __name__ == "__main__":
    unittest.main()
