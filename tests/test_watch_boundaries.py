"""#1048: `factory watch` boundaries that PR-tier mutation found unasserted."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, stats, watch

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
OLD = (NOW - timedelta(days=3)).isoformat()


def fresh(value):
    """Parsed-JSON copy, as journal rows are: equal to `value`, never the same object."""
    return json.loads(json.dumps(value))


def exit_row(minute, **fields):
    return {"event": "lifecycle", "kind": "exit", "stage": "gate-check", "outcome": "unknown",
            "reason": "worker_exit:1", "at": (NOW + timedelta(minutes=minute)).isoformat(), **fields}


def band(metric, *rules, window_days=3):
    return config.Band(metric=metric, window_days=window_days, rules=rules)


def side_rule(count=1, span=1, kind="same_side"):
    return config.BandRule(kind=kind, tier="log", count=count, span=span)


class WatchSignalBoundaryTest(unittest.TestCase):
    def test_only_lifecycle_exits_are_engine_failures(self):
        row = exit_row(0, outcome="mechanism_failure", reason="KeyError: 'state'")
        self.assertTrue(watch._failing(row))
        self.assertFalse(watch._failing({**row, "event": "attempt"}))

    def test_host_streak_ends_only_on_a_lifecycle_success_of_the_same_family(self):
        failures = [exit_row(0), exit_row(30)]
        success = exit_row(31, stage="gate-final", outcome="completed", reason=None)
        self.assertEqual(watch.persistent_host_conditions([*failures, success], 30), {})
        self.assertEqual(
            watch.persistent_host_conditions([*failures, {**success, "event": "attempt"}], 30),
            {"worker_exit:1": failures},
        )

    def test_unparseable_runtime_report_is_itself_a_failure(self):
        reply = subprocess.CompletedProcess([], 0, "not json", "boom")
        with mock.patch.object(subprocess, "run", return_value=reply):
            errors = watch.runtime_errors(mock.Mock(root=Path()))
        self.assertEqual(errors, [
            {"source": "dashboard", "scope": "runtime-json", "code": "exit:0", "stderr": "boom"}])

    def test_more_than_the_minimum_tickets_still_repeat(self):
        rows = [{"event": "escalate", "ticket": n, "code": "worker_stuck", "at": lifecycle._now()}
                for n in range(watch.REPEAT_MIN + 1)]
        self.assertEqual(watch.repeated_escalations(rows), {"worker_stuck": rows})

    def test_malformed_rows_have_no_day(self):
        for row in ({}, {"at": "not-a-time"}, []):
            with self.subTest(row=row):
                self.assertIsNone(watch._day(row))

    def test_metric_series_ignores_lookalike_rows(self):
        failure = {"event": "lifecycle", "kind": "result", "stage": "gate-check", "passed": False,
                   "check": "real", "at": NOW.isoformat()}
        series = watch.metric_series(fresh([
            failure,
            {**failure, "event": "note", "check": "other-event"},
            {**failure, "passed": True, "check": "passed"},
            {"event": "watch-band", "tier": "High", "ticket": 5, "at": NOW.isoformat()},
        ]), NOW.date(), NOW.date())
        self.assertEqual({name for name in series if ":" in name}, {"gate_failures_by_check:real"})

    def test_rework_counts_reviews_up_to_the_tickets_last_terminal_row(self):
        rows = [{"event": event, "ticket": 104800, "at": f"2026-12-01T{hour}:00:00Z"} for event, hour in (
            ("review", "09"), ("escalate", "10"), ("review", "11"), ("review", "12"), ("merged", "12"),
            ("review", "13"))]
        series = watch.metric_series(fresh(rows), NOW.date(), NOW.date())
        self.assertEqual(series["rework_rounds"]["2026-12-01"]["value"], 2)

    def fired(self, rule, values):
        return watch.fired_rules((rule,), mean=5, deviation=1, values=values) == [rule]

    def test_side_rule_uses_exactly_its_span_on_either_side(self):
        self.assertFalse(self.fired(side_rule(2, 2), [9, 1, 9]))
        self.assertTrue(self.fired(side_rule(2, 2), [1, 9, 9]))
        self.assertTrue(self.fired(side_rule(2, 2), [9, 1, 1]))

    def test_only_sigma_rules_use_a_sigma(self):
        rule = side_rule(kind="trend")
        self.assertTrue(self.fired(rule, [9]))
        self.assertEqual(watch._rule_name(rule), "1 of 1 on one side of the mean")

    def test_band_compares_today_with_its_whole_window_for_its_own_metric(self):
        def attempts(days_ago, *gates):
            at = (NOW - timedelta(days=days_ago)).isoformat()
            return [{"event": "attempt", "gate": gate, "at": at} for gate in gates]

        rows = [
            *attempts(3, "PASS"), *attempts(2, "PASS", "FAIL"), *attempts(1, "PASS"), *attempts(0, "FAIL"),
            {"event": "lifecycle", "kind": "result", "stage": "gate-check", "passed": False,
             "check": "unit", "at": NOW.isoformat()},
        ]
        metric = fresh("gate_failure_rate")  # band metrics are parsed from TOML
        cfg = mock.Mock(watch_bands=[band(metric, side_rule())])
        alarms = watch.band_signals(cfg, fresh(rows), NOW)
        self.assertEqual([alarm["metric"] for alarm in alarms], ["gate_failure_rate"])
        self.assertIn("Current: 1\nBaseline (3 days): mean 0.166667, standard deviation 0.235702",
                      alarms[0]["excerpt"])

    def test_body_describes_each_signal_kind(self):
        signal = {"fingerprint": "f", "stage": "worker", "key": "k", "rows": [], "excerpt": None, "log": None,
                  "command": "c", "metric": "gate_failure_rate", "rule": "r", "tier": "act"}
        for kind, opening, provenance in (
            ("band", "observed metric `gate_failure_rate` outside its configured control band",
             "Filed automatically from deterministic journal metrics"),
            ("host", "observed a persistent host condition", "signal `host`, stage `worker`"),
            ("lifecycle", "observed a runtime failure of the factory itself", "signal `lifecycle`, stage `worker`"),
        ):
            with self.subTest(kind=kind):
                text = watch.body({**signal, "kind": fresh(kind)}, "acme/product")
                self.assertIn(opening, text)
                self.assertIn(provenance, text)


class WatchPassBoundaryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cfg = config.Config(Path(temporary.name), "acme/product")
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.prs = {}
        self.calls = []

    def github(self, command, **kwargs):
        self.calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            out = json.dumps({"state": "OPEN", "body": "", "assignees": [], "comments": [],
                              "labels": [{"name": config.LABEL_AGENT}]})
        elif command[:3] == ["gh", "pr", "list"]:
            out = json.dumps(self.prs.get(command[command.index("--head") + 1], []))
        elif command[:2] == ["gh", "api"]:
            out = "[[]]"
        elif command[:3] == ["gh", "issue", "list"]:
            out = "[]"
        elif command[:3] == ["gh", "issue", "create"]:
            out = "Creating issue in acme/engine\n\nhttps://github.com/acme/engine/issues/104\n"
        elif command[:3] == ["gh", "issue", "close"]:
            out = ""
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, out, "")

    def filing(self, issue, at=OLD, **fields):
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": f"fp{issue}", "issue": issue,
            "repo": self.cfg.watch_engine_repo, "latest": at, "at": at, **fields,
        })

    def signal(self, issue, **fields):
        return {"fingerprint": f"fp{issue}", "kind": "lifecycle", "stage": "worker", "key": "boom", "rows": [],
                "excerpt": "seen", "log": None, "latest": NOW.isoformat(), "command": "c", **fields}

    def run_watch(self, *signals):
        with mock.patch.object(dispatch, "run", side_effect=self.github), \
             mock.patch.object(watch, "signals", return_value=list(signals)), \
             mock.patch.object(config, "engine_commit", return_value="0123456789abcdef"), \
             mock.patch.object(watch, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            watch.run_pass(self.cfg, now=NOW)

    def closed(self):
        return [command[3] for command in self.calls if command[:3] == ["gh", "issue", "close"]]

    def bands(self):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row["event"] == "watch-band"]

    def test_active_pr_does_not_stop_later_quiet_filings_from_closing(self):
        self.filing(1)
        self.filing(2)
        self.prs = {"agent/1": [{"number": 7}]}
        self.run_watch()
        self.assertEqual(self.closed(), ["2"])
        close = self.calls[-1]
        self.assertIn("on engine 0123456789ab; closing", close[close.index("--comment") + 1])

    def test_current_failure_does_not_stop_later_quiet_filings_from_closing(self):
        self.filing(1, at=NOW.isoformat())
        self.filing(2)
        self.run_watch(self.signal(1, latest=None))
        self.assertEqual(self.closed(), ["2"])

    def test_filing_already_recorded_closed_is_not_rechecked(self):
        self.filing(1)
        self.filing(1, closed=True)
        self.run_watch()
        self.assertEqual(self.calls, [])

    def test_host_signal_files_with_host_labels_and_records_the_created_issue(self):
        self.run_watch(self.signal(1, kind=fresh("host")))
        create = next(command for command in self.calls if command[:3] == ["gh", "issue", "create"])
        self.assertEqual(create[create.index("--label") + 1], watch.HOST_LABELS)
        self.assertEqual(lifecycle.read_events(dispatch.EVENTS)[-1]["issue"], 104)

    def test_only_a_band_observation_suppresses_a_repeated_band_observation(self):
        self.filing(1, at=(NOW + timedelta(hours=1)).isoformat(), closed=True)
        self.run_watch(self.signal(1, tier="log"))
        self.assertEqual([row["fingerprint"] for row in self.bands()], ["fp1"])
        self.run_watch(self.signal(1, tier="log"))
        self.assertEqual(len(self.bands()), 1)

    def test_only_diagnose_signals_are_diagnosed_and_a_failure_is_recorded(self):
        with mock.patch.object(watch, "_diagnose", side_effect=ValueError("bad reply")) as diagnose:
            self.run_watch(self.signal(1, tier="log"), self.signal(2, tier="audit"))
            diagnose.assert_not_called()
            self.run_watch(self.signal(3, tier="diagnose"))
        self.assertEqual([row["diagnosis"] for row in self.bands()], [None, None, "unavailable (ValueError)"])

    def test_escapes_are_read_only_for_the_revert_rate_band(self):
        with mock.patch.object(stats, "configure"), \
             mock.patch.object(stats, "escapes", return_value=[]) as escapes, \
             mock.patch.object(stats, "escape_events", return_value=[]):
            self.cfg.watch_bands = [band("rework_rounds", side_rule())]
            self.run_watch()
            escapes.assert_not_called()
            self.cfg.watch_bands = [band("revert_rate_by_tier", side_rule())]
            self.run_watch()
            escapes.assert_called_once()


if __name__ == "__main__":
    unittest.main()
