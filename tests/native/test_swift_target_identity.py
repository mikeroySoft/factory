"""Native SwiftPM acceptance tests; run explicitly on a SwiftPM host."""
from __future__ import annotations

import json
import os
import shlex
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path

from factory import config, gate
from tests.test_swift_bug_gate import (
    REPRO_PASS,
    XCTEST_SOURCE,
    assert_xctest_rejected,
    git,
    snapshot,
    verdicts,
    xctest_probe,
)
from tests.test_swift_bug_gate import repository as fixture_repository


def write(repo: Path, path: str, source: str) -> None:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source)


@contextmanager
def repository():
    with fixture_repository() as fixture:
        repo, _ = fixture
        write(repo, ".git/info/exclude", ".build/\n.swiftpm/\n")
        yield fixture


def manifest(repo: Path, targets: str, path: str = "Package.swift") -> None:
    write(repo, path, "// swift-tools-version: 6.0\nimport PackageDescription\n"
          f'let package = Package(name: "Fixture", targets: [{targets}])\n')


def configure(
    repo: Path,
    checks: str = '[[gate.check]]\nname = "swift"\nrun = ["swift", "test"]\nswift_package = "."\n',
) -> None:
    write(repo, ".factory.toml", checks)
    gate.configure(config.load(repo))


def select_by_environment(repo: Path, variable: str, filename: str) -> None:
    write(repo, "Package.swift", f"""// swift-tools-version: 6.0
import PackageDescription
import Foundation
let included = ProcessInfo.processInfo.environment["{variable}"] == "1"
let package = Package(name: "Fixture", targets: [
    .testTarget(name: "NativeTests", exclude: included ? [] : ["{filename}"])
])
""")
    write(repo, "Tests/NativeTests/Other.swift", "import Testing\n@Test func otherCase() {}\n")


XCTEST_BUILD_SYSTEMS = ("swiftbuild", "native") if sys.platform == "darwin" else ("native",)


class NativeXCTestReproTest(unittest.TestCase):
    def test_ordinary_repro(self):
        for system in XCTEST_BUILD_SYSTEMS:
            for broken in ("public let fixtureValue = false\n", "// missing fixtureValue\n"):
                with self.subTest(system=system, broken=broken), repository() as (repo, _):
                    manifest(repo, '.target(name: "Values"), .testTarget(name: "AppTests", dependencies: ["Values"])')
                    configure(repo, '[[gate.check]]\nname = "swift"\nswift_package = "."\n'
                              f'run = ["swift", "test", "--build-system", "{system}"]\n')
                    flag = "Sources/Values/Flag.swift"
                    write(repo, flag, broken)
                    snapshot(repo, "base")
                    base = git(repo, "rev-parse", "HEAD")
                    write(repo, "Tests/AppTests/Repro.swift", "import Values\n" + XCTEST_SOURCE)
                    snapshot(repo, "add repro")
                    write(repo, flag, "public let fixtureValue = true\n")
                    snapshot(repo, "fix")
                    self.assertEqual(gate.check_existing_tests(base), (True, ""))
                    rows = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
                    if broken.startswith("//"):
                        self.assertEqual(verdicts(rows), [("bug-repro-before", "FAIL")], rows)
                        self.assertIn("no test body executed", rows[0][2])
                    else:
                        self.assertEqual(verdicts(rows), REPRO_PASS, rows)
                        for _, _, detail in rows:
                            self.assertIn("XCTest runtime evidence: AppTests.Legacy.testBoundary", detail)

    def assert_alternate_body_rejected(self, system, probe, diagnostic):
        with repository() as (repo, _):
            base = xctest_probe(repo, probe, system, linux_alias_standin=sys.platform == "linux")
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            # A passing alternate body must actually emit the matching runtime name.
            command = [*gate.cfg.checks[0].run, "--disable-swift-testing", "--filter", "Legacy/testBoundary"]
            verbose = os.environ.get("FACTORY_XCTEST_VERBOSE")
            if verbose:
                command.append("--verbose")
                print(shlex.join(command), flush=True)
                if probe != "override":
                    print((repo / "wrapper.sh").read_text() + (repo / "template.txt").read_text(), flush=True)
            result = gate.timed(command)
            if verbose:
                print(result.stdout + result.stderr, flush=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertRegex(result.stdout, r"Test Case '.*Legacy[ .]testBoundary\]?' passed")
            rows = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
            assert_xctest_rejected(self, rows, diagnostic)
            if verbose:
                print(f"{probe}: {diagnostic}", flush=True)

    def test_generated_selector_alias(self):
        for system in XCTEST_BUILD_SYSTEMS:
            with self.subTest(system=system):
                self.assert_alternate_body_rejected(system, "selector-alias", "no unique LLVM coverage mapping")
                if sys.platform == "darwin":
                    self.assert_alternate_body_rejected(
                        system, "compiled-alias", "an Objective-C selector alias could account for the XCTest completion"
                    )
                    if os.environ.get("FACTORY_XCTEST_VERBOSE"):
                        print(f"Verified @objc(testBoundary) compiled-out and compiled repros with --build-system {system}",
                              flush=True)

    def test_compiled_out_override(self):
        for system in XCTEST_BUILD_SYSTEMS:
            with self.subTest(system=system):
                self.assert_alternate_body_rejected(system, "override", "no unique LLVM coverage mapping")


@unittest.skipUnless(sys.platform == "linux", "corelibs XCTest emits module-less completions")
class LinuxXCTestReproTest(unittest.TestCase):
    def test_same_named_moduleless_completion(self):
        call = 'Declared.Legacy(name: "repro") { _ in }.testBoundary(); XCTAssertTrue(otherFixed)'
        twin = f"final class Legacy: XCTestCase {{ func testBoundary() {{ {call} }} }}\n"
        for scenario, source in (
            ("support", twin),
            ("indirect", twin),
            ("intended", "final class Legacy: XCTestCase { func testBoundary() { XCTFail() } }\n"),
            ("inherited", (
                f"class Base: XCTestCase {{ func testBoundary() {{ {call} }} }}\n"
                "final class Legacy: Base {}\n"
                # SwiftPM only enumerates subclasses with at least one directly discovered test.
                "extension Legacy { func testUnselected() {} }\n"
            )),
            ("extension", (
                "final class Legacy: XCTestCase, @unchecked Sendable {}\n"
                f"extension Legacy {{ func testBoundary() async throws {{ {call} }} }}\n"
            )),
            ("silgen", (
                "final class Legacy: XCTestCase {\n"
                f'    @_silgen_name("other_boundary") func testBoundary() {{ {call} }}\n}}\n'
            )),
            ("spoofed-name", (
                "final class Pretender: XCTestCase {\n"
                '    override var name: String { "Legacy.testBoundary" }\n'
                f"    func testBoundary() {{ {call} }}\n}}\n"
            )),
            ("overload", (
                "extension Legacy {\n"
                '    func testBoundary() async { print("async overload executed"); callDeclaredBody() }\n'
                "}\n"
            )),
        ):
            with self.subTest(scenario=scenario), repository() as (repo, _):
                is_support = scenario == "support"
                directory = "Sources" if is_support else "Tests"
                kind = "target" if is_support else "testTarget"
                manifest(repo, f'.{kind}(name: "Declared"), '
                         '.testTarget(name: "OtherTests", dependencies: ["Declared"])')
                write(repo, "Tests/OtherTests/Flag.swift", "let otherFixed = false\n")
                if scenario == "overload":
                    # SwiftPM 6.2.3 deduplicates by method name; the later source supplies the async entry.
                    generated = "Declared/ZZOverload.swift"
                    selection = []
                else:
                    generated = "OtherTests/Generated.swift"
                    exclude = "OtherTests" if scenario == "intended" else "Declared"
                    selection = ["--skip", rf"^{exclude}\."]
                    if scenario == "spoofed-name":
                        selection += ["--filter", r"^OtherTests\.Pretender/testBoundary$"]
                write(repo, "wrapper.sh",
                      f'cp template.txt Tests/{generated}\n'
                      f'exec swift test --build-system native {shlex.join(selection)} "$@"\n')
                configure(repo, '[[gate.check]]\nname = "opaque"\nswift_package = "."\n'
                          'run = ["/bin/sh", "wrapper.sh"]\n')
                imports = "import XCTest\n" if scenario == "overload" else "import XCTest\nimport Declared\n"
                write(repo, "template.txt", imports + source)
                flag = f"{directory}/Declared/Flag.swift"
                write(repo, flag, "let fixed = false\n")
                snapshot(repo, "base with two modules and a generation template")
                base = git(repo, "rev-parse", "HEAD")
                assertion = 'print("declared body executed")'
                if scenario in {"intended", "overload"}:
                    assertion += "; XCTAssertTrue(fixed)"
                access = "open"
                helper = ""
                if scenario == "overload":
                    # Hide the sync overload from the synthesized discovery module, not from LLVM.
                    access = "@_spi(DeclaredBody) public"
                    helper = "    func callDeclaredBody() { testBoundary() }\n"
                write(repo, f"{directory}/Declared/Repro.swift", "import XCTest\n"
                      "open class Legacy: XCTestCase, @unchecked Sendable {\n"
                      f"    {access} func testBoundary() {{ {assertion} }}\n{helper}}}\n")
                snapshot(repo, "add declared XCTest body")
                write(repo, flag, "let fixed = true\n")
                write(repo, "Tests/OtherTests/Flag.swift", "let otherFixed = true\n")
                snapshot(repo, "fix the selected test")
                rows = gate.check_bug_reproduction(base, ".::Legacy.testBoundary", None)
                if scenario == "intended":
                    self.assertEqual(verdicts(rows), REPRO_PASS, rows)
                    for _, _, detail in rows:
                        self.assertIn("XCTest runtime evidence: Declared.Legacy.testBoundary", detail)
                else:
                    diagnostic = ("LLVM coverage does not identify a unique declared XCTest method"
                                  if scenario == "overload"
                                  else "the SwiftPM xUnit testcase does not identify Declared.Legacy/testBoundary")
                    assert_xctest_rejected(self, rows, diagnostic)
                    detail = rows[0][2]
                    self.assertIn("declared body executed", detail)
                    self.assertIn("Test Case 'Legacy.testBoundary' passed", detail)
                    if scenario == "overload":
                        self.assertIn("async overload executed", detail)
                        self.assertEqual(detail.count("Test Case 'Legacy.testBoundary' passed"), 1)


class SwiftTargetIdentityTest(unittest.TestCase):
    def assert_protected(self, base, path):
        passed, detail = gate.check_existing_tests(base)
        self.assertFalse(passed, detail)
        self.assertIn(f"{path}:", detail)

    def successful_output(self, argv):
        result = gate.timed(argv)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def assert_reproduced(self, base, name):
        checks = gate.check_bug_reproduction(base, name, None)
        self.assertEqual([(name, status) for name, status, _ in checks],
                         [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")],
                         checks)
        return checks[0][2]

    def test_case_variant_versioned_manifest_is_rejected(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            write(repo, "Tests/NativeTests/Existing.swift", "import Testing\n@Test func existingCase() {}\n")
            snapshot(repo, "base with an existing SwiftPM test")
            base = git(repo, "rev-parse", "HEAD")
            self.assertIn("NativeTests.existingCase()",
                          self.successful_output(["swift", "test", "list"]))

            path = "package@swift-6.0.swift"
            manifest(repo, "", path=path)
            snapshot(repo, "add a case-variant manifest with no test target")

            self.assert_protected(base, path)

    def test_wrapper_selected_test_is_protected_from_deletion(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            select_by_environment(repo, "INCLUDE_PROTECTED", "Protected.swift")
            write(repo, "scripts/gate-env.sh",
                  'export INCLUDE_PROTECTED=1\ncd "$1"\nshift\nexec "$@"\n')
            configure(repo, '[[gate.check]]\nname = "swift"\n'
                      'run = ["/bin/sh", "scripts/gate-env.sh", ".", "swift", "test"]\n')
            write(repo, protected, "import Testing\n@Test func protectedCase() {}\n")
            snapshot(repo, "base with wrapper-selected test")
            base = git(repo, "rev-parse", "HEAD")

            listed = self.successful_output([*gate.cfg.checks[0].run, "list"])
            self.assertIn("NativeTests.protectedCase()", listed)
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete wrapper-selected test")

            self.assert_protected(base, protected)

    def test_python_wrapper_cannot_hide_test_deletion(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            select_by_environment(repo, "INCLUDE_PROTECTED", "Protected.swift")
            write(repo, "scripts/check.py", "import os, sys\n"
                  'os.environ["INCLUDE_PROTECTED"] = "1"\n'
                  'os.execvp("swift", ["swift", "test", *sys.argv[1:]])\n')
            configure(repo, '[[gate.check]]\nname = "swift-via-python"\n'
                      f'run = [{json.dumps(sys.executable)}, "scripts/check.py"]\n')
            write(repo, protected, "import Testing\n@Test func protectedCase() {}\n")
            snapshot(repo, "base includes a test enabled only by the Python wrapper")
            base = git(repo, "rev-parse", "HEAD")

            self.assertIn("NativeTests.protectedCase()",
                          self.successful_output([*gate.cfg.checks[0].run, "list"]))
            self.assertNotIn("NativeTests.protectedCase()",
                             self.successful_output(["env", "INCLUDE_PROTECTED=0", "swift", "test", "list"]))
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete the wrapper-enabled test")

            self.assert_protected(base, protected)

    def test_opaque_swift_wrapper_and_make_lint_do_not_block_unchanged_tests(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            write(repo, "scripts/check.sh", '#!/bin/sh\n'
                  'exec /usr/bin/swift test -Xswiftc -DWRAPPED_SWIFT_CHECK "$@"\n')
            write(repo, "Makefile", 'lint:\n\t@printf "lint ran\\n"\n')
            wrapper = '[[gate.check]]\nname = "opaque"\nrun = ["/bin/sh", "scripts/check.sh"]\n'
            lint = '[[gate.check]]\nname = "lint"\nrun = ["make", "lint"]\n'
            configure(repo, wrapper + lint)
            value = "Tests/NativeTests/Value.swift"
            write(repo, value, "let fixtureValue = 0\n")
            write(repo, "Tests/NativeTests/Existing.swift", "import Testing\n@Test func existingCase() {}\n")
            snapshot(repo, "base with a valid opaque Swift check and a lint check")
            base = git(repo, "rev-parse", "HEAD")

            self.assertIn("NativeTests.existingCase()",
                          self.successful_output([*gate.cfg.checks[0].run, "list"]))
            self.assertIn("lint ran", self.successful_output(gate.cfg.checks[1].run))
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

            configure(repo, wrapper + 'swift_package = "."\n' + lint)
            write(repo, "Tests/NativeTests/Repro.swift", "import Testing\n#if WRAPPED_SWIFT_CHECK\n"
                  "@Test func boundary() { #expect(fixtureValue == 1) }\n#endif\n")
            snapshot(repo, "add a reproduction compiled only by the configured Swift wrapper")
            write(repo, value, "let fixtureValue = 1\n")
            snapshot(repo, "fix the bug")
            self.assert_reproduced(base, "boundary")

    def test_unrelated_pr_tier_make_lint_does_not_block_swift_protection(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            write(repo, "Makefile", 'lint:\n\t@printf "lint ran\\n"\n')
            write(repo, "Tests/NativeTests/Existing.swift", "import Testing\n@Test func existingCase() {}\n")
            configure(repo, """[[gate.check]]
name = "swift"
run = ["swift", "test"]
[[gate.check]]
name = "lint"
run = ["make", "lint"]
when = "pr"
""")
            snapshot(repo, "base with an unrelated PR-tier check")
            base = git(repo, "rev-parse", "HEAD")

            self.assertIn("NativeTests.existingCase()", self.successful_output(["swift", "test", "list"]))
            self.assertIn("lint ran", self.successful_output(gate.cfg.checks[1].run))
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_a_nested_real_package_cannot_hide_deletion(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            manifest(repo, '.testTarget(name: "NativeTests")')
            manifest(repo, '.testTarget(name: "NativeTests")', "Decoy/Package.swift")
            write(repo, protected, "import Testing\n@Test func protectedCase() {}\n")
            write(repo, "Decoy/Tests/NativeTests/Decoy.swift", "import Testing\n@Test func decoyCase() {}\n")
            describe = ["swift", "package", "--package-path", "Decoy", "describe", "--type", "json"]
            configure(repo, '[[gate.check]]\nname = "swift"\n'
                      'run = ["swift", "test", "--package-path", "."]\nswift_package = "."\n')
            snapshot(repo, "real Swift tests beside a decoy package")
            base = git(repo, "rev-parse", "HEAD")

            self.assertIn("NativeTests.protectedCase()",
                          self.successful_output([*gate.cfg.checks[0].run, "list"]))
            decoy = self.successful_output(describe)
            self.assertIn('"Decoy.swift"', decoy)
            self.assertNotIn('"Protected.swift"', decoy)
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete a test from the real package, not the decoy")

            self.assert_protected(base, protected)

    def test_xctest_inheriting_from_support_target_is_protected_from_deletion(self):
        with repository() as (repo, _):
            manifest(repo, '.target(name: "TestSupport"), '
                     '.testTarget(name: "NativeTests", dependencies: ["TestSupport"])')
            configure(repo)
            write(repo, "Sources/TestSupport/FixtureCase.swift",
                  "import XCTest\nopen class FixtureCase: XCTestCase {}\n")
            protected = "Tests/NativeTests/Inherited.swift"
            prefix = "import XCTest\nimport TestSupport\nfinal class Inherited: FixtureCase {\n"
            write(repo, protected, prefix + "    func testCrossTarget() { XCTAssertEqual(2 + 2, 4) }\n}\n")
            snapshot(repo, "base with XCTest inheritance across targets")
            base = git(repo, "rev-parse", "HEAD")

            output = self.successful_output(["swift", "test", "--filter", "Inherited/testCrossTarget"])
            self.assertRegex(output, r"Test Case '.*testCrossTarget.*' passed")
            write(repo, protected, prefix + "}\n")
            snapshot(repo, "delete the inherited XCTest method")

            self.assert_protected(base, protected)

    def test_custom_path_repro_runs_red_and_green(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "CustomName", path: "Tests/Beta")')
            configure(repo)
            write(repo, "Tests/Beta/Nested/Flag.swift", "let value = 0\n")
            snapshot(repo, "base with custom SwiftPM target")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/Beta/Nested/Repro.swift",
                  "import Testing\n@Test func customPath() { #expect(value == 1) }\n")
            snapshot(repo, "introduce failing test")
            write(repo, "Tests/Beta/Nested/Flag.swift", "let value = 1\n")
            snapshot(repo, "fix the bug")

            self.assertIn("Expectation failed", self.assert_reproduced(base, "customPath"))

    def test_fatal_error_is_a_red_repro(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            configure(repo)
            flag = "Tests/NativeTests/Flag.swift"
            write(repo, flag, "let fixed = false\n")
            snapshot(repo, "base with a crashing bug")
            base = git(repo, "rev-parse", "HEAD")
            write(
                repo,
                "Tests/NativeTests/Repro.swift",
                "import Testing\n"
                '@Test func plainCrash() { if !fixed { fatalError("repro trap") } }\n'
                "@Test(arguments: [1]) func parameterizedCrash(_ value: Int) {\n"
                '    if !fixed { fatalError("repro trap: \\(value)") }\n'
                "}\n",
            )
            snapshot(repo, "introduce fatalError repros")
            write(repo, flag, "let fixed = true\n")
            snapshot(repo, "fix the bug")

            for name in ("plainCrash", "parameterizedCrash"):
                with self.subTest(name=name):
                    self.assertIn("Fatal error: repro trap", self.assert_reproduced(base, name))

    def test_module_qualified_extension_repro_runs_red_and_green(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            configure(repo)
            value = "Tests/NativeTests/Value.swift"
            write(repo, value, "struct Outer {}\nlet fixtureValue = 0\n")
            snapshot(repo, "base with a suite and a failing value")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/NativeTests/Repro.swift",
                  "import Testing\nextension NativeTests.Outer {\n"
                  "    @Test func qualified() { #expect(fixtureValue == 1) }\n}\n")
            snapshot(repo, "add module-qualified reproduction")
            write(repo, value, "struct Outer {}\nlet fixtureValue = 1\n")
            snapshot(repo, "fix the bug")

            self.assertIn("NativeTests.Outer/qualified()", self.successful_output(["swift", "test", "list"]))
            self.assertIn("Expectation failed", self.assert_reproduced(base, "NativeTests.Outer.qualified"))

    def test_same_name_suite_addition_does_not_mask_cross_file_trait_changes(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "Alpha", path: "Tests/Shared/Alpha"), '
                     '.testTarget(name: "Beta", path: "Tests/Shared/Beta")')
            configure(repo)
            primary = "Tests/Shared/Alpha/Cards.swift"
            extension = "Tests/Shared/Alpha/Nested/Expiry.swift"
            write(repo, primary, 'import Testing\n@Suite("Alpha cards") struct Cards {}\n')
            write(repo, extension, "import Testing\n"
                  "extension Cards { @Test func expires() { #expect(24 > 0) } }\n")
            write(repo, "Tests/Shared/Beta/Existing.swift", "import Testing\n@Test func other() {}\n")
            snapshot(repo, "base with two test targets under one directory")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/Shared/Beta/Nested/Cards.swift", "import Testing\n"
                  '@Suite("Beta cards") struct Cards { @Test func expires() {} }\n')
            snapshot(repo, "add an unrelated suite in Beta")

            listed = self.successful_output(["swift", "test", "list"])
            self.assertIn("Alpha.Cards/expires()", listed)
            self.assertIn("Beta.Cards/expires()", listed)
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

            write(repo, primary, 'import Testing\n@Suite(.disabled("retired")) struct Cards {}\n')
            snapshot(repo, "disable Alpha only")
            self.assert_protected(base, primary)

    def test_repro_survives_swift_target_rename(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "Original", path: "Quality/Checks")')
            configure(repo)
            value = "Quality/Checks/Flag.swift"
            write(repo, value, "let value = 0\n")
            snapshot(repo, "base with tests outside Tests")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Quality/Checks/Nested/Repro.swift",
                  "import Testing\n@Test func boundary() { #expect(value == 1) }\n")
            snapshot(repo, "add a reproduction in a nested custom target path")
            manifest(repo, '.testTarget(name: "9-Fixed", path: "Quality/Checks")')
            write(repo, value, "let value = 1\n")
            snapshot(repo, "fix bug and rename target")

            self.assert_reproduced(base, "boundary")

    def test_wrapper_with_test_only_options_protects_custom_nested_package(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests", path: "Quality/Checks")',
                     "packages/Kit/Package.swift")
            protected = "packages/Kit/Quality/Checks/Visible.swift"
            write(repo, protected, "import Testing\n@Test func visibleCase() {}\n")
            write(repo, "scripts/gate-env.sh", 'cd "$1"\nshift\nexec "$@"\n')
            configure(repo, '[[gate.check]]\nname = "parallel"\n'
                      'run = ["/bin/sh", "scripts/gate-env.sh", "packages/Kit",'
                      ' "swift", "test", "--parallel", "--filter", "visibleCase"]\n'
                      'swift_package = "packages/Kit"\n')
            snapshot(repo, "custom target with test-only options")
            base = git(repo, "rev-parse", "HEAD")

            self.assertIn("Test visibleCase() passed", self.successful_output(gate.cfg.checks[0].run))
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete the nested package test")
            self.assert_protected(base, protected)

    def test_repro_tries_another_declared_environment_and_protects_its_test(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            select_by_environment(repo, "INCLUDE_PROTECTED", "Protected.swift")
            configure(repo, """[[gate.check]]
name = "default"
run = ["env", "INCLUDE_PROTECTED=0", "swift", "test", "--package-path", "."]
swift_package = "."
[[gate.check]]
name = "extended"
run = ["env", "INCLUDE_PROTECTED=1", "swift", "test", "--package-path=."]
swift_package = "."
""")
            value = "Tests/NativeTests/Flag.swift"
            write(repo, value, "let value = 0\n")
            snapshot(repo, "base with two Swift check environments")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, protected, "import Testing\n@Test func protectedCase() { #expect(value == 1) }\n")
            snapshot(repo, "add a test only compiled by the extended check")
            write(repo, value, "let value = 1\n")
            snapshot(repo, "fix bug")
            fixed = git(repo, "rev-parse", "HEAD")

            first, second = [self.successful_output([*check.run, "list"]) for check in gate.cfg.checks]
            self.assertIn("NativeTests.otherCase()", first)
            self.assertNotIn("NativeTests.protectedCase()", first)
            self.assertIn("NativeTests.protectedCase()", second)
            self.assert_reproduced(base, "protectedCase")

            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete protected test")
            self.assert_protected(fixed, protected)

    def test_absolute_swift_check_runs_repro_and_protects_its_tests(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Right.swift"
            select_by_environment(repo, "RIGHT", "Right.swift")
            write(repo, "bin/swift", "#!/bin/sh\nexit 67\n")
            (repo / "bin/swift").chmod(0o755)
            configure(repo, f"""[[gate.check]]
name = "right"
run = ["env", "RIGHT=1", "PATH={repo / 'bin'}:/usr/bin:/bin",
       "/usr/bin/swift", "test", "--package-path", "."]
swift_package = "."
""")
            value = "Tests/NativeTests/Value.swift"
            write(repo, value, "let value = 0\n")
            snapshot(repo, "base with an absolute Swift check")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, protected, "import Testing\n@Test func rightCase() { #expect(value == 1) }\n")
            snapshot(repo, "add the reproduction executable only through the absolute Swift check")
            write(repo, value, "let value = 1\n")
            snapshot(repo, "fix the bug")
            fixed = git(repo, "rev-parse", "HEAD")

            self.assert_reproduced(base, "rightCase")
            self.assertEqual(gate.check_existing_tests(fixed), (True, ""))
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete right test")
            self.assert_protected(fixed, protected)

    def test_repro_selects_framework_at_head_before_attempting_red(self):
        for framework, broken in (("testing", "let fixtureValue = 0\n"),
                                  ("xctest", "let fixtureValue = 0\n"),
                                  ("testing", "// fixtureValue is missing\n")):
            with self.subTest(framework=framework, broken=broken), repository() as (repo, _):
                manifest(repo, '.testTarget(name: "NativeTests")')
                if framework == "testing":
                    first, second = "--disable-swift-testing", "--disable-xctest"
                    name = "boundary"
                    source = "import Testing\n@Test func boundary() { #expect(fixtureValue == 1) }\n"
                else:
                    first, second = "--disable-xctest", "--disable-swift-testing"
                    name = "Legacy.testBoundary"
                    source = ("import XCTest\nfinal class Legacy: XCTestCase {\n"
                              "    func testBoundary() { XCTAssertTrue(fixtureValue == 1) }\n}\n")
                launches = repo / "launches.log"
                write(repo, "scripts/run-swift.py", "import os, subprocess, sys\n"
                      "revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
                      "with open(sys.argv[1], 'a') as log:\n"
                      "    print(sys.argv[2], revision, file=log)\n"
                      "os.execvp('swift', ['swift', 'test', *sys.argv[3:]])\n")
                configure(repo, "".join(
                    f'[[gate.check]]\nname = "{label}"\nswift_package = "."\n'
                    f'run = {json.dumps([sys.executable, "scripts/run-swift.py", str(launches), label, option])}\n'
                    for label, option in (("first", first), ("second", second))
                ))
                value = "Tests/NativeTests/Value.swift"
                write(repo, value, broken)
                snapshot(repo, "base with two framework-specific checks")
                base = git(repo, "rev-parse", "HEAD")
                write(repo, "Tests/NativeTests/Repro.swift", source)
                snapshot(repo, "add a failing test")
                red = git(repo, "rev-parse", "HEAD")
                write(repo, value, "let fixtureValue = 1\n")
                snapshot(repo, "fix the bug")
                head = git(repo, "rev-parse", "HEAD")

                diagnostic = ("XCTest runtime evidence" if framework == "xctest" else
                              "cannot find 'fixtureValue' in scope" if broken.startswith("//") else
                              "Expectation failed")
                self.assertIn(diagnostic, self.assert_reproduced(base, name))
                self.assertEqual(launches.read_text().splitlines(),
                                 [f"first {head}", f"second {head}", f"second {red}"])

    def test_head_without_a_matching_test_does_not_attempt_red(self):
        self.assert_empty_head(parameterized=False)

    def test_head_with_zero_parameter_cases_does_not_attempt_red(self):
        self.assert_empty_head(parameterized=True)

    def assert_empty_head(self, *, parameterized):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            configure(repo)
            value = "Tests/NativeTests/Value.swift"
            write(repo, value, "let fixtureArguments: [Int] = [1]\n")
            write(repo, "Tests/NativeTests/Other.swift", "import Testing\n@Test func otherCase() {}\n")
            snapshot(repo, "base with a non-repro test")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/NativeTests/Repro.swift", "import Testing\n" + (
                "@Test(arguments: fixtureArguments) func boundary(value: Int) { #expect(value == 2) }\n"
                if parameterized else
                "@Test func boundary() { #expect(fixtureArguments == [2]) }\n"
            ))
            snapshot(repo, "introduce failing test")
            if parameterized:
                write(repo, value, "let fixtureArguments: [Int] = []\n")
            else:
                manifest(repo, '.testTarget(name: "NativeTests", exclude: ["Repro.swift"])')
            snapshot(repo, "leave the declaration present without executing its body")

            checks = gate.check_bug_reproduction(base, "boundary", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-head", "FAIL")], checks)
            self.assertIn("did not pass in execution", checks[0][2])
            self.assertIn("exit 0", checks[0][2])

    def test_outer_suite_traits_protect_an_extension_below_a_nested_manifest(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "OuterTests", path: "Quality", '
                     'exclude: ["Nested/Package.swift", "Nested/Tests"])')
            manifest(repo, '.testTarget(name: "InnerTests")', "Quality/Nested/Package.swift")
            write(repo, "Quality/Nested/Tests/InnerTests/Inner.swift",
                  "import Testing\n@Test func innerCase() {}\n")
            primary = "Quality/Cards.swift"
            extension = "Quality/Nested/Expiry.swift"
            write(repo, primary, "import Testing\nstruct Cards {}\n")
            write(repo, extension, "import Testing\n"
                  "extension Cards { @Test func expiry() { #expect(24 > 0) } }\n")
            snapshot(repo, "outer test target compiles an extension below a nested manifest")
            base = git(repo, "rev-parse", "HEAD")

            command = ["swift", "test", "--filter", "Cards/expiry"]
            self.assertIn("Test expiry() passed", self.successful_output(command))
            self.assertEqual(gate.check_existing_tests(base), (True, ""))
            write(repo, primary, 'import Testing\n@Suite(.disabled("retired")) struct Cards {}\n')
            snapshot(repo, "disable the outer test through its cross-package suite header")

            self.assertIn("Test expiry() skipped", self.successful_output(command))
            self.assert_protected(base, primary)

    def test_outer_package_reproduces_a_test_below_a_nested_manifest(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "OuterTests", path: "Quality", '
                     'exclude: ["Nested/Package.swift", "Nested/Tests"])')
            manifest(repo, '.testTarget(name: "InnerTests")', "Quality/Nested/Package.swift")
            configure(repo)
            write(repo, "Quality/Nested/Tests/InnerTests/Inner.swift",
                  "import Testing\n@Test func innerCase() {}\n")
            write(repo, "Quality/Value.swift", "let fixtureValue = 0\n")
            snapshot(repo, "outer test target with sources below a nested manifest")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Quality/Nested/Expiry.swift", "import Testing\n"
                  "struct Cards { @Test func expiry() { #expect(fixtureValue == 1) } }\n")
            snapshot(repo, "introduce the reproduction")
            write(repo, "Quality/Value.swift", "let fixtureValue = 1\n")
            snapshot(repo, "fix the bug")

            for name in ("Cards.expiry", ".::Cards.expiry"):
                with self.subTest(name=name):
                    self.assertIn("Expectation failed", self.assert_reproduced(base, name))

    def test_overload_on_the_same_line_cannot_supply_repro_evidence(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            configure(repo)
            write(repo, "Tests/NativeTests/Other.swift", "import Testing\n@Test func otherCase() {}\n")
            snapshot(repo, "base")
            base = git(repo, "rev-parse", "HEAD")
            path = "Tests/NativeTests/Repro.swift"
            write(repo, "Tests/NativeTests/Value.swift", "let fixtureValue = 0\n")
            write(repo, path, "import Testing\n/* \u00e9\U0001f48a */ "
                  "@Test(arguments: [1]) func boundary(a: Int) {}; "
                  "@Test(arguments: [1]) func boundary(b: Int) { #expect(b == fixtureValue) }\n")
            snapshot(repo, "two matching functions on one line")
            write(repo, "Tests/NativeTests/Value.swift", "let fixtureValue = 1\n")
            snapshot(repo, "fix the bug without touching the repro file")

            checks = gate.check_bug_reproduction(base, "boundary", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-head", "FAIL")], checks)
            self.assertIn("multiple Swift test functions match", checks[0][2])

    def test_a_fix_cannot_switch_the_repro_to_another_declaration(self):
        with repository() as (repo, _):
            target = '.testTarget(name: "NativeTests"{})'
            manifest(repo, target.format(""))
            configure(repo)
            write(repo, "Tests/NativeTests/Value.swift", "let fixtureValue = 0\n")
            snapshot(repo, "base")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/NativeTests/Repro.swift", "import Testing\n"
                  "@Suite struct Cards: Sendable // {\n{\n"
                  "#if FIXED\n    @Test func boundary() { #expect(fixtureValue == 0) }\n"
                  "#else\n    @Test func boundary() { #expect(fixtureValue == 1) }\n#endif\n}\n")
            snapshot(repo, "introduce both declarations")
            manifest(repo, target.format(', swiftSettings: [.define("FIXED")]'))
            snapshot(repo, "switch to the passing declaration")

            checks = gate.check_bug_reproduction(base, "Cards.boundary", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-before", "FAIL")], checks)
            self.assertIn("different declaration", checks[0][2])

            manifest(repo, target.format(""))
            write(repo, "Tests/NativeTests/Value.swift", "let fixtureValue = 1\n")
            snapshot(repo, "fix the bug instead")
            self.assertIn("Expectation failed", self.assert_reproduced(base, "Cards.boundary"))

    def test_modifiers_between_attribute_and_function_keep_repro_and_protection(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            configure(repo)
            write(repo, "Tests/NativeTests/Value.swift", "let fixtureValue = 0\n"
                  "@resultBuilder struct Built<T> { static func buildBlock() {}\n"
                  "    static func buildExpression(_ value: Void) {}\n"
                  "    static func buildBlock(_ value: Void) {} }\n")
            snapshot(repo, "base")
            base = git(repo, "rev-parse", "HEAD")
            path = "Tests/NativeTests/Repro.swift"
            write(repo, path, "import Testing\n"
                  "@Test nonisolated(nonsending) func sending() async { #expect(fixtureValue == 1) }\n"
                  "@Test @Built<Array<Int>> func built() { #expect(fixtureValue == 1) }\n")
            snapshot(repo, "introduce the reproductions")
            value = repo / "Tests/NativeTests/Value.swift"
            value.write_text(value.read_text().replace("= 0", "= 1"))
            snapshot(repo, "fix the bug")
            fixed = git(repo, "rev-parse", "HEAD")
            for name in ("sending", "built"):
                with self.subTest(name=name):
                    self.assertIn("Expectation failed", self.assert_reproduced(base, name))
            write(repo, path, "import Testing\n")
            snapshot(repo, "delete both")
            self.assert_protected(fixed, path)

    def test_primary_suite_traits_protect_a_type_nested_through_extensions(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            primary = "Tests/NativeTests/Outer.swift"
            write(repo, primary, "import Testing\n@Suite struct Outer {}\n")
            write(repo, "Tests/NativeTests/Inner.swift", "extension Outer { struct Inner {} }\n")
            extension = "Tests/NativeTests/Expiry.swift"
            write(repo, extension, "import Testing\n"
                  "extension Outer.Inner { @Test func expiry() { #expect(24 > 0) } }\n"
                  "extension NativeTests.Outer { @Test func qualified() { #expect(24 > 0) } }\n")
            snapshot(repo, "suites split across extensions")
            base = git(repo, "rev-parse", "HEAD")
            self.assertIn("Test expiry() passed", self.successful_output(["swift", "test"]))
            write(repo, primary, 'import Testing\n@Suite(.disabled("retired")) struct Outer {}\n')
            snapshot(repo, "disable the outermost suite")

            output = self.successful_output(["swift", "test"])
            for name in ("expiry", "qualified"):
                self.assertIn(f"Test {name}() skipped", output)
            self.assert_protected(base, primary)

    def test_same_named_swift_test_in_wrong_package_cannot_supply_repro_evidence(self):
        with repository() as (repo, _):
            for package in ("Intended", "Other"):
                manifest(repo, f'.testTarget(name: "{package}Tests")', f"{package}/Package.swift")
                write(repo, f"{package}/Tests/{package}Tests/Value.swift", "let fixtureValue = 0\n")
            configure(repo, '[[gate.check]]\nname = "misdirected"\nswift_package = "Intended"\n'
                      'run = ["swift", "test", "--package-path", "Other"]\n')
            snapshot(repo, "base with two Swift packages")
            base = git(repo, "rev-parse", "HEAD")

            source = "import Testing\nstruct Cards { @Test func boundary() { #expect(fixtureValue == 1) } }\n"
            for package in ("Intended", "Other"):
                write(repo, f"{package}/Tests/{package}Tests/Cards.swift", source)
            snapshot(repo, "add same-named Swift Testing cases in both packages")
            write(repo, "Other/Tests/OtherTests/Value.swift", "let fixtureValue = 1\n")
            snapshot(repo, "fix only the other package")

            selector = ["--filter", "Cards/boundary"]
            self.assertIn("Test boundary() passed", self.successful_output([*gate.cfg.checks[0].run, *selector]))
            intended = gate.timed(["swift", "test", "--package-path", "Intended", *selector])
            self.assertEqual(intended.returncode, 1, intended.stdout + intended.stderr)
            self.assertIn("Expectation failed", intended.stdout + intended.stderr)
            checks = gate.check_bug_reproduction(base, "Intended::Cards.boundary", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-head", "FAIL")], checks)
            self.assertIn("did not pass in execution", checks[0][2])

    def test_xctest_package_binding(self):
        for system in XCTEST_BUILD_SYSTEMS:
            for same_module in (False, True):
                for routed in (False, True):
                    with (
                        self.subTest(system=system, same_module=same_module, routed=routed),
                        repository() as (repo, _),
                    ):
                        sibling = "IntendedTests" if same_module else "SiblingTests"
                        for package, module in (("Intended", "IntendedTests"), ("Sibling", sibling)):
                            manifest(repo, f'.testTarget(name: "{module}")', f"{package}/Package.swift")
                            write(repo, f"{package}/Tests/{module}/Flag.swift", "let fixtureValue = 0\n")
                        destination = "Intended" if routed else "Sibling"
                        write(repo, "wrapper.sh", f'cd {destination}\n'
                              + (f'mkdir -p Tests/{sibling}\n'
                                 f'cp ../template.txt Tests/{sibling}/Generated.swift\n'
                                 if not routed else "")
                              + f'exec swift test --build-system {system} "$@"\n')
                        configure(repo, '[[gate.check]]\nname = "opaque"\nswift_package = "Intended"\n'
                                  'run = ["/bin/sh", "wrapper.sh"]\n')
                        source = ("import XCTest\nfinal class Legacy: XCTestCase {\n"
                                  "    func testBoundary() { XCTAssertEqual(fixtureValue, 1) }\n}\n")
                        write(repo, (f"Sibling/Tests/{sibling}/Legacy.swift" if routed
                                     else "template.txt"), source)
                        snapshot(repo, "base with sibling test or generation template")
                        base = git(repo, "rev-parse", "HEAD")
                        write(repo, "Intended/Tests/IntendedTests/Legacy.swift", source)
                        snapshot(repo, "introduce intended reproduction")
                        module = "IntendedTests" if routed else sibling
                        write(repo, f"{destination}/Tests/{module}/Flag.swift", "let fixtureValue = 1\n")
                        snapshot(repo, "fix selected package")
                        name = "Intended::Legacy.testBoundary"
                        if routed:
                            self.assert_reproduced(base, name)
                        else:
                            assert_xctest_rejected(self, gate.check_bug_reproduction(base, name, None),
                                                   "the wrapper tested a different SwiftPM package")

    def test_xctest_compiled_out_with_generated_twin(self):
        for system in XCTEST_BUILD_SYSTEMS:
            for same_module in (False, True):
                with self.subTest(system=system, same_module=same_module), repository() as (repo, _):
                    twin = "Intended" if same_module else "Twin"
                    targets = '.testTarget(name: "Intended")'
                    if not same_module:
                        targets += ', .testTarget(name: "Twin")'
                    manifest(repo, targets)
                    write(repo, "wrapper.sh", f'mkdir -p Tests/{twin}\n'
                          f'cp template.txt Tests/{twin}/Generated.swift\n'
                          f'exec swift test --build-system {system} "$@"\n')
                    configure(repo, '[[gate.check]]\nname = "opaque"\nswift_package = "."\n'
                              'run = ["/bin/sh", "wrapper.sh"]\n')
                    source = ("import XCTest\nfinal class Legacy: XCTestCase {\n"
                              "    func testBoundary() { XCTAssertEqual(fixtureValue, 1) }\n}\n")
                    write(repo, "template.txt", source)
                    for module in {"Intended", twin}:
                        write(repo, f"Tests/{module}/Flag.swift", "let fixtureValue = 0\n")
                    snapshot(repo, "base with generation template")
                    base = git(repo, "rev-parse", "HEAD")
                    write(repo, "Tests/Intended/Legacy.swift", "#if NEVER_DEFINED\n" + source + "#endif\n")
                    snapshot(repo, "add a compiled-out repro")
                    write(repo, f"Tests/{twin}/Flag.swift", "let fixtureValue = 1\n")
                    snapshot(repo, "fix the generated test only")
                    if same_module:
                        diagnostic = "no unique LLVM coverage mapping"
                    elif system == "swiftbuild":
                        diagnostic = "expected exactly one Swift Build XCTest bundle"
                    else:
                        diagnostic = "the SwiftPM xUnit testcase does not identify Intended.Legacy/testBoundary"
                    rows = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
                    assert_xctest_rejected(self, rows, diagnostic)

    def test_xctest_repro_is_rejected_after_target_rename(self):
        for system in XCTEST_BUILD_SYSTEMS:
            with self.subTest(system=system), repository() as (repo, _):
                path = "Quality/Checks With Spaces"
                manifest(repo, f'.testTarget(name: "Original", path: "{path}")')
                configure(repo, '[[gate.check]]\nname = "swift"\nswift_package = "."\n'
                          f'run = ["swift", "test", "--build-system", "{system}", "--parallel"]\n')
                write(repo, f"{path}/Value.swift", "let fixtureValue = 0\n")
                snapshot(repo, "base with custom path")
                base = git(repo, "rev-parse", "HEAD")
                write(repo, f"{path}/Suite.swift", "import XCTest\nclass Legacy: XCTestCase {}\n")
                write(repo, f"{path}/Legacy.swift", "import XCTest\nextension Legacy {\n"
                      "    func testBoundary() { XCTAssertEqual(fixtureValue, 1) }\n}\n")
                snapshot(repo, "add reproduction in a separate extension")
                manifest(repo, f'.testTarget(name: "9-Fixed", path: "{path}")')
                write(repo, f"{path}/Value.swift", "let fixtureValue = 1\n")
                snapshot(repo, "fix bug and rename module")
                rows = gate.check_bug_reproduction(base, "Legacy.testBoundary", None)
                assert_xctest_rejected(self, rows, "a different declaration of `Legacy.testBoundary` ran")

    def test_swift_testing_environment_wrapper_repro_with_compile_error(self):
        for system in ("swiftbuild", "native"):
            with self.subTest(system=system), repository() as (repo, _):
                select_by_environment(repo, "INCLUDE_REPRO", "Boundary.swift")
                write(repo, "wrapper.sh", 'export INCLUDE_REPRO=1\n'
                      f'exec swift test --build-system {system} "$@"\n')
                configure(repo, '[[gate.check]]\nname = "opaque"\nswift_package = "."\n'
                          'run = ["/bin/sh", "wrapper.sh"]\n')
                snapshot(repo, "base with environment-dependent manifest")
                base = git(repo, "rev-parse", "HEAD")
                write(repo, "Tests/NativeTests/Boundary.swift",
                      "import Testing\n@Test func boundary() { #expect(fixed) }\n")
                snapshot(repo, "add test referencing missing API")
                write(repo, "Tests/NativeTests/Fix.swift", "let fixed = true\n")
                snapshot(repo, "add missing API")
                self.assertIn("cannot find 'fixed' in scope", self.assert_reproduced(base, "boundary"))

    def test_swift_repro_requires_a_check_declaring_its_package(self):
        with repository() as (repo, _):
            package = "packages/CardsKit"
            manifest(repo, '.testTarget(name: "CardsTests")', f"{package}/Package.swift")
            test_dir = f"{package}/Tests/CardsTests"
            write(repo, f"{test_dir}/Other.swift", "import Testing\n@Test func otherCase() {}\n")
            check = ('[[gate.check]]\nname = "cards-tests"\n'
                     f'run = ["swift", "test", "--package-path", "{package}"]\n')
            configure(repo, check)
            snapshot(repo, "base with a native test check but no package declaration")
            base = git(repo, "rev-parse", "HEAD")

            write(repo, f"{test_dir}/Expiry.swift",
                  "import Testing\nstruct Cards {\n"
                  "    @Test(arguments: [25, 26]) func expiry(hours: Int) {\n"
                  "        #expect(isExpired(hours))\n    }\n}\n")
            snapshot(repo, "reproduction references the missing API")
            write(repo, f"{test_dir}/ExpiryRule.swift",
                  "func isExpired(_ hours: Int) -> Bool { hours > 24 }\n")
            snapshot(repo, "fix the bug for both parameter cases")

            test = f"{package}::Cards.expiry"
            checks = gate.check_bug_reproduction(base, test, None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-head", "FAIL")], checks)
            self.assertIn(f'swift_package = "{package}"', checks[0][2])

            configure(repo, check + f'swift_package = "{package}"\n')
            self.assertIn("cannot find 'isExpired' in scope", self.assert_reproduced(base, test))
