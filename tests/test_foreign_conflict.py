"""Approved conflicts must not starve behind a foreign live host claim."""
from unittest import TestCase, mock

from factory import config, dispatch
from tests import test_refresh_conflict as fixture
from tests.gh_helpers import owner_state_json


class ForeignConflictTest(TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def test_lower_numbered_local_refresh_cannot_starve_foreign_conflict(self):
        from datetime import UTC, datetime

        fixture.git(self.origin, "branch", "agent/8", self.approved_head)
        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        now = datetime.now(UTC)
        claim = {"host": "ultron", "nonce": "live-ultron",
                 "created": now, "heartbeat": now}
        local = {**self.github.pr(), "number": 101, "headRefName": "agent/8",
                 "mergeable": "MERGEABLE"}
        original = owner_state_json(side_effect=self.github.gh_json)
        refresh = dispatch.refresh_pr_branch
        local_refreshes = []

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[0] == "api" and "POST" in args and args[1].endswith("/comments"):
                return {"id": 1}
            if args[:2] == ["pr", "list"]:
                return [local, {**self.github.pr(), "mergeable": "CONFLICTING"}]
            if args[:3] == ["pr", "view", "101"]:
                return local
            result = original(args)
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING"}
            return result

        def refresh_candidate(n, *args, **kwargs):
            if n == 8:
                local_refreshes.append(self.events("conflict-requeue"))
                return True
            return refresh(n, *args, **kwargs)

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", side_effect=lambda n: [claim] if n == 9 else []), \
                mock.patch.object(dispatch, "refresh_pr_branch", side_effect=refresh_candidate):
            dispatch.land_pass(False)

        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["round"]), (9, 102, 1))
        self.assertEqual(local_refreshes, [[event]])
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)

    def test_local_conflict_budget_ignores_other_journal_events(self):
        for event in ("attempt", "approved", "gate-requeue", "review"):
            dispatch.record(event, ticket=9, round=99)
        with self.patched():
            dispatch.refresh_pr_branch(9, 102, True, conflict_only=True)
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["round"], 1)
        self.assertEqual(self.events("escalate"), [])

    def test_comments_without_timeline_defer_foreign_conflict(self):
        from tests.test_conflict_history import conflict

        self.cfg.host_name = "tank"
        original = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[conflict(1, 3)]] if args[-1].endswith("/comments") else [[]]
            if args == ["api", "user"]:
                return {"login": "factory"}
            return original(args)

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github):
            dispatch.refresh_pr_branch(9, 102, True, conflict_only=True)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.github.head(), self.approved_head)

    def test_failed_probe_abort_still_requeues_and_preserves_retained_work(self):
        import subprocess

        wt = dispatch.ensure_worktree(9)
        (wt / "shared.txt").write_text("retained dirty edit\n")
        real_run = self.github.run

        def run(cmd, *args, **kwargs):
            if cmd == ["git", "merge", "--abort"]:
                failed = subprocess.CompletedProcess(cmd, 1, "", "abort failed")
                if kwargs.get("check", True):
                    failed.check_returncode()
                return failed
            return real_run(cmd, *args, **kwargs)

        with self.patched(), mock.patch.object(dispatch, "run", side_effect=run):
            dispatch.refresh_pr_branch(9, 102, True, conflict_only=True)
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["round"], event["files"]), (1, ["shared.txt"]))
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual((wt / "shared.txt").read_text(), "retained dirty edit\n")
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertNotIn("conflict-9-", fixture.git(self.root, "worktree", "list", "--porcelain"))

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
        dispatch.ensure_worktree(9)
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

    def foreign_land(self, *, during_refresh=None):
        from datetime import UTC, datetime

        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        self.github.issue_labels.add("host:ultron")
        now = datetime.now(UTC)
        claim = {"host": "ultron", "nonce": "live-ultron",
                 "created": now, "heartbeat": now}
        original = owner_state_json(side_effect=self.github.gh_json)
        published = []
        changed = {}

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[:2] == ["api", "repos/acme/widgets/issues/9/comments"]:
                published.append(args[-1])
                return {"id": 1}
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING"} for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING", **changed}
            return result

        def run(cmd, *args, **kwargs):
            result = self.github.run(cmd, *args, **kwargs)
            if cmd[:3] in (["git", "merge", "origin/main"],
                           ["git", "rebase", "origin/main"]) and during_refresh:
                during_refresh(changed)
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[claim]), \
                mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "sync_pass"):
            dispatch.land_pass(False)
        return published

    def test_foreign_conflict_without_upstream_requeues_rebase_not_merge(self):
        published = self.foreign_land()
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["verb"], "rebase")
        self.assertTrue(any("git rebase origin/main" in body for body in published))
        self.assertFalse(any("git merge origin/main" in body for body in published))

    def test_foreign_conflict_with_carried_upstream_requeues_merge(self):
        git = fixture.git
        upstream = self.tmp / "upstream"
        git(self.tmp, "clone", "-q", str(self.origin), str(upstream))
        git(upstream, "config", "user.email", "upstream@example.com")
        git(upstream, "config", "user.name", "Upstream")
        git(upstream, "reset", "--hard", git(upstream, "rev-list", "--max-parents=0", "HEAD"))
        (upstream / "upstream.txt").write_text("upstream feature\n")
        git(upstream, "add", "upstream.txt")
        git(upstream, "commit", "-qm", "upstream feature")
        git(self.root, "remote", "add", "upstream", str(upstream))
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "fetch", str(upstream), "main")
        git(self.origin, "merge", "--no-edit", "FETCH_HEAD")
        self.approved_head = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        with mock.patch.object(dispatch, "UPSTREAM", "upstream"):
            published = self.foreign_land()
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["verb"], "merge")
        self.assertTrue(any("git merge origin/main" in body for body in published))
        self.assertEqual(self.github.head(), self.approved_head)

    def test_foreign_conflict_with_upstream_already_in_main_requeues_rebase(self):
        fixture.git(self.root, "remote", "add", "upstream", str(self.origin))
        with mock.patch.object(dispatch, "UPSTREAM", "upstream"):
            self.foreign_land()
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["verb"], "rebase")

    def test_replacement_head_approved_during_probe_keeps_approval(self):
        git = fixture.git
        replacement = []

        def push(changed):
            git(self.origin, "checkout", "-q", "agent/9")
            (self.origin / "replacement.txt").write_text("owning host replacement\n")
            git(self.origin, "add", "replacement.txt")
            git(self.origin, "commit", "-qm", "replacement approved head")
            replacement.append(self.github.head())
            git(self.origin, "checkout", "-q", "main")

        published = self.foreign_land(during_refresh=push)
        self.assertNotEqual(replacement[0], self.approved_head)
        self.assertEqual(self.github.head(), replacement[0])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(published, [])

    def test_hold_applied_during_probe_keeps_approval_and_does_not_requeue(self):
        published = self.foreign_land(during_refresh=lambda changed: self.github.pr_labels.add("factory-held"))
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertIn("factory-held", self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(published, [])

    def test_draft_conversion_during_probe_keeps_approval_and_does_not_requeue(self):
        published = self.foreign_land(during_refresh=lambda changed: changed.update(isDraft=True))
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(published, [])

    def test_local_ref_namespace_cannot_block_remote_conflict_round(self):
        git = fixture.git
        git(self.root, "branch", "agent/9/wip")
        retained = git(self.root, "rev-parse", "agent/9/wip")
        self.foreign_land()
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["head"], event["files"]), (self.approved_head, ["shared.txt"]))
        self.assertEqual(git(self.root, "rev-parse", "agent/9/wip"), retained)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("escalate"), [])
        self.assertNotIn("conflict-9-", git(self.root, "worktree", "list", "--porcelain"))

    def test_unavailable_shared_conflict_history_defers_without_withdrawing_approval(self):
        import subprocess

        self.cfg.host_name = "tank"
        original = owner_state_json(side_effect=self.github.gh_json)
        for endpoint, response in (
            ("comments", {"bad": "page"}),
            ("timeline", [[None]]),
            ("timeline", subprocess.CalledProcessError(1, ["gh"], stderr="unavailable")),
        ):
            with self.subTest(endpoint=endpoint, response=response):
                def github(args, endpoint=endpoint, response=response):
                    if args[:3] == ["api", "--paginate", "--slurp"]:
                        if args[-1].endswith(f"/{endpoint}"):
                            if isinstance(response, Exception):
                                raise response
                            return response
                        return [[]]
                    return original(args)

                with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github):
                    self.assertIs(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True), False)
                self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                self.assertEqual(self.events("conflict-requeue"), [])
                self.assertEqual(self.events("escalate"), [])
                self.assertEqual(self.github.head(), self.approved_head)
                self.assertNotIn("conflict-9-", fixture.git(self.root, "worktree", "list", "--porcelain"))

    def test_failed_approval_withdrawal_cannot_publish_a_conflict_round(self):
        import subprocess

        original_run = self.github.run

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["gh", "pr", "edit"] and "--remove-label" in cmd:
                failed = subprocess.CompletedProcess(cmd, 1, "", "withdrawal failed")
                if kwargs.get("check", True):
                    failed.check_returncode()
                return failed
            return original_run(cmd, *args, **kwargs)

        with mock.patch.object(self.github, "run", side_effect=run):
            published = self.foreign_land()
        [event] = self.events("escalate")
        self.assertEqual(event["code"], "gh_failed")
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(published, [])
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.github.head(), self.approved_head)

    def test_remote_push_before_detached_refresh_defers_with_false_result(self):
        git = fixture.git
        original_run = self.github.run
        pushed = []

        def run(cmd, *args, **kwargs):
            if cmd == ["git", "fetch", "origin"] and kwargs.get("cwd").name == "probe":
                git(self.origin, "checkout", "-q", "agent/9")
                (self.origin / "replacement.txt").write_text("replacement before refresh\n")
                git(self.origin, "add", "replacement.txt")
                git(self.origin, "commit", "-qm", "replacement head")
                pushed.append(self.github.head())
                git(self.origin, "checkout", "-q", "main")
            return original_run(cmd, *args, **kwargs)

        with self.patched(), mock.patch.object(dispatch, "run", side_effect=run):
            self.assertIs(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True), False)
        self.assertEqual(self.github.head(), pushed[0])
        self.assertNotEqual(pushed[0], self.approved_head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])

    def test_clean_probe_local_ref_namespace_failure_does_not_withdraw_approval(self):
        git = fixture.git
        git(self.root, "branch", "agent/9/wip")
        retained = git(self.root, "rev-parse", "agent/9/wip")
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "reset", "--hard", "main")
        (self.origin / "feature.txt").write_text("clean remote feature\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "clean remote")
        head = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        with self.patched(), mock.patch.object(dispatch, "run_gate") as gate:
            self.assertIs(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True), False)
        self.assertEqual(self.github.head(), head)
        self.assertEqual(git(self.root, "rev-parse", "agent/9/wip"), retained)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        gate.assert_not_called()

    def test_direct_foreign_probe_returns_false_for_diagnostics_and_racing_veto(self):
        import subprocess

        for diagnostic, veto in ((True, False), (True, True), (False, True)):
            with self.subTest(diagnostic=diagnostic, veto=veto):
                fixture.RefreshConflictTest.setUp(self)
                original_run = self.github.run
                state = {"probed": False}

                def run(cmd, *args, diagnostic=diagnostic, original_run=original_run,
                        state=state, **kwargs):
                    if diagnostic and cmd[:3] == ["git", "diff", "--name-only"]:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    result = original_run(cmd, *args, **kwargs)
                    if cmd[:3] == ["git", "merge", "origin/main"]:
                        state["probed"] = True
                    return result

                def github(args, veto=veto, state=state):
                    result = self.github.gh_json(args)
                    if args[:2] == ["pr", "view"] and state["probed"] and veto:
                        return {**result, "isDraft": True}
                    return result

                with self.patched(), mock.patch.object(dispatch, "run", side_effect=run), \
                        mock.patch.object(dispatch, "gh_json", side_effect=github):
                    self.assertIs(dispatch.refresh_pr_branch(
                        n=9, pr=102, carries_upstream=True, conflict_only=True,
                    ), False)
                self.assertEqual(self.events("conflict-requeue"), [])
                self.assertEqual(self.github.head(), self.approved_head)
                if veto:
                    self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
                    self.assertEqual(self.events("escalate"), [])
                else:
                    self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
                    [event] = self.events("escalate")
                    self.assertEqual(event["code"], "refresh_conflict")
                    self.assertIn("no unmerged paths reported", event["reason"])

    def test_nonconflict_journal_rows_do_not_spend_conflict_rounds(self):
        for event in ("attempt", "approved", "gate-requeue", "review"):
            dispatch.record(event, ticket=9, round=99)
        self.foreign_land()
        [event] = self.events("conflict-requeue")
        self.assertEqual(event["round"], 1)
        self.assertEqual(self.events("escalate"), [])

    def test_foreign_conflict_diagnostics_distinguish_present_and_absent_checkout(self):
        for retained in (False, True):
            with self.subTest(retained=retained):
                fixture.RefreshConflictTest.setUp(self)
                if retained:
                    wt = dispatch.ensure_worktree(9)
                    (wt / "shared.txt").write_text("retained dirty work\n")
                self.cfg.protected_paths = ["shared.txt"]
                with self.patched():
                    self.assertIs(dispatch.refresh_pr_branch(9, 102, True, conflict_only=True), False)
                [event] = self.events("escalate")
                self.assertEqual(event["code"], "refresh_conflict")
                self.assertEqual(" (absent)" in event["reason"], not retained)
                self.assertEqual(self.github.head(), self.approved_head)
                if retained:
                    self.assertEqual((wt / "shared.txt").read_text(), "retained dirty work\n")

    def test_normal_conflict_history_failure_has_a_handoff_after_withdrawal(self):
        self.cfg.host_name = "tank"
        original = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return {"bad": "pages"}
            return original(args)

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[]):
            self.assertIs(dispatch.refresh_pr_branch(9, 102, False), False)
        [event] = self.events("escalate")
        self.assertEqual(event["code"], "refresh_conflict")
        self.assertIn("conflict history unavailable", event["reason"])
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_clean_probe_leaves_absent_checkout_resumable_after_remote_force_push(self):
        git = fixture.git
        self.cfg.host_name = "tank"
        self.github.issue_labels.add("host:ultron")
        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "reset", "--hard", "main")
        (self.origin / "feature.txt").write_text("original approved feature\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "original approved feature")
        head = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        wt = dispatch.FACTORY / "wt-9"
        self.assertFalse(wt.exists())
        self.assertEqual(git(self.root, "for-each-ref", "--format=%(refname)",
                             "refs/heads/agent/9"), "")

        with self.patched(), mock.patch.object(dispatch, "run_gate") as gate, \
                mock.patch.object(dispatch, "review") as review:
            self.assertIs(dispatch.refresh_pr_branch(9, 102, False, conflict_only=True), False)

        self.assertFalse(wt.exists())
        self.assertEqual(git(self.root, "for-each-ref", "--format=%(refname)",
                             "refs/heads/agent/9"), "")
        self.assertEqual(self.github.head(), head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("conflict-requeue"), [])
        self.assertEqual(self.events("escalate"), [])
        self.assertNotIn("conflict-9-", git(self.root, "worktree", "list", "--porcelain"))
        gate.assert_not_called()
        review.assert_not_called()

        git(self.origin, "checkout", "-q", "agent/9")
        git(self.origin, "reset", "--hard", "main")
        (self.origin / "replacement.txt").write_text("owning host replacement\n")
        git(self.origin, "add", "replacement.txt")
        git(self.origin, "commit", "-qm", "force-pushed replacement")
        replacement = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        self.assertNotEqual(replacement, head)
        self.cfg.host_name = "ultron"
        self.assertEqual(dispatch.ensure_worktree(9), wt)
        self.assertEqual(git(wt, "rev-parse", "HEAD"), replacement)
        self.assertEqual(git(wt, "branch", "--show-current"), "agent/9")
        self.assertEqual(self.events("escalate"), [])

    def test_foreign_merge_conflict_requeues_when_rebase_skips_shared_patch(self):
        import subprocess

        git = fixture.git
        git(self.origin, "reset", "--hard",
            git(self.origin, "rev-list", "--max-parents=0", "main"))
        (self.origin / "shared.txt").write_text("A\n")
        git(self.origin, "add", "shared.txt")
        git(self.origin, "commit", "-qm", "shared base A")
        git(self.origin, "checkout", "-B", "agent/9")
        (self.origin / "shared.txt").write_text("B\n")
        git(self.origin, "commit", "-qam", "PR changes A to B")
        (self.origin / "shared.txt").write_text("C\n")
        git(self.origin, "commit", "-qam", "PR changes B to C")
        self.approved_head = self.github.head()
        git(self.origin, "checkout", "-q", "main")
        (self.origin / "shared.txt").write_text("B\n")
        git(self.origin, "commit", "-qam", "main independently changes A to B")
        git(self.root, "fetch", "origin")

        proof = self.tmp / "history-proof"
        git(self.root, "worktree", "add", "--detach", str(proof), self.approved_head)
        try:
            merged = subprocess.run(
                ["git", "merge", "origin/main", "--no-commit", "--no-ff"],
                cwd=proof, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(merged.returncode, 0)
            self.assertEqual(git(proof, "diff", "--name-only", "--diff-filter=U"), "shared.txt")
            git(proof, "merge", "--abort")
            git(proof, "rebase", "origin/main")
            self.assertEqual((proof / "shared.txt").read_text(), "C\n")
        finally:
            git(self.root, "worktree", "remove", "--force", str(proof))

        with mock.patch.object(self.github, "run", wraps=self.github.run) as commands, \
                mock.patch.object(dispatch, "run_gate") as gate, \
                mock.patch.object(dispatch, "review") as review:
            published = self.foreign_land()

        [event] = self.events("conflict-requeue")
        self.assertEqual((event["head"], event["verb"], event["files"], event["round"]),
                         (self.approved_head, "rebase", ["shared.txt"], 1))
        self.assertTrue(any("Factory requeue: nonce=live-ultron" in body
                            and "git rebase origin/main" in body
                            and "shared.txt" in body for body in published))
        self.assertFalse(any(call.args[0][:2] == ["git", "push"]
                             for call in commands.call_args_list))
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate"), [])
        self.assertFalse(self.github.merged)
        self.assertFalse((dispatch.FACTORY / "wt-9").exists())
        self.assertNotIn("conflict-9-", git(self.root, "worktree", "list", "--porcelain"))
        gate.assert_not_called()
        review.assert_not_called()

    def test_equal_distinct_host_names_keep_conflict_on_owned_worktree(self):
        from datetime import UTC, datetime

        self.cfg.host_name = bytearray("tank", "ascii").decode()
        self.cfg.land_host = None
        host = bytearray("tank", "ascii").decode()
        self.assertEqual(host, self.cfg.host_name)
        self.assertIsNot(host, self.cfg.host_name)
        self.github.issue_labels.add(f"host:{host}")
        now = datetime.now(UTC)
        claim = {"id": 1000, "host": host, "nonce": "owned-tank",
                 "created": now, "heartbeat": now}
        original = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[0] == "api" and "POST" in args and args[1].endswith("/comments"):
                return {"id": 1}
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING"} for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[claim]):
            dispatch.land_pass(False)

        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["round"]), (9, 102, 1))
        wt = dispatch.FACTORY / "wt-9"
        self.assertTrue(wt.is_dir())
        self.assertEqual(fixture.git(wt, "branch", "--show-current"), "agent/9")
        self.assertEqual(fixture.git(wt, "rev-parse", "HEAD"), self.approved_head)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(self.github.assignees, [])
        self.assertNotIn(f"host:{host}", self.github.issue_labels)
        self.assertFalse(self.github.merged)

    def test_skipped_conflicting_initiative_does_not_block_later_foreign_round(self):
        from datetime import UTC, datetime

        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        now = datetime.now(UTC)
        claim = {"host": "ultron", "nonce": "live-ultron", "created": now, "heartbeat": now}
        initiative = {**self.github.pr(), "number": 101, "headRefName": "agent/8",
                      "mergeable": "CONFLICTING"}
        original = owner_state_json(side_effect=self.github.gh_json)

        def github(args):
            if args[:3] == ["api", "--paginate", "--slurp"]:
                return [[]]
            if args[0] == "api" and "POST" in args and args[1].endswith("/comments"):
                return {"id": 1}
            if args[:2] == ["pr", "list"]:
                return [initiative, {**self.github.pr(), "mergeable": "CONFLICTING"}]
            result = original(args)
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[claim]), \
                mock.patch.object(dispatch, "initiative_kind", side_effect=lambda n: n == 8):
            dispatch.land_pass(False)

        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["round"]), (9, 102, 1))
        self.assertEqual(self.events("escalate"), [])
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertFalse(self.github.merged)
