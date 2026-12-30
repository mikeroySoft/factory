"""#1048: quiet fingerprints cannot close active or recently resumed work."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle, watch

NOW = datetime(2026, 12, 1, 17, 52, tzinfo=UTC)  # 9:52 AM PT, close comment 7319993042
RESUMED = "2026-12-01T17:48:00Z"  # r4-0942, comment 7319881790, 9:48 AM PT
LAST_SEEN = "2026-11-30T13:02:11.376808Z"
FINGERPRINT = "4a5c7a39211d"
ENGINE = "f0e6e9c07afb"


class WatchResumeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cfg = config.Config(Path(temporary.name), "acme/product")
        self.cfg.factory.mkdir()
        dispatch.configure(self.cfg)
        self.repo = self.cfg.watch_engine_repo
        self.issue = {
            "state": "OPEN", "assignees": [],
            "labels": [{"name": config.LABEL_AGENT}], "comments": [],
        }
        self.prs = []
        self.history = [[]]
        self.unavailable = None
        self.calls = []
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": FINGERPRINT, "issue": 999,
            "repo": self.repo, "latest": LAST_SEEN, "at": LAST_SEEN,
        })

    def decision(self, at=RESUMED, **overrides):
        row = {
            "event": "human-decision", "ticket": 999, "repository": self.repo,
            "actor": "factory-pm", "action": {"name": "requeue_agent", "args": {"number": 999}},
            "status": "success", "at": at,
        }
        lifecycle.append(dispatch.EVENTS, {**row, **overrides})

    def github(self, command, **kwargs):
        self.calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            self.assertEqual(command[3], "999")
            self.assertEqual(command[command.index("--repo") + 1], self.repo)
            return subprocess.CompletedProcess(command, 0, json.dumps(self.issue), "")
        if command[:3] == ["gh", "pr", "list"]:
            self.assertEqual(command[command.index("--repo") + 1], self.repo)
            self.assertEqual(command[command.index("--head") + 1], "agent/999")
            self.assertEqual(command[command.index("--state") + 1], "open")
            if self.unavailable == "prs":
                raise subprocess.CalledProcessError(1, command, stderr="unavailable")
            value = self.prs
        elif command[:2] == ["gh", "api"]:
            self.assertIn(f"repos/{self.repo}/issues/999/events?per_page=100", command)
            self.assertIn("--paginate", command)
            if self.unavailable == "history":
                raise subprocess.CalledProcessError(1, command, stderr="unavailable")
            value = self.history
        elif command[:3] == ["gh", "issue", "close"]:
            self.issue["state"] = "CLOSED"
            self.issue["comments"].append({
                "id": 7319993042, "createdAt": NOW.isoformat(),
                "body": command[command.index("--comment") + 1],
            })
            return subprocess.CompletedProcess(command, 0, "", "")
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(value), "")

    def run_watch(self):
        with mock.patch.object(dispatch, "run", side_effect=self.github), \
             mock.patch.object(watch, "signals", return_value=[]), \
             mock.patch.object(watch, "datetime", wraps=datetime) as clock, \
             mock.patch.object(config, "engine_commit", return_value=ENGINE):
            clock.now.return_value = NOW
            watch.run_pass(self.cfg, now=NOW)

    def assert_stays_open(self):
        self.run_watch()
        self.assertEqual(self.issue["state"], "OPEN")
        self.assertFalse(any(row.get("closed") for row in lifecycle.read_events(dispatch.EVENTS)))

    def test_999_resume_0948_prevents_watch_close_0952_comment_7319993042(self):
        self.prs = [{"number": 1024}]
        self.decision()
        self.issue["comments"] = [{
            "id": 7319881790, "createdAt": RESUMED,
            "body": "Factory PM ruling r4-0942: resume #999.",
        }]
        self.assert_stays_open()

    def test_open_agent_pr_alone_prevents_close(self):
        self.prs = [{"number": 1024}]
        self.assert_stays_open()

    def test_applied_requeue_alone_prevents_close(self):
        self.decision()
        self.assert_stays_open()

    def test_partial_requeue_prevents_close(self):
        self.decision(status="partial")
        self.assert_stays_open()

    def test_uncertain_requeue_prevents_close(self):
        self.decision(status="uncertain")
        self.assert_stays_open()

    def test_owner_generation_resume_prevents_close(self):
        lifecycle.append(dispatch.EVENTS, {
            "event": "generation", "ticket": 999, "cause": "owner_requeue",
            "intent": "resume", "source": "label", "at": RESUMED,
        })
        # A generation is local to the watched repository.
        self.repo = self.cfg.repo
        lifecycle.append(dispatch.EVENTS, {
            "event": "watch", "fingerprint": FINGERPRINT, "issue": 999,
            "repo": self.repo, "at": LAST_SEEN,
        })
        self.assert_stays_open()

    def test_cross_host_resume_on_later_history_page_prevents_close(self):
        for event in ({"event": "labeled", "label": {"name": config.LABEL_AGENT}},
                      {"event": "reopened"}):
            with self.subTest(event=event):
                self.history = [[{"event": "labeled", "label": {"name": "bug"},
                                  "created_at": LAST_SEEN}], [{**event, "created_at": RESUMED}]]
                self.assert_stays_open()

    def test_resume_window(self):
        for age, expected in ((timedelta(hours=24) - timedelta(seconds=1), "OPEN"),
                              (timedelta(hours=24), "CLOSED"),
                              (timedelta(hours=24, seconds=1), "CLOSED")):
            with self.subTest(age=age):
                self.issue["state"] = "OPEN"
                self.decision(at=(NOW - age).isoformat())
                # Run against only this case's resume, not an earlier subtest's recent one.
                with mock.patch.object(lifecycle, "read_events", return_value=[
                    {"event": "watch", "fingerprint": FINGERPRINT, "issue": 999,
                     "repo": self.repo, "at": LAST_SEEN},
                    {"event": "human-decision", "ticket": 999, "repository": self.repo,
                     "action": {"name": "requeue_agent"}, "status": "success",
                     "at": (NOW - age).isoformat()},
                ]):
                    self.run_watch()
                self.assertEqual(self.issue["state"], expected)

    def test_unrelated_or_unapplied_decisions_do_not_block_normal_close(self):
        self.decision(ticket=998)
        self.decision(repository="other/repo")
        self.decision(action={"name": "approve_pr"})
        for status in ("prepared", "failed", "expired"):
            self.decision(status=status)
        self.history = [[{"event": "labeled", "label": {"name": "bug"}, "created_at": RESUMED},
                         {"event": "labeled", "label": {"name": config.LABEL_AGENT},
                          "created_at": LAST_SEEN}]]
        self.run_watch()
        self.assertEqual(self.issue["state"], "CLOSED")
        note = self.issue["comments"][-1]["body"]
        self.assertIn(f"fingerprint {FINGERPRINT} has not recurred since {LAST_SEEN}", note)
        self.assertIn(f"on engine {ENGINE}; closing", note)
        self.assertTrue(lifecycle.read_events(dispatch.EVENTS)[-1]["closed"])

    def test_no_pr_or_resume_still_closes(self):
        self.run_watch()
        self.assertEqual(self.issue["state"], "CLOSED")

    def test_provider_failure_leaves_issue_open(self):
        for source in ("prs", "history"):
            with self.subTest(source=source):
                self.unavailable = source
                self.assert_stays_open()


class RecentResumeTest(unittest.TestCase):
    def resumed(self, *rows, history=()):
        base = {"ticket": 104800, "repository": "acme/product", "at": RESUMED}
        # Journal rows are parsed JSON, so compare by value with an equally fresh ticket number.
        events = json.loads(json.dumps([{**base, **row} for row in rows]))
        with mock.patch.object(dispatch, "REPO", "acme/product", create=True), \
             mock.patch.object(dispatch, "gh_json", return_value=[list(history)]), \
             mock.patch.object(watch, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            return watch._recent_resume("acme/product", int("104800"), events)

    def test_only_applied_requeues_and_owner_generations_count(self):
        decision = {"event": "human-decision", "action": {"name": "requeue_agent"}, "status": "success"}
        generation = {"event": "generation", "cause": "owner_requeue"}
        self.assertTrue(self.resumed(decision))
        self.assertTrue(self.resumed(generation))
        for row in (
            {**decision, "event": "audit"},
            {**decision, "event": "notification"},
            {**decision, "action": {"name": "route_ticket"}},
            {**decision, "repository": "acme/another"},
            {**generation, "event": "claimed"},
            {**generation, "event": "release"},
            {**generation, "cause": "manager_retry"},
            {**generation, "cause": "scope_change"},
        ):
            with self.subTest(row=row):
                self.assertFalse(self.resumed(row))

    def test_only_recent_reopen_or_agent_label_history_counts(self):
        agent = {"name": config.LABEL_AGENT}
        self.assertTrue(self.resumed(history=[{"event": "labeled", "label": agent, "created_at": RESUMED}]))
        for row in (
            {"event": "unlabeled", "label": agent, "created_at": RESUMED},
            {"event": "assigned", "created_at": RESUMED},
            {"event": "labeled", "label": {"name": "wontfix"}, "created_at": RESUMED},
            {"event": "labeled", "label": agent, "created_at": (NOW - timedelta(hours=24)).isoformat()},
        ):
            with self.subTest(row=row):
                self.assertFalse(self.resumed(history=json.loads(json.dumps([row]))))
