"""Assignment-release receipts name the requeue path, and the requeued open PR stays eligible."""
from __future__ import annotations

import unittest
from unittest import mock

from factory import dispatch, lifecycle, watch
from tests import test_host_claims
from tests import test_refresh_conflict as refresh
from tests import test_watch_lifecycle as watching


class RequeueReleaseJournalTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_deferred_releases_journal_the_actual_exit_and_resume_the_open_pr(self):
        for host in (None, "tank"):
            for path in ("mutation-proof-wait", "review-rework"):
                with self.subTest(host=host, path=path):
                    self.setUp()
                    module = self.dispatcher(host)
                    self.github.open_prs = [{"number": 70}]

                    def review(*args, module=module, path=path):
                        if path == "mutation-proof-wait":
                            return module.PR_GATE_WAIT, "", False
                        module._record_rework(7, "a" * 40, "repair the branch", deferred=True)
                        raise KeyboardInterrupt  # the pass ends here; cleanup must not clear twice

                    module.record("conflict-requeue", ticket=7)
                    with mock.patch.object(module, "pr_gate_and_review", side_effect=review):
                        if path == "review-rework":
                            with self.assertRaises(KeyboardInterrupt):
                                module.process_ticket(module.frontier()[0], 1, False)
                        else:
                            module.process_ticket(module.frontier()[0], 1, False)

                    self.assertEqual(self.github.issue["assignees"], [])
                    self.assertEqual(self.github.issue["labels"], [{"name": "ready-for-agent"}])
                    self.assertEqual(self.github.open_prs, [{"number": 70}])
                    self.assertEqual([(row["ticket"], row["login"], row["exit_path"])
                                      for row in lifecycle.read_events(module.EVENTS)
                                      if row.get("event") == "assignee-cleared"], [(7, "@me", path)])
                    self.assertNotIn("held", module.frontier()[0])


class RefreshReleaseJournalTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    patched, events = refresh.RefreshConflictTest.patched, refresh.RefreshConflictTest.events

    def test_conflict_requeue_names_its_path_and_hands_the_open_pr_back(self):
        dispatch.record("approved", ticket=9, pr=102, head=self.approved_head)
        self.github.assignees = []
        with self.patched():
            self.assertEqual(dispatch.frontier()[0]["held"], "open agent PR #102")
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
            self.assertEqual([row["exit_path"] for row in self.events("assignee-cleared")], ["conflict-requeue"])
            self.assertNotIn("held", dispatch.frontier()[0])


class WatchClosureTest(unittest.TestCase):
    setUp = watching.WatchLifecycleTest.setUp
    journal = watching.WatchLifecycleTest.journal
    run_watch = watching.WatchLifecycleTest.run_watch

    def test_unassigned_filing_with_an_open_pr_is_not_closed(self):
        self.journal("finished", 21, watch.QUIET_PERIOD * 3, repo="acme/engine")
        with mock.patch.object(dispatch, "gh_json", wraps=dispatch.gh_json) as reads, \
                mock.patch.object(dispatch, "_open_ticket_prs", return_value=[{"number": 90}]) as prs:
            calls = self.run_watch({21: "OPEN"})
        prs.assert_called_once_with(21, "acme/engine")
        self.assertTrue(reads.called)
        self.assertFalse(any(call[:3] == ["gh", "issue", "close"] for call in calls))


if __name__ == "__main__":
    unittest.main()
