"""Ownership boundaries of `unclaim`, which every label transition shares."""
from __future__ import annotations

import copy
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import generation, lifecycle
from tests import test_host_claims


class DispatchReleaseSurvivors(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def cleared(self, module):
        return [(row["login"], row["exit_path"]) for row in lifecycle.read_events(module.EVENTS)
                if row.get("event") == "assignee-cleared"]

    def test_stale_claim_does_not_hide_a_lower_sorting_human_assignment(self):
        claim = self.github.add_claim("ultron", datetime.now(UTC) - timedelta(hours=3))
        claim["user"] = {"login": "zz-factory-bot"}
        self.github.issue["assignees"] = [{"login": "alice"}]
        tank = self.dispatcher("tank", claim_ttl="1s")
        with mock.patch.object(tank, "host_claim_login", return_value="zz-factory-bot"):
            [issue] = tank.frontier()
            self.assertEqual(issue.get("held"), "assigned")
            before = copy.deepcopy((self.github.issue, self.github.comments))
            tank.process_ticket(issue, 1, False)
        self.assertEqual((self.github.issue, self.github.comments), before)
        self.assertEqual(self.launched, [])

    def test_failed_transition_journals_no_clear(self):
        single = self.dispatcher(None)
        run = single.run

        def fail_edit(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "issue", "edit"]:
                return subprocess.CompletedProcess(cmd, 1, "", "unavailable")
            return run(cmd, *args, **kwargs)

        with mock.patch.object(single, "run", side_effect=fail_edit):
            single.unclaim(7, "--remove-label", "ready-for-agent")
        self.assertEqual(self.cleared(single), [])

    def test_unclaim_names_the_assignment_before_the_labels_by_default(self):
        single = self.dispatcher(None)
        self.github.issue["assignees"] = [{"login": "@me"}]
        for assignee_last in (False, True):
            with self.subTest(assignee_last=assignee_last):
                single.record("assignment", ticket=7, owner="factory", login="@me")
                self.github.issue["assignees"] = [{"login": "@me"}]
                single.unclaim(7, "--remove-label", "ready-for-agent", assignee_last=assignee_last)
                remove = ["--remove-assignee", "@me"]
                labels = ["--remove-label", "ready-for-agent"]
                self.assertEqual(self.github.calls[-1][1][6:],
                                 labels + remove if assignee_last else remove + labels)

    def test_requeue_that_github_refuses_surfaces(self):
        single = self.dispatcher(None)

        def refuse(cmd, *args, check=True, **kwargs):
            if check:
                raise subprocess.CalledProcessError(1, cmd, stderr="refused")
            return subprocess.CompletedProcess(cmd, 1, "", "refused")

        with mock.patch.object(single, "run", side_effect=refuse):
            with self.assertRaises(subprocess.CalledProcessError):
                single.defer_mutation_proof(7, "a" * 40, "ticket review")
            with self.assertRaises(subprocess.CalledProcessError):
                single._record_rework(7, "a" * 40, "fix it", deferred=True)
        self.assertEqual(self.cleared(single), [])

    def test_displaced_host_neither_clears_nor_journals_its_replacements_assignment(self):
        tank = self.dispatcher("tank")
        self.github.add_claim("ultron", datetime.now(UTC))
        tank.unclaim(7, "--remove-label", "ready-for-agent")
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.cleared(tank), [])

    def test_only_a_real_removal_is_journaled_as_cleared(self):
        cases = ((["factory-bot"], [("factory-bot", "ci_failed")]), (["Factory-Bot", "mia"], [("factory-bot", "ci_failed")]),
                 ([], []), (["aaa", "zzz"], []))
        for host in (None, "tank"):
            for assigned, cleared in cases:
                with self.subTest(host=host, assigned=assigned):
                    self.setUp()
                    module = self.dispatcher(host)
                    with mock.patch.object(module, "host_claim_login", return_value="factory-bot"):
                        if host:
                            self.github.add_claim(host, datetime.now(UTC))["user"] = {"login": "factory-bot"}
                        else:
                            module.record("assignment", ticket=7, owner="factory", login="factory-bot")
                        self.github.issue["assignees"] = [{"login": login} for login in assigned]
                        module.unclaim(7, exit_path="ci_failed")
                    self.assertEqual(self.cleared(module), cleared)
                    self.assertEqual(generation.unsettled_assignments(lifecycle.read_events(module.EVENTS)), {})

    def test_run_journals_the_authenticated_login_and_keeps_other_assignees(self):
        for login in ("aa-factory-bot", "zz-factory-bot"):
            with self.subTest(login=login):
                self.setUp()
                single = self.dispatcher(None)
                self.github.issue["assignees"] = [{"login": "mia"}]
                run = single.run

                def resolve_at_me(cmd, *args, run=run, login=login, **kwargs):
                    return run([login if part == "@me" else part for part in cmd], *args, **kwargs)

                def publish(*args, **kwargs):
                    self.github.open_prs = [{"number": 70}]
                    return True

                with mock.patch.object(single, "host_claim_login", return_value=login), \
                        mock.patch.object(single, "push_and_pr", side_effect=publish), \
                        mock.patch.object(single, "run", side_effect=resolve_at_me):
                    single.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True)
                self.assertEqual(self.github.issue["assignees"], [{"login": "mia"}])
                self.assertEqual(self.cleared(single), [(login, "done")])

    def test_landing_without_provenance_does_not_remove_even_the_authenticated_login(self):
        single = self.dispatcher(None)
        self.github.issue["assignees"] = [{"login": "@me"}]
        single.unclaim(7, "--remove-label", "ready-for-agent", "--add-label", "ready-for-human",
                       exit_path="ci_failed")
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.cleared(single), [])

    def test_legacy_cleanup_preserves_a_human_assignment_from_the_timeline(self):
        single = self.dispatcher(None)
        self.github.issue["assignees"] = [{"login": "@me"}]
        read = single.gh_json

        def provider(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [[{"event": "assigned", "assignee": {"login": "@me"}, "actor": {"login": "alice"}}]]
            return read(args)

        with mock.patch.object(single, "gh_json", side_effect=provider):
            single.unclaim(7, "--remove-label", "ready-for-agent", "--add-label", "ready-for-human")
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.cleared(single), [])

    def test_assignment_someone_already_removed_is_not_journaled_as_cleared(self):
        single = self.dispatcher(None)

        def unassigned(*args, **kwargs):
            self.github.issue["assignees"] = [{"login": "alice"}, {"login": "0aa"}]
            self.github.open_prs = [{"number": 70}]
            return self.launch(None)

        with mock.patch.object(single, "worker_round", side_effect=unassigned):
            single.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.github.issue["assignees"], [{"login": "alice"}, {"login": "0aa"}])
        self.assertEqual(self.cleared(single), [])


if __name__ == "__main__":
    unittest.main()
