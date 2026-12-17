from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.test_add_only_override import ROOT, git, repository, run_gate


class AddOnlyAssertionTest(unittest.TestCase):
    def check_edit(self, before: str, after: str, *, bug: bool, accepted: bool) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            repo = repository(Path(directory))
            path = repo / "tests" / "test_old.py"
            path.write_text(before)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "baseline assertions")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            path.write_text(after)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "worker edit")
            flags = ["--add-only-override"]
            if bug:
                flags += ["--bug", "--no-repro-test", "assertion protection fixture"]
            code, report = run_gate(repo, *flags)
            if accepted:
                self.assertEqual(code, 0, report)
            else:
                self.assertNotEqual(code, 0, report)
                self.assertIn("- protected-paths: FAIL", report)

    def test_real_97d88ac3_regression(self) -> None:
        # Exact before/after blobs of the +1/-2 assertion edit from PR #1252.
        before = git(ROOT, "show", "97d88ac3^:tests/test_actions.py") + "\n"
        after = git(ROOT, "show", "97d88ac3:tests/test_actions.py") + "\n"
        for bug in (False, True):
            with self.subTest(bug=bug):
                self.check_edit(before, after, bug=bug, accepted=False)

    def test_assertion_removal_and_changes(self) -> None:
        cases = [
            ("assert value == 1", "assert value"),
            ("self.assertEqual(value, 1)", "self.assertEqual(value, 2)"),
            ("self.fail('missing')", "pass"),
            ("assert value\n    assert value", "assert value"),
            ("with pytest.raises(ValueError):\n        action()", "with pytest.raises(Exception):\n        action()"),
        ]
        for before, after in cases:
            for bug in (False, True):
                with self.subTest(before=before, bug=bug):
                    self.check_edit("def test_old(self):\n    " + before + "\n",
                                    "def test_old(self):\n    " + after + "\n",
                                    bug=bug, accepted=False)

    def test_additions_reordering_and_formatting(self) -> None:
        before = "def test_old(self):\n    assert value == 1\n    self.assertEqual(value, 1)\n"
        edits = [
            before + "    assert other\n",
            before + "\ndef test_new():\n    assert other\n",
            "def test_old(self):\n    self.assertEqual(\n        value, 1\n    )\n    if ready:\n        assert value == 1\n",
        ]
        for after in edits:
            for bug in (False, True):
                with self.subTest(after=after, bug=bug):
                    self.check_edit(before, after, bug=bug, accepted=True)
