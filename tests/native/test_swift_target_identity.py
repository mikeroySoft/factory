"""Native SwiftPM acceptance tests; run explicitly on a SwiftPM host."""
from __future__ import annotations

import unittest
from pathlib import Path

from factory import config, gate
from tests.test_swift_bug_gate import git, repository, snapshot


def write(repo: Path, path: str, source: str) -> None:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source)


def manifest(repo: Path, targets: str) -> None:
    write(repo, "Package.swift", "// swift-tools-version: 6.0\nimport PackageDescription\n"
          f'let package = Package(name: "Fixture", targets: [{targets}])\n')
    write(repo, ".factory.toml", '[[gate.check]]\nname = "swift"\nrun = ["swift", "test"]\n')
    gate.configure(config.load(repo))


class SwiftTargetIdentityTest(unittest.TestCase):
    def test_wrapper_selected_test_is_protected_from_deletion(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            write(repo, "Package.swift", """// swift-tools-version: 6.0
import PackageDescription
import Foundation
let includeProtected = ProcessInfo.processInfo.environment["INCLUDE_PROTECTED"] == "1"
let package = Package(name: "Fixture", targets: [
    .testTarget(name: "NativeTests", exclude: includeProtected ? [] : ["Protected.swift"])
])
""")
            write(repo, "scripts/gate-env.sh",
                  'export INCLUDE_PROTECTED=1\ncd "$1"\nshift\nexec "$@"\n')
            write(repo, ".factory.toml", '[[gate.check]]\nname = "swift"\n'
                  'run = ["/bin/sh", "scripts/gate-env.sh", ".", "swift", "test"]\n')
            gate.configure(config.load(repo))
            write(repo, "Tests/NativeTests/Other.swift",
                  "import Testing\n@Test func otherCase() {}\n")
            write(repo, protected, "import Testing\n@Test func protectedCase() {}\n")
            snapshot(repo, "base with wrapper-selected test")
            base = git(repo, "rev-parse", "HEAD")

            listed = gate.timed([*gate.cfg.checks[0].run, "list"])
            self.assertEqual(listed.returncode, 0, listed.stdout)
            self.assertIn("NativeTests.protectedCase()", listed.stdout)
            write(repo, protected, "import Testing\n")
            snapshot(repo, "delete wrapper-selected test")

            self.assertEqual(gate.check_existing_tests(base),
                             (False, f"{protected}:protectedCase: deleted"))

    def test_custom_path_repro_runs_red_and_green(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "CustomName", path: "Tests/Beta")')
            write(repo, "Tests/Beta/Nested/Flag.swift", "let value = 0\n")
            snapshot(repo, "base with custom SwiftPM target")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/Beta/Nested/Repro.swift",
                  "import Testing\n@Test func customPath() { #expect(value == 1) }\n")
            snapshot(repo, "introduce failing test")
            write(repo, "Tests/Beta/Nested/Flag.swift", "let value = 1\n")
            snapshot(repo, "fix the bug")

            checks = gate.check_bug_reproduction(base, "customPath", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")],
                             checks)
            self.assertIn("Expectation failed", checks[0][2])

    def test_nested_custom_targets_keep_extension_traits_within_their_target(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "Alpha", path: "Tests/Shared/Alpha"), '
                     '.testTarget(name: "Beta", path: "Tests/Shared/Beta")')
            primary = "Tests/Shared/Alpha/Cards.swift"
            extension = "Tests/Shared/Alpha/Nested/Expiry.swift"
            write(repo, primary, 'import Testing\n@Suite("Alpha cards") struct Cards {}\n')
            write(repo, extension, "import Testing\n"
                  "extension Cards { @Test func expires() { #expect(24 > 0) } }\n")
            write(repo, "Tests/Shared/Beta/Existing.swift",
                  "import Testing\n@Test func other() { #expect(25 > 0) }\n")
            snapshot(repo, "base with two test targets under one directory")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, "Tests/Shared/Beta/Nested/Cards.swift", "import Testing\n"
                  '@Suite("Beta cards") struct Cards { @Test func expires() { #expect(26 > 0) } }\n')
            snapshot(repo, "add an unrelated suite in Beta")

            listed = gate.timed(["swift", "test", "list"])
            self.assertEqual(listed.returncode, 0, listed.stdout)
            self.assertIn("Alpha.Cards/expires()", listed.stdout)
            self.assertIn("Beta.Cards/expires()", listed.stdout)
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

            write(repo, primary, 'import Testing\n@Suite(.disabled("retired")) struct Cards {}\n')
            git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "disable Alpha only", primary)
            self.assertEqual(gate.check_existing_tests(base),
                             (False, f"{extension}:Cards.expires: modified"))

    def test_repro_selects_the_compiled_module_at_each_revision(self):
        with repository() as (repo, _):
            target = 'path: "Quality/Checks", exclude: ["NotBuilt.swift"]'
            manifest(repo, f'.testTarget(name: "Original", {target})')
            value = "Quality/Checks/Flag.swift"
            write(repo, value, "let value = 0\n")
            snapshot(repo, "base with tests outside Tests")
            base = git(repo, "rev-parse", "HEAD")
            source = "import Testing\n@Test func boundary() { #expect(value == 1) }\n"
            write(repo, "Quality/Checks/Nested/Repro.swift", source)
            write(repo, "Quality/Checks/NotBuilt.swift", source)
            snapshot(repo, "add reproduction and an explicitly excluded file")
            manifest(repo, f'.testTarget(name: "9-Fixed", {target})')
            write(repo, value, "let value = 1\n")
            snapshot(repo, "fix bug and rename target")

            records, error = gate._tests_at("HEAD")
            self.assertEqual(error, "")
            self.assertEqual([r["path"] for r in records.values()], ["Quality/Checks/Nested/Repro.swift"])
            checks = gate.check_bug_reproduction(base, "boundary", None)
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")],
                             checks)

    def test_test_only_options_do_not_break_package_discovery(self):
        with repository() as (repo, _):
            write(repo, "packages/Kit/Package.swift", """// swift-tools-version: 6.0
import PackageDescription
let package = Package(name: "Fixture", targets: [
    .testTarget(name: "NativeTests", path: "Quality/Checks")
])
""")
            write(repo, "packages/Kit/Quality/Checks/Visible.swift",
                  "import Testing\n@Test func visibleCase() {}\n")
            write(repo, "scripts/gate-env.sh", 'cd "$1"\nshift\nexec "$@"\n')
            write(repo, ".factory.toml", '[[gate.check]]\nname = "parallel"\n'
                  'run = ["/bin/sh", "scripts/gate-env.sh", "packages/Kit",'
                  ' "swift", "test", "--parallel", "--filter", "visibleCase"]\n')
            gate.configure(config.load(repo))
            snapshot(repo, "custom target with test-only options")
            base = git(repo, "rev-parse", "HEAD")

            tested = gate.timed(gate.cfg.checks[0].run)
            self.assertEqual(tested.returncode, 0, tested.stdout)
            self.assertIn("Test visibleCase() passed", tested.stdout)
            self.assertEqual(gate.check_existing_tests(base), (True, ""))

    def test_test_ownership_includes_every_configured_check(self):
        with repository() as (repo, _):
            protected = "Tests/NativeTests/Protected.swift"
            write(repo, "Package.swift", """// swift-tools-version: 6.0
import PackageDescription
import Foundation
let includeProtected = ProcessInfo.processInfo.environment["INCLUDE_PROTECTED"] == "1"
let package = Package(name: "Fixture", targets: [
    .testTarget(name: "NativeTests", exclude: includeProtected ? [] : ["Protected.swift"])
])
""")
            write(repo, ".factory.toml", """[[gate.check]]
name = "default"
run = ["env", "INCLUDE_PROTECTED=0", "swift", "test", "--package-path", "."]
[[gate.check]]
name = "extended"
run = ["env", "INCLUDE_PROTECTED=1", "swift", "test", "--package-path=."]
""")
            gate.configure(config.load(repo))
            write(repo, "Tests/NativeTests/Other.swift",
                  "import Testing\n@Test func otherCase() {}\n")
            write(repo, "Tests/NativeTests/Flag.swift", "let value = 0\n")
            write(repo, protected, "import Testing\n")
            snapshot(repo, "base with two Swift check environments")
            base = git(repo, "rev-parse", "HEAD")
            write(repo, protected,
                  "import Testing\n@Test func protectedCase() { #expect(value == 1) }\n")
            snapshot(repo, "add a test only compiled by the extended check")
            write(repo, "Tests/NativeTests/Flag.swift", "let value = 1\n")
            snapshot(repo, "fix bug")
            fixed = git(repo, "rev-parse", "HEAD")

            first, second = [gate.timed([*check.run, "list"]) for check in gate.cfg.checks]
            self.assertEqual(first.returncode, 0, first.stdout)
            self.assertIn("NativeTests.otherCase()", first.stdout)
            self.assertNotIn("NativeTests.protectedCase()", first.stdout)
            self.assertEqual(second.returncode, 0, second.stdout)
            self.assertIn("NativeTests.protectedCase()", second.stdout)

            checks = gate.check_bug_reproduction(base, "protectedCase", None)
            write(repo, protected, "import Testing\n")
            git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "delete protected test", protected)
            self.assertEqual(gate.check_existing_tests(fixed),
                             (False, f"{protected}:protectedCase: deleted"))
            self.assertEqual([(name, status) for name, status, _ in checks],
                             [("bug-repro-before", "EXPECTED FAIL"), ("bug-repro-head", "PASS")],
                             checks)

    def test_unresolved_check_does_not_inherit_another_checks_ownership(self):
        with repository() as (repo, _):
            manifest(repo, '.testTarget(name: "NativeTests")')
            write(repo, "Tests/NativeTests/Visible.swift", "import Testing\n@Test func visible() {}\n")
            write(repo, "scripts/gate-env.sh",
                  'cd "$1"\nshift\n[ "$2" = test ] || exit 67\nexec "$@"\n')
            write(repo, ".factory.toml", """[[gate.check]]
name = "default"
run = ["swift", "test", "--package-path", "."]
[[gate.check]]
name = "opaque"
run = ["/bin/sh", "scripts/gate-env.sh", ".", "swift", "test"]
""")
            gate.configure(config.load(repo))
            snapshot(repo, "one Swift check cannot describe its manifest")
            base = git(repo, "rev-parse", "HEAD")

            listed = gate.timed([*gate.cfg.checks[1].run, "list"])
            self.assertEqual(listed.returncode, 0, listed.stdout)
            self.assertIn("NativeTests.visible()", listed.stdout)
            passed, detail = gate.check_existing_tests(base)
            self.assertFalse(passed, detail)
            self.assertIn("cannot determine SwiftPM test targets", detail)
