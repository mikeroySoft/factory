"""Revision-bound focused test evidence in the gate's public report."""
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_gate import TOML, gate, git, repo_with_test


class FocusedGateTest(unittest.TestCase):
    def make_repo(self, directory, name=None, command=None):
        toml = TOML
        if name:
            toml += '\n[[gate.check]]\nname = ' + json.dumps(name)
            toml += '\nrun = ' + json.dumps(command) + '\n'
        repo = repo_with_test(Path(directory), toml)
        (repo / 'tests' / 'test_focus.py').write_text(
            'import unittest\nclass Focus(unittest.TestCase):\n'
            '    def test_value(self):\n        self.assertEqual(2 + 2, 4)\n'
        )
        git(repo, 'add', 'tests/test_focus.py')
        git(repo, 'commit', '-qm', 'focused fixture')
        return repo, git(repo, 'rev-parse', 'HEAD')

    def focused(self, report):
        return [line for line in report.splitlines() if line.startswith('Focused test:')]

    def test_explicit_command_result_and_revision(self):
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as directory:
                repo, head = self.make_repo(directory)
                command = shlex.join([sys.executable, '-c',
                    f"print('Ran 7 tests in 0.001s'); raise SystemExit({exit_code})"])
                code, output, report = gate(repo, '--focused-command', command)
                self.assertEqual(code, exit_code, output + report)
                [line] = self.focused(report)
                for text in (json.dumps(command), 'PASS' if not exit_code else 'FAIL',
                             'Ran 7 tests', f'exit={exit_code}', head, 'gate-run'):
                    self.assertIn(text, line)
                self.assertNotIn('STALE', line)

    def test_custom_runner_counts_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, '-c', "print('custom runner')"]
            repo, head = self.make_repo(directory, 'focused', command)
            code, output, report = gate(repo)
            self.assertEqual(code, 0, output + report)
            [line] = self.focused(report)
            for text in (json.dumps(shlex.join(command)), 'PASS', 'counts unavailable', head):
                self.assertIn(text, line)

    def test_non_test_checks_do_not_suppress_none(self):
        for name in ('ruff', 'mutation-equivalents'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                repo, _ = self.make_repo(directory, name, [sys.executable, '-c', "print('7 passed')"])
                code, output, report = gate(repo)
                self.assertEqual(code, 0, output + report)
                self.assertEqual(self.focused(report), [])
                self.assertIn('Focused tests: none recorded', report.splitlines())

    def test_configured_test_runner_is_captured(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']
            repo, head = self.make_repo(directory, 'unit', command)
            code, output, report = gate(repo)
            self.assertEqual(code, 0, output + report)
            [line] = self.focused(report)
            for text in ('Ran 1 test', head, 'gate-run', 'PASS'):
                self.assertIn(text, line)

    def test_full_suite_is_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']
            repo, head = self.make_repo(directory, 'test', command)
            code, output, report = gate(repo)
            self.assertEqual(code, 0, output + report)
            [line] = [line for line in report.splitlines() if line.startswith('Full suite:')]
            self.assertIn(head, line)
            self.assertEqual(self.focused(report), [])
            self.assertIn('Focused tests: none recorded', report.splitlines())

    def test_worker_evidence_current_first_and_stale_flagged(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, head = self.make_repo(directory)
            path = repo / '.factory' / 'focused-tests.jsonl'
            path.parent.mkdir(exist_ok=True)
            def receipt(command, sha):
                return json.dumps({'command': command, 'head': sha, 'end_head': sha,
                                   'result': 'PASS', 'counts': '7 passed', 'exit': 0}) + '\n'
            path.write_text(receipt('current-worker-test', head)
                            + receipt('old-worker-test', 'a' * 40) * 100)
            code, output, report = gate(repo)
            self.assertEqual(code, 0, output + report)
            lines = self.focused(report)
            self.assertIn('current-worker-test', lines[0])
            self.assertIn('worker-recorded / unverified', lines[0])
            self.assertNotIn('STALE', lines[0])
            self.assertTrue(any('STALE' in line and 'old-worker-test' in line for line in lines))
            self.assertLess(len(lines), 10)

    def test_gate_run_receipt_survives_unwritable_storage(self):
        import fcntl
        with tempfile.TemporaryDirectory() as directory:
            repo, head = self.make_repo(directory)
            path = repo / '.factory' / 'focused-tests.jsonl'
            path.parent.mkdir(exist_ok=True)
            with path.open('w') as locked:
                fcntl.flock(locked, fcntl.LOCK_SH | fcntl.LOCK_NB)
                code, output, report = gate(repo, '--focused-command', 'printf "2 passed\\n"')
            self.assertEqual(code, 0, output + report)
            [line] = self.focused(report)
            for text in ('gate-run', '2 passed', head):
                self.assertIn(text, line)
            self.assertEqual(path.read_text(), '')

    def test_timeout_and_missing_executable_have_receipts(self):
        for command, status in (([sys.executable, '-c', 'import time; time.sleep(60)'], 124),
                                (['/nonexistent/factory-focused-runner'], 127)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                repo, head = self.make_repo(directory, 'focused', command)
                code, output, report = gate(repo, '--check-timeout', '1')
                self.assertEqual(code, 1, output + report)
                [line] = self.focused(report)
                for text in ('FAIL', f'exit={status}', 'counts unavailable', head):
                    self.assertIn(text, line)

    def test_no_focused_command_on_early_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, _ = self.make_repo(directory)
            (repo / '.factory.toml').write_text(TOML + '# changed\n')
            git(repo, 'add', '.factory.toml')
            git(repo, 'commit', '-qm', 'protected change')
            code, output, report = gate(repo)
            self.assertEqual(code, 1, output + report)
            self.assertIn('Focused tests: none recorded', report.splitlines())

    def test_revision_change_during_command_is_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, start = self.make_repo(directory)
            command = 'git -c commit.gpgsign=false commit --allow-empty -qm changed; printf "3 passed\\n"'
            code, output, report = gate(repo, '--focused-command', command)
            self.assertEqual(code, 0, output + report)
            [line] = self.focused(report)
            for text in ('STALE', start, git(repo, 'rev-parse', 'HEAD'), '3 passed'):
                self.assertIn(text, line)

    def test_persisted_gate_receipt_is_unverified_on_next_invocation(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, head = self.make_repo(directory)
            code, output, report = gate(repo, '--focused-command', 'printf "3 passed\\n"')
            self.assertEqual(code, 0, output + report)
            self.assertIn('gate-run', self.focused(report)[0])
            code, output, report = gate(repo)
            self.assertEqual(code, 0, output + report)
            [line] = self.focused(report)
            self.assertIn('worker-recorded / unverified', line)
            self.assertIn(head, line)

    def test_linter_test_named_operands_are_not_test_commands(self):
        from factory.focused import kind
        for command in (
            ['ruff', 'check', 'pytest'],
            ['validator', '-m', 'unittest'],
            ['uv', 'run', '--frozen', 'ruff', 'check', 'ctest'],
        ):
            with self.subTest(command=command):
                self.assertIsNone(kind('lint', command))

    def test_head_movement_keeps_all_invocation_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            repo, start = self.make_repo(directory)
            move = 'git -c commit.gpgsign=false commit --allow-empty -qm changed'
            commands = [move] + [f'printf "{count} passed\\n"' for count in range(1, 6)]
            args = [arg for command in commands for arg in ('--focused-command', command)]
            code, output, report = gate(repo, *args)
            self.assertEqual(code, 0, output + report)
            end = git(repo, 'rev-parse', 'HEAD')
            lines = self.focused(report)
            for command in commands:
                [line] = [line for line in lines if f'command={json.dumps(command)} ' in line]
                for text in ('gate-run', 'PASS', 'exit=0', 'STALE', end):
                    self.assertIn(text, line)
            self.assertIn(start, lines[0])
            self.assertIn('5 passed', lines[-1])
