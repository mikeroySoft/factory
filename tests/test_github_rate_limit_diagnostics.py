"""Consumer-visible diagnostics for GitHub throttle receipts."""
from __future__ import annotations

import contextvars
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch
from tests import test_github_rate_limits as rate_fixture


class GitHubRateLimitDiagnostics(unittest.TestCase):
    setUp = rate_fixture.GitHubRateLimits.setUp
    sleep = rate_fixture.GitHubRateLimits.sleep
    fail = rate_fixture.GitHubRateLimits.fail
    rows = rate_fixture.GitHubRateLimits.rows
    receipt = rate_fixture.GitHubRateLimits.receipt

    def throttle(self, cmd, error="gh: API rate limit exceeded", probe="", **extra):
        self.events.unlink(missing_ok=True)
        self.sleeps.clear()
        self.fail(" ".join(cmd[1:3]), error, probe, **extra)
        dispatch.run(cmd)
        return self.receipt()

    def test_resource_is_inferred_from_api_argv(self):
        cases = (
            (["gh", "api", "graphql"], "graphql"),
            (["gh", "api", "repos/local/rate"], "core"),
            (["gh", "api", "/search/issues"], "search"),
        )
        for cmd, expected in cases:
            with self.subTest(cmd=cmd):
                row = self.throttle(
                    cmd,
                    "gh: API rate limit exceeded\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: 1100",
                )
                self.assertEqual(row["resource"], expected)
                self.assertEqual((row["remaining"], row["reset"]), (0, 1100))

    def test_unique_exhausted_probe_resource_is_inferred(self):
        probe = json.dumps({"resources": {
            "graphql": {"remaining": 8, "reset": 1200},
            "core": {"remaining": 0, "reset": 1100},
            "search": {"remaining": 2, "reset": 1300},
        }})
        row = self.throttle(["gh", "issue", "comment", "7"], probe=probe)
        self.assertEqual((row["resource"], row["remaining"], row["reset"]),
                         ("core", 0, 1100))

    def test_probe_without_one_exhausted_resource_stays_unknown(self):
        resources = (
            {"graphql": {"remaining": 1}, "core": {"remaining": 2}},
            {"graphql": {"remaining": 0}, "core": {"remaining": 0}},
        )
        for budgets in resources:
            with self.subTest(resources=budgets):
                row = self.throttle(
                    ["gh", "issue", "comment", "7"],
                    probe=json.dumps({"resources": budgets}),
                )
                self.assertIsNone(row["resource"])
                self.assertIsNone(row["remaining"])
                self.assertIsNone(row["reset"])

    def test_blank_failed_throttled_and_terminated_probes_are_ignored(self):
        budget = json.dumps({"resources": {"core": {"remaining": 0, "reset": 1100}}})
        cases = (
            ("blank", " ", 0, ""),
            ("failed", budget, 1, ""),
            ("throttled", budget, 1, "API rate limit exceeded"),
            ("terminated", budget, -15, ""),
        )
        real_run = dispatch._run
        for label, stdout, returncode, stderr in cases:
            with self.subTest(probe=label):
                def run(cmd, *args, response=(returncode, stdout, stderr), **kwargs):
                    if cmd == ["gh", "api", "rate_limit"]:
                        return subprocess.CompletedProcess(cmd, *response)
                    return real_run(cmd, *args, **kwargs)

                with mock.patch.object(dispatch, "_run", side_effect=run):
                    row = self.throttle(["gh", "issue", "comment", "7"])
                self.assertIsNone(row["resource"])
                self.assertIsNone(row["remaining"])
                self.assertIsNone(row["reset"])

    def test_successful_probe_supplies_api_budget_but_real_failed_probe_does_not(self):
        probe = json.dumps({"resources": {"graphql": {"remaining": 0, "reset": 1100}}})
        for probe_exit, expected in ((0, (0, 1100)), (1, (None, None))):
            with self.subTest(probe_exit=probe_exit):
                row = self.throttle(
                    ["gh", "api", "graphql"],
                    probe=probe,
                    probe_exit=probe_exit,
                )
                self.assertEqual(row["resource"], "graphql")
                self.assertEqual((row["remaining"], row["reset"]), expected)

    def test_headers_and_probe_fill_only_the_missing_budget_field(self):
        probe = json.dumps({"resources": {"core": {"remaining": 3, "reset": 1200}}})
        cases = (
            ("X-RateLimit-Remaining: 4", (4, 1200)),
            ("X-RateLimit-Reset: 1100", (3, 1100)),
        )
        for header, expected in cases:
            with self.subTest(header=header):
                row = self.throttle(
                    ["gh", "api", "repos/local/rate"],
                    f"gh: API rate limit exceeded\n{header}",
                    probe,
                )
                self.assertEqual((row["remaining"], row["reset"]), expected)

    def test_json_budget_numbers_reject_bool_negative_and_int64_boundary(self):
        values = (
            (True, None), (-1, None), (2**63, None), (2**63 + 1, None),
            (2**63 - 1, 2**63 - 1),
        )
        for field in ("remaining", "reset"):
            for value, expected in values:
                with self.subTest(field=field, value=value):
                    budget = {field: value}
                    row = self.throttle(
                        ["gh", "issue", "comment", "7"],
                        "gh: API rate limit exceeded\nX-RateLimit-Resource: core",
                        json.dumps({"resources": {"core": budget}}),
                    )
                    self.assertEqual(row[field], expected)

    def test_retry_after_dates_and_stale_numeric_hints_fall_back_safely(self):
        cases = (
            ("Retry-After: Thu, 01 Jan 1970 00:15:00 GMT", 0, 60),
            ("Retry-After: Thu, 01 Jan 1970 00:16:40 GMT", 0, 60),
            ("Retry-After: Thu, 01 Jan 1970 00:17:10 GMT", 30, 30),
            ("Retry-After: 0", 0, 60),
            ("X-RateLimit-Reset: 999", None, 60),
        )
        for hint, retry_after, delay in cases:
            with self.subTest(hint=hint):
                row = self.throttle(
                    ["gh", "api", "repos/local/rate"],
                    f"gh: API rate limit exceeded\n{hint}",
                )
                self.assertEqual(row["retry_after"], retry_after)
                self.assertEqual(self.sleeps, [delay])

    def test_error_keeps_indented_text_but_removes_headers_and_folds(self):
        row = self.throttle(
            ["gh", "api", "repos/local/rate"],
            "  GraphQL: API rate limit exceeded\n"
            "  ordinary indented detail\n"
            "X-Request-Id: private\n"
            "  folded private continuation\n"
            "ordinary explanation\n"
            "\tindented explanation continuation\n"
            "X-RateLimit-Remaining: 0\n"
            "X-RateLimit-Reset: 1100",
        )
        self.assertEqual(
            row["error"],
            "  GraphQL: API rate limit exceeded\n"
            "  ordinary indented detail\n"
            "ordinary explanation\n"
            "\tindented explanation continuation",
        )


    def test_budget_clock_in_fresh_context_deducts_only_throttle_waits(self):
        context = contextvars.Context()
        self.assertEqual(context.run(dispatch._budget_time), 100)

        context.run(
            self.throttle,
            ["gh", "api", "repos/local/rate"],
            "gh: API rate limit exceeded\nRetry-After: 17",
        )
        self.assertEqual(context.run(dispatch._budget_time), 100)

        self.now += 3
        self.assertEqual(context.run(dispatch._budget_time), 103)


    def test_absolute_noninterned_gh_command_waits_and_returns_retry_result(self):
        # CPython 3.12 interns Path components; value equality must not depend on that.
        class NonInternedPath(type(Path())):
            @property
            def name(self):
                return "".join(super().name)

        command = str(self.root / "bin" / "gh")
        self.assertIsNot(NonInternedPath(command).name, "gh")
        args = ["issue", "comment", "7"]
        for check in (True, False):
            with self.subTest(check=check):
                self.events.unlink(missing_ok=True)
                self.sleeps.clear()
                self.fail("issue comment", "gh: secondary rate limit", result={"posted": True})
                with mock.patch.object(dispatch, "Path", NonInternedPath):
                    result = dispatch.run([command, *args], check=check)
                assert result.returncode == 0
                assert json.loads(result.stdout) == {"posted": True}
                row = self.receipt()
                assert row["error"] == "gh: secondary rate limit"
                assert row["resource"] is None
                assert self.sleeps == [60]
                assert json.loads(self.state.read_text())["calls"] == [
                    args, ["api", "rate_limit"], args,
                ]

    def test_unknown_resource_probe_rejects_negative_missing_and_none_remaining(self):
        for budget in (
            {"remaining": -1, "reset": 1300},
            {"reset": 1300},
            {"remaining": None, "reset": 1300},
        ):
            for exhausted in (False, True):
                with self.subTest(budget=budget, exhausted=exhausted):
                    resources = {"graphql": budget}
                    if exhausted:
                        resources["core"] = {"remaining": 0, "reset": 1100}
                    row = self.throttle(
                        ["gh", "issue", "comment", "7"],
                        probe=json.dumps({"resources": resources}),
                    )
                    assert (row["resource"], row["remaining"], row["reset"]) == (
                        ("core", 0, 1100) if exhausted else (None, None, None)
                    )
                    assert row["retry_after"] is None
                    assert self.sleeps == [100 if exhausted else 60]


    def test_error_redacts_single_whitespace_header_folds_from_journal(self):
        for whitespace in (" ", "\t"):
            with self.subTest(whitespace=whitespace):
                row = self.throttle(
                    ["gh", "api", "repos/local/rate"],
                    "GraphQL: API rate limit exceeded\n"
                    "ordinary error detail\n"
                    "Authorization: private-header-token\n"
                    f"{whitespace}private-folded-token\n"
                    "ordinary explanation after header",
                )
                assert row["error"] == (
                    "GraphQL: API rate limit exceeded\n"
                    "ordinary error detail\n"
                    "ordinary explanation after header"
                ), row["error"]
                assert "private-header-token" not in self.events.read_text()
                assert "private-folded-token" not in self.events.read_text()


if __name__ == "__main__":

    unittest.main()
