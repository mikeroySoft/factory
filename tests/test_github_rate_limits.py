"""Real stub-gh failures must wait at the command, not restart a ticket or stage."""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import dispatch, handoff, lifecycle, manage
from factory.config import Config

TOKEN = "ghp_" + "secret1234" * 4
GH = '''#!{python}
import json, os, sys
from pathlib import Path
p = Path(os.environ["RATE_STATE"])
s = json.loads(p.read_text())
a = sys.argv[1:]
s.setdefault("calls", []).append(a)
key = " ".join(a[:2])
if key == s.get("fail") and s.get("failed", 0) < s.get("failures", 1):
    s["failed"] = s.get("failed", 0) + 1
    p.write_text(json.dumps(s))
    print(s["error"], file=sys.stderr)
    print(s.get("error_out", ""))
    sys.exit(1)
if a == ["api", "rate_limit"]:
    p.write_text(json.dumps(s))
    print(s.get("probe", ""))
    sys.exit(s.get("probe_exit", 0))
p.write_text(json.dumps(s))
if a[:2] == ["issue", "view"]:
    print(json.dumps({"number": 7, "title": "ticket", "body": "", "comments": [],
                      "state": "OPEN", "labels": [{"name": "ready-for-agent"}], "assignees": []}))
elif a[:2] in (["issue", "list"], ["pr", "list"]):
    print("[]")
else:
    print(json.dumps(s.get("result", {})))
'''


class GitHubRateLimits(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state.json"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        # str.replace avoids interpreting braces in the Python fixture as format fields.
        gh.write_text(GH.replace("{python}", sys.executable))
        gh.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RATE_STATE": str(self.state), lifecycle.CONTEXT_ENV: "",
        }))
        cfg = Config(root=self.root, repo="local/rate", workers={"default": [sys.executable]},
                     review_rounds=1)
        self.events = cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=cfg, ROOT=self.root, REPO=cfg.repo,
            FACTORY=cfg.factory, LOGS=cfg.factory / "logs", EVENTS=self.events,
            MAX_ATTEMPTS=1, UPSTREAM=None, UPSTREAM_REPO=None,
        ))
        self.now = 100.0
        self.sleeps = []
        self.enterContext(mock.patch.object(dispatch.time, "time", return_value=1000.0))
        self.enterContext(mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: self.now))
        # Keep reader clocks shared, but never replace subprocess's real polling sleep.
        self.enterContext(mock.patch.object(dispatch, "time", mock.Mock(wraps=dispatch.time)))
        self.enterContext(mock.patch.object(dispatch.time, "sleep", side_effect=self.sleep))
        self.enterContext(mock.patch.object(dispatch._CANCEL, "wait", side_effect=self.sleep))
        # Restore the context-local accounting so unrelated callers retain a real monotonic origin.
        if hasattr(dispatch, "_GITHUB_WAIT_SECONDS"):
            token = dispatch._GITHUB_WAIT_SECONDS.set(0.0)
            self.addCleanup(dispatch._GITHUB_WAIT_SECONDS.reset, token)

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, 3600)
        self.sleeps.append(seconds)
        self.now += seconds

    def fail(self, key, error, probe="", **extra):
        self.state.write_text(json.dumps({"fail": key, "error": error, "probe": probe, **extra}))

    def rows(self):
        return lifecycle.read_events(self.events)

    def receipt(self):
        rows = self.rows()
        limits = [r for r in rows if r.get("event") == "github-rate-limit"]
        self.assertEqual(len(limits), 1, rows)
        row = limits[0]
        self.assertTrue({"error", "resource", "remaining", "reset", "retry_after", "wait_until"} <= row.keys())
        self.assertNotIn(TOKEN, json.dumps(rows))
        self.assertFalse(any(r.get("event") in {"escalate", "claim-failed", "generation"} for r in rows))
        self.assertNotIn("dispatcher_error", json.dumps(rows))
        return row

    def test_primary_claimed_ticket_resumes_without_budget_or_round_charge(self):
        self.fail("pr create", "GraphQL: API rate limit already exceeded for user ID 339795455\n"
                  f"Authorization: Bearer {TOKEN}\nX-Private: hidden-value",
                  json.dumps({"resources": {"graphql": {"remaining": 3401, "reset": 1900}}}))
        wt = self.root / ".factory/wt-7"
        wt.mkdir(parents=True)
        issue = {"number": 7, "title": "ticket", "labels": [{"name": "ready-for-agent"}]}
        output = io.StringIO()
        real_run = dispatch.run

        def commands(cmd, **kwargs):
            if cmd[0] == "gh":
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, "1\n" if "--count" in cmd else "head\n", "")

        def publish(*args, **kwargs):
            dispatch.run(["gh", "pr", "create"])
            return True

        worker = mock.Mock(return_value=(True, "PASS", None, "head"))
        approve = mock.Mock(return_value=True)
        escalate = mock.Mock()
        with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                mock.patch.multiple(
                    dispatch, run=mock.Mock(side_effect=commands),
                    observe_owner_requeue=mock.Mock(),
                    record_worker_selection=mock.Mock(return_value="default"),
                    record_claim_decision=mock.Mock(), admit_plan=mock.Mock(return_value=None),
                    ensure_worktree=mock.Mock(return_value=wt),
                    agent_lease=mock.Mock(return_value=None),
                    sync_staged=mock.Mock(return_value=None),
                    refresh_requeue_context=mock.Mock(return_value=""),
                    pending_risk_requeue_head=mock.Mock(return_value=None),
                    worker_round=worker, push_and_pr=mock.Mock(side_effect=publish),
                    push_agent=mock.Mock(), record_risk=mock.Mock(),
                    pr_gate_and_review=mock.Mock(side_effect=[
                        ("REVISE", "fix", False), ("APPROVE", "ok", False),
                    ]),
                    _actionable_review=mock.Mock(return_value=True), _record_rework=mock.Mock(),
                    pr_comment=mock.Mock(), approve_pr=approve, escalate=escalate,
                ), redirect_stdout(output):
            dispatch.process_ticket(issue, 1, False)
        escalate.assert_not_called()
        approve.assert_called_once_with(7, "head")
        self.assertEqual(worker.call_count, 2)  # one real review bounce; throttle adds none
        self.assertGreater(worker.call_args.args[6], self.now)
        self.assertEqual(self.sleeps, [900])
        row = self.receipt()
        self.assertEqual((row["ticket"], row["resource"], row["remaining"], row["reset"], row["retry_after"]),
                         (7, "graphql", 3401, 1900, None))
        self.assertIn("already exceeded", row["error"])
        self.assertNotIn("Authorization", row["error"])
        self.assertNotIn("hidden-value", row["error"])
        self.assertIn("rate-limited; waiting until", output.getvalue())
        claims = [r for r in self.rows() if r.get("event") == "claimed"]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["generation"], 0)

    def test_secondary_and_retry_after_hints_use_available_fields(self):
        for error, seconds in (
            ("gh: retry-after=17", 17),
            ("gh: abuse detection mechanism\nRetry-After: Thu, 01 Jan 1970 00:18:20 GMT", 100),
            ("gh: secondary rate limit\nRetry-After: invalid", 60),
        ):
            with self.subTest(error=error):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.fail("api repos/local/rate", error, probe="not json")
                dispatch.run(["gh", "api", "repos/local/rate"])
                row = self.receipt()
                self.assertEqual(row["resource"], "core")
                self.assertIsNone(row["remaining"])
                self.assertIsNone(row["reset"])
                self.assertEqual(self.sleeps, [seconds])

    def test_secondary_checked_and_unchecked_commands_retry_in_place(self):
        for check, hint, seconds in ((True, "\nretry-after: 12", 12), (False, "", 60)):
            with self.subTest(check=check):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.fail("issue comment", "You have exceeded a secondary rate limit." + hint)
                with lifecycle.scope(self.events, "manage", ticket=7):
                    result = dispatch.run(["gh", "issue", "comment", "7"], check=check)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(self.sleeps, [seconds])
                row = self.receipt()
                self.assertIsNone(row["resource"])
                self.assertIsNone(row["remaining"])
                self.assertIsNone(row["reset"])
                self.assertEqual(row["retry_after"], 12 if hint else None)
                calls = json.loads(self.state.read_text())["calls"]
                self.assertEqual(calls.count(["issue", "comment", "7"]), 2)
                self.assertEqual(calls.count(["api", "rate_limit"]), 1)

    def test_list_manage_and_handoff_paths_wait_without_handoff(self):
        for call in (dispatch.frontier, manage.escalation_pass, handoff.handoff_pass):
            with self.subTest(call=call.__name__):
                self.events.unlink(missing_ok=True)
                self.fail("issue list", "API rate limit exceeded")
                with mock.patch.object(dispatch, "escalate") as escalate:
                    self.assertIn(call(), (None, []))
                escalate.assert_not_called()
                self.receipt()
                self.assertFalse(any(r.get("event") in {"manage", "handoff", "attempt"} for r in self.rows()))

    def test_headers_override_probe_and_wait_is_bounded(self):
        self.fail("api search/issues", "gh: API rate limit exceeded\n"
                  "X-RateLimit-Resource: search\nX-RateLimit-Remaining: 0\n"
                  "X-RateLimit-Reset: 999999999999\nRetry-After: 999999999\n"
                  f"Cookie: {TOKEN}\nX-Request-Id: private-id\n  folded-private", probe_exit=1)
        dispatch.run(["gh", "api", "search/issues"])
        row = self.receipt()
        self.assertEqual((row["resource"], row["remaining"], row["reset"], row["retry_after"]),
                         ("search", 0, 999999999999, 999999999))
        self.assertEqual(self.sleeps, [3600])
        self.assertEqual(row["wait_until"], 4600)
        self.assertNotIn("private-id", json.dumps(row))
        self.assertNotIn("folded-private", json.dumps(row))

    def test_blank_probe_stale_reset_and_error_bound(self):
        self.fail("api graphql", "GraphQL: API rate limit exceeded " + TOKEN + "x" * 5000
                  + "\nX-RateLimit-Reset: 1", probe=" ")
        dispatch.run(["gh", "api", "graphql"])
        row = self.receipt()
        self.assertLessEqual(len(row["error"]), 2000)
        self.assertEqual(row["resource"], "graphql")
        self.assertIsNone(row["remaining"])
        self.assertEqual(self.sleeps, [60])

    def test_throttled_diagnostic_does_not_recurse(self):
        self.fail("api rate_limit", "GraphQL: API rate limit already exceeded")
        result = dispatch.run(["gh", "api", "rate_limit"])
        self.assertEqual(result.returncode, 0)
        calls = json.loads(self.state.read_text())["calls"]
        self.assertEqual(calls, [["api", "rate_limit"], ["api", "rate_limit"]])
        self.assertIsNone(self.receipt()["remaining"])

    def test_failed_command_output_can_supply_budget_without_recursive_probe(self):
        self.fail("api rate_limit", "GraphQL: API rate limit exceeded",
                  error_out=json.dumps({"resources": {"graphql": {"remaining": 0, "reset": 1100}}}))
        dispatch.run(["gh", "api", "rate_limit"])
        row = self.receipt()
        self.assertEqual((row["remaining"], row["reset"], row["resource"]), (0, 1100, "graphql"))
        self.assertEqual(self.sleeps, [100])
        self.assertEqual(len(json.loads(self.state.read_text())["calls"]), 2)

    def test_repeated_throttles_retry_only_the_rejected_command(self):
        self.fail("issue comment", "You have exceeded a secondary rate limit", failures=2)
        with lifecycle.scope(self.events, "manage", ticket=7):
            dispatch.run(["gh", "issue", "comment", "7"], check=False)
        self.assertEqual(self.sleeps, [60, 60])
        calls = json.loads(self.state.read_text())["calls"]
        self.assertEqual(calls.count(["issue", "comment", "7"]), 3)
        self.assertEqual(calls.count(["api", "rate_limit"]), 2)
        rows = self.rows()
        self.assertEqual(len([r for r in rows if r.get("event") == "github-rate-limit"]), 2)
        self.assertFalse(any(r.get("event") in {"attempt", "manage", "handoff", "escalate", "generation"}
                             for r in rows))

    def test_generic_failure_keeps_checked_and_unchecked_contract(self):
        self.fail("pr create", "gh: permission denied")
        with self.assertRaises(subprocess.CalledProcessError):
            dispatch.run(["gh", "pr", "create"])
        self.fail("pr create", "gh: permission denied")
        self.assertEqual(dispatch.run(["gh", "pr", "create"], check=False).returncode, 1)
        self.assertFalse(self.sleeps)
        self.assertFalse(any(r.get("event") == "github-rate-limit" for r in self.rows()))

    def test_generic_claimed_ticket_failure_still_escalates(self):
        self.fail("pr create", "gh: permission denied")
        issue = {"number": 7, "title": "ticket", "labels": [{"name": "ready-for-agent"}]}
        with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                mock.patch.object(dispatch, "observe_owner_requeue"), \
                mock.patch.object(dispatch, "record_worker_selection", return_value="default"), \
                mock.patch.object(dispatch, "record_claim_decision"), \
                mock.patch.object(dispatch, "admit_plan", return_value=None), \
                mock.patch.object(dispatch, "ensure_worktree", side_effect=lambda *a, **kw: dispatch.run(["gh", "pr", "create"])), \
                mock.patch.object(dispatch, "escalate") as escalate, \
                self.assertRaises(subprocess.CalledProcessError):
            dispatch.process_ticket(issue, 1, False)
        self.assertEqual(escalate.call_args.kwargs["code"], "dispatcher_error")
        self.assertFalse(self.sleeps)

    def test_indirect_manager_and_handoff_reads_wait_and_preserve_read_budget(self):
        from factory import dashboard, evidence, plan

        cases = (
            ("api graphql", lambda: dashboard.github(query="query { viewer { login } }"),
             {"data": {"ready": True}}, {"ready": True}),
            ("api --hostname", lambda: plan.Reader(dispatch.cfg, {"sources": []}),
             {}, {}),
            ("api --hostname", lambda: evidence.GitHub({"repository": "local/rate"},
                                                      {"sources": []}, self.now + 90),
             {}, {}),
        )
        for key, create, response, expected in cases:
            with self.subTest(key=key, create=create):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.fail(key, "API rate limit exceeded",
                          json.dumps({"resources": {"core": {"remaining": 0, "reset": 1900}}}),
                          result=response)
                with lifecycle.scope(self.events, "manage", ticket=7):
                    value = create()
                    if isinstance(value, plan.Reader):
                        self.assertEqual(value.fetch("first", "issues/7"), expected)
                        self.assertEqual(value.fetch("next", "issues/8"), expected)
                    elif isinstance(value, evidence.GitHub):
                        self.assertEqual(value.fetch("issues/7"), expected)
                        self.assertEqual(value.fetch("issues/8"), expected)
                    else:
                        self.assertEqual(value, expected)
                self.receipt()

    def test_interactive_evidence_throttle_keeps_existing_failure_without_waiting(self):
        from factory import dashboard, evidence

        self.fail("api graphql", "GraphQL: API rate limit exceeded")
        with self.assertRaises(RuntimeError):
            dashboard.github(query="query { viewer { login } }")
        self.fail("api --hostname", "API rate limit exceeded (HTTP 403)")
        with self.assertRaises(evidence.EvidenceError) as caught:
            evidence.github_read("repos/local/rate", self.now + 90)
        self.assertEqual(caught.exception.code, "github_forbidden")
        self.assertFalse(self.sleeps)

    def test_worker_round_excludes_waits_before_launch_and_before_gate(self):
        from factory import results

        wt = self.root / ".factory/wt-7"
        wt.mkdir(parents=True)
        dispatch.LOGS.mkdir()
        real_run = dispatch.run

        def commands(cmd, **kwargs):
            if cmd[0] == "gh":
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, "" if "status" in cmd else "head", "")

        def throttle(*args, **kwargs):
            self.fail("api graphql", "GraphQL: API rate limit exceeded\nRetry-After: 900")
            dispatch.run(["gh", "api", "graphql"])
            return "prompt"

        def worker(argv, cwd, logfile, handoff_path, deadline, **kwargs):
            self.assertEqual(deadline - self.now, 60)
            logfile.write_text("")
            self.now += 2
            return 0, None

        with mock.patch.multiple(
            dispatch, run=mock.Mock(side_effect=commands), build_prompt=mock.Mock(side_effect=throttle),
            fallback_worker=mock.Mock(return_value="default"),
            run_worker=mock.Mock(side_effect=worker), journal_attempt_plan=mock.Mock(),
            set_worker_health=mock.Mock(), sync_event=mock.Mock(return_value=None),
            restore_unplanned_lockfiles=mock.Mock(), commit_leftovers=mock.Mock(side_effect=throttle),
            gate_flags=mock.Mock(return_value={}), run_gate=mock.Mock(return_value=(True, "PASS")),
            worker_usage=mock.Mock(return_value={"cost": None}),
        ), mock.patch.object(results, "source_metadata", return_value=None), \
                lifecycle.scope(self.events, "ticket", ticket=7):
            ok, report, _, _ = dispatch.worker_round(7, wt, set(), "ticket", "", 1, self.now + 60)
        self.assertTrue(ok, report)
        attempts = [r for r in self.rows() if r.get("event") == "attempt"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual((attempts[0]["attempt"], attempts[0]["seconds"], attempts[0]["gate"]),
                         (1, 2, "PASS"))

    def test_probe_reap_polling_does_not_count_as_a_throttle_wait(self):
        real_wait = subprocess.Popen._wait

        def polling_wait(proc, timeout):
            if timeout is not None:
                # Reproduce CPython 3.12 polling even on versions using a pidfd instead.
                subprocess.time.sleep(0.001)
            return real_wait(proc, timeout)

        for check in (True, False):
            with self.subTest(check=check):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.now = 100.0
                self.fail("issue comment", "gh: secondary rate limit", result={"posted": True})
                with mock.patch.object(subprocess.Popen, "_wait", new=polling_wait), \
                        mock.patch.object(subprocess.time, "sleep", wraps=subprocess.time.sleep) as polling:
                    result = dispatch.run(["gh", "issue", "comment", "7"], check=check)
                polling.assert_called()
                self.assertEqual(json.loads(result.stdout), {"posted": True})
                self.assertIsNone(self.receipt()["remaining"])
                assert self.sleeps == [60], self.sleeps
                assert self.now == 160.0, self.now
                self.assertEqual(json.loads(self.state.read_text())["calls"], [
                    ["issue", "comment", "7"], ["api", "rate_limit"], ["issue", "comment", "7"],
                ])


class IssueViewThrottle(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep
    fail = GitHubRateLimits.fail
    rows = GitHubRateLimits.rows
    receipt = GitHubRateLimits.receipt

    def test_primary_issue_view_resumes_pipeline_without_dispatcher_error(self):
        for after_claim in (False, True):
            with self.subTest(after_claim=after_claim):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.now = 100.0
                dispatch._GITHUB_WAIT_SECONDS.set(0.0)
                error = ("GraphQL: API rate limit already exceeded for user ID 339795455\n"
                         f"Authorization: Bearer {TOKEN}")
                self.fail("unused" if after_claim else "issue view", error)
                wt = self.root / ".factory/wt-7"
                wt.mkdir(parents=True, exist_ok=True)
                real_run = dispatch.run

                def commands(cmd, real_run=real_run, **kwargs):
                    if cmd[0] == "gh":
                        return real_run(cmd, **kwargs)
                    return subprocess.CompletedProcess(cmd, 0, "head\n", "")

                def worktree(*args, after_claim=after_claim, error=error, wt=wt, **kwargs):
                    if after_claim:
                        self.fail("issue view", error)
                        self.assertEqual(dispatch.gh_json([
                            "issue", "view", "7", "--repo", dispatch.REPO,
                            "--json", "title,body,comments",
                        ])["number"], 7)
                    return wt

                issue = {"number": 7, "title": "ticket",
                         "labels": [{"name": "ready-for-agent"}]}
                worker = mock.Mock(return_value=(True, "PASS", None, "head"))
                with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                        mock.patch.multiple(
                            dispatch, run=mock.Mock(side_effect=commands),
                            observe_owner_requeue=mock.Mock(),
                            record_worker_selection=mock.Mock(return_value="default"),
                            record_claim_decision=mock.Mock(), admit_plan=mock.Mock(return_value=None),
                            ensure_worktree=mock.Mock(side_effect=worktree),
                            agent_lease=mock.Mock(return_value=None),
                            sync_staged=mock.Mock(return_value=None),
                            refresh_requeue_context=mock.Mock(return_value=""),
                            pending_risk_requeue_head=mock.Mock(return_value=None),
                            worker_round=worker,
                            push_and_pr=mock.Mock(return_value=True), record_risk=mock.Mock(),
                            pr_gate_and_review=mock.Mock(return_value=("APPROVE", "ok", False)),
                            approve_pr=mock.DEFAULT, escalate=mock.DEFAULT,
                        ) as patched:
                    dispatch.process_ticket(issue, 1, False)
                patched["escalate"].assert_not_called()
                patched["approve_pr"].assert_called_once_with(7, "head")
                worker.assert_called_once()
                self.assertEqual(worker.call_args.args[5:7], (1, self.now + 60))
                self.assertEqual(self.sleeps, [60])
                row = self.receipt()
                self.assertEqual((row["ticket"], row["resource"], row["remaining"],
                                  row["reset"], row["retry_after"]),
                                 (7, "graphql", None, None, None))
                self.assertIn("already exceeded", row["error"])
                claims = [r for r in self.rows() if r.get("event") == "claimed"]
                self.assertEqual([r["generation"] for r in claims], [0])
                calls = json.loads(self.state.read_text())["calls"]
                views = [call for call in calls if call[:2] == ["issue", "view"]]
                self.assertEqual(len(views), 2)
                self.assertEqual(views[0], views[1])
                self.assertEqual(calls.count(["api", "rate_limit"]), 1)


class FirstWorkerThrottleDeadline(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep

    def test_admission_wait_preserves_first_worker_allowance(self):
        GitHubRateLimits.fail(
            self, "issue edit", "GraphQL: API rate limit exceeded\nRetry-After: 900")
        wt = self.root / ".factory/wt-7"
        wt.mkdir(parents=True)
        real_run = dispatch.run
        allowances = []

        def commands(cmd, **kwargs):
            if cmd[0] == "gh":
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, "head\n", "")

        def worker(n, wt, labels, title, extra, attempt, deadline, **kwargs):
            allowances.append(deadline - self.now)
            return True, "PASS", None, "head"

        issue = {"number": 7, "title": "ticket", "labels": [{"name": "ready-for-agent"}]}
        with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                mock.patch.multiple(
                    dispatch, run=mock.Mock(side_effect=commands),
                    observe_owner_requeue=mock.Mock(),
                    record_worker_selection=mock.Mock(return_value="default"),
                    record_claim_decision=mock.Mock(), admit_plan=mock.Mock(return_value=None),
                    ensure_worktree=mock.Mock(return_value=wt),
                    agent_lease=mock.Mock(return_value=None),
                    sync_staged=mock.Mock(return_value=None),
                    refresh_requeue_context=mock.Mock(return_value=""),
                    pending_risk_requeue_head=mock.Mock(return_value=None),
                    worker_round=mock.Mock(side_effect=worker),
                    push_and_pr=mock.Mock(return_value=True),
                    record_risk=mock.Mock(),
                    pr_gate_and_review=mock.Mock(return_value=("APPROVE", "ok", False)),
                    approve_pr=mock.DEFAULT, escalate=mock.DEFAULT,
                ) as patched:
            dispatch.process_ticket(issue, 1, False)
        self.assertEqual(allowances, [60])
        patched["escalate"].assert_not_called()
        patched["approve_pr"].assert_called_once_with(7, "head")
        self.assertEqual(self.sleeps, [900])
        claims = [r for r in lifecycle.read_events(self.events) if r.get("event") == "claimed"]
        self.assertEqual([r["generation"] for r in claims], [0])


class PipelineThrottleBudgetBoundary(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep
    fail = GitHubRateLimits.fail
    rows = GitHubRateLimits.rows

    def run_boundary(self, bounce, overrun=0):
        self.fail("pr view", "HTTP 429: secondary rate limit\nRetry-After: 900")
        wt = self.root / ".factory/wt-7"
        wt.mkdir(parents=True)
        real_run = dispatch.run
        attempts = []
        results = iter([
            (bounce, "PASS" if bounce else "gate failed", None, "head-1"),
            (True, "PASS", None, "head-2"),
        ])

        def commands(cmd, **kwargs):
            if cmd[0] == "gh":
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, "head-1\n", "")

        def boundary():
            dispatch.run(["gh", "pr", "view", "7"])
            self.now += 60 + overrun

        def worker(n, worktree, labels, title, extra, attempt, deadline, **kwargs):
            attempts.append((n, worktree, attempt, deadline))
            result = next(results)
            if len(attempts) == 1 and not bounce:
                boundary()
            return result

        reviews = iter([
            ("REVISE", "## Required fixes\n- Correct the returned value.", False),
            ("APPROVE", "ok", False),
        ] if bounce else [("APPROVE", "ok", False)])

        def review(*args):
            result = next(reviews)
            if result[0] == "REVISE":
                boundary()
            return result

        reviewer = mock.Mock(side_effect=review)
        issue = {"number": 7, "title": "ticket", "labels": [{"name": "ready-for-agent"}]}
        with mock.patch.object(dispatch.runner, "preflight", return_value=None), \
                mock.patch.multiple(
                    dispatch, MAX_ATTEMPTS=2,
                    run=mock.Mock(side_effect=commands),
                    observe_owner_requeue=mock.Mock(),
                    record_worker_selection=mock.Mock(return_value="default"),
                    record_claim_decision=mock.Mock(), admit_plan=mock.Mock(return_value=None),
                    ensure_worktree=mock.Mock(return_value=wt),
                    agent_lease=mock.Mock(return_value=None),
                    sync_staged=mock.Mock(return_value=None),
                    refresh_requeue_context=mock.Mock(return_value=""),
                    pending_risk_requeue_head=mock.Mock(return_value=None),
                    worker_round=mock.Mock(side_effect=worker),
                    push_and_pr=mock.Mock(return_value=True),
                    push_agent=mock.Mock(return_value="head-2"), record_risk=mock.Mock(),
                    pr_gate_and_review=reviewer,
                    pr_comment=mock.Mock(), approve_pr=mock.DEFAULT, escalate=mock.DEFAULT,
                ) as patched:
            dispatch.process_ticket(issue, 1, False)
        if overrun:
            patched["approve_pr"].assert_not_called()
            patched["escalate"].assert_called_once()
            self.assertEqual(patched["escalate"].call_args.kwargs["code"], "budget")
            self.assertEqual([a[2] for a in attempts], [1])
        else:
            patched["escalate"].assert_not_called()
            patched["approve_pr"].assert_called_once_with(7, "head-2")
            self.assertEqual(attempts, [
                (7, wt, 1, 160.0), (7, wt, 3 if bounce else 2, 1060.0),
            ])
            self.assertEqual(reviewer.call_count, 2 if bounce else 1)
            rework = [r for r in self.rows() if r.get("event") == "review-rework"]
            self.assertEqual([(r["ticket"], r["head"], r["round"], r["deferred"])
                              for r in rework],
                             [(7, "head-1", 1, False)] if bounce else [])
        self.assertEqual(self.sleeps, [900])
        claims = [r for r in self.rows() if r.get("event") == "claimed"]
        self.assertEqual([(r["ticket"], r["generation"]) for r in claims], [(7, 0)])
        self.assertFalse(any(r.get("event") == "generation" for r in self.rows()))
        limits = [r for r in self.rows() if r.get("event") == "github-rate-limit"]
        self.assertEqual([r["ticket"] for r in limits], [7])

    def test_failed_worker_retries_at_budget_boundary_after_throttle(self):
        self.run_boundary(bounce=False)

    def test_revise_bounces_at_budget_boundary_after_throttle(self):
        self.run_boundary(bounce=True)

    def test_failed_worker_stops_just_after_budget_boundary(self):
        self.run_boundary(bounce=False, overrun=0.25)

    def test_revise_stops_just_after_budget_boundary(self):
        self.run_boundary(bounce=True, overrun=0.25)


class HostClaimThrottleStop(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep
    rows = GitHubRateLimits.rows
    receipt = GitHubRateLimits.receipt

    def stop_throttled_heartbeat(self, stage):
        self.events.unlink(missing_ok=True)
        claim = dispatch.HostClaim(7, {"id": 42, "nonce": "same-claim"})
        waiting = threading.Event()
        dispatcher_wait_released = threading.Event()
        stopped = threading.Event()
        real_wait = claim.stopped.wait
        scheduled = False
        errors = []
        error = ("GraphQL: API rate limit already exceeded\n"
                 "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 4600")

        def stop_wait(seconds):
            nonlocal scheduled
            if not scheduled:
                scheduled = True
                return False
            waiting.set()
            return real_wait(min(seconds, 1))

        def old_wait(seconds):
            waiting.set()
            return dispatcher_wait_released.wait(2)

        def ownership(n):
            if stage == "read":
                dispatch.run(["gh", "api", "repos/local/rate/issues/7/comments"])
            return claim.comment

        def stop():
            claim.stop()
            stopped.set()

        with mock.patch.object(claim.stopped, "wait", side_effect=stop_wait), \
                mock.patch.object(dispatch._CANCEL, "wait", side_effect=old_wait), \
                mock.patch.object(dispatch, "owned_host_claim", side_effect=ownership), \
                mock.patch.object(threading, "excepthook",
                                  side_effect=lambda args: errors.append(args.exc_value)), \
                mock.patch.object(dispatch, "_run", side_effect=[
                    subprocess.CalledProcessError(1, ["gh"], "", error),
                    AssertionError("stopped heartbeat retried a rejected command"),
                ]) as attempt, redirect_stdout(io.StringIO()):
            claim.thread.start()
            stopping = threading.Thread(target=stop)
            try:
                self.assertTrue(waiting.wait(2), "heartbeat never reached the throttle wait")
                stopping.start()
                self.assertTrue(stopped.wait(1), "cleanup blocked on the dispatcher-wide wait")
            finally:
                dispatcher_wait_released.set()
                claim.stop()
                if stopping.ident is not None:
                    stopping.join()
        self.assertFalse(claim.thread.is_alive())
        self.assertEqual(errors, [], "stopping must not retry or fail the heartbeat")
        self.assertEqual(attempt.call_count, 1)
        row = self.receipt()
        self.assertEqual((row["resource"], row["remaining"], row["reset"]),
                         ("graphql", 0, 4600))
        self.assertIn("already exceeded", row["error"])

    def test_stop_interrupts_throttled_ownership_read_and_patch_without_retry(self):
        for stage in ("read", "patch"):
            with self.subTest(stage=stage):
                self.stop_throttled_heartbeat(stage)

    def test_stop_after_ownership_read_prevents_patch_and_does_not_cancel_parent(self):
        GitHubRateLimits.fail(self, "unused", "")
        claim = dispatch.HostClaim(7, {"id": 42, "nonce": "same-claim"})

        def ownership(n):
            claim.stopped.set()
            return claim.comment

        with mock.patch.object(claim.stopped, "wait", side_effect=[False, True]), \
                mock.patch.object(dispatch, "owned_host_claim", side_effect=ownership), \
                redirect_stdout(io.StringIO()):
            claim.heartbeat()
        calls = json.loads(self.state.read_text()).get("calls", [])
        self.assertEqual(calls, [], "stopped heartbeat must not PATCH its claim")
        result = dispatch.run(["gh", "issue", "view", "7"])
        self.assertEqual(json.loads(result.stdout)["number"], 7)


class HostClaimThrottleOwnership(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep
    rows = GitHubRateLimits.rows
    receipt = GitHubRateLimits.receipt

    def refresh_after_throttle(self, replacement_host):
        dispatch.cfg.host_name = "tank"
        dispatch.cfg.claim_ttl = "30s"
        start = datetime(2026, 12, 7, tzinfo=UTC)
        claim = dispatch.HostClaim(7, {"id": 42, "nonce": "original"})
        original = {**claim.comment, "host": "tank", "created": start, "heartbeat": start}
        claims = [original]
        successful = []
        attempts = []
        waits = iter([False, False, False, True])

        def now():
            return start + timedelta(seconds=self.now - 100)

        def wait(seconds):
            if claim.stopped.is_set():
                return True
            stopped = next(waits)
            if len(attempts) == 1 and seconds == 60:
                self.sleep(seconds)
                if replacement_host:
                    claims.append({
                        "id": 43, "nonce": "replacement", "host": replacement_host,
                        "created": now(), "heartbeat": now(),
                    })
            return stopped

        def patch(command, *args):
            self.assertEqual(command[:5], [
                "gh", "api", "repos/local/rate/issues/comments/42", "--method", "PATCH",
            ])
            attempts.append(command)
            self.assertLessEqual(len(attempts), 2, "heartbeat retried without bound")
            if len(attempts) == 1:
                raise subprocess.CalledProcessError(
                    1, command, "", "gh: secondary rate limit\nRetry-After: 60\n"
                    "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1060",
                )
            successful.append(command[-1])
            claim.stopped.set()
            return subprocess.CompletedProcess(command, 0, "{}", "")

        with mock.patch.object(dispatch, "datetime", wraps=datetime) as clock, \
                mock.patch.dict(dispatch._HOST_CLAIMS, {7: claim}, clear=True), \
                mock.patch.object(dispatch, "host_claims", side_effect=lambda n: list(claims)), \
                mock.patch.object(claim.stopped, "wait", side_effect=wait), \
                mock.patch.object(dispatch, "_run", side_effect=patch), \
                redirect_stdout(io.StringIO()):
            clock.now.side_effect = lambda tz: now()
            claim.heartbeat()
            winner = dispatch.elected_host_claim(claims)

        self.assertEqual(self.sleeps, [60])
        self.receipt()
        if replacement_host:
            self.assertEqual(successful, [], "expired owner revived ahead of its replacement")
            self.assertEqual(len(attempts), 1)
            self.assertEqual(winner["nonce"], "replacement")
        else:
            self.assertEqual(successful, [
                f"body=Factory claim: host=tank nonce=original at={now().isoformat()}",
            ], "retried PATCH published the pre-throttle, expired timestamp")
            self.assertEqual(len(attempts), 2)

    def test_expired_heartbeat_rebuilds_timestamp_after_throttle(self):
        self.refresh_after_throttle(None)

    def test_expired_heartbeat_does_not_patch_after_replacement_during_throttle(self):
        for host in ("tank", "ultron"):
            with self.subTest(replacement_host=host):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.now = 100.0
                self.refresh_after_throttle(host)



class IntakeListThrottle(unittest.TestCase):
    setUp = GitHubRateLimits.setUp
    sleep = GitHubRateLimits.sleep
    fail = GitHubRateLimits.fail
    rows = GitHubRateLimits.rows
    receipt = GitHubRateLimits.receipt

    def test_needs_triage_list_retries_without_failing_the_pass(self):
        import argparse

        from factory import triage

        for recording in (False, True):
            for error, delay in (
                ("GraphQL: API rate limit already exceeded for user ID 339795455", 60),
                ("You have exceeded a secondary rate limit", 60),
                ("gh: secondary rate limit\nRetry-After: 12", 12),
            ):
                with self.subTest(recording=recording, error=error):
                    self.events.unlink(missing_ok=True)
                    self.sleeps.clear()
                    self.fail("issue list", error + f"\nAuthorization: Bearer {TOKEN}")
                    args = argparse.Namespace(issue=None, replay=None, dry_run=not recording)
                    with mock.patch.dict(triage.__dict__, cfg=dispatch.cfg), \
                            mock.patch.object(triage, "identity_mismatch", return_value=None), \
                            mock.patch.object(triage, "triage_issue") as model, \
                            mock.patch.object(dispatch, "escalate") as escalate, \
                            lifecycle.scope(self.events, "triage", lazy=True) as execution, \
                            redirect_stdout(io.StringIO()):
                        try:
                            result = triage.execute(args, execution if recording else None)
                        except SystemExit as exc:
                            self.assertEqual(exc.code, 0, "rate-limited triage list exited instead of retrying")
                        self.assertEqual(result, 0)
                    model.assert_not_called()
                    escalate.assert_not_called()
                    self.assertEqual(self.sleeps, [delay])
                    row = self.receipt()
                    self.assertEqual((row["resource"], row["remaining"], row["reset"],
                                      row["retry_after"]),
                                     ("graphql" if error.startswith("GraphQL") else None,
                                      None, None, 12 if delay == 12 else None))
                    self.assertNotIn("Authorization", row["error"])
                    calls = json.loads(self.state.read_text())["calls"]
                    lists = [call for call in calls if call[:2] == ["issue", "list"]]
                    self.assertEqual(len(lists), 2)
                    self.assertEqual(lists[0], lists[1])
                    self.assertIn("needs-triage", lists[0])
                    self.assertEqual(calls.count(["api", "rate_limit"]), 1)
                    exits = [row for row in self.rows() if row.get("kind") == "exit"]
                    self.assertTrue(all(row["outcome"] == "completed" for row in exits))

    def test_needs_triage_generic_failure_still_exits_without_wait(self):
        from factory import triage

        self.fail("issue list", "gh: permission denied", failures=5)
        with mock.patch.dict(triage.__dict__, cfg=dispatch.cfg), \
                lifecycle.scope(self.events, "triage") as execution, \
                mock.patch("sys.stderr", new=io.StringIO()), \
                self.assertRaises(SystemExit) as caught:
            triage.list_needs_triage(execution=execution)
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(json.loads(self.state.read_text())["calls"]), 1)
        self.assertFalse(any(row.get("event") == "github-rate-limit" for row in self.rows()))
        exit_row = next(row for row in self.rows() if row.get("kind") == "exit")
        self.assertEqual((exit_row["outcome"], exit_row["reason"]),
                         ("unknown", "github_command_failed"))

    def test_host_claim_pr_list_retries_the_same_probe_without_handoff(self):
        self.fail("pr list", "GraphQL: API rate limit already exceeded for user ID 339795455")
        claim = {"host": "tank"}
        with mock.patch.object(dispatch, "live_host_claims", return_value=[]), \
                mock.patch.object(dispatch, "elected_host_claim", return_value=claim), \
                mock.patch.object(dispatch, "escalate") as escalate, \
                lifecycle.scope(self.events, "dispatch"), redirect_stdout(io.StringIO()):
            self.assertIsNone(dispatch.host_claim_hold(7, {"labels": [], "assignees": []}, [claim]))
        escalate.assert_not_called()
        self.assertEqual(self.sleeps, [60])
        self.assertEqual(self.receipt()["resource"], "graphql")
        calls = json.loads(self.state.read_text())["calls"]
        lists = [call for call in calls if call[:2] == ["pr", "list"]]
        self.assertEqual(len(lists), 2)
        self.assertEqual(lists[0], lists[1])
        self.assertEqual(lists[0][lists[0].index("--head") + 1], "agent/7")
        self.assertEqual(calls.count(["api", "rate_limit"]), 1)

    def test_triage_command_returns_text_with_and_without_lifecycle(self):
        from factory import triage

        self.state.write_text("{}")
        for recording in (False, True):
            with self.subTest(recording=recording), \
                    mock.patch.dict(triage.__dict__, cfg=dispatch.cfg), \
                    lifecycle.scope(self.events, "triage") as execution:
                output = triage.gh("issue", "list", execution=execution if recording else None)
                self.assertEqual(output, "[]\n")
        self.assertEqual(self.sleeps, [])

    def test_triage_signal_failure_exits_without_retrying(self):
        from factory import triage

        (self.root / "bin/gh").write_text(
            f"#!{sys.executable}\nimport os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"
        )
        for recording in (False, True):
            with self.subTest(recording=recording):
                self.events.unlink(missing_ok=True)
                with mock.patch.dict(triage.__dict__, cfg=dispatch.cfg), \
                        mock.patch("sys.stderr", new=io.StringIO()), \
                        self.assertRaises(SystemExit) as caught, \
                        lifecycle.scope(self.events, "triage") as execution:
                    triage.gh("issue", "list", execution=execution if recording else None)
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(self.sleeps, [])
                self.assertFalse(any(row.get("event") == "github-rate-limit" for row in self.rows()))
                if recording:
                    result = next(row for row in self.rows() if row.get("kind") == "result")
                    self.assertEqual(result["returncode"], -signal.SIGTERM)
                    exit_row = next(row for row in self.rows() if row.get("kind") == "exit")
                    self.assertEqual((exit_row["outcome"], exit_row["reason"]),
                                     ("unknown", "github_command_failed"))

    def test_triage_interruption_reaps_child_and_releases_lifecycle_ownership(self):
        from factory import triage

        (self.root / "bin/gh").write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(30)\n"
        )
        children = []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        def reap():
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=2)

        self.addCleanup(reap)
        interrupt = KeyboardInterrupt("stop triage")
        with mock.patch.dict(triage.__dict__, cfg=dispatch.cfg), \
                mock.patch.object(subprocess, "_time", time.perf_counter), \
                mock.patch.object(subprocess, "Popen", side_effect=launch), \
                self.assertRaises(KeyboardInterrupt) as caught, \
                lifecycle.scope(self.events, "triage") as execution:
            register_child = execution.child

            def interrupt_after_registration(pid):
                register_child(pid)
                raise interrupt

            with mock.patch.object(execution, "child", side_effect=interrupt_after_registration):
                triage.gh("issue", "list", execution=execution)
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].returncode, -signal.SIGKILL)
        exits = [row for row in self.rows() if row.get("kind") == "child_exit"]
        self.assertEqual([row["child_process"]["pid"] for row in exits], [children[0].pid])
        self.assertEqual(self.sleeps, [])


if __name__ == "__main__":
    unittest.main()
