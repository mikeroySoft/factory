from __future__ import annotations

import contextlib
import gzip
import io
import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dashboard, stats

NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)


def at(delta: timedelta = timedelta()) -> str:
    return (NOW + delta).isoformat().replace("+00:00", "Z")


class WeeklyAggregationTest(unittest.TestCase):
    def test_exact_windowed_metrics_and_locality_fallback(self) -> None:
        rows = [
            {"at": at(timedelta(days=-8)), "event": "merged", "ticket": 99},
            {"at": at(timedelta(days=-6)), "event": "merged", "ticket": 1},
            {"at": at(timedelta(days=-5)), "event": "merged", "ticket": 1},
            {"at": at(timedelta(days=-4)), "event": "merged", "ticket": 2},
            {"at": at(timedelta(days=-4)), "event": "manage", "ticket": 1, "decision": "HUMAN"},
            {"at": at(timedelta(days=-3)), "event": "manage", "ticket": 2, "decision": "HUMAN"},
            {"at": at(timedelta(days=-2)), "event": "manage", "ticket": 2, "decision": "FIX"},
            {"at": at(timedelta(days=-2)), "event": "human-decision", "ticket": 2},
            {"at": at(timedelta(days=-3)), "event": "escalate", "ticket": 1, "code": "review_revise"},
            {"at": at(timedelta(days=-2)), "event": "escalate", "ticket": 1, "code": "review_revise"},
            {"at": at(timedelta(days=-1)), "event": "escalate", "ticket": 2, "code": "gate_failed"},
            {"at": at(timedelta(days=-3)), "event": "attempt", "ticket": 1, "attempt": 1, "gate": "PASS"},
            {"at": at(timedelta(days=-2)), "event": "attempt", "ticket": 2, "attempt": 1, "gate": "FAIL"},
            {"at": at(timedelta(days=-1)), "event": "attempt", "ticket": 2, "attempt": 2, "gate": "PASS"},
            {"at": at(timedelta(days=-3)), "event": "llm-usage", "stage": "worker", "model": "local-model",
             "prompt_tokens": 100, "completion_tokens": 20, "local": True},
            {"at": at(timedelta(days=-2)), "event": "llm-usage", "stage": "review", "model": "hosted-model",
             "prompt_tokens": 40, "completion_tokens": 10, "local": False},
            {"at": at(timedelta(days=-1)), "event": "llm-usage", "stage": "triage", "model": "local-model",
             "prompt_tokens": 10, "completion_tokens": 5},
            {"at": at(timedelta(hours=-1)), "event": "llm-usage", "stage": "worker", "model": None,
             "prompt_tokens": 999, "completion_tokens": 1, "local": True},
        ]

        result = stats.weekly_metrics(stats.window_rows(rows, NOW - timedelta(days=7), NOW),
                                      NOW - timedelta(days=7), NOW, "local-model")

        window = {"start": "2026-10-20T12:00:00Z", "end": "2026-10-27T12:00:00Z"}
        self.assertEqual(result, {
            "window": window,
            "merges": 2,
            "merge_rate": None,
            "merge_rate_numerator": 0,
            "merge_rate_denominator": 0,
            "merge_rate_window": window,
            "closed_unmerged": 0,
            "closed_unmerged_by": {},
            "closed_unmerged_numerator": 0,
            "closed_unmerged_denominator": 0,
            "closed_unmerged_window": window,
            "median_open_to_merge_hours": None,
            "median_open_to_merge_hours_numerator": 0,
            "median_open_to_merge_hours_denominator": 0,
            "median_open_to_merge_hours_window": window,
            "human_touches": 3,
            "human_touches_per_merge": 1.5,
            "escalations_7d": 3,
            "escalations_by_code": {"review_revise": 2, "gate_failed": 1},
            "review_nonconvergence_share": 2 / 3,
            "review_nonconvergence_share_numerator": 2,
            "review_nonconvergence_share_denominator": 3,
            "review_nonconvergence_share_window": window,
            "first_pass": 0.5,
            "first_pass_numerator": 1,
            "first_pass_denominator": 2,
            "first_pass_window": window,
            "tokens": {
                "worker": {"local-model": {"prompt": 100, "completion": 20, "calls": 1, "local": True}},
                "review": {"hosted-model": {"prompt": 40, "completion": 10, "calls": 1, "local": False}},
                "triage": {"local-model": {"prompt": 10, "completion": 5, "calls": 1, "local": True}},
            },
            "local_token_share": round(135 / 185, 6),
            "usage_missing": 1,
        })

    def test_dashboard_metrics_expose_rate_counts_and_weekly_escalations(self) -> None:
        dashboard.MAX_ATTEMPTS = 3
        recent = datetime.now(UTC).isoformat()
        tickets = [
            {"pr": {"number": 1}, "attempts": [{"attempt": 1}], "human_touch": {
                "escalation_count": 1, "escalation_times": [recent],
                "escalation_codes": [(recent, "gate_failed")], "resolutions": []}},
            {"pr": {"number": 2}, "attempts": [{"attempt": 1}, {"attempt": 2}], "human_touch": {
                "escalation_count": 0, "escalation_times": [], "escalation_codes": [], "resolutions": []}},
        ]
        result = dashboard.metrics(tickets)
        self.assertEqual({key: result[key] for key in (
            "first_pass_numerator", "first_pass_denominator", "first_pass_window",
            "bounce_rate_numerator", "bounce_rate_denominator", "bounce_rate_window", "escalations_7d",
        )}, {
            "first_pass_numerator": 1, "first_pass_denominator": 2, "first_pass_window": "dashboard tickets",
            "bounce_rate_numerator": 0, "bounce_rate_denominator": 2, "bounce_rate_window": "dashboard tickets",
            "escalations_7d": 1,
        })


class WeeklyCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(self.root, "acme/widgets")
        self.cfg.factory.mkdir()
        self.journal = self.cfg.factory / "events.jsonl"
        self.journal.write_text(json.dumps({"at": at(timedelta(days=-1)), "event": "merged", "ticket": 2}) + "\n")
        with gzip.open(self.cfg.factory / "events.jsonl.1.gz", "wt") as stream:
            stream.write(json.dumps({"at": at(timedelta(days=-2)), "event": "merged", "ticket": 1}) + "\n")

    def run_week(self, side_effect=None) -> tuple[int, dict, mock.Mock]:
        response = subprocess.CompletedProcess([], 0, json.dumps([
            {"number": 7, "title": "old", "url": "https://example/7", "updatedAt": at(timedelta(days=-8))},
            {"number": 8, "title": "new", "url": "https://example/8", "updatedAt": at(timedelta(days=-1))},
        ]), "")
        runner = mock.Mock(side_effect=side_effect, return_value=response)
        out = io.StringIO()
        with mock.patch.object(stats, "resolve", return_value=self.cfg), \
             mock.patch.object(stats, "_now", return_value=NOW), \
             mock.patch.object(stats.subprocess, "run", runner), \
             mock.patch.object(stats, "reconcile_pr_closes", return_value="available"), \
             contextlib.redirect_stdout(out):
            code = stats.main(["--week", "--json"])
        return code, json.loads(out.getvalue()), runner

    def test_reads_rotated_journal_and_calls_gh_once(self) -> None:
        code, result, runner = self.run_week()
        self.assertEqual(code, 0)
        self.assertEqual(result["merges"], 2)
        self.assertEqual(result["stuck_over_days"], [
            {"number": 7, "title": "old", "url": "https://example/7", "updatedAt": at(timedelta(days=-8))},
        ])
        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs["timeout"], 10)
        self.assertEqual(runner.call_args.args[0][:3], ["gh", "issue", "list"])

    def test_gh_timeout_is_unavailable_and_successful(self) -> None:
        code, result, runner = self.run_week(subprocess.TimeoutExpired(["gh"], 10))
        self.assertEqual(code, 0)
        self.assertEqual(result["stuck_over_days"], "unavailable")
        runner.assert_called_once()

    def test_hosted_triage_model_is_not_legacy_local_fallback(self) -> None:
        self.cfg.llm_url = "https://api.openai.com/v1"
        self.cfg.llm_model = "shared-model"
        with self.journal.open("a") as stream:
            stream.write(json.dumps({
                "at": at(timedelta(hours=-1)), "event": "llm-usage", "stage": "worker",
                "model": "shared-model", "prompt_tokens": 4, "completion_tokens": 2,
            }) + "\n")

        code, result, _ = self.run_week()

        self.assertEqual(code, 0)
        self.assertEqual(result["local_token_share"], 0)
        self.assertIs(result["tokens"]["worker"]["shared-model"]["local"], False)


class WeeklyPROutcomesTest(unittest.TestCase):
    def metrics(self, rows: list[dict]) -> dict:
        return stats.weekly_metrics(rows, NOW - timedelta(days=7), NOW, None)

    def test_four_prs_three_merges_one_close_and_earliest_open_median(self) -> None:
        rows = [
            {"at": at(timedelta(days=-10)), "event": "pr-opened", "pr": pr, "ticket": pr}
            for pr in range(1, 5)
        ] + [
            {"at": at(timedelta(days=day)), "event": "merged", "pr": pr, "ticket": pr}
            for pr, day in ((1, -7), (2, -3), (3, 0))
        ] + [
            {"at": at(timedelta(days=-1)), "event": "pr-closed", "pr": 4, "ticket": 4, "by": "manager"},
            {"at": at(timedelta(days=-9)), "event": "pr-opened", "pr": 2, "ticket": 2},
            {"at": at(timedelta(days=-2)), "event": "merged", "pr": 2, "ticket": 2},
            {"at": at(), "event": "pr-closed", "pr": 4, "ticket": 4, "by": "manager"},
            {"at": at(), "event": "pr-closed", "pr": 3, "ticket": 3, "by": "human"},
            {"at": at(), "event": "merged", "pr": 50},
            {"at": at(), "event": "pr-closed", "pr": 51, "ticket": None, "by": "external"},
            {"at": at(), "event": "merged", "pr": 52, "ticket": True},
            {"at": at(), "event": "pr-closed", "pr": True, "ticket": 53},
            {"at": "malformed", "event": "merged", "pr": 54, "ticket": 54},
            {"at": at(timedelta(days=-8)), "event": "merged", "pr": 55, "ticket": 55},
            {"at": at(), "event": "merged", "pr": 55, "ticket": 55},
            {"at": at(timedelta(seconds=1)), "event": "merged", "pr": 56, "ticket": 56},
            {"at": at(timedelta(days=-8)), "event": "llm-usage", "stage": "worker",
             "model": "old", "prompt_tokens": 10},
            {"at": at(timedelta(days=-8)), "event": "escalate", "code": "old"},
            {"at": at(timedelta(days=-8)), "event": "skill-load", "skill": "old"},
        ]
        result = self.metrics(rows)
        self.assertEqual(result["merge_rate"], 0.75)
        self.assertEqual((result["merge_rate_numerator"], result["merge_rate_denominator"]), (3, 4))
        self.assertEqual(result["closed_unmerged"], 1)
        self.assertEqual(result["closed_unmerged_by"], {"manager": 1})
        self.assertEqual((result["closed_unmerged_numerator"], result["closed_unmerged_denominator"]), (1, 4))
        self.assertEqual(result["median_open_to_merge_hours"], 168)
        self.assertEqual((result["median_open_to_merge_hours_numerator"],
                          result["median_open_to_merge_hours_denominator"]), (3, 3))
        for field in ("merge_rate", "closed_unmerged", "median_open_to_merge_hours"):
            self.assertEqual(result[field + "_window"], result["window"])
        self.assertEqual(result["tokens"], {})
        self.assertEqual(result["escalations_7d"], 0)
        self.assertNotIn("skills", result)

    def test_zero_merges_and_close_attribution(self) -> None:
        for rows in ([], [
            {"at": at(), "event": "pr-closed", "pr": pr, "ticket": pr, "by": by}
            for pr, by in enumerate(("manager", "human", "dispatcher", "external"), 1)
        ]):
            with self.subTest(rows=rows):
                result = self.metrics(rows)
                self.assertIsNone(result["merge_rate"])
                self.assertIsNone(result["median_open_to_merge_hours"])
                self.assertEqual(result["merge_rate_numerator"], 0)
                self.assertEqual(result["merge_rate_denominator"], len(rows))
                self.assertEqual(result["closed_unmerged_by"], {row["by"]: 1 for row in rows})

    def test_missing_invalid_and_negative_durations_excluded(self) -> None:
        rows = [{"at": at(), "event": "merged", "pr": pr, "ticket": pr} for pr in range(1, 5)]
        rows += [
            {"at": "bad", "event": "pr-opened", "pr": 2, "ticket": 2},
            {"at": at(timedelta(days=1)), "event": "pr-opened", "pr": 3, "ticket": 3},
            {"at": at(timedelta(hours=-2)), "event": "pr-opened", "pr": 4, "ticket": 4},
            {"at": "bad", "event": "pr-closed", "pr": 5, "ticket": 5},
        ]
        result = self.metrics(rows)
        self.assertEqual(result["median_open_to_merge_hours"], 2)
        self.assertEqual((result["median_open_to_merge_hours_numerator"],
                          result["median_open_to_merge_hours_denominator"]), (1, 4))
        self.assertEqual(result["closed_unmerged"], 0)
        result = self.metrics(rows[:3])
        self.assertIsNone(result["median_open_to_merge_hours"])
        self.assertEqual(result["merge_rate"], 1)

    def test_future_and_malformed_merges_do_not_suppress_as_of_window_closes(self) -> None:
        rows = [
            {"at": at(), "event": "pr-closed", "pr": pr, "ticket": pr, "by": "human"}
            for pr in (1, 2)
        ] + [
            {"at": at(timedelta(seconds=1)), "event": "merged", "pr": 1, "ticket": 1},
            {"at": "malformed", "event": "merged", "pr": 2, "ticket": 2},
        ]
        result = self.metrics(rows)
        self.assertIsNone(result["merge_rate"])
        self.assertEqual(result["closed_unmerged"], 2)
        self.assertEqual(result["closed_unmerged_by"], {"human": 2})

    def test_latest_close_as_of_end_is_order_independent(self) -> None:
        rows = [
            {"at": at(timedelta(days=day)), "event": "pr-closed", "pr": 1,
             "ticket": 1, "by": by}
            for day, by in ((-9, "manager"), (-2, "external"), (1, "human"))
        ] + [
            {"at": at(timedelta(days=-1)), "event": "merged", "pr": 2, "ticket": 2},
            {"at": at(timedelta(days=-3)), "event": "pr-closed", "pr": 3,
             "ticket": 3, "by": "external"},
            {"at": at(), "event": "pr-closed", "pr": 3, "ticket": 3, "by": "manager"},
        ]
        rows = json.loads(json.dumps(rows))
        for ordered in (rows, list(reversed(rows))):
            with self.subTest(reverse=ordered != rows):
                result = self.metrics(ordered)
                self.assertEqual(result["closed_unmerged"], 2)
                self.assertEqual(result["closed_unmerged_by"], {"external": 1, "manager": 1})
                self.assertEqual(result["merge_rate"], 1 / 3)
                self.assertEqual(result["merge_rate_denominator"], 3)

    def test_closed_window_boundaries_are_inclusive(self) -> None:
        rows = [
            {"at": at(delta), "event": "pr-closed", "pr": pr, "ticket": pr, "by": by}
            for pr, delta, by in (
                (1, timedelta(days=-7), "manager"),
                (2, timedelta(), "external"),
                (3, timedelta(days=-7, microseconds=-1), "human"),
                (4, timedelta(microseconds=1), "dispatcher"),
            )
        ] + [{"at": at(), "event": "merged", "pr": 5, "ticket": 5}]
        result = self.metrics(rows)
        self.assertEqual(result["closed_unmerged_by"], {"manager": 1, "external": 1})
        self.assertEqual(result["closed_unmerged"], 2)
        self.assertEqual(result["merge_rate"], 1 / 3)

    def test_malformed_pr_before_valid_rows_and_fractional_zero_durations(self) -> None:
        rows = [
            {"at": at(), "event": "merged", "pr": "bad", "ticket": 99},
            {"at": "bad", "event": "merged", "pr": 99, "ticket": 99},
            {"at": at(), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(timedelta(minutes=-30)), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(timedelta(hours=-1)), "event": "pr-opened", "pr": 1, "ticket": 1},
            {"at": at(), "event": "merged", "pr": 2, "ticket": 2},
            {"at": at(), "event": "pr-opened", "pr": 2, "ticket": 2},
            {"at": at(timedelta(days=-6)), "event": "merged", "pr": 3, "ticket": 3},
            {"at": at(timedelta(days=-8)), "event": "merged", "pr": 3, "ticket": 3},
        ]
        for ordered in (rows, list(reversed(rows))):
            with self.subTest(reverse=ordered != rows):
                result = self.metrics(ordered)
                self.assertEqual(result["merge_rate_numerator"], 2)
                self.assertEqual(result["merge_rate_denominator"], 2)
                self.assertEqual(result["median_open_to_merge_hours"], 0.25)
                self.assertEqual(result["median_open_to_merge_hours_numerator"], 2)
                self.assertEqual(result["median_open_to_merge_hours_denominator"], 2)

    def test_historical_and_ticketless_merges_suppress_closes(self) -> None:
        rows = [
            {"at": at(), "event": "pr-closed", "pr": pr, "ticket": pr, "by": "human"}
            for pr in (1, 2, 3)
        ] + [
            {"at": at(timedelta(days=-8)), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(), "event": "merged", "pr": 2},
            {"at": at(timedelta(days=-8)), "event": "merged", "pr": 3},
        ]
        result = self.metrics(json.loads(json.dumps(rows)))
        self.assertEqual(result["closed_unmerged"], 0)
        self.assertEqual(result["closed_unmerged_by"], {})
        self.assertEqual(result["merge_rate_denominator"], 0)
        self.assertIsNone(result["merge_rate"])

    def test_json_events_use_earliest_merge_and_open_for_duration(self) -> None:
        rows = json.loads(json.dumps([
            {"at": at(timedelta(days=-1)), "event": "pr-opened", "pr": 1, "ticket": 1},
            {"at": at(timedelta(days=-2)), "event": "pr-opened", "pr": 1, "ticket": 1},
            {"at": at(), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(timedelta(days=-1)), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(), "event": "pr-closed", "pr": 2, "ticket": 2, "by": "human"},
        ]))
        result = self.metrics(rows)
        self.assertEqual(result["merge_rate"], 0.5)
        self.assertEqual(result["closed_unmerged_by"], {"human": 1})
        self.assertEqual(result["median_open_to_merge_hours"], 24)

    def test_equal_close_timestamps_preserve_first_attribution(self) -> None:
        rows = [
            {"at": at(), "event": "pr-closed", "pr": 1, "ticket": 1, "by": by}
            for by in ("manager", "external")
        ]
        for ordered in (rows, list(reversed(rows))):
            with self.subTest(first=ordered[0]["by"]):
                result = self.metrics(ordered)
                self.assertEqual(result["closed_unmerged"], 1)
                self.assertEqual(result["closed_unmerged_by"], {ordered[0]["by"]: 1})

    def test_unrelated_pr_events_do_not_supply_an_open_time(self) -> None:
        rows = [
            {"at": at(timedelta(days=-2)), "event": "review", "pr": 1, "ticket": 1},
            {"at": at(), "event": "merged", "pr": 1, "ticket": 1},
        ]
        result = self.metrics(rows)
        self.assertEqual(result["merge_rate"], 1)
        self.assertIsNone(result["median_open_to_merge_hours"])
        self.assertEqual(result["median_open_to_merge_hours_numerator"], 0)

    def test_open_recorded_after_merge_is_not_paired(self) -> None:
        result = self.metrics([
            {"at": at(timedelta(days=-2)), "event": "merged", "pr": 1, "ticket": 1},
            {"at": at(timedelta(days=-1)), "event": "pr-opened", "pr": 1, "ticket": 1},
        ])
        self.assertEqual(result["merge_rate"], 1)
        self.assertIsNone(result["median_open_to_merge_hours"])
        self.assertEqual((result["median_open_to_merge_hours_numerator"],
                          result["median_open_to_merge_hours_denominator"]), (0, 1))


class WeeklyCloseReconciliationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(self.root, "acme/widgets")
        self.cfg.factory.mkdir()
        self.path = self.cfg.factory / "events.jsonl"
        self.start = NOW - timedelta(days=7)
        self.enterContext(mock.patch.object(stats, "resolve", return_value=self.cfg))
        self.enterContext(mock.patch.object(stats, "_now", return_value=NOW))
        stats.configure(self.cfg)

    def response(self, pulls: list[dict]) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, json.dumps(pulls), "")

    def reconcile(self) -> str:
        return stats.reconcile_pr_closes(self.path, self.start, NOW)

    def test_repeated_reconciliation_reads_rotated_settlements_and_known_ticket(self) -> None:
        archived = [
            {"at": at(timedelta(days=-8)), "event": "pr-opened", "pr": pr, "ticket": pr + 10}
            for pr in (1, 2, 3)
        ] + [{"at": at(timedelta(days=-1)), "event": "pr-closed", "pr": 1,
              "ticket": 11, "by": "manager"}]
        with gzip.open(self.cfg.factory / "events.jsonl.1.gz", "wt") as stream:
            stream.write("".join(json.dumps(row) + "\n" for row in archived))
        stats.lifecycle.append(self.path, {"at": at(), "event": "merged", "pr": 3, "ticket": 13})
        pulls = [{"number": pr, "closedAt": at(timedelta(hours=-2)), "mergedAt": None}
                 for pr in (1, 2, 3, 4)]
        pulls += [{"number": 5, "closedAt": at(), "mergedAt": at()},
                  {"number": 6, "closedAt": at(timedelta(days=-8)), "mergedAt": None},
                  {"number": 7, "closedAt": at(timedelta(seconds=1)), "mergedAt": None}]
        pulls[0]["closedAt"] = archived[-1]["at"]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)) as runner:
            self.assertEqual(self.reconcile(), "available")
            self.assertEqual(self.reconcile(), "available")
        self.assertEqual(runner.call_count, 2)
        command = runner.call_args.args[0]
        self.assertEqual(command[:3], ["gh", "pr", "list"])
        self.assertEqual(command[command.index("--state") + 1], "closed")
        self.assertEqual(command[command.index("--search") + 1], "closed:>=2026-10-20T12:00:00Z")
        self.assertEqual(command[command.index("--json") + 1], "number,closedAt,mergedAt")
        self.assertEqual(command[command.index("--limit") + 1], "1000")
        self.assertEqual(runner.call_args.kwargs["timeout"], 10)
        self.assertEqual(runner.call_args.kwargs["capture_output"], True)
        self.assertEqual(runner.call_args.kwargs["text"], True)
        self.assertEqual(runner.call_args.kwargs["check"], False)
        closes = [row for row in stats.lifecycle.read_events(self.path) if row["event"] == "pr-closed"]
        self.assertEqual(closes, [archived[-1],
            {"at": at(timedelta(hours=-2)), "event": "pr-closed", "pr": 2, "ticket": 12,
             "by": "external", "reason": "closed outside factory"},
            {"at": at(timedelta(hours=-2)), "event": "pr-closed", "pr": 4, "ticket": None,
             "by": "external", "reason": "closed outside factory"},
        ])
        metrics = stats.weekly_metrics(stats.lifecycle.read_events(self.path), self.start, NOW, None)
        self.assertEqual(metrics["closed_unmerged"], 2)
        self.assertEqual(metrics["closed_unmerged_by"], {"manager": 1, "external": 1})

    def test_manager_close_during_github_read_wins_and_cli_refreshes(self) -> None:
        stats.lifecycle.append(self.path, {"at": at(timedelta(days=-8)), "event": "pr-opened", "pr": 1, "ticket": 11})
        def run(command, **kwargs):
            if command[1:3] == ["pr", "list"]:
                with stats.lifecycle.pr_close_lock(self.path):
                    stats.lifecycle.append(self.path, {"at": at(), "event": "pr-closed", "pr": 1,
                                                 "ticket": 11, "by": "manager"})
                return self.response([{"number": 1, "closedAt": at(), "mergedAt": None}])
            return self.response([])
        out = io.StringIO()
        with mock.patch.object(stats.subprocess, "run", side_effect=run) as runner, contextlib.redirect_stdout(out):
            code = stats.main(["--week", "--json"])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(result["closed_unmerged_by"], {"manager": 1})
        self.assertEqual(result["closed_pr_reconciliation"], "available")
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(len([row for row in stats.lifecycle.read_events(self.path)
                              if row["event"] == "pr-closed"]), 1)

    def test_cli_reports_reconciled_outcomes_in_text_and_json(self) -> None:
        for pr in range(1, 5):
            stats.lifecycle.append(self.path, {"at": at(timedelta(days=-8)), "event": "pr-opened",
                                         "pr": pr, "ticket": pr})
            if pr < 4:
                stats.lifecycle.append(self.path, {"at": at(timedelta(days=-1)), "event": "merged",
                                             "pr": pr, "ticket": pr})
        pulls = [{"number": 4, "closedAt": at(), "mergedAt": None}]
        for flags in (["--week", "--json"], ["--week"]):
            with self.subTest(flags=flags):
                out = io.StringIO()
                with mock.patch.object(stats.subprocess, "run", side_effect=[
                    self.response(pulls), self.response([]),
                ]) as runner, contextlib.redirect_stdout(out):
                    self.assertEqual(stats.main(flags), 0)
                self.assertEqual(runner.call_count, 2)
                if "--json" in flags:
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["merge_rate"], 0.75)
                    self.assertEqual(result["closed_unmerged"], 1)
                    self.assertEqual(result["closed_unmerged_by"], {"external": 1})
                    self.assertEqual(result["median_open_to_merge_hours"], 168)
                else:
                    self.assertIn("Merge rate: 0.75 (3/4)", out.getvalue())
                    self.assertIn("Closed unmerged: 1 ({'external': 1})", out.getvalue())
                    self.assertIn("Median open→merge (hours): 168.0 (3/3 paired)", out.getvalue())
                    self.assertIn("Closed PR reconciliation: available", out.getvalue())

    def test_failures_keep_journal_metrics_and_report_unavailable(self) -> None:
        stats.lifecycle.append(self.path, {"at": at(), "event": "merged", "pr": 1, "ticket": 1})
        failures = [
            subprocess.TimeoutExpired(["gh"], 10), OSError("missing gh"),
            subprocess.CompletedProcess([], 1, "", "denied"),
            subprocess.CompletedProcess([], 0, "{", ""),
            self.response({}), self.response([{}]),
            self.response([{"number": 2, "closedAt": "bad", "mergedAt": None}]),
            self.response([{"number": 2, "closedAt": at()}]),
            self.response([{"number": 2, "closedAt": at(), "mergedAt": "bad"}]),
            self.response([{"number": 2, "closedAt": at(), "mergedAt": None}] * 1000),
            subprocess.CompletedProcess([], -9, "[]", "terminated"),
            self.response([None]),
            self.response([{"number": 2, "closedAt": at(), "mergedAt": None}] * 1001),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                out = io.StringIO()
                with mock.patch.object(stats.subprocess, "run", side_effect=[
                    failure, self.response([]),
                ]), contextlib.redirect_stdout(out):
                    self.assertEqual(stats.main(["--week", "--json"]), 0)
                result = json.loads(out.getvalue())
                self.assertEqual(result["closed_pr_reconciliation"], "unavailable")
                self.assertEqual(result["merges"], 1)
                self.assertEqual(result["merge_rate"], 1)
                self.assertEqual(result["closed_unmerged"], 0)
        self.assertEqual(len(stats.lifecycle.read_events(self.path)), 1)

    def test_reopened_archived_manager_close_is_reconciled_once(self) -> None:
        archived = [
            {"at": at(timedelta(days=-10)), "event": "pr-opened", "pr": 1, "ticket": 11},
            {"at": at(timedelta(days=-9)), "event": "pr-closed", "pr": 1,
             "ticket": 11, "by": "manager"},
        ]
        with gzip.open(self.cfg.factory / "events.jsonl.1.gz", "wt") as stream:
            stream.write("".join(json.dumps(row) + "\n" for row in archived))
        stats.lifecycle.append(self.path, {"at": at(), "event": "merged", "pr": 2, "ticket": 12})
        pulls = [{"number": 1, "closedAt": at(timedelta(hours=-2)), "mergedAt": None}]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)):
            self.assertEqual(self.reconcile(), "available")
            self.assertEqual(self.reconcile(), "available")
            pulls[0]["closedAt"] = pulls[0]["closedAt"].replace("Z", "+00:00")
            runner_response = self.response(pulls)
            with mock.patch.object(stats.subprocess, "run", return_value=runner_response):
                self.assertEqual(self.reconcile(), "available")
        rows = stats.lifecycle.read_events(self.path)
        closes = [row for row in rows if row["event"] == "pr-closed"]
        self.assertEqual(closes, archived[1:] + [{
            "at": at(timedelta(hours=-2)), "event": "pr-closed", "pr": 1,
            "ticket": 11, "by": "external", "reason": "closed outside factory",
        }])
        result = stats.weekly_metrics(rows, self.start, NOW, None)
        self.assertEqual(result["closed_unmerged_by"], {"external": 1})
        self.assertEqual(result["closed_unmerged"], 1)
        self.assertEqual(result["merge_rate"], 0.5)
        self.assertEqual(result["merge_rate_denominator"], 2)

    def test_merged_candidate_does_not_skip_later_unmerged_or_window_edges(self) -> None:
        for pr in (2, 3):
            stats.lifecycle.append(self.path, {"at": at(timedelta(days=-8)),
                                             "event": "pr-opened", "pr": pr, "ticket": pr})
        pulls = [
            {"number": 1, "closedAt": at(), "mergedAt": at()},
            {"number": 2, "closedAt": at(timedelta(days=-7)), "mergedAt": None},
            {"number": 3, "closedAt": at(), "mergedAt": None},
        ]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)):
            self.assertEqual(self.reconcile(), "available")
        closes = [row for row in stats.lifecycle.read_events(self.path) if row["event"] == "pr-closed"]
        self.assertEqual([(row["pr"], row["at"]) for row in closes],
                         [(2, at(timedelta(days=-7))), (3, at())])
        self.assertEqual([row["ticket"] for row in closes], [2, 3])

    def test_999_candidates_are_complete_and_journaled(self) -> None:
        pulls = [{"number": pr, "closedAt": at(), "mergedAt": None} for pr in range(1, 1000)]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)):
            self.assertEqual(self.reconcile(), "available")
            self.assertEqual(self.reconcile(), "available")
        closes = [row for row in stats.lifecycle.read_events(self.path) if row["event"] == "pr-closed"]
        self.assertEqual({row["pr"] for row in closes}, set(range(1, 1000)))
        self.assertEqual(len(closes), 999)

    def test_open_event_at_close_timestamp_does_not_deduplicate_close(self) -> None:
        opened = {"at": at(), "event": "pr-opened", "pr": 1, "ticket": 11}
        stats.lifecycle.append(self.path, opened)
        stats.lifecycle.append(self.path, {
            "at": at(), "event": "attempt", "pr": 1, "ticket": 11,
        })
        pulls = [{"number": 1, "closedAt": at(), "mergedAt": None}]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)):
            self.assertEqual(self.reconcile(), "available")
            self.assertEqual(self.reconcile(), "available")
        rows = stats.lifecycle.read_events(self.path)
        self.assertEqual(rows, [opened, {
            "at": at(), "event": "attempt", "pr": 1, "ticket": 11,
        }, {
            "at": at(), "event": "pr-closed", "pr": 1, "ticket": 11,
            "by": "external", "reason": "closed outside factory",
        }])
        result = stats.weekly_metrics(rows, self.start, NOW, None)
        self.assertEqual(result["closed_unmerged_by"], {"external": 1})

    def test_nonzero_exit_with_valid_pulls_does_not_write(self) -> None:
        opened = {"at": at(), "event": "pr-opened", "pr": 1, "ticket": 11}
        stats.lifecycle.append(self.path, opened)
        pulls = [{"number": 1, "closedAt": at(), "mergedAt": None}]
        for returncode in (1, -9):
            with self.subTest(returncode=returncode):
                response = subprocess.CompletedProcess([], returncode, json.dumps(pulls), "failed")
                with mock.patch.object(stats.subprocess, "run", return_value=response):
                    self.assertEqual(self.reconcile(), "unavailable")
                self.assertEqual(stats.lifecycle.read_events(self.path), [opened])

    def test_malformed_json_identifiers_do_not_override_known_tickets(self) -> None:
        invalid = [True, 1.0, "1", [], {}, None]
        for pr in range(1, 8):
            stats.lifecycle.append(self.path, {
                "at": at(), "event": "pr-opened", "pr": pr, "ticket": pr + 100,
            })
        for pr in invalid:
            stats.lifecycle.append(self.path, {
                "at": at(), "event": "pr-opened", "pr": pr, "ticket": 999,
            })
        for pr, ticket in enumerate(invalid, 2):
            stats.lifecycle.append(self.path, {
                "at": at(), "event": "pr-opened", "pr": pr, "ticket": ticket,
            })
        pulls = [{"number": pr, "closedAt": at(), "mergedAt": None} for pr in range(1, 8)]
        with mock.patch.object(stats.subprocess, "run", return_value=self.response(pulls)):
            self.assertEqual(self.reconcile(), "available")
        rows = stats.lifecycle.read_events(self.path)
        closes = [row for row in rows if row["event"] == "pr-closed"]
        self.assertEqual({row["pr"]: row["ticket"] for row in closes},
                         {pr: pr + 100 for pr in range(1, 8)})
        result = stats.weekly_metrics(rows, self.start, NOW, None)
        self.assertEqual(result["closed_unmerged"], 7)
        self.assertEqual(result["closed_unmerged_by"], {"external": 7})


if __name__ == "__main__":
    unittest.main()
