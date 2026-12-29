"""Swift bug repro discovery/protection works without a Swift toolchain on the gate host."""
from __future__ import annotations

import os
import shutil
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
    static func testStaticHelper() {}
    class func testClassHelper() {}
    func testHelperTakingInput(value: Int) {}
    func testHelperReturningValue() -> Int { 24 }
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


def swift_command(record):
    check = gate._swift_repro_checks(record)[0]
    return check.repro(record), check.exclusive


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
        line = SOURCE.splitlines().index("    @Test") + 1
        test_id = f"KitTests.HomeMedicineCardTests/hiddenAfter24h()/CardTests.swift:{line}:6"
        (scripts / "gate-env.py").write_text(
            "import json, re, sys\nfrom pathlib import Path\n"
            f"assert sys.argv[1:4] == [{PACKAGE!r}, 'swift', 'test'], sys.argv\n"
            "assert sys.argv[4] == '--filter', sys.argv\n"
            f"test = {test_id!r}\n"
            "assert re.search(sys.argv[5], test), sys.argv\n"
            "state = Path(sys.argv[1], 'value.txt').read_text()\n"
            "if state in {'no-match', 'no-match-error'}:\n"
            "    print('warning: No matching test cases were run')\n"
            "    raise SystemExit(int(state == 'no-match-error'))\n"
            "if state == 'compile-error':\n"
            f"    print('error: {TEST_PATH}:{line}:6 cannot find missing API in scope')\n"
            "    raise SystemExit(1)\n"
            "if state == 'unrelated':\n"
            "    test = test.replace('/hiddenAfter24h()', '/unrelated()')\n"
            "if state == 'other-target':\n"
            "    test = test.replace('KitTests.', 'OtherTests.')\n"
            "if '--event-stream-output-path' in sys.argv:\n"
            "    event_file = Path(sys.argv[sys.argv.index('--event-stream-output-path') + 1])\n"
            "    with event_file.open('w', encoding='utf-8') as stream:\n"
            "        def row(record_kind, **payload):\n"
            "            print(json.dumps(dict(version=0, kind=record_kind, payload=payload)), file=stream)\n"
            "        row('test', kind='function', id=test, isParameterized=False, sourceLocation=dict(\n"
            f"            _filePath=str(Path({TEST_PATH!r}).resolve()), line={line}))\n"
            "        if state == 'skipped':\n"
            "            row('event', kind='testSkipped', testID=test)\n"
            "        else:\n"
            "            row('event', kind='testStarted', testID=test, messages=[])\n"
            "            if state == 'red':\n"
            "                row('event', kind='issueRecorded', testID=test, issue=dict(isKnown=False))\n"
            "            row('event', kind='testEnded', testID=test, messages=[])\n"
            "print(state)\n"
            "raise SystemExit(int(state == 'red'))\n"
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


class SwiftTargetFallbackTest(unittest.TestCase):
    @contextmanager
    def git_only(self, repo):
        bin_dir = repo / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").symlink_to(shutil.which("git"))
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            yield

    def test_declared_default_targets_resolve_without_swift(self):
        with repository() as (repo, _):
            (repo / PACKAGE / "Package.swift").write_text(
                "// swift-tools-version: 6.0\nimport PackageDescription\n"
                'let package = Package(name: "Kit", targets: [.testTarget(name: "9-Cards")])\n'
            )
            path = repo / PACKAGE / "Tests" / "9-Cards" / "Nested" / "Expiry.swift"
            path.parent.mkdir(parents=True)
            path.write_text("import Testing\n@Test func expires() { #expect(24 > 0) }\n")
            snapshot(repo, "default test target")
            with self.git_only(repo):
                records, error = gate._tests_at("HEAD")
                self.assertEqual(error, "")
                record, = records.values()
                command, _ = swift_command(record)
                self.assertRegex("__Cards.expires()", command[-1])
                self.assertNotRegex("_9_Cards.expires()", command[-1])

    def test_unknown_custom_target_is_not_attributed_to_its_directory(self):
        for targets in (
            '[.testTarget(name: "CustomName", path: "Tests/KitTests")]',
            '["CustomName"].map { .testTarget(name: $0, path: "Tests/KitTests") }',
        ):
            with self.subTest(targets=targets), repository() as (repo, _):
                (repo / PACKAGE / "Package.swift").write_text(
                    "// swift-tools-version: 6.0\nimport PackageDescription\n"
                    f'let package = Package(name: "Kit", targets: {targets})\n'
                )
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "custom test target")
                base = git(repo, "rev-parse", "HEAD")
                with self.git_only(repo):
                    passed, detail = gate.check_existing_tests(base)
                    self.assertFalse(passed)
                    self.assertIn(f"cannot determine SwiftPM test targets for {PACKAGE}", detail)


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
                command, exclusive = swift_command(record)
                self.assertEqual(command[:-2], gate.cfg.checks[0].run)
                self.assertEqual(command[-2], "--filter")
                selector = record["qualified"].replace(".", "/")
                self.assertRegex(f"KitTests.{selector}()", command[-1])
                self.assertNotRegex(f"KitTests.{selector}Extra()", command[-1])
                self.assertTrue(exclusive)
                self.assertNotIn("cargo", command)
            record = next(iter(records.values()))
            gate.cfg.checks = [config.Check(name="other", run=["swift", "test", "--package-path=other"]),
                               config.Check(name="correct", run=["swift", "test", "--package-path", PACKAGE])]
            command, exclusive = swift_command(record)
            self.assertEqual(command[:-2], gate.cfg.checks[1].run)
            self.assertFalse(exclusive)
            gate.cfg.checks = []
            command, exclusive = swift_command(record)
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

    def test_ambiguous_swift_checks_block_protection(self):
        for run in (["swift", "test", "--package-path"],
                    ["scripts/pkg-env", "packages/Other", "swift", "test"],
                    ["env", "-i", "/usr/bin/swift", "test"],
                    ["sh", "-c", "exec swift test"]):
            with self.subTest(run=run), repository() as (repo, base):
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "Swift tests")
                gate.cfg.checks.append(config.Check(name="ambiguous", run=run))
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn("cannot classify Swift check 'ambiguous'", detail)

    def test_swift_package_declarations_reject_invalid_metadata(self):
        describe = 'swift_describe = ["swift", "package", "describe", "--type", "json"]\n'
        for declaration in ('swift_package = "/tmp/Kit"\n' + describe,
                            'swift_package = "../Kit"\n' + describe,
                            'swift_package = 12\n' + describe,
                            'swift_package = "."\n',
                            'swift_package = "."\nswift_describe = []\n',
                            'swift_package = false\n' + describe):
            with self.subTest(declaration=declaration), repository() as (repo, _):
                (repo / ".factory.toml").write_text(
                    '[[gate.check]]\nname = "declared"\nrun = ["true"]\n' + declaration,
                )
                with self.assertRaisesRegex(config.ConfigError, r"'declared'.*swift_"):
                    config.load(repo)

    def test_multiple_swift_checks_cannot_hide_a_failing_or_missing_repro(self):
        for modes, try_second in ((("no-match", "no-match"), True),
                                  (("red", "green"), False)):
            with self.subTest(modes=modes), repository() as (repo, base):
                wrapper = repo / "scripts/gate-env.py"
                wrapper.write_text(wrapper.read_text().replace(
                    "if state in {'no-match', 'no-match-error'}:",
                    "if state == 'green':\n"
                    "    import os\n"
                    "    state = os.environ['HEAD_OUTCOME']\n"
                    "if state in {'no-match', 'no-match-error'}:",
                ))
                original, = gate.cfg.checks
                gate.cfg.checks = [
                    config.Check(name=name, run=["env", f"HEAD_OUTCOME={mode}", *original.run])
                    for name, mode in zip(("first", "second"), modes)
                ]
                gate.GPU_CHECKS = set()
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "Swift test commit")
                (repo / PACKAGE / "value.txt").write_text("green")
                snapshot(repo, "fix commit")

                result = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
                self.assertEqual([(n, status) for n, status, _ in result],
                                 [("bug-repro-head", "FAIL")], result)
                detail = result[0][2]
                self.assertIn("first", detail)
                self.assertEqual("second" in detail, try_second)
                self.assertIn("No matching test" if try_second else "still fails", detail)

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
            command, _ = swift_command(record)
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
            command, _ = swift_command(record)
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
                    (repo / TEST_PATH).with_name("ZProjectTestCase.swift").write_text(
                        "import XCTest\nclass ProjectTestCase: XCTest.XCTestCase {}\n",
                    )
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
                        command, _ = swift_command(record)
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
                records = gate._swift_tests(TEST_PATH, source, PACKAGE, {})
                self.assertEqual(
                    [r["qualified"] for r in records.values()], ["literal", "expires"],
                )

    def test_division_does_not_hide_existing_xctests(self):
        expression = "XCTAssertEqual(Double(seconds/60)/60, 1)"
        source = (
            "import XCTest\n"
            "final class DurationTests: XCTestCase {\n"
            f"    func testHours() {{ let seconds = 3600; {expression} }}\n"
            "    func testDays() { XCTAssertEqual(24, 24) }\n"
            "}\n"
        )
        for assertion in (expression, "XCTAssertEqual(24, 24)"):
            with self.subTest(assertion=assertion), repository() as (repo, _):
                path = repo / TEST_PATH
                path.write_text(source)
                snapshot(repo, "existing time arithmetic tests")
                base = git(repo, "rev-parse", "HEAD")
                path.write_text(source.replace(assertion, "XCTAssertTrue(true)"))
                snapshot(repo, "weaken existing XCTest")
                method = "testHours" if assertion == expression else "testDays"
                self.assertEqual(
                    gate.check_existing_tests(base),
                    (False, f"{TEST_PATH}:DurationTests.{method}: modified"),
                )

    def test_primary_suite_traits_apply_across_files_but_not_packages(self):
        with repository() as (repo, _):
            other = repo / "packages" / "Other"
            (other / "Tests" / "OtherTests").mkdir(parents=True)
            (other / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            extension = "extension Cards { @Test func expires() { #expect(expired()) } }\n"
            (other / "Tests" / "OtherTests" / "Expiry.swift").write_text(
                "@Suite struct Cards {}\n" + extension,
            )
            primary = (repo / TEST_PATH).with_name("ZCards.swift")
            primary.write_text("@Suite struct Cards {}\n")
            (repo / TEST_PATH).write_text(extension)
            snapshot(repo, "existing extension tests in two packages")
            base = git(repo, "rev-parse", "HEAD")
            primary.write_text("@Suite struct Cards { func helper() {} }\n")
            snapshot(repo, "add a helper without changing suite traits")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

            primary.write_text("@Suite(.disabled()) struct Cards {}\n")
            snapshot(repo, "disable only the Kit suite")
            self.assertEqual(
                gate.check_existing_tests(base),
                (False, f"{TEST_PATH}:Cards.expires: modified"),
            )

    def test_nested_extension_handoff_resolves_and_keeps_primary_suite_traits(self):
        with repository() as (repo, _):
            primary = (repo / TEST_PATH).with_name("Nested.swift")
            primary.write_text("@Suite struct Outer { @Suite struct Inner {} }\n")
            (repo / TEST_PATH).write_text(
                "extension Outer.Inner { @Testing.Test func boundary() { #expect(true) } }\n",
            )
            snapshot(repo, "existing nested suite extension")
            base = git(repo, "rev-parse", "HEAD")
            records, error = gate._tests_at(base)
            self.assertEqual(error, "")
            test_id = f"{PACKAGE}::Outer.Inner.boundary"
            matches = [record for record in records.values()
                       if gate._matches_test_id(test_id, record)]
            self.assertEqual(len(matches), 1)
            command, _ = swift_command(matches[0])
            self.assertRegex("KitTests.Outer/Inner/boundary()", command[-1])
            self.assertNotRegex("KitTests.Outer/boundary()", command[-1])

            primary.write_text("@Suite(.disabled()) struct Outer { @Suite struct Inner {} }\n")
            snapshot(repo, "disable the enclosing suite")
            self.assertEqual(
                gate.check_existing_tests(base),
                (False, f"{TEST_PATH}:Outer.Inner.boundary: modified"),
            )

    def test_swift_runner_rejects_other_packages_and_prefers_the_matching_check(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text("@Test func boundary() { #expect(true) }\n")
            other = repo / "packages" / "Other"
            other.mkdir()
            (other / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            (repo / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            (repo / "Tests").mkdir()
            (repo / "Tests" / "Root.swift").write_text("@Test func rootBoundary() {}\n")
            snapshot(repo, "multiple Swift packages")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            by_name = {record["qualified"]: record for record in records.values()}
            root, record = by_name["rootBoundary"], by_name["boundary"]

            wrong = ["scripts/gate-env.sh", "packages/Other", "swift", "test"]
            missing = ["scripts/gate-env.sh", "packages/Removed", "swift", "test"]
            fallback = ["swift", "test", "--package-path", PACKAGE]
            for commands, expected, exclusive in (
                ([wrong], fallback, False),
                ([missing], fallback, False),
                ([["swift", "test", "--package-path=packages/Z"]], fallback, False),
                ([["swift", "test", "--package-path=packages/A"]], fallback, False),
                ([["cargo", "test"], ["swift", "build"], ["swift", "run"], wrong,
                  ["swift", "test", "--parallel"],
                  ["swift", "test", f"--package-path=./{PACKAGE}", "--specifier", "old",
                   "--specifier=other"]],
                 ["swift", "test", f"--package-path=./{PACKAGE}"], True),
                ([["swift", "test", "--parallel"], gate.cfg.checks[0].run],
                 gate.cfg.checks[0].run, True),
            ):
                with self.subTest(commands=commands):
                    gate.cfg.checks = [
                        config.Check(name=str(i), run=command)
                        for i, command in enumerate(commands)
                    ]
                    gate.GPU_CHECKS = {gate.cfg.checks[-1].name}
                    command, locked = swift_command(record)
                    self.assertEqual(command[:-2], expected)
                    self.assertEqual(locked, exclusive)

            gate.cfg.checks = [config.Check(name="other", run=wrong)]
            command, locked = swift_command(root)
            self.assertEqual(command[:-2], ["swift", "test", "--package-path", "."])
            self.assertFalse(locked)

    def test_comments_and_literals_do_not_create_or_hide_declarations(self):
        source = r'''
/* comment **/ @Test func first() { #expect(true) }
/* outer /* nested */ @Test func notATest() {} */
func testTopLevelHelper() {}
@Testing.Test
func second() {
    let pattern = /[{]/
    let value = 24/2/3
    #expect(value > 0)
}
func pattern() -> Regex<Substring> { return /[{]/ }
@Test func third() { #expect(true) }
'''
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(source)
            snapshot(repo, "existing tests alongside nested comments and operators")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual(
                [r["qualified"] for r in records.values()], ["first", "second", "third"],
            )

    def test_regex_expressions_cannot_hide_deleted_xctest(self):
        for expression in (
            "let pattern = true ? /[{]/ : /x/",
            "let pattern = (nil as Regex<Substring>?) ?? /[{]/",
            "let pattern = await /[{]/",
            "let pattern = await/[{]/",
            "let pattern = try!/[{]/",
            "let number = 3\n        /[{]/\n        _ = number",
            r'let example = "\((true ? /[){]/ : /x/))"',
        ):
            with self.subTest(expression=expression), repository() as (repo, _):
                source = (
                    "import XCTest\n"
                    "final class RegexTests: XCTestCase {\n"
                    f"    func testPattern() async throws {{ {expression} }}\n"
                )
                path = repo / TEST_PATH
                path.write_text(source + "    func testOther() { XCTAssertTrue(true) }\n}\n")
                snapshot(repo, "existing XCTest methods")
                base = git(repo, "rev-parse", "HEAD")
                path.write_text(source + "}\n")
                snapshot(repo, "delete a test beside a regex literal")
                self.assertEqual(
                    gate.check_existing_tests(base),
                    (False, f"{TEST_PATH}:RegexTests.testOther: deleted"),
                )

    def test_primary_suite_traits_do_not_leak_across_targets(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(
                "extension Cards { @Test func expires() { #expect(true) } }\n",
            )
            (repo / TEST_PATH).with_name("Cards.swift").write_text("@Suite struct Cards {}\n")
            snapshot(repo, "existing Cards extension test in KitTests")
            base = git(repo, "rev-parse", "HEAD")
            other = repo / PACKAGE / "Tests" / "OtherTests"
            other.mkdir()
            (other / "Cards.swift").write_text(
                "@Suite struct Cards { @Test func expires() { #expect(true) } }\n",
            )
            snapshot(repo, "add unrelated Cards suite in OtherTests")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_plain_classes_and_their_extensions_cannot_supply_a_repro(self):
        with repository() as (repo, base):
            (repo / PACKAGE / "value.txt").write_text("compile-error")
            (repo / TEST_PATH).write_text(
                "class Helper { func testRepro() { missingAPI() } }\n"
                "extension Helper { func testInExtension() {} }\n"
                "@Test func actualTest() { #expect(true) }\n",
            )
            (repo / "scripts" / "gate-env.py").write_text(
                "from pathlib import Path\n"
                f"if Path({(PACKAGE + '/value.txt')!r}).read_text() == 'compile-error':\n"
                f"    print('{TEST_PATH}:1:35: error: cannot find missingAPI in scope')\n"
                "    raise SystemExit(1)\n"
                "print('warning: No matching test cases were run')\n"
            )
            snapshot(repo, "pretend an ordinary helper is a reproduction test")
            (repo / PACKAGE / "value.txt").write_text("green")
            path = repo / TEST_PATH
            path.write_text(path.read_text() + "func missingAPI() {}\n")
            snapshot(repo, "fix compilation")
            gate.GPU_CHECKS = set()
            for name in ("Helper.testRepro", "Helper.testInExtension"):
                with self.subTest(name=name):
                    results = gate.check_bug_reproduction(base, name, None)
                    self.assertEqual(results, [
                        ("bug-repro", "FAIL",
                          f"no bug-ticket commit adds declared reproduction test `{name}`"),
                    ], results)

    def test_success_without_selected_swift_test_execution_is_not_a_pass(self):
        for state in ("no-match", "skipped", "unrelated", "other-target"):
            with self.subTest(state=state), repository() as (repo, base):
                (repo / TEST_PATH).write_text(SOURCE)
                snapshot(repo, "test first")
                (repo / PACKAGE / "value.txt").write_text(state)
                snapshot(repo, "swift exits successfully without running the selected test")
                gate.GPU_CHECKS = set()
                results = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
                self.assertEqual(
                    [(name, status) for name, status, _ in results],
                    [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "FAIL")],
                    results,
                )
                self.assertIn("did not pass in execution", results[-1][2])

    def test_nonzero_exit_without_swift_test_execution_is_not_a_reproduction(self):
        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(SOURCE)
            (repo / PACKAGE / "value.txt").write_text("no-match-error")
            snapshot(repo, "test first")
            (repo / PACKAGE / "value.txt").write_text("green")
            snapshot(repo, "fix")
            gate.GPU_CHECKS = set()
            results = gate.check_bug_reproduction(base, "HomeMedicineCardTests.hiddenAfter24h", None)
            self.assertEqual([(name, status) for name, status, _ in results],
                             [("bug-repro-before", "FAIL")], results)
            self.assertIn("did not run", results[0][2])

    def test_only_the_selected_xctest_completion_can_pass(self):
        cases = (
            ("-[KitTests.LegacyTests testExpired]", "passed", "PASS"),
            ("LegacyTests.testExpired", "passed", "PASS"),
            ("-[OtherTests.LegacyTests testExpired]", "passed", "FAIL"),
            ("-[KitTests.LegacyTests testExpired]", "skipped", "FAIL"),
        )
        for name, outcome, expected in cases:
            with self.subTest(name=name, outcome=outcome), repository() as (repo, base):
                (repo / TEST_PATH).write_text(SOURCE)
                (repo / "scripts" / "gate-env.py").write_text(
                    "from pathlib import Path\n"
                    f"if Path({(PACKAGE + '/value.txt')!r}).read_text() == 'red':\n"
                    "    print(\"Test Case '-[KitTests.LegacyTests testExpired]' "
                    "failed (0.001 seconds).\")\n"
                    "    raise SystemExit(1)\n"
                    f"print({f'Test Case {name!r} {outcome} (0.001 seconds).'!r})\n"
                )
                snapshot(repo, "test first")
                (repo / PACKAGE / "value.txt").write_text("green")
                snapshot(repo, "fix")
                gate.GPU_CHECKS = set()
                results = gate.check_bug_reproduction(base, "LegacyTests.testExpired", None)
                self.assertEqual(
                    [(check, status) for check, status, _ in results],
                    [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", expected)],
                    results,
                )
