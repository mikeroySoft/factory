"""Foreign conflict eligibility must survive stale listings and a moving probe."""
from contextlib import ExitStack
from unittest import TestCase, mock

from factory import config, dispatch
from tests import test_refresh_conflict as fixture
from tests.gh_helpers import owner_state_json


def text(value):
    """Return equal API text without relying on interned Python literals."""
    return bytearray(value, "ascii").decode("ascii")


class ForeignConflictBoundaryTest(TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def foreign_pass(self, *, change=None, after_probe=False, listed_change=None,
                     dry_run=False, candidates=None):
        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        probed = False
        commands = []
        original_json = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[0] == "api" and args[1].endswith("/comments") and "POST" in args:
                commands.append(["gh", *args])
                return {"id": 1}
            if args[:2] == ["issue", "view"] and args[-1] == "labels":
                return self.github.gh_json(args)
            result = original_json(args)
            if candidates and args[:2] == ["issue", "view"] and args[2] == "10":
                return {**result, "number": 10}
            if args[:2] == ["pr", "list"]:
                result = candidates or result
                return [{**pr, "mergeable": text("CONFLICTING"), **(listed_change or {})}
                        for pr in result]
            if args[:2] == ["pr", "view"]:
                if candidates:
                    result = next(pr for pr in candidates if pr["number"] == int(args[2]))
                result = {**result, "mergeable": text("CONFLICTING")}
                # Return freshly decoded values, like separate GitHub responses.
                for key in ("state", "headRefName", "headRefOid", "baseRefName"):
                    result[key] = text(result[key])
                if change and (probed or not after_probe):
                    result.update(change)
                return result
            return result

        def run(cmd, *args, **kwargs):
            nonlocal probed
            commands.append(cmd)
            result = self.github.run(cmd, *args, **kwargs)
            if cmd[:2] in (["git", "merge"], ["git", "rebase"]) and "--abort" not in cmd:
                probed = True
            return result

        with ExitStack() as stack:
            stack.enter_context(self.patched())
            stack.enter_context(mock.patch.object(dispatch, "gh_json", side_effect=github))
            stack.enter_context(mock.patch.object(dispatch, "run", side_effect=run))
            stack.enter_context(mock.patch.object(dispatch, "host_claims", return_value=[
                {"host": "ultron", "nonce": "foreign-generation"},
            ]))
            stack.enter_context(mock.patch.object(dispatch, "elected_host_claim", side_effect=lambda claims: claims[0]))
            gate = stack.enter_context(mock.patch.object(dispatch, "run_gate"))
            dispatch.merge_pass_locked(dry_run)
        gate.assert_not_called()
        self.assertFalse(self.github.merged)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(any(cmd[:2] == ["git", "push"] for cmd in commands))
        return probed, commands

    def assert_rejected(self, changes, *, after_probe=False):
        for change in changes:
            with self.subTest(change=change, after_probe=after_probe):
                # Isolate even a failed regression that requeued or escalated its ticket.
                fixture.RefreshConflictTest.setUp(self)
                before = (self.events("conflict-requeue"), self.events("escalate"))
                probed, commands = self.foreign_pass(change=change, after_probe=after_probe)
                self.assertEqual(probed, after_probe)
                self.assertFalse(any(
                    cmd[0] == "gh" and len(cmd) > 2
                    and cmd[1] in {"pr", "issue"} and cmd[2] in {"edit", "merge", "comment"}
                    for cmd in commands
                ))
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual((self.events("conflict-requeue"), self.events("escalate")), before)

    def identity_changes(self):
        return [
            {"state": text("CLOSED")}, {"state": text("ZZZZ")},
            {"headRefName": text("agent/8")}, {"headRefName": text("agent/99")},
            {"headRefOid": "0" * 40}, {"headRefOid": "f" * 40},
            {"baseRefName": text("aaa")}, {"baseRefName": text("zzz")},
        ]

    def policy_changes(self):
        return [
            {"isDraft": True},
            {"labels": [{"name": config.LABEL_APPROVED}, {"name": "factory-held"}]},
            {"labels": []},
            {"reviewDecision": text("CHANGES_REQUESTED")},
            {"mergeable": text("MERGEABLE")},
            {"mergeable": text("UNKNOWN")},
        ]

    def test_initial_identity_boundaries_reject_before_probe(self):
        self.assert_rejected(self.identity_changes())

    def test_initial_policy_changes_reject_before_probe(self):
        self.assert_rejected(self.policy_changes())

    def test_post_probe_identity_changes_preserve_approval_and_claim(self):
        self.assert_rejected(self.identity_changes(), after_probe=True)

    def test_post_probe_policy_changes_preserve_approval_and_claim(self):
        self.assert_rejected(self.policy_changes(), after_probe=True)

    def test_equal_but_separately_decoded_values_allow_conflict_requeue(self):
        probed, _ = self.foreign_pass()
        self.assertTrue(probed)
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["head"], event["files"]),
                         (9, 102, self.approved_head, ["shared.txt"]))
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.github.assignees, ["factory"])

    def test_listed_head_must_match_fresh_head_on_both_sides(self):
        for listed_head in ("0" * 40, "f" * 40):
            with self.subTest(listed_head=listed_head):
                probed, commands = self.foreign_pass(listed_change={"headRefOid": listed_head})
                self.assertFalse(probed)
                self.assertFalse(any(cmd[:3] == ["gh", "pr", "edit"] for cmd in commands))
                self.assertEqual(self.events("conflict-requeue"), [])
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_dry_run_does_not_probe_or_mutate(self):
        probed, commands = self.foreign_pass(dry_run=True)
        self.assertFalse(probed)
        self.assertEqual(commands, [])
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.github.assignees, ["factory"])

    def test_clean_conflict_only_returns_false_without_gate_push_or_merge(self):
        git = fixture.git
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "reset", "--hard", "main")
        (self.origin / "feature.txt").write_text("clean feature\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "clean feature")
        git(self.origin, "checkout", "-q", "main")
        head = self.github.head()
        commands = []

        def run(cmd, *args, **kwargs):
            commands.append(cmd)
            return self.github.run(cmd, *args, **kwargs)

        def github(args):
            result = self.github.gh_json(args)
            return {**result, "mergeable": "CONFLICTING"} if args[:2] == ["pr", "view"] else result

        with self.patched(), mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.assertIs(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True), False)
        gate.assert_not_called()
        self.assertEqual(self.github.head(), head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertFalse(self.github.merged)
        self.assertFalse(any(cmd[:2] == ["git", "push"] or cmd[:3] in (
            ["gh", "pr", "edit"], ["gh", "pr", "merge"], ["gh", "issue", "edit"],
        ) for cmd in commands))
        self.assertEqual(self.events("conflict-requeue"), [])

    def test_requeued_foreign_candidate_does_not_stop_next_conflict(self):
        fixture.git(self.origin, "branch", "agent/10", self.approved_head)
        first = self.github.pr()
        second = {**first, "number": 103, "headRefName": "agent/10"}
        self.foreign_pass(candidates=[first, second])
        self.assertEqual(
            [(event["ticket"], event["pr"]) for event in self.events("conflict-requeue")],
            [(9, 102), (10, 103)],
        )

    def test_ineligible_first_foreign_candidate_does_not_starve_next(self):
        first = {**self.github.pr(), "number": 101, "baseRefName": "other"}
        self.foreign_pass(candidates=[first, self.github.pr()])
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"]), (9, 102))

    def test_nonveto_review_decisions_allow_foreign_conflict_round(self):
        for decision in ("APPROVED", "REVIEW_REQUIRED"):
            with self.subTest(decision=decision):
                fixture.RefreshConflictTest.setUp(self)
                self.foreign_pass(change={"reviewDecision": text(decision)})
                [event] = self.events("conflict-requeue")
                self.assertEqual((event["ticket"], event["pr"]), (9, 102))
                self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual(self.events("escalate"), [])

    def test_clean_or_unknown_foreign_listing_never_runs_a_conflict_probe(self):
        for mergeable in ("MERGEABLE", "UNKNOWN", ""):
            with self.subTest(mergeable=mergeable):
                probed, commands = self.foreign_pass(listed_change={"mergeable": text(mergeable)})
                self.assertFalse(probed)
                self.assertEqual(commands, [])
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual(self.events("conflict-requeue"), [])

    def test_missing_fresh_mergeability_defers_without_a_probe(self):
        probed, commands = self.foreign_pass(change={"mergeable": None})
        self.assertFalse(probed)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "edit"] for cmd in commands))
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])

    def test_initiative_cannot_start_a_foreign_conflict_round(self):
        self.github.issue_labels.add(config.LABEL_INITIATIVE)
        probed, commands = self.foreign_pass()
        self.assertFalse(probed)
        self.assertEqual(commands, [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
