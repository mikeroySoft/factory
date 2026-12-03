"""#999: transient frontier reads retry; failed handoff calls cannot kill manage."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from factory import config, dashboard, dispatch, handoff, lifecycle, manage
from tests.test_feedback import Provider
from tests.test_frontier import pr_row


class FrontierGithubFailures(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = config.Config(Path(tmp.name), "example/project", manager=["manager-stub"])
        dispatch.configure(self.cfg)
        self.cfg.factory.mkdir()
        dispatch.record("claimed", ticket=79)
        self.pr = pr_row()
        self.counts = Counter()
        self.fail_at = ("issue", "view")
        self.failures = 1
        self.error = "GraphQL: Something went wrong (HTTP 504)"
        self.crash = None
        self.transport = self.enterContext(mock.patch.object(dispatch, "_run", side_effect=self.fake_run))
        self.sleep = self.enterContext(mock.patch.object(dispatch.time, "sleep"))
        self.provider = Provider()
        self.provider.reviews = []
        self.provider.thread["isResolved"] = True
        self.provider.checks = []
        self.enterContext(mock.patch.object(dashboard, "github", side_effect=self.provider))

    def fake_run(self, cmd, cwd, check, stdout, stderr, env, timeout):
        key = tuple(cmd[1:3])
        self.counts[key] += 1
        if key == self.fail_at and self.counts[key] <= self.failures:
            if self.crash is not None:
                raise self.crash
            proc = subprocess.CompletedProcess(cmd, 1, "", self.error)
        else:
            if key == ("pr", "list"):
                value = [self.pr]
            elif key == ("issue", "view"):
                value = {"number": 79, "id": "I_79", "url": "https://github.com/example/project/issues/79",
                         "title": "Ticket", "body": "Scope", "labels": [], "state": "OPEN"}
            elif key == ("api", "repos/example/project"):
                value = {"id": "R_1"}
            elif key == ("pr", "checks") or key[0] == "api" and key[1].endswith("/timeline"):
                value = []
            else:
                raise AssertionError(cmd)
            proc = subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")
        if check:
            proc.check_returncode()
        return proc

    def failures_recorded(self):
        return [e for e in lifecycle.read_events(dispatch.EVENTS)
                if e.get("reason") == "pr_frontier_failed"]

    def test_frontier_504_then_success(self):
        manage.frontier_pass()
        self.assertEqual(self.counts[("pr", "checks")], 1)
        self.assertEqual(self.counts[self.fail_at], 3)  # retry plus observe_pr's issue identity read
        self.assertEqual(self.failures_recorded(), [])
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_frontier_exhausts_exactly_three_attempts(self):
        self.failures = 100
        manage.frontier_pass()
        self.assertEqual(self.counts[self.fail_at], 3)
        self.assertEqual(self.counts[("pr", "checks")], 0)
        self.assertEqual([e["outcome"] for e in self.failures_recorded()], ["mechanism_failure"])
        self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_initial_list_exhaustion_is_recorded(self):
        self.fail_at = ("pr", "list")
        self.failures = 100
        manage.frontier_pass()
        self.assertEqual(self.counts[self.fail_at], 3)
        self.assertEqual([e["outcome"] for e in self.failures_recorded()], ["mechanism_failure"])

    def test_server_errors_and_rate_limits_retry(self):
        for message in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 599", "HTTP 429",
                        "API rate limit exceeded", "You have exceeded a secondary rate limit",
                        "primary rate-limit exceeded", "You are being rate limited"):
            with self.subTest(message=message):
                self.error = message
                self.counts.clear()
                self.sleep.reset_mock()
                self.provider.heads = [self.pr["headRefOid"]] * 2
                manage.frontier_pass()
                self.assertEqual(self.counts[("pr", "checks")], 1)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1)])
                self.assertEqual(self.failures_recorded(), [])

    def test_nontransient_failures_are_not_retried(self):
        for message, crash in (("HTTP 400", None), ("HTTP 401", None), ("HTTP 403 Forbidden", None),
                               ("HTTP 404", None), ("bad JSON", ValueError("bad JSON")),
                               ("missing gh", OSError("missing gh"))):
            with self.subTest(message=message):
                self.error, self.crash = message, crash
                self.counts.clear()
                self.sleep.reset_mock()
                before = len(self.failures_recorded())
                manage.frontier_pass()
                self.assertEqual(self.counts[self.fail_at], 1)
                self.sleep.assert_not_called()
                self.assertEqual(len(self.failures_recorded()), before + 1)

    def test_graphql_non_200_status_retries_before_frontier_failure(self):
        for status in (500, 504, 599, 429):
            with self.subTest(status=status):
                self.error = f"non-200 OK status code: {status} Gateway Timeout body: upstream unavailable"
                self.counts.clear()
                self.sleep.reset_mock()
                self.provider.heads = [self.pr["headRefOid"]] * 2
                manage.frontier_pass()
                self.assertEqual(self.failures_recorded(), [])
                self.assertEqual(self.counts[("pr", "checks")], 1)
                self.assertEqual(self.sleep.call_args_list, [mock.call(1)])
        self.counts.clear()
        self.sleep.reset_mock()
        self.failures = 100
        manage.frontier_pass()
        self.assertEqual(self.counts[self.fail_at], 3)
        self.assertEqual(len(self.failures_recorded()), 1)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])

    def test_feedback_retries_share_the_collection_deadline(self):
        for durations, timeouts, sleeps, complete in (
            ((29,), [30], [], False),
            ((30,), [30], [], False),
            ((31,), [30], [], False),
            ((27.5,), [30, 1.5], [1], True),
            ((26, 2), [30, 3], [1], False),
        ):
            with self.subTest(durations=durations):
                self.failures = 0
                self.provider.heads = [self.pr["headRefOid"]] * 2
                now = [100.0]
                attempts = []
                self.sleep.reset_mock()
                self.sleep.side_effect = lambda seconds, now=now: now.__setitem__(0, now[0] + seconds)

                def read(*, now=now, attempts=attempts, durations=durations, **kwargs):
                    attempts.append(kwargs["timeout"])
                    if len(attempts) <= len(durations):
                        now[0] += durations[len(attempts) - 1]
                        raise RuntimeError("non-200 OK status code: 504 Gateway Timeout")
                    return self.provider(**kwargs)

                with mock.patch.object(manage.time, "monotonic", side_effect=lambda now=now: now[0]), \
                     mock.patch.object(dashboard, "github", side_effect=read):
                    result = manage.observe_pr(self.pr, 79, lifecycle.read_events(dispatch.EVENTS))
                self.assertEqual(attempts[:len(timeouts)], timeouts)
                self.assertEqual(self.sleep.call_args_list, [mock.call(s) for s in sleeps])
                if complete:
                    self.assertTrue(all(c["status"] == "complete" for c in result["coverage"].values()))
                    self.assertLessEqual(now[0], 130)
                else:
                    self.assertIn("timeout", {e["code"] for e in result["errors"]})

    def test_expired_read_does_not_contact_provider(self):
        for now in (130, 131):
            with self.subTest(now=now):
                read = mock.Mock()
                with mock.patch.object(dispatch.time, "monotonic", return_value=now), \
                     self.assertRaises(TimeoutError):
                    dispatch.retry_github_read(read, deadline=130)
                read.assert_not_called()
        self.sleep.assert_not_called()

    def test_retry_accepts_a_named_read_without_replaying_success(self):
        read = mock.Mock(side_effect=[
            subprocess.CalledProcessError(1, ["gh", "pr", "view", "80"], stderr="HTTP 504"),
            subprocess.CompletedProcess(["gh"], 0, '{"number":80}', ""),
        ])
        result = dispatch.retry_github_read(read=read)
        self.assertEqual((result.returncode, result.stdout), (0, '{"number":80}'))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_feedback_remaining_timeout_with_a_recent_monotonic_origin(self):
        self.failures = 0
        now = [1.0]
        timeouts = []
        self.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)

        def read(**kwargs):
            timeouts.append(kwargs["timeout"])
            if len(timeouts) == 1:
                now[0] += 3
                raise RuntimeError("HTTP 504")
            return self.provider(**kwargs)

        with mock.patch.object(manage.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(dashboard, "github", side_effect=read):
            result = manage.observe_pr(self.pr, 79, lifecycle.read_events(dispatch.EVENTS))
        self.assertEqual(timeouts[0], 30)
        self.assertTrue(all(timeout == 26 for timeout in timeouts[1:]))
        self.assertTrue(all(c["status"] == "complete" for c in result["coverage"].values()))
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_feedback_backoff_does_not_reset_budget_for_later_sources(self):
        from factory import feedback

        self.failures = 0
        now = [100.0]
        attempts = []
        self.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)

        def read(**kwargs):
            attempts.append((kwargs.get("query"), kwargs["timeout"]))
            if kwargs.get("query") == feedback.HEAD_QUERY and len(attempts) == 1:
                now[0] += 28
            if kwargs.get("query") == feedback.REVIEW_QUERY:
                now[0] += 1
                raise RuntimeError("HTTP 504")
            return self.provider(**kwargs)

        with mock.patch.object(manage.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(dashboard, "github", side_effect=read):
            result = manage.observe_pr(self.pr, 79, lifecycle.read_events(dispatch.EVENTS))
        self.assertEqual([timeout for query, timeout in attempts if query == feedback.REVIEW_QUERY], [2])
        self.sleep.assert_not_called()
        self.assertIn("timeout", result["coverage"]["reviews"]["reason"])
        self.assertLessEqual(now[0], 130)

    def test_unchecked_checks_read_retries_before_becoming_empty_evidence(self):
        self.fail_at = ("pr", "checks")
        manage.frontier_pass()
        self.assertEqual(self.counts[self.fail_at], 2)
        self.assertEqual(self.failures_recorded(), [])
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)])

    def test_feedback_transport_retries_each_read_without_replaying_collection(self):
        self.failures = 0
        reads = Counter()

        def read(**kwargs):
            key = kwargs.get("query") or kwargs.get("endpoint")
            reads[key] += 1
            if reads[key] == 1:
                raise RuntimeError("GraphQL: Something went wrong (HTTP 504)")
            return self.provider(**kwargs)

        with mock.patch.object(dashboard, "github", side_effect=read):
            manage.frontier_pass()
        self.assertEqual(self.counts[("pr", "checks")], 1)
        self.assertEqual(len(self.provider.calls), 6)
        self.assertEqual(self.sleep.call_count, 5)
        self.assertEqual(self.failures_recorded(), [])

    def test_uncertain_mutation_is_not_retried_and_scope_is_restored(self):
        self.fail_at = ("issue", "comment")
        self.failures = 100
        with mock.patch.object(manage, "undelivered", return_value=[
            {"kind": "review", "source_updated_at": "", "evidence_id": "r", "source_revision": "1"}
        ]), mock.patch.object(manage, "feedback_packet", return_value="feedback"), mock.patch.object(
            dispatch, "escalate", side_effect=lambda *a, **k: dispatch.run(["gh", "issue", "comment", "79"])
        ):
            manage.frontier_pass()
        self.assertEqual(self.counts[self.fail_at], 1)
        self.sleep.assert_not_called()
        self.assertEqual(len(self.failures_recorded()), 1)
        self.fail_at = ("issue", "view")
        self.counts.clear()
        with self.assertRaises(subprocess.CalledProcessError):
            dispatch.gh_json(["issue", "view", "79"])
        self.assertEqual(self.counts[self.fail_at], 1)


class HandoffGithubFailures(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = config.Config(Path(tmp.name), "example/project")
        dispatch.configure(self.cfg)
        self.cfg.factory.mkdir()
        self.error = subprocess.CalledProcessError(1, ["gh", "issue", "list"], stderr="HTTP 504")

    def test_manage_contains_handoff_list_504(self):
        with mock.patch.object(dispatch, "gh_json", side_effect=self.error) as read:
            manage.manage_pass()
        self.assertEqual(read.call_count, 1)
        failures = [e for e in lifecycle.read_events(dispatch.EVENTS) if e.get("kind") == "exit"]
        self.assertEqual([(e["outcome"], e["reason"]) for e in failures],
                         [("mechanism_failure", "github_command_failed")])

    def test_per_issue_read_or_publication_failure_does_not_stop_later_issue(self):
        for failing in ("initiative", "observe", "timeline", "publish"):
            with self.subTest(failing=failing):
                dispatch.EVENTS.unlink(missing_ok=True)
                for n in (79, 80):
                    dispatch.record("escalate", ticket=n, reason="gate failed", packet="packet", round=1)
                    if failing == "timeline":
                        dispatch.record("handoff", ticket=n, request=f"{n}/1", token=f"token{n}", target="owner")
                route = {"route": {"status": "owned", "owner": "owner", "candidates": [],
                                   "verification": "verified"}, "pr_url": None}

                def initiative(n, failing=failing):
                    if n == 79 and failing == "initiative":
                        raise self.error
                    return False

                def observe(cfg, n, escalation, failing=failing, route=route, *, missing_pr=False):
                    if n == 79 and failing == "observe":
                        raise self.error
                    return route

                def timeline(n):
                    if n == 79:
                        raise self.error
                    return []

                def publish(cmd, **kwargs):
                    if cmd[3] == "79":
                        raise self.error
                    return subprocess.CompletedProcess(cmd, 0, "https://github.com/example/project/issues/80#issuecomment-1", "")

                with mock.patch.object(dispatch, "gh_json", return_value=[{"number": 79}, {"number": 80}]), \
                     mock.patch.object(dispatch, "initiative_kind", side_effect=initiative), \
                     mock.patch.object(handoff, "observe", side_effect=observe), \
                     mock.patch.object(handoff, "timeline", side_effect=timeline), \
                     mock.patch.object(handoff, "compose", return_value="request"), \
                     mock.patch.object(handoff, "mentions", return_value=["owner"]), \
                     mock.patch.object(dispatch, "run", side_effect=publish):
                    manage.manage_pass()
                receipts = [e for e in lifecycle.read_events(dispatch.EVENTS)
                            if e.get("event") == "comment" and e.get("kind") == "handoff"]
                self.assertEqual([e["ticket"] for e in receipts], [80])

    def test_routing_read_failure_skips_issue_and_handles_later_issue(self):
        from factory import plan
        from factory.evidence import EvidenceError

        for failed_endpoint in ("repos/example/project", "repos/example/project/issues/79"):
            with self.subTest(failed_endpoint=failed_endpoint):
                dispatch.EVENTS.unlink(missing_ok=True)
                for n in (79, 80):
                    dispatch.record("escalate", ticket=n, reason="gate failed", packet="packet", round=1)
                calls = Counter()

                def read(endpoint, deadline, *, calls=calls, failed_endpoint=failed_endpoint):
                    calls[endpoint] += 1
                    if endpoint == failed_endpoint and calls[endpoint] == 1:
                        raise EvidenceError("github_unavailable", "HTTP 504", endpoint)
                    if endpoint == "repos/example/project":
                        return {"owner": {"type": "Organization"}}, False
                    n = int(endpoint.rsplit("/", 1)[1])
                    return {"number": n, "body": "**Decision owner**\n@example/pm"}, False

                def gh_json(cmd):
                    if cmd[:2] == ["issue", "list"]:
                        return [{"number": 79}, {"number": 80}]
                    self.assertEqual(cmd[:2], ["pr", "view"])
                    return {"url": "https://github.com/example/project/pull/81", "files": []}

                def publish(cmd, **kwargs):
                    return subprocess.CompletedProcess(
                        cmd, 0, f"https://github.com/example/project/issues/{cmd[3]}#issuecomment-1", ""
                    )

                with (
                    mock.patch.object(dispatch, "gh_json", side_effect=gh_json),
                    mock.patch.object(dispatch, "initiative_kind", return_value=False),
                    mock.patch.object(plan, "github_read", side_effect=read),
                    mock.patch.object(plan, "config_revision", return_value={}),
                    mock.patch.object(dispatch, "run", side_effect=publish) as publication,
                ):
                    manage.manage_pass()
                rows = lifecycle.read_events(dispatch.EVENTS)
                self.assertEqual([e["ticket"] for e in rows if e.get("event") == "handoff"], [80])
                receipts = [e for e in rows if e.get("event") == "comment" and e.get("kind") == "handoff"]
                self.assertEqual([(e["ticket"], e["target"]) for e in receipts], [(80, "@example/pm")])
                self.assertEqual([c.args[0][3] for c in publication.call_args_list], ["80"])
                failures = [e for e in rows if e.get("kind") == "exit"
                            and e.get("reason") == "github_command_failed"]
                self.assertEqual([(e["ticket"], e["outcome"]) for e in failures], [(79, "mechanism_failure")])

    def test_failed_pr_link_read_does_not_guess_a_route(self):
        with (
            mock.patch.object(dispatch, "gh_json", side_effect=self.error),
            mock.patch("factory.plan.Reader") as reader,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            handoff.observe(self.cfg, 79, {"reason": "gate failed"})
        reader.assert_not_called()


class FrontierReadIsolation(unittest.TestCase):
    def test_only_safe_reads_retry_and_nonfrontier_commands_do_not(self):
        reads = (
            ["gh", "pr", "view", "80"],
            ["gh", "api", "repos/example/project"],
            ["gh", "api", "--paginate", "--slurp", "repos/example/project/issues/79/comments"],
            ["gh", "api", "--method", "GET", "repos/example/project", "-f", "page=1"],
            ["gh", "api", "graphql", "-f", "query=query { viewer { login } }"],
        )
        mutations = (
            ["gh", "issue", "comment", "79"],
            ["gh", "issue", "edit", "79"],
            ["gh", "api", "repos/example/project/issues", "-f", "title=Ticket"],
            ["gh", "api", "--method", "POST", "repos/example/project/issues"],
            ["gh", "api", "--method=DELETE", "repos/example/project/issues/79"],
            ["gh", "api", "graphql", "-f", "query=mutation { addComment(input: {}) { clientMutationId } }"],
            ["gh", "api", "graphql", "--input", "mutation.json"],
        )
        def launch(cmd, cwd, check, *args):
            result = subprocess.CompletedProcess(cmd, 1, "", "HTTP 504")
            if check:
                result.check_returncode()
            return result

        for cmd in (*reads, *mutations):
            with (
                self.subTest(cmd=cmd),
                mock.patch.object(dispatch, "_run", side_effect=launch) as run,
                mock.patch.object(dispatch.time, "sleep") as sleep,
            ):
                with dispatch.retry_github_reads(), self.assertRaises(subprocess.CalledProcessError):
                    dispatch.run(cmd)
                self.assertEqual(run.call_count, 3 if cmd in reads else 1)
                self.assertEqual(sleep.call_args_list, [mock.call(1), mock.call(2)] if cmd in reads else [])
                run.reset_mock()
                with self.assertRaises(subprocess.CalledProcessError):
                    dispatch.run(cmd)
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
