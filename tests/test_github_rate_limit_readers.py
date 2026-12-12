"""Rate-limit retries preserve bounded reader deadlines and ordinary failures."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from factory import dashboard, dispatch, evidence, lifecycle, plan
from tests import test_github_rate_limits as rate_limits

PULL_RESPONSE = {
    "data": {
        "repository": {
            "pullRequests": {
                "nodes": [],
                "pageInfo": {"hasNextPage": False},
            }
        }
    }
}


class GitHubRateLimitReaders(unittest.TestCase):
    setUp = rate_limits.GitHubRateLimits.setUp
    sleep = rate_limits.GitHubRateLimits.sleep
    fail = rate_limits.GitHubRateLimits.fail
    rows = rate_limits.GitHubRateLimits.rows
    receipt = rate_limits.GitHubRateLimits.receipt

    def wait_once(self):
        self.fail("api search/issues", "API rate limit exceeded")
        with lifecycle.scope(self.events, "manage", ticket=7):
            dispatch.run(["gh", "api", "search/issues"])

    def test_stdout_rate_limit_text_does_not_hide_evidence_graphql_failure(self):
        result = {"sources": [], "errors": [], "ok": True, "coverage": {"notices": []}}
        reader = evidence.GitHub({"repository": "local/rate"}, result, self.now + 90)
        self.fail(
            "api --hostname",
            "GraphQL: permission denied",
            error_out="API rate limit already exceeded",
        )

        with lifecycle.scope(self.events, "manage", ticket=7):
            self.assertEqual(reader.pull_candidates("Pull requests"), ([], True))

        self.assertEqual(result["errors"], [{
            "source": "graphql:repos/local/rate/pullRequests",
            "scope": "repository",
            "code": "github_unavailable",
        }])
        self.assertFalse(result["ok"])
        self.assertFalse(self.sleeps)
        self.assertFalse(any(row.get("event") == "github-rate-limit" for row in self.rows()))

    def test_stdout_rate_limit_text_does_not_hide_dashboard_failure(self):
        self.fail(
            "api graphql",
            "GraphQL: permission denied",
            error_out="API rate limit already exceeded",
        )

        with lifecycle.scope(self.events, "manage", ticket=7), self.assertRaisesRegex(
            RuntimeError, "permission denied"
        ):
            dashboard.github(query="query { viewer { login } }")

        self.assertFalse(self.sleeps)
        self.assertFalse(any(row.get("event") == "github-rate-limit" for row in self.rows()))

    def test_evidence_retry_extends_deadline_by_only_the_new_wait(self):
        self.wait_once()
        self.fail("api --hostname", "API rate limit exceeded", result={})
        real_wait = dispatch._github_rate_wait

        def wait_then_spend_reader_time(*args):
            waited = real_wait(*args)
            self.now += 2
            return waited

        with lifecycle.scope(self.events, "manage", ticket=7), \
                mock.patch.object(dispatch, "_github_rate_wait", side_effect=wait_then_spend_reader_time), \
                self.assertRaises(evidence.EvidenceError) as caught:
            evidence.github_read("repos/local/rate/issues/7", self.now + 1)

        self.assertEqual(caught.exception.code, "collection_timeout")

    def test_evidence_readers_keep_only_wait_time_outside_their_deadlines(self):
        self.wait_once()
        result = {"sources": [], "errors": [], "ok": True, "coverage": {"notices": []}}
        reader = evidence.GitHub({"repository": "local/rate"}, result, self.now + 1)
        self.wait_once()
        self.state.write_text(json.dumps({"result": PULL_RESPONSE}))

        self.assertEqual(reader.fetch("issues/7"), PULL_RESPONSE)
        self.now += 2
        with self.assertRaises(evidence.EvidenceError) as caught:
            reader.fetch("issues/8")
        self.assertEqual(caught.exception.code, "collection_timeout")
        self.assertEqual(reader.pull_candidates("Pull requests"), ([], True))
        self.assertEqual(result["errors"][-1]["code"], "collection_timeout")

    def test_plan_reader_keeps_only_wait_time_outside_its_deadline(self):
        self.wait_once()
        result = {"sources": []}
        reader = plan.Reader(dispatch.cfg, result)
        self.wait_once()
        self.state.write_text(json.dumps({"result": {"number": 7}}))

        self.assertEqual(reader.fetch("first", "issues/7"), {"number": 7})
        self.now += plan.READ_SECONDS + 1
        with self.assertRaises(evidence.EvidenceError) as caught:
            reader.fetch("second", "issues/8")
        self.assertEqual(caught.exception.code, "collection_timeout")


class ReaderSurvivorCoverage(unittest.TestCase):
    setUp = rate_limits.GitHubRateLimits.setUp
    sleep = rate_limits.GitHubRateLimits.sleep

    def test_dashboard_permission_error_retains_text_diagnostic(self):
        rate_limits.GitHubRateLimits.fail(self, "api graphql", "gh: permission denied")
        with lifecycle.scope(self.events, "manage", ticket=7), \
                self.assertRaises(RuntimeError) as caught:
            dashboard.github(query="query { viewer { login } }")
        self.assertEqual(caught.exception.args, ("gh: permission denied",))
        self.assertEqual(self.sleeps, [])

    def test_pull_candidates_preserves_deadline_after_prior_waits(self):
        def wait_once():
            rate_limits.GitHubRateLimits.fail(self, "api search/issues", "API rate limit exceeded")
            dispatch.run(["gh", "api", "search/issues"])

        result = {"sources": [], "errors": [], "ok": True, "coverage": {"notices": []}}
        with lifecycle.scope(self.events, "manage", ticket=7):
            wait_once()
            reader = evidence.GitHub({"repository": "local/rate"}, result, self.now + 1)
            wait_once()
            self.state.write_text(json.dumps({"result": PULL_RESPONSE}))
            self.assertEqual(reader.pull_candidates("Pull requests"), ([], False))
            self.assertEqual(result["errors"], [])
            self.now += 2
            self.assertEqual(reader.pull_candidates("Pull requests"), ([], True))
        self.assertEqual(result["errors"][-1]["code"], "collection_timeout")
        self.assertEqual(self.sleeps, [60, 60])

    def test_evidence_consumers_preserve_json_and_text_modes(self):
        self.state.write_text(json.dumps({"result": {"body": "ticket"}}))
        endpoint = "repos/local/rate/issues/7"
        self.assertEqual(evidence.github_read(endpoint, self.now + 1),
                         ({"body": "ticket"}, False))
        text, truncated = evidence.github_read(endpoint, self.now + 1, text=True)
        self.assertIsInstance(text, str)
        self.assertEqual(json.loads(text), {"body": "ticket"})
        self.assertFalse(truncated)


class RuntimeThrottleReceipt(unittest.TestCase):
    setUp = rate_limits.GitHubRateLimits.setUp
    sleep = rate_limits.GitHubRateLimits.sleep

    def test_runtime_receipt_preserves_rate_limit_reason_and_until(self):
        from factory import runtime_events

        rate_limits.GitHubRateLimits.fail(
            self, "api graphql", "GraphQL: API rate limit already exceeded\nRetry-After: 12")
        snapshots = []

        def waiting(seconds):
            snapshots.append(runtime_events.project(self.events))
            self.sleep(seconds)

        with lifecycle.scope(self.events, "manage", ticket=7), \
                mock.patch.object(dispatch._CANCEL, "wait", side_effect=waiting):
            dispatch.run(["gh", "api", "graphql"])
        wait = next(row["wait"] for row in snapshots[0]["events"] if row["kind"] == "wait")
        self.assertEqual(wait, {
            "reason": "github_rate_limit", "mode": "blocking", "resource": None,
            "details": {"until": 1012.0},
        })
        self.assertFalse(any(row["wait"] for row in runtime_events.project(self.events)["executions"]))

    def test_runtime_until_accepts_only_bounded_numeric_deadlines(self):
        from factory import runtime_events

        for until, expected in (
            (0, {"until": 0}), (1012, {"until": 1012}), (1012.5, {"until": 1012.5}),
            (None, {}), (True, {}), ("1012", {}), (-1, {}), (2**63, {}),
            (-0.5, {}), (1e100, {}),
        ):
            with self.subTest(until=until):
                self.events.unlink(missing_ok=True)
                with lifecycle.scope(self.events, "manage", ticket=7) as execution:
                    execution.wait("github_rate_limit", until=until, private="not projected")
                wait = next(row["wait"] for row in runtime_events.project(self.events)["events"]
                            if row["kind"] == "wait")
                self.assertEqual(wait["details"], expected)

    def test_runtime_until_preserves_upper_half_of_valid_integer_deadlines(self):
        from factory import runtime_events

        for until in (2**62, 2**63 - 1):
            with self.subTest(until=until):
                self.events.unlink(missing_ok=True)
                with lifecycle.scope(self.events, "manage", ticket=7) as execution:
                    execution.wait("github_rate_limit", until=until)
                wait = next(row["wait"] for row in runtime_events.project(self.events)["events"]
                            if row["kind"] == "wait")
                self.assertEqual(wait["details"], {"until": until})



if __name__ == "__main__":
    unittest.main()
