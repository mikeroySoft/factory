"""#564: slow gates and reviews must not use up a ticket's wall-clock budget."""
from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import chdir
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_dispatch_lifecycle as fixtures


class SlowGatesTest(unittest.TestCase):
    setUp = fixtures.LocalCLI.setUp
    git = fixtures.LocalCLI.git
    write_config = fixtures.LocalCLI.write_config
    commit_config = fixtures.LocalCLI.commit_config

    def test_slow_gates_and_reviews_do_not_escalate_a_ticket_that_completes(self):
        self.write_config(extra='\n[[gate.check]]\nname = "pr-proof"\nwhen = "pr"\nrun = '
                          + json.dumps([sys.executable, "-c", "print('ok')"]) + "\n")
        self.commit_config()
        clock = [0.0]
        original_run = dispatch._run

        def slow(cmd, *args, **kwargs):
            result = original_run(cmd, *args, **kwargs)
            if cmd[4:6] == ["factory", "gate"]:
                clock[0] += 6000 if "--tier" in cmd else 5401
            elif str(self.reviewer) in cmd:
                clock[0] += 600
            return result

        with chdir(self.repo), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(dispatch.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(dispatch, "_run", side_effect=slow), \
                mock.patch.object(dispatch.risk, "classify", return_value=("Medium", ["medium:fixture"])):
            dispatch.configure(config.load(self.repo))
            issue = dispatch.gh_json(["issue", "view", "7"])
            dispatch.process_ticket(issue, 90, False, forced=True)

        self.assertGreater(clock[0], 4 * 90 * 60, "two attempt gates, two PR gates and two reviews ran")
        events = lifecycle.read_events(self.events)
        self.assertEqual([row["reason"] for row in events if row.get("event") == "escalate"], [])
        self.assertTrue(any(row.get("event") == "approved" for row in events))


if __name__ == "__main__":
    unittest.main()
