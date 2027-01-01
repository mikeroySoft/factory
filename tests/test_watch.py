from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, watch

REPO = "acme/widgets"
REAL_FAILED_UNITS = watch.failed_units  # setUp patches these out for the filing tests
REAL_RUNTIME_ERRORS = watch.runtime_errors


def exit_row(stage: str, outcome: str, reason: str | None, at: str | None = None, **fields) -> dict:
    at = at or lifecycle._now()
    return {"event": "lifecycle", "kind": "exit", "stage": stage, "outcome": outcome, "reason": reason,
            "at": at, "execution_id": f"exec-{stage}-{reason}-{at}", "ticket": None, "attempt": None, **fields}


def escalate_row(ticket: int, code: str | None, reason: str, at: str | None = None) -> dict:
    row = {"event": "escalate", "ticket": ticket, "reason": reason, "at": at or lifecycle._now(),
           "packet": f".factory/escalations/{ticket}.md", "round": 1}
    if code is not None:
        row["code"] = code
    return row


class FakeGh:
    """Answer `gh issue view/create`; record every call."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.calls: list[list[str]] = []
        self.next_issue = 100

    def close(self, number: int) -> None:
        self.issues[number] = {"state": "CLOSED", "closedAt": lifecycle._now()}

    def __call__(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "create"]:
            self.next_issue += 1
            self.issues[self.next_issue] = {"state": "OPEN", "closedAt": None}
            self.issues[self.next_issue]["body"] = cmd[cmd.index("--body") + 1]
            return subprocess.CompletedProcess(cmd, 0, f"https://github.com/{REPO}/issues/{self.next_issue}\n", "")
        if cmd[:3] == ["gh", "issue", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.issues[int(cmd[3])]), "")
        if cmd[:3] == ["gh", "issue", "list"]:  # open filings: fingerprint dedupe before filing
            return subprocess.CompletedProcess(cmd, 0, json.dumps(
                [{"number": n, "body": i.get("body", "")} for n, i in self.issues.items() if i["state"] == "OPEN"]), "")
        raise AssertionError(f"unexpected command {cmd}")

    @property
    def created(self) -> list[list[str]]:
        return [c for c in self.calls if c[:3] == ["gh", "issue", "create"]]


class WatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.cfg = config.Config(self.root, REPO)
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.gh = FakeGh()
        patches = [
            mock.patch.object(dispatch, "run", self.gh),
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.temporary.cleanup)

    def journal(self, *rows: dict) -> None:
        for row in rows:
            lifecycle.append(dispatch.EVENTS, row)

    def events(self, kind: str) -> list[dict]:
        return [r for r in lifecycle.read_events(dispatch.EVENTS) if r.get("event") == kind]

    def test_new_fingerprint_files_one_bug_and_journals_it(self) -> None:
        self.journal(exit_row("manage", "mechanism_failure", "KeyError: 'state'"))
        filed = watch.run_pass(self.cfg)
        self.assertEqual(len(filed), 1)
        self.assertEqual(len(self.gh.created), 1)
        create = self.gh.created[0]
        self.assertEqual(create[create.index("--label") + 1], "bug,needs-triage")
        body = create[create.index("--body") + 1]
        self.assertIn(f"Fingerprint: {filed[0]['fingerprint']}", body)
        self.assertIn("## Expected behavior", body)
        self.assertIn("KeyError: 'state'", body)
        self.assertGreaterEqual(len(body.strip()), 80)
        rows = self.events("watch")
        self.assertEqual([(r["fingerprint"], r["issue"]) for r in rows], [(filed[0]["fingerprint"], 101)])
        self.assertIn("at", rows[0])

    def test_open_issue_is_not_refiled_closed_issue_with_recurrence_is(self) -> None:
        self.journal(exit_row("manage", "mechanism_failure", "KeyError: 'state'"))
        watch.run_pass(self.cfg)
        self.assertEqual(len(self.gh.created), 1)

        watch.run_pass(self.cfg)
        self.journal(exit_row("manage", "mechanism_failure", "KeyError: 'state'"))
        watch.run_pass(self.cfg)
        self.assertEqual(len(self.gh.created), 1, "open issue must not be refiled")

        self.gh.close(101)
        watch.run_pass(self.cfg)
        self.assertEqual(len(self.gh.created), 1, "closed issue without recurrence stays closed")

        self.journal(exit_row("manage", "mechanism_failure", "KeyError: 'state'"))
        watch.run_pass(self.cfg)
        self.assertEqual(len(self.gh.created), 2, "recurrence after close refiles")
        self.assertEqual([r["issue"] for r in self.events("watch")], [101, 102])

    def test_no_signals_makes_no_call(self) -> None:
        self.journal(exit_row("dispatch", "completed", None), exit_row("worker", "unknown", "scope exited early"),
                     exit_row("review", "interrupted", "stuck"))
        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(self.events("watch"), [])

    def test_sixth_fingerprint_waits_for_the_next_pass(self) -> None:
        self.journal(*(exit_row("worker", "mechanism_failure", f"RuntimeError: boom {code}") for code in range(1, 7)))
        first = watch.run_pass(self.cfg)
        self.assertEqual(len(first), 5)
        self.assertEqual(len(self.gh.created), 5)
        second = watch.run_pass(self.cfg)
        self.assertEqual(len(second), 1)
        self.assertEqual(len({r["fingerprint"] for r in self.events("watch")}), 6)

    def test_dry_run_prints_without_gh_or_journal(self) -> None:
        self.journal(exit_row("gate", "unknown", "check_timeout"))
        with mock.patch("builtins.print") as out:
            self.assertEqual(len(watch.run_pass(self.cfg, dry_run=True)), 1)
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(self.events("watch"), [])
        self.assertTrue(any("check_timeout" in str(call) for call in out.call_args_list))

    def test_body_carries_attempt_log_tail_and_reproduce_command(self) -> None:
        log = self.cfg.factory / "logs" / "7-attempt-1.log"
        log.parent.mkdir()
        log.write_text("".join(f"line {i}\n" for i in range(60)))
        self.journal(
            {"event": "attempt", "at": "2026-01-02T11:59:00Z", "ticket": 7, "attempt": 1, "log": str(log)},
            exit_row("worker", "mechanism_failure", "FileNotFoundError: 'omp'", ticket=7, attempt=1),
        )
        watch.run_pass(self.cfg)
        body = self.gh.created[0][self.gh.created[0].index("--body") + 1]
        self.assertIn("line 59", body)
        self.assertNotIn("line 19\n", body)
        self.assertIn("events.jsonl", body)

    def test_host_conditions_are_not_filed(self) -> None:
        self.journal(exit_row("worker", "unknown", "worker_exit:1"), exit_row("worker", "unknown", "worker_exit:-15"),
                     exit_row("triage", "mechanism_failure", "triage_endpoint_unavailable"),
                     exit_row("triage-ticket", "unknown", "triage_endpoint_timeout"),
                     exit_row("manage", "mechanism_failure", "github_command_failed"))
        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])

    def test_one_issue_per_reason_across_stages_and_per_journal_source_across_codes(self) -> None:
        self.journal(*(exit_row(stage, "mechanism_failure", "FileNotFoundError: 'omp'")
                       for stage in ("worker", "ticket", "dispatcher")))
        errors = [{"source": "events.jsonl", "scope": "executions", "code": "missing_enter"},
                  {"source": "events.jsonl", "scope": "executions", "code": "identity_conflict"},
                  {"source": "filesystem", "scope": "resources", "code": "lock_unavailable"}]
        with mock.patch.object(watch, "runtime_errors", return_value=errors):
            filed = watch.run_pass(self.cfg)
        titles = sorted(watch.title(s) for s in filed)
        self.assertEqual(titles, [
            "factory runtime failure: lifecycle worker, ticket, dispatcher FileNotFoundError: 'omp'",
            "factory runtime failure: runtime events.jsonl identity_conflict, missing_enter",
            "factory runtime failure: runtime filesystem lock_unavailable",
        ])
        self.assertEqual(len(self.gh.created), 3)
        journal = next(b for b in (c[c.index("--body") + 1] for c in self.gh.created) if "identity_conflict" in b)
        self.assertIn("missing_enter", journal)

    def test_unit_and_runtime_signals_are_fingerprinted(self) -> None:
        with mock.patch.object(watch, "failed_units", return_value=[("factory-widgets-dashboard.service", "● failed")]), \
             mock.patch.object(watch, "runtime_errors", return_value=[{"source": "events.jsonl", "scope": "journal", "code": "unreadable"}]):
            filed = watch.run_pass(self.cfg)
        self.assertEqual({f["kind"] for f in filed}, {"unit", "runtime"})
        self.assertEqual(len(self.gh.created), 2)
        bodies = [c[c.index("--body") + 1] for c in self.gh.created]
        self.assertTrue(any("factory-widgets-dashboard.service" in b and "systemctl --user" in b for b in bodies))
        self.assertTrue(any("unreadable" in b and "--runtime-json" in b for b in bodies))

    def test_failed_units_sees_own_crashed_pass_and_only_this_repo(self) -> None:
        """Under ExecStopPost= the pass unit is still active, so its failure arrives as $SERVICE_RESULT."""
        listed = ("factory-widgets-dashboard.service loaded failed failed factory dashboard\n"
                  "factory-other.service loaded failed failed another repo\n")

        def fake_run(cmd, **kwargs):
            out = listed if "list-units" in cmd else f"● {cmd[-1]}: code=exited, status=1/FAILURE\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")

        env = {"SERVICE_RESULT": "exit-code", "EXIT_CODE": "exited", "EXIT_STATUS": "1"}
        with mock.patch.object(subprocess, "run", fake_run), mock.patch.dict("os.environ", env):
            units = dict(REAL_FAILED_UNITS(self.cfg))
        self.assertEqual(set(units), {"factory-widgets-dashboard.service", "factory-widgets.service"})
        self.assertIn("SERVICE_RESULT=exit-code EXIT_CODE=exited EXIT_STATUS=1", units["factory-widgets.service"])
        with mock.patch.object(subprocess, "run", fake_run), mock.patch.dict("os.environ", {"SERVICE_RESULT": "success"}):
            self.assertEqual([n for n, _ in REAL_FAILED_UNITS(self.cfg)], ["factory-widgets-dashboard.service"])

    def test_failed_units_excludes_other_repositories_with_same_prefix(self) -> None:
        listed = ("factory-widgets.service loaded failed failed factory pass\n"
                  "factory-widgets-dashboard.service loaded failed failed factory dashboard\n"
                  "factory-widgets-api.service loaded failed failed another repo pass\n"
                  "factory-widgets-api-dashboard.service loaded failed failed another repo dashboard\n")

        def fake_run(cmd, **kwargs):
            out = listed if "list-units" in cmd else f"● {cmd[-1]}: failed\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")

        with mock.patch.object(subprocess, "run", side_effect=fake_run) as run, \
             mock.patch.dict("os.environ", {"SERVICE_RESULT": "success"}):
            units = REAL_FAILED_UNITS(self.cfg)
        expected = ["factory-widgets.service", "factory-widgets-dashboard.service"]
        self.assertCountEqual([name for name, _ in units], expected)
        status_units = [call.args[0][-1] for call in run.call_args_list if "status" in call.args[0]]
        self.assertCountEqual(status_units, expected)

    def test_runtime_errors_skip_steady_state_codes(self) -> None:
        payload = json.dumps({"errors": [
            {"source": "unit", "scope": "systemd", "code": "transitioning"},
            {"source": "events.jsonl", "scope": "journal", "code": "byte_limit"},
            {"source": "events.jsonl", "scope": "history", "code": "event_limit"},
            {"source": "proc", "scope": "executions", "code": "descendants_not_scanned"},
            {"source": "events.jsonl", "scope": "journal", "code": "unreadable"},
        ]})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, payload, "")):
            errors = REAL_RUNTIME_ERRORS(self.cfg)
        self.assertEqual([e["code"] for e in errors], ["unreadable"])

    def test_runtime_errors_skip_audit_rows_in_the_shared_journal(self) -> None:
        # `dispatch.record` audit rows share events.jsonl with lifecycle rows by design, so
        # every live journal reports `unsupported_record`; it is steady state, not a failure.
        payload = json.dumps({"errors": [
            {"source": "events.jsonl", "scope": "history", "code": "unsupported_record"},
            {"source": "events.jsonl", "scope": "history", "code": "invalid_json"},
        ]})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, payload, "")):
            errors = REAL_RUNTIME_ERRORS(self.cfg)
        self.assertEqual([e["code"] for e in errors], ["invalid_json"])

    @mock.patch.object(watch, "OUTCOME_CODES", watch.OUTCOME_CODES - {"gate_failed"})
    def test_repeated_escalation_code_files_one_bug_listing_every_ticket(self) -> None:
        self.journal(*(escalate_row(n, "gate_failed", f"gate failed on #{n}") for n in (1, 2, 3)))
        watch.run_pass(self.cfg)
        self.assertEqual(len(self.gh.created), 1)
        body = self.gh.created[0][self.gh.created[0].index("--body") + 1]
        self.assertIn("Fingerprint: escalation:gate_failed", body)
        for n in (1, 2, 3):
            self.assertIn(f"#{n}", body)
            self.assertIn(f"gate failed on #{n}", body)
            self.assertIn(f".factory/escalations/{n}.md", body)
        self.assertEqual([r["fingerprint"] for r in self.events("watch")], ["escalation:gate_failed"])

    def test_repeated_escalation_needs_distinct_tickets_inside_the_window(self) -> None:
        old = (datetime.now(UTC) - timedelta(days=watch.REPEAT_DAYS + 1)).isoformat().replace("+00:00", "Z")
        self.journal(
            escalate_row(1, "gate_failed", "two tickets"), escalate_row(2, "gate_failed", "two tickets"),
            *(escalate_row(5, "budget", f"same ticket {i}") for i in range(3)),
            escalate_row(7, "worker_stuck", "stale", at=old),
            escalate_row(8, "worker_stuck", "fresh"), escalate_row(9, "worker_stuck", "fresh"),
            *(escalate_row(n, None, "pre-code row") for n in (11, 12, 13)),
        )
        watch.run_pass(self.cfg)
        self.assertEqual(self.gh.created, [])
        self.assertEqual(self.events("watch"), [])

    def test_repeated_no_change_outcome_is_not_filed(self) -> None:
        # #300: a worker that finds its ticket already fixed commits nothing; filing that as a
        # factory bug would feed watch the next no-change ticket.
        self.journal(*(escalate_row(n, "no_change", "committed nothing") for n in (1, 2, 3)))
        watch.run_pass(self.cfg)
        self.assertEqual(self.gh.created, [])

    def test_repeated_scope_conflict_outcome_is_not_filed(self) -> None:
        # #1313: a native worker's `blocked` is the ticket's question for a human.
        self.journal(*(escalate_row(n, "scope_conflict", "worker blocked: needs a decision") for n in (1, 2, 3)))
        watch.run_pass(self.cfg)
        self.assertEqual(self.gh.created, [])

    def test_repeated_review_revise_outcome_is_not_filed(self) -> None:
        self.journal(*(escalate_row(n, "review_revise", "review requested changes") for n in (1, 2, 3)))
        watch.run_pass(self.cfg)
        self.assertEqual(self.gh.created, [])


class HostFakeGh(FakeGh):
    def __call__(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        if cmd[:3] == ["gh", "issue", "create"]:
            result = super().__call__(cmd, **kwargs)
            issue = self.issues[self.next_issue]
            issue.update(assignees=[], comments=[],
                         labels=[{"name": label} for label in cmd[cmd.index("--label") + 1].split(",")])
            return result
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.issues[int(cmd[3])]), "")
        if cmd[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(
                [{"number": n, "body": issue["body"]} for n, issue in self.issues.items()
                 if issue["state"] == "OPEN"]), "")
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.issues[int(cmd[3])]["comments"].append(
                {"body": cmd[cmd.index("--body") + 1], "createdAt": lifecycle._now()})
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "issue", "edit"]:
            self.issues[int(cmd[3])]["body"] = cmd[cmd.index("--body") + 1]
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "issue", "close"]:
            self.issues[int(cmd[3])].update(state="CLOSED", closedAt=lifecycle._now())
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected command {cmd}")


class PersistentHostConditionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cfg = config.Config(self.root, REPO)
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.gh = HostFakeGh()
        for patch in (
            mock.patch.object(dispatch, "run", self.gh),
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def journal(self, *rows: dict) -> None:
        for row in rows:
            lifecycle.append(dispatch.EVENTS, row)

    @staticmethod
    def ago(minutes: int) -> str:
        return (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")

    def failures(self, first: int, last: int) -> tuple[dict, ...]:
        return (
            exit_row("triage", "mechanism_failure", "triage_endpoint_unavailable", at=self.ago(first)),
            exit_row("triage", "mechanism_failure", "triage_endpoint_unavailable",
                     at=self.ago((first + last) // 2)),
            exit_row("triage", "mechanism_failure", "triage_endpoint_unavailable", at=self.ago(last)),
        )

    def test_persistent_host_condition_files_with_evidence_and_host_label(self) -> None:
        rows = self.failures(70, 5)
        self.journal(*rows)

        filed = watch.run_pass(self.cfg)

        self.assertEqual(len(filed), 1)
        create = self.gh.created[0]
        self.assertEqual(create[create.index("--label") + 1], "bug,host,needs-triage")
        body = create[create.index("--body") + 1]
        self.assertIn("persistent host condition", body)
        for row in rows:
            self.assertIn(row["execution_id"], body)

    def test_transient_host_condition_is_not_filed(self) -> None:
        self.journal(*self.failures(10, 1))

        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])

    def test_successful_triage_pass_clears_and_closes_host_condition(self) -> None:
        self.enterContext(mock.patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        self.journal(*self.failures(70, 5))
        watch.run_pass(self.cfg)
        self.journal(exit_row("triage", "completed", None))

        with mock.patch.object(watch, "QUIET_PERIOD", timedelta(0)):
            watch.run_pass(self.cfg)

        self.assertEqual(self.gh.issues[101]["state"], "CLOSED")

    def test_two_installs_dedupe_the_same_host_condition(self) -> None:
        self.journal(*self.failures(70, 5))
        watch.run_pass(self.cfg)

        other_root = self.root / "other"
        other = config.Config(other_root, "other/widgets")
        other.factory.mkdir(parents=True)
        dispatch.configure(other)
        for row in self.failures(70, 5):
            lifecycle.append(dispatch.EVENTS, row)
        watch.run_pass(other)

        self.assertEqual(len(self.gh.created), 1)
        self.assertIn("- `other/widgets`", self.gh.issues[101]["body"])

    def test_host_failure_threshold_is_configurable(self) -> None:
        root = self.root / "configured"
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
        (root / config.CONFIG_NAME).write_text(
            '[repo]\nslug = "acme/widgets"\n[watch]\nhost_failure_minutes = 15\n'
        )

        with mock.patch.object(config, "host_config", return_value={}):
            loaded = config.load(root)

        self.assertEqual(loaded.watch_host_failure_minutes, 15)

    def test_host_condition_keeps_watch_triage_route_until_success(self) -> None:
        self.journal(*self.failures(70, 5))
        fingerprint = watch.fingerprint("host", "triage_endpoint_unavailable")

        signals = {signal["fingerprint"]: signal for signal in watch.signals(
            self.cfg, lifecycle.read_events(dispatch.EVENTS)
        )}
        self.assertIn(fingerprint, signals)
        self.assertEqual(
            watch.title(signals[fingerprint]),
            "factory runtime failure: host triage triage_endpoint_unavailable",
        )

        self.journal(exit_row("triage", "completed", None))
        self.assertNotIn(
            fingerprint,
            {signal["fingerprint"] for signal in watch.signals(
                self.cfg, lifecycle.read_events(dispatch.EVENTS)
            )},
        )

    def test_success_separates_host_blips(self) -> None:
        self.journal(
            exit_row("manage", "mechanism_failure", "github_command_failed", at=self.ago(3 * 24 * 60)),
            exit_row("manage", "completed", None, at=self.ago(2 * 24 * 60)),
            exit_row("manage", "mechanism_failure", "github_command_failed", at=self.ago(1)),
        )

        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])

    def test_long_gap_between_host_failures_breaks_streak(self) -> None:
        self.journal(
            exit_row("manage", "mechanism_failure", "github_command_failed", at=self.ago(3 * 24 * 60)),
            exit_row("manage", "mechanism_failure", "github_command_failed", at=self.ago(1)),
        )

        self.assertEqual(watch.signals(self.cfg, lifecycle.read_events(dispatch.EVENTS)), [])
        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])

    def test_host_failure_gap_uses_configured_threshold(self) -> None:
        self.cfg.watch_host_failure_minutes = 15
        self.journal(*self.failures(70, 5))

        self.assertEqual(watch.signals(self.cfg, lifecycle.read_events(dispatch.EVENTS)), [])
        self.assertEqual(watch.run_pass(self.cfg), [])
        self.assertEqual(self.gh.calls, [])


class WatchOutcomeEscalationTest(unittest.TestCase):
    def test_repeated_ci_failed_outcome_is_not_filed(self) -> None:
        rows = [escalate_row(n, "ci_failed", "PR checks failed") for n in (1, 2, 3)]

        self.assertEqual(watch.repeated_escalations(rows), {})

    def test_repeated_pr_feedback_outcome_is_not_filed(self) -> None:
        rows = [escalate_row(n, "pr_feedback", "PR feedback remains") for n in (1, 2, 3)]

        self.assertEqual(watch.repeated_escalations(rows), {})

    def test_repeated_gate_failed_outcome_is_not_filed(self) -> None:
        rows = [escalate_row(n, "gate_failed", "project gate failed") for n in (1, 2, 3)]

        self.assertEqual(watch.repeated_escalations(rows), {})

    def test_repeated_budget_outcome_is_not_filed(self) -> None:
        rows = [escalate_row(n, "budget", "wall-clock budget exceeded") for n in (1, 2, 3)]

        self.assertEqual(watch.repeated_escalations(rows), {})




class ControlBandRuleTest(unittest.TestCase):
    def test_in_band_data_fires_nothing_and_each_rule_fires_once(self) -> None:
        rules = (
            config.BandRule(kind="sigma", tier="log", sigma=3.0, count=1, span=1),
            config.BandRule(kind="sigma", tier="log", sigma=2.0, count=2, span=3),
            config.BandRule(kind="same_side", tier="log", count=8, span=8),
        )

        self.assertEqual(watch.fired_rules(rules, mean=0.0, deviation=1.0, values=[0.5, -0.5] * 4), [])
        cases = (
            ([0.0] * 7 + [3.1], rules[0]),
            ([0.0] * 5 + [2.1, 0.0, 2.1], rules[1]),
            ([0.5] * 8, rules[2]),
        )
        for values, expected in cases:
            with self.subTest(rule=expected):
                self.assertEqual(watch.fired_rules(rules, mean=0.0, deviation=1.0, values=values), [expected])

    def test_daily_metrics_cover_rates_cycle_time_rework_checks_and_tests(self) -> None:
        day = datetime(2026, 10, 24, tzinfo=UTC)
        at = lambda hour: day.replace(hour=hour).isoformat()
        test_id = "tests.test_status.StatusTest.test_port"
        rows = [
            {"event": "attempt", "ticket": 1, "gate": "FAIL", "at": at(10)},
            {"event": "attempt", "ticket": 2, "gate": "PASS", "at": at(10)},
            {"event": "lifecycle", "kind": "result", "stage": "gate-check", "ticket": 1,
             "check": "test", "passed": False, "failed_tests": [test_id], "at": at(10)},
            {"event": "claimed", "ticket": 2, "at": at(9)},
            {"event": "review", "ticket": 2, "at": at(10)},
            {"event": "review", "ticket": 2, "at": at(11)},
            {"event": "review", "ticket": 2, "at": at(12)},
            {"event": "merged", "ticket": 2, "at": at(13)},
            {"event": "escalate", "ticket": 1, "code": "gate_failed", "at": at(13)},
        ]

        points = watch.metric_series(rows, day.date(), day.date())
        values = {name: series[day.date().isoformat()]["value"] for name, series in points.items()}

        self.assertEqual(values["gate_failure_rate"], 0.5)
        self.assertEqual(values["gate_failures_by_check:test"], 1.0)
        self.assertEqual(values[f"gate_failures_by_test:{test_id}"], 1.0)
        self.assertEqual(values["ready_for_human_rate"], 0.5)
        self.assertEqual(values["claim_to_merge_hours"], 4.0)
        self.assertEqual(values["rework_rounds"], 1.0)


    def test_days_without_denominators_are_missing_but_counts_are_zero(self) -> None:
        first = datetime(2026, 10, 23, tzinfo=UTC)
        second = first + timedelta(days=1)
        test_id = "tests.test_status.StatusTest.test_port"
        rows = [
            {"event": "attempt", "ticket": 1, "gate": "FAIL", "at": first.isoformat()},
            {"event": "lifecycle", "kind": "result", "stage": "gate-check", "ticket": 1,
             "check": "test", "passed": False, "failed_tests": [test_id], "at": first.isoformat()},
            {"event": "claimed", "ticket": 1, "at": first.isoformat()},
            {"event": "review", "ticket": 1, "at": first.isoformat()},
            {"event": "merged", "ticket": 1, "at": first.replace(hour=1).isoformat()},
        ]

        points = watch.metric_series(rows, first.date(), second.date())
        missing = second.date().isoformat()

        for metric in ("gate_failure_rate", "ready_for_human_rate", "claim_to_merge_hours", "rework_rounds"):
            self.assertIsNone(points[metric][missing]["value"], metric)
        self.assertEqual(points["gate_failures_by_check:test"][missing]["value"], 0.0)
        self.assertEqual(points[f"gate_failures_by_test:{test_id}"][missing]["value"], 0.0)

    def test_missing_days_do_not_skew_band_baseline_or_fire_on_idle_today(self) -> None:
        today = datetime(2026, 10, 24, tzinfo=UTC)
        cfg = config.Config(Path("."), REPO)
        cfg.watch_bands = [config.Band(
            metric="ready_for_human_rate",
            window_days=28,
            rules=(
                config.BandRule(kind="sigma", tier="log", sigma=3.0, count=1, span=1),
                config.BandRule(kind="same_side", tier="log", count=8, span=8),
            ),
        )]
        sparse_rows = [
            {"event": "merged", "ticket": 1, "at": (today - timedelta(days=28)).isoformat()},
            {"event": "escalate", "ticket": 2, "at": (today - timedelta(days=14)).isoformat()},
            {"event": "escalate", "ticket": 3, "at": today.isoformat()},
        ]
        idle_rows = [
            {"event": "merged", "ticket": ago, "at": (today - timedelta(days=ago)).isoformat()}
            for ago in range(28, 7, -1)
        ]

        self.assertEqual(watch.band_signals(cfg, sparse_rows, today), [])
        self.assertEqual(watch.band_signals(cfg, idle_rows, today), [])


class ControlBandWatchTest(unittest.TestCase):
    TEST_ID = "comfyui::tests::status_reports_stopped_when_saved_comfyui_pid_is_gone"
    ENGINE = "factory/engine"
    NOW = datetime(2026, 10, 24, 23, tzinfo=UTC)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cfg = config.Config(self.root, REPO)
        self.cfg.watch_engine_repo = self.ENGINE
        self.cfg.watch_bands = [
            config.Band(
                metric="gate_failures_by_test",
                window_days=28,
                rules=(config.BandRule(
                    kind="sigma", tier="act", sigma=3.0, count=1, span=1,
                    min_tickets=2,
                ),),
            ),
        ]
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.gh = HostFakeGh()
        for patch in (
            mock.patch.object(dispatch, "run", self.gh),
            mock.patch.object(watch, "failed_units", return_value=[]),
            mock.patch.object(watch, "runtime_errors", return_value=[]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def rows(self) -> list[dict]:
        rows = []
        for ago in range(28, 0, -1):
            at = (self.NOW - timedelta(days=ago)).replace(hour=12).isoformat()
            rows.append({"event": "attempt", "ticket": 100 + ago, "gate": "PASS", "at": at})
        for ticket, pr, minute in ((17, 25, 6), (73, 74, 56)):
            at = self.NOW.replace(hour=15, minute=minute).isoformat()
            rows += [
                {"event": "pr-opened", "ticket": ticket, "pr": pr, "at": at},
                {"event": "lifecycle", "kind": "result", "stage": "gate-check",
                 "ticket": ticket, "check": "test", "passed": False,
                 "failed_tests": [self.TEST_ID], "changed_paths": [f"src/change_{ticket}.py"], "at": at},
                escalate_row(ticket, "gate_failed", "gate failed after rebase onto moved main", at=at),
            ]
        return rows

    def journal(self, rows: list[dict]) -> None:
        for row in rows:
            lifecycle.append(dispatch.EVENTS, row)

    def test_rocm_cli_replay_files_one_issue_then_dedupes_and_closes_in_band(self) -> None:
        self.enterContext(mock.patch.object(dispatch, "_open_ticket_prs", return_value=[]))
        self.journal(self.rows())

        filed = watch.run_pass(self.cfg, now=self.NOW)

        self.assertEqual(len(filed), 1)
        self.assertEqual(len(self.gh.created), 1)
        create = self.gh.created[0]
        self.assertEqual(create[create.index("--label") + 1], "bug,needs-triage")
        body = create[create.index("--body") + 1]
        self.assertIn(self.TEST_ID, body)
        self.assertIn("PR #25", body)
        self.assertIn("PR #74", body)
        self.assertFalse(any("pr" in call[:3] for call in self.gh.calls))
        self.assertTrue(all(
            call[call.index("--repo") + 1] == self.ENGINE
            for call in self.gh.calls if "--repo" in call
        ))

        watch.run_pass(self.cfg, now=self.NOW)
        self.assertEqual(len(self.gh.created), 1)

        with mock.patch.object(watch, "_age", return_value=timedelta(days=2)):
            watch.run_pass(self.cfg, now=self.NOW + timedelta(days=2))
        self.assertEqual(self.gh.issues[101]["state"], "CLOSED")

    def test_single_new_test_failure_files_nothing(self) -> None:
        self.journal([row for row in self.rows() if row.get("ticket") != 73])

        self.assertEqual(watch.run_pass(self.cfg, now=self.NOW), [])
        self.assertEqual(self.gh.created, [])

    def test_in_progress_attempt_failures_from_446_do_not_raise_alarm(self) -> None:
        rows = [row for row in self.rows() if row.get("event") == "attempt"]
        failures = (
            (420, 3, 6),
            (420, 3, 11),
            (369, 4, 16),
        )
        for ticket, attempt, minute in failures:
            rows.append({
                "event": "lifecycle", "kind": "result", "stage": "gate-check",
                "ticket": ticket, "attempt": attempt, "check": "test", "passed": False,
                "failed_tests": [self.TEST_ID], "changed_paths": ["factory/dispatch.py"],
                "at": self.NOW.replace(hour=15, minute=minute).isoformat(),
            })

        self.assertEqual(watch.band_signals(self.cfg, rows, self.NOW), [])

    def test_recorded_unmerged_heads_from_446_do_not_raise_alarm(self) -> None:
        rows = [row for row in self.rows() if row.get("event") == "attempt"]
        at = self.NOW.replace(hour=15, minute=17).isoformat()
        for ticket, attempt in ((420, 3), (369, 4)):
            rows.append({
                "event": "attempt", "ticket": ticket, "attempt": attempt, "gate": "FAIL",
                "head": f"worker-{ticket}-{attempt}", "at": at,
            })
        for ticket, attempt, minute in ((420, 3, 6), (420, 3, 11), (369, 4, 16)):
            rows.append({
                "event": "lifecycle", "kind": "result", "stage": "gate-check",
                "ticket": ticket, "attempt": attempt, "check": "test", "passed": False,
                "failed_tests": [
                    (
                        "tests.test_risk_merge.HighPipelineBoundaryTest."
                        "test_high_disagree_checks_all_agree_approves_and_merges_without_human"
                    ),
                ],
                "changed_paths": ["factory/dispatch.py"],
                "at": self.NOW.replace(hour=15, minute=minute).isoformat(),
            })
        other_heads = [
            {"event": "merged", "ticket": ticket, "head": f"other-{ticket}", "at": at}
            for ticket in (420, 369)
        ]

        for merged in ([], other_heads):
            with self.subTest(other_heads_merged=bool(merged)):
                self.assertEqual(watch.band_signals(self.cfg, rows + merged, self.NOW), [])

    def test_redispatch_reused_attempt_number_keeps_old_failure_unmerged(self) -> None:
        rows = [row for row in self.rows() if row.get("event") == "attempt"]
        at = self.NOW.replace(hour=15).isoformat()
        for ticket in (17, 73):
            rows += [
                {
                    "event": "lifecycle", "kind": "result", "stage": "gate-check",
                    "dispatcher_run_id": f"old-{ticket}", "ticket": ticket, "attempt": 1,
                    "check": "test", "passed": False, "failed_tests": [self.TEST_ID],
                    "changed_paths": ["factory/dispatch.py"], "at": at,
                },
                {
                    "event": "attempt", "dispatcher_run_id": f"old-{ticket}",
                    "ticket": ticket, "attempt": 1, "head": f"unmerged-{ticket}", "at": at,
                },
                {
                    "event": "attempt", "dispatcher_run_id": f"new-{ticket}",
                    "ticket": ticket, "attempt": 1, "head": f"landed-{ticket}", "at": at,
                },
                {
                    "event": "merged", "ticket": ticket, "head": f"landed-{ticket}", "at": at,
                },
            ]

        self.assertEqual(watch.band_signals(self.cfg, rows, self.NOW), [])

    def test_duplicate_rows_for_one_merged_attempt_count_once(self) -> None:
        at = self.NOW.replace(hour=15).isoformat()
        failure = {
            "event": "lifecycle", "kind": "result", "stage": "gate-check",
            "ticket": 17, "attempt": 3, "check": "test", "passed": False,
            "failed_tests": [self.TEST_ID], "changed_paths": ["factory/dispatch.py"], "at": at,
        }
        rows = [
            failure,
            {**failure, "event_id": "duplicate"},
            {"event": "attempt", "ticket": 17, "attempt": 3, "head": "landed", "at": at},
            {"event": "merged", "ticket": 17, "head": "landed", "at": at},
        ]

        points = watch.metric_series(rows, self.NOW.date(), self.NOW.date())

        self.assertEqual(
            points["gate_failures_by_check:test"][self.NOW.date().isoformat()]["value"],
            1.0,
        )
        self.assertEqual(
            points[f"gate_failures_by_test:{self.TEST_ID}"][self.NOW.date().isoformat()]["value"],
            1.0,
        )

    def test_main_and_merged_head_failures_still_raise_alarm(self) -> None:
        main_rows = self.rows()
        merged_rows = self.rows()
        landed = []
        for row in merged_rows:
            if row.get("stage") != "gate-check":
                continue
            row["attempt"] = 1
            head = f"head-{row['ticket']}"
            landed += [
                {"event": "attempt", "ticket": row["ticket"], "attempt": 1,
                 "head": head, "at": row["at"]},
                {"event": "merged", "ticket": row["ticket"], "head": head, "at": row["at"]},
            ]
        merged_rows += landed

        for source, rows in (("main", main_rows), ("merged", merged_rows)):
            with self.subTest(source=source):
                self.assertEqual(len(watch.band_signals(self.cfg, rows, self.NOW)), 1)

    def test_changed_test_does_not_count_as_flake_evidence(self) -> None:
        rows = self.rows()
        failed = next(
            row for row in rows
            if row.get("ticket") == 17 and row.get("stage") == "gate-check"
        )
        failed["changed_paths"] = ["src/comfyui.rs"]

        self.assertEqual(watch.band_signals(self.cfg, rows, self.NOW), [])

    def test_repo_relative_unittest_id_maps_to_test_directory(self) -> None:
        rows = self.rows()
        for row in rows:
            if row.get("stage") == "gate-check":
                row["failed_tests"] = ["test_watch.ControlBandWatchTest.test_example"]
                row["changed_paths"] = ["tests/test_watch.py"]

        self.assertEqual(watch.band_signals(self.cfg, rows, self.NOW), [])

    def test_unmappable_rust_test_id_does_not_count_as_unchanged(self) -> None:
        for test_id, source in (
            ("tests::foo", "crates/rocm-core/src/lib.rs"),
            ("foo", "apps/rocm/tests/foo.rs"),
        ):
            rows = self.rows()
            for row in rows:
                if row.get("stage") == "gate-check":
                    row["failed_tests"] = [test_id]
                    row["changed_paths"] = [source]
            with self.subTest(test_id=test_id):
                self.assertEqual(watch.band_signals(self.cfg, rows, self.NOW), [])

    def test_log_and_diagnose_tiers_make_no_github_write(self) -> None:
        base = {
            "kind": "band", "stage": "control-band", "key": "gate_failure_rate",
            "metric": "gate_failure_rate", "rule": "1 of 1 beyond 3 sigma",
            "rows": [], "excerpt": "metric evidence", "log": None,
            "latest": self.NOW.isoformat(), "command": "factory watch --dry-run",
        }
        observed = [
            {**base, "fingerprint": "band-log", "tier": "log"},
            {**base, "fingerprint": "band-diagnose", "tier": "diagnose"},
        ]

        with mock.patch.object(watch, "signals", return_value=observed), \
                mock.patch("factory.triage.call_llm", return_value="Likely shared port contention.") as model:
            returned = watch.run_pass(self.cfg, now=self.NOW)

        self.assertEqual(returned, observed)
        self.assertEqual(observed[1]["diagnosis"], "Likely shared port contention.")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.gh.calls, [])



def setUpModule() -> None:
    from unittest.mock import patch

    abi = patch("factory.darwin_observer.abi_facts",
                return_value=("darwin", "arm64", 8, "little", (27, 2)))
    abi.start()
    unittest.addModuleCleanup(abi.stop)


if __name__ == "__main__":
    unittest.main()


class DispatcherFingerprintTest(unittest.TestCase):
    def signals(self, rows):
        cfg = config.Config(Path("/unused"), REPO)
        with mock.patch.object(watch, "failed_units", return_value=[]), \
             mock.patch.object(watch, "runtime_errors", return_value=[]):
            return watch.signals(cfg, rows)

    def test_dispatcher_subcauses_dedupe_across_issues(self):
        rows = []
        for n in (873, 925):
            reasons = [
                (f"own-host claim expired during an unfinished attempt with an open PR; "
                 f"worktree kept at /tmp/wt-{n}; local HEAD {n:040x}"),
                (f"dispatcher error: ConfigError(\"`git worktree add /tmp/wt-{n} agent/{n}` "
                 f"failed: fatal: '/tmp/wt-{n}' already exists\"); worktree kept at /tmp/wt-{n}"),
                (f"dispatcher error: ConfigError('`gh api graphql -f query=issue{n}` failed: "
                 f"gh: HTTP 502: Bad Gateway (request id {n}:ABCD)'); worktree kept at /tmp/wt-{n}"),
                (f"dispatcher error: ConfigError('`gh api graphql -f query=issue{n}` failed: "
                 f"gh: API rate limit exceeded for user ID {n}.'); worktree kept at /tmp/wt-{n}"),
            ]
            rows.extend(escalate_row(n + i, "dispatcher_error", reason)
                        for i, reason in enumerate(reasons))
        signals = self.signals(rows)
        self.assertEqual(len(signals), 4)
        self.assertEqual(len({s["fingerprint"] for s in signals}), 4)
        for signal in signals:
            self.assertTrue(signal["fingerprint"].startswith("escalation:dispatcher_error:"))
            self.assertEqual(len(signal["rows"]), 2)

    def test_other_escalation_fingerprint_and_admission_unchanged(self):
        rows = [escalate_row(n, "claim_failure", f"claim failed #{n}") for n in (1, 2, 3)]
        self.assertEqual([s["fingerprint"] for s in self.signals(rows)], ["escalation:claim_failure"])
        self.assertEqual(self.signals(rows[:2]), [])
        dispatcher = [escalate_row(n, "dispatcher_error", f"ValueError('issue {n}')")
                      for n in (1, 2)]
        self.assertEqual(self.signals(dispatcher), [])


class ProductionDispatcherFingerprintTest(DispatcherFingerprintTest):
    def test_real_command_rows_dedupe_without_argv_or_output_identity(self):
        rows = []
        causes = []
        for n in (873, 925):
            commands = [
                (["git", "worktree", "add", f"/tmp/wt-{n}", f"agent/{n}"],
                 f"fatal: '/tmp/wt-{n}' already exists"),
                (["gh", "api", "graphql", "-f", f"query=issue{n}"],
                 f"gh: HTTP 502: Bad Gateway (request id {n}:ABCD)"),
                (["gh", "api", "graphql", "-f", f"query=issue{n}"],
                 f"gh: API rate limit exceeded for user ID {n}."),
            ]
            reasons = ["own-host claim expired during an unfinished attempt with an open PR"]
            reasons += [f"dispatcher error: {subprocess.CalledProcessError(1, argv, '', stderr)!r}"
                        for argv, stderr in commands]
            for i, reason in enumerate(reasons):
                row = escalate_row(n + i, "dispatcher_error",
                                   f"{reason}; worktree kept at /tmp/wt-{n}")
                rows.append(row)
                causes.append(watch._dispatcher_cause(row))
        self.assertEqual(causes[:4], causes[4:])
        self.assertIn("git worktree add", causes[1])
        self.assertIn("gh api graphql", causes[2])
        self.assertEqual(len({s["fingerprint"] for s in self.signals(rows)}), 4)

    def test_command_verbs_separate_and_free_text_arguments_dedupe(self):
        causes = []
        for n in (873, 925):
            for verb in ("comment", "merge"):
                argv = ["gh", "pr", verb, str(n), "--body",
                        f"ticket {n} aaaabbbb-cccc-dddd-eeee-{n:012d}"]
                exc = subprocess.CalledProcessError(1, argv, f"output {n}", f"failure {n}")
                causes.append(watch._dispatcher_cause({"reason": f"dispatcher error: {exc!r}"}))
        self.assertEqual(causes[:2], causes[2:])
        self.assertNotEqual(causes[0], causes[1])
        self.assertIn("gh pr comment", causes[0])

    def test_volatile_first_operands_dedupe(self):
        for argv, verb in (
            (["gh", "api", "repos/o/r/issues/{n}/comments"], "gh api"),
            (["git", "merge", "{n:040x}"], "git merge"),
            (["git", "-C", "/tmp/wt-{n}", "checkout", "agent/{n}"], "git checkout"),
        ):
            with self.subTest(verb=verb):
                causes = {
                    watch._dispatcher_cause({"reason": "dispatcher error: " + repr(
                        subprocess.CalledProcessError(1, [word.format(n=n) for word in argv], "", "no"))})
                    for n in (873, 925)
                }
                self.assertEqual(causes, {f"CalledProcessError:{verb}"})

    def test_timeout_and_requeue_read_rows_keep_the_command_verb(self):
        for n in (873, 925):
            argv = ["gh", "issue", "view", str(n)]
            failed = subprocess.CalledProcessError(1, argv, "", "no")
            timed_out = subprocess.TimeoutExpired(argv, n / 7)
            for exc, name in ((failed, "CalledProcessError"), (timed_out, "TimeoutExpired")):
                for reason in (
                    f"dispatcher error: {exc!r}; worktree kept at /tmp/wt-{n}",
                    f"shared requeue decision unavailable: {exc}; refusing to resume",
                ):
                    with self.subTest(reason=reason):
                        self.assertEqual(watch._dispatcher_cause({"reason": reason}),
                                         f"{name}:gh issue view")


class DispatcherCauseEdgeTest(DispatcherFingerprintTest):
    def cause(self, reason):
        return watch._dispatcher_cause({"reason": reason})

    def test_occupied_worktree_wordings_share_a_cause(self):
        for text in ("'/tmp/wt-7' already exists", "'agent/7' is already checked out at '/tmp/wt-7'",
                     "'agent/7' is already used by worktree at '/tmp/wt-7'"):
            exc = subprocess.CalledProcessError(
                128, ["git", "worktree", "add", "/tmp/wt-7", "agent/7"], "", f"fatal: {text}\n")
            with self.subTest(text=text):
                self.assertEqual(self.cause(f"dispatcher error: {exc!r}; worktree kept at /tmp/wt-7"),
                                 "CalledProcessError:git worktree add:occupied-worktree")

    def test_path_arguments_do_not_shift_the_verb(self):
        exc = subprocess.CalledProcessError(1, ["git", "-C", Path("/tmp/wt-7"), "worktree", "add", "/x"], "", "no")
        self.assertEqual(self.cause(f"dispatcher error: {exc!r}"), "CalledProcessError:git worktree add")

    def test_backticked_commands_keep_verb_and_family(self):
        for error, expected in (
            ("`gh api graphql -f query=issue7` failed: API rate limit exceeded",
             "ConfigError:gh api graphql:rate-limit"),
            ("`gh issue comment 7 --body don't` failed: no", "ConfigError:gh issue comment"),
            ("`git -C /tmp/wt-7 rev-parse HEAD` failed: no", "ConfigError:git rev-parse"),
            ("`/usr/bin/uv run 7` failed: secondary rate-limit", "ConfigError:uv:rate-limit"),
        ):
            with self.subTest(error=error):
                self.assertEqual(
                    self.cause(f"dispatcher error: {config.ConfigError(error)!r}; worktree kept at /tmp/wt-7"),
                    expected)

    def test_argv_wins_over_backticks_in_command_output(self):
        exc = subprocess.CalledProcessError(1, ["git", "merge", "abc"], "", "hint: run `git add 7`")
        self.assertEqual(self.cause(f"dispatcher error: {exc!r}"), "CalledProcessError:git merge")

    def test_unstructured_reasons_never_raise(self):
        for reason, expected in (
            (None, "unknown"),
            ("shared requeue decision unavailable: bad row 7; refusing to resume", "unknown"),
            ("shared requeue decision unavailable: \ud800", "unknown"),
            ("dispatcher error: ValueError('issue 7')", "ValueError"),
            ("host ultron; claim expired during attempt; worktree kept at /tmp/wt-7",
             "claim-expired:during attempt"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.cause(reason), expected)

    def test_command_text_is_parsed_with_and_without_quotes_around_argv(self):
        # str() of a subprocess error quotes the argv list on some Python builds, not on others.
        for outcome, name in (("returned non-zero exit status 1.", "CalledProcessError"),
                              ("died with <Signals.SIGKILL: 9>.", "CalledProcessError"),
                              ("timed out after 7 seconds", "TimeoutExpired")):
            for argv in ("'['gh', 'issue', 'view', '7']'", "['gh', 'issue', 'view', '7']"):
                reason = f"shared requeue decision unavailable: Command {argv} {outcome}; refusing to resume"
                with self.subTest(reason=reason):
                    self.assertEqual(self.cause(reason), f"{name}:gh issue view")

    def test_split_signals_keep_code_wide_command_and_newest_row(self):
        now = datetime.now(UTC)
        stamps = [(now - timedelta(hours=h)).isoformat().replace("+00:00", "Z") for h in (3, 1, 2)]
        # A journal round trip, as in production: codes are not interned literals.
        rows = json.loads(json.dumps([
            escalate_row(n, "dispatcher_error", "dispatcher error: ValueError('x')", at)
            for n, at in enumerate(stamps, 1)]))
        [signal] = self.signals(rows)
        self.assertTrue(signal["fingerprint"].startswith("escalation:dispatcher_error:"))
        self.assertEqual(signal["latest"], stamps[1])
        self.assertEqual(signal["command"],
                         "zcat -f .factory/events.jsonl* | grep -F '\"code\":\"dispatcher_error\"'")
