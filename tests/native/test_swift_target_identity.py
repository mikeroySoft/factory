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
