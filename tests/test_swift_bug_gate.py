"""Swift bug repro discovery/protection works without a Swift toolchain on the gate host."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from factory import config, dispatch, gate

PACKAGE = "packages/Kit"
TEST_PATH = f"{PACKAGE}/Tests/KitTests/CardTests.swift"
SOURCE = '''import XCTest
import Testing

final class LegacyTests: XCTestCase {
    func testExpired() async throws {
        XCTAssertTrue(expired())
        let braces = #"{ not a body }"#
    }
    func helper() {}
}

@Suite("Card { lifetime }")
struct HomeMedicineCardTests {
    @Test
    func hiddenAfter24h() { #expect(expired()) }

    @Test(
        "dose boundaries",
        arguments: [23, 24, 25]
    )
    func boundary(hours: Int) async throws {
        #expect(expired(hours))
    }
}

@Test func topLevel() { #expect(expired()) }
// @Test func commentedOut() {}
/* outer /* nested */ @Test func notATest() {} */
let example = """
@Test func stringNotATest() { }
"""
'''


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def snapshot(repo: Path, message: str) -> None:
    git(repo, "add", ".")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", message)


@contextmanager
def repository():
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory)
        git(repo, "init", "-qb", "main")
        git(repo, "remote", "add", "origin", "git@github.com:acme/widgets.git")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.com")
        path = repo / TEST_PATH
        path.parent.mkdir(parents=True)
        (repo / PACKAGE / "Package.swift").write_text("// swift-tools-version: 6.0\n")
        (repo / ".factory.toml").write_text(
            '[[gate.check]]\nname = "swift-tests"\n'
            f'run = [{sys.executable!r}, "scripts/gate-env.py", "{PACKAGE}", "swift", "test"]\n'
            'exclusive = true\n'
        )
        scripts = repo / "scripts"
        scripts.mkdir()
        # Runs in both real git checkouts; validates the configured wrapper and Swift selection.
        (scripts / "gate-env.py").write_text(
            "import re, sys\nfrom pathlib import Path\n"
            f"assert sys.argv[1:4] == [{PACKAGE!r}, 'swift', 'test'], sys.argv\n"
            "assert sys.argv[4] == '--filter', sys.argv\n"
            "assert re.search(sys.argv[5], 'KitTests.HomeMedicineCardTests/hiddenAfter24h()')\n"
            "state = Path(sys.argv[1], 'value.txt').read_text()\n"
            "print('error: missing API' if state == 'compile-error' else state)\n"
            "raise SystemExit(0 if state == 'green' else 1)\n"
        )
        (repo / PACKAGE / "value.txt").write_text("red")
        snapshot(repo, "base")
        base = git(repo, "rev-parse", "HEAD")
        previous = Path.cwd()
        os.chdir(repo)
        try:
            with mock.patch.multiple(
                gate, cfg=mock.DEFAULT, GPU_LOCK=mock.DEFAULT, LEAK_RE=mock.DEFAULT,
                GPU_CHECKS=mock.DEFAULT, CHECK_TIMEOUT=mock.DEFAULT, create=True,
            ):
                gate.configure(config.load(repo))
                yield repo, base
        finally:
            os.chdir(previous)


class SwiftBugGateTest(unittest.TestCase):
    def test_discovers_swiftpm_xctest_and_testing_handoff_ids(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            # Swift outside a manifest-owned Tests directory is not a test.
            (repo / PACKAGE / "Sources").mkdir()
            (repo / PACKAGE / "Sources" / "Example.swift").write_text(SOURCE)
            (repo / "Tests").mkdir()
            (repo / "Tests" / "NotAPackage.swift").write_text(SOURCE)
            snapshot(repo, "Swift tests")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual(
                {record["qualified"] for record in records.values()},
                {"LegacyTests.testExpired", "HomeMedicineCardTests.hiddenAfter24h",
                 "HomeMedicineCardTests.boundary", "topLevel"},
            )
            for test_id in ("LegacyTests.testExpired", "HomeMedicineCardTests.hiddenAfter24h",
                            "HomeMedicineCardTests.boundary", "topLevel"):
                for alias in (test_id, f"{PACKAGE}::{test_id}"):
                    flags = dispatch.gate_flags(None, {"bug"}, "", f"Repro test: {alias}")
                    matches = [r for r in records.values()
                               if gate._matches_test_id(flags["repro_test"], r)]
                    self.assertEqual(len(matches), 1, alias)
                    self.assertEqual(matches[0]["package"], PACKAGE)

    def test_swift_runner_keeps_matching_check_prefix_and_exclusivity(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "Swift tests")
            records, _ = gate._tests_at("HEAD")
            self.assertTrue(records, "Swift tests were not discovered")
            for record in records.values():
                command, exclusive = gate._repro_command(record["qualified"], record)
                self.assertEqual(command[:-2], gate.cfg.checks[0].run)
                self.assertEqual(command[-2], "--filter")
                selector = record["qualified"].replace(".", "/")
                self.assertRegex(f"KitTests.{selector}()", command[-1])
                self.assertNotRegex(f"KitTests.{selector}Extra()", command[-1])
                self.assertTrue(exclusive)
                self.assertNotIn("cargo", command)
                self.assertEqual(
                    gate._repro_command(f"{PACKAGE}::{record['qualified']}", record),
                    (command, exclusive),
                )
            record = next(iter(records.values()))
            gate.cfg.checks = [config.Check(name="other", run=["swift", "test", "--package-path=other"]),
                               config.Check(name="correct", run=["swift", "test", "--package-path", PACKAGE])]
            command, exclusive = gate._repro_command(record["qualified"], record)
            self.assertEqual(command[:-2], gate.cfg.checks[1].run)
            self.assertFalse(exclusive)
            gate.cfg.checks = []
            command, exclusive = gate._repro_command(record["qualified"], record)
            self.assertEqual(command[:4], ["swift", "test", "--package-path", PACKAGE])
            self.assertFalse(exclusive)

    def test_swift_reproduction_preserves_before_and_head_verdicts(self):
        for before, after, expected in (
            ("red", "green", [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")]),
            ("compile-error", "green", [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")]),
            ("green", "green", [("bug-repro-before", "FAIL")]),
            ("red", "red", [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "FAIL")]),
        ):
            with self.subTest(before=before, after=after), repository() as (repo, base):
                (repo / PACKAGE / "value.txt").write_text(before)
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "test first")
                (repo / PACKAGE / "value.txt").write_text(after)
                (repo / "fix.txt").write_text("fix commit")
                snapshot(repo, "fix")
                # Resource admission is covered elsewhere; this fixture exercises the real runner.
                gate.GPU_CHECKS = set()
                results = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
                self.assertEqual([(n, s) for n, s, _ in results], expected, results)

    def test_swift_timeout_and_worktree_failure_are_not_red(self):
        for ran, code in ((True, 124), (False, 1)):
            with self.subTest(ran=ran, code=code), repository() as (repo, base):
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "test first")
                (repo / "fix.txt").write_text("fix commit")
                snapshot(repo, "fix")
                gate.GPU_CHECKS = set()
                proc = subprocess.CompletedProcess([], code, "failure", "")
                with mock.patch.object(gate, "_run_at", return_value=(proc, ran)):
                    result = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
                self.assertEqual(result, [("bug-repro-before", "FAIL", "failure")])

    def test_existing_swift_functions_and_enclosing_suite_are_protected(self):
        for original, replacement in (
            ("XCTAssertTrue(expired())", "XCTAssertTrue(true)"),
            (("    func testExpired() async throws {\n        XCTAssertTrue(expired())\n"
              '        let braces = #"{ not a body }"#\n    }\n'), ""),
            ("#expect(expired(hours))", "#expect(true)"),
            ("@Test\n    func hiddenAfter24h() { #expect(expired()) }", ""),
            ('@Suite("Card { lifetime }")', '@Suite(.disabled("hide failure"))'),
            ('arguments: [23, 24, 25]', 'arguments: [23]'),
            ("final class LegacyTests: XCTestCase", "final class LegacyTests"),
        ):
            with self.subTest(replacement=replacement), repository() as (repo, _):
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "existing tests")
                base = git(repo, "rev-parse", "HEAD")
                (repo / TEST_PATH).write_text(SOURCE.replace(original, replacement))
                snapshot(repo, "change test")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn(TEST_PATH, detail)
                self.assertTrue(gate.check_existing_tests(base, frozenset({TEST_PATH}))[0])

    def test_changed_or_deleted_repro_still_fails_at_head(self):
        for source, diagnostic in (("", "is missing at HEAD"),
                                   (SOURCE.replace("#expect(expired())", "#expect(true)"),
                                    "reproduction test changed at HEAD")):
            with self.subTest(diagnostic=diagnostic), repository() as (repo, base):
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "test first")
                (repo / TEST_PATH).write_text(source)
                (repo / PACKAGE / "value.txt").write_text("green")
                snapshot(repo, "remove or weaken repro")
                gate.GPU_CHECKS = set()
                results = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
                self.assertEqual([(n, s) for n, s, _ in results],
                                 [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "FAIL")])
                self.assertIn(diagnostic, results[-1][2])

    def test_root_package_nested_suites_and_module_qualified_attributes(self):
        with repository() as (repo, base):
            (repo / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            path = repo / "Tests" / "RootTests" / "Nested.swift"
            path.parent.mkdir(parents=True)
            path.write_text(
                "@Testing.Suite struct Outer {\n"
                "    @Suite struct Inner {\n"
                "        @Testing.Test(arguments: [1, 2])\n"
                "        func boundary(value: Int) { #expect(value > 0) }\n"
                "    }\n}\n"
            )
            snapshot(repo, "root package tests")
            self.assertEqual(gate._tests_at(base), ({}, ""))
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual(len(records), 1)
            record = next(iter(records.values()))
            self.assertEqual(record["qualified"], "Outer.Inner.boundary")
            self.assertEqual(record["package"], ".")
            gate.cfg.checks = [config.Check(name="root", run=["swift", "test"])]
            command, _ = gate._repro_command("./::Outer.Inner.boundary", record)
            self.assertEqual(command[:-2], ["swift", "test"])
            self.assertRegex("RootTests.Outer/Inner/boundary(value:)/Nested.swift:4:9", command[-1])
            self.assertNotRegex("RootTests.Outer.Inner/boundary(value:)", command[-1])

    def test_existing_filters_cannot_select_an_unrelated_passing_test(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "Swift tests")
            records, _ = gate._tests_at("HEAD")
            self.assertTrue(records)
            record = next(iter(records.values()))
            gate.cfg.checks = [config.Check(
                name="filtered", run=["swift", "test", "--package-path", PACKAGE,
                                      "--filter", "unrelated", "--filter=other", "--parallel"],
            )]
            command, _ = gate._repro_command(record["qualified"], record)
            self.assertEqual(
                command[:-2], ["swift", "test", "--package-path", PACKAGE, "--parallel"],
            )

    def test_compilation_guard_changes_cannot_disable_existing_tests(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "Swift tests")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).write_text("#if false\n" + SOURCE + "\n#endif\n")
            snapshot(repo, "disable tests")
            passed, detail = gate.check_existing_tests(base)
            self.assertFalse(passed)
            self.assertIn("modified", detail)

    def test_indirect_and_extension_xctests_are_discovered_and_protected(self):
        inherited = "func testInherited() { XCTAssertTrue(expired()) }"
        extension = "func testInExtension() { XCTAssertTrue(expired()) }"
        source = (
            f"final class LegacyTests: ProjectTestCase {{ {inherited} }}\n"
            f"extension LegacyTests {{ {extension} }}\n"
        )
        for method in (inherited, extension):
            for replacement in ("", method.replace("expired()", "true")):
                with self.subTest(method=method, replacement=replacement), repository() as (repo, _):
                    (repo / TEST_PATH).write_text(source)
                    snapshot(repo, "existing inherited and extension tests")
                    base = git(repo, "rev-parse", "HEAD")
                    records, error = gate._tests_at("HEAD")
                    self.assertEqual(error, "")
                    self.assertEqual(
                        {r["qualified"] for r in records.values()},
                        {"LegacyTests.testInherited", "LegacyTests.testInExtension"},
                    )
                    for record in records.values():
                        test_id = f"{PACKAGE}::{record['qualified']}"
                        flags = dispatch.gate_flags(None, {"bug"}, "", f"Repro test: {test_id}")
                        self.assertTrue(gate._matches_test_id(flags["repro_test"], record))
                        command, _ = gate._repro_command(test_id, record)
                        self.assertRegex(
                            "KitTests." + record["qualified"].replace(".", "/"), command[-1],
                        )
                    (repo / TEST_PATH).write_text(source.replace(method, replacement))
                    snapshot(repo, "weaken or delete XCTest")
                    passed, detail = gate.check_existing_tests(base)
                    self.assertFalse(passed, detail)
                    self.assertIn("LegacyTests.test", detail)

    def test_overloads_and_conditional_duplicates_cannot_overwrite_protection(self):
        first = "@Test(arguments: [1]) func boundary(value: Int) { #expect(value > 0) }"
        second = '@Test(arguments: ["a"]) func boundary(value: String) { #expect(!value.isEmpty) }'
        for declarations in (f"{first}\n{second}", f"#if os(Linux)\n{first}\n#else\n{second}\n#endif"):
            source = f"@Suite struct Boundaries {{\n{declarations}\n}}\n"
            for replacement in ("", first.replace("value > 0", "true")):
                with (
                    self.subTest(declarations=declarations, replacement=replacement),
                    repository() as (repo, _),
                ):
                    (repo / TEST_PATH).write_text(source)
                    snapshot(repo, "existing overloads")
                    base = git(repo, "rev-parse", "HEAD")
                    records, error = gate._tests_at("HEAD")
                    self.assertEqual(error, "")
                    self.assertEqual(len(records), 2)
                    self.assertTrue(all(
                        gate._matches_test_id("Boundaries.boundary", r) for r in records.values()
                    ))
                    (repo / TEST_PATH).write_text(source.replace(first, replacement))
                    snapshot(repo, "weaken or delete first overload")
                    passed, detail = gate.check_existing_tests(base)
                    self.assertFalse(passed, detail)
                    self.assertIn("Boundaries.boundary", detail)

    def test_compilation_guard_placement_and_branch_changes_are_protected(self):
        test = "@Test func boundary() { #expect(expired()) }\n"
        for before, after in (
            ("#if false\nlet unused = 0\n#endif\n" + test,
             "#if false\nlet unused = 0\n" + test + "#endif\n"),
            ("#if os(Linux)\n#elseif os(macOS)\n" + test + "#else\n#endif\n",
             "#if os(Linux)\n#elseif os(macOS)\n#else\n" + test + "#endif\n"),
            ("#if os(Linux)\n#if DEBUG\n#endif\n" + test + "#endif\n",
             "#if os(Linux)\n#if DEBUG\n" + test + "#endif\n#endif\n"),
        ):
            with self.subTest(before=before), repository() as (repo, _):
                (repo / TEST_PATH).write_text(before)
                snapshot(repo, "existing guarded test")
                base = git(repo, "rev-parse", "HEAD")
                (repo / TEST_PATH).write_text(after)
                snapshot(repo, "move unchanged test across directive")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn("boundary: modified", detail)

    def test_adding_unrelated_guarded_tests_keeps_existing_tests_unchanged(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "existing Swift tests")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).write_text(
                "#if os(Linux)\n@Test func linuxOnly() { #expect(true) }\n"
                "#elseif os(macOS)\n@Test func macOnly() { #expect(true) }\n#endif\n"
                + SOURCE
            )
            snapshot(repo, "add independent guarded tests")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_extension_tests_retain_primary_suite_traits(self):
        source = (
            "@Suite struct Cards {}\n"
            "extension Cards { @Test func expires() { #expect(expired()) } }\n"
        )
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(source)
            snapshot(repo, "existing extension test")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).write_text(source.replace("@Suite", "@Suite(.disabled())"))
            snapshot(repo, "disable primary suite")
            self.assertFalse(gate.check_existing_tests(base)[0])

    def test_literals_do_not_hide_later_tests(self):
        for literal in ('/[{]/', '#/[{]/#', r'"\(x["{"])"'):
            with self.subTest(literal=literal):
                source = (
                    f"@Test func literal() {{ let example = {literal} }}\n"
                    "@Test func expires() { #expect(expired()) }\n"
                )
                records = gate._swift_tests(TEST_PATH, source, PACKAGE)
                self.assertEqual(
                    [r["qualified"] for r in records.values()], ["literal", "expires"],
                )
