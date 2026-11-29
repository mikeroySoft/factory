"""#926: landing does not wait for the ticket pool or its gates."""
from __future__ import annotations

import fcntl
import threading
import unittest
from unittest import mock

from factory import config, lifecycle
from tests import test_land_host as fixtures


class LandTimerTest(unittest.TestCase):
    setUp = fixtures.LandHostTest.setUp
    dispatcher = fixtures.LandHostTest.dispatcher
    claim = fixtures.LandHostTest.claim
    approve = fixtures.LandHostTest.approve

    def test_land_only_merges_while_ticket_pool_waits_for_gate(self):
        module = self.dispatcher("tank")
        self.claim("tank")
        head = self.approve(module)
        entered, release = threading.Event(), threading.Event()
        errors = []
        issue = {"number": 10, "title": "long gate", "body": "unbound",
                 "labels": [], "assignees": []}

        def gate(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the ticket gate")
            return True, "gate passed"

        def work(issue, budget_min, dry_run):
            with module.ticket_lock(10).open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                issue["_factory_admitted"].set()
                module.run_gate(module.ROOT, 10)

        def tickets():
            try:
                module.ticket_pass(90, False)
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "process_ticket", side_effect=work), \
                mock.patch.object(module, "run_gate", side_effect=gate), \
                mock.patch.object(module, "pin_root", return_value=[]), \
                mock.patch.object(config, "load", return_value=module.cfg), \
                mock.patch.object(config, "engine_commit", return_value=None), \
                mock.patch.object(config, "engine_target", return_value=None), \
                mock.patch.object(module, "github_preflight", return_value=None), \
                mock.patch.object(module, "worker_health_pass") as health:
            pool = threading.Thread(target=tickets)
            pool.start()
            try:
                self.assertTrue(entered.wait(2), "ticket gate never started")
                self.assertTrue(pool.is_alive())
                self.assertEqual(module.main(["--land-only"]), 0)
                self.assertTrue(self.github.merged)
                self.assertEqual(fixtures.git(self.origin, "show", "main:feature.txt"), "feature")
                merged = [row for row in lifecycle.read_events(module.EVENTS)
                          if row.get("event") == "merged"]
                self.assertEqual([row["head"] for row in merged], [head])
                self.assertTrue(pool.is_alive(), "landing waited for ticket pool shutdown")
                self.assertEqual(module.active_tickets(), [10])
                health.assert_not_called()
            finally:
                release.set()
                pool.join(2)
            self.assertFalse(pool.is_alive())
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
