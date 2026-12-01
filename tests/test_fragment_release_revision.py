"""Release coverage for generated feature-map documents."""

from __future__ import annotations

import unittest
from unittest import mock

from factory import release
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


if __name__ == "__main__":
    unittest.main()
