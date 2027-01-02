"""#743: one frontier snapshot per pass, with fresh admission for each pick."""
from __future__ import annotations

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from tests.test_schedule import REPO, ticket


class FrontierSnapshotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.cfg = config.Config(root=Path(temp.name), repo=REPO, max_active=4)
        self.events = self.cfg.factory / "events.jsonl"
        self.enterContext(patch.multiple(
            dispatch, create=True, cfg=self.cfg, ROOT=self.cfg.root, REPO=REPO,
            FACTORY=self.cfg.factory, EVENTS=self.events, MAX_ACTIVE=4,
        ))
        self.enterContext(patch.object(dispatch, "fairness_session", return_value={}))
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))

    def test_four_slots_fetch_frontier_once(self):
        rows = [ticket(n, f"2026-01-{n:02d}", body="unbound") for n in range(1, 21)]
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                calls, picked = [], []

                def gh_json(args, calls=calls):
                    calls.append(args)
                    self.assertEqual(args[:2], ["issue", "list"])
                    return copy.deepcopy(rows)

                def work(issue, budget_min, dry_run, picked=picked):
                    picked.append(issue["number"])

                with patch.object(self.cfg, "host_name", "tank"), \
                        patch.object(dispatch, "gh_json", side_effect=gh_json), \
                        patch.object(dispatch, "host_claims", return_value=[]) as claims, \
                        patch.object(dispatch, "host_claim_hold", return_value=None), \
                        patch.object(dispatch, "open_blockers", return_value=[]) as blockers, \
                        patch.object(dispatch, "process_ticket", side_effect=work):
                    dispatch.ticket_pass(1, dry_run)
                self.assertEqual(picked, [1, 2, 3, 4])
                # Four slots used to list 4 times and read claims/blockers 80 times each.
                self.assertEqual(len(calls), 1)
                self.assertEqual(claims.call_count, 20)
                self.assertEqual(blockers.call_count, 20)

    def test_unpicked_change_keeps_snapshot_ranking_but_admission_reads_current_state(self):
        rows = [ticket(n, f"2026-01-{n:02d}") for n in (3, 2, 1)]
        remote = {row["number"]: {**copy.deepcopy(row), "state": "OPEN", "comments": []}
                  for row in rows}
        reads, logs = [], []

        def gh_json(args):
            self.assertEqual(args[:2], ["issue", "view"])
            n = int(args[2])
            reads.append(n)
            if n == 3:
                # During the first pick, an unpicked NEXT ticket loses its binding
                # and is closed. Snapshot ranking still puts it ahead of unknown #1.
                remote[2].update(body="unbound", state="CLOSED")
                remote[3]["state"] = "CLOSED"
            return copy.deepcopy(remote[n])

        with patch.object(dispatch, "frontier", return_value=copy.deepcopy(rows)) as frontier, \
                patch.object(dispatch, "gh_json", side_effect=gh_json), \
                patch.object(dispatch.runner, "preflight", return_value=None), \
                patch.object(dispatch, "log", side_effect=logs.append), \
                patch.object(dispatch, "MAX_ACTIVE", 2), \
                patch.object(dispatch, "run") as mutations:
            dispatch.ticket_pass(1, False)
        frontier.assert_called_once_with()
        self.assertEqual(reads, [3, 2])
        self.assertIn("#2: skipped (state changed since frontier query)", logs)
        mutations.assert_not_called()
        events = lifecycle.read_events(self.events)
        self.assertEqual([row["chosen"] for row in events
                          if row.get("event") == "decision" and row.get("stage") == "admission"],
                         ["ticket:3", "ticket:2"])
        self.assertFalse(any(row.get("event") == "claimed" for row in events))

    def test_empty_or_held_frontier_stays_idle(self):
        for rows in ([], [ticket(1, "2026-01-01", held="assigned")]):
            for dry_run in (False, True):
                with self.subTest(rows=rows, dry_run=dry_run):
                    with patch.object(dispatch, "frontier", return_value=rows) as frontier, \
                            patch.object(dispatch, "process_ticket") as process, \
                            patch.object(dispatch, "log") as log:
                        dispatch.ticket_pass(1, dry_run)
                    frontier.assert_called_once_with()
                    process.assert_not_called()
                    log.assert_any_call("frontier empty, nothing to do")
        self.assertFalse(self.events.exists())

    def test_full_capacity_does_not_fetch_frontier(self):
        with patch.object(dispatch, "active_tickets", return_value=[1, 2, 3, 4]), \
                patch.object(dispatch, "frontier") as frontier, \
                patch.object(dispatch, "process_ticket") as process:
            dispatch.ticket_pass(1, False)
        frontier.assert_not_called()
        process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
