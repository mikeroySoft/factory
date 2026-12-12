"""Refusal evidence must remain ticket-scoped and must not invent remote provenance."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import dispatch


class ResumeProvenanceBoundariesTest(unittest.TestCase):
    ticket = 1231
    local = "4" * 40
    remote = "8" * 40
    selector = "refs/remotes/origin/agent/1231@{2026-12-11T03:30:53Z}"

    def refusal(self, *, events=(), previous=None, latest=None, reflog=None, reflog_code=0, ancestry=1):
        remote = "".join(["8"] * 40)
        latest = remote if latest is None else latest
        if reflog is None:
            reflog = f"{latest}\t{self.selector}\n{previous}\tolder observation\n" if previous else ""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            factory = root / ".factory"
            wt = factory / f"wt-{self.ticket}"
            wt.mkdir(parents=True)

            def run(argv, *, cwd, check=True):
                code, text = 0, ""
                match argv:
                    case ["git", "fetch", *_]:
                        pass
                    case ["git", "rev-parse", "HEAD"]:
                        text = self.local + "\n"
                    case ["git", "status", *_]:
                        pass
                    case ["git", "merge-base", "--is-ancestor", left, right]:
                        code = ancestry if left == previous and right == remote else 1
                    case ["git", "rev-list", "--left-right", "--count", _]:
                        text = "4\t12\n"
                    case ["git", "reflog", "show", *_]:
                        code, text = reflog_code, reflog
                    case _:
                        raise AssertionError(f"unexpected repository mutation or command: {argv}")
                if code and check:
                    raise subprocess.CalledProcessError(code, argv, text, "ref evidence unavailable")
                return subprocess.CompletedProcess(argv, code, text, "")

            with mock.patch.multiple(dispatch, create=True, ROOT=root, FACTORY=factory,
                                     EVENTS=factory / "events.jsonl"), \
                    mock.patch.object(dispatch, "run", side_effect=run), \
                    mock.patch.object(dispatch, "_remote_agent_head", return_value=remote), \
                    mock.patch.object(dispatch.lifecycle, "read_events", return_value=list(events)), \
                    self.assertRaises(dispatch.WorktreeRefused) as refused:
                dispatch.ensure_worktree(self.ticket)
            return str(refused.exception)

    def test_claim_provenance_is_latest_claim_for_equal_noninterned_ticket_id(self):
        rows = [
            {"ticket": int("1231"), "event": "generation", "generation": 2, "intent": "resume"},
            {"ticket": int("1231"), "event": "claimed", "host": "earlier-host"},
            {"ticket": int("1231"), "event": "claimed", "host": "ultron"},
            {"ticket": int("1231"), "event": "attempt", "host": "attempt-host"},
            {"ticket": int("1231"), "event": "z-unrelated", "host": "unrelated-host"},
            {"ticket": 7, "event": "claimed", "host": "other-ticket-host"},
            {"ticket": 2000, "event": "claimed", "host": "larger-ticket-host"},
        ]
        reason = self.refusal(events=json.loads(json.dumps(rows)))
        self.assertIn("generation 2 (resume)", reason)
        self.assertIn("prior claim host ultron", reason)
        for wrong in ("earlier-host", "attempt-host", "unrelated-host", "other-ticket-host", "larger-ticket-host"):
            self.assertNotIn(wrong, reason)

    def test_latest_claim_without_host_does_not_reuse_older_claim_host(self):
        rows = [
            {"ticket": int("1231"), "event": "claimed", "host": "old-host"},
            {"ticket": int("1231"), "event": "claimed"},
        ]
        reason = self.refusal(events=rows)
        self.assertIn("prior claim host unavailable", reason)
        self.assertNotIn("old-host", reason)
        self.assertNotIn("cross-host", reason)

    def test_ref_movement_reports_both_hash_orderings_and_exact_observation(self):
        for previous in ("1" * 40, "f" * 40):
            with self.subTest(previous=previous):
                reason = self.refusal(previous=previous)
                self.assertIn(f"origin/agent/1231 changed from {previous} to {self.remote}", reason)
                self.assertIn("non-fast-forward remote-tracking update", reason)
                self.assertIn(f"remote-tracking reflog {self.selector}", reason)
                self.assertIn(f"retained checked-out agent/1231 remains at {self.local}", reason)

    def test_linear_remote_ref_update_is_not_misdiagnosed_as_rewrite(self):
        reason = self.refusal(previous="1" * 40, ancestry=0)
        self.assertIn("fast-forward remote-tracking update", reason)
        self.assertNotIn("non-fast-forward", reason)
        self.assertIn(f"remote-tracking reflog {self.selector}", reason)

    def test_latest_reflog_ref_mismatch_does_not_attribute_unobserved_ref_movement(self):
        for latest in ("1" * 40, "f" * 40):
            with self.subTest(latest=latest):
                reason = self.refusal(previous="2" * 40, latest=latest)
                self.assertIn("previous remote-tracking head unavailable", reason)
                self.assertNotIn("changed from", reason)
                self.assertNotIn("remote-tracking reflog", reason)
                self.assertIn(f"origin/agent/1231 {self.remote}", reason)

    def test_absent_or_unreadable_reflog_still_returns_safe_refusal(self):
        for text, code in (("", 0), ("", 128), (f"{self.remote}\t{self.selector}\n", 0)):
            with self.subTest(text=text, code=code):
                reason = self.refusal(reflog=text, reflog_code=code)
                self.assertIn("previous remote-tracking head unavailable", reason)
                self.assertIn("resume never resets the kept worktree or overwrites the remote", reason)
                self.assertNotIn("changed from", reason)

    def test_unavailable_previous_commit_ancestry_does_not_assert_a_remote_rewrite(self):
        reason = self.refusal(previous="1" * 40, ancestry=128)
        self.assertIn("remote ancestry unavailable", reason)
        self.assertNotIn("non-fast-forward", reason)
        self.assertNotIn("fast-forward remote-tracking update", reason)
