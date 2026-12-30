"""Changelog fragment validation and release boundaries."""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from factory import changelog


class FragmentBoundaryTest(unittest.TestCase):
    def test_directories_and_symlinks_are_not_fragments(self) -> None:
        for kind in ("directory", "symlink", "directory symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fragments = root / "changelog.d"
                fragments.mkdir()
                path = fragments / "1.md"
                if kind == "directory":
                    path.mkdir()
                else:
                    target = root / "target"
                    if kind == "directory symlink":
                        target.mkdir()
                    else:
                        target.write_text("- Valid bytes (#1).\n")
                    path.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "regular file"):
                    changelog.read_fragments(root)

    def test_fragment_directory_must_be_real(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(changelog.read_fragments(root), [])
            (root / "changelog.d").write_text("not a directory")
            with self.assertRaisesRegex(ValueError, "directory"):
                changelog.read_fragments(root)
            (root / "changelog.d").unlink()
            (root / "changelog.d").symlink_to(root / "absent")
            with self.assertRaisesRegex(ValueError, "symlink"):
                changelog.read_fragments(root)

    def test_keep_file_does_not_stop_fragment_reading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fragments = root / "changelog.d"
            fragments.mkdir()
            (fragments / ".gitkeep").touch()
            (fragments / "9.md").write_text("- Nine (#9).\n")
            self.assertEqual(changelog.read_fragments(root), [(fragments / "9.md", "- Nine (#9).\n")])

    def test_release_heading_cardinality_and_pending_notes(self) -> None:
        cases = (
            ("# No unreleased\n", "one ## Unreleased"),
            ("## Unreleased\n\n## Unreleased\n", "one ## Unreleased"),
            ("## Unreleased\n\n## 1.0\n\n## 1.0\n", "duplicate 1.0"),
            ("## Unreleased\n\n- Pending\n\n## 1.0\n", "pending release notes"),
        )
        for text, error in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "CHANGELOG.md").write_text(text)
                with self.assertRaisesRegex(ValueError, error):
                    changelog.render_changelog(root, "1.0", date(2026, 11, 30))

    def test_release_separates_unterminated_legacy_and_preserves_existing_newline(self) -> None:
        for legacy in ("- Legacy", "- Legacy\n", "- Legacy\n\n"):
            with self.subTest(legacy=legacy), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "CHANGELOG.md").write_text("## Unreleased\n\n")
                (root / "changelog.d").mkdir()
                (root / "changelog.d/migrated.md").write_text(legacy)
                (root / "changelog.d/1.md").write_text("- New (#1).\n")
                rendered, _ = changelog.render_changelog(root, "1.0", date(2026, 11, 30))
                separator = "" if legacy.endswith("\n") else "\n"
                self.assertEqual(
                    rendered,
                    "## Unreleased\n\n## 1.0 — 2026-11-30\n\n" + legacy + separator + "- New (#1).\n",
                )


class ChangelogValidationCoverageTest(unittest.TestCase):
    def test_rejects_unknown_fragment_names_around_reserved_names(self) -> None:
        for name in (".DS_Store", "notes.md"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "changelog.d").mkdir()
                (root / "changelog.d" / name).write_text("- Unknown fragment.\n")
                with self.assertRaisesRegex(ValueError, "unknown changelog fragment"):
                    changelog.read_fragments(root)

    def test_release_processes_all_fragments_after_keep_file_in_directory_order(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CHANGELOG.md").write_text("## Unreleased\n\n")
            fragments = root / "changelog.d"
            fragments.mkdir()
            entries = {
                ".gitkeep": "",
                "20.md": "- Twenty (#20).\n",
                "migrated.md": "- Legacy.\n",
                "3.md": "- Three (#3).\n",
            }
            for name, text in entries.items():
                (fragments / name).write_text(text)
            with mock.patch.object(
                Path, "iterdir", return_value=iter(fragments / name for name in entries),
            ):
                rendered, consumed = changelog.render_changelog(root, "1.0", date(2026, 11, 30))
            self.assertEqual(
                rendered,
                "## Unreleased\n\n## 1.0 — 2026-11-30\n\n"
                "- Legacy.\n- Three (#3).\n- Twenty (#20).\n",
            )
            self.assertEqual(
                consumed, [fragments / name for name in ("migrated.md", "3.md", "20.md")],
            )

if __name__ == "__main__":
    unittest.main()
