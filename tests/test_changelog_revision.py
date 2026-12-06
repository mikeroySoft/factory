"""Fragment-only heads work in CI and in restored mutation copies."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from factory import changelog
from scripts import mutation

ROOT = Path(__file__).resolve().parents[1]


class FeatureMapConsumersTest(unittest.TestCase):
    def fixture(self, root: Path) -> dict[Path, bytes]:
        for name in ("factory", "tests", "feature-map.d"):
            (root / name).mkdir()
        (root / "factory/__init__.py").write_text("")
        shutil.copyfile(ROOT / "factory/changelog.py", root / "factory/changelog.py")
        shutil.copyfile(ROOT / "tests/test_agents_map.py", root / "tests/test_agents_map.py")
        (root / "factory/new.py").write_text("VALUE = 1\n")
        (root / "feature-map.d/base.md").write_text(
            "| Base | `factory/__init__.py`, `factory/changelog.py` | `tests/test_agents_map.py` | `test` |\n"
        )
        (root / "feature-map.d/974.md").write_text(
            "| New | `factory/new.py` | `tests/test_agents_map.py` | `test` |\n"
        )
        table = "<!-- feature-map:start -->\nstale\n<!-- feature-map:end -->\n"
        for name in ("AGENTS.md", "README.md"):
            (root / name).write_text(f"# {name}\n\n## Feature map\n\n{table}")
        return {root / name: (root / name).read_bytes() for name in ("AGENTS.md", "README.md")}

    def run_child(self, root: Path, command: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            command, cwd=root, env={**os.environ, "PYTHONPATH": str(root)},
            capture_output=True, text=True, timeout=20, check=False,
        )

    def test_ci_preparation_then_plain_unittest_discovers_fragment_only_module(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.fixture(root)
            result = self.run_child(root, [sys.executable, "-m", "factory.changelog", "--feature-map"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for name in ("AGENTS.md", "README.md"):
                self.assertIn("`factory/new.py`", (root / name).read_text())
            result = self.run_child(root, [sys.executable, "-m", "unittest", "discover", "-s", "tests"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 2 tests", result.stderr)

    def test_mutation_child_assembles_then_restores_copy_on_success_and_failure(self) -> None:
        for mapped in (True, False):
            with self.subTest(mapped=mapped), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                originals = self.fixture(root)
                if not mapped:
                    (root / "feature-map.d/974.md").unlink()
                result = self.run_child(root, shlex.split(mutation.test_command(root, "factory/new.py")))
                self.assertEqual(result.returncode, 0 if mapped else 1, result.stdout + result.stderr)
                if mapped:
                    self.assertIn("Ran 2 tests", result.stderr)
                else:
                    self.assertIn("factory/new.py", result.stderr)
                self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_assembly_cli_requires_explicit_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            originals = self.fixture(root)
            result = self.run_child(root, [sys.executable, "-m", "factory.changelog"])
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)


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


class FeatureRowBoundaryTest(unittest.TestCase):
    def fixture(self, root: Path, row: str) -> None:
        (root / "feature-map.d").mkdir()
        (root / "feature-map.d/1.md").write_text(row)
        for name in ("AGENTS.md", "README.md"):
            (root / name).write_text("<!-- feature-map:start -->\nold\n<!-- feature-map:end -->\n")

    def test_rejects_empty_cells_headers_separator_and_nonrow_files(self) -> None:
        for row in (
            "| Feature | Entry files | Tests | Gate checks |\n", "|---|---|---|---|\n",
            "|  | entry | tests | gate |\n", "| name | entry | tests |  |\n",
            "not a row\n", "| a | b | c | d |\n| e | f | g | h |\n",
        ):
            with self.subTest(row=row), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.fixture(root, row)
                with self.assertRaises(ValueError):
                    changelog.feature_documents(root)

    def test_rejects_missing_duplicate_and_reversed_markers_in_either_document(self) -> None:
        start, end = "<!-- feature-map:start -->", "<!-- feature-map:end -->"
        for name in ("AGENTS.md", "README.md"):
            for text in ("", start, end, f"{start}\n{start}\n{end}", f"{start}\n{end}\n{end}", f"{end}\n{start}"):
                with self.subTest(name=name, text=text), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    self.fixture(root, "| Item | entry | tests | gate |\n")
                    (root / name).write_text(text + "\n")
                    with self.assertRaisesRegex(ValueError, "ordered feature-map marker pair"):
                        changelog.feature_documents(root)

    def test_render_preserves_first_and_last_cells_without_padding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.fixture(root, "|A|B|C|D|\n")
            for text in changelog.feature_documents(root).values():
                self.assertIn("\n|A|B|C|D|\n", text)


class ChangelogValidationCoverageTest(unittest.TestCase):
    def test_rejects_unknown_fragment_names_around_reserved_names(self) -> None:
        for name in (".DS_Store", "notes.md"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "changelog.d").mkdir()
                (root / "changelog.d" / name).write_text("- Unknown fragment.\n")
                with self.assertRaisesRegex(ValueError, "unknown changelog fragment"):
                    changelog.read_fragments(root)

    def test_rejects_valid_feature_row_in_non_markdown_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            FeatureRowBoundaryTest().fixture(root, "| Item | entry | tests | gate |\n")
            (root / "feature-map.d/1.md").rename(root / "feature-map.d/1.txt")
            with self.assertRaisesRegex(ValueError, r"unknown feature-map file: 1\.txt"):
                changelog.feature_documents(root)

    def test_run_module_assembles_documents_with_dynamic_main_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            consumer = FeatureMapConsumersTest()
            consumer.fixture(root)
            result = consumer.run_child(root, [sys.executable, "-c", """
import runpy
import sys
import unittest

sys.argv = ["factory.changelog", "--feature-map"]
check = unittest.TestCase()
with check.assertRaises(SystemExit) as exited:
    runpy.run_module(
        "factory.changelog", run_name=bytearray(b"__main__").decode(), alter_sys=True,
    )
check.assertEqual(exited.exception.code, 0)
"""])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            table = (
                "<!-- feature-map:start -->\n"
                "| Feature | Entry files | Tests | Gate checks |\n"
                "|---|---|---|---|\n"
                "| New | `factory/new.py` | `tests/test_agents_map.py` | `test` |\n"
                "| Base | `factory/__init__.py`, `factory/changelog.py` | `tests/test_agents_map.py` | `test` |\n"
                "<!-- feature-map:end -->\n"
            )
            for name in ("AGENTS.md", "README.md"):
                self.assertEqual(
                    (root / name).read_text(), f"# {name}\n\n## Feature map\n\n{table}",
                )

    def test_feature_map_rejects_non_markdown_suffixes_on_both_sides_of_md(self) -> None:
        for suffix in (".csv", ".txt", ""):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                FeatureRowBoundaryTest().fixture(root, "| Item | entry | tests | gate |\n")
                name = f"1{suffix}"
                (root / "feature-map.d/1.md").rename(root / "feature-map.d" / name)
                originals = {root / document: (root / document).read_bytes()
                             for document in ("AGENTS.md", "README.md")}
                with self.assertRaisesRegex(ValueError, "unknown feature-map file:"), \
                        changelog.assembled_feature_maps(root):
                    self.fail(f"accepted non-Markdown feature row {name}")
                self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_non_main_module_execution_does_not_parse_arguments_or_write_documents(self) -> None:
        import runpy
        from contextlib import chdir
        from unittest import mock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            originals = FeatureMapConsumersTest().fixture(root)
            with chdir(root), mock.patch.object(sys, "argv", ["feature-map-preview"]):
                namespace = runpy.run_module(
                    "factory.changelog", run_name="__feature_map_preview__",
                )
            self.assertIn("feature_documents", namespace)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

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

    def test_assembly_rejects_reversed_or_repeated_start_markers_without_writes(self) -> None:
        start, end = "<!-- feature-map:start -->", "<!-- feature-map:end -->"
        for name in ("AGENTS.md", "README.md"):
            for opening, closing in ((end, start), (start, start)):
                with self.subTest(name=name, markers=(opening, closing)), \
                        tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    FeatureRowBoundaryTest().fixture(root, "| Item | entry | tests | gate |\n")
                    (root / name).write_text(f"# Before\n{opening}\nold\n{closing}\n# After\n")
                    originals = {root / document: (root / document).read_bytes()
                                 for document in ("AGENTS.md", "README.md")}
                    with self.assertRaisesRegex(ValueError, "ordered feature-map marker pair"), \
                            changelog.assembled_feature_maps(root):
                        self.fail("assembled invalid feature-map markers")
                    self.assertEqual({path: path.read_bytes() for path in originals}, originals)


if __name__ == "__main__":
    unittest.main()
