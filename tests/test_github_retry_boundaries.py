"""Boundary coverage for bounded GitHub reads and contained handoff failures."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, handoff, lifecycle


class GithubRetryBoundaries(unittest.TestCase):
    def setUp(self) -> None:
        self.sleep = self.enterContext(mock.patch.object(dispatch.time, "sleep"))

    def attempts(self, cmd: list[str]) -> int:
        def launch(actual, cwd, checked, stdout, stderr, env, timeout):
            result = subprocess.CompletedProcess(actual, 1, "", "HTTP 503")
            if checked:
                result.check_returncode()
            return result

        with mock.patch.object(dispatch, "_run", side_effect=launch) as run:
            with dispatch.retry_github_reads(), self.assertRaises(subprocess.CalledProcessError):
                dispatch.run(cmd)
            return run.call_count

    def test_safe_rest_and_graphql_reads_retry(self) -> None:
        commands = [
            ["gh", "pr", "view", "7"],
            ["gh", "api", "repos/acme/widgets"],
            ["".join(("g", "h")), "".join(("a", "pi")), "repos/acme/widgets"],  # noqa: FLY002 — non-interned argv
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "-f", "page=1"],
            ["gh", "api", "repos/acme/widgets", "--method", "get", "-F", "page=1"],
            ["gh", "api", "repos/acme/widgets", "--method", "GET", "--field", "page=1"],
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "--raw-field=value=1"],
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "--field=value=1"],
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "--raw-field", "value=1"],
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "-fname=value"],
            ["gh", "api", "repos/acme/widgets", "-X", "GET", "-Fname=value"],
            ["gh", "api", "graphql", "-f", "query=query Viewer { viewer { login } }"],
            ["gh", "api", "graphql", "--field", "query={ viewer { login } }"],
        ]
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.sleep.reset_mock()
                self.assertEqual(self.attempts(cmd), 3)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_mutations_and_non_gh_commands_never_retry(self) -> None:
        commands = [
            ["gh", "api", "repos/acme/widgets", "-f", "name=value"],
            ["gh", "api", "repos/acme/widgets", "-F", "name=value"],
            ["gh", "api", "repos/acme/widgets", "--field", "name=value"],
            ["gh", "api", "repos/acme/widgets", "--raw-field", "name=value"],
            ["gh", "api", "repos/acme/widgets", "--field=name=value"],
            ["gh", "api", "repos/acme/widgets", "--raw-field=name=value"],
            ["gh", "api", "repos/acme/widgets", "-fname=value"],
            ["gh", "api", "repos/acme/widgets", "-Fname=value"],
            ["gh", "api", "repos/acme/widgets", "--method", "POST"],
            ["gh", "api", "repos/acme/widgets", "-X", "DELETE"],
            ["gh", "api", "repos/acme/widgets", "--method=POST"],
            ["gh", "api", "repos/acme/widgets", "-XDELETE"],
            ["gh", "api", "repos/acme/widgets", "--input", "body.json"],
            ["gh", "api", "repos/acme/widgets", "--input=body.json"],
            ["gh", "api", "graphql", "-f", "query=query A { viewer { login } }", "-f", "query=query B { viewer { id } }"],
            ["gh", "api", "graphql", "-f", "query=mutation { addComment(input: {}) { clientMutationId } }"],
            ["gh", "issue", "comment", "7"],
            ["git", "pr", "view", "7"],
            ["not-gh", "api", "repos/acme/widgets"],
            ["echo", "api", "repos/acme/widgets"],
            ["gh"],
            ["gh", "api"],
        ]
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.sleep.reset_mock()
                self.assertEqual(self.attempts(cmd), 1)
                self.sleep.assert_not_called()

    def test_unknown_gh_commands_before_api_are_not_reads(self) -> None:
        self.assertEqual(self.attempts(["gh", "alias", "list"]), 1)
        self.sleep.assert_not_called()

    def test_graphql_detection_uses_argv_value_and_requires_one_query(self) -> None:
        graphql = "".join(("graph", "ql"))  # noqa: FLY002 — non-interned argv
        self.assertEqual(
            self.attempts(["gh", "api", graphql, "-f", "query={ viewer { login } }"]),
            3,
        )
        self.sleep.reset_mock()
        self.assertEqual(self.attempts(["gh", "api", graphql, "--paginate"]), 1)
        self.sleep.assert_not_called()

    def test_joined_field_before_api_endpoint_is_not_a_read(self) -> None:
        commands = [
            ["gh", "api", "--field=page=1", "repos/acme/widgets/issues"],
            ["gh", "api", "--raw-field=path=repos/acme/widgets/7", "repos/acme/widgets"],
        ]
        for cmd in commands:
            with self.subTest(cmd=cmd):
                self.sleep.reset_mock()
                self.assertEqual(self.attempts(cmd), 1)
                self.sleep.assert_not_called()

    def test_graphql_document_with_query_and_mutation_is_not_replayed(self) -> None:
        document = (
            "query Read { viewer { login } } "
            "mutation Write { addComment(input: {}) { clientMutationId } }"
        )
        self.assertEqual(self.attempts(["gh", "api", "graphql", "-f", f"query={document}"]), 1)
        self.sleep.assert_not_called()

    def test_run_honors_unchecked_results_with_realistic_runner_semantics(self) -> None:
        cmd = ["gh", "api", "repos/acme/widgets"]

        def launch(result):
            def run(actual, cwd, checked, stdout, stderr, env, timeout):
                if checked:
                    result.check_returncode()
                return result
            return run

        forbidden = subprocess.CompletedProcess(cmd, 1, "", "HTTP 403")
        with mock.patch.object(dispatch, "_run", side_effect=launch(forbidden)) as run:
            with dispatch.retry_github_reads():
                self.assertIs(dispatch.run(cmd, check=False), forbidden)
            run.assert_called_once()
        self.sleep.assert_not_called()

        with mock.patch.object(dispatch, "_run", side_effect=launch(forbidden)) as run:
            with dispatch.retry_github_reads(), self.assertRaises(subprocess.CalledProcessError):
                dispatch.run(cmd)
            run.assert_called_once()

        self.sleep.reset_mock()
        transient = subprocess.CompletedProcess(cmd, 1, "", "HTTP 503")
        success = subprocess.CompletedProcess(cmd, 0, "ok", "")
        responses = iter((transient, success))

        def sequence(actual, cwd, checked, stdout, stderr, env, timeout):
            result = next(responses)
            if checked:
                result.check_returncode()
            return result

        with mock.patch.object(dispatch, "_run", side_effect=sequence) as run:
            with dispatch.retry_github_reads():
                self.assertIs(dispatch.run(cmd, check=False), success)
            self.assertEqual(run.call_count, 2)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_unchecked_reads_preserve_success_and_nontransient_results(self) -> None:
        transient = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 503")
        success = subprocess.CompletedProcess(["gh"], 0, "ok", "")
        noisy_success = subprocess.CompletedProcess(["gh"], 0, "ok", "HTTP 503")
        forbidden = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
        cmd = ["gh", "api", "repos/acme/widgets"]

        with mock.patch.object(dispatch, "_run", side_effect=[transient, success]) as run:
            with dispatch.retry_github_reads():
                self.assertIs(dispatch.run(cmd, check=False), success)
            self.assertEqual(run.call_count, 2)

        self.sleep.reset_mock()
        with mock.patch.object(dispatch, "_run", return_value=noisy_success) as run:
            with dispatch.retry_github_reads():
                self.assertIs(dispatch.run(cmd, check=False), noisy_success)
            run.assert_called_once()
            self.sleep.assert_not_called()

        with mock.patch.object(dispatch, "_run", return_value=forbidden) as run:
            with dispatch.retry_github_reads():
                self.assertIs(dispatch.run(cmd, check=False), forbidden)
            run.assert_called_once()
            self.sleep.assert_not_called()

    def test_checked_nontransient_read_raises_without_retry(self) -> None:
        cmd = ["gh", "api", "repos/acme/widgets"]
        forbidden = subprocess.CompletedProcess(cmd, 1, "", "HTTP 403")
        with mock.patch.object(dispatch, "_run", return_value=forbidden) as run:
            with dispatch.retry_github_reads(), self.assertRaises(subprocess.CalledProcessError):
                dispatch.run(cmd)
            run.assert_called_once()
        self.sleep.assert_not_called()


class HandoffFailureEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = config.Config(Path(temp.name), "acme/widgets")
        dispatch.configure(self.cfg)
        (self.cfg.factory / "locks").mkdir(parents=True)

    def seed(self, *, pending: bool = False) -> None:
        dispatch.EVENTS.unlink(missing_ok=True)
        dispatch.record("escalate", ticket=7, reason="gate failed", packet="packet", round=1)
        if pending:
            dispatch.record("handoff", ticket=7, request="7/1", token="token-7", target="@owner")

    def error(self) -> dict:
        exits = [row for row in lifecycle.read_events(dispatch.EVENTS)
                 if row.get("event") == "lifecycle" and row.get("kind") == "exit"
                 and row.get("reason") == "github_command_failed"]
        self.assertEqual(len(exits), 1)
        return exits[0]

    def failure(self, stderr: bool) -> tuple[BaseException, str]:
        if not stderr:
            return OSError("network unavailable"), "network unavailable"
        secret = "ghp_" + "A" * 24
        return subprocess.CalledProcessError(1, ["gh"], stderr=f"request failed: {secret}"), "request failed: [REDACTED]"

    def test_list_failure_records_redacted_stderr_or_exception_fallback(self) -> None:
        for with_stderr in (True, False):
            with self.subTest(with_stderr=with_stderr):
                dispatch.EVENTS.unlink(missing_ok=True)
                failure, expected = self.failure(with_stderr)
                with mock.patch.object(dispatch, "gh_json", side_effect=failure):
                    handoff.handoff_pass()
                self.assertEqual(self.error()["error"], expected)

    def test_pending_timeline_failure_records_redacted_stderr_or_exception_fallback(self) -> None:
        for with_stderr in (True, False):
            with self.subTest(with_stderr=with_stderr):
                self.seed(pending=True)
                failure, expected = self.failure(with_stderr)
                with (
                    mock.patch.object(dispatch, "gh_json", return_value=[{"number": 7}]),
                    mock.patch.object(handoff, "terminal", return_value="attempts exhausted"),
                    mock.patch.object(dispatch, "initiative_kind", return_value=False),
                    mock.patch.object(handoff, "timeline", side_effect=failure),
                ):
                    handoff.handoff_pass()
                self.assertEqual(self.error()["error"], expected)

    def test_per_issue_failure_records_redacted_stderr_or_exception_fallback(self) -> None:
        for with_stderr in (True, False):
            with self.subTest(with_stderr=with_stderr):
                self.seed()
                failure, expected = self.failure(with_stderr)
                with (
                    mock.patch.object(dispatch, "gh_json", return_value=[{"number": 7}]),
                    mock.patch.object(handoff, "terminal", return_value="attempts exhausted"),
                    mock.patch.object(dispatch, "initiative_kind", side_effect=failure),
                ):
                    handoff.handoff_pass()
                self.assertEqual(self.error()["error"], expected)

    def test_dry_run_neither_journals_nor_publishes(self) -> None:
        self.seed(pending=True)
        before = dispatch.EVENTS.read_bytes()
        observed = {"route": {"status": "owned", "owner": "owner", "candidates": [],
                              "verification": "verified"}, "pr_url": None}
        with (
            mock.patch.object(dispatch, "gh_json", return_value=[{"number": 7}]),
            mock.patch.object(dispatch, "lock_held", return_value=False),
            mock.patch.object(handoff, "terminal", return_value="attempts exhausted"),
            mock.patch.object(dispatch, "initiative_kind", return_value=False),
            mock.patch.object(handoff, "observe", return_value=observed),
            mock.patch.object(handoff, "mentions", return_value=["@owner"]),
            mock.patch.object(handoff, "timeline", return_value=[
                {"event": "commented", "id": 10, "body": "token-7", "html_url": "https://example/comment"}
            ]),
            mock.patch.object(dispatch, "run") as publish,
        ):
            handoff.handoff_pass(dry_run=True)
        self.assertEqual(dispatch.EVENTS.read_bytes(), before)
        publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
