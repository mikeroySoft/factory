from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from factory import gate
from tests.test_add_only_override import git, repository, working_directory


class ScopedAddOnlyGateTest(unittest.TestCase):
    def check_edit(self, source, scope, expected_tests, expected_paths=True):
        with tempfile.TemporaryDirectory() as directory:
            repo = repository(Path(directory))
            (repo / "tests/test_old.py").write_text(source)
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "edit")
            with working_directory(repo):
                self.assertEqual(gate.check_existing_tests("origin/main", add_only_scope=scope)[0], expected_tests)
                self.assertEqual(gate.check_protected_paths("origin/main", add_only_override=True, add_only_scope=scope)[0], expected_paths)

    def test_three_inserted_lines_need_exactly_three_authorizations(self):
        source = "def test_old():\n    x = 1\n    y = 2\n    assert x < y\n    assert True\n"
        self.check_edit(source, [f"tests/test_old.py:{n}" for n in (2, 3, 4)], True)
        self.check_edit(source, ["tests/test_old.py:2", "tests/test_old.py:3"], False)

    def test_test_id_aliases(self):
        for selector in ("tests.test_old.test_old", "tests/test_old.py::test_old"):
            self.check_edit("def test_old():\n    x = 1\n    assert True\n", [f"{selector}:2"], True)

    def test_replacement_needs_both_line_coordinates(self):
        source = "def test_old():\n    x = 1\n    assert False\n"
        self.check_edit(source, ["tests/test_old.py:3"], False, False)
        self.check_edit(source, ["tests/test_old.py:2", "tests/test_old.py:3"], True)

    def test_unscoped_other_test_edit_is_not_exempt(self):
        self.check_edit("def test_old():\n    x = 1\n    assert False\n", ["tests/test_old.py:2"], False)

    def test_bad_scope_fails_closed(self):
        for scope in ([], ["bad"], ["tests/test_old.py:0"], ["missing.test:2"], ["tests.test_old.test_old:99"]):
            self.check_edit("def test_old():\n    assert False\n", scope, False, False)

    def test_scope_absent_retains_legacy_behavior(self):
        self.check_edit("def test_old():\n    assert False\n", None, False)

    def test_structural_and_protected_changes_are_not_exempt(self):
        for operation in ("mode", "delete", "protected"):
            with tempfile.TemporaryDirectory() as directory:
                repo = repository(Path(directory))
                if operation == "mode":
                    (repo / "tests/test_old.py").chmod(0o755)
                elif operation == "delete":
                    (repo / "tests/test_old.py").unlink()
                else:
                    (repo / ".factory.toml").write_text("[gate]\n")
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "edit")
                with working_directory(repo):
                    self.assertFalse(gate.check_protected_paths("origin/main", add_only_override=True, add_only_scope=["tests/test_old.py:2"])[0])


if __name__ == "__main__":
    unittest.main()
