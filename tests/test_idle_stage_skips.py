"""Idle sub-stages skip only after a fresh authoritative no-work observation."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle, triage


class IdleStageSkips(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = config.Config(root=Path(temp.name), repo="local/idle", max_active=1)
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=self.cfg.root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, EVENTS=self.cfg.factory / "events.jsonl", MAX_ACTIVE=1,
        ))
        self.enterContext(patch.object(triage, "cfg", self.cfg, create=True))

    def test_timeout_ordering_skips_empty_input_but_reads_changed_input(self):
        with patch.object(lifecycle, "read_events", return_value=[
            {"stage": "triage-ticket", "kind": "exit", "ticket": 2,
             "reason": "triage_endpoint_timeout"},
        ]) as read, patch("builtins.print") as output:
            self.assertEqual(triage.timeouts_last([]), [])
            self.assertEqual(triage.timeouts_last([]), [])
            read.assert_not_called()
            output.assert_any_call("triage timeout ordering: skipped (no needs-triage issues)")
            self.assertEqual(triage.timeouts_last([2, 1]), [1, 2])
            read.assert_called_once()

    def test_scheduling_skips_unchanged_empty_input_then_admits_changed_input(self):
        rows = [{"number": 1, "title": "parked", "held": "assigned"}]
        with patch.object(dispatch, "frontier", side_effect=[rows, rows, [
            {"number": 2, "title": "ready", "body": "", "labels": [],
             "assignees": [], "createdAt": "2026-01-01T00:00:00Z"},
        ]]) as frontier, patch.object(dispatch, "active_tickets", return_value=[]), \
                patch.object(lifecycle, "read_events", return_value=[]) as read, \
                patch.object(dispatch, "fairness_session", return_value={}) as fairness, \
                patch.object(dispatch, "process_ticket") as process, \
                patch.object(dispatch, "log") as log:
            dispatch.ticket_pass(1, True)
            dispatch.ticket_pass(1, True)
            read.assert_not_called()
            fairness.assert_not_called()
            process.assert_not_called()
            log.assert_any_call("scheduling: skipped (fresh frontier has no eligible tickets)")
            dispatch.ticket_pass(1, True)
            self.assertEqual(frontier.call_count, 3)
            read.assert_called_once()
            fairness.assert_called_once()
            self.assertEqual(process.call_args.args[0]["number"], 2)


if __name__ == "__main__":
    unittest.main()
