"""Consumer-visible boundaries exposed by the ticket's mutation report."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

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
