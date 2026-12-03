from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from factory import dispatch, lifecycle
from factory.config import Config

TOKEN = "ghp_" + "a1B2c3D4e5" * 3 + "xyz012"
CLAIM = ["gh", "issue", "edit", "7", "--repo", "local/claims", "--add-assignee", "@me"]


def failed(cmd, *args, **kwargs):
    raise subprocess.CalledProcessError(
        1, cmd, output="", stderr=f"boom: GraphQL error {TOKEN}\n"
    )


class CommandFailureRetry(unittest.TestCase):
    def test_non_throttle_command_failures_are_returned_without_retry(self):
        for command, error in (
            (["git", "fetch"], "API rate limit exceeded"),
            (["gh", "issue", "view", "7"], "gh: permission denied"),
        ):
            for check in (True, False):
                with self.subTest(command=command, check=check):
                    failure = subprocess.CalledProcessError(1, command, "partial", error)
                    result = subprocess.CompletedProcess(command, 1, "partial", error)
                    # A second invocation is a visible contract failure, not an endless mock.
                    with mock.patch.object(dispatch, "_run", side_effect=[
                        failure if check else result, AssertionError("permanent failure retried"),
                    ]), mock.patch.object(dispatch._CANCEL, "wait") as wait:
                        if check:
                            with self.assertRaises(subprocess.CalledProcessError) as caught:
                                dispatch.run(command)
                            self.assertIs(caught.exception, failure)
                        else:
                            self.assertIs(dispatch.run(command, check=False), result)
                    wait.assert_not_called()

    def test_pipeline_evidence_permission_failure_is_reported_without_retry(self):
        from factory import evidence

        command = ["gh", "api", "--hostname", "github.com", "--method", "GET",
                   "repos/local/claims/issues/7"]
        failure = subprocess.CalledProcessError(1, command, b"", b"HTTP 403: permission denied")
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events.jsonl"
            with lifecycle.scope(events, "manage", ticket=7), \
                    mock.patch.object(evidence, "_github_read_attempt", side_effect=[
                        failure, AssertionError("permanent evidence failure retried"),
                    ]), mock.patch.object(dispatch._CANCEL, "wait") as wait, \
                    self.assertRaises(evidence.EvidenceError) as caught:
                evidence.github_read("repos/local/claims/issues/7", 1000)
            self.assertEqual(caught.exception.code, "github_forbidden")
            self.assertEqual(caught.exception.source, "repos/local/claims/issues/7")
            self.assertFalse(any(row.get("event") == "github-rate-limit"
                                 for row in lifecycle.read_events(events)))
            wait.assert_not_called()

    def test_dispatch_throttle_retries_once_then_preserves_a_permanent_failure(self):
        command = ["gh", "issue", "comment", "7"]
        throttle = subprocess.CalledProcessError(1, command, "", "secondary rate limit")
        failure = subprocess.CalledProcessError(1, command, "", "gh: permission denied")
        result = subprocess.CompletedProcess(command, 1, "", failure.stderr)
        probe = subprocess.CompletedProcess(["gh", "api", "rate_limit"], 0, "", "")
        for check in (True, False):
            with self.subTest(check=check), tempfile.TemporaryDirectory() as directory:
                events = Path(directory) / "events.jsonl"
                token = dispatch._GITHUB_WAIT_SECONDS.set(0)
                try:
                    with lifecycle.scope(events, "manage", ticket=7), \
                            mock.patch.object(dispatch, "EVENTS", events, create=True), \
                            mock.patch.object(dispatch, "_run", side_effect=[
                                throttle if check else subprocess.CompletedProcess(
                                    command, 1, "", throttle.stderr),
                                probe, failure if check else result,
                                AssertionError("permanent failure retried"),
                            ]), mock.patch.object(dispatch._CANCEL, "wait"):
                        if check:
                            with self.assertRaises(subprocess.CalledProcessError) as caught:
                                dispatch.run(command)
                            self.assertIs(caught.exception, failure)
                        else:
                            self.assertIs(dispatch.run(command, check=False), result)
                    rows = [row for row in lifecycle.read_events(events)
                            if row.get("event") == "github-rate-limit"]
                    self.assertEqual([row["error"] for row in rows], ["secondary rate limit"])
                finally:
                    dispatch._GITHUB_WAIT_SECONDS.reset(token)

    def test_dashboard_failures_stop_retrying_and_interactive_throttles_do_not_wait(self):
        from contextlib import nullcontext

        from factory import dashboard

        for pipeline, throttled in ((True, False), (True, True), (False, True)):
            with self.subTest(pipeline=pipeline, throttled=throttled), \
                    tempfile.TemporaryDirectory() as directory:
                events = Path(directory) / "events.jsonl"
                denied = subprocess.CompletedProcess([], 1, "", "gh: permission denied")
                limited = subprocess.CompletedProcess([], 1, "", "secondary rate limit")
                responses = ([limited] if throttled else []) + [
                    denied, AssertionError("permanent dashboard failure retried"),
                ]
                token = dispatch._GITHUB_WAIT_SECONDS.set(0)
                try:
                    with lifecycle.scope(events, "manage", ticket=7) if pipeline else nullcontext(), \
                            mock.patch.object(dispatch, "EVENTS", events, create=True), \
                            mock.patch.object(dashboard.subprocess, "run", side_effect=responses), \
                            mock.patch.object(dispatch, "_run", return_value=subprocess.CompletedProcess(
                                [], 0, "", "")), mock.patch.object(dispatch._CANCEL, "wait") as wait, \
                            self.assertRaisesRegex(RuntimeError, "permission denied" if pipeline
                                                   else "secondary rate limit"):
                        dashboard.github(query="query { viewer { login } }")
                    self.assertEqual(wait.call_count, int(pipeline and throttled))
                finally:
                    dispatch._GITHUB_WAIT_SECONDS.reset(token)

    def test_evidence_throttle_retries_in_pipeline_but_not_interactively(self):
        from contextlib import nullcontext

        from factory import evidence

        endpoint = "repos/local/claims/issues/7"
        failure = subprocess.CalledProcessError(1, ["gh", "api", endpoint],
                                               b"", b"HTTP 403: secondary rate limit")
        expected = ({"number": 7}, False)
        for pipeline in (True, False):
            with self.subTest(pipeline=pipeline), tempfile.TemporaryDirectory() as directory:
                events = Path(directory) / "events.jsonl"
                token = dispatch._GITHUB_WAIT_SECONDS.set(0)
                try:
                    with lifecycle.scope(events, "manage", ticket=7) if pipeline else nullcontext(), \
                            mock.patch.object(dispatch, "EVENTS", events, create=True), \
                            mock.patch.object(evidence, "_github_read_attempt", side_effect=[
                                failure, expected, AssertionError("successful evidence read retried"),
                            ]), mock.patch.object(dispatch, "_run", return_value=subprocess.CompletedProcess(
                                [], 0, "", "")), mock.patch.object(dispatch._CANCEL, "wait") as wait:
                        if pipeline:
                            self.assertEqual(evidence.github_read(endpoint, 1000), expected)
                        else:
                            with self.assertRaises(evidence.EvidenceError) as caught:
                                evidence.github_read(endpoint, 1000)
                            self.assertEqual(caught.exception.code, "github_forbidden")
                    self.assertEqual(wait.call_count, int(pipeline))
                finally:
                    dispatch._GITHUB_WAIT_SECONDS.reset(token)


class ClaimFailure(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = self.root / "gh-call.json"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(self.calls)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            f"print('boom: GraphQL error {TOKEN}', file=sys.stderr)\n"
            "raise SystemExit(1)\n"
        )
        gh.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            lifecycle.CONTEXT_ENV: "",
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        }))
        self.cfg = Config(
            root=self.root,
            repo="local/claims",
            workers={"default": [sys.executable, "{prompt}"]},
        )
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(
            mock.patch.multiple(
                dispatch,
                create=True,
                cfg=self.cfg,
                ROOT=self.cfg.root,
                REPO=self.cfg.repo,
                UPSTREAM=None,
                UPSTREAM_REPO=None,
                FACTORY=self.cfg.factory,
                LOGS=self.cfg.factory / "logs",
                SYNC_LOG=self.cfg.factory / "upstream-sync.jsonl",
                EVENTS=self.events,
                MAX_ACTIVE=1,
                MAX_ATTEMPTS=self.cfg.max_attempts,
            )
        )
        self.issue = {
            "number": 7,
            "title": "local ticket",
            "labels": [{"name": "ready-for-agent"}],
        }
        self.fresh = {
            **self.issue,
            "state": "OPEN",
            "assignees": [],
            "body": "",
            "comments": [],
        }

    def test_checked_run_logs_redacted_bounded_stderr_then_raises(self):
        output = io.StringIO()
        with mock.patch.object(subprocess, "run", side_effect=failed), redirect_stdout(output), \
                self.assertRaises(subprocess.CalledProcessError) as raised:
            dispatch.run(CLAIM)

        self.assertEqual(raised.exception.stderr, f"boom: GraphQL error {TOKEN}\n")
        logged = output.getvalue()
        self.assertIn("GraphQL error", logged)
        self.assertNotIn(TOKEN, logged)

    def test_stderr_tail_redacts_before_bounding(self):
        tail = dispatch.stderr_tail(TOKEN + "y" * 1990)

        self.assertLessEqual(len(tail), 2000)
        self.assertNotIn(TOKEN[-8:], tail)

    def test_claim_failure_skips_ticket_and_waits_for_next_pass(self):
        output = io.StringIO()
        with mock.patch.object(dispatch, "gh_json", return_value=self.fresh), \
                mock.patch.object(dispatch, "admit_plan", return_value=None), \
                mock.patch.object(dispatch, "ensure_worktree") as worktree, \
                redirect_stdout(output):
            dispatch.process_ticket(self.issue, 1, False)

        self.assertEqual(json.loads(self.calls.read_text()), CLAIM[1:])
        self.assertEqual(self.fresh["assignees"], [])
        self.assertEqual(self.fresh["labels"], [{"name": "ready-for-agent"}])
        worktree.assert_not_called()
        logged = output.getvalue()
        self.assertIn("claim failed", logged)
        self.assertIn("GraphQL error", logged)
        self.assertNotIn(TOKEN, logged)

        rows = lifecycle.read_events(self.events)
        failures = [row for row in rows if row.get("event") == "claim-failed"]
        self.assertEqual(len(failures), 1)
        self.assertEqual((failures[0]["ticket"], failures[0]["returncode"]), (7, 1))
        self.assertNotIn(TOKEN, str(failures[0]))
        waits = [row["wait"] for row in rows
                 if row.get("event") == "lifecycle" and row.get("kind") == "wait"]
        self.assertEqual(
            [(wait["reason"], wait["mode"]) for wait in waits],
            [("claim_failed", "retry_next_pass")],
        )
        self.assertFalse(any(row.get("event") == "claimed" for row in rows))
        self.assertFalse(dispatch.lock_held(dispatch.ticket_lock(7)))


if __name__ == "__main__":
    unittest.main()
