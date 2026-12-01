"""#1015: merge conflicts are worker work even when GitHub cannot build CI refs."""
from __future__ import annotations

import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

from factory import config
from tests import test_land_host as land_fixture

git = land_fixture.git


class DirtyLandTest(unittest.TestCase):
    def setUp(self):
        self.fixture = land_fixture.LandHostTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.github = self.fixture.github
        self.origin = self.fixture.origin
        (self.origin / "feature.txt").write_text("conflicting main version\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "conflicting main change")
        self.dispatch = self.fixture.dispatcher("tank")
        self.fixture.claim("tank", age=3 * 3600)
        self.github.issue_labels.add("host:tank")
        self.state = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.rows = [{"name": "gate", "bucket": "pending", "link": ""}]
        self.combined = {"state": "pending", "total_count": 0, "statuses": []}
        original_pr = self.github.pr
        original_run = self.dispatch.run.side_effect
        original_json = self.dispatch.gh_json.side_effect

        def pr():
            return json.loads(json.dumps({**original_pr(), **self.state}))

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "pr", "checks"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(self.rows), "")
            if cmd[:2] == ["gh", "api"] and cmd[2].endswith("/status"):
                return subprocess.CompletedProcess(cmd, 0, json.dumps(self.combined), "")
            if cmd[:2] == ["gh", "api"] and "DELETE" in cmd:
                comment_id = int(cmd[2].rsplit("/", 1)[1])
                self.fixture.comments[:] = [row for row in self.fixture.comments if row["id"] != comment_id]
            return original_run(cmd, *args, **kwargs)

        def gh_json(args):
            if args[:1] == ["api"] and "POST" in args:
                body = next(arg[5:] for arg in args if arg.startswith("body="))
                row = {"id": len(self.fixture.comments) + 100, "body": body,
                       "user": {"login": "factory"}}
                self.fixture.comments.append(row)
                return row
            return original_json(args)

        self.enterContext(mock.patch.object(self.github, "pr", side_effect=pr))
        self.enterContext(mock.patch.object(self.dispatch, "run", side_effect=run))
        self.enterContext(mock.patch.object(self.dispatch, "gh_json", side_effect=gh_json))

    def events(self, name):
        return self.fixture.events(self.dispatch, name)

    def land(self, dry_run=False):
        output = io.StringIO()
        with redirect_stdout(output):
            self.dispatch.land_pass(dry_run)
        return output.getvalue()

    def assert_routed(self):
        output = self.land()
        self.assertEqual(len(self.events("conflict-requeue")), 1, output)
        [row] = self.events("conflict-requeue")
        self.assertEqual((row["ticket"], row["pr"], row["head"], row["round"]),
                         (9, 102, self.github.head(), 1))
        self.assertEqual(row["main"], git(self.origin, "rev-parse", "main"))
        self.assertEqual(row["files"], ["feature.txt"])
        self.assertEqual(self.events("escalate"), [])
        self.assertNotIn("CI pending", output)
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertIn("host:tank", self.github.issue_labels)
        self.assertEqual(self.github.assignees, [])
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        [ready] = self.dispatch.frontier()
        self.assertNotIn("held", ready)
        self.assertIn("Refresh conflict, round 1", self.dispatch.refresh_requeue_context(9))

    def test_dirty_pending_requeues_once_and_keeps_host_pin(self):
        self.assert_routed()
        self.land()
        # Even a repeated stale approval cannot spend another round on the same pair.
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("conflict-requeue")), 1)
        [escalation] = self.events("escalate")
        self.assertEqual(escalation["code"], "refresh_conflict")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("escalate")), 1)
        self.assertEqual(len(self.events("conflict-requeue")), 1)

    def test_unchanged_worker_head_reapproval_escalates_instead_of_releasing_again(self):
        self.assert_routed()
        head = self.github.head()
        self.dispatch.record("attempt", ticket=9, head=head, actual_head=head, gate="PASS")
        self.assertEqual(self.dispatch.refresh_requeue_context(9), "")
        self.github.assignees = ["factory"]
        self.github.pr_labels.add(config.LABEL_APPROVED)
        with mock.patch.object(self.dispatch, "run_gate") as gate:
            self.land()
        gate.assert_not_called()
        self.assertEqual(len(self.events("conflict-requeue")), 1)
        [escalation] = self.events("escalate")
        self.assertEqual(escalation["code"], "refresh_conflict")
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertEqual(self.dispatch.frontier(), [])
        self.assertEqual(self.events("generation"), [])

    def test_worker_escalation_is_not_released_by_same_pair_reapproval(self):
        self.assert_routed()
        self.dispatch.record("attempt", ticket=9, head=self.github.head(), gate="PASS")
        self.dispatch.escalate(9, "worker did not resolve conflicts", None, code="refresh_conflict")
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.dispatch._ESCALATED.clear()  # A new dispatcher process must see no owner release.
        self.dispatch.observe_owner_requeue(9, self.github.issue())
        self.assertEqual(self.events("generation"), [])
        self.assertEqual(len(self.events("conflict-requeue")), 1)
        terminal_count = len(self.events("escalate"))
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("escalate")), terminal_count)
        self.assertEqual(self.dispatch.frontier(), [])

    def test_other_head_and_main_pairs_do_not_suppress_a_new_conflict_round(self):
        head = self.github.head()
        main = git(self.origin, "rev-parse", "main")
        for old_head, old_main in (("0" * 40, main), ("f" * 40, main),
                                   (head, "0" * 40), (head, "f" * 40)):
            self.dispatch.record("refresh-conflict", ticket=9, pr=102, head=old_head, main=old_main)
        self.assert_routed()

    def test_conflict_only_refresh_refuses_a_merge_candidate(self):
        with mock.patch.object(self.dispatch, "run_gate") as gate:
            result = self.dispatch.refresh_pr_branch(
                n=9, pr=102, carries_upstream=False, conflict_only=True,
            )
        self.assertFalse(result)
        gate.assert_not_called()
        self.assertEqual(len(self.events("conflict-requeue")), 1)
        self.assertFalse(self.github.merged)

    def test_conflicting_mergeable_without_dirty_state_routes(self):
        self.state = {"mergeable": "CONFLICTING", "mergeStateStatus": "UNKNOWN"}
        self.assert_routed()

    def test_dirty_state_without_conflicting_mergeable_routes(self):
        self.state = {"mergeable": "UNKNOWN", "mergeStateStatus": "DIRTY"}
        self.assert_routed()

    def test_new_main_sha_gets_another_conflict_round(self):
        self.dispatch.cfg.review_rounds = 2
        self.assert_routed()
        (self.origin / "new-main.txt").write_text("main moved again\n")
        git(self.origin, "add", "new-main.txt")
        git(self.origin, "commit", "-qm", "main moved again")
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual([row["round"] for row in self.events("conflict-requeue")], [1, 2])

    def test_budget_exhaustion_escalates_once_before_pending_ci(self):
        self.dispatch.cfg.review_rounds = 0
        output = self.land()
        self.land()
        [row] = self.events("escalate")
        self.assertEqual(row["code"], "refresh_conflict")
        self.assertIn("after 0 conflict-resolution round(s)", row["reason"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertNotIn("CI pending", output)

    def test_dirty_front_requeues_and_next_pr_reaches_refresh_in_same_pass(self):
        git(self.origin, "branch", "agent/8", self.fixture.old_head)
        next_pr = {**self.github.pr(), "number": 103, "headRefName": "agent/8",
                   "mergeable": "MERGEABLE", "mergeStateStatus": "BEHIND"}
        original_json = self.dispatch.gh_json.side_effect
        original_refresh = self.dispatch.refresh_pr_branch

        def gh_json(args):
            if args[:2] == ["pr", "list"]:
                return [self.github.pr(), next_pr]
            if args[:3] == ["pr", "view", "103"]:
                return next_pr
            return original_json(args)

        def refresh(n, *args, **kwargs):
            return original_refresh(n, *args, **kwargs) if n == 9 else False

        with mock.patch.object(self.dispatch, "gh_json", side_effect=gh_json), \
                mock.patch.object(self.dispatch, "pr_checks", return_value=[{"name": "gate", "bucket": "pass"}]), \
                mock.patch.object(self.dispatch, "refresh_pr_branch", side_effect=refresh) as refreshed:
            self.land()
        self.assertEqual([call.args[0] for call in refreshed.call_args_list], [9, 8])
        self.assertEqual(len(self.events("conflict-requeue")), 1)

    def test_clean_behind_green_checks_ignore_empty_combined_pending_status(self):
        # Identical main/agent content gives a clean, behind branch, not a conflict.
        git(self.origin, "checkout", "agent/9")
        git(self.origin, "merge", "main", "--no-edit", "-s", "ours")
        git(self.origin, "checkout", "main")
        (self.origin / "other.txt").write_text("new main file\n")
        git(self.origin, "add", "other.txt")
        git(self.origin, "commit", "-qm", "move main cleanly")
        self.state = {"mergeable": "MERGEABLE", "mergeStateStatus": "BEHIND"}
        self.rows = [{"name": "gate", "bucket": "pass", "link": ""}]
        original_run = self.dispatch.run.side_effect

        def green_required(cmd, *args, **kwargs):
            if cmd[:2] == ["gh", "api"] and "/rules/branches/" in cmd[2]:
                value = [[{"type": "required_status_checks", "parameters": {
                    "required_status_checks": [{"context": "gate", "integration_id": 15368}],
                }}]]
            elif cmd[:2] == ["gh", "api"] and "/check-runs" in cmd[2]:
                value = [{"check_runs": [{
                    "name": "gate", "head_sha": self.github.head(), "app": {"id": 15368},
                    "status": "completed", "conclusion": "success",
                }]}]
            else:
                return original_run(cmd, *args, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")

        with mock.patch.object(self.dispatch, "run", side_effect=green_required), \
                mock.patch.object(self.dispatch, "refresh_pr_branch", return_value=False) as refresh:
            output = self.land()
        refresh.assert_called_once_with(9, 102, False)
        self.assertNotIn("CI pending", output)

    def test_clean_pending_ci_still_waits(self):
        self.state = {"mergeable": "MERGEABLE", "mergeStateStatus": "BEHIND"}
        output = self.land()
        self.assertIn("CI pending", output)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])

    def test_dirty_dry_run_does_not_mutate(self):
        with mock.patch.object(self.dispatch, "refresh_pr_branch") as refresh:
            output = self.land(True)
        refresh.assert_not_called()
        self.assertIn("would refresh", output)
        self.assertNotIn("CI pending", output)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_non_conflict_rebase_failure_does_not_spend_a_conflict_round(self):
        original_run = self.dispatch.run.side_effect

        def fail_rebase(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "cannot rebase")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(self.dispatch, "run", side_effect=fail_rebase):
            output = self.land()
        [row] = self.events("escalate")
        self.assertIn("failed without unmerged files", row["reason"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertNotIn("CI pending", output)
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("escalate")), 1)

    def test_reported_conflict_without_local_conflicts_escalates_and_keeps_pr_head(self):
        git(self.origin, "merge", "agent/9", "--no-edit", "-s", "ours")
        original_head = self.github.head()
        with mock.patch.object(self.dispatch, "run_gate") as gate:
            self.land()
        gate.assert_not_called()
        [row] = self.events("escalate")
        self.assertIn("found no conflicts", row["reason"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(git(self.dispatch.FACTORY / "wt-9", "rev-parse", "HEAD"), original_head)
        self.assertEqual(self.github.head(), original_head)
        # Reapproval of the same pair must not redo even a non-conflicting refresh.
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("escalate")), 1)
        self.assertEqual(self.events("conflict-requeue"), [])

    def test_new_pr_head_gets_another_conflict_round(self):
        self.dispatch.cfg.review_rounds = 2
        self.assert_routed()
        git(self.origin, "checkout", "agent/9")
        (self.origin / "extra.txt").write_text("additional PR change\n")
        git(self.origin, "add", "extra.txt")
        git(self.origin, "commit", "-qm", "new PR head")
        git(self.origin, "checkout", "main")
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual([row["head"] for row in self.events("conflict-requeue")],
                         [self.fixture.old_head, self.github.head()])

    def test_dirty_snapshot_races_do_not_refresh_or_withdraw_approval(self):
        original_json = self.dispatch.gh_json.side_effect
        changes = [
            {"state": "CLOSED"}, {"headRefName": "agent/8"}, {"headRefOid": "new-head"},
            {"baseRefName": "other"}, {"isDraft": True}, {"labels": []},
            {"reviewDecision": "CHANGES_REQUESTED"},
            {"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
        ]
        for changed in changes:
            def gh_json(args, changed=changed):
                value = original_json(args)
                return {**value, **changed} if args[:2] == ["pr", "view"] else value

            with self.subTest(changed=changed), \
                    mock.patch.object(self.dispatch, "gh_json", side_effect=gh_json), \
                    mock.patch.object(self.dispatch, "refresh_pr_branch") as refresh:
                output = self.land()
            refresh.assert_not_called()
            self.assertIn("state changed during conflict check", output)
            self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])

    def test_dirty_snapshot_race_does_not_hide_the_next_candidate(self):
        git(self.origin, "branch", "agent/8", self.fixture.old_head)
        next_pr = {**self.github.pr(), "number": 103, "headRefName": "agent/8"}
        original_json = self.dispatch.gh_json.side_effect

        def gh_json(args):
            if args[:2] == ["pr", "list"]:
                return [self.github.pr(), next_pr]
            if args[:3] == ["pr", "view", "102"]:
                return {**self.github.pr(), "state": "CLOSED"}
            if args[:3] == ["pr", "view", "103"]:
                return next_pr
            return original_json(args)

        with mock.patch.object(self.dispatch, "gh_json", side_effect=gh_json), \
                mock.patch.object(self.dispatch, "refresh_pr_branch", return_value=False) as refresh:
            self.land()
        refresh.assert_called_once_with(8, 103, False, conflict_only=True)

    def test_deleting_newer_claim_keeps_older_same_host_pin(self):
        self.fixture.claim("tank")
        claims = self.dispatch.host_claims(9)
        older, newer = sorted(claims, key=lambda claim: claim["id"])
        self.dispatch.delete_host_claim(n=9, claim=newer)
        self.assertEqual([claim["id"] for claim in self.dispatch.host_claims(9)], [older["id"]])
        self.assertIn("host:tank", self.github.issue_labels)
        self.assertEqual(self.events("claim-label-removed"), [])

    def test_interrupted_upstream_ancestry_probe_uses_merge_conflict_round(self):
        git(self.dispatch.ROOT, "remote", "add", "upstream", str(self.origin))
        self.dispatch.UPSTREAM = "upstream"
        original_run = self.dispatch.run.side_effect

        def interrupted_ancestry(cmd, *args, **kwargs):
            if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
                return subprocess.CompletedProcess(cmd, -15, "", "terminated")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(self.dispatch, "run", side_effect=interrupted_ancestry):
            self.dispatch.merge_pass_locked(False)
        [row] = self.events("conflict-requeue")
        self.assertEqual(row["verb"], "merge")
        self.assertEqual(row["files"], ["feature.txt"])
        self.assertIn("host:tank", self.github.issue_labels)
        self.assertFalse(self.github.merged)

    def test_repeated_conflict_pair_never_returns_a_merge_candidate(self):
        head = self.github.head()
        self.assertFalse(self.dispatch.refresh_pr_branch(9, 102, False, conflict_only=True))
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.assertFalse(self.dispatch.refresh_pr_branch(9, 102, False, conflict_only=True))
        self.dispatch._ESCALATED.clear()
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.assertFalse(self.dispatch.refresh_pr_branch(9, 102, False, conflict_only=True))
        self.assertEqual(len(self.events("conflict-requeue")), 1)
        self.assertEqual(len(self.events("escalate")), 1)
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertEqual(self.github.head(), head)
        self.assertFalse(self.github.merged)

    def test_failed_conflict_probe_never_returns_a_merge_candidate(self):
        original_run = self.dispatch.run.side_effect
        head = self.github.head()

        def fail_rebase(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "cannot rebase")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(self.dispatch, "run", side_effect=fail_rebase):
            self.assertFalse(self.dispatch.refresh_pr_branch(9, 102, False, conflict_only=True))
        [row] = self.events("escalate")
        self.assertIn("failed without unmerged files", row["reason"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.github.head(), head)
        self.assertFalse(self.github.merged)

    def test_clean_conflict_probe_never_returns_a_merge_candidate(self):
        git(self.origin, "merge", "agent/9", "--no-edit", "-s", "ours")
        head = self.github.head()
        self.assertFalse(self.dispatch.refresh_pr_branch(9, 102, False, conflict_only=True))
        [row] = self.events("escalate")
        self.assertIn("found no conflicts", row["reason"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(git(self.dispatch.FACTORY / "wt-9", "rev-parse", "HEAD"), head)
        self.assertEqual(self.github.head(), head)
        self.assertFalse(self.github.merged)

    def test_exhausted_conflict_pair_stays_terminal_in_a_new_dispatcher(self):
        self.dispatch.cfg.review_rounds = 0
        self.land()
        self.dispatch._ESCALATED.clear()
        self.github.pr_labels.add(config.LABEL_APPROVED)
        self.land()
        self.assertEqual(len(self.events("escalate")), 1)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertFalse(self.github.merged)

    def test_merged_or_no_longer_dirty_snapshot_keeps_approval_and_worker_held(self):
        original_json = self.dispatch.gh_json.side_effect
        changes = [{"state": "MERGED"}] + [
            {"mergeable": "UNKNOWN", "mergeStateStatus": state}
            for state in ("UNKNOWN", "UNSTABLE", "HAS_HOOKS")
        ]
        for changed in changes:
            def gh_json(args, changed=changed):
                value = original_json(args)
                return {**value, **changed} if args[:2] == ["pr", "view"] else value

            with self.subTest(changed=changed), \
                    mock.patch.object(self.dispatch, "gh_json", side_effect=gh_json):
                output = self.land()
            self.assertIn("state changed during conflict check", output)
            self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
            self.assertEqual(self.github.assignees, ["factory"])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertFalse(self.github.merged)

    def test_failed_probe_receipt_stays_terminal_after_dispatcher_restart(self):
        original_run = self.dispatch.run.side_effect

        def fail_rebase(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "rebase"] and "--abort" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "cannot rebase")
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(self.dispatch, "run", side_effect=fail_rebase):
            self.land()
        self.dispatch._ESCALATED.clear()
        self.github.pr_labels.add(config.LABEL_APPROVED)
        output = self.land()
        self.assertEqual(len(self.events("escalate")), 1)
        self.assertEqual(len(self.events("refresh-conflict")), 1)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertNotIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertNotIn("CI pending", output)
