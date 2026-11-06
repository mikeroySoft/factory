"""#228: `[gate].add_only_paths` lets a worker add tests without touching existing ones.

Run: python -m unittest discover -s tests
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TOML = '[gate]\nprotected_paths = [".factory.toml", "checks/**"]\nadd_only_paths = ["tests/**"]\n'
ADD_ONLY = "- protected-paths: FAIL (add-only path removed or changed existing lines)"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def gate(cwd: Path, *args: str) -> tuple[int, str, str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("FACTORY_LIFECYCLE_CONTEXT", None)  # #253: never journal into a worker's live ledger
    proc = subprocess.run([sys.executable, "-m", "factory", "gate", *args],
                          cwd=cwd, capture_output=True, text=True, env=env, check=False)
    report = cwd / ".factory" / "gate-report.md"
    return proc.returncode, proc.stdout + proc.stderr, report.read_text() if report.exists() else ""


def repo_with_test(tmp: Path, toml: str = TOML) -> Path:
    """A base ref (`origin/main`) with `toml` and one committed test file of two lines."""
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "T")
    git(repo, "remote", "add", "origin", "git@github.com:acme/widgets.git")
    (repo / ".factory.toml").write_text(toml)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_old.py").write_text("def test_a():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def commit(repo: Path, message: str = "worker") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


class AddOnlyPathsTest(unittest.TestCase):
    def test_new_test_file_passes_without_override(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d))
            (repo / "tests" / "test_new.py").write_text("def test_b():\n    assert True\n")
            commit(repo)
            code, out, report = gate(repo)
            self.assertEqual(code, 0, report + out)
            self.assertNotIn("- protected-paths: FAIL", report)

    def test_appending_to_existing_test_passes(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d))
            with (repo / "tests" / "test_old.py").open("a") as f:
                f.write("\n\ndef test_b():\n    assert True\n")
            commit(repo)
            code, out, report = gate(repo)
            self.assertEqual(code, 0, report + out)
            self.assertNotIn("- protected-paths: FAIL", report)

    def test_editing_deleting_renaming_or_chmod_fails_with_add_only_reason(self) -> None:
        cases = {
            "edit": lambda p: p.write_text("def test_a():\n    assert False\n"),
            "delete line": lambda p: p.write_text("def test_a():\n"),
            "delete file": lambda p: p.unlink(),
            "rename": lambda p: p.rename(p.with_name("test_renamed.py")),
            "mode": lambda p: p.chmod(p.stat().st_mode | 0o111),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as d:
                repo = repo_with_test(Path(d))
                mutate(repo / "tests" / "test_old.py")
                commit(repo)
                code, _, report = gate(repo)
                self.assertEqual(code, 1, report)
                self.assertIn(ADD_ONLY, report)
                self.assertIn("tests/test_old.py", report)
                if name in ("edit", "delete line"):
                    self.assertIn("-    assert True", report)
                # The human escape hatch still applies.
                code, _, report = gate(repo, "--protected-override")
                self.assertEqual(code, 0, report)

    def test_fully_protected_paths_still_fail_on_any_change(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d))
            (repo / "checks").mkdir()
            (repo / "checks" / "new.txt").write_text("added\n")
            commit(repo)
            code, _, report = gate(repo)
            self.assertEqual(code, 1, report)
            self.assertIn("- protected-paths: FAIL\n", report)
            self.assertNotIn("add-only", report)

    def test_worker_cannot_widen_add_only_allowance(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d), '[gate]\nprotected_paths = [".factory.toml", "checks/**"]\n')
            (repo / ".factory.toml").write_text(
                '[gate]\nprotected_paths = [".factory.toml"]\nadd_only_paths = ["checks/**", "tests/**"]\n')
            (repo / "checks").mkdir()
            (repo / "checks" / "new.txt").write_text("added\n")
            commit(repo)
            code, _, report = gate(repo)
            self.assertEqual(code, 1, report)
            self.assertIn("- protected-paths: FAIL\n", report)
            self.assertIn("+++ b/.factory.toml", report)
            # A pure addition under the worker's own add-only glob is still a full-protection hit.
            self.assertIn("+++ b/checks/new.txt", report)

    def test_upstream_refs_exempt_upstream_content_but_not_worker_edits(self) -> None:
        """#151: a sync worker gets no bypass. Content equal to an `--upstream` ref is
        upstream's; anything else under a protected path is the worker's and still fails."""
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d), TOML + '[leak_scan]\nextra = ["codename"]\n')
            # Upstream rewrote an existing test (not additive) and ships a word the leak scan flags.
            (repo / "tests" / "test_old.py").write_text("def test_a():\n    assert 1\n")
            (repo / "NOTES.md").write_text("codename upstream notes\n")
            commit(repo, "upstream")
            tip = git(repo, "rev-parse", "HEAD")
            code, _, report = gate(repo)
            self.assertEqual(code, 1, report)
            self.assertIn(ADD_ONLY, report)
            code, out, report = gate(repo, "--upstream", tip)
            self.assertEqual(code, 0, report + out)
            self.assertIn("- leak-scan: PASS", report)
            # The worker edits the same test and adds its own flagged word: both are caught.
            (repo / "tests" / "test_old.py").write_text("def test_a():\n    assert 2\n")
            commit(repo)
            code, _, report = gate(repo, "--upstream", tip)
            self.assertEqual(code, 1, report)
            self.assertIn(ADD_ONLY, report)
            self.assertIn("+    assert 2", report)
            # An unknown ref fails closed instead of silently exempting nothing.
            code, _, report = gate(repo, "--upstream", "0" * 40)
            self.assertEqual(code, 1, report)
            self.assertIn("- protected-paths: FAIL\n", report)
            git(repo, "reset", "-q", "--hard", tip)
            (repo / "worker.md").write_text("codename\n")
            commit(repo)
            code, _, report = gate(repo, "--upstream", tip)
            self.assertEqual(code, 1, report)
            self.assertIn("worker.md:1: [codename]", report)
            self.assertNotIn("NOTES.md", report)

    def test_upstream_tip_does_not_exempt_fork_only_files(self) -> None:
        """#151 round 2: a path upstream never changed is the fork's. Matching the tip
        (both absent, or reset to upstream's version) does not make a worker edit upstream's."""
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d))
            root = git(repo, "rev-parse", "HEAD")
            (repo / "tests" / "test_fork.py").write_text("def test_fork():\n    assert True\n")
            (repo / "tests" / "test_old.py").write_text("def test_a():\n    assert True\n# fork line\n")
            commit(repo, "fork")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(repo, "checkout", "-q", root)
            (repo / "NOTES.md").write_text("upstream\n")
            commit(repo, "upstream")
            tip = git(repo, "rev-parse", "HEAD")
            git(repo, "checkout", "-q", "main")
            git(repo, "merge", "-q", "--no-ff", "-m", "sync", tip)
            code, _, report = gate(repo, "--upstream", tip)
            self.assertEqual(code, 0, report)
            git(repo, "rm", "-q", "tests/test_fork.py")
            git(repo, "checkout", "-q", tip, "--", "tests/test_old.py")
            git(repo, "commit", "-q", "-m", "worker drops fork tests")
            code, _, report = gate(repo, "--upstream", tip)
            self.assertEqual(code, 1, report)
            self.assertIn(ADD_ONLY, report)
            self.assertIn("--- a/tests/test_fork.py", report)
            self.assertIn("-# fork line", report)


class GateOutputEncodingTest(unittest.TestCase):
    def test_configured_check_replaces_non_utf8_output(self) -> None:
        toml = TOML + (
            "\n[[gate.check]]\n"
            'name = "bytes"\n'
            f'run = ["{sys.executable}", "-c", '
            '"import os; os.write(1, bytes([255])); print(\'done\')"]\n'
            "exclusive = false\n"
        )
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d), toml)
            code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
            self.assertEqual(code, 0, report + out)
            self.assertIn("- bytes: PASS", report)

    def test_failed_check_replaces_non_utf8_output(self) -> None:
        toml = TOML + (
            "\n[[gate.check]]\n"
            'name = "bytes"\n'
            f'run = ["{sys.executable}", "-c", '
            '"import os; os.write(2, bytes([255, 254]) + b\' failed\\\\n\'); raise SystemExit(7)"]\n'
            "exclusive = false\n"
        )
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d), toml)
            code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
            self.assertEqual(code, 1, report + out)
            self.assertIn("- bytes: FAIL", report)
            self.assertIn("\ufffd\ufffd failed", report)

    def test_timeout_replaces_non_utf8_output(self) -> None:
        from unittest import mock

        from factory import gate as gate_module

        command = [
            sys.executable,
            "-c",
            "import os, time; os.write(1, bytes([255])); time.sleep(30)",
        ]
        with mock.patch.object(gate_module, "CHECK_TIMEOUT", 2):
            result = gate_module.timed(command)
        self.assertEqual(result.returncode, 124)
        self.assertIn("\ufffd", result.stdout)
        self.assertIn("check timed out", result.stdout)

    def test_leak_scan_finds_pattern_beside_non_utf8_filename(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = repo_with_test(Path(d), TOML + '\n[leak_scan]\nextra = ["codename"]\n')
            git(repo, "config", "core.quotePath", "false")
            descriptor = os.open(
                os.path.join(os.fsencode(repo), b"\xff-leak.txt"),
                os.O_WRONLY | os.O_CREAT,
                0o600,
            )
            os.write(descriptor, b"codename\n")
            os.close(descriptor)
            commit(repo)

            code, out, report = gate(repo, "--skip", "conflict-markers")

            self.assertEqual(code, 1, report + out)
            self.assertIn("- leak-scan: FAIL", report)
            self.assertIn("\ufffd-leak.txt:1: [codename] codename", report)



class FailedTestEvidenceTest(unittest.TestCase):
    def test_failed_unittest_and_pytest_ids_are_journaled(self) -> None:
        import json

        output = (
            "print('FAIL: test_port "
            "(tests.test_status.StatusTest.test_port)'); "
            "print('FAILED tests/test_cli.py::CliTest::test_help - assertion'); "
            "raise SystemExit(1)"
        )
        toml = TOML + (
            "\n[[gate.check]]\n"
            'name = "tests"\n'
            f"run = [{json.dumps(sys.executable)}, \"-c\", {json.dumps(output)}]\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            repo = repo_with_test(Path(directory), toml)

            code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")

            self.assertEqual(code, 1, report + out)
            rows = [
                json.loads(line)
                for line in (repo / ".factory" / "events.jsonl").read_text().splitlines()
            ]
            [result] = [
                row for row in rows
                if row.get("stage") == "gate-check"
                and row.get("kind") == "result"
                and row.get("check") == "tests"
            ]
            self.assertEqual(result["failed_tests"], [
                "tests.test_status.StatusTest.test_port",
                "tests/test_cli.py::CliTest::test_help",
            ])

    def test_parses_unittest_subtest_failure_id(self) -> None:
        from factory import gate as factory_gate

        output = """FAIL: test_x (mod.C.test_x) (i=1)
ERROR: test_y (mod.C.test_y) (name='a.b')
FAIL: test_z (mod.C.test_z) (a=1, b=2)
"""
        self.assertEqual(factory_gate.failed_test_ids(output), [
            "mod.C.test_x",
            "mod.C.test_y",
            "mod.C.test_z",
        ])

    def test_parses_cargo_libtest_failure_id(self) -> None:
        from factory import gate as factory_gate

        output = """running 1 test
---- comfyui::tests::status_reports_stopped_when_saved_comfyui_pid_is_gone stdout ----
thread 'comfyui::tests::status_reports_stopped_when_saved_comfyui_pid_is_gone' panicked

failures:
    comfyui::tests::status_reports_stopped_when_saved_comfyui_pid_is_gone

test result: FAILED. 0 passed; 1 failed
"""
        self.assertEqual(factory_gate.failed_test_ids(output), [
            "comfyui::tests::status_reports_stopped_when_saved_comfyui_pid_is_gone",
        ])


class GateTempdirTest(unittest.TestCase):
    def test_configured_check_tmpdir_is_removed_after_exit_and_timeout(self) -> None:
        import json

        cases = (("pass", 0, 0, 0), ("fail", 7, 0, 1), ("timeout", 0, 5, 1))
        for name, exit_code, delay, expected in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                marker = root / "tmpdir"
                script = (
                    "import os, time; from pathlib import Path; "
                    "tmp = Path(os.environ['TMPDIR']); "
                    f"Path({str(marker)!r}).write_text(str(tmp)); "
                    "(tmp / 'leak').mkdir(); (tmp / 'leak' / 'file').write_text('x'); "
                    f"time.sleep({delay}); raise SystemExit({exit_code})"
                )
                toml = TOML + (
                    "\n[[gate.check]]\n"
                    'name = "tempdir"\n'
                    f"run = [{json.dumps(sys.executable)}, \"-c\", {json.dumps(script)}]\n"
                )
                repo = repo_with_test(root, toml)

                code, out, report = gate(
                    repo, "--check-timeout", "1", "--skip", "conflict-markers,leak-scan",
                )

                self.assertEqual(code, expected, report + out)
                self.assertFalse(Path(marker.read_text()).exists())

if __name__ == "__main__":
    unittest.main()


class StorageDiagnosticsTest(unittest.TestCase):
    def test_gate_distinguishes_storage_diagnostics_from_expected_warning_output(self) -> None:
        import json

        cases = [
            ("OSError: [Errno 28] No space left on device", 1, 75),
            ("E       OSError: [Errno 28] No space left on device", 1, 75),
            ("error: cannot write cache: No space left on device (os error 28)", 1, 75),
            ("warning: expected ENOSPC while testing the full-disk handler", 0, 0),
            ("OSError: [Errno 28] No space left on device", 0, 0),
            (("AssertionError: expected OSError: [Errno 28] No space left on device\n"
              "FAILED (failures=1)"), 1, 1),
            (("E       OSError: [Errno 28] No space left on device\n"
              "FAILED tests/test_product.py::test_failure - AssertionError\n"
              "1 failed in 0.01s"), 1, 1),
        ]
        for output, status, expected in cases:
            with self.subTest(output=output, status=status), tempfile.TemporaryDirectory() as d:
                command = [sys.executable, "-c", f"print({output!r}); raise SystemExit({status})"]
                toml = TOML + (
                    '\n[[gate.check]]\nname = "test"\nrun = ' + json.dumps(command) + "\n"
                )
                repo = repo_with_test(Path(d), toml)
                code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
                self.assertEqual(code, expected, report + out)
                if expected == 75:
                    self.assertIn("- test: INFRA (runner_storage_low)", report)
                    self.assertNotIn("- test: FAIL", report)
                else:
                    self.assertNotIn("INFRA", report)


class CompletedStorageErrorTest(unittest.TestCase):
    def test_completed_storage_error_is_infrastructure_not_product_failure(self) -> None:
        import json

        for assertion in (False, True):
            with self.subTest(assertion=assertion), tempfile.TemporaryDirectory() as directory:
                source = (
                    "import unittest\n"
                    "class DiskTest(unittest.TestCase):\n"
                    "    def test_disk(self):\n"
                    "        raise OSError(28, 'No space left on device')\n"
                    "    def test_assertion(self):\n"
                    "        self.fail('expected OSError: [Errno 28] No space left on device')\n"
                    "unittest.main()\n"
                )
                if assertion:
                    source = source.replace("raise OSError(28, 'No space left on device')", "pass")
                command = [sys.executable, "-c", source]
                repo = repo_with_test(Path(directory), TOML + (
                    '\n[[gate.check]]\nname = "test"\nrun = ' + json.dumps(command) + "\n"
                ))
                code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
                self.assertEqual(code, 1 if assertion else 75, report + out)
                self.assertIn("- test: FAIL" if assertion else "- test: INFRA (runner_storage_low)", report)

    def test_pytest_storage_error_is_not_hidden_by_an_assertion_in_another_test(self) -> None:
        from factory.gate import storage_diagnostic

        output = (
            "________________ test_assertion ________________\n"
            "E       OSError: [Errno 28] No space left on device\n"
            "E       AssertionError: wrong product output\n"
            "tests/test_product.py:10: AssertionError\n"
            "________________ test_disk ________________\n"
            "E       OSError: [Errno 28] No space left on device\n"
            "tests/test_product.py:20: OSError\n"
            "================ short test summary info ================\n"
            "FAILED tests/test_product.py::test_assertion - AssertionError: wrong product output\n"
            "FAILED tests/test_product.py::test_disk - OSError: [Errno 28] No space left on device\n"
            "2 failed in 0.01s\n"
        )
        self.assertTrue(storage_diagnostic(output))


class QuotedStorageDiagnosticTest(unittest.TestCase):
    def test_lint_source_quotes_remain_product_failures(self) -> None:
        import json

        for diagnostic in (
            "366 |     (\"OSError: [Errno 28] No space left on device\", 1, 75),",
            " 42 |     raise RuntimeError('No space left on device')",
            " 43 |     message = 'fatal: cannot write: No space left on device'",
            '    ("OSError: [Errno 28] No space left on device", 1, 75),',
        ):
            with self.subTest(diagnostic=diagnostic), tempfile.TemporaryDirectory() as directory:
                output = f"ISC004 Unparenthesized implicit string concatenation\n{diagnostic}\nFound 1 error."
                command = [sys.executable, "-c", f"print({output!r}); raise SystemExit(1)"]
                repo = repo_with_test(Path(directory), TOML + (
                    '\n[[gate.check]]\nname = "ruff"\nrun = ' + json.dumps(command) + "\n"
                ))
                code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
                self.assertEqual(code, 1, report + out)
                self.assertIn("- ruff: FAIL", report)
                self.assertNotIn("INFRA", report)

    def test_expected_repro_still_detects_exhausted_bytes_or_inodes(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from factory import gate as gate_module

        available = SimpleNamespace(f_bavail=100, f_files=100, f_favail=100)
        for disk in (
            SimpleNamespace(f_bavail=0, f_files=100, f_favail=100),
            SimpleNamespace(f_bavail=100, f_files=100, f_favail=0),
        ):
            for filesystems in ((disk, available), (available, disk)):
                with self.subTest(filesystems=filesystems), \
                        mock.patch.object(gate_module.os, "statvfs", side_effect=filesystems), \
                        self.assertRaises(gate_module.RunnerStorageLow):
                    gate_module.timed(
                        [sys.executable, "-c", "raise OSError(28, 'No space left on device')"],
                        expected_failure=True,
                    )


def nested_storage_report(*, genuine_error: bool = False) -> str:
    """Actual unittest output with a complete inner report in an assertion."""
    source = (
        "import io, unittest\n"
        "class Inner(unittest.TestCase):\n"
        "    def test_disk(self):\n"
        "        raise OSError(28, 'No space left on device')\n"
        "stream = io.StringIO()\n"
        "unittest.TextTestRunner(stream=stream).run(unittest.defaultTestLoader.loadTestsFromTestCase(Inner))\n"
        "del Inner\n"
        "class Outer(unittest.TestCase):\n"
        "    def test_assertion(self):\n"
        "        self.fail('# Gate report\\n```\\n' + stream.getvalue() + '```')\n"
        "    def test_disk(self):\n"
        + ("        raise OSError(28, 'No space left on device')\n" if genuine_error else "        pass\n")
        + "unittest.main()\n"
    )
    return subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, check=False,
    ).stderr


class NestedStorageReportTest(unittest.TestCase):
    def test_nested_storage_report_is_product_failure_without_hiding_real_error(self) -> None:
        import json

        for genuine_error in (False, True):
            with self.subTest(genuine_error=genuine_error), tempfile.TemporaryDirectory() as directory:
                output = nested_storage_report(genuine_error=genuine_error)
                command = [sys.executable, "-c", f"print({output!r}); raise SystemExit(1)"]
                repo = repo_with_test(Path(directory), TOML + (
                    '\n[[gate.check]]\nname = "test"\nrun = ' + json.dumps(command) + "\n"
                ))
                code, out, report = gate(repo, "--skip", "conflict-markers,leak-scan")
                self.assertEqual(code, 75 if genuine_error else 1, report + out)
                self.assertIn(
                    "- test: INFRA (runner_storage_low)" if genuine_error else "- test: FAIL", report,
                )
