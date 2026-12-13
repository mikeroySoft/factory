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
