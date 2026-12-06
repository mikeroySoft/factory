"""Finite throttle consumers run before older persistent mocks in mutation fail-fast order."""
from __future__ import annotations

import io
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

from factory import dispatch, lifecycle
from tests import test_github_rate_limits as fixtures


class BoundedRetryConsumers(unittest.TestCase):
    setUp = fixtures.GitHubRateLimits.setUp
    sleep = fixtures.GitHubRateLimits.sleep

    def test_non_github_failure_is_delivered_without_retry(self):
        command = ["git", "fetch", "origin", "main"]
        error = "API rate limit exceeded"
        for check in (True, False):
            with self.subTest(check=check):
                failure = subprocess.CalledProcessError(1, command, "", error)
                result = subprocess.CompletedProcess(command, 1, "", error)
                response = failure if check else result
                with mock.patch.object(dispatch, "_run", side_effect=[
                    response, response, AssertionError("non-GitHub failure retried repeatedly"),
                ]) as attempt, redirect_stdout(io.StringIO()):
                    if check:
                        with self.assertRaises(subprocess.CalledProcessError) as caught:
                            dispatch.run(command)
                        self.assertIs(caught.exception, failure)
                    else:
                        self.assertIs(dispatch.run(command, check=False), result)
                self.assertEqual(attempt.call_count, 1)
                self.assertEqual(self.sleeps, [])
                self.assertFalse(self.events.exists())

    def test_unchecked_github_failure_is_returned_without_retry(self):
        command = ["gh", "issue", "view", "7"]
        failure = subprocess.CompletedProcess(command, 1, "", "gh: permission denied")
        with mock.patch.object(dispatch, "_run", side_effect=[
            failure, failure, AssertionError("unchecked GitHub failure retried repeatedly"),
        ]) as attempt:
            self.assertIs(dispatch.run(command, check=False), failure)
        self.assertEqual(attempt.call_count, 1)
        self.assertEqual(self.sleeps, [])
        self.assertFalse(self.events.exists())

    def test_dashboard_returns_success_instead_of_reading_it_repeatedly(self):
        from factory import dashboard

        for throttled in (False, True):
            with self.subTest(throttled=throttled):
                self.sleeps.clear()
                success = subprocess.CompletedProcess([], 0, '{"data":{"ready":true}}', "")
                limited = subprocess.CompletedProcess([], 1, "", "secondary rate limit")
                replies = ([limited] if throttled else []) + [
                    success, success, AssertionError("successful dashboard read retried repeatedly"),
                ]
                with lifecycle.scope(self.events, "manage", ticket=7), \
                        mock.patch.object(dashboard.subprocess, "run", side_effect=replies) as read, \
                        mock.patch.object(dispatch, "_run", side_effect=[
                            subprocess.CompletedProcess([], 0, "", ""),
                            AssertionError("diagnostic read repeated"),
                        ]) as probe, redirect_stdout(io.StringIO()):
                    self.assertEqual(dashboard.github(query="query { viewer { login } }"),
                                     {"ready": True})
                self.assertEqual(read.call_count, 1 + int(throttled))
                self.assertEqual(probe.call_count, int(throttled))
                self.assertEqual(self.sleeps, [60] if throttled else [])


class FiniteThrottleConsumers(unittest.TestCase):
    setUp = fixtures.GitHubRateLimits.setUp
    sleep = fixtures.GitHubRateLimits.sleep
    rows = fixtures.GitHubRateLimits.rows
    receipt = fixtures.GitHubRateLimits.receipt

    def retry(self, command, error, *, check=True, probe="", needs_probe=True):
        self.events.unlink(missing_ok=True)
        self.sleeps.clear()
        failed = subprocess.CalledProcessError(1, command, "", error) if check else (
            subprocess.CompletedProcess(command, 1, "", error))
        # Even a successful response can contain throttle words. Never retry it.
        success = subprocess.CompletedProcess(command, 0, '{"body":"API rate limit exceeded"}',
                                              "secondary rate limit")
        responses = [failed]
        if needs_probe:
            responses.append(subprocess.CompletedProcess(["gh", "api", "rate_limit"], 0, probe, ""))
        responses += [success, AssertionError("successful command retried")]
        with lifecycle.scope(self.events, "manage", ticket=7), redirect_stdout(io.StringIO()), \
                mock.patch.object(dispatch, "_run", side_effect=responses) as attempt:
            try:
                result = dispatch.run(command, check=check)
            except subprocess.CalledProcessError:
                self.fail("throttled command was not retried to its successful result")
            self.assertIs(result, success)
        self.assertEqual(attempt.call_count, len(responses) - 1)
        return self.receipt()

    def test_failures_not_owned_by_throttle_handling_preserve_their_result(self):
        for command, error in (
            (["/usr/bin/echo", "query"], "API rate limit exceeded"),
            (["/usr/bin/git", "fetch"], "secondary rate limit"),
            (["gh", "issue", "view", "7"], "gh: permission denied"),
        ):
            for check in (True, False):
                with self.subTest(command=command, check=check):
                    failure = subprocess.CalledProcessError(1, command, "partial", error)
                    result = subprocess.CompletedProcess(command, 1, "partial", error)
                    with mock.patch.object(dispatch, "_run", side_effect=[
                        failure if check else result, AssertionError("permanent failure retried"),
                    ]), mock.patch.object(dispatch._CANCEL, "wait") as wait, \
                            redirect_stdout(io.StringIO()):
                        if check:
                            with self.assertRaises(subprocess.CalledProcessError) as caught:
                                dispatch.run(command)
                            self.assertIs(caught.exception, failure)
                        else:
                            self.assertIs(dispatch.run(command, check=False), result)
                    wait.assert_not_called()

    def test_primary_and_secondary_retry_then_return_even_if_success_mentions_throttling(self):
        for error in ("GraphQL: API rate limit already exceeded for user ID 339795455",
                      "You have exceeded a secondary rate limit"):
            for check in (True, False):
                with self.subTest(error=error, check=check):
                    row = self.retry(["gh", "issue", "view", "7"], error, check=check)
                    self.assertEqual(row["error"], error)
                    self.assertEqual(row["resource"], "graphql" if error.startswith("GraphQL") else None)
                    self.assertEqual(self.sleeps, [60])
                    self.assertEqual(row["wait_until"], 1060)

    def test_resource_inference_uses_only_api_arguments_and_preserves_graphql_precedence(self):
        for command, expected in (
            (["gh"], None),
            (["gh", "alias", "list"], None),
            (["gh", "api"], "core"),
            (["gh", "api", "graphql"], "graphql"),
            (["gh", "api", "/search/issues"], "search"),
            (["gh", "api", "repos/local/rate"], "core"),
            (["search/gh", "api", "repos/local/rate"], "core"),
            (["gh", "api", "search/issues", "graphql"], "graphql"),
            (["gh", "api", "graphql", "search/issues"], "graphql"),
            # Decoded argv values must not depend on string interning.
            (["gh", b"api".decode(), b"graphql".decode()], "graphql"),
        ):
            with self.subTest(command=command):
                row = self.retry(command, "gh: API rate limit exceeded\n"
                                 "X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1100",
                                 needs_probe=False)
                self.assertEqual(row["resource"], expected)
                self.assertEqual((row["remaining"], row["reset"]), (0, 1100))
                self.assertEqual(self.sleeps, [100])

    def test_wait_hints_keep_positive_seconds_stale_fallback_and_hour_ceiling(self):
        for hint, delay in (("Retry-After: 1", 1), ("Retry-After: 0", 60),
                            ("Retry-After: 999999", 3600), ("X-RateLimit-Reset: 999", 60)):
            with self.subTest(hint=hint):
                row = self.retry(["gh", "issue", "view", "7"], "secondary rate limit\n" + hint)
                self.assertEqual(self.sleeps, [delay])
                self.assertEqual(row["wait_until"], 1000 + delay)

    def test_diagnostic_finishes_within_its_bound_or_leaves_budget_unknown(self):
        command = ["gh", "issue", "view", "7"]
        for duration, expected in ((4.5, (0, 1100)), (5.5, (None, None))):
            with self.subTest(duration=duration):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                success = subprocess.CompletedProcess(command, 0, '{"number":7}', "")
                responses = iter([
                    subprocess.CalledProcessError(1, command, "", "GraphQL: API rate limit exceeded"),
                    "probe", success, AssertionError("successful command retried"),
                ])

                def attempt(cmd, cwd, check, stdout, stderr, env, timeout,
                            responses=responses, duration=duration):
                    response = next(responses)
                    if isinstance(response, Exception):
                        raise response
                    if response == "probe":
                        self.now += min(duration, timeout)
                        if duration > timeout:
                            raise subprocess.TimeoutExpired(cmd, timeout)
                        return subprocess.CompletedProcess(cmd, 0,
                            '{"resources":{"graphql":{"remaining":0,"reset":1100}}}', "")
                    return response

                started = dispatch._budget_time()
                with lifecycle.scope(self.events, "manage", ticket=7), \
                        redirect_stdout(io.StringIO()), mock.patch.object(dispatch, "_run", side_effect=attempt):
                    try:
                        result = dispatch.run(command)
                    except subprocess.CalledProcessError:
                        self.fail("throttled read did not resume after its bounded diagnostic")
                    self.assertIs(result, success)
                row = self.receipt()
                self.assertEqual((row["remaining"], row["reset"]), expected)
                self.assertEqual(self.sleeps, [100 if expected[0] == 0 else 60])
                self.assertEqual(dispatch._budget_time(), started)


if __name__ == "__main__":
    unittest.main()
