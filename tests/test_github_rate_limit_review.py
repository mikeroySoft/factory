"""Reviewer regressions: partial data is not an error; diagnostics are best-effort."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from unittest import mock

from factory import dispatch, lifecycle
from tests import test_github_rate_limits as fixtures


class GitHubRateLimitReview(unittest.TestCase):
    setUp = fixtures.GitHubRateLimits.setUp
    sleep = fixtures.GitHubRateLimits.sleep
    fail = fixtures.GitHubRateLimits.fail
    rows = fixtures.GitHubRateLimits.rows
    receipt = fixtures.GitHubRateLimits.receipt

    def test_partial_stdout_does_not_turn_generic_failure_into_throttle(self):
        for check in (True, False):
            with self.subTest(check=check):
                self.fail("api graphql", "GraphQL: Could not resolve repository",
                          error_out=json.dumps({"data": {"body":
                              "API rate limit already exceeded; secondary rate limit; retry-after: 900"}}))
                with lifecycle.scope(self.events, "manage", ticket=7):
                    if check:
                        with self.assertRaises(subprocess.CalledProcessError) as caught:
                            dispatch.run(["gh", "api", "graphql"])
                        self.assertIn("Could not resolve", caught.exception.stderr)
                    else:
                        result = dispatch.run(["gh", "api", "graphql"], check=False)
                        self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(self.state.read_text())["calls"], [["api", "graphql"]])
                self.assertFalse(self.sleeps)
                self.assertFalse(any(row.get("event") == "github-rate-limit" for row in self.rows()))

    def test_stalled_probe_is_killed_then_journals_unknown_and_retries(self):
        gh = self.root / "bin/gh"
        gh.write_text(fixtures.GH.replace("{python}", sys.executable).replace(
            'if a == ["api", "rate_limit"]:',
            'if a == ["api", "rate_limit"]:\n'
            '    import time\n'
            '    p.write_text(json.dumps(s))\n'
            '    time.sleep(6)\n'
            '    (p.parent / "probe-finished").touch()',
        ))
        self.fail("api graphql", "GraphQL: API rate limit already exceeded",
                  probe=json.dumps({"resources": {"graphql": {"remaining": 0, "reset": 1900}}}))
        with lifecycle.scope(self.events, "ticket", ticket=7), \
                mock.patch.object(dispatch, "escalate") as escalate:
            result = dispatch.run(["gh", "api", "graphql"])
        self.assertEqual(result.returncode, 0)
        escalate.assert_not_called()
        self.assertFalse((self.root / "probe-finished").exists())
        row = self.receipt()
        self.assertEqual(row["ticket"], 7)
        self.assertEqual(row["resource"], "graphql")
        self.assertIsNone(row["remaining"])
        self.assertIsNone(row["reset"])
        self.assertIsNone(row["retry_after"])
        self.assertEqual(self.sleeps, [60])
        self.assertEqual(json.loads(self.state.read_text())["calls"],
                         [["api", "graphql"], ["api", "rate_limit"], ["api", "graphql"]])

    def test_review_bounce_keeps_attempt_identity_after_throttle(self):
        self.fail("pr create", "GraphQL: API rate limit already exceeded\nRetry-After: 12")
        wt = self.root / ".factory/wt-7"
        wt.mkdir(parents=True)
        real_run = dispatch.run

        def commands(cmd, **kwargs):
            if cmd[0] == "gh":
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, "head\n", "")

        def publish(*args, **kwargs):
            dispatch.run(["gh", "pr", "create"])
            return True

        worker = mock.Mock(return_value=(True, "PASS", None, "head"))
        with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                mock.patch.multiple(
                    dispatch, MAX_ATTEMPTS=3, run=mock.Mock(side_effect=commands),
                    observe_owner_requeue=mock.Mock(),
                    record_worker_selection=mock.Mock(return_value="default"),
                    record_claim_decision=mock.Mock(), admit_plan=mock.Mock(return_value=None),
                    ensure_worktree=mock.Mock(return_value=wt), agent_lease=mock.Mock(return_value=None),
                    sync_staged=mock.Mock(return_value=None),
                    refresh_requeue_context=mock.Mock(return_value=""),
                    pending_risk_requeue_head=mock.Mock(return_value=None),
                    worker_round=worker, push_and_pr=mock.Mock(side_effect=publish),
                    push_agent=mock.Mock(), record_risk=mock.Mock(),
                    pr_gate_and_review=mock.Mock(side_effect=[
                        ("REVISE", "fix", False), ("APPROVE", "ok", False),
                    ]),
                    _actionable_review=mock.Mock(return_value=True), _record_rework=mock.Mock(),
                    pr_comment=mock.Mock(),
                ), mock.patch.object(dispatch, "approve_pr", return_value=True) as approve, \
                mock.patch.object(dispatch, "escalate") as escalate:
            dispatch.process_ticket(
                {"number": 7, "title": "ticket", "labels": [{"name": "ready-for-agent"}]}, 1, False,
            )
        self.assertEqual([call.args[5] for call in worker.call_args_list], [1, 4])
        self.assertEqual(self.sleeps, [12])
        approve.assert_called_once_with(7, "head")
        escalate.assert_not_called()
        self.assertEqual(self.receipt()["ticket"], 7)



if __name__ == "__main__":
    unittest.main()
