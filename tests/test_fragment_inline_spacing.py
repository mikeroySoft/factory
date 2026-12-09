"""Release notes preserve all but the heading's first blank line."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from factory import changelog


class InlineSpacingTest(unittest.TestCase):
    def test_release_preserves_extra_blank_lines_and_line_endings(self) -> None:
        for newline in ("\n", "\r\n"):
            for blanks in (0, 1, 2, 3):
                with self.subTest(newline=repr(newline), blanks=blanks), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    heading = "## Unreleased" + newline
                    body = newline * blanks + "- Inline note" + newline
                    suffix = "## 0.1 — 2026-01-01\n\n- Old\n"
                    (root / "CHANGELOG.md").write_bytes((heading + body + suffix).encode())
                    rendered, consumed = changelog.render_changelog(root, "0.2", date(2026, 12, 9))
                    remaining = newline * max(0, blanks - 1) + "- Inline note" + newline
                    separator = "" if remaining.endswith("\n\n") else "\n"
                    self.assertEqual(rendered, heading + "\n## 0.2 — 2026-12-09\n\n" + remaining + separator + suffix)
                    self.assertEqual(consumed, [])
