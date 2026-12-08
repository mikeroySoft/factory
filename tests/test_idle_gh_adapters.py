from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, pass_profile, release, stats, triage


class IdleGhAdaptersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root=self.root, repo="fixture/adapters")
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(self.root), lifecycle.CONTEXT_ENV: "", "PYTHONIOENCODING": "utf-8",
        }))
        self.enterContext(mock.patch.object(stats, "REPOSITORY", self.cfg.repo))
        self.enterContext(mock.patch.object(triage, "cfg", self.cfg, create=True))
        self.addCleanup(pass_profile.take_last)

    def executable(self, body: str, name: str = "gh") -> Path:
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
        path.chmod(0o755)
        return path

    def assert_gh_count(self, expected: int) -> None:
        self.assertEqual(pass_profile.take_last()["gh"]["count"], expected)

    def test_dispatch_profiles_only_the_exact_gh_basename(self) -> None:
        for name, count in (("gg", 0), (b"gh".decode(), 1), ("gi", 0)):
            with self.subTest(name=name):
                executable = self.executable("print('café')\n", name)
                with pass_profile.stage("dispatch", detailed=True, emit=False):
                    result = dispatch.run([str(executable)])
                self.assertEqual(result.stdout, "café\n")
                self.assertEqual(result.returncode, 0)
                self.assert_gh_count(count)

    def test_dispatch_empty_command_reaches_the_command_backend_unprofiled(self) -> None:
        # The backend owns invalid-command errors; gh detection must not index an empty argv.
        failure = ValueError("empty command rejected by backend")
        with (
            mock.patch.object(dispatch, "_run", side_effect=failure) as backend,
            pass_profile.stage("dispatch", detailed=True, emit=False),
            self.assertRaises(ValueError) as raised,
        ):
            dispatch.run([])
        self.assertIs(raised.exception, failure)
        self.assertEqual(backend.call_args.args[0], [])
        self.assert_gh_count(0)

    def test_stats_api_and_issue_queries_use_their_supported_repo_selection(self) -> None:
        self.executable('''
            import sys
            if sys.argv[1:] == ['api', 'repos/fixture/adapters/issues/7']:
                print('{"number": 7, "title": "café"}')
            elif sys.argv[1:] == ['issue', 'list', '--repo', 'fixture/adapters']:
                print('[{"number": 8, "title": "résumé"}]')
            else:
                sys.stderr.write('unsupported gh command\\n')
                raise SystemExit(64)
        ''')
        with pass_profile.stage("stats", detailed=True, emit=False):
            issue = stats.gh(b"api".decode(), "repos/fixture/adapters/issues/7")
            issues = stats.gh("issue", "list")
        self.assertEqual(issue, {"number": 7, "title": "café"})
        self.assertEqual(issues, [{"number": 8, "title": "résumé"}])
        self.assert_gh_count(2)

    def test_stats_global_flags_still_select_the_configured_repository(self) -> None:
        self.executable('''
            import json, sys
            args = sys.argv[1:]
            repositories = [args[index + 1] for index, arg in enumerate(args)
                            if arg in ('-R', '--repo')]
            # gh uses the last repository flag; stats must retain its configured scope.
            number = 8 if repositories[-1] == 'fixture/adapters' else 99
            print(json.dumps([{'number': number}]))
        ''')
        with pass_profile.stage("stats", detailed=True, emit=False):
            result = stats.gh("-R", "outside/repo", "issue", "list", "--json", "number")
        self.assertEqual(result, [{"number": 8}])
        self.assert_gh_count(1)

    def test_stats_failure_reports_text_and_preserves_exit_status(self) -> None:
        self.executable('''
            import sys
            print('{"number": 7}')
            sys.stderr.write('  accès refusé  \\n')
            raise SystemExit(7)
        ''')
        error = io.StringIO()
        with (
            contextlib.redirect_stderr(error),
            pass_profile.stage("stats", detailed=True, emit=False),
            self.assertRaises(SystemExit) as raised,
        ):
            stats.gh("issue", "view", "7")
        self.assertEqual(raised.exception.code, 7)
        self.assertEqual(error.getvalue(), "accès refusé\n")
        self.assert_gh_count(1)

    def test_stats_failure_without_stderr_has_a_readable_diagnostic(self) -> None:
        self.executable("raise SystemExit(3)\n")
        error = io.StringIO()
        with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as raised:
            stats.gh("api", "repos/fixture/adapters")
        self.assertEqual(raised.exception.code, 3)
        self.assertEqual(error.getvalue(), "gh command failed\n")

    def test_release_api_decodes_json_and_accepts_an_empty_response(self) -> None:
        self.executable('''
            import sys
            if sys.argv[1:] == ['api', '-X', 'POST', 'repos/fixture/adapters/releases']:
                print('{"id": 12, "name": "café"}')
            elif sys.argv[1:] == ['api', 'repos/fixture/adapters/empty']:
                print('  ')
            else:
                sys.stderr.write('unsupported gh command\\n')
                raise SystemExit(64)
        ''')
        with pass_profile.stage("release", detailed=True, emit=False):
            result = release._gh(self.cfg, "repos/fixture/adapters/releases", "-X", "POST")
            empty = release._gh(self.cfg, "repos/fixture/adapters/empty")
        self.assertEqual(result, {"id": 12, "name": "café"})
        self.assertIsNone(empty)
        self.assert_gh_count(2)

    def test_release_api_failure_uses_text_stderr_or_endpoint_diagnostic(self) -> None:
        self.executable('''
            import sys
            print('{"id": 12}')
            if sys.argv[-1].endswith('/denied'):
                sys.stderr.write('  accès refusé  \\n')
            raise SystemExit(9)
        ''')
        for endpoint, message in (
            ("repos/fixture/adapters/denied", "accès refusé"),
            ("repos/fixture/adapters/missing", "gh api repos/fixture/adapters/missing failed"),
        ):
            with self.subTest(endpoint=endpoint):
                with (
                    pass_profile.stage("release", detailed=True, emit=False),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    release._gh(self.cfg, endpoint)
                self.assertEqual(str(raised.exception), message)
                self.assert_gh_count(1)

    def test_release_command_sends_text_notes_and_captures_both_streams(self) -> None:
        self.executable('''
            import sys
            if sys.argv[1:] != ['release', 'create', 'v1.2.3', '--repo', 'fixture/adapters']:
                raise SystemExit(64)
            if sys.stdin.read() != '## café\\n\\nReleased résumé.\\n':
                raise SystemExit(65)
            print('https://example.invalid/releases/v1.2.3')
            sys.stderr.write('créé\\n')
        ''')
        with pass_profile.stage("release", detailed=True, emit=False):
            result = release._gh_release(
                self.cfg, "create", "v1.2.3", notes="## café\n\nReleased résumé.\n",
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "https://example.invalid/releases/v1.2.3\n")
        self.assertEqual(result.stderr, "créé\n")
        self.assert_gh_count(1)

    def test_release_command_returns_nonzero_status_without_raising(self) -> None:
        self.executable('''
            import sys
            print('release absent')
            sys.stderr.write('introuvable\\n')
            raise SystemExit(4)
        ''')
        with pass_profile.stage("release", detailed=True, emit=False):
            result = release._gh_release(self.cfg, "view", "v1.2.3")
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout, "release absent\n")
        self.assertEqual(result.stderr, "introuvable\n")
        self.assert_gh_count(1)

    def test_triage_returns_text_with_and_without_execution(self) -> None:
        self.executable('''
            import sys
            if sys.argv[1:] != ['issue', 'view', '7', '--repo', 'fixture/adapters']:
                raise SystemExit(64)
            print('café: ready')
        ''')
        for tracked in (False, True):
            with self.subTest(execution=tracked):
                scope = lifecycle.scope(self.events, "triage") if tracked else contextlib.nullcontext()
                with scope as execution, pass_profile.stage("triage", detailed=True, emit=False):
                    result = triage.gh("issue", "view", "7", execution=execution)
                self.assertEqual(result, "café: ready\n")
                self.assert_gh_count(1)
        rows = lifecycle.read_events(self.events)
        started = next(row for row in rows if row.get("kind") == "child_start")
        ended = next(row for row in rows if row.get("kind") == "child_exit")
        self.assertEqual(started["child_process"]["pid"], ended["child_process"]["pid"])
        self.assertEqual(next(row for row in rows if row.get("kind") == "result")["returncode"], 0)
        self.assertEqual(rows[-1]["outcome"], "completed")

    def test_triage_failure_reports_text_with_and_without_execution(self) -> None:
        self.executable('''
            import sys
            sys.stderr.write('  accès refusé  \\n')
            raise SystemExit(5)
        ''')
        for tracked in (False, True):
            with self.subTest(execution=tracked):
                scope = lifecycle.scope(self.events, "triage") if tracked else contextlib.nullcontext()
                error = io.StringIO()
                with scope as execution, contextlib.redirect_stderr(error):
                    with (
                        pass_profile.stage("triage", detailed=True, emit=False),
                        self.assertRaises(SystemExit) as raised,
                    ):
                        triage.gh("issue", "view", "7", execution=execution)
                    self.assertEqual(raised.exception.code, 1)
                    if tracked:
                        self.assertEqual(execution.outcome, "unknown")
                        self.assertEqual(execution.reason, "github_command_failed")
                self.assertEqual(error.getvalue(), "gh issue view 7 failed: accès refusé\n")
                self.assert_gh_count(1)
        rows = lifecycle.read_events(self.events)
        self.assertEqual(next(row for row in rows if row.get("kind") == "result")["returncode"], 5)
        self.assertEqual(rows[-1]["reason"], "github_command_failed")

    def test_triage_baseexception_kills_reaps_unregisters_and_reraises(self) -> None:
        interruption = KeyboardInterrupt("interrupted gh read")
        proc = mock.MagicMock(pid=123456789, returncode=None)
        proc.__enter__.return_value = proc
        proc.communicate.side_effect = interruption
        proc.poll.side_effect = lambda: proc.returncode

        def reaped():
            proc.returncode = -9
            return proc.returncode

        proc.wait.side_effect = reaped
        with (
            lifecycle.scope(self.events, "triage"),
            mock.patch.object(triage.subprocess, "Popen", return_value=proc),
            pass_profile.stage("triage", detailed=True, emit=False),
            self.assertRaises(KeyboardInterrupt) as raised,
        ):
            triage.gh("issue", "view", "7", execution=lifecycle.current())
        self.assertIs(raised.exception, interruption)
        self.assertLess(proc.mock_calls.index(mock.call.kill()), proc.mock_calls.index(mock.call.wait()))
        self.assert_gh_count(1)
        rows = lifecycle.read_events(self.events)
        exited = [row for row in rows if row.get("kind") == "child_exit"]
        self.assertEqual([row["child_process"]["pid"] for row in exited], [proc.pid])
        self.assertNotIn("evidence", rows[-1])
        self.assertFalse(any(row.get("kind") == "result" for row in rows))


if __name__ == "__main__":
    unittest.main()
