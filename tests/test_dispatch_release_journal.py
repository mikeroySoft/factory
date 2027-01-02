"""Assignment-release receipts name the requeue path without releasing the open-PR hold."""
from __future__ import annotations

import subprocess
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

    def test_deferred_releases_journal_the_actual_exit_and_hold_the_open_pr(self):
        for host in (None, "tank"):
            for path in ("mutation-proof-wait", "review-rework"):
                with self.subTest(host=host, path=path):
                    self.setUp()
                    module = self.dispatcher(host)

                    def publish(*args, **kwargs):
                        self.github.open_prs = [{"number": 70}]
                        return True

                    def review(*args, module=module, path=path):
                        if path == "mutation-proof-wait":
                            return module.PR_GATE_WAIT, "", False
                        module._record_rework(7, "a" * 40, "repair the branch", deferred=True)
                        raise KeyboardInterrupt  # the pass ends here; cleanup must not clear twice

                    with mock.patch.object(module, "push_and_pr", side_effect=publish), \
                            mock.patch.object(module, "pr_gate_and_review", side_effect=review):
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
                    self.assertEqual(module.frontier()[0]["held"], "open agent PR #70")


class RefreshReleaseJournalTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    patched, events = refresh.RefreshConflictTest.patched, refresh.RefreshConflictTest.events

    def test_conflict_requeue_names_its_path_and_keeps_the_pr_held(self):
        dispatch.record("assignment", ticket=9, owner="factory", login="factory")
        dispatch.record("approved", ticket=9, pr=102, head=self.approved_head)
        with self.patched():
            self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
            self.assertEqual([(row["login"], row["exit_path"]) for row in self.events("assignee-cleared")],
                             [("factory", "conflict-requeue")])
            self.assertEqual(self.github.assignees, [])
            self.assertEqual(dispatch.frontier()[0]["held"], "open agent PR #102")

    def test_refused_conflict_requeue_does_not_stop_the_land_pass(self):
        run = self.github.run

        def refuse(cmd, *args, check=True, **kwargs):
            if cmd[:3] == ["gh", "issue", "edit"]:
                if check:
                    raise subprocess.CalledProcessError(1, cmd, stderr="refused")
                return subprocess.CompletedProcess(cmd, 1, "", "refused")
            return run(cmd, *args, check=check, **kwargs)

        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=refuse):
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        self.assertEqual(self.events("assignee-cleared"), [])


class WatchClosureTest(unittest.TestCase):
    setUp = watching.WatchLifecycleTest.setUp
    journal = watching.WatchLifecycleTest.journal
    run_watch = watching.WatchLifecycleTest.run_watch

    def test_unassigned_filing_with_an_open_pr_is_not_closed(self):
        for number in (21, 22):
            self.journal(f"finished-{number}", number, watch.QUIET_PERIOD * 3, repo="acme/engine")
        with mock.patch.object(dispatch, "_open_ticket_prs", side_effect=lambda n, repo: (
                [{"number": 90}] if (n, repo) == (21, "acme/engine") else [])):
            calls = self.run_watch({21: "OPEN", 22: "OPEN"})
        self.assertEqual([call[3] for call in calls if call[:3] == ["gh", "issue", "close"]], ["22"])


if __name__ == "__main__":
    unittest.main()
