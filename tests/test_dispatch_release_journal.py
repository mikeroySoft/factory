"""Assignment cleanup and one-use releases for routine open-PR rework."""
from __future__ import annotations

import json
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import dispatch, lifecycle, manage, watch
from tests import test_host_claims
from tests import test_refresh_conflict as refresh
from tests import test_watch_lifecycle as watching


class RequeueReleaseJournalTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_deferred_releases_journal_the_exit_and_resume_the_exact_pr_once(self):
        for host in (None, "tank"):
            for path in ("mutation-proof-wait", "review-rework"):
                with self.subTest(host=host, path=path):
                    self.setUp()
                    module = self.dispatcher(host)

                    def publish(*args, module=module, **kwargs):
                        self.github.open_prs = [{"number": 70, "headRefOid": "a" * 40}]
                        module._record_publication(7, 70)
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
                    self.assertEqual(self.github.issue["labels"],
                                     [{"name": "ready-for-agent"}] + ([{"name": "host:tank"}] if host else []))
                    self.assertEqual(self.github.open_prs, [{"number": 70, "headRefOid": "a" * 40}])
                    self.assertEqual([(row["ticket"], row["login"], row["exit_path"])
                                      for row in lifecycle.read_events(module.EVENTS)
                                      if row.get("event") == "assignee-cleared"], [(7, "@me", path)])
                    next_pass = self.dispatcher("other") if host else module
                    pr, = self.github.open_prs
                    pr["labels"] = [{"name": "factory-approved"}]
                    self.assertEqual(next_pass.frontier()[0]["held"], "open agent PR #70")
                    next_pass.process_ticket(self.github.issue, 1, False, forced=True)
                    self.assertEqual(self.launched, [host])
                    pr["labels"] = []
                    pr["headRefOid"] = "b" * 40
                    self.assertIn("held", next_pass.frontier()[0])
                    pr["headRefOid"] = "a" * 40
                    [candidate] = next_pass.frontier()
                    self.assertNotIn("held", candidate)
                    next_pass.process_ticket(candidate, 1, False)
                    self.assertEqual(self.launched, [host, next_pass.cfg.host_name])
                    with mock.patch.object(next_pass, "datetime", wraps=datetime) as clock:
                        clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
                        [held] = next_pass.frontier()
                        self.assertIn("held", held)
                        next_pass.process_ticket(held, 1, False, forced=True)
                    self.assertEqual(self.launched, [host, next_pass.cfg.host_name])

    def test_manager_transitions_release_open_prs_without_a_human(self):
        for choice, data in (("RETRY", {}), ("REWRITE", {}), ("ROUTE", {}),
                             ("AUTHORIZE", {"justification": "required", "guidance": "stay in scope"})):
            with self.subTest(choice=choice):
                self.setUp()
                module = self.dispatcher("tank")
                self.github.issue["labels"] = [{"name": "ready-for-human"}]
                self.github.open_prs = [{"number": 70, "headRefOid": "a" * 40}]
                run = module.run

                def provider(cmd, *args, run=run, **kwargs):
                    if cmd[:3] == ["gh", "issue", "comment"]:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return run(cmd, *args, **kwargs)

                with mock.patch.object(manage, "dispatch", module), \
                        mock.patch.object(module, "run", side_effect=provider):
                    manage.apply(7, self.github.issue, choice, "Continue the fix.", data, self.root / "packet.md")
                [candidate] = module.frontier()
                self.assertNotIn("held", candidate)
                module.process_ticket(candidate, 1, False)
                self.assertEqual(self.launched, ["tank"])

    def test_outsider_cannot_forge_a_factory_receipt_for_the_current_pr_and_head(self):
        module = self.dispatcher("tank")
        self.github.open_prs = [{"number": 70, "headRefOid": "a" * 40}]
        self.github.comments.append({
            "id": 10, "user": {"login": "mallory"}, "author_association": "COLLABORATOR",
            "body": module._PR_RESUME + json.dumps({
                "ticket": 7, "pr": 70, "head": "a" * 40, "claim": None, "nonce": "e" * 32,
            }),
        })
        self.assertEqual(module.frontier()[0]["held"], "open agent PR #70")
        module.process_ticket(self.github.issue, 1, False, forced=True)
        self.assertEqual(self.launched, [])


class RefreshReleaseJournalTest(unittest.TestCase):
    setUp = refresh.RefreshConflictTest.setUp
    patched, events = refresh.RefreshConflictTest.patched, refresh.RefreshConflictTest.events

    def test_conflict_requeue_names_its_path_and_makes_the_pr_eligible(self):
        dispatch.record("assignment", ticket=9, owner="factory", login="factory")
        dispatch.record("approved", ticket=9, pr=102, head=self.approved_head)
        with self.patched():
            self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
            self.assertEqual([(row["login"], row["exit_path"]) for row in self.events("assignee-cleared")],
                             [("factory", "conflict-requeue")])
            self.assertEqual(self.github.assignees, [])
            self.assertNotIn("held", dispatch.frontier()[0])

    def test_refused_conflict_requeue_does_not_claim_the_assignment_was_cleared(self):
        run = self.github.run

        def refuse(cmd, *args, check=True, **kwargs):
            if cmd[:3] == ["gh", "issue", "edit"]:
                if check:
                    raise subprocess.CalledProcessError(1, cmd, stderr="refused")
                return subprocess.CompletedProcess(cmd, 1, "", "refused")
            return run(cmd, *args, check=check, **kwargs)

        with mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=refuse), \
                self.assertRaises(subprocess.CalledProcessError):
            dispatch.refresh_pr_branch(9, 102, False)
        self.assertEqual(self.events("assignee-cleared"), [])
        self.assertEqual(self.github.assignees, ["factory"])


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
