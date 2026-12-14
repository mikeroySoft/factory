"""Approved conflicts must not starve behind a foreign live host claim."""
from unittest import TestCase, mock

from factory import config, dispatch
from tests import test_refresh_conflict as fixture
from tests.gh_helpers import owner_state_json


class ForeignConflictTest(TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def test_foreign_approved_conflict_requeues_in_one_land_pass(self):
        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        self.github.issue_labels.add("host:ultron")
        original = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[:2] == ["api", "repos/acme/widgets/issues/9/comments"]:
                self.assertIn("Factory requeue: nonce=live-ultron", args[-1])
                self.assertIn("shared.txt", args[-1])
                return {"id": 1}
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"} for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[{"host": "ultron", "nonce": "live-ultron"}]), \
                mock.patch.object(dispatch, "elected_host_claim", side_effect=lambda claims: claims[0]):
            dispatch.land_pass(False)
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["files"], event["round"]),
                         (9, 102, ["shared.txt"], 1))
        self.assertFalse(self.github.merged)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate"), [])

    def test_foreign_clean_refresh_probe_never_pushes_or_withdraws_approval(self):
        git = fixture.git
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "reset", "--hard", "main")
        (self.origin / "feature.txt").write_text("feature\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "clean feature")
        head = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        with self.patched(), mock.patch.object(dispatch, "run_gate") as gate:
            dispatch.refresh_pr_branch(9, 102, True, conflict_only=True)
        self.assertEqual(self.github.head(), head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertFalse(self.github.merged)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(git(dispatch.FACTORY / "wt-9", "rev-parse", "HEAD"), head)
        gate.assert_not_called()

    def test_live_foreign_election_publishes_conflict_requeue(self):
        from datetime import UTC, datetime

        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        self.github.issue_labels.add("host:ultron")
        now = datetime.now(UTC)
        claim = {"host": "ultron", "nonce": "live-ultron",
                 "created": now, "heartbeat": now}
        original = owner_state_json(side_effect=self.github.gh_json)
        published = []

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[:2] == ["api", "repos/acme/widgets/issues/9/comments"]:
                published.append(args[-1])
                return {"id": 1}
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
                        for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[claim]):
            self.assertEqual(dispatch.elected_host_claim([claim]), claim)
            dispatch.land_pass(False)

        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["files"], event["round"]),
                         (9, 102, ["shared.txt"], 1))
        self.assertTrue(any("Factory requeue: nonce=live-ultron" in body
                            and "shared.txt" in body for body in published))
        self.assertFalse(self.github.merged)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate"), [])

    def retained_conflict_pass(self, local_state, *, remote_conflicts=True):
        from datetime import UTC, datetime

        git = fixture.git
        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        self.github.issue_labels.add("host:ultron")
        if not remote_conflicts:
            git(self.origin, "checkout", "-q", "agent/9")
            git(self.origin, "reset", "--hard", "main")
            (self.origin / "feature.txt").write_text("remote feature\n")
            git(self.origin, "add", "feature.txt")
            git(self.origin, "commit", "-qm", "clean remote feature")
            self.approved_head = self.github.head()
            git(self.origin, "checkout", "-q", "main")
        wt = dispatch.ensure_worktree(9)
        if local_state == "divergent":
            git(wt, "reset", "--hard", "origin/main")
        if local_state in {"ahead", "divergent"}:
            (wt / "local.txt").write_text("retained local commit\n")
            git(wt, "add", "local.txt")
            git(wt, "commit", "-qm", "retained local work")
        if local_state == "dirty":
            (wt / "shared.txt").write_text("retained unstaged edit\n")
            (wt / "staged.txt").write_text("retained staged addition\n")
            git(wt, "add", "staged.txt")
            (wt / "untracked.txt").write_text("retained untracked file\n")
        local_head = git(wt, "rev-parse", "HEAD")
        status = git(wt, "status", "--porcelain", "--untracked-files=all")
        files = {path.name: path.read_bytes() for path in wt.iterdir() if path.is_file()}
        now = datetime.now(UTC)
        claim = {"host": "ultron", "nonce": "live-ultron",
                 "created": now, "heartbeat": now}
        original = owner_state_json(side_effect=self.github.gh_json)
        published = []

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[:2] == ["api", "repos/acme/widgets/issues/9/comments"]:
                published.append(args[-1])
                return {"id": 1}
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
                        for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[claim]), \
                mock.patch.object(dispatch, "run_gate") as gate, \
                mock.patch.object(dispatch, "review") as review:
            dispatch.land_pass(False)

        self.assertEqual(git(wt, "rev-parse", "HEAD"), local_head)
        self.assertEqual(git(wt, "rev-parse", "agent/9"), local_head)
        self.assertEqual(git(wt, "branch", "--show-current"), "agent/9")
        self.assertEqual(git(wt, "status", "--porcelain", "--untracked-files=all"), status)
        self.assertEqual({path.name: path.read_bytes() for path in wt.iterdir()
                          if path.is_file()}, files)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("escalate"), [])
        self.assertFalse(self.github.merged)
        gate.assert_not_called()
        review.assert_not_called()
        if remote_conflicts:
            [event] = self.events("conflict-requeue")
            self.assertEqual((event["head"], event["files"], event["round"]),
                             (self.approved_head, ["shared.txt"], 1))
            self.assertTrue(any("Factory requeue: nonce=live-ultron" in body
                                and "shared.txt" in body for body in published))
            self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
            self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        else:
            self.assertEqual(self.events("conflict-requeue"), [])
            self.assertEqual(published, [])
            self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_ahead_retained_worktree_requeues_remote_conflict_in_one_land_pass(self):
        self.retained_conflict_pass("ahead")

    def test_dirty_retained_worktree_requeues_remote_conflict_in_one_land_pass(self):
        self.retained_conflict_pass("dirty")

    def test_divergent_retained_worktree_requeues_remote_conflict_in_one_land_pass(self):
        self.retained_conflict_pass("divergent")

    def test_dirty_retained_worktree_clean_remote_probe_preserves_approval(self):
        self.retained_conflict_pass("dirty", remote_conflicts=False)

    def test_conflict_probe_refuses_changed_remote_head_or_approval(self):
        wt = dispatch.ensure_worktree(9)
        (wt / "shared.txt").write_text("retained dirty file\n")
        original = owner_state_json(side_effect=self.github.gh_json)
        for changed in (
            {"headRefOid": "changed"},
            {"state": "CLOSED"},
            {"headRefName": "agent/10"},
            {"baseRefName": "other"},
            {"isDraft": True},
            {"labels": [{"name": "factory-approved"}, {"name": "factory-held"}]},
            {"labels": []},
            {"reviewDecision": "CHANGES_REQUESTED"},
        ):
            with self.subTest(changed=changed):
                def github(args, changed=changed):
                    result = original(args)
                    return {**result, **changed} if args[:2] == ["pr", "view"] else result

                with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github):
                    self.assertFalse(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True))
                self.assertEqual(self.events("conflict-requeue"), [])
                self.assertEqual(self.events("escalate"), [])
                self.assertEqual(self.github.head(), self.approved_head)
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual((wt / "shared.txt").read_text(), "retained dirty file\n")

    def test_detached_conflict_probe_still_enforces_round_limit(self):
        wt = dispatch.ensure_worktree(9)
        (wt / "shared.txt").write_text("retained dirty file\n")
        for round_number in range(1, self.cfg.review_rounds + 1):
            dispatch.record("conflict-requeue", ticket=9, pr=102,
                            round=round_number, files=["shared.txt"])
        with self.patched():
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True))
        [event] = self.events("escalate")
        self.assertEqual(event["code"], "refresh_conflict")
        self.assertIn("after 3 conflict-resolution round(s)", event["reason"])
        self.assertEqual(len(self.events("conflict-requeue")), self.cfg.review_rounds)
        self.assertEqual((wt / "shared.txt").read_text(), "retained dirty file\n")
        self.assertEqual(self.github.head(), self.approved_head)

    def test_conflict_probe_defers_when_remote_ticket_branch_disappears(self):
        wt = dispatch.ensure_worktree(9)
        fixture.git(self.origin, "update-ref", "-d", "refs/heads/agent/9")
        with self.patched():
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True))
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(fixture.git(wt, "rev-parse", "HEAD"), self.approved_head)

    def test_conflict_probe_escalation_points_to_surviving_ticket_worktree(self):
        wt = dispatch.ensure_worktree(9)
        (wt / "shared.txt").write_text("retained dirty file\n")
        self.cfg.protected_paths = ["shared.txt"]
        with self.patched():
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True))
        [event] = self.events("escalate")
        self.assertEqual(event["code"], "refresh_conflict")
        self.assertIn(str(wt), event["reason"])
        self.assertIn(self.approved_head, event["reason"])
        self.assertNotIn("conflict-9-", event["reason"])
        self.assertEqual((wt / "shared.txt").read_text(), "retained dirty file\n")
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(list(dispatch.FACTORY.glob("conflict-9-*")), [])
        self.assertNotIn("conflict-9-", fixture.git(self.root, "worktree", "list", "--porcelain"))
