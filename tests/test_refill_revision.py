"""#1160 review regressions: useful slow refreshes and pending experiments."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory import dispatch, lifecycle
from tests import test_refill_failures as fixtures


class RefillRevisionTest(unittest.TestCase):
    setUp = fixtures.RefillFailureTest.setUp
    rows = fixtures.RefillFailureTest.rows
    work = fixtures.RefillFailureTest.work

    def complete(self, pending, *numbers):
        for n in numbers:
            self.release[n].set()
        completed = set()
        while len(completed) < len(numbers):
            done, _ = self.real_wait(pending - completed, timeout=1,
                                     return_when=dispatch.FIRST_COMPLETED)
            self.assertTrue(done, "released worker did not complete")
            completed.update(done)
        return completed, pending - completed

    def test_slow_successful_github_refresh_admits_without_restarting(self):
        self.real_wait = dispatch.wait
        reads, timeouts = [], []
        polls = 0

        def command(cmd, *_args):
            timeout = _args[-1]
            timeouts.append(timeout)
            if cmd[:3] == ["gh", "issue", "list"]:
                reads.append(self.clock)
                rows = self.rows(1, 2, 3, 4) if len(reads) == 1 else self.rows(5, 6)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows))
            self.assertEqual(cmd[:2], ["gh", "api"])
            # Three bounded successful reads per candidate take >60s in aggregate.
            if len(reads) > 1:
                self.clock += 21
            return subprocess.CompletedProcess(cmd, 0, stdout="[]")

        def claims(n):
            dispatch.gh_json(["api", f"claims/{n}"])
            dispatch.gh_json(["api", f"claims/{n}/extra"])
            return []

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                for n in (1, 2, 3, 4):
                    self.assertTrue(self.started[n].wait(1))
                return self.complete(pending, 1, 2)
            self.assertEqual(len(reads), 2, "slow refresh was restarted")
            for n in (5, 6):
                self.assertTrue(self.started[n].wait(0.2), "successful slow refresh lost its picks")
            receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                        if r.get("event") == "scheduling" and r.get("capacity") == 2]
            self.assertEqual(receipts[-1]["explained"][0]["ticket"], 5)
            self.assertFalse(self.release[3].is_set())
            self.assertFalse(self.release[4].is_set())
            return self.complete(pending, 3, 4, 5, 6)

        with patch.object(dispatch, "_run", side_effect=command), \
                patch.object(dispatch, "host_claims", side_effect=claims), \
                patch.object(dispatch, "open_blockers", side_effect=lambda n, _body: dispatch.gh_json(["api", f"blocks/{n}"])), \
                patch.object(dispatch, "process_ticket", side_effect=self.work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()
        self.assertGreater(self.clock - reads[1], dispatch.REFILL_TIMEOUT)
        self.assertTrue(all(0 < value <= dispatch.REFILL_TIMEOUT for value in timeouts[13:]))
        self.assertFalse(any(r.get("reason") == "refill_failed"
                             for r in lifecycle.read_events(dispatch.EVENTS)))

    def test_pending_experiment_reserves_slot_across_sibling_completion(self):
        self.real_wait = dispatch.wait
        self.enterContext(patch.object(dispatch, "REFILL_TIMEOUT", 0.01))
        polls = 0
        reads = 0

        def frontier():
            nonlocal reads
            reads += 1
            rows = self.rows(1, 2, 3, 4) if reads == 1 else self.rows(5, 6)
            if reads > 1:
                for issue in rows:
                    issue["labels"].append({"name": "experiment"})
            return rows

        def work(issue, *args):
            n = issue["number"]
            if n != 5:
                return self.work(issue, *args)
            # No lock or claimed row yet: the submitted future owns the reservation.
            self.started[n].set()
            if not self.release[n].wait(2):
                raise AssertionError("pending experiment never released")

        def poll(pending, **_kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return self.complete(pending, 1)
            if polls == 2:
                self.assertTrue(self.started[5].wait(1))
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "claim_pending"]
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]["remaining"], 0)
                return self.complete(pending, 2)
            if polls == 3:
                self.assertFalse(self.started[6].is_set(), "pending experiment lost its reservation")
                receipts = [r for r in lifecycle.read_events(dispatch.EVENTS)
                            if r.get("reason") == "no_selection"]
                self.assertEqual(receipts[-1]["remaining"], 1)
                return self.complete(pending, 5)
            self.assertTrue(self.started[6].wait(1), "finished pending experiment kept its slot")
            return self.complete(pending, 3, 4, 6)

        with patch.object(dispatch, "frontier", side_effect=frontier), \
                patch.object(dispatch, "process_ticket", side_effect=work), \
                patch.object(dispatch, "wait", side_effect=poll):
            try:
                dispatch.ticket_pass(1, False)
            finally:
                for release in self.release.values():
                    release.set()


if __name__ == "__main__":
    unittest.main()
