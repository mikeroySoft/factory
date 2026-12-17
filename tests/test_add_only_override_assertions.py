from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from textwrap import indent

from factory import gate
from tests.test_add_only_override import ROOT, git, repository, run_gate, working_directory


class AddOnlyAssertionTest(unittest.TestCase):
    def check_edit(self, before: str, after: str, *, bug: bool, accepted: bool) -> str:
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
            return report

    def check_protected(self, before: str, after: str, *, accepted: bool) -> None:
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
            with working_directory(repo):
                passed, reason, detail = gate.check_protected_paths(
                    "origin/main", add_only_override=True
                )
            self.assertEqual(passed, accepted, detail)
            if not accepted:
                self.assertEqual(reason, "add_only_paths", detail)

    def check_rejected_body(self, before: str, after: str) -> None:
        self.check_protected(
            "def test_old(self):\n" + indent(before, "    ") + "\n",
            "def test_old(self):\n" + indent(after, "    ") + "\n",
            accepted=False,
        )

    def test_removed_assignment_mutation_assertions(self) -> None:
        before = (
            "def test_remove_assignee(self):\n"
            "    remove_assignee()\n"
            '    self.assertEqual([argv[:3] for argv in self.mutations], [["gh", "issue", "comment"], ["gh", "issue", "edit"]])\n'
            '    self.assertIn("--remove-assignee", self.mutations[1])\n'
        )
        after = (
            "def test_remove_assignee(self):\n"
            "    remove_assignee()\n"
            '    self.assertIn("--remove-assignee", self.mutations[-1])\n'
        )
        for bug in (False, True):
            with self.subTest(bug=bug):
                self.check_edit(before, after, bug=bug, accepted=False)

    def test_real_97d88ac3_git_history_regression(self) -> None:
        probe = subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-e", "97d88ac3^:tests/test_actions.py"],
            capture_output=True,
            check=False,
        )
        if probe.returncode:
            self.skipTest("shallow clone lacks 97d88ac3^")
        before = git(ROOT, "show", "97d88ac3^:tests/test_actions.py")
        after = git(ROOT, "show", "97d88ac3:tests/test_actions.py")
        for bug in (False, True):
            with self.subTest(bug=bug):
                self.check_edit(before, after, bug=bug, accepted=False)

    def test_assertion_removal_and_changes(self) -> None:
        cases = [
            ("assert value == 1", "assert value"),
            ("self.assertEqual(value, 1)", "self.assertEqual(value, 2)"),
            ("self.fail('missing')", "pass"),
            ("assert value\nassert value", "assert value"),
            ("self.client.assert_called_once_with(value)", "pass"),
            ("client.assert_any_call(value)", "pass"),
            ("client.assert_has_calls(calls)", "pass"),
            ("client.assert_not_called()", "pass"),
            ("self.response.assert_valid(value)", "pass"),
            ("with pytest.raises(ValueError):\n    action()",
             "with pytest.raises(Exception):\n    action()"),
        ]
        for before, after in cases:
            with self.subTest(before=before):
                self.check_rejected_body(before, after)

    def test_pytest_assertion_calls_and_import_aliases(self) -> None:
        cases = [
            ("import pytest", "pytest"),
            ("import pytest as pt", "pt"),
            ("from pytest import {name}", ""),
            ("from pytest import {name} as check", "check"),
        ]
        for name, arguments in (
            ("warns", "UserWarning"),
            ("deprecated_call", ""),
            ("raises", "ValueError"),
            ("fail", "'missing'"),
        ):
            for imports, receiver in cases:
                imports = imports.format(name=name)
                call = f"{receiver}.{name}" if receiver in ("pytest", "pt") else receiver or name
                statement = f"{call}({arguments})"
                if name != "fail":
                    statement = f"with {statement}:\n    action()"
                before = imports + "\n\ndef test_old():\n" + indent(statement, "    ") + "\n"
                after = imports + "\n\ndef test_old():\n    action()\n"
                with self.subTest(name=name, imports=imports):
                    self.check_protected(before, after, accepted=False)

    def test_assertions_cannot_move_between_tests_or_rename_tests(self) -> None:
        before = "def test_old():\n    assert value\n\ndef test_other():\n    action()\n"
        edits = [
            "def test_renamed():\n    assert value\n\ndef test_other():\n    action()\n",
            "def _old():\n    assert value\n\ndef test_other():\n    action()\n",
            "def test_old():\n    action()\n\ndef _dead():\n    assert value\n\ndef test_other():\n    action()\n",
            "def test_old():\n    action()\n\ndef test_other():\n    assert value\n",
            "class TestMoved:\n    def test_old(self):\n        assert value\n\ndef test_other():\n    action()\n",
        ]
        for after in edits:
            for bug in (False, True):
                with self.subTest(after=after, bug=bug):
                    self.check_edit(before, after, bug=bug, accepted=False)

    def test_new_control_flow_cannot_hide_assertions(self) -> None:
        edits = [
            "if ready:\n    assert value",
            "match value:\n    case 1:\n        assert value",
            "try:\n    assert value\nexcept AssertionError:\n    pass",
            "try:\n    action()\nexcept ValueError:\n    assert value",
            "for item in items:\n    assert value",
            "while ready:\n    assert value",
        ]
        for after in edits:
            with self.subTest(after=after):
                self.check_rejected_body("assert value", after)

    def test_existing_control_flow_cannot_be_weakened(self) -> None:
        cases = [
            ("if ready:\n    assert value", "if False:\n    assert value"),
            ("match value:\n    case _:\n        assert value",
             "match value:\n    case 1:\n        assert value"),
            ("match value:\n    case item if ready:\n        assert value",
             "match value:\n    case item if False:\n        assert value"),
            ("try:\n    action()\nexcept ValueError:\n    assert value",
             "try:\n    action()\nexcept TypeError:\n    assert value"),
            ("try:\n    assert value\nexcept ValueError:\n    pass",
             "try:\n    assert value\nexcept Exception:\n    pass"),
            ("for item in items:\n    assert value", "for item in []:\n    assert value"),
            ("while ready:\n    assert value", "while False:\n    assert value"),
        ]
        for before, after in cases:
            with self.subTest(before=before, after=after):
                self.check_rejected_body(before, after)

    def test_early_exits_cannot_bypass_assertions(self) -> None:
        exits = [
            ("", "return"),
            ("", "self.skipTest('unavailable')"),
            ("import pytest\n", "pytest.skip('unavailable')"),
            ("import pytest as pt\n", "pt.skip('unavailable')"),
            ("from pytest import skip\n", "skip('unavailable')"),
            ("from pytest import skip as skip_test\n", "skip_test('unavailable')"),
        ]
        for imports, exit_statement in exits:
            for prefix in (
                exit_statement,
                "if unavailable:\n" + indent(exit_statement, "    "),
                "if unavailable:\n    if ready:\n" + indent(exit_statement, "        "),
            ):
                before = imports + "def test_old(self):\n    assert value\n"
                after = imports + "def test_old(self):\n" + indent(prefix, "    ") + "\n    assert value\n"
                with self.subTest(prefix=prefix):
                    self.check_protected(before, after, accepted=False)

    def test_skip_decorators_and_module_marks_cannot_disable_tests(self) -> None:
        decorators = [
            ("import unittest", "unittest.expectedFailure"),
            ("import pytest", "pytest.mark.xfail"),
            ("import unittest", "unittest.skip('unavailable')"),
            ("import unittest as ut", "ut.skip('unavailable')"),
            ("from unittest import skip", "skip('unavailable')"),
            ("from unittest import skip as skip_test", "skip_test('unavailable')"),
            ("import unittest", "unittest.skipIf(True, 'unavailable')"),
            ("from unittest import skipIf", "skipIf(True, 'unavailable')"),
            ("from unittest import skipIf as skip_if", "skip_if(True, 'unavailable')"),
            ("import unittest", "unittest.skipUnless(False, 'unavailable')"),
            ("from unittest import skipUnless", "skipUnless(False, 'unavailable')"),
            ("from unittest import skipUnless as skip_unless", "skip_unless(False, 'unavailable')"),
            ("import pytest", "pytest.mark.skip(reason='unavailable')"),
            ("import pytest as pt", "pt.mark.skip(reason='unavailable')"),
            ("from pytest import mark", "mark.skip(reason='unavailable')"),
            ("from pytest import mark as marks", "marks.skip(reason='unavailable')"),
            ("from pytest.mark import skip as skip_test", "skip_test(reason='unavailable')"),
            ("import pytest", "pytest.mark.skipif(True, reason='unavailable')"),
            ("from pytest import mark as marks", "marks.skipif(True, reason='unavailable')"),
        ]
        for imports, decorator in decorators:
            for scope in ("test", "class", "module"):
                if scope == "module" and "unittest" in imports:
                    continue
                if scope == "test":
                    body = "def test_old():\n    assert value\n"
                    after_body = "@" + decorator + "\n" + body
                elif scope == "class":
                    body = "class TestOld:\n    def test_old(self):\n        assert value\n"
                    after_body = "@" + decorator + "\n" + body
                else:
                    body = "def test_old():\n    assert value\n"
                    after_body = "pytestmark = " + decorator + "\n\n" + body
                with self.subTest(decorator=decorator, scope=scope):
                    self.check_protected(imports + "\n\n" + body,
                                         imports + "\n\n" + after_body,
                                         accepted=False)

    def test_class_and_module_pytestmark_assignments_cannot_disable_tests(self) -> None:
        for imports, marker in (
            ("import pytest", "pytest.mark.skip(reason='unavailable')"),
            ("import pytest as pt", "pt.mark.skipif(True, reason='unavailable')"),
            ("from pytest import mark as marks", "marks.skip(reason='unavailable')"),
        ):
            for scope in ("class", "module"):
                for assignment in ("assign", "annotated", "augment"):
                    prefix = "pytestmark = []\n" if assignment == "augment" else ""
                    change = {
                        "assign": f"pytestmark = [{marker}]\n",
                        "annotated": f"pytestmark: list = [{marker}]\n",
                        "augment": f"pytestmark += [{marker}]\n",
                    }[assignment]
                    test = "def test_old(self):\n    assert value\n"
                    if scope == "class":
                        before = imports + "\n\nclass TestOld:\n" + indent(prefix + test, "    ")
                        after = imports + "\n\nclass TestOld:\n" + indent(prefix + change + test, "    ")
                    else:
                        before = imports + "\n\n" + prefix + test
                        after = imports + "\n\n" + prefix + change + test
                    with self.subTest(scope=scope, assignment=assignment, imports=imports):
                        self.check_protected(before, after, accepted=False)

    def test_helper_assertions_remain_protected(self) -> None:
        before = "def check_result(value):\n    assert value\n\ndef test_old():\n    check_result(value)\n"
        after = "def check_result(value):\n    pass\n\ndef test_old():\n    check_result(value)\n"
        for bug in (False, True):
            with self.subTest(bug=bug):
                self.check_edit(before, after, bug=bug, accepted=False)

    def test_diagnostic_shows_readable_assertion_source(self) -> None:
        before = "def test_old():\n    assert value == 1\n"
        after = "def test_old():\n    assert value\n"
        for bug in (False, True):
            with self.subTest(bug=bug):
                report = self.check_edit(before, after, bug=bug, accepted=False)
                self.assertIn("assert value == 1", report)
                self.assertNotIn("Assert(test=", report)

    def test_additions_reordering_and_formatting(self) -> None:
        before = "def test_old(self):\n    assert value == 1\n    self.assertEqual(value, 1)\n"
        edits = [
            before + "    assert other\n",
            before + "\ndef test_new():\n    assert other\n",
            "def test_old(self):\n    self.assertEqual(\n        value, 1\n    )\n    assert value == 1\n",
            before.replace("    assert value == 1", "    value = prepare()\n    assert value == 1"),
        ]
        for after in edits:
            for bug in (False, True):
                with self.subTest(after=after, bug=bug):
                    self.check_edit(before, after, bug=bug, accepted=True)

    def test_unchanged_guards_and_with_wrapping_are_allowed(self) -> None:
        cases = [
            (
                "def test_old():\n    assert value\n",
                "def test_old():\n    with resource():\n        assert value\n",
            ),
            (
                "def test_old():\n    if ready:\n        assert value\n        assert other\n",
                "def test_old():\n    if ready:\n        assert other\n        assert value\n    prepare()\n",
            ),
            (
                "def check_result(value):\n    assert value\n\ndef test_old():\n    assert other\n",
                "def check_result(value):\n    prepare(); assert value\n\ndef test_old():\n    assert other\n",
            ),
        ]
        for before, after in cases:
            for bug in (False, True):
                with self.subTest(after=after, bug=bug):
                    self.check_edit(before, after, bug=bug, accepted=True)

    def test_malformed_pure_addition_does_not_require_ast_parsing(self) -> None:
        before = "def test_old():\n    assert value\n"
        after = before + "\ndef test_in_progress(\n"
        for bug in (False, True):
            with self.subTest(bug=bug):
                self.check_edit(before, after, bug=bug, accepted=True)
