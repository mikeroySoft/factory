"""Behavioral witnesses for GitHub-read callers outside dispatch and manage."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, gh_reads, learn, lifecycle, stats, triage, watch


class LearnCallerWitnessTest(unittest.TestCase):
    def test_default_learn_window_reports_only_the_ten_newest_finished_tickets(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            for ticket in range(1, 12):
                lifecycle.append(dispatch.EVENTS, {
                    "event": "merged",
                    "ticket": ticket,
                    "at": f"2026-11-{ticket:02d}T00:00:00+00:00",
                })
            output = io.StringIO()
            with mock.patch.object(learn.triage, "configure"), \
                    mock.patch.object(learn.stats, "configure"), \
                    mock.patch.object(learn.stats, "escapes", return_value=[]), \
                    mock.patch.object(learn, "propose", return_value=([], None)), \
                    contextlib.redirect_stdout(output):
                learn.run(cfg, dry_run=True)

        self.assertIn(
            "learned from tickets " + ", ".join(f"#{ticket}" for ticket in range(2, 12)),
            output.getvalue(),
        )
        self.assertNotIn("tickets #1,", output.getvalue())

    def test_promotion_pass_classifies_a_failed_reconciliation_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            lifecycle.append(dispatch.EVENTS, {
                "event": "review-result",
                "at": "2026-11-28T00:00:00+00:00",
                "pr": 42,
                "head": "a" * 40,
                "branch": "agent/lessons-2026-11-28-t42",
            })
            failure = subprocess.CalledProcessError(
                1, ["gh", "pr", "view", "42"], stderr="network unavailable",
            )
            probe = subprocess.CompletedProcess(
                [], 0, json.dumps({"resources": {
                    resource: {"remaining": 5000, "reset": 4102444800}
                    for resource in ("core", "graphql")
                }}), "",
            )
            with mock.patch.object(dispatch, "_run", side_effect=failure), \
                    mock.patch.object(gh_reads.subprocess, "run", return_value=probe), \
                    contextlib.redirect_stdout(io.StringIO()):
                learn.promote_pass([])

            skipped = [row for row in lifecycle.read_events(dispatch.EVENTS)
                       if row.get("event") == "gh-read-skipped"]

        self.assertEqual(
            [(row["pr"], row["ticket"], row["code"]) for row in skipped],
            [(42, 42, "gh_read_failed")],
        )


class StatsCallerWitnessTest(unittest.TestCase):
    def test_api_transport_does_not_append_the_repository_option(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(stats.__dict__):
            stats.configure(config.Config(root=Path(directory), repo="acme/widgets"))
            calls = []

            def completed(command, **kwargs):
                calls.append((command, kwargs))
                return subprocess.CompletedProcess(command, 0, '{"remaining":5000}', "")

            api = bytearray(b"api").decode()
            with mock.patch.object(stats.subprocess, "run", side_effect=completed):
                result = stats.gh(api, "rate_limit")

        self.assertEqual(result, {"remaining": 5000})
        self.assertEqual(calls[0][0], ["gh", "api", "rate_limit"])

    def test_timeline_reads_paginated_label_history_through_the_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(stats.__dict__):
            root = Path(directory)
            stats.configure(config.Config(root=root, repo="acme/widgets"))
            payload = [[{
                "event": "labeled",
                "created_at": "2026-11-28T00:00:00Z",
                "label": {"name": config.LABEL_HUMAN},
                "actor": {"login": "operator", "type": "User"},
            }]]
            command = root / "gh"
            command.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "if '--repo' in sys.argv:\n"
                "    sys.exit('unknown flag: --repo')\n"
                f"print({json.dumps(payload)!r})\n"
            )
            command.chmod(0o755)
            with mock.patch.dict(os.environ, {
                "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
            }):
                history = stats.timeline(7)

        self.assertEqual(history, [{
            "__typename": "LabeledEvent",
            "createdAt": "2026-11-28T00:00:00Z",
            "label": {"name": config.LABEL_HUMAN},
            "actor": {"login": "operator", "__typename": "User"},
        }])

    def test_stale_issue_query_returns_items_from_captured_output(self) -> None:
        now = datetime(2026, 11, 28, tzinfo=UTC)
        payload = json.dumps([{
            "number": 7,
            "title": "waiting",
            "url": "https://example.invalid/7",
            "updatedAt": (now - timedelta(days=8)).isoformat(),
        }])

        def completed(command, **kwargs):
            stdout = payload if kwargs.get("capture_output") else None
            if stdout is not None and not kwargs.get("text"):
                stdout = stdout.encode()
            return subprocess.CompletedProcess(command, 0, stdout, "")

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(stats.__dict__):
            stats.configure(config.Config(root=Path(directory), repo="acme/widgets"))
            with mock.patch.object(stats.subprocess, "run", side_effect=completed):
                stale = stats.stuck_over_days(now)

        self.assertEqual([issue["number"] for issue in stale], [7])

    def test_failed_stale_issue_read_reports_unavailable_outside_a_pass(self) -> None:
        def completed(command, **kwargs):
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, command, stderr="connection refused")
            return subprocess.CompletedProcess(command, 1, "", "connection refused")

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(stats.__dict__):
            stats.configure(config.Config(root=Path(directory), repo="acme/widgets"))
            with mock.patch.object(stats.subprocess, "run", side_effect=completed):
                self.assertEqual(stats.stuck_over_days(datetime.now(UTC)), "unavailable")


class TriageCallerWitnessTest(unittest.TestCase):
    def test_gh_returns_decoded_text(self) -> None:
        def completed(command, **kwargs):
            output = '{"number":7}\n'
            stdout = output if kwargs.get("text") else output.encode()
            return subprocess.CompletedProcess(command, 0, stdout, "")

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(triage.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            triage.configure(cfg)
            with mock.patch.object(triage.subprocess, "run", side_effect=completed):
                output = triage.gh("issue", "view", "7")

        self.assertEqual(output, '{"number":7}\n')
        self.assertIsInstance(output, str)

    def test_active_backoff_is_a_clean_noop(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(triage.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            lifecycle.append(cfg.factory / "events.jsonl", {
                "event": "gh-read-backoff",
                "at": "2026-11-28T00:00:00+00:00",
                "stage": "triage",
                "code": "rate_limited",
                "reset": 4102444800,
            })
            with mock.patch.object(triage.config, "load", return_value=cfg), \
                    mock.patch.object(triage, "execute") as execute, \
                    contextlib.redirect_stdout(io.StringIO()):
                result = triage.main([])

        self.assertEqual(result, 0)
        execute.assert_not_called()

    def test_ineligible_tickets_do_not_stop_later_triage(self) -> None:
        import argparse

        for skip in ("initiative", "unchanged"):
            with self.subTest(skip=skip), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.dict(triage.__dict__):
                cfg = config.Config(root=Path(directory), repo="acme/widgets")
                cfg.factory.mkdir()
                triage.configure(cfg)
                issues = {
                    number: {"number": number, "labels": [{"name": config.LABEL_INITIATIVE}]
                             if number == 1 and skip == "initiative" else []}
                    for number in (1, 2)
                }
                decision = {"decision": config.LABEL_INFO}
                with mock.patch.object(triage, "identity_mismatch", return_value=None), \
                        mock.patch.object(triage, "list_needs_triage", return_value=[1, 2]), \
                        mock.patch.object(triage, "fetch_issue",
                                          side_effect=lambda n, issues=issues, **kw: issues[n]), \
                        mock.patch.object(triage, "unchanged_since_triage",
                                          side_effect=lambda issue: issue["number"] == 1), \
                        mock.patch.object(triage, "triage_issue", return_value=decision) as model, \
                        mock.patch.object(triage, "apply_decision") as apply:
                    result = triage.execute(
                        argparse.Namespace(issue=None, replay=None, dry_run=False), None,
                    )
                self.assertEqual(result, 0)
                model.assert_called_once_with(issues[2], execution=None)
                apply.assert_called_once_with(2, decision, False, execution=None, issue=issues[2])


class WatchCallerWitnessTest(unittest.TestCase):
    @staticmethod
    def signal(*, latest=None) -> dict:
        return {
            "fingerprint": "lifecycle:caller-witness",
            "kind": "lifecycle",
            "stage": "watch",
            "key": "caller_witness",
            "rows": [],
            "excerpt": None,
            "log": None,
            "latest": latest,
            "command": "factory watch --dry-run",
        }

    def test_issue_number_comes_from_the_last_create_output_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            signal = self.signal(latest="2026-11-28T00:00:00+00:00")
            created = subprocess.CompletedProcess(
                [], 0, "warning: using default template\nhttps://github.com/acme/widgets/issues/314\n", "",
            )
            with mock.patch.object(watch, "signals", return_value=[signal]), \
                    mock.patch.object(watch, "open_filings", return_value={}), \
                    mock.patch.object(dispatch, "run", return_value=created):
                watch.run_pass(cfg)

            rows = [row for row in lifecycle.read_events(dispatch.EVENTS)
                    if row.get("event") == "watch"]

        self.assertEqual([row["issue"] for row in rows], [314])

    def test_exact_quiet_period_boundary_allows_a_new_comment(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            signal = self.signal()
            lifecycle.append(dispatch.EVENTS, {
                "event": "watch",
                "at": "2026-11-27T00:00:00+00:00",
                "fingerprint": signal["fingerprint"],
                "issue": 7,
                "repo": cfg.watch_engine_repo,
                "latest": "2026-11-27T00:00:00+00:00",
            })
            commands = []

            def completed(command, **kwargs):
                commands.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")

            with mock.patch.object(watch, "signals", return_value=[signal]), \
                    mock.patch.object(watch, "_age", return_value=watch.QUIET_PERIOD), \
                    mock.patch.object(watch.config, "engine_commit", return_value="a" * 40), \
                    mock.patch.object(dispatch, "gh_json", return_value={
                        "state": "OPEN",
                        "body": f"Observed by\n- `{cfg.repo}`\n",
                    }), \
                    mock.patch.object(dispatch, "run", side_effect=completed):
                watch.run_pass(cfg)

        self.assertTrue(any(command[:3] == ["gh", "issue", "comment"] for command in commands))

    def test_dry_run_closure_preview_obeys_the_cap_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            for number in range(1, watch.MAX_ISSUES + 3):
                lifecycle.append(dispatch.EVENTS, {
                    "event": "watch", "at": "2026-11-01T00:00:00+00:00",
                    "fingerprint": f"lifecycle:quiet-{number}", "issue": number,
                    "repo": cfg.watch_engine_repo,
                })
            before = dispatch.EVENTS.read_bytes()
            output = io.StringIO()
            with (
                mock.patch.object(watch, "signals", return_value=[]),
                mock.patch.object(watch, "_age", return_value=watch.QUIET_PERIOD),
                mock.patch.object(dispatch, "run", side_effect=AssertionError("dry run wrote")),
                mock.patch.object(dispatch, "gh_json", side_effect=AssertionError("dry run read")),
                contextlib.redirect_stdout(output),
            ):
                watch.run_pass(cfg, dry_run=True)
            previews = [line for line in output.getvalue().splitlines() if "would close #" in line]
            self.assertEqual(len(previews), watch.MAX_ISSUES)
            for number, line in enumerate(previews, 1):
                self.assertIn(f"would close #{number} ", line)
            self.assertEqual(dispatch.EVENTS.read_bytes(), before)

    def test_failed_escape_attribution_preserves_independent_signal_filing(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.watch_bands = [mock.Mock(metric="revert_rate_by_tier")]
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            signal = self.signal()
            command = ["gh", "pr", "list", "--state", "merged"]
            probe = subprocess.CompletedProcess([], 0, json.dumps({"resources": {
                name: {"remaining": 5000, "reset": 4102444800}
                for name in ("core", "graphql")
            }}), "")
            with mock.patch.object(watch.stats, "escapes", side_effect=lambda: gh_reads.run(
                    command, mock.Mock(side_effect=OSError("connection refused")))), \
                    mock.patch("factory.gh_reads.subprocess.run", return_value=probe), \
                    mock.patch.object(watch, "signals", return_value=[signal]), \
                    mock.patch.object(watch, "open_filings", return_value={}), \
                    mock.patch.object(dispatch, "run", return_value=subprocess.CompletedProcess(
                        [], 0, "https://github.com/acme/widgets/issues/8\n", "",
                    )):
                filed = watch.run_pass(cfg)
            self.assertEqual([row["fingerprint"] for row in filed], [signal["fingerprint"]])
            rows = lifecycle.read_events(dispatch.EVENTS)
            self.assertEqual([row["code"] for row in rows if row["event"] == "gh-read-skipped"],
                             ["gh_read_failed"])
            self.assertEqual([row["issue"] for row in rows if row["event"] == "watch"], [8])

    def test_rate_limited_attribution_does_not_advance_band_observations(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.watch_bands = [mock.Mock(metric="revert_rate_by_tier")]
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            signal = {**self.signal(), "tier": "log"}
            command = ["gh", "pr", "list", "--state", "merged"]
            probe = subprocess.CompletedProcess([], 0, json.dumps({"resources": {
                name: {"remaining": 0, "reset": 4102444800}
                for name in ("core", "graphql")
            }}), "")
            with mock.patch.object(watch.stats, "escapes", side_effect=lambda: gh_reads.run(
                    command, lambda: subprocess.CompletedProcess(
                        command, 1, "", "API rate limit exceeded",
                    ))), \
                    mock.patch("factory.gh_reads.subprocess.run", return_value=probe), \
                    mock.patch.object(watch, "signals", return_value=[signal]):
                filed = watch.run_pass(cfg)
            self.assertEqual(filed, [])
            rows = lifecycle.read_events(dispatch.EVENTS)
            self.assertEqual([row for row in rows if row["event"] == "watch-band"], [])
            self.assertEqual([row["code"] for row in rows if row["event"] == "gh-read-skipped"],
                             ["rate_limited"])

    def test_old_repository_filing_does_not_block_later_signals(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            old, new = self.signal(), {**self.signal(), "fingerprint": "lifecycle:new"}
            lifecycle.append(dispatch.EVENTS, {
                "event": "watch", "at": "2026-11-01T00:00:00+00:00",
                "fingerprint": old["fingerprint"], "issue": 7, "repo": "old/engine",
            })
            with mock.patch.object(watch, "signals", return_value=[old, new]), \
                    mock.patch.object(watch, "open_filings", return_value={}), \
                    mock.patch.object(dispatch, "gh_json", return_value={"state": "OPEN", "body": ""}), \
                    mock.patch.object(dispatch, "run", return_value=subprocess.CompletedProcess(
                        [], 0, "https://github.com/acme/widgets/issues/8\n", "",
                    )):
                filed = watch.run_pass(cfg)
            self.assertEqual([row["fingerprint"] for row in filed], [new["fingerprint"]])
            self.assertEqual([row["issue"] for row in lifecycle.read_events(dispatch.EVENTS)
                              if row["event"] == "watch"], [7, 8])

    def test_newer_issue_is_not_suppressed_by_old_issue_quiet_period(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(dispatch.__dict__):
            cfg = config.Config(root=Path(directory), repo="acme/widgets")
            cfg.factory.mkdir()
            dispatch.configure(cfg)
            signal = self.signal(latest="2026-11-29T00:00:00+00:00")
            lifecycle.append(dispatch.EVENTS, {
                "event": "watch", "at": "2026-11-28T00:00:00+00:00",
                "fingerprint": signal["fingerprint"], "issue": 7, "repo": cfg.watch_engine_repo,
            })
            with mock.patch.object(watch, "signals", return_value=[signal]), \
                    mock.patch.object(watch, "_age", return_value=timedelta(0)), \
                    mock.patch.object(watch, "open_filings", return_value={
                        signal["fingerprint"]: {"number": 8, "body": ""},
                    }), \
                    mock.patch.object(dispatch, "gh_json", return_value={
                        "state": "CLOSED", "closedAt": "2026-11-28T00:00:00+00:00",
                    }), \
                    mock.patch.object(dispatch, "run", return_value=subprocess.CompletedProcess(
                        [], 0, "", "",
                    )) as run:
                watch.run_pass(cfg)
            self.assertTrue(any(call.args[0][:4] == ["gh", "issue", "comment", "8"]
                                for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
