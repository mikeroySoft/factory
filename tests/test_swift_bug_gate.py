"""Swift bug repro discovery/protection works without a Swift toolchain on the gate host."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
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


def failing_git(*prefix):
    """Fail the Git subcommand that starts with `prefix`, with text on both output streams."""
    timed = gate.timed

    def run(command, *args, **kwargs):
        if command[1:1 + len(prefix)] == list(prefix):
            return subprocess.CompletedProcess(command, 128, "partial ", "failure")
        return timed(command, *args, **kwargs)

    return mock.patch.object(gate, "timed", side_effect=run)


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
            f"                _filePath=str(source), line={line} + (state == 'other-line'),\n"
            "                column=6 + (state == 'other-column')))\n"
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


def xctest_probe(repo, probe, build_system="native", *, linux_alias_standin=False):
    def write(path, source):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source)

    if probe in {"selector-alias", "compiled-alias"}:
        targets = '.target(name: "Values"), .testTarget(name: "AppTests", dependencies: ["Values"])'
        method = ("func testBoundary" if linux_alias_standin
                  else "@objc(testBoundary) func generatedBoundary")
        call = "testBoundary(); " if probe == "compiled-alias" else ""
        write("wrapper.sh", "cp template.txt Tests/AppTests/Generated.swift\n"
              f'exec swift test --build-system {build_system} "$@"\n')
        command = '["sh", "wrapper.sh"]'
        write("template.txt", "import XCTest\nimport Values\nfinal class Legacy: XCTestCase {\n"
              f"    {method}() {{ {call}XCTAssertTrue(fixtureValue) }}\n}}\n")
        flag = "Sources/Values/Flag.swift"
        value = "public let fixtureValue"
        path = "Tests/AppTests/Repro.swift"
        if probe == "compiled-alias":
            repro = """import XCTest
@nonobjc extension Legacy {
    func testBoundary() {
        XCTAssertTrue(true)
        XCTAssertNotNil(self)
    }
}
"""
        else:
            repro = """import XCTest
#if NEVER_DEFINED
extension Legacy {
    func testBoundary() { XCTFail("intended repro always fails") }
}
#endif
"""
    else:
        targets = '.target(name: "Support"), .testTarget(name: "AppTests", dependencies: ["Support"])'
        command = f'["swift", "test", "--build-system", "{build_system}"]'
        write("Sources/Support/Fixture.swift", """import XCTest
open class Fixture: XCTestCase {
    open func testBoundary() { XCTAssertTrue(flag, "inherited body") }
}
""")
        flag = "Sources/Support/Flag.swift"
        value = "let flag"
        path = "Tests/AppTests/Override.swift"
        inactive = "Linux" if sys.platform == "darwin" else "macOS"
        imports = "import XCTest\nimport Support\n"
        write("Tests/AppTests/Legacy.swift",
              imports + f"#if !os({inactive})\npublic final class Legacy: Fixture {{}}\n#endif\n")
        repro = imports + (f'#if os({inactive})\npublic final class Legacy: Fixture {{\n'
                           '    public override func testBoundary() { XCTFail("intended override") }\n}\n#endif\n')
        if sys.platform != "darwin":
            # Linux discovery does not enumerate a method inherited from another module.
            write("Tests/LinuxMain.swift", """import XCTest
import AppTests
XCTMain([testCase([("testBoundary", Legacy.testBoundary)])])
""")

    write("Package.swift", "// swift-tools-version: 6.0\nimport PackageDescription\n"
          f'let package = Package(name: "Fixture", targets: [{targets}])\n')
    write(".factory.toml", f'[[gate.check]]\nname = "swift"\nrun = {command}\nswift_package = "."\n')
    gate.configure(config.load(repo))
    write(flag, f"{value} = false\n")
    snapshot(repo, "base with alternate XCTest body")
    base = git(repo, "rev-parse", "HEAD")
    write(path, repro)
    snapshot(repo, "introduce intended repro")
    write(flag, f"{value} = true\n")
    snapshot(repo, "fix alternate body")
    return base


def assert_xctest_rejected(test, rows, diagnostic):
    test.assertEqual([status for _, status, _ in rows], ["FAIL"], rows)
    test.assertIn(diagnostic, rows[0][2])


XCTEST_SOURCE = """import XCTest
final class Legacy: XCTestCase {
    func testBoundary() {
        XCTAssertTrue(fixtureValue)
        XCTAssertNotNil(self)
    }
}
"""


@contextmanager
def fake_xctest(*, head="covered", red="covered", probe=None, layout="native"):
    real = gate.timed
    exports = {}
    invocations = []

    def run(command, *args, **kwargs):
        if command[0] == "git":
            return real(command, *args, **kwargs)
        if "llvm-profdata" in command:
            return subprocess.CompletedProcess(command, 0, b"", b"")
        if "llvm-cov" in command:
            report = exports[Path(command[command.index("export") + 1])]
            return subprocess.CompletedProcess(command, 0, report, b"")
        if command[:2] == ["swift", "demangle"]:
            return subprocess.CompletedProcess(command, 0, kwargs["input_data"], b"")
        checkout = kwargs["cwd"]
        fixed = (checkout / "fix.txt").exists() if not probe else True
        state = head if fixed else red
        invocations.append(state)
        if not {"--enable-code-coverage", "--scratch-path", "--disable-swift-testing",
                "--parallel", "--verbose", "--xunit-output"}.issubset(command):
            state = "missing"
        if state == "compile":
            return subprocess.CompletedProcess(command, 1, "Repro.swift:4:9: error: missing API", "")
        module = "AppTests" if probe else "KitTests"
        path = checkout / TEST_PATH
        if probe == "selector-alias":
            path = checkout / "Tests/AppTests/Generated.swift"
        elif probe == "compiled-alias":
            path = checkout / "Tests/AppTests/Repro.swift"
        elif probe == "override":
            path = checkout.resolve() / "Sources/Support/Fixture.swift"
        elif state == "stale":
            path = Path("/old-checkout") / TEST_PATH
        test = f"{module}.Legacy.{'otherTest' if state == 'indirect' else 'testBoundary'}"
        if state == "wrong-module":
            test = "OtherTests.Legacy.testBoundary"
        elif state == "moduleless-twin":
            test = "Legacy.testBoundary"
        status = "skipped" if state == "skipped" else "passed" if fixed else "failed"
        output = f"Test Case '{test}' started at 2026-01-01.\nTest Case '{test}' {status} (0.001 seconds).\n"
        if state == "extra-test":
            output += output.replace("testBoundary", "otherTest")
        if state == "duplicate":
            output += output
        if state != "missing":
            xunit = Path(command[command.index("--xunit-output") + 1])
            classname = {
                "xunit-wrong-module": "OtherTests.Legacy",
                "xunit-wrong-suite": f"{module}.Other",
                "xunit-no-module": "Legacy",
                "xunit-empty-classname": "",
            }.get(state, f"{module}.Legacy")
            method = {"xunit-wrong-method": "otherTest", "xunit-empty-method": ""}.get(state, "testBoundary")
            failure = "<failure message=\"failure\"/>" if not fixed else ""
            if state == "xunit-failure":
                failure = "<failure/>"
            elif state == "xunit-success":
                failure = ""
            testcase = f'<testcase classname="{classname}" name="{method}">{failure}</testcase>'
            cases = {"xunit-no-testcases": "", "xunit-two-testcases": testcase * 2}.get(state, testcase)
            if state != "xunit-missing":
                xml = f"<testsuites><testsuite>{cases}</testsuite></testsuites>"
                xunit.write_text({
                    "xunit-empty": "",
                    "xunit-malformed": "<testsuites>",
                    "xunit-unknown-encoding": '<?xml version="1.0" encoding="unknown"?><testsuites/>',
                }.get(state, xml))
            scratch = Path(command[command.index("--scratch-path") + 1])
            build = scratch / ("triple/debug" if layout == "native" else "triple/Products/Debug")
            coverage = build / "codecov"
            coverage.mkdir(parents=True)
            profile = coverage / "fixture.profraw"
            profile.write_bytes(b"profile written by this run")
            if state == "old-profile":
                os.utime(profile, (1, 1))
            original = f"Tests/AppTests/{'Override' if probe == 'override' else 'Repro'}.swift" if probe else TEST_PATH
            package = checkout if probe else checkout / PACKAGE
            if state == "wrong-package":
                package = checkout.resolve() / "Sibling"
            if layout == "native":
                binary = build / "FixturePackageTests.xctest"
                (build / "description.json").write_text(json.dumps({
                    "builtTestProducts": [{"packagePath": str(package), "binaryPath": str(binary)}],
                    "swiftCommands": {"fixture": {
                        "moduleName": module, "sources": [str(checkout / original)],
                    }},
                    "testEntryPointCommands": {} if state == "custom-entry" else {"runner": {}},
                }))
            else:
                binary = build / f"{module}.xctest/Contents/MacOS/{module}"
                binary.parent.mkdir(parents=True)
                reference = module
                settings = {"PRODUCT_MODULE_NAME": module}
                if layout == "swiftbuild-6.3":
                    reference = "$(EXECUTABLE_NAME)"
                    settings.update(PRODUCT_NAME="$(TARGET_NAME)", TARGET_NAME=module)
                    if state == "wrong-product-name":
                        settings["TARGET_NAME"] = "OtherTests"
                plan = [
                    {"type": "workspace", "contents": {"path": str(package)}},
                    {"type": "project", "contents": {"projectDirectory": str(package), "targets": ["tests"]}},
                    {"type": "target", "signature": "tests", "contents": {
                        "productTypeIdentifier": "com.apple.product-type.bundle.unit-test",
                        "productReference": {"name": reference},
                        "buildConfigurations": [{"buildSettings": settings}],
                    }},
                ]
                (scratch / "manifest.pif").write_text(json.dumps(plan))
            binary.touch()
            segments = [[3, 25, 1, True, True, False], [4, 9, 1, True, True, False],
                        [5, 9, 1, True, True, False], [6, 6, 0, False, False, False]]
            if layout == "swiftbuild" and state == "multiple-bundles":
                (build / "OtherTests.xctest").mkdir()
            if state == "zero":
                segments[2:3] = [[4, 36, 0, True, False, True], [5, 9, 0, True, True, False]]
            if state == "empty":
                segments = []
            functions = [{"name": f"{module}.Legacy.testBoundary() -> ()", "filenames": [str(path)],
                          "count": 2 if state == "repeat-body" else 1,
                          "regions": [[3, 25, 6, 6, 1, 0, 0, 0]]}]
            if state in {"moduleless-twin", "same-module-overload"} or probe == "compiled-alias":
                other, symbol = {
                    "moduleless-twin": (checkout / PACKAGE / "Tests/OtherTests/Generated.swift",
                                        "OtherTests.Legacy.testBoundary()"),
                    "same-module-overload": (path.with_name("Overload.swift"),
                                             f"{module}.Legacy.testBoundary() async"),
                }.get(state, (path.with_name("Generated.swift"), "AppTests.Legacy.generatedBoundary()"))
                other.parent.mkdir(parents=True, exist_ok=True)
                other.write_text((checkout / "template.txt").read_text() if probe else "import XCTest\n")
                functions.append({"name": f"{symbol} -> ()", "filenames": [str(other)], "count": 1,
                                  "regions": [[4, 26, 4, 60, 1, 0, 0, 0]]})
            if state in {"setup", "shared-line"}:
                name = "setUp" if state == "setup" else "helper"
                location = path.with_name("Fixture.swift") if state == "setup" else path
                functions.append({"name": f"{module}.Legacy.{name}() -> ()", "count": 1,
                                  "filenames": [str(location)], "regions": [[6, 14, 6, 38, 1, 0, 0, 0]]})
            version = "3.0.1" if layout == "swiftbuild-6.3" else "2.0.1"
            if state == "unknown-format":
                version = "4.0.0"
            report = {"type": "llvm.coverage.json.export", "version": version,
                      "data": [{"files": [{"filename": str(path), "segments": segments}],
                                "functions": functions}]}
            if state == "malformed":
                segments[0][2] = "1"
            if state == "ambiguous":
                report["data"][0]["files"] *= 2
            exports[binary] = b"{bad" if state == "bad-json" else json.dumps(report).encode()
        return subprocess.CompletedProcess(command, int(not fixed), output, "")

    with mock.patch.object(gate, "timed", side_effect=run):
        yield invocations


class XCTestReproCoverageTest(unittest.TestCase):
    def repro(self, *, head="covered", red="covered", source=XCTEST_SOURCE, layout="native"):
        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(source)
            snapshot(repo, "introduce XCTest repro")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            with fake_xctest(head=head, red=red, layout=layout) as calls:
                return gate.check_bug_reproduction(base, f"{PACKAGE}::Legacy.testBoundary", None), calls

    def test_accepts_only_two_covered_attempts(self):
        for layout in ("native", "swiftbuild", "swiftbuild-6.3"):
            with self.subTest(layout=layout):
                rows, calls = self.repro(layout=layout)
                self.assertEqual(verdicts(rows), REPRO_PASS, rows)
                self.assertEqual(len(calls), 2)
                for _, _, detail in rows:
                    self.assertIn("2 covered body lines", detail)
        for side in ("head", "red"):
            for state, diagnostic in (
                ("missing", "missing or ambiguous SwiftPM coverage build layout"),
                ("stale", "no unique LLVM coverage mapping"),
            ):
                with self.subTest(side=side, state=state):
                    rows, _ = self.repro(**{side: state})
                    assert_xctest_rejected(self, rows, diagnostic)

    def test_rejects_unattributed_or_invalid_coverage(self):
        only_one = "expected exactly one matching XCTest start and completion"
        for state, diagnostic in (
            ("old-profile", "missing, stale or relocated SwiftPM coverage artifacts"),
            ("malformed", "malformed LLVM coverage segments"),
            ("bad-json", "Expecting property name enclosed in double quotes"),
            ("unknown-format", "unsupported LLVM coverage export format"),
            ("ambiguous", "no unique LLVM coverage mapping"),
            ("zero", "zero or no countable lines"),
            ("empty", "zero or no countable lines"),
            ("wrong-module", "the XCTest completion does not identify KitTests.Legacy.testBoundary"),
            ("wrong-package", "the wrapper tested a different SwiftPM package"),
            ("indirect", "the XCTest completion does not identify KitTests.Legacy.testBoundary"),
            ("extra-test", only_one),
            ("duplicate", only_one),
            ("repeat-body", "does not identify one execution of the declared XCTest body"),
            ("same-module-overload", "LLVM coverage does not identify a unique declared XCTest method"),
            ("setup", "XCTest lifecycle code could account for coverage"),
            ("shared-line", "another function shares the counted XCTest body lines"),
        ):
            with self.subTest(state=state):
                rows, _ = self.repro(head=state)
                assert_xctest_rejected(self, rows, diagnostic)

    def test_xunit_requires_one_fully_qualified_testcase(self):
        identity = "the SwiftPM xUnit testcase does not identify KitTests.Legacy/testBoundary"
        count = "expected exactly one testcase in the SwiftPM xUnit report"
        for state, diagnostic in (
            ("xunit-missing", "missing, stale or relocated SwiftPM xUnit report"),
            ("xunit-malformed", "malformed SwiftPM xUnit report"),
            ("xunit-unknown-encoding", "malformed SwiftPM xUnit report"),
            ("xunit-empty", "malformed SwiftPM xUnit report"),
            ("xunit-no-testcases", count),
            ("xunit-two-testcases", count),
            ("xunit-wrong-module", identity),
            ("xunit-wrong-suite", identity),
            ("xunit-no-module", identity),
            ("xunit-empty-classname", identity),
            ("xunit-empty-method", identity),
            ("xunit-wrong-method", identity),
        ):
            with self.subTest(state=state):
                rows, _ = self.repro(head=state)
                assert_xctest_rejected(self, rows, diagnostic)

    def test_xunit_result_must_agree_with_completion_and_exit(self):
        disagreement = "the SwiftPM xUnit result disagrees with the XCTest completion"
        for side, state, diagnostic in (
            ("head", "xunit-failure", disagreement),
            ("red", "xunit-success", disagreement),
            ("head", "skipped", "expected exactly one matching XCTest start and completion"),
        ):
            with self.subTest(state=state):
                rows, _ = self.repro(**{side: state})
                assert_xctest_rejected(self, rows, diagnostic)

    def test_linux_moduleless_completion_uses_xunit_even_with_an_executed_twin(self):
        with mock.patch.object(gate.sys, "platform", "linux"):
            rows, _ = self.repro(head="moduleless-twin", red="moduleless-twin")
            self.assertEqual(verdicts(rows), REPRO_PASS, rows)

    def test_linux_custom_entry_cannot_prove_identity_even_with_xunit_and_coverage(self):
        with mock.patch.object(gate.sys, "platform", "linux"):
            rows, _ = self.repro(head="custom-entry")
            assert_xctest_rejected(self, rows, "a custom XCTest entry point cannot prove test identity")

    def test_swift_build_rejects_multiple_test_bundles(self):
        rows, _ = self.repro(head="multiple-bundles", layout="swiftbuild")
        assert_xctest_rejected(self, rows, "expected exactly one Swift Build XCTest bundle")

    def test_swift_build_rejects_bundle_not_named_by_the_plan(self):
        rows, _ = self.repro(head="wrong-product-name", layout="swiftbuild-6.3")
        assert_xctest_rejected(self, rows, "the Swift Build XCTest bundle has no unique test target")

    def test_rejects_red_compile_error(self):
        rows, _ = self.repro(red="compile")
        self.assertEqual(verdicts(rows), BEFORE_FAIL, rows)
        self.assertIn("no test body executed", rows[0][2])

    def test_rejects_alternate_body_with_same_runtime_name(self):
        for probe, diagnostic in (
            ("selector-alias", "no unique LLVM coverage mapping"),
            ("override", "no unique LLVM coverage mapping"),
            ("compiled-alias", "an Objective-C selector alias could account for the XCTest completion"),
        ):
            with self.subTest(probe=probe), repository() as (repo, _):
                base = xctest_probe(repo, probe)
                self.assertEqual(gate.check_existing_tests(base), (True, ""))
                with fake_xctest(probe=probe) as calls:
                    rows = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
                assert_xctest_rejected(self, rows, diagnostic)
                self.assertTrue(calls, "the alternate body must be reported by the wrapper")

    def test_rejects_directly_declared_objective_c_alias_before_execution(self):
        rows, calls = self.repro(source=XCTEST_SOURCE.replace(
            "func testBoundary()", "@objc(testBoundary) func generatedBoundary()"
        ))
        assert_xctest_rejected(self, rows, "XCTest repros must use a test method without a selector alias")
        self.assertEqual(calls, [])

    def test_swift_testing_repro_replaced_with_xctest_at_head(self):
        with repository() as (repo, base):
            path = repo / TEST_PATH
            path.write_text("import Testing\nstruct Legacy { @Test func testBoundary() {} }\n")
            snapshot(repo, "introduce Swift Testing repro")
            path.write_text("import XCTest\nclass Legacy: XCTestCase { func testBoundary() {} }\n")
            snapshot(repo, "replace repro with XCTest")
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
            launch.assert_not_called()
            self.assertEqual(verdicts(results), HEAD_FAIL, results)
            self.assertIn("is missing at HEAD", results[0][2])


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
                    passed, detail = gate.check_existing_tests(base)
                    self.assertFalse(passed, detail)
                    self.assertIn(f"{PACKAGE}/Custom/Expiry.swift:", detail)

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
        records = gate._swift_tests(TEST_PATH, source, (Path(PACKAGE),))
        return [record["qualified"] for record in records.values()]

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

    def test_type_headers_may_span_lines_and_contain_comments(self):
        for header in ("@Suite struct Cards: Sendable\n{", "struct Cards<T>\n    : Sendable\n    where T: Sendable\n{",
                       "struct Cards /* { */ : Sendable // {\n{", "extension Cards\n{"):
            with self.subTest(header=header):
                source = header + "\n    @Test func /* { */ expires() {}\n}\n@Test func after() {}\n"
                self.assertEqual(self.names(source), ["Cards.expires", "after"])
        self.assertEqual(self.names("final class LegacyTests: XCTestCase\n{\n    func testExpiry() {}\n}\n"),
                         ["LegacyTests.testExpiry"])
        self.assertEqual(self.names("class LegacyTests: XCTestCase {\n    class var retries: Int { 1 }\n"
                                    "    class var limit = 1\n    func testExpiry() {}\n}\n"),
                         ["LegacyTests.testExpiry"])

    def test_division_before_many_subscripts_scans_in_linear_time(self):
        self.assertEqual(self.names("let total = a /b" + "[0]" * 500 + "\n@Test func expires() {}\n"), ["expires"])

    def test_only_xctest_methods_and_their_objc_selectors_are_named(self):
        helpers = "".join(f"{kind} Helper: Sendable {{ func testHelper() {{}} }}\n"
                          for kind in ("actor", "enum", "protocol", "struct"))
        source = helpers + (
            "struct Outer {\n    class Inner: XCTestCase {\n        func testExpiry() {}\n"
            "        @objc(testSelected) func selected() {}\n"
            "        @MainActor(testBefore) func before() {}\n        @warning(testAfter) func after() {}\n    }\n}\n")
        records = gate._swift_tests(TEST_PATH, source, (Path(PACKAGE),))
        self.assertEqual([record["aliases"] for record in records.values()], [
            {f"{prefix}Outer.Inner.{name}" for prefix in ("", f"{PACKAGE}::") for name in names}
            for names in (("testExpiry",), ("selected", "testSelected"))
        ])

    def test_member_named_import_does_not_hide_the_next_suite(self):
        self.assertEqual(self.names("let kind = Kind.import\nstruct Cards { @Test func expires() {} }\n"),
                         ["Cards.expires"])

    def test_modifiers_and_identifiers(self):
        self.assertEqual(self.names(
            "@Test package func access() {}\n"
            "@MainActor @Test(.tags(.slow)) static func attributed() {}\n"
            "@Test func `repeat`() {}\n"
            "@Test func 🧪() {}\n"
            "extension KitTests.Cards { @Testing.Test func expiry🧪() {} }\n"
            "@Test nonisolated(nonsending) func sending() async {}\n"
            "@Test @Built<Array<Int>> func built() {}\n"
            "@Test.Other func unrelated() {}\n"
        ), ["access", "attributed", "repeat", "🧪", "KitTests.Cards.expiry🧪", "sending", "built"])
 
    def test_nested_test_arguments_can_contain_closures(self):
        source = "@Test(arguments: [1, 2].map { String(abs(Int($0))) }) func boundary(_ value: String) {}"
        self.assertEqual(self.names(source), ["boundary"])

    def test_unbalanced_test_arguments_do_not_declare_a_repro(self):
        self.assertEqual(self.names("@Test(arguments: [1] func boundary(_ value: Int) {}"), [])

    def test_unbalanced_attribute_arguments_stop_scanning_later_declarations(self):
        before = """@Test func before() {}
class LegacyTests: XCTestCase { func testLegacy() {} }
"""
        after = """
@Test func later() {}
class OtherTests: XCTestCase { func testOther() {} }
"""
        self.assertEqual(
            self.names(before + "@Custom(value: 1)" + after),
            ["before", "LegacyTests.testLegacy", "later", "OtherTests.testOther"],
        )
        self.assertEqual(
            self.names(before + "@Custom(value: 1" + after),
            ["before", "LegacyTests.testLegacy"],
        )


class SwiftCrashReproTest(unittest.TestCase):
    def repro(
        self, *, events=("testStarted",), code=1, parameterized=False, at_head=False,
        source="@Test func boundary() {}", name="boundary", event_line=1, column=1, truncated=False,
    ):
        timed = gate.timed

        def run(command, *args, **kwargs):
            if "--event-stream-output-path" not in command:
                return timed(command, *args, **kwargs)
            checkout = kwargs["cwd"]
            is_head = checkout == Path.cwd()
            abnormal = is_head == at_head
            stream = Path(command[command.index("--event-stream-output-path") + 1])
            selected = "AppTests.boundary()"
            other = "AppTests.other()"
            self.assertRegex(selected, command[command.index("--filter") + 1])
            location = {"_filePath": str(checkout.resolve() / TEST_PATH), "line": event_line,
                        "column": column if abnormal else 1}
            rows = [{"kind": "test", "payload": {
                "kind": "function", "id": selected, "isParameterized": parameterized,
                "sourceLocation": location,
            }}, {"kind": "test", "payload": {
                "kind": "function", "id": other, "isParameterized": False,
                "sourceLocation": {**location, "line": event_line + 1},
            }}]
            completed = ("testStarted",)
            if parameterized:
                completed += ("testCaseStarted", "testCaseEnded")
            completed += ("testEnded",)
            for event in events if abnormal else completed:
                kind, _, target = event.partition(":")
                payload = {"kind": kind, "testID": other if target else selected}
                if kind == "issueRecorded":
                    payload["issue"] = {"isFailure": True}
                rows.append({"kind": "event", "payload": payload})
            stream.write_text("".join(json.dumps(row) + "\n" for row in rows)
                              + ('{"kind":' if truncated and abnormal else ""))
            return subprocess.CompletedProcess(command, code if abnormal else 0, "", "")

        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(source)
            snapshot(repo, "introduce reproduction test")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            with mock.patch.object(gate, "timed", side_effect=run):
                return gate.check_bug_reproduction(base, name, None)

    def test_entered_test_can_crash_red(self):
        for parameterized, events, source in (
            (False, ("testStarted", "testStarted:other", "testEnded:other"),
             "@Test func boundary() {}"),
            (True, ("testStarted", "testCaseStarted"),
             "@Test(arguments: [1]) func boundary(_ value: Int) {}"),
        ):
            with self.subTest(parameterized=parameterized):
                rows = self.repro(events=events, parameterized=parameterized, source=source)
                self.assertEqual(verdicts(rows), REPRO_PASS, rows)

    def test_incomplete_execution_is_not_always_a_crash(self):
        for label, options in (
            ("exit zero", {"code": 0}),
            ("timeout", {"code": 124}),
            ("skipped", {"events": ("testStarted", "testSkipped")}),
            ("cancelled", {"events": ("testStarted", "testCancelled")}),
            ("ended", {"events": ("testStarted", "testEnded")}),
            ("zero cases", {"parameterized": True,
                            "source": "@Test(arguments: [Int]()) func boundary(_ value: Int) {}"}),
            ("second test in flight", {"events": ("testStarted", "testStarted:other")}),
            ("truncated stream", {"truncated": True}),
        ):
            with self.subTest(label=label):
                rows = self.repro(**options)
                self.assertEqual(verdicts(rows), BEFORE_FAIL, rows)

    def test_unknown_event_for_another_test_does_not_obscure_the_crash(self):
        rows = self.repro(events=("testStarted", "valueAttached:other"))
        self.assertEqual(verdicts(rows), REPRO_PASS, rows)

    def test_skipped_test_without_a_start_does_not_obscure_the_crash(self):
        rows = self.repro(events=("testSkipped:other", "testStarted"))
        self.assertEqual(verdicts(rows), REPRO_PASS, rows)

    def test_parameterized_repro_can_crash_after_entering_a_case_with_nested_arguments(self):
        rows = self.repro(
            events=("testStarted", "testCaseStarted"), parameterized=True,
            source="@Test(arguments: ({ [1, 2] })()) func boundary(_ value: Int) {}",
        )
        self.assertEqual(verdicts(rows), REPRO_PASS, rows)

    def test_issue_before_first_parameterized_case_is_not_a_test_body_crash(self):
        rows = self.repro(
            events=("testStarted", "issueRecorded"), parameterized=True,
            source="@Test(arguments: Array((1...2))) func boundary(_ value: Int) {}",
        )
        self.assertEqual(verdicts(rows), BEFORE_FAIL, rows)

    def test_crash_must_be_at_the_head_declarations_location(self):
        rows = self.repro(column=2)
        self.assertEqual(verdicts(rows), BEFORE_FAIL, rows)
        self.assertIn("different declaration", rows[0][2])

    def test_crash_at_head_still_fails(self):
        rows = self.repro(at_head=True)
        self.assertEqual(verdicts(rows), HEAD_FAIL, rows)
        self.assertIn("still fails at HEAD", rows[0][2])

    def test_top_level_function_does_not_prove_same_named_suite_ran(self):
        source = (
            "import Testing\n#if NEVER_DEFINED\nstruct AppTests {\n"
            "    @Test func boundary() {}\n}\n#endif\n@Test func boundary() {}\n"
        )
        rows = self.repro(source=source, name="AppTests.boundary", event_line=7,
                          events=("testStarted", "issueRecorded", "testEnded"))
        self.assertEqual(verdicts(rows), HEAD_FAIL, rows)


class SwiftOutcomeTest(unittest.TestCase):
    def outcome(self, *events, kind="function", second_match=False, exit_code=1,
                expected_declaration=(3, 5)):
        record = {"path": "T.swift", "qualified": "expiry", "lines": {3}}
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve()
            path = checkout / "events.jsonl"
            rows = [{"kind": "test", "payload": {
                "kind": kind, "id": "M.expiry()", "isParameterized": False,
                "sourceLocation": {"_filePath": str(checkout / "T.swift"), "line": 3, "column": 5},
            }}]
            rows += [{"kind": "event", "payload": {"testID": "M.expiry()", **event}} for event in events]
            if second_match:
                rows.append({"kind": "test", "payload": {**rows[0]["payload"], "id": "M.expiry(other:)"}})
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            outcome, declaration = gate._swift_testing_outcome(path, record, checkout, exit_code)
            self.assertEqual(declaration, expected_declaration)
            return outcome

    def test_evidence_must_name_a_unique_function_in_the_file(self):
        passed = {"kind": "testStarted"}, {"kind": "testEnded"}
        self.assertEqual(self.outcome(*passed), "passed")
        self.assertIsNone(self.outcome(*passed, kind="suite", expected_declaration=None))
        self.assertEqual(self.outcome(*passed, second_match=True, expected_declaration=None),
                         "ambiguous")
        failed = {"kind": "testStarted"}, {"kind": "issueRecorded", "issue": {"isKnown": False}}
        self.assertEqual(self.outcome(*failed, second_match=True, expected_declaration=None),
                         "ambiguous")

    def test_unfinished_selected_test_crash_depends_on_exit_code(self):
        for exit_code, expected in ((1, "crashed"), (134, "crashed"), (0, None), (124, None)):
            with self.subTest(exit_code=exit_code):
                self.assertEqual(self.outcome({"kind": "testStarted"}, exit_code=exit_code),
                                 expected)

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
                                       {"kind": "testEnded"}, expected_declaration=None))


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
                runs = [(subprocess.CompletedProcess([], 0, "", ""), "passed", (1, 1)),
                        (subprocess.CompletedProcess([], code, "", ""), outcome, (1, 1))]
                with mock.patch.object(gate, "_run_swift_repro", side_effect=runs):
                    results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results)[0], ("bug-repro-before", status), results)

    def test_missing_declaration_message_is_valid_toml_for_any_package_name(self):
        package = 'packages/\U0001f48a"Kit'
        record = {"package_roots": (Path(package),), "qualified": "Cards.expiry"}
        with repository():
            *_, message = gate._select_swift_repro("Cards.expiry", record, None)
        self.assertEqual(tomllib.loads(message.split("`")[3]), {"swift_package": package})

    def test_swift_never_falls_back_to_the_rust_command(self):
        with repository():
            self.assertEqual(gate._repro_command("cards::expiry", {"language": "rust"}),
                             (["cargo", "test", "cards::expiry"], False))
            with self.assertRaises(ValueError):
                gate._repro_command(REPRO, {"language": "swift"})


class SwiftFileProtectionTest(unittest.TestCase):
    def test_truncated_git_diff_fails_add_only_gate_even_without_a_test_change(self):
        timed = gate.timed

        def truncate_diff(command, *args, **kwargs):
            result = timed(command, *args, **kwargs)
            if command[:2] == ["git", "diff"] and "--name-only" in command:
                result.stdout = result.stdout.rstrip(b"\0")
            return result

        with repository() as (repo, base):
            (repo / PACKAGE / "value.txt").write_text("green")
            snapshot(repo, "change production fixture")
            with mock.patch.object(gate, "timed", side_effect=truncate_diff):
                self.assertEqual(gate.check_existing_tests(base),
                                 (False, "git diff returned a truncated path listing"))

    def test_first_manifest_cannot_hide_deletion_of_existing_tests(self):
        for has_other_package in (False, True):
            with self.subTest(has_other_package=has_other_package), repository() as (repo, _):
                if not has_other_package:
                    (repo / PACKAGE / "Package.swift").unlink()
                path = "Legacy/Tests/Legacy.swift"
                (repo / path).parent.mkdir(parents=True)
                (repo / path).write_text("import XCTest\nclass Legacy: XCTestCase {}\n")
                snapshot(repo, "existing tests outside any package")
                base = git(repo, "rev-parse", "HEAD")
                (repo / path).unlink()
                manifest = "Legacy/Package.swift"
                (repo / manifest).write_text("// swift-tools-version: 6.0\n")
                snapshot(repo, "add manifest and delete tests")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed, detail)
                self.assertIn(f"{path}:", detail)
                self.assertIn(f"{manifest}:", detail)

    def test_lowercase_tests_directory_freezes_unmarked_helpers(self):
        with repository() as (repo, _):
            path = f"{PACKAGE}/Custom/tests/Helper.swift"
            (repo / path).parent.mkdir(parents=True)
            (repo / path).write_text("let fixture = 1\n")
            snapshot(repo, "existing lowercase tests directory")
            base = git(repo, "rev-parse", "HEAD")
            (repo / path).write_text("let fixture = 2\n")
            snapshot(repo, "edit a test helper")
            self.assert_frozen(base, path)

    def assert_frozen(self, base, path):
        passed, detail = gate.check_existing_tests(base)
        self.assertFalse(passed, detail)
        self.assertIn(path + ':', detail)
        self.assertIn("immutable on bug tickets", detail)
        self.assertEqual(gate.check_existing_tests(base, frozenset({path})), (True, ""))

    def test_edits_to_existing_test_files_are_rejected_regardless_of_syntax(self):
        method = "public func testExpiry() { XCTAssertTrue(expired()) }"
        legacy = f"import XCTest\nclass Cases: XCTestCase {{ {method} }}\n"
        test = "@Test func expiry() { #expect(expired()) }\n"
        cases = {
            "weakened body": (test, test.replace("expired()", "true")),
            "class before modifier": (legacy, legacy.replace(method, "class " + method)),
            "open ended range": (legacy.replace(method, "let range = 0...\n" + method),
                                 legacy.replace(method, "let range = 0...")),
            "objc selector": (legacy.replace("testExpiry()", "selected()").replace("public func", "@objc(testExpiry) func"),
                             legacy.replace("testExpiry()", "selected()")),
            "emoji and backticks": ("@Test func 🧪() {}\n@Test func `repeat`() {}\n", ""),
            "raw quotes": ('let quote = #"""#\n' + test, 'let quote = #"""#\n'),
            "unmarked support": ("func fixture() -> Int { 1 }\n", "func fixture() -> Int { 0 }\n"),
        }
        for label, inactive in {
            "curly quotes": "let quote = “future”\n",
            "bare regex": "let pattern = /[{]/\n",
            "nested directive": "#if DEBUG\nlet value = 0\n#endif\n",
            "block comment": "/* { /* nested */ } */\n",
        }.items():
            cases[label] = (test, f"#if compiler(>=99)\n{inactive}{test}#endif\n")
        for label, (before, after) in cases.items():
            with self.subTest(label=label), repository() as (repo, _):
                path = repo / TEST_PATH
                path.write_text(before)
                snapshot(repo, "existing test file")
                base = git(repo, "rev-parse", "HEAD")
                path.write_text(after)
                snapshot(repo, "edit existing test file")
                self.assert_frozen(base, TEST_PATH)

    def test_existing_files_are_frozen_based_on_base_paths_and_markers(self):
        cases = {
            TEST_PATH: "let fixture = 1\n",
            f"{PACKAGE}/Sources/Support/Import.swift": "@testable import func XCTest.XCTFail\n",
            f"{PACKAGE}/Sources/Support/Testing.swift": "import Testing\n",
            f"{PACKAGE}/Support/Base.swift": "class ProjectCase: XCTestCase {}\n",
            f"{PACKAGE}/Custom/Expiry.swift": "@Testing.Test func expiry() {}\n",
            f"{PACKAGE}/Custom/Suite.swift": "@Suite struct Cards {}\n",
            f"{PACKAGE}/Custom/Legacy.swift": "class Cards: ProjectCase { func `testExpiry`() {} }\n",
        }
        for name, before in cases.items():
            for operation in ("edit", "delete", "rename"):
                with self.subTest(name=name, operation=operation), repository() as (repo, _):
                    path = repo / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(before)
                    snapshot(repo, "existing Swift source")
                    base = git(repo, "rev-parse", "HEAD")
                    if operation == "edit":
                        path.write_text("let replacement = 0\n")
                    elif operation == "delete":
                        path.unlink()
                    else:
                        path.rename(path.with_name("Moved.swift"))
                    snapshot(repo, operation)
                    self.assert_frozen(base, name)

    def test_comments_and_backticks_cannot_hide_a_test_marker(self):
        custom, support = f"{PACKAGE}/Custom/Legacy.swift", f"{PACKAGE}/Sources/Support/Legacy.swift"
        for name, before in (
            (custom, "extension LegacyTests { func /* boundary */ testExpiry() {} }\n"),
            (custom, "extension LegacyTests { func // boundary\n    /* a /* b */ c */ `testExpiry`() {} }\n"),
            (support, "import /* framework */ XCTest\n"),
            (support, "import `Testing`\n"),
            (support, "@testable import /* one */ func /* two */ XCTest.XCTFail\n"),
            (support, "@`Test` func expiry() {}\n"),
            (support, "@Testing /* module */ . /* macro */ Suite struct Cards {}\n"),
        ):
            with self.subTest(before=before), repository() as (repo, _):
                path = repo / name
                path.parent.mkdir(parents=True)
                path.write_text(before)
                snapshot(repo, "existing Swift tests")
                base = git(repo, "rev-parse", "HEAD")
                path.unlink()
                snapshot(repo, "delete the tests")
                self.assert_frozen(base, name)

    def test_manifests_at_or_above_test_files_are_frozen(self):
        for directory in (".", PACKAGE, f"{PACKAGE}/Tests", str(Path(TEST_PATH).parent)):
            filenames = ["Package.swift", "Package@swift-6.0.swift", "package@swift-6.0.swift"]
            if directory == f"{PACKAGE}/Tests":
                filenames.append("package.swift")
            for filename in filenames:
                for operation in ("add", "edit", "delete"):
                    name = str(Path(directory) / filename)
                    if operation == "add" and name == f"{PACKAGE}/Package.swift":
                        continue
                    with self.subTest(name=name, operation=operation), repository() as (repo, _):
                        manifest = repo / name
                        (repo / TEST_PATH).write_text("let fixture = 1\n")
                        if operation != "add":
                            manifest.write_text("// swift-tools-version: 6.0\n")
                        snapshot(repo, "existing test support")
                        base = git(repo, "rev-parse", "HEAD")
                        if operation == "delete":
                            manifest.unlink()
                        else:
                            manifest.write_text("// swift-tools-version: 6.1\n")
                        snapshot(repo, operation)
                        self.assert_frozen(base, name)

    def test_manifest_parent_matches_case_and_unicode_variants(self):
        for package, variant in ((PACKAGE, "packages/kit"), ("packages/Café", "packages/Cafe\u0301")):
            with self.subTest(package=package), repository() as (repo, _):
                git(repo, "config", "core.precomposeUnicode", "false")
                blob = git(repo, "rev-parse", f"HEAD:{PACKAGE}/Package.swift")
                for path in (f"{package}/Package.swift", f"{package}/Tests/KitTests/CardTests.swift"):
                    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
                git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "record base test paths")
                base = git(repo, "rev-parse", "HEAD")
                name = f"{variant}/Package@swift-6.2.swift"
                git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
                git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "add variant manifest path")
                self.assert_frozen(base, name)

                other = f"{package}/Package@swift-6.1.swift"
                git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{other}")
                git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "add second manifest")
                passed, detail = gate.check_existing_tests(base)
                self.assertFalse(passed)
                self.assertIn(name + ":", detail)
                self.assertIn(other + ":", detail)
                self.assertEqual(gate.check_existing_tests(base, frozenset({name, other})), (True, ""))

    def test_test_parent_matches_case_variant_package_root(self):
        with repository() as (repo, _):
            blob = git(repo, "rev-parse", f"HEAD:{PACKAGE}/Package.swift")
            path = "packages/kit/Tests/KitTests/CardTests.swift"
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
            git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "record base test path")
            base = git(repo, "rev-parse", "HEAD")
            git(repo, "update-index", "--force-remove", "--", path)
            git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "delete existing test path")
            self.assert_frozen(base, path)

    def test_new_files_and_edits_without_tests_still_pass(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            production = repo / PACKAGE / "Sources/Kit/View.swift"
            production.parent.mkdir(parents=True)
            source = ("import SwiftUI\nprotocol Connection { func testConnection() }\n"
                      "typealias ID = Int\nstruct Card: View, Sendable { var body: some View { Text(\"old\") } }\n")
            production.write_text(source)
            snapshot(repo, "existing tests and production source")
            base = git(repo, "rev-parse", "HEAD")
            (repo / TEST_PATH).with_name("New.swift").write_text("@Test func newTest() {}\n")
            production.write_text(source.replace("old", "new"))
            snapshot(repo, "add a test file and edit production")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_failed_git_reads_are_not_a_pass(self):
        with repository() as (repo, _):
            production = repo / PACKAGE / "Sources/View.swift"
            production.parent.mkdir()
            production.write_text("let view = 1\n")
            snapshot(repo, "existing production source")
            base = git(repo, "rev-parse", "HEAD")
            production.write_text("let view = 2\n")
            snapshot(repo, "edit production source")
            self.assertEqual(gate._check_swift_existing_tests(base, frozenset()), (True, ""))
            for command in ("ls-tree", "diff", "cat-file"):
                with self.subTest(command=command), failing_git(command):
                    self.assertEqual(gate._check_swift_existing_tests(base, frozenset()), (False, "partial failure"))

    def test_unprotected_changes_do_not_end_the_scan(self):
        with repository() as (repo, _):
            loose = repo / "Loose.swift"
            loose.write_text("let outsideAnyPackage = 1\n")
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "a loose source and existing tests")
            base = git(repo, "rev-parse", "HEAD")
            loose.write_text("let outsideAnyPackage = 2\n")
            (repo / TEST_PATH).write_text("")
            snapshot(repo, "edit both")
            self.assert_frozen(base, TEST_PATH)

    def test_exempting_an_unchanged_test_file_does_not_report_it(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "existing tests")
            self.assertEqual(gate.check_existing_tests("HEAD", frozenset({TEST_PATH})), (True, ""))

    def test_a_failed_test_listing_at_either_revision_is_not_a_pass(self):
        with repository() as (_, base):
            for errors in (("cannot list", ""), ("", "cannot list")):
                with self.subTest(errors=errors), \
                        mock.patch.object(gate, "_tests_at", side_effect=[({}, error) for error in errors]):
                    self.assertEqual(gate.check_existing_tests(base), (False, "cannot list"))

    def test_sources_directory_is_relative_to_the_nearest_package(self):
        with repository() as (repo, _):
            path = "Sources/Kit/Custom/Legacy.swift"
            (repo / path).parent.mkdir(parents=True)
            (repo / path).write_text("extension LegacyTests { func testExpiry() {} }\n")
            for root in (".", "Sources/Kit"):
                (repo / root / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            snapshot(repo, "a package below another package's Sources")
            base = git(repo, "rev-parse", "HEAD")
            (repo / path).unlink()
            snapshot(repo, "delete the test")
            self.assert_frozen(base, path)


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
                    return subprocess.CompletedProcess([], code, "failure", ""), outcome, None

                with mock.patch.object(gate, "_run_swift_repro", side_effect=run_with_red_failure):
                    result = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(result), BEFORE_FAIL, result)

    def test_repro_file_cannot_change_after_test_commit(self):
        with repository() as (repo, base):
            (repo / TEST_PATH).write_text(SOURCE)
            snapshot(repo, "introduce repro")
            (repo / TEST_PATH).write_text(SOURCE + "// unrelated edit\n")
            (repo / PACKAGE / "value.txt").write_text("green")
            snapshot(repo, "fix and edit the repro file")
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, REPRO, None)
            launch.assert_not_called()
            self.assertEqual(verdicts(results), HEAD_FAIL, results)
            self.assertIn("put later tests in a separate file", results[0][2])

    def test_repro_in_a_base_file_is_rejected_even_when_exempt_from_protection(self):
        with repository() as (repo, _):
            (repo / TEST_PATH).write_text("// existing file\n")
            snapshot(repo, "existing support file")
            base = git(repo, "rev-parse", "HEAD")
            introduce_repro(repo)
            self.assertEqual(gate.check_existing_tests(base, frozenset({TEST_PATH})), (True, ""))
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, REPRO, None)
            launch.assert_not_called()
            self.assertIn("new Swift file", results[0][2])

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

    def test_indirect_and_extension_xctests_are_discovered(self):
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
                    self.assertIn(TEST_PATH, detail)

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

    def test_failed_git_reads_are_not_a_reproduction(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            record = next(record for record in gate._tests_at("HEAD")[0].values() if record["qualified"] == REPRO)
            for command in (("merge-base",), ("--literal-pathspecs", "ls-tree"), ("rev-parse",)):
                with self.subTest(command=command), failing_git(*command), \
                        mock.patch.object(gate, "_run_swift_repro") as launch:
                    results = gate._check_swift_reproduction(base, REPRO, record, "HEAD~1", record, None)
                    launch.assert_not_called()
                    self.assertEqual(results, [("bug-repro-head", "FAIL", "partial failure")])
            with failing_git("--literal-pathspecs", "ls-tree"):
                self.assertEqual(gate._names_swift_package(f"{PACKAGE}::{REPRO}", base),
                                 (False, f"cannot list {base}: partial failure"))

    def test_a_failed_package_listing_fails_the_gate(self):
        with repository() as (repo, base):
            introduce_repro(repo)
            with mock.patch.object(gate, "_names_swift_package", return_value=(False, "cannot list HEAD")):
                self.assertEqual(gate.check_bug_reproduction(base, REPRO, None),
                                 [("bug-repro", "FAIL", "cannot list HEAD")])

    def test_two_added_swift_testing_functions_matching_the_handoff_prevent_launch(self):
        with repository() as (repo, base):
            for name in ("First.swift", "Second.swift"):
                (repo / TEST_PATH).with_name(name).write_text("@Test func boundary() {}\n")
            snapshot(repo, "introduce two matching tests")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            with mock.patch.object(gate, "_run_swift_repro") as launch:
                results = gate.check_bug_reproduction(base, "boundary", None)
            launch.assert_not_called()
            self.assertEqual(verdicts(results), [("bug-repro", "FAIL")], results)
            self.assertIn("multiple Swift reproduction candidates", results[0][2])

    def test_selector_accepts_a_module_dot_only_before_the_first_type(self):
        selector = gate._swift_selector({"qualified": "KitTests.Outer.Inner.boundary"})
        for test in ("KitTests.Outer/Inner/boundary()", "KitTests/Outer/Inner/boundary()"):
            self.assertRegex(test, selector)
        self.assertNotRegex("KitTests.Outer.Inner/boundary()", selector)

    def test_red_and_head_must_run_the_same_declaration(self):
        for after, expected, message in (
            ("other-line", HEAD_FAIL, "did not pass in execution"),
            ("other-column", BEFORE_FAIL, "different declaration"),
        ):
            with self.subTest(after=after), repository() as (repo, base):
                introduce_repro(repo, after=after)
                results = gate.check_bug_reproduction(base, REPRO, None)
                self.assertEqual(verdicts(results), expected, results)
                self.assertIn(message, results[0][2])
        process = subprocess.CompletedProcess([], 0, "", "")
        failure = subprocess.CompletedProcess([], 1, "", "")
        for red, expected in (((3, 6), REPRO_PASS), ((2, 6), BEFORE_FAIL), ((4, 6), BEFORE_FAIL),
                              ((3, 5), BEFORE_FAIL), ((3, 7), BEFORE_FAIL)):
            with self.subTest(red=red), repository() as (repo, base):
                introduce_repro(repo)
                runs = [(process, "passed", (3, 6)), (failure, "failed", red)]
                with mock.patch.object(gate, "_run_swift_repro", side_effect=runs):
                    self.assertEqual(verdicts(gate.check_bug_reproduction(base, REPRO, None)), expected)

    def test_root_manifest_excludes_a_rust_repro_but_a_manifest_named_directory_does_not(self):
        with repository() as (repo, base):
            (repo / "Package@swift-6.0.swift").write_text("// swift-tools-version: 6.0\n")
            punctuated = repo / "!Kit"
            punctuated.mkdir()
            (punctuated / "Package.swift").write_text("// swift-tools-version: 6.0\n")
            fake = repo / "Fake" / "Package.swift"
            fake.mkdir(parents=True)
            (fake / "README").write_text("not a manifest")
            (repo / "card.rs").write_text("#[test]\nfn boundary() {}\n")
            snapshot(repo, "add Rust test and package candidates")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            for test_id, expected in (
                (".::boundary", [("bug-repro", "FAIL",
                                  "no bug-ticket commit adds declared reproduction test `.::boundary`")]),
                ("!Kit::boundary", [("bug-repro", "FAIL",
                                     "no bug-ticket commit adds declared reproduction test `!Kit::boundary`")]),
                ("Fake::boundary", [("bug-repro-before", "FAIL", "Rust runner unavailable")]),
            ):
                with self.subTest(test_id=test_id), mock.patch.object(
                    gate, "_run_at", return_value=(
                        subprocess.CompletedProcess([], 127, "", "Rust runner unavailable"), False)
                ):
                    self.assertEqual(gate.check_bug_reproduction(base, test_id, None), expected)

    def test_noncanonical_package_prefixes_do_not_require_a_git_lookup(self):
        with repository() as (repo, base):
            (repo / "card.rs").write_text("#[test]\nfn boundary() {}\n")
            snapshot(repo, "add Rust repro")
            (repo / "fix.txt").write_text("fix")
            snapshot(repo, "fix")
            with failing_git("--literal-pathspecs", "ls-tree"), mock.patch.object(
                gate, "_run_at", return_value=(
                    subprocess.CompletedProcess([], 127, "", "Rust runner unavailable"), False)
            ):
                for test_id in (
                    "boundary", "::boundary", f"{PACKAGE}\0::boundary",
                    f"{repo / PACKAGE}::boundary", f"{PACKAGE}/../Kit::boundary",
                    f"./{PACKAGE}::boundary", f"{PACKAGE}/::boundary",
                ):
                    with self.subTest(test_id=test_id):
                        self.assertEqual(gate.check_bug_reproduction(base, test_id, None),
                                         [("bug-repro-before", "FAIL", "Rust runner unavailable")])
                self.assertEqual(gate.check_bug_reproduction(base, f"{PACKAGE}::boundary", None),
                                 [("bug-repro", "FAIL", f"cannot list {base}: partial failure")])

    def test_a_removed_package_prefix_still_excludes_rust_tests(self):
        with repository() as (repo, base):
            (repo / "card.rs").write_text("#[test]\nfn boundary() {}\n")
            snapshot(repo, "add a Rust test")
            (repo / PACKAGE / "Package.swift").unlink()
            snapshot(repo, "remove the Swift package")
            with mock.patch.object(gate, "_run_at") as cargo:
                results = gate.check_bug_reproduction(base, f"{PACKAGE}::boundary", None)
            cargo.assert_not_called()
            self.assertEqual(verdicts(results), [("bug-repro", "FAIL")], results)

    def test_package_qualified_swift_id_never_selects_a_rust_test(self):
        swift, rust = "@Test func boundary() {}\n", "#[test]\nfn boundary() {}\n"
        qualified = f"{PACKAGE}::boundary"
        # Each commit adds the listed languages; "base" ones exist before the branch.
        for test_id, commits, expected in (
            (qualified, ("", "rust swift"), "swift"),
            (qualified, ("", "rust", "swift"), "swift"),
            (qualified, ("", "swift", "rust"), "swift"),
            (qualified, ("swift", "rust"), "no bug-ticket commit adds"),
            (qualified, ("", "rust"), "no bug-ticket commit adds"),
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

    def test_literals_do_not_hide_later_tests(self):
        for literal in ('/[{]/', '#/[{]/#', r'"\(x["{"])"'):
            with self.subTest(literal=literal):
                source = (
                    f"@Test func literal() {{ let example = {literal} }}\n"
                    "@Test func expires() { #expect(expired()) }\n"
                )
                records = gate._swift_tests(TEST_PATH, source, (Path(PACKAGE),))
                self.assertEqual(
                    [r["qualified"] for r in records.values()], ["literal", "expires"],
                )

    def test_nested_extension_handoff_resolves(self):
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
                      "other-checkout", "other-file"):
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
            assert_xctest_rejected(self, results, "multiple Swift reproduction candidates match")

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
