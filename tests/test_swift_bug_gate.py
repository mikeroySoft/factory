"""Swift bug repro discovery/protection works without a Swift toolchain on the gate host."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from factory import config, dispatch, gate

PACKAGE = "packages/Kit"
TEST_PATH = f"{PACKAGE}/Tests/KitTests/CardTests.swift"
REPRO = "HomeMedicineCardTests.hiddenAfter24h"
WRAPPER_ARGS = ["opaque-job", "--filter=original", "--specifier", "original", "--parallel"]
HEAD_FAIL = [("bug-repro-head", "FAIL")]
BEFORE_FAIL = [("bug-repro-before", "FAIL")]
REPRO_PASS = [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")]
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


def verdicts(results):
    return [(name, status) for name, status, _ in results]


def introduce_repro(repo, *, before="red", after="green"):
    (repo / TEST_PATH).write_text(SOURCE)
    (repo / PACKAGE / "value.txt").write_text(before)
    snapshot(repo, "introduce reproduction test")
    (repo / PACKAGE / "value.txt").write_text(after)
    (repo / "fix.txt").write_text("fix commit")
    snapshot(repo, "fix")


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
            f"run = {[sys.executable, 'scripts/gate-env.py', *WRAPPER_ARGS]!r}\n"
            f'swift_package = "{PACKAGE}"\nexclusive = true\n'
        )
        scripts = repo / "scripts"
        scripts.mkdir()
        # Runs in both real git checkouts; validates the configured wrapper and Swift selection.
        line = SOURCE.splitlines().index("    @Test") + 1
        test_id = f"KitTests.HomeMedicineCardTests/hiddenAfter24h()/CardTests.swift:{line}:6"
        (scripts / "gate-env.py").write_text(
            "import json, os, re, sys\nfrom pathlib import Path\n"
            f"assert sys.argv[1:6] == {WRAPPER_ARGS!r}, sys.argv\n"
            "assert sys.argv[6] == '--filter', sys.argv\n"
            f"test = {test_id!r}\n"
            "assert re.search(sys.argv[7], test), sys.argv\n"
            "assert not re.search(sys.argv[7], test.replace('hiddenAfter24h', 'hiddenAfter24hExtra'))\n"
            f"state = Path({PACKAGE!r}, 'value.txt').read_text()\n"
            "if log := os.environ.get('REPRO_LOG'):\n"
            "    with Path(log).open('a') as stream:\n"
            "        print(os.environ.get('CHECK_NAME', 'default'), state, file=stream)\n"
            "if state == 'green':\n"
            "    state = os.environ.get('HEAD_OUTCOME', state)\n"
            "if state in {'no-match', 'no-match-error'}:\n"
            "    print('warning: No matching test cases were run')\n"
            "    raise SystemExit(int(state == 'no-match-error'))\n"
            "if state == 'compile-error':\n"
            f"    print('error: {TEST_PATH}:{line}:6 cannot find missing API in scope')\n"
            "    raise SystemExit(1)\n"
            "if state == 'colored-compile-error':\n"
            f"    print('{TEST_PATH}:{line}:6: \\x1b[1;31merror: \\x1b[1;39mcannot find missing API in scope')\n"
            "    raise SystemExit(1)\n"
            "if state == 'unrelated':\n"
            "    test = test.replace('/hiddenAfter24h()', '/unrelated()')\n"
            "if state == 'different-module':\n"
            "    test = test.replace('KitTests.', 'OtherTests.')\n"
            f"source = Path({TEST_PATH!r}).resolve()\n"
            "if state == 'other-checkout':\n"
            f"    source = Path('/another-checkout', {TEST_PATH!r})\n"
            "if state == 'other-file':\n"
            "    source = source.with_name('Unrelated.swift')\n"
            "if '--event-stream-output-path' in sys.argv:\n"
            "    event_file = Path(sys.argv[sys.argv.index('--event-stream-output-path') + 1])\n"
            "    with event_file.open('w', encoding='utf-8') as stream:\n"
            "        def row(record_kind, **payload):\n"
            "            print(json.dumps(dict(version=0, kind=record_kind, payload=payload)), file=stream)\n"
            "        row('test', kind='function', id=test,\n"
            "            isParameterized=state in {'zero-cases', 'one-case'}, sourceLocation=dict(\n"
            f"                _filePath=str(source), line={line} + (20 if state == 'other-line' else 0), column=6))\n"
            "        if state == 'skipped':\n"
            "            row('event', kind='testSkipped', testID=test)\n"
            "        else:\n"
            "            row('event', kind='testStarted', testID=test, messages=[])\n"
            "            if state == 'one-case':\n"
            "                row('event', kind='testCaseEnded', testID=test)\n"
            "            if state in {'red', 'red-incomplete'}:\n"
            "                row('event', kind='issueRecorded', testID=test, issue=dict(isKnown=False))\n"
            "            if state != 'red-incomplete':\n"
            "                row('event', kind='testEnded', testID=test, messages=[])\n"
            "print(state)\n"
            "raise SystemExit(int(state in {'red', 'red-incomplete', 'pass-nonzero'}))\n"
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
                gate.GPU_CHECKS = set()
                yield repo, base
        finally:
            os.chdir(previous)


def xctest_probe(repo, probe, build_system="native"):
    def write(path, source):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source)

    if probe == "selector-alias":
        targets = '.testTarget(name: "AppTests")'
        write("wrapper.sh", "cp template.txt Tests/AppTests/Generated.swift\n"
              f'exec swift test --build-system {build_system} "$@"\n')
        command = '["sh", "wrapper.sh"]'
        write("template.txt", """import XCTest
final class Legacy: XCTestCase {
    @objc(testBoundary) func generatedBoundary() { XCTAssertTrue(fixtureValue) }
}
""")
        flag = "Tests/AppTests/Flag.swift"
        value = "fixtureValue"
        path = "Tests/AppTests/Repro.swift"
        repro = """import XCTest
#if NEVER_DEFINED
extension Legacy {
    func testBoundary() { XCTFail("intended repro always fails") }
}
#endif
"""
    else:
        targets = '.target(name: "Support"), .testTarget(name: "AppTests", dependencies: ["Support"])'
        command = '["swift", "test"]'
        write("Sources/Support/Fixture.swift", """import XCTest
open class Fixture: XCTestCase {
    open func testBoundary() { XCTAssertTrue(flag, "inherited body") }
}
""")
        flag = "Sources/Support/Flag.swift"
        value = "flag"
        path = "Tests/AppTests/Legacy.swift"
        prefix = "import XCTest\nimport Support\nfinal class Legacy: Fixture {\n"
        write(path, prefix + "}\n")
        repro = prefix + ('#if os(Linux)\n'
                          '    override func testBoundary() { XCTFail("intended override") }\n#endif\n}\n')

    write("Package.swift", "// swift-tools-version: 6.0\nimport PackageDescription\n"
          f'let package = Package(name: "Fixture", targets: [{targets}])\n')
    write(".factory.toml", f'[[gate.check]]\nname = "swift"\nrun = {command}\nswift_package = "."\n')
    gate.configure(config.load(repo))
    write(flag, f"let {value} = false\n")
    snapshot(repo, "base with alternate XCTest body")
    base = git(repo, "rev-parse", "HEAD")
    write(path, repro)
    snapshot(repo, "introduce intended repro")
    write(flag, f"let {value} = true\n")
    snapshot(repo, "fix alternate body")
    return base


def assert_xctest_rejected(test, rows):
    test.assertEqual([status for _, status, _ in rows], ["FAIL"], rows)
    test.assertIn("#1320", rows[0][2])
    test.assertIn("Swift Testing @Test", rows[0][2])


class XCTestReproRejectionTest(unittest.TestCase):
    def assert_rejected_without_runner(self, base, name):
        timed = gate.timed

        def git_only(command, *args, **kwargs):
            self.assertEqual(command[0], "git", command)
            return timed(command, *args, **kwargs)

        with mock.patch.object(gate, "timed", side_effect=git_only):
            assert_xctest_rejected(self, gate.check_bug_reproduction(base, name, None))

    def test_explicit_objc_test_selector_cannot_be_a_repro(self):
        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(
                "import XCTest\nclass Legacy: XCTestCase {\n"
                "    @objc(testBoundary) func generatedBoundary() { XCTFail() }\n}\n")
            snapshot(repo, "introduce XCTest with explicit selector")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            for name in ("Legacy.testBoundary", f"{PACKAGE}::Legacy.testBoundary",
                         "Legacy.generatedBoundary"):
                with self.subTest(name=name):
                    self.assert_rejected_without_runner(base, name)

    def test_generated_selector_alias(self):
        with repository() as (repo, _):
            base = xctest_probe(repo, "selector-alias")
            self.assert_rejected_without_runner(base, "Legacy.testBoundary")

    def test_compiled_out_override(self):
        with repository() as (repo, _):
            base = xctest_probe(repo, "override")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            self.assert_rejected_without_runner(base, "Legacy.testBoundary")

    def test_xctest_handoffs_do_not_launch_a_runner(self):
        for name, extension, declared, mixed in (
            ("Legacy.testBoundary", False, True, False),
            (f"{PACKAGE}::Legacy.testBoundary", False, True, False),
            (f"{PACKAGE}::Legacy.testBoundary", True, True, False),
            ("Legacy.testBoundary", False, False, False),
            ("Legacy.testBoundary", False, True, True),
        ):
            with self.subTest(name=name, extension=extension, declared=declared, mixed=mixed), \
                    repository() as (repo, base):
                if not declared:
                    gate.cfg.checks = [config.Check(name="swift", run=["swift", "test"])]
                source = "import XCTest\n"
                if mixed:
                    source += "import Testing\nstruct Legacy { @Test func testBoundary() {} }\n"
                if extension:
                    source += "final class Legacy: XCTestCase {}\nextension Legacy {\n"
                else:
                    source += "final class Legacy: XCTestCase {\n"
                (repo / TEST_PATH).write_text(source + "    func testBoundary() { XCTFail() }\n}\n")
                snapshot(repo, "introduce XCTest repro")
                (repo / "fix.txt").write_text("fix")
                snapshot(repo, "fix")
                self.assert_rejected_without_runner(base, name)

    def test_swift_testing_repro_replaced_with_xctest_at_head(self):
        with repository() as (repo, base):
            path = repo / TEST_PATH
            path.write_text("import Testing\nstruct Legacy { @Test func testBoundary() {} }\n")
            snapshot(repo, "introduce Swift Testing repro")
            path.write_text("import XCTest\nclass Legacy: XCTestCase { func testBoundary() {} }\n")
            snapshot(repo, "replace repro with XCTest")
            self.assert_rejected_without_runner(base, "Legacy.testBoundary")


class SwiftTargetFallbackTest(unittest.TestCase):
    @contextmanager
    def git_only(self, repo):
        bin_dir = repo / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").symlink_to(shutil.which("git"))
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            yield

    def test_custom_and_computed_targets_discover_and_protect_tests_without_swift(self):
        for targets in (
            '[.testTarget(name: "CustomName", path: "Custom")]',
            '["CustomName"].map { .testTarget(name: $0, path: "Custom") }',
        ):
            with self.subTest(targets=targets), repository() as (repo, _):
                (repo / PACKAGE / "Package.swift").write_text(
                    "// swift-tools-version: 6.0\nimport PackageDescription\n"
                    f'let package = Package(name: "Kit", targets: {targets})\n'
                )
                path = repo / PACKAGE / "Custom" / "Expiry.swift"
                path.parent.mkdir()
                path.write_text("import Testing\n@Test func expires() { #expect(24 > 0) }\n")
                snapshot(repo, "custom test target")
                base = git(repo, "rev-parse", "HEAD")
                path.write_text("import Testing\n@Test func expires() { #expect(true) }\n")
                snapshot(repo, "weaken custom target test")
                with self.git_only(repo):
                    records, error = gate._tests_at(base)
                    self.assertEqual(error, "")
                    record, = records.values()
                    self.assertEqual(record["package"], PACKAGE)
                    self.assertEqual(
                        gate.check_existing_tests(base),
                        (False, f"{PACKAGE}/Custom/Expiry.swift:expires: modified"),
                    )

    def test_undeclared_and_other_package_checks_do_not_run_swift_repro(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            gate.cfg.checks = [
                config.Check(name="undeclared", run=["swift", "test", "--package-path", PACKAGE]),
                config.Check(name="wrong-package", run=["swift", "test", "--wrong-package"],
                             swift_package=Path("packages/Other")),
            ]
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, REPRO, None)
            launch.assert_not_called()
            self.assertEqual(verdicts(results), HEAD_FAIL, results)
            self.assertIn(f'swift_package = "{PACKAGE}"', results[0][2])


class SwiftSourceScanTest(unittest.TestCase):
    def names(self, source):
        records = gate._swift_tests(TEST_PATH, source, (Path(PACKAGE),), defaultdict(list))
        return [record["qualified"] for record in records.values()]

    def test_expressions_do_not_swallow_the_surrounding_or_following_test(self):
        for expression in (
            r'"\"{"', r'"\\"', r'#"\"{"#', '"""\n"{\n"""', r'"\((1 + 2) * ("{".count))"',
            r'"\(/[){]/)"', r'#"\#("{")"#',
            r"#/\/#{/#", "##/{/#{/##", "#/a/#", "#/a/# + [1].count",
            "/(a)[{]/", "/((a)b)[{]/", "/[)][{]/", "/[[a](]{/", r"/\([{]/", r"/\)[{]/", r"/[{]\ /",
            "table[a/b]/c", "table[a /b] / c", "foo(/x)/2", "foo(/(x))/2", "foo(/(a)x)/2",
            "1 // {", "1 /* { */", "1 /* /* { */ { */",
        ):
            with self.subTest(expression=expression):
                self.assertEqual(
                    self.names(f"@Test func before() {{ _ = {expression}\n}}\n@Test func after() {{}}\n"),
                    ["before", "after"],
                )

    def test_conditional_branches_that_share_a_closing_brace_keep_later_tests(self):
        self.assertEqual(self.names(
            "#if DEBUG\n@Test func expiry() {\n#else\n@Test func expiry() async {\n#endif\n"
            "    #expect(true)\n}\n@Test func after() {}\n@Suite struct Cards { @Test func last() {} }\n"
        ), ["expiry", "after", "Cards.last"])

    def test_declarations_without_a_body_do_not_swallow_the_next_test(self):
        for before in (
            "import struct Foundation.Date", "import class Foundation.Bundle", "import enum Support.Kind",
            "@testable import struct Support.Card", "import func Support.expiry",
            "@_extern(c) func expiry() -> Int",
        ):
            for test, name in (
                ("@Test func expires() {}", "expires"),
                ("actor Cards { @Test func expires() {} }", "Cards.expires"),
            ):
                with self.subTest(before=before, test=test):
                    self.assertEqual(self.names(f"{before}\n{test}\n@Test func after() {{}}\n"), [name, "after"])

    def test_member_named_import_does_not_hide_the_next_suite(self):
        self.assertEqual(self.names("let kind = Kind.import\nstruct Cards { @Test func expires() {} }\n"),
                         ["Cards.expires"])

    def test_modifiers_effects_and_raw_identifiers(self):
        self.assertEqual(self.names(
            "@Test package func access() {}\n"
            "@MainActor @Test(.tags(.slow)) static func attributed() {}\n"
            "@Test func `raw name`() {}\n"
            "@Test nonisolated(nonsending) func sending() async {}\n"
            "@Test distributed func remote() {}\n"
            "@Test consuming func consumed() {}\n"
            "@Test borrowing func borrowed() {}\n"
            "@Test nonmutating func unchanged() {}\n"
            "@Test @Built<Int> func generic() {}\n"
            "@Test @Built<(Int) -> Set<Int>, [Int]?>(1) @MainActor func nestedGeneric() {}\n"
            "@Test @Built<Set<Int>> func fusedGeneric() {}\n"
            "@Test.Other func unrelated() {}\n"
            "class Cases: Base {\n"
            "    func testTyped() async throws(CardError) -> Void {}\n"
            "    func testTuple() rethrows -> () {}\n"
            "    func testGeneric<T>() {}\n"
            "    class func testClassMethod() {}\n"
            "}\n"
        ), ["access", "attributed", "raw name", "sending", "remote", "consumed", "borrowed", "unchanged",
            "generic", "nestedGeneric", "fusedGeneric", "Cases.testTyped", "Cases.testTuple"])

    def test_only_classes_with_a_superclass_contain_xctest_methods(self):
        for header, inherits in (
            ("class Cards: Base", True),
            ("class Cards<T: Collection<Array<Int>>>: Support.Base", True),
            ("class Cards<T: Transform<() -> Int>>", False),
            ("class Cards", False),
            ("struct Cards: Base", False),
            ("actor Cards: Base", False),
        ):
            with self.subTest(header=header):
                self.assertEqual(self.names(f"{header} {{ func testExpiry() {{}} }}"),
                                 ["Cards.testExpiry"] if inherits else [])


class SwiftOutcomeTest(unittest.TestCase):
    def outcome(self, *events, source="@MainActor\n@Test\nfunc expiry()\n{\n}\n",
                line=3, column=1, parameterized=False, kind="function", declaration=0):
        records = gate._swift_tests("T.swift", "\n" + source, (Path("."),), defaultdict(list))
        record = [*records.values()][declaration]
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve()
            path = checkout / "events.jsonl"
            rows = [{"kind": "test", "payload": {
                "kind": kind, "id": "M.expiry()", "isParameterized": parameterized,
                "sourceLocation": {"_filePath": str(checkout / "T.swift"), "line": line, "column": column},
            }}]
            rows += [{"kind": "event", "payload": {"testID": "M.expiry()", **event}} for event in events]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return gate._swift_testing_outcome(path, record, checkout)

    def test_evidence_must_be_located_inside_the_declaration(self):
        passed = {"kind": "testStarted"}, {"kind": "testEnded"}
        # The declaration spans lines 2 (@MainActor) through 5 (the opening brace).
        self.assertEqual({line: self.outcome(*passed, line=line) for line in range(1, 7)},
                         {1: None, 2: "passed", 3: "passed", 4: "passed", 5: "passed", 6: None})
        self.assertIsNone(self.outcome(*passed, kind="suite"))

    def test_overloads_on_one_line_do_not_share_evidence(self):
        # Swift counts columns in UTF-8 bytes: the first @ is in column 14, its body in column 40.
        first = "/* \u00e9\U0001f48a */ @Test func expiry(a: Int) {}; "
        source = first + "@Test func expiry(b: Int) {}\n"
        second = len(first.encode()) + 1
        passed = {"kind": "testStarted"}, {"kind": "testEnded"}
        for column, expected in (
            (13, [None, None]), (14, ["passed", None]), (15, ["passed", None]), (40, ["passed", None]),
            (41, [None, None]), (second - 1, [None, None]), (second, [None, "passed"]),
            (second + 1, [None, "passed"]),
        ):
            with self.subTest(column=column):
                self.assertEqual([self.outcome(*passed, source=source, line=2, column=column, declaration=index)
                                  for index in range(2)], expected)

    def test_issue_severity_decides_failure(self):
        for issue, expected in (
            ({}, "failed"), ({"isKnown": False}, "failed"), ({"isKnown": True}, "passed"),
            ({"isFailure": True}, "failed"), ({"isFailure": False, "isKnown": False}, "passed"),
        ):
            with self.subTest(issue=issue):
                self.assertEqual(self.outcome(
                    {"kind": "testStarted"}, {"kind": "issueRecorded", "issue": issue},
                    {"kind": "testEnded"}), expected)

    def test_malformed_event_stream_is_not_evidence(self):
        self.assertIsNone(self.outcome({"kind": "testStarted"}, {"kind": "issueRecorded"},
                                       {"kind": "testEnded"}))


class SwiftReproInfrastructureTest(unittest.TestCase):
    def test_worktree_failure_is_not_red(self):
        timed = gate.timed

        def refuse_worktree(command, *args, **kwargs):
            if command[:3] == ["git", "worktree", "add"]:
                return subprocess.CompletedProcess(command, 128, "", "cannot create worktree")
            return timed(command, *args, **kwargs)

        python = "import unittest\nclass T(unittest.TestCase):\n    def test_red(self): pass\n"
        for name, path, source in ((REPRO, TEST_PATH, SOURCE),
                                   ("tests.test_red.T.test_red", "tests/test_red.py", python)):
            with self.subTest(name=name), repository() as (repo, base):
                (repo / path).parent.mkdir(parents=True, exist_ok=True)
                (repo / path).write_text(source)
                snapshot(repo, "introduce repro")
                (repo / PACKAGE / "value.txt").write_text("green")
                snapshot(repo, "fix")
                with mock.patch.object(gate, "timed", side_effect=refuse_worktree):
                    (check, status, detail), = gate.check_bug_reproduction(base, name, None)
                self.assertEqual((check, status), ("bug-repro-before", "FAIL"))
                self.assertIn("cannot create worktree", detail)

    def test_repro_worktree_is_removed(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            self.assertEqual(verdicts(gate.check_bug_reproduction(base, REPRO, None)), REPRO_PASS)
            self.assertEqual(len(git(repo, "worktree", "list").splitlines()), 1)

    def test_exclusive_check_holds_the_host_lock_for_each_run(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            gate.GPU_CHECKS = {"swift-tests"}
            calls = mock.Mock()
            calls.acquire.side_effect = ["head lock", "red lock"]
            with mock.patch.object(gate, "_acquire_exclusive", calls.acquire), \
                    mock.patch.object(gate, "_release_exclusive", calls.release):
                results = gate.check_bug_reproduction(base, REPRO, None, "execution")
            self.assertEqual(verdicts(results), REPRO_PASS, results)
            self.assertEqual(calls.mock_calls, [
                mock.call.acquire("execution"), mock.call.release("execution", "head lock"),
                mock.call.acquire("execution"), mock.call.release("execution", "red lock"),
            ])

    def test_head_failure_names_the_reason_check_and_exit_status(self):
        for state, reason in (("red", "still fails at HEAD (swift-tests, exit 1)"),
                              ("no-match", "did not pass in execution (swift-tests, exit 0)")):
            with self.subTest(state=state), repository() as (repo, base):
                introduce_repro(repo, after=state)
                self.assertIn(reason, gate.check_bug_reproduction(base, REPRO, None)[0][2])
        with repository() as (repo, base):
            introduce_repro(repo)
            gate.cfg.checks = [config.Check("missing", ["./no-such-launcher"], swift_package=Path(PACKAGE))]
            self.assertIn("(missing, exit 127)", gate.check_bug_reproduction(base, REPRO, None)[0][2])

    def test_red_verdict_needs_a_recorded_failure_and_a_failing_exit(self):
        for code, outcome, status in (
            (1, "failed", "EXPECTED FAIL"), (125, "failed", "EXPECTED FAIL"), (-6, "failed", "EXPECTED FAIL"),
            (124, "failed", "FAIL"), (0, "failed", "FAIL"), (1, "passed", "FAIL"), (1, None, "FAIL"),
        ):
            with self.subTest(code=code, outcome=outcome), repository() as (repo, base):
                introduce_repro(repo)
                runs = [(subprocess.CompletedProcess([], 0, "", ""), "passed"),
                        (subprocess.CompletedProcess([], code, "", ""), outcome)]
                with mock.patch.object(gate, "_run_swift_repro", side_effect=runs):
                    results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results)[0], ("bug-repro-before", status), results)

    def test_missing_declaration_message_is_valid_toml_for_any_package_name(self):
        package = 'packages/\U0001f48a"Kit'
        record = {"package_roots": (Path(package),), "qualified": "Cards.expiry"}
        with repository():
            _, message = gate._select_swift_repro("Cards.expiry", record, None)
        self.assertEqual(tomllib.loads(message.split("`")[3]), {"swift_package": package})

    def test_swift_never_falls_back_to_the_rust_command(self):
        with repository():
            self.assertEqual(gate._repro_command("cards::expiry", {"language": "rust"}),
                             (["cargo", "test", "cards::expiry"], False))
            with self.assertRaises(ValueError):
                gate._repro_command(REPRO, {"language": "swift"})


class SwiftSuiteProtectionTest(unittest.TestCase):
    def assert_header_change_is_caught(self, sources, edit, name):
        with repository() as (repo, _):
            for path, source in sources.items():
                (repo / path).parent.mkdir(parents=True, exist_ok=True)
                (repo / path).write_text(source)
            snapshot(repo, "existing tests")
            base = git(repo, "rev-parse", "HEAD")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            path, original, replacement = edit
            source = (repo / path).read_text()
            self.assertIn(original, source)
            (repo / path).write_text(source.replace(original, replacement))
            snapshot(repo, "change an enclosing or inherited declaration")
            self.assertEqual(gate.check_existing_tests(base), (False, f"{name}: modified"))

    def test_superclass_headers_are_protected_however_they_are_named(self):
        path = f"{PACKAGE}/Tests/KitTests/Cases.swift"
        support = f"{PACKAGE}/Sources/Support/Base.swift"
        method = "func testExpiry() { XCTAssertTrue(expired()) }"
        for base, name, source in (
            ("class Base: XCTestCase {}", "Cases.testExpiry",
             f"class Cases: Support.Base {{ {method} }}\n"),
            ("extension Outer.Middle { class Base: XCTestCase {} }", "Outer.Middle.Cases.testExpiry",
             f"enum Outer {{ enum Middle {{ class Cases: Base {{ {method} }} }} }}\n"),
            ("extension Outer { class Base: XCTestCase {} }", "Outer.Middle.Cases.testExpiry",
             f"enum Outer {{ enum Middle {{ class Cases: Base {{ {method} }} }} }}\n"),
            ("class Base: Cases {}", "Cases.testExpiry", f"class Cases: Base {{ {method} }}\n"),
        ):
            with self.subTest(base=base):
                self.assert_header_change_is_caught(
                    {path: source, support: base + "\n"},
                    (support, "class Base", "@available(*, unavailable) class Base"), f"{path}:{name}")

    def test_outer_package_suite_traits_protect_tests_below_a_nested_manifest(self):
        nested = "Quality/Nested/Expiry.swift"
        self.assert_header_change_is_caught(
            {"Package.swift": "", "Quality/Nested/Package.swift": "",
             "Quality/Cards.swift": "@Suite struct Cards {}\n",
             nested: "extension Cards { @Test func expiry() { #expect(expired()) } }\n"},
            ("Quality/Cards.swift", "@Suite", '@Suite(.disabled("retired"))'), f"{nested}:Cards.expiry")

    def test_enclosing_type_headers_are_protected_wherever_they_are_declared(self):
        path = f"{PACKAGE}/Tests/KitTests/Expiry.swift"
        test = "@Test func expiry() { #expect(expired()) }"
        for source, suite, name in (
            (f"extension Outer {{ struct Inner {{}} }}\nextension Outer.Inner {{ {test} }}\n",
             "Outer", "Outer.Inner.expiry"),
            (f"extension Outer {{ enum A {{ enum B {{}} }} }}\nextension Outer.A.B {{ {test} }}\n",
             "Outer", "Outer.A.B.expiry"),
            ("extension Outer { class Cases: XCTestCase { func testExpiry() {} } }\n",
             "Outer", "Outer.Cases.testExpiry"),
            (f"extension KitTests.Cards {{ {test} }}\n", "Cards", "KitTests.Cards.expiry"),
            (f"extension Cards {{ struct Inner {{}} }}\nextension KitTests.Cards.Inner {{ {test} }}\n",
             "Cards", "KitTests.Cards.Inner.expiry"),
        ):
            with self.subTest(source=source):
                self.assert_header_change_is_caught(
                    {path: source, TEST_PATH: f"@Suite struct {suite} {{}}\n"},
                    (TEST_PATH, "@Suite", "@Suite(.disabled())"), f"{path}:{name}")

    def test_an_unrelated_suite_named_like_a_nested_one_may_change(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(
                "@Suite struct Outer {}\nextension Outer { struct Inner {} }\n"
                "extension Outer.Inner { @Test func expiry() { #expect(expired()) } }\n")
            unrelated = (repo / TEST_PATH).with_name("Inner.swift")
            unrelated.write_text("@Suite struct Inner {}\n")
            snapshot(repo, "existing suites")
            base = git(repo, "rev-parse", "HEAD")
            unrelated.write_text("@Suite(.serialized) struct Inner {}\n")
            snapshot(repo, "change the top-level suite")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_exempt_manifest_and_failed_manifest_comparison(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "existing tests")
            base = git(repo, "rev-parse", "HEAD")
            manifest = f"{PACKAGE}/Package.swift"
            (repo / manifest).write_text("// swift-tools-version: 6.1\n")
            snapshot(repo, "change manifest")
            self.assertFalse(gate.check_existing_tests(base)[0])
            self.assertEqual(gate.check_existing_tests(base, frozenset({manifest})), (True, ""))

            timed = gate.timed

            def fail_diff(command, *args, **kwargs):
                if command[:2] == ["git", "diff"]:
                    return subprocess.CompletedProcess(command, 128, "partial ", "diff failed")
                return timed(command, *args, **kwargs)

            with mock.patch.object(gate, "timed", side_effect=fail_diff):
                self.assertEqual(gate.check_existing_tests(base, frozenset({manifest})),
                                 (False, "partial diff failed"))

    def assert_edit(self, before, after, *, patch_parser=False, allowed=False):
        with repository() as (repo, _):
            path = repo / TEST_PATH
            path.write_text(before)
            snapshot(repo, "original Swift file")
            base = git(repo, "rev-parse", "HEAD")
            if after is None:
                path.unlink()
            else:
                path.write_text(after)
            snapshot(repo, "change Swift file")
            parser = re.compile(r"(?!)") if patch_parser else gate._SWIFT_DECLARATION
            with mock.patch.object(gate, "_SWIFT_DECLARATION", parser):
                passed, detail = gate.check_existing_tests(base)
                if allowed:
                    self.assertEqual((passed, detail), (True, ""))
                else:
                    self.assertFalse(passed, detail)
                    self.assertIn(TEST_PATH, detail)
                    self.assertEqual(gate.check_existing_tests(base, frozenset({TEST_PATH})), (True, ""))
            return detail

    def test_emoji_test_is_reported_as_a_deleted_declaration(self):
        self.assertEqual(self.assert_edit("import Testing\n@Test func 🧪() {}\n", "import Testing\n"),
                         f"{TEST_PATH}:🧪: deleted")

    def test_census_protects_tests_even_without_any_parsed_declarations(self):
        for source in (
            "import Testing\n@Test func expiry() { #expect(expired()) }\n",
            "class Cases: XCTestCase { func testExpiry() { XCTAssertTrue(expired()) } }\n",
        ):
            for edit in (source.replace("expired()", "true"), None, f"#if false\n{source}#endif\n"):
                with self.subTest(source=source, edit=edit):
                    detail = self.assert_edit(source, edit, patch_parser=True)
                    self.assertIn("unresolved Swift test syntax", detail)
        self.assert_edit("func expiry() -> Int { 0 }\n", "func expiry() -> Int { 1 }\n",
                         patch_parser=True, allowed=True)

    def test_unresolved_test_markers_and_macros_protect_the_whole_file(self):
        for declaration in (
            "@Testing./* trivia */Test futureModifier func expiry() {}",
            "@`Test` futureModifier func expiry() {}",
            "@Generate struct Cases {}",
            "@MyTest func expiry() {}",
            "#makeTests()",
            "struct Cases { #makeTests() }",
            "@Test func expiry() {}\n#if DEBUG",
        ):
            with self.subTest(declaration=declaration):
                source = f"import Testing\n{declaration}\n"
                self.assertIn("unresolved Swift test syntax", self.assert_edit(source, source + "// edit\n"))

    def test_new_unresolved_syntax_cannot_hide_an_existing_test(self):
        source = "import Testing\n@Test func expiry() {}\n"
        for edit in ("/**/ #if false\n" + source + "#endif\n", source + "@Generate struct Cases {}\n",
                     source + "@Test.Other func unknown() {}\n"):
            with self.subTest(edit=edit):
                self.assert_edit(source, edit)

    def test_new_files_and_edits_without_tests_still_pass(self):
        with repository() as (repo, _):
            path = repo / TEST_PATH
            path.write_text("import Testing\n@Test func expiry() {}\n")
            production = path.with_name("View.swift")
            production.write_text("protocol Connection { func testConnection() }\n#Preview { 0 }\n")
            snapshot(repo, "existing test and production protocol")
            base = git(repo, "rev-parse", "HEAD")
            path.with_name("Generated.swift").write_text("import Testing\n#makeTests()\n")
            production.write_text("protocol Connection { func testConnection() }\n#Preview { 1 }\n")
            snapshot(repo, "add generated tests and edit production")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_aliased_suite_headers_in_the_same_file_and_other_files(self):
        extension = "extension CardTests { @Test func expiry() {} }\n"
        suite = "@Suite struct Cards {}\n"
        for paths, name in (
            ({TEST_PATH: suite + "typealias CardTests = Cards\n" + extension}, "CardTests.expiry"),
            ({TEST_PATH: extension, f"{PACKAGE}/Cards.swift": suite,
              f"{PACKAGE}/Aliases.swift": "typealias CardTests = Cards\n"}, "CardTests.expiry"),
            ({TEST_PATH: extension.replace("CardTests", "KitTests.Outer.CardTests"),
              f"{PACKAGE}/Cards.swift": suite,
              f"{PACKAGE}/Aliases.swift": "enum Outer { typealias CardTests = Cards }\n"},
             "KitTests.Outer.CardTests.expiry"),
        ):
            with self.subTest(paths=paths):
                primary = next(path for path, source in paths.items() if suite in source)
                self.assert_header_change_is_caught(
                    paths, (primary, "@Suite", "@Suite(.disabled())"), f"{TEST_PATH}:{name}")

    def test_xctest_superclass_alias_and_sibling_package_header(self):
        self.assert_header_change_is_caught(
            {TEST_PATH: "class Cases: Support.ProjectCase { func testExpiry() {} }\n",
             "Support/Package.swift": "", "Support/Aliases.swift": "typealias ProjectCase = Base\n",
             "Support/Base.swift": "class Base: XCTestCase {}\n"},
            ("Support/Base.swift", "class Base", "@available(*, unavailable) class Base"),
            f"{TEST_PATH}:Cases.testExpiry",
        )

    def test_unparsed_type_header_cannot_change_a_suite(self):
        self.assert_header_change_is_caught(
            {TEST_PATH: "extension Cards { @Test func expiry() {} }\n",
             f"{PACKAGE}/Cards.swift": "@Suite futureModifier struct Cards {}\n"},
            (f"{PACKAGE}/Cards.swift", "@Suite", "@Suite(.disabled())"), f"{TEST_PATH}:Cards.expiry",
        )

    def test_alias_retargeting_is_rejected_but_production_body_edits_and_new_types_are_not(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text("extension CardTests { @Test func expiry() {} }\n")
            alias = repo / PACKAGE / "Aliases.swift"
            alias.write_text("typealias CardTests = Cards\n")
            production = repo / PACKAGE / "Cards.swift"
            production.write_text("struct Cards { func limit() -> Int { 1 } }\n")
            snapshot(repo, "aliased suite")
            base = git(repo, "rev-parse", "HEAD")
            production.write_text("struct Cards { func limit() -> Int { 2 } }\nstruct Another {}\n")
            snapshot(repo, "edit production and add a type")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            alias.write_text("typealias CardTests = Another\n")
            snapshot(repo, "retarget the suite extension")
            self.assertEqual(gate.check_existing_tests(base), (False, f"{TEST_PATH}:CardTests.expiry: modified"))

    def test_directive_comments_cannot_hide_an_existing_test(self):
        source = "import Testing\n@Test func expiry() {}\n"
        for directive, trailer in (
            ("#if true\n#endif /*\n", ""),
            ("#if true /*\n", "#endif\n"),
            ("#if false\n#else /*\n", "#endif\n"),
        ):
            with self.subTest(directive=directive):
                self.assert_edit(source, directive + source + "// */\n" + trailer)

    def test_directive_condition_after_block_comment_is_protected(self):
        before = "#if true /* condition */ && true\n@Test func expiry() {}\n#endif\n"
        self.assert_edit(before, before.replace("&& true", "&& false"))

    def test_single_line_raw_quotes_cannot_hide_existing_tests(self):
        for hashes in ("#", "##"):
            with self.subTest(hashes=hashes):
                raw = f'{hashes}"""{hashes}'
                before, after = f"import Testing\nlet quote = {raw}\n", f"let other = {raw}\n"
                detail = self.assert_edit(before + "@Test func expiry() {}\n" + after, before + after)
                self.assertEqual(detail, f"{TEST_PATH}:expiry: deleted")

    def test_multiline_raw_quotes_inside_literals_are_not_tests(self):
        before = 'import Testing\nlet text = #"""\n@Test func example() {}\n"""#\n@Test func expiry() {}\n'
        self.assert_edit(before, before.replace("example()", "sample()"), allowed=True)

    def test_unterminated_single_line_string_keeps_file_opaque(self):
        before = 'import Testing\nlet text = #"one\ntwo"#\n@Test func expiry() {}\n'
        self.assertIn("unresolved Swift test syntax", self.assert_edit(before, before.replace("one", "three")))

    def test_inherited_and_unresolved_nested_suite_headers_are_protected(self):
        for declarations in ("class Derived: Base {}\n", ""):
            with self.subTest(declarations=declarations):
                self.assert_header_change_is_caught(
                    {TEST_PATH: "class Base { @Suite struct Inner {} }\n" + declarations
                     + "extension Derived.Inner { @Test func expiry() {} }\n"},
                    (TEST_PATH, "@Suite", "@Suite(.disabled())"), f"{TEST_PATH}:Derived.Inner.expiry")

    def test_new_file_cannot_shadow_an_existing_xctest_base(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(
                "import XCTest\nclass Cases: XCTestCase { func testExpiry() {} }\n")
            snapshot(repo, "existing XCTest")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).with_name("Shadow.swift").write_text("class XCTestCase {}\n")
            snapshot(repo, "shadow the imported XCTest base")
            self.assertEqual(gate.check_existing_tests(base), (False, f"{TEST_PATH}:Cases.testExpiry: modified"))

    def test_keyword_members_cannot_hide_xctest_declarations(self):
        method = "func testExpiry() {}\n"
        for member in ("static", "class", "func", "struct", "actor", "protocol", "import"):
            with self.subTest(member=member):
                binding = f"let linkage = Linkage.{member}\n"
                if member in {"static", "class"}:
                    before = f"import XCTest\nclass Cases: XCTestCase {{\n{binding}{method}}}\n"
                else:
                    before = f"import XCTest\n{binding}class Cases: XCTestCase {{\n{method}}}\n"
                self.assertEqual(self.assert_edit(before, before.replace(method, "")),
                                 f"{TEST_PATH}:Cases.testExpiry: deleted")

    def test_objc_selector_protects_xctest_body_and_unparsed_file(self):
        source = ("import XCTest\nclass Cases: XCTestCase {\n"
                  "    @objc(testBoundary) func generatedBoundary() { XCTAssertTrue(expired()) }\n}\n")
        edited = source.replace("expired()", "true")
        self.assertIn("modified", self.assert_edit(source, edited))
        self.assertIn("unresolved Swift test syntax", self.assert_edit(source, edited, patch_parser=True))

    def test_unknown_attribute_still_protects_suite_and_test_like_context_without_import(self):
        for test_context in ("@Suite struct Cases {}\n", "func testExpiry() {}\n"):
            with self.subTest(test_context=test_context):
                before = test_context + "@Generate struct Helpers {}\n"
                self.assertIn("unresolved Swift test syntax", self.assert_edit(before, before + "// edit\n"))

    def test_swiftui_production_edits_do_not_lock_files_without_test_context(self):
        for has_tests in (False, True):
            with self.subTest(has_tests=has_tests), repository() as (repo, _):
                if has_tests:
                    (repo / TEST_PATH).write_text("import Testing\n@Test func expiry() {}\n")
                view = repo / PACKAGE / "Sources" / "Kit" / "Card.swift"
                view.parent.mkdir(parents=True)
                before = ('import SwiftUI\nstruct Card: View {\n    @State private var count = 0\n'
                          '    var body: some View { Text("count") }\n}\n'
                          'let matching = #Predicate<Int> { $0 > 0 }\n')
                view.write_text(before)
                snapshot(repo, "SwiftUI production source")
                base = git(repo, "rev-parse", "HEAD")
                view.write_text(before.replace("count = 0", "count = 1"))
                if not has_tests:
                    (repo / PACKAGE / "Package.swift").write_text("// swift-tools-version: 6.1\n")
                snapshot(repo, "edit production source")
                self.assertEqual(gate.check_existing_tests(base), (True, ""))


class SwiftReviewProtectionTest(unittest.TestCase):
    def check_edit(self, before, after):
        with repository() as (repo, _):
            for files in (before, after):
                for name, source in files.items():
                    path = repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(source)
                snapshot(repo, "existing Swift sources" if files is before else "proposed edit")
                if files is before:
                    base = git(repo, "rev-parse", "HEAD")
            return gate.check_existing_tests(base)

    def test_xctest_does_not_freeze_unrelated_production_files(self):
        for base in ("XCTestCase", "XCTest.XCTestCase"):
            before = {
                TEST_PATH: f"import XCTest\nclass Cases: {base} {{ func testExpiry() {{}} }}\n",
                f"{PACKAGE}/Sources/Kit/Card.swift": "struct Card {}\n",
                f"{PACKAGE}/Sources/Kit/ID.swift": (
                    "import Foundation\ntypealias ID = UUID\nfunc makeID() -> ID { UUID() }\n"
                ),
            }
            for path, source in (
                (f"{PACKAGE}/Sources/Kit/Card.swift", "struct Card: Sendable {}\n"),
                (f"{PACKAGE}/Sources/Kit/ID.swift", before[f"{PACKAGE}/Sources/Kit/ID.swift"].replace(
                    "UUID()", "ID()",
                )),
            ):
                with self.subTest(base=base, path=path):
                    self.assertEqual(self.check_edit(before, {path: source}), (True, ""))

            with self.subTest(base=base, edit="shadow"):
                passed, detail = self.check_edit(
                    before, {f"{PACKAGE}/Sources/Kit/Shadow.swift": "class XCTestCase {}\n"},
                )
                self.assertFalse(passed, detail)
                self.assertIn("Cases.testExpiry", detail)

    def test_class_before_modifiers_cannot_disable_xctest(self):
        for modifiers in ("public", "override", "public @available(macOS 13, *)"):
            with self.subTest(modifiers=modifiers):
                source = (
                    "import XCTest\n"
                    "class Fixture: XCTestCase {\n"
                    "    func testExpiry() {}\n"
                    "    class func testExpiry() {}\n"
                    "}\n"
                    "class Cases: Fixture {\n"
                    f"    {modifiers} func testExpiry() {{ XCTAssertTrue(expired()) }}\n"
                    "}\n"
                )
                passed, detail = self.check_edit(
                    {TEST_PATH: source},
                    {TEST_PATH: source.replace(f"    {modifiers}", f"    class {modifiers}")},
                )
                self.assertFalse(passed, detail)
                self.assertIn("Cases.testExpiry", detail)

    def test_open_ended_range_does_not_hide_following_xctest(self):
        test = "func testExpiry() { XCTAssertTrue(expired()) }"
        for expression in ("0...", "0 ..."):
            source = f"import XCTest\nclass Cases: XCTestCase {{\nlet valid = {expression}\n{test}\n}}\n"
            for replacement in ("", test.replace("expired()", "true")):
                with self.subTest(expression=expression, replacement=replacement):
                    action = "modified" if replacement else "deleted"
                    self.assertEqual(
                        self.check_edit({TEST_PATH: source}, {TEST_PATH: source.replace(test, replacement)}),
                        (False, f"{TEST_PATH}:Cases.testExpiry: {action}"),
                    )

    def test_new_file_cannot_shadow_project_xctest_base(self):
        before = {
            f"{PACKAGE}/Sources/TestSupport/FixtureCase.swift": (
                "import XCTest\nopen class FixtureCase: XCTestCase {}\n"
            ),
            TEST_PATH: (
                "import TestSupport\nfinal class Inherited: FixtureCase {\n"
                "    func testExpiry() { XCTAssertTrue(expired()) }\n}\n"
            ),
        }
        self.assertEqual(
            self.check_edit(before, {
                str(Path(TEST_PATH).with_name("FixtureCase.swift")): "class FixtureCase {}\n",
            }),
            (False, f"{TEST_PATH}:Inherited.testExpiry: modified"),
        )

    def test_invalid_inactive_tokens_cannot_hide_existing_test(self):
        source = "import Testing\n@Test func expiry() { #expect(expired()) }\n"
        for condition in ("compiler(>=99)", "swift(>=99)"):
            for invalid in ("""let quote = '"' /* "\n""", "let pattern = #/ x\n/*\n/#\n"):
                with self.subTest(condition=condition, invalid=invalid):
                    after = (
                        f"import Testing\n#if {condition}\n{invalid}#endif\n"
                        "@Test func expiry() { #expect(expired()) }\n"
                        "#if true // */\n#endif\n"
                    )
                    passed, detail = self.check_edit({TEST_PATH: source}, {TEST_PATH: after})
                    self.assertFalse(passed, detail)
                    self.assertIn(TEST_PATH, detail)

    def test_valid_extended_regexes_do_not_freeze_test_file(self):
        for regex in ("#/x/#", "#/  \nx\n/#"):
            with self.subTest(regex=regex):
                source = f"import Testing\nlet pattern = {regex}\n@Test func expiry() {{}}\n"
                self.assertEqual(
                    self.check_edit({TEST_PATH: source}, {TEST_PATH: source + "let helper = 0\n"}),
                    (True, ""),
                )


class SwiftBugGateTest(unittest.TestCase):
    def test_discovers_swiftpm_xctest_and_testing_handoff_ids(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            (repo / PACKAGE / "Sources").mkdir()
            (repo / PACKAGE / "Sources" / "Example.swift").write_text("@Test func customTest() {}")
            (repo / "Tests").mkdir()
            (repo / "Tests" / "NotAPackage.swift").write_text(SOURCE)
            snapshot(repo, "Swift tests")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual(
                {record["qualified"] for record in records.values()},
                {"LegacyTests.testExpired", "HomeMedicineCardTests.hiddenAfter24h",
                 "HomeMedicineCardTests.boundary", "topLevel", "customTest"},
            )
            for test_id in ("LegacyTests.testExpired", "HomeMedicineCardTests.hiddenAfter24h",
                            "HomeMedicineCardTests.boundary", "topLevel"):
                for alias in (test_id, f"{PACKAGE}::{test_id}"):
                    flags = dispatch.gate_flags(None, {"bug"}, "", f"Repro test: {alias}")
                    matches = [r for r in records.values()
                               if gate._matches_test_id(flags["repro_test"], r)]
                    self.assertEqual(len(matches), 1, alias)
                    self.assertEqual(matches[0]["package"], PACKAGE)

    def test_swift_package_declarations_reject_invalid_metadata(self):
        for value in ('"/tmp/Kit"', '"../Kit"', '"packages/../Kit"', '""', "12", "false", "[]"):
            with self.subTest(value=value), repository() as (repo, _):
                (repo / ".factory.toml").write_text(
                    '[[gate.check]]\nname = "declared"\nrun = ["true"]\n'
                    f'swift_package = {value}\n',
                )
                with self.assertRaisesRegex(config.ConfigError, r"'declared'.*swift_package"):
                    config.load(repo)

    def test_only_explicit_package_metadata_marks_a_check(self):
        with repository() as (repo, _):
            (repo / ".factory.toml").write_text(
                '[[gate.check]]\nname = "root"\nrun = ["wrapper", "anything"]\n'
                'swift_package = "."\n'
                '[[gate.check]]\nname = "undeclared"\nrun = ["swift", "test"]\n',
            )
            root, undeclared = config.load(repo).checks
            self.assertEqual(root.swift_package, Path("."))
            self.assertIsNone(undeclared.swift_package)

    def test_swift_reproduction_runs_head_before_red_and_preserves_configured_argv(self):
        for before, after, expected, attempts in (
            ("red", "green", REPRO_PASS, ["default green", "default red"]),
            ("compile-error", "green", REPRO_PASS, ["default green", "default compile-error"]),
            ("colored-compile-error", "green", REPRO_PASS,
             ["default green", "default colored-compile-error"]),
            ("green", "different-module", BEFORE_FAIL, ["default different-module", "default green"]),
            ("red", "different-module", REPRO_PASS, ["default different-module", "default red"]),
            ("red", "red", HEAD_FAIL, ["default red"]),
            ("red", "pass-nonzero", HEAD_FAIL, ["default pass-nonzero"]),
            ("red", "one-case", REPRO_PASS, ["default one-case", "default red"]),
        ):
            with self.subTest(before=before, after=after), repository() as (repo, base):
                introduce_repro(repo, before=before, after=after)
                log = repo / "repro.log"
                with mock.patch.dict(os.environ, {"REPRO_LOG": str(log)}):
                    results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results), expected, results)
                self.assertEqual(log.read_text().splitlines(), attempts)

    def test_head_selects_first_runner_with_evidence_and_only_that_runner_runs_red(self):
        for first, second, expected, attempts in (
            ("no-match", "green", REPRO_PASS, ["first green", "second green", "second red"]),
            ("no-match-error", "green", REPRO_PASS, ["first green", "second green", "second red"]),
            ("launcher-error", "green", REPRO_PASS, ["second green", "second red"]),
            ("no-match", "no-match", HEAD_FAIL, ["first green", "second green"]),
            ("red", "green", HEAD_FAIL, ["first green"]),
            ("red-incomplete", "green", HEAD_FAIL, ["first green"]),
            ("pass-nonzero", "green", HEAD_FAIL, ["first green"]),
            ("green", "green", REPRO_PASS, ["first green", "first red"]),
        ):
            with self.subTest(first=first, second=second), repository() as (repo, base):
                introduce_repro(repo)
                original, = gate.cfg.checks
                gate.cfg.checks = [
                    config.Check(
                        name=name, swift_package=Path(PACKAGE),
                        run=[str(repo / "missing-launcher")] if mode == "launcher-error" else
                            ["env", f"CHECK_NAME={name}", f"HEAD_OUTCOME={mode}", *original.run],
                    )
                    for name, mode in (("first", first), ("second", second))
                ]
                log = repo / "repro.log"
                with mock.patch.dict(os.environ, {"REPRO_LOG": str(log)}):
                    result = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(result), expected, result)
                self.assertEqual(log.read_text().splitlines(), attempts)

    def test_swift_timeout_and_worktree_failure_are_not_red(self):
        for outcome, code in (("failed", 124), (None, 1)):
            with self.subTest(outcome=outcome, code=code), repository() as (repo, base):
                introduce_repro(repo)
                run = gate._run_swift_repro

                def run_with_red_failure(check, record, execution, ref=None, *, run=run, outcome=outcome, code=code):
                    if ref is None:
                        return run(check, record, execution)
                    return subprocess.CompletedProcess([], code, "failure", ""), outcome

                with mock.patch.object(gate, "_run_swift_repro", side_effect=run_with_red_failure):
                    result = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(result), BEFORE_FAIL, result)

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
                with mock.patch.object(gate, "_run_swift_repro") as launch:
                    results = gate.check_bug_reproduction(base, REPRO, None)
                launch.assert_not_called()
                self.assertEqual(verdicts(results), HEAD_FAIL, results)
                self.assertIn(diagnostic, results[0][2])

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
            selector = gate._swift_selector(record)
            self.assertRegex("AnyModule.Outer/Inner/boundary(value:)/Nested.swift:4:9", selector)
            self.assertNotRegex("AnyModule.Outer/boundary(value:)", selector)
            self.assertNotRegex("AnyModule.Outer/Inner/boundaryExtra(value:)", selector)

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
                    support = repo / PACKAGE / "Sources" / "Support"
                    support.mkdir(parents=True)
                    (support / "ProjectTestCase.swift").write_text(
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
                        self.assertRegex(
                            "AnyModule." + record["qualified"].replace(".", "/"),
                            gate._swift_selector(record),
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

    def test_conditions_around_attributes_are_protected(self):
        for source in (
            "#if DEBUG\n@Test\n#endif\nfunc expires() { #expect(expired()) }\n",
            "#if DEBUG\n@Suite(.serialized)\n#endif\nstruct Cards { @Test func expires() { #expect(expired()) } }\n",
            "@Test\n#if DEBUG\n@MainActor\n#endif\nfunc expires() { #expect(expired()) }\n",
        ):
            with self.subTest(source=source), repository() as (repo, _):
                (repo / TEST_PATH).write_text(source)
                snapshot(repo, "existing test with a conditional attribute")
                base = git(repo, "rev-parse", "HEAD")
                (repo / TEST_PATH).write_text(source.replace("#if DEBUG", "#if false"))
                snapshot(repo, "turn the attribute off")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn("expires: modified", detail)

    def test_deleting_a_test_after_a_selective_import_is_caught(self):
        self.assert_deletion_is_caught(
            "import Testing\nimport struct Foundation.Date\n", "@Test func expires() { #expect(expired()) }\n")

    def test_deleting_a_nonsending_test_is_caught(self):
        self.assert_deletion_is_caught(
            "import Testing\n", "@Test nonisolated(nonsending) func expires() async { #expect(expired()) }\n")

    def assert_deletion_is_caught(self, source, test):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(source + test)
            snapshot(repo, "existing test")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).write_text(source)
            snapshot(repo, "delete it")
            self.assertEqual(gate.check_existing_tests(base), (False, f"{TEST_PATH}:expires: deleted"))

    def test_enclosing_package_check_reproduces_a_test_below_a_nested_manifest(self):
        for name, expected in ((REPRO, REPRO_PASS), (f".::{REPRO}", REPRO_PASS),
                               (f"{PACKAGE}::{REPRO}", HEAD_FAIL)):
            with self.subTest(name=name), repository() as (repo, base):
                (repo / "Package.swift").write_text("// swift-tools-version: 6.0\n")
                introduce_repro(repo)
                inner, = gate.cfg.checks
                gate.cfg.checks = [config.Check(name="outer", run=inner.run, swift_package=Path("."))]
                results = gate.check_bug_reproduction(base, name, None)
                self.assertEqual(verdicts(results), expected, results)
                if expected is HEAD_FAIL:
                    self.assertIn(f'`swift_package = "{PACKAGE}"` to', results[0][2])

                gate.cfg.checks = []
                (_, _, detail), = gate.check_bug_reproduction(base, name, None)
                suggested = [f'`swift_package = "{package}"`' for package in (PACKAGE, ".")
                             if name in (REPRO, f"{package}::{REPRO}")]
                self.assertIn(f"add {' or '.join(suggested)} to", detail)

    def test_a_package_qualified_id_prefers_that_package_own_test(self):
        nested = f"{PACKAGE}/Tests/KitTests/Boundary.swift"
        for commits, test_id, expected in (
            ((nested, "zRoot.swift"), ".::boundary", "zRoot.swift"),
            (("zRoot.swift", nested), ".::boundary", "zRoot.swift"),
            ((nested, "zRoot.swift"), f"{PACKAGE}::boundary", nested),
            ((nested,), ".::boundary", nested),
        ):
            with self.subTest(commits=commits, test_id=test_id), repository() as (repo, base):
                (repo / "Package.swift").write_text("// swift-tools-version: 6.0\n")
                for path in commits:
                    (repo / path).write_text("@Test func boundary() {}\n")
                    snapshot(repo, "add a test")
                (repo / "fix.txt").write_text("fix")
                snapshot(repo, "fix")
                with mock.patch.object(gate, "_check_swift_reproduction", return_value=[]) as launch:
                    gate.check_bug_reproduction(base, test_id, None)
                self.assertEqual(launch.call_args.args[2]["path"], expected)

    def test_package_qualified_swift_id_never_selects_a_rust_test(self):
        swift, rust = "@Test func boundary() {}\n", "#[test]\nfn boundary() {}\n"
        qualified = f"{PACKAGE}::boundary"
        # Each commit adds the listed languages; "base" ones exist before the branch.
        for test_id, commits, expected in (
            (qualified, ("", "rust swift"), "swift"),
            (qualified, ("", "rust", "swift"), "swift"),
            (qualified, ("", "swift", "rust"), "swift"),
            (qualified, ("swift", "rust"), "no bug-ticket commit adds"),
            (qualified, ("", "rust"), "rust"),
            ("card::boundary", ("", "rust swift"), "rust"),
            ("boundary", ("swift", "rust"), "rust"),
            ("boundary", ("rust", "swift"), "swift"),
            ("boundary", ("", "rust swift"), "ambiguous"),
            ("boundary", ("", "rust", "swift"), "ambiguous"),
            ("boundary", ("", "swift", "rust"), "ambiguous"),
        ):
            with self.subTest(test_id=test_id, commits=commits), repository() as (repo, _):
                for index, languages in enumerate(commits):
                    for language in languages.split():
                        path = TEST_PATH if language == "swift" else "card.rs"
                        (repo / path).write_text(swift if language == "swift" else rust)
                    (repo / "commit.txt").write_text(str(index))
                    snapshot(repo, f"add {languages}")
                    if index == 0:
                        base = git(repo, "rev-parse", "HEAD")
                (repo / "fix.txt").write_text("fix")
                snapshot(repo, "fix")
                with mock.patch.object(gate, "_check_swift_reproduction",
                                       return_value=[("ran", "swift", "")]) as launch, \
                        mock.patch.object(gate, "_run_at", return_value=(
                            subprocess.CompletedProcess([], 0, "", ""), True)) as cargo:
                    (_, status, detail), *_ = gate.check_bug_reproduction(base, test_id, None)
                self.assertEqual((launch.called, cargo.called), (expected == "swift", expected == "rust"), detail)
                if expected not in {"swift", "rust"}:
                    self.assertEqual(status, "FAIL")
                    self.assertIn(expected, detail)

    def test_later_tier_checks_are_not_repro_runners(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            original = (repo / ".factory.toml").read_text()
            for tier, expected in (("release", HEAD_FAIL), ("pr", HEAD_FAIL), ("attempt", REPRO_PASS)):
                with self.subTest(tier=tier):
                    (repo / ".factory.toml").write_text(original + f'when = "{tier}"\n')
                    gate.cfg.checks = config.load(repo).checks
                    log = repo / f"{tier}.log"
                    with mock.patch.dict(os.environ, {"REPRO_LOG": str(log)}):
                        results = gate.check_bug_reproduction(base, REPRO, None)
                    self.assertEqual(verdicts(results), expected, results)
                    self.assertEqual(log.exists(), tier == "attempt")
                    if expected is HEAD_FAIL:
                        self.assertIn("attempt-tier", results[0][2])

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
                records = gate._swift_tests(TEST_PATH, source, (Path(PACKAGE),), {})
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
            selector = gate._swift_selector(matches[0])
            self.assertRegex("AnyModule.Outer/Inner/boundary()", selector)
            self.assertNotRegex("AnyModule.Outer/boundary()", selector)

            primary.write_text("@Suite(.disabled()) struct Outer { @Suite struct Inner {} }\n")
            snapshot(repo, "disable the enclosing suite")
            self.assertEqual(
                gate.check_existing_tests(base),
                (False, f"{TEST_PATH}:Outer.Inner.boundary: modified"),
            )

    def test_swift_runner_uses_only_checks_declaring_the_package(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text("@Test func boundary() { #expect(true) }\n")
            (repo / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            (repo / "Root.swift").write_text("@Test func rootBoundary() {}\n")
            snapshot(repo, "nested Swift packages")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            by_name = {record["qualified"]: record for record in records.values()}
            root, nested = by_name["rootBoundary"], by_name["boundary"]

            declared, = gate.cfg.checks
            undeclared = config.Check(
                name="looks-like-swift", run=["swift", "test", "--package-path", PACKAGE],
            )
            unrelated = config.Check(
                name="wrong-package", run=declared.run, swift_package=Path("packages/Other"),
            )
            second = config.Check(
                name="second", run=["other-wrapper"], swift_package=Path(PACKAGE),
            )
            gate.cfg.checks = [undeclared, unrelated, declared, second]
            self.assertEqual(gate._swift_repro_checks("boundary", nested), [declared, second])
            self.assertTrue(declared.exclusive)
            self.assertEqual(gate._swift_repro_checks("rootBoundary", root), [])

            outer = config.Check(name="outer", run=["swift", "test"], swift_package=Path("."))
            gate.cfg.checks = [outer, declared]
            for test_id, checks in (("boundary", [declared, outer]), (f"{PACKAGE}::boundary", [declared]),
                                    (".::boundary", [outer])):
                self.assertEqual(gate._swift_repro_checks(test_id, nested), checks, test_id)

            gate.cfg.checks = [undeclared, unrelated]
            self.assertEqual(gate._swift_repro_checks("boundary", nested), [])
            self.assertEqual(gate.check_existing_tests("HEAD"), (True, ""))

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

    def test_adding_same_named_suite_does_not_invalidate_existing_suite_headers(self):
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
                "@Suite(.disabled()) struct Cards { @Test func expires() { #expect(true) } }\n",
            )
            snapshot(repo, "add unrelated Cards suite in OtherTests")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_plain_class_methods_are_excluded_but_extensions_and_inheritance_are_conservative(self):
        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(
                "class Helper { func testRepro() { missingAPI() } }\n"
                "extension Helper { func testInExtension() {} }\n"
                "class Candidate: UnknownSuperclass { func testInherited() {} }\n"
                "@Test func actualTest() { #expect(true) }\n",
            )
            snapshot(repo, "unresolved inheritance and ordinary methods")
            (repo / "fix.txt").write_text("fix commit")
            snapshot(repo, "fix")
            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual(
                {record["qualified"] for record in records.values()},
                {"Helper.testInExtension", "Candidate.testInherited", "actualTest"},
            )
            name = "Helper.testRepro"
            results = gate.check_bug_reproduction(base, name, None)
            self.assertEqual(results, [
                ("bug-repro", "FAIL",
                 f"no bug-ticket commit adds declared reproduction test `{name}`"),
            ])

    def test_success_without_selected_swift_test_execution_is_not_a_pass(self):
        for state in ("no-match", "skipped", "unrelated", "zero-cases",
                      "other-checkout", "other-file", "other-line"):
            with self.subTest(state=state), repository() as (repo, base):
                introduce_repro(repo, after=state)
                log = repo / "repro.log"
                with mock.patch.dict(os.environ, {"REPRO_LOG": str(log)}):
                    results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results), HEAD_FAIL, results)
                self.assertEqual(log.read_text().splitlines(), [f"default {state}"])

    def test_red_rejects_missing_execution_even_with_nonzero_exit(self):
        for state in ("no-match", "no-match-error", "zero-cases", "other-checkout"):
            with self.subTest(state=state), repository() as (repo, base):
                introduce_repro(repo, before=state)
                results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results), BEFORE_FAIL, results)

    def test_two_added_xctest_declarations_matching_the_handoff_prevent_launch(self):
        with repository() as (repo, base):
            source = "class LegacyTests: XCTestCase { func testExpired() {} }\n"
            (repo / TEST_PATH).write_text(source)
            other = repo / PACKAGE / "Tests" / "OtherTests" / "Expiry.swift"
            other.parent.mkdir(parents=True)
            other.write_text(source)
            snapshot(repo, "introduce two matching XCTest declarations")
            (repo / PACKAGE / "value.txt").write_text("green")
            snapshot(repo, "fix")
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, f"{PACKAGE}::LegacyTests.testExpired", None)
            launch.assert_not_called()
            assert_xctest_rejected(self, results)

    def test_manifest_changes_are_protected_if_the_package_has_existing_tests(self):
        for name, operation in (
            ("Package.swift", "edit"), ("Package.swift", "delete"),
            ("Package@swift-6.0.swift", "edit"), ("Package@swift-6.0.swift", "delete"),
            ("Package@swift-6.0.swift", "add"),
        ):
            with self.subTest(name=name, operation=operation), repository() as (repo, _):
                (repo / TEST_PATH).write_text("@Test func expires() {}")
                manifest = repo / PACKAGE / name
                if operation != "add":
                    manifest.write_text("// swift-tools-version: 6.0\n")
                snapshot(repo, "existing package tests")
                base = git(repo, "rev-parse", "HEAD")
                if operation == "delete":
                    manifest.unlink()
                else:
                    manifest.write_text("// swift-tools-version: 6.0\n// changed manifest\n")
                snapshot(repo, "change package manifest")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn(f"{PACKAGE}/{name}", detail)
                self.assertIn("SwiftPM manifest changed in a package with existing tests", detail)

    def test_manifest_change_in_package_without_existing_tests_is_allowed(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text("@Test func expires() {}")
            other = repo / "packages" / "Other"
            other.mkdir()
            manifest = other / "Package.swift"
            manifest.write_text("// swift-tools-version: 6.0\n")
            snapshot(repo, "only Kit has tests")
            base = git(repo, "rev-parse", "HEAD")
            manifest.write_text("// swift-tools-version: 6.0\n// changed manifest\n")
            snapshot(repo, "change Other manifest")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
