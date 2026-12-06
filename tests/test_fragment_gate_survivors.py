"""Consumer-visible boundaries exposed by the ticket's mutation report."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gate
from tests.test_changelog_fragments import init_repo
from tests.test_fragment_gate_revision import run_gate


class FragmentGateSurvivorTest(unittest.TestCase):
    def test_unchanged_nonempty_unreleased_body_accepts_new_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root, "- Existing legacy note (#42).\n")
            (root / "changelog.d/43.md").write_text("- Separate new note (#43).\n")

            self.assertEqual(gate.check_changelog_fragments("origin/main", root), (True, ""))

    def test_invalid_utf8_feature_map_fails_configured_check_and_preserves_documents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root)
            (root / "feature-map.d").mkdir()
            (root / "feature-map.d/1.md").write_bytes(b"| invalid \xff | entry | test | gate |\n")
            for name in ("AGENTS.md", "README.md"):
                (root / name).write_text("<!-- feature-map:start -->\nstale\n<!-- feature-map:end -->\n")
            originals = {root / name: (root / name).read_bytes() for name in ("AGENTS.md", "README.md")}
            (root / ".factory.toml").write_text(
                '[repo]\nslug = "acme/widgets"\n[[gate.check]]\nname = "test"\n'
                f"run = {json.dumps([sys.executable, '-m', 'unittest'])}\n"
            )

            code, report = run_gate(root, "--skip", "conflict-markers,leak-scan")

            self.assertEqual(code, 1, report)
            self.assertIn("- changelog-fragments: FAIL", report)
            self.assertIn("- test: FAIL", report)
            self.assertIn("feature-map assembly failed:", report)
            self.assertIn("can't decode byte 0xff", report)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_raw_timeout_preserves_non_utf8_output_and_reports_failure(self) -> None:
        command = [
            sys.executable, "-c",
            "import os, time; os.write(1, b'\\xff partial output'); time.sleep(30)",
        ]
        with mock.patch.object(gate.lifecycle, "current", return_value=None):
            result = gate.timed(command, raw=True, timeout=2)

        self.assertEqual(result.returncode, 124)
        self.assertEqual(result.stdout, b"\xff partial output\ncheck timed out after 2s")
        self.assertEqual(result.stderr, b"")

    def test_migrated_bundle_rejects_lexically_later_replacement(self) -> None:
        from tests.test_changelog_fragments import commit, git

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root)
            migrated = root / "changelog.d/migrated.md"
            migrated.write_bytes(b"- Original note (#42).\n")
            commit(root, "migrated bundle")
            git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
            migrated.write_bytes(b"- Z replacement note (#42).\n")

            self.assertEqual(
                gate.check_changelog_fragments("origin/main", root),
                (False, "the migrated Unreleased bundle must not be edited"),
            )

    def test_nonempty_legacy_body_cannot_be_edited_without_migration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root, "- Original note (#42).\n")
            document = root / "CHANGELOG.md"
            document.write_text(document.read_text().replace("Original note", "Replacement note"))
            (root / "changelog.d/43.md").write_text("- Independent new note (#43).\n")

            self.assertEqual(
                gate.check_changelog_fragments("origin/main", root),
                (False, "do not edit CHANGELOG.md Unreleased lines; add changelog.d/<ticket>.md"),
            )

    def test_dangling_fragment_directory_is_rejected_in_linked_worktree(self) -> None:
        from tests.test_changelog_fragments import commit, git

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            main, linked = parent / "main", parent / "linked"
            main.mkdir()
            init_repo(main)
            (main / "changelog.d/.gitkeep").unlink()
            (main / "changelog.d").rmdir()
            commit(main, "base without fragments")
            git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
            (linked / "changelog.d").symlink_to(linked / "absent", target_is_directory=True)

            code, report = run_gate(linked)

            self.assertEqual(code, 1, report)
            self.assertIn("- changelog-fragments: FAIL", report)
            self.assertIn("changelog.d must be a real directory, not a symlink", report)
            self.assertFalse((main / "changelog.d").exists())

    def test_deleting_keep_file_with_valid_fragment_is_rejected(self) -> None:
        from tests.test_changelog_fragments import commit

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root)
            keep = root / "changelog.d/.gitkeep"
            (root / "changelog.d/973.md").write_text("- Valid pending note (#973).\n")
            keep.unlink()
            commit(root, "delete keep file but retain pending note")

            self.assertEqual(
                gate.check_changelog_fragments("origin/main", root),
                (False, "changelog.d must retain its .gitkeep"),
            )
            code, report = run_gate(root)
            self.assertEqual(code, 1, report)
            self.assertIn("- changelog-fragments: FAIL", report)
            self.assertIn("changelog.d must retain its .gitkeep", report)

            keep.write_text("")
            code, report = run_gate(root)
            self.assertEqual(code, 0, report)
            self.assertIn("- changelog-fragments: PASS", report)

    def test_first_migration_rejects_later_bundle_even_when_unreleased_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root, "- Original note (#42).\n")
            (root / "changelog.d/migrated.md").write_bytes(b"- Z replacement note (#42).\n")

            self.assertEqual(
                gate.check_changelog_fragments("origin/main", root),
                (False, "migration must preserve the exact pre-change Unreleased text"),
            )

    def test_removing_legacy_notes_without_a_migration_bundle_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root, "- Original note (#42).\n")
            document = root / "CHANGELOG.md"
            document.write_bytes(document.read_bytes().replace(b"- Original note (#42).\n", b""))
            (root / "changelog.d/43.md").write_text("- Independent new note (#43).\n")

            self.assertEqual(
                gate.check_changelog_fragments("origin/main", root),
                (False, "do not edit CHANGELOG.md Unreleased lines; add changelog.d/<ticket>.md"),
            )

    def test_unchanged_merged_migration_accepts_new_ticket_in_linked_worktree(self) -> None:
        from tests.test_changelog_fragments import commit, git

        with tempfile.TemporaryDirectory() as directory:
            main, linked = Path(directory) / "main", Path(directory) / "linked"
            main.mkdir()
            init_repo(main)
            legacy = b"- Previously migrated entry (#42).\n"
            (main / "changelog.d/migrated.md").write_bytes(legacy)
            commit(main, "merged migration")
            git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(main, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
            (linked / "changelog.d/43.md").write_text("- Independent ticket (#43).\n")
            commit(linked, "new ticket after migration")

            self.assertEqual(gate.check_changelog_fragments("origin/main", linked), (True, ""))
            code, report = run_gate(linked)
            self.assertEqual(code, 0, report)
            self.assertIn("- changelog-fragments: PASS", report)
            self.assertEqual((linked / "changelog.d/migrated.md").read_bytes(), legacy)
            self.assertFalse((main / "changelog.d/43.md").exists())

    def test_non_git_legacy_project_without_fragments_passes_validation_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            document = root / "CHANGELOG.md"
            original = b"# Changelog\n\n## Unreleased\n\n- Legacy inline note (#42).\n"
            document.write_bytes(original)

            self.assertEqual(
                gate.check_changelog_fragments("missing-base", root), (True, ""),
            )
            self.assertEqual(document.read_bytes(), original)
