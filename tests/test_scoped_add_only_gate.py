from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from factory import gate
from tests.test_add_only_override import git, repository, working_directory


class ScopedAddOnlyGateTest(unittest.TestCase):
    def check_edit(self, source, scope, expected_tests, expected_paths=True, base_source=None):
        with tempfile.TemporaryDirectory() as directory:
            repo = repository(Path(directory))
            if base_source is not None:
                (repo / "tests/test_old.py").write_text(base_source)
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "test baseline")
                git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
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
        self.check_edit(source, ["base:tests/test_old.py:2", "tests/test_old.py:2",
                                 "tests/test_old.py:3"], True)

    def test_unscoped_other_test_edit_is_not_exempt(self):
        self.check_edit("def test_old():\n    x = 1\n    assert False\n", ["tests/test_old.py:2"], False, False)

    def test_bad_scope_fails_closed(self):
        for scope in ([], ["bad"], ["tests/test_old.py:0"], ["missing.test:2"], ["tests.test_old.test_old:99"]):
            self.check_edit("def test_old():\n    assert False\n", scope, False, False)

    def test_disjoint_existing_test_deletion_still_fails(self):
        baseline = "def test_old():\n    assert True\n\n\ndef test_other():\n    assert True\n"
        source = "def test_old():\n    x = 1\n    assert True\n"
        self.check_edit(source, ["tests/test_old.py:2"], False, False, baseline)

    def test_class_decorator_is_not_a_whole_class_exemption(self):
        baseline = "@original\nclass Tests:\n    def test_old(self):\n        assert True\n"
        source = "@changed\nclass Tests:\n    def test_old(self):\n        assert False\n"
        self.check_edit(source, ["tests/test_old.py::Tests::test_old:1"],
                        False, False, baseline)
        self.check_edit(source, ["base:tests/test_old.py::Tests::test_old:1",
                                 "tests/test_old.py::Tests::test_old:1",
                                 "base:tests/test_old.py::Tests::test_old:4",
                                 "tests/test_old.py::Tests::test_old:4"],
                        True, True, baseline)

    def test_rust_id_is_exact_line_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = repository(Path(directory))
            path = repo / "tests/check.rs"
            path.write_text("#[test]\nfn old() {\n    assert!(true);\n}\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "rust baseline")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            path.write_text("#[test]\nfn old() {\n    let x = true;\n    assert!(true);\n}\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "rust edit")
            with working_directory(repo):
                self.assertTrue(gate.check_existing_tests(
                    "origin/main", add_only_scope=["crate::old:3"])[0])
                self.assertFalse(gate.check_existing_tests(
                    "origin/main", add_only_scope=["crate::old:4"])[0])

    def test_head_scope_never_restores_same_numbered_base_line(self):
        for selector in ("tests/test_old.py", "tests.test_old.test_old"):
            with self.subTest(selector=selector):
                self.check_edit("def test_old():\n    x = 1\n",
                                [f"{selector}:2"], False, False)

    def test_base_and_head_lines_require_separate_entries(self):
        source = "def test_old():\n    assert False\n"
        for selector in ("tests/test_old.py", "tests/test_old.py::test_old"):
            with self.subTest(selector=selector):
                self.check_edit(source, [f"{selector}:2"], False, False)
                self.check_edit(source, [f"base:{selector}:2"], False, False)
                self.check_edit(source, [f"base:{selector}:2", f"{selector}:2"], True)

    def test_line_bounds_are_checked_only_in_the_cited_revision(self):
        baseline = "def test_old():\n    assert True\n    assert 1\n"
        source = "def test_old():\n    assert True\n"
        for selector in ("tests/test_old.py", "tests.test_old.test_old"):
            with self.subTest(selector=selector):
                self.check_edit(source, [f"base:{selector}:3"], True, True, baseline)
                self.check_edit(source, [f"{selector}:3"], False, False, baseline)
                self.check_edit(baseline, [f"{selector}:3"], True)
                self.check_edit(baseline, [f"base:{selector}:3"], False, False)

    def test_rust_closing_line_can_be_authorized_by_test_id(self):
        for baseline, source, line in (
            ("#[test]\nfn old() { assert!(true); }\n",
             "#[test]\nfn old() { assert!(false); }\n", 2),
            ("#[test]\nfn old() {\n    assert!(true); }\n",
             "#[test]\nfn old() {\n    assert!(false); }\n", 3),
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as directory:
                repo = repository(Path(directory))
                path = repo / "tests/check.rs"
                path.write_text(baseline)
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "rust baseline")
                git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
                path.write_text(source)
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "rust replacement")
                scope = [f"base:base::old:{line}", f"base::old:{line}"]
                with working_directory(repo):
                    self.assertTrue(gate.check_existing_tests(
                        "origin/main", add_only_scope=scope)[0])
                    self.assertTrue(gate.check_protected_paths(
                        "origin/main", add_only_override=True, add_only_scope=scope)[0])

    def test_scope_absent_retains_legacy_behavior(self):
        self.check_edit("def test_old():\n    assert False\n", None, False)

    def test_structural_and_protected_changes_are_not_exempt(self):
        for operation in ("mode", "delete", "protected", "binary", "rename"):
            with tempfile.TemporaryDirectory() as directory:
                repo = repository(Path(directory))
                if operation == "mode":
                    (repo / "tests/test_old.py").chmod(0o755)
                elif operation == "delete":
                    (repo / "tests/test_old.py").unlink()
                elif operation == "binary":
                    (repo / "tests/test_old.py").write_bytes(b"\0binary")
                elif operation == "rename":
                    (repo / "tests/test_old.py").rename(repo / "tests/test_new.py")
                else:
                    (repo / ".factory.toml").write_text("[gate]\n")
                git(repo, "add", "-A")
                git(repo, "commit", "-qm", "edit")
                with working_directory(repo):
                    self.assertFalse(gate.check_protected_paths("origin/main", add_only_override=True, add_only_scope=["tests/test_old.py:2"])[0])


class ScopedGateCliTest(unittest.TestCase):
    def test_three_lines_across_files_and_non_bug_protected_tests(self):
        from tests.test_add_only_override import run_gate

        with tempfile.TemporaryDirectory() as directory:
            repo = repository(Path(directory))
            other = repo / "tests/test_other.py"
            other.write_text("def test_other():\n    assert True\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "second baseline")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            (repo / "tests/test_old.py").write_text(
                "def test_old():\n    x = 1\n    y = 2\n    assert True\n"
            )
            other.write_text("def test_other():\n    z = 3\n    assert True\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "three inserted lines")
            args = ["--add-only-override"]
            for entry in ("tests/test_old.py:2", "tests/test_old.py:3", "tests/test_other.py:2"):
                args += ["--add-only-scope", entry]
            code, report = run_gate(repo, *args)
            self.assertEqual(code, 0, report)
            code, report = run_gate(repo, *args[:-2])
            self.assertEqual(code, 1, report)
            self.assertIn("- protected-tests: FAIL", report)


if __name__ == "__main__":
    unittest.main()
