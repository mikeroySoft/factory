"""Release coverage for generated feature-map documents."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from factory import changelog, gate, release
from tests import test_release


class FragmentReleaseRevisionTest(unittest.TestCase):
    def fixture(self) -> test_release.ReleaseTest:
        fixture = test_release.ReleaseTest(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_release_branch_assembles_and_stages_feature_documents(self) -> None:
        fixture = self.fixture()
        markers = "<!-- feature-map:start -->\nstale\n<!-- feature-map:end -->"
        readme = fixture.repo / "README.md"
        readme.write_text(f"{readme.read_text()}\n{markers}\n")
        (fixture.repo / "AGENTS.md").write_text(f"# Agents\n\n{markers}\n")
        fragments = fixture.repo / "feature-map.d"
        fragments.mkdir()
        row = "| Release fragments | `factory/release.py` | `tests/test_fragment_release_revision.py` | `test` |"
        (fragments / "973.md").write_text(f"{row}\n")
        fixture.git(fixture.repo, "add", "README.md", "AGENTS.md", "feature-map.d/973.md")
        fixture.git(fixture.repo, "commit", "-q", "-m", "add feature map fragment")
        fixture.tag_and_advance({"human_rate": 0.0, "first_pass": 1.0, "tickets": 1})
        fixture.events()

        with mock.patch.object(release, "_pulls", return_value=[]), \
                mock.patch.object(release, "_open_pull", return_value={"number": 12}), \
                mock.patch.object(release, "ci_passes", return_value=True), \
                mock.patch.object(release, "gate_passes", return_value=True):
            result = release.run(fixture.cfg)

        self.assertIn("opened release PR #12 for v0.0.2", result)
        branch = "release/v0.0.2"
        generated_agents = fixture.git(fixture.origin, "show", f"{branch}:AGENTS.md")
        generated_readme = fixture.git(fixture.origin, "show", f"{branch}:README.md")
        self.assertIn(row, generated_agents)
        self.assertIn(row, generated_readme)
        self.assertNotIn("stale", generated_agents + generated_readme)
        self.assertIn("factory@v0.0.2   # a specific release", generated_readme)
        changed = fixture.git(
            fixture.origin, "diff-tree", "--no-commit-id", "--name-only", "-r", branch
        ).splitlines()
        self.assertIn("AGENTS.md", changed)
        self.assertIn("README.md", changed)

    def test_exact_retry_is_noop_but_a_different_version_is_rejected(self) -> None:
        fixture = self.fixture()
        version = fixture.repo / "factory" / "__init__.py"
        version.write_text('__version__ = "0.0.2"\n')
        with self.assertRaisesRegex(ValueError, "does not contain version 0.0.1"):
            release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        version.write_text('__version__ = "0.0.1"\n')

        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        paths = (
            version,
            fixture.repo / "CHANGELOG.md",
            fixture.repo / "README.md",
            fixture.repo / "docs" / "index.html",
        )
        released = {path: path.read_bytes() for path in paths}

        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        self.assertEqual(released, {path: path.read_bytes() for path in paths})

        version.write_text('__version__ = "9.9.9"\n')
        with self.assertRaisesRegex(ValueError, "does not contain version 0.0.1"):
            release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

    def test_gate_approved_crlf_migration_releases_exact_bytes_and_retries_as_noop(self) -> None:
        fixture = self.fixture()
        document = fixture.repo / "CHANGELOG.md"
        legacy = b"- Legacy entry (#42).\r\n"
        suffix = "## 0.0.1 — 2026-01-01\r\n\r\n- Older entry (#1).\r\n".encode()
        prefix = b"# Changelog\r\n\r\n## Unreleased\r\n\r\n"
        document.write_bytes(prefix + legacy + suffix)
        fixture.git(fixture.repo, "add", "CHANGELOG.md")
        fixture.git(fixture.repo, "commit", "-q", "-m", "CRLF legacy notes")
        fixture.git(fixture.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        fragments = fixture.repo / "changelog.d"
        fragments.mkdir()
        (fragments / ".gitkeep").touch()
        (fragments / "migrated.md").write_bytes(legacy)
        (fragments / "43.md").write_bytes(b"- New entry (#43).\n")
        document.write_bytes(prefix + suffix)
        self.assertEqual(gate.check_changelog_fragments("origin/main", fixture.repo), (True, ""))

        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

        rendered = document.read_bytes()
        self.assertTrue(rendered.startswith(b"# Changelog\r\n\r\n## Unreleased\r\n\n## 0.0.2 "))
        self.assertIn(legacy + b"- New entry (#43).\n\n" + suffix, rendered)
        self.assertEqual({path.name for path in fragments.iterdir()}, {".gitkeep"})
        self.assertIn("<li>Legacy entry (#42).</li>", (fixture.repo / "docs/index.html").read_text())
        before = {path: path.read_bytes() for path in (
            document, fixture.repo / "factory/__init__.py",
            fixture.repo / "README.md", fixture.repo / "docs/index.html",
        )}
        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_crlf_existing_version_is_noop_or_rejects_pending_notes_and_duplicates(self) -> None:
        for heading in ("## 1.0", "## 1.0 — 2026-12-03"):
            for pending in ("none", "inline", "fragment", "duplicate"):
                with self.subTest(heading=heading, pending=pending), \
                        tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    inline = "- Pending (#42).\r\n\r\n" if pending == "inline" else ""
                    text = f"## Unreleased \t\r\n\r\n{inline}{heading}\r\n\r\n- Released\r\n"
                    if pending == "duplicate":
                        text += f"\r\n{heading}\r\n"
                    document = root / "CHANGELOG.md"
                    document.write_bytes(text.encode())
                    if pending == "fragment":
                        (root / "changelog.d").mkdir()
                        (root / "changelog.d/42.md").write_text("- Pending (#42).\n")
                    if pending == "none":
                        self.assertEqual(
                            changelog.render_changelog(root, "1.0", date(2026, 12, 3)),
                            (text, []),
                        )
                    else:
                        error = "duplicate 1.0" if pending == "duplicate" else "pending release notes"
                        with self.assertRaisesRegex(ValueError, error):
                            changelog.render_changelog(root, "1.0", date(2026, 12, 3))

    def test_crlf_inline_release_preserves_entry_bytes_without_an_extra_blank_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            notes = "- Legacy entry (#42).\r\n"
            (root / "CHANGELOG.md").write_bytes(f"## Unreleased\r\n\r\n{notes}".encode())
            self.assertEqual(
                changelog.render_changelog(root, "1.0", date(2026, 12, 3)),
                ("## Unreleased\r\n\n## 1.0 — 2026-12-03\n\n" + notes, []),
            )

    def test_new_version_without_rendered_release_is_not_an_idempotent_retry(self) -> None:
        fixture = self.fixture()
        (fixture.repo / "factory/__init__.py").write_text('__version__ = "0.0.2"\n')
        document = fixture.repo / "CHANGELOG.md"
        document.write_text("# Changelog\n\n## Unreleased\n\n")
        paths = (
            fixture.repo / "factory/__init__.py", document,
            fixture.repo / "README.md", fixture.repo / "docs/index.html",
        )
        before = {path: path.read_bytes() for path in paths}

        with self.assertRaisesRegex(ValueError, "does not contain version 0.0.1"):
            release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_version_bump_preserves_the_minimum_supported_version(self) -> None:
        fixture = self.fixture()
        version = fixture.repo / fixture.cfg.release_version_file
        version.write_text(
            '__version__ = "0.0.1"\n'
            'MIN_SUPPORTED_VERSION = "0.0.1"\n'
        )

        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

        self.assertEqual(
            version.read_text(),
            '__version__ = "0.0.2"\n'
            'MIN_SUPPORTED_VERSION = "0.0.1"\n',
        )
        self.assertIn("## 0.0.2 — ", (fixture.repo / "CHANGELOG.md").read_text())
        self.assertIn(
            "factory@v0.0.2   # a specific release",
            (fixture.repo / "README.md").read_text(),
        )

    def test_exact_retry_rejects_duplicate_new_versions_without_writes(self) -> None:
        fixture = self.fixture()
        release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")
        version = fixture.repo / fixture.cfg.release_version_file
        version.write_text(
            '__version__ = "0.0.2"\n'
            'MIN_SUPPORTED_VERSION = "0.0.2"\n'
        )
        paths = (
            version, fixture.repo / "CHANGELOG.md",
            fixture.repo / "README.md", fixture.repo / "docs/index.html",
        )
        before = {path: path.read_bytes() for path in paths}

        with self.assertRaisesRegex(ValueError, "does not contain version 0.0.1"):
            release._update_release_files(fixture.cfg, fixture.repo, "0.0.1", "0.0.2")

        self.assertEqual(before, {path: path.read_bytes() for path in paths})


if __name__ == "__main__":
    unittest.main()
