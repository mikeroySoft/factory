"""Approved conflicts must not starve behind a foreign live host claim."""
from unittest import mock

from factory import config, dispatch
from tests import test_refresh_conflict as fixture


class ForeignConflictTest(fixture.RefreshConflictTest):
    def test_foreign_approved_conflict_requeues_in_one_land_pass(self):
        self.cfg.host_name = "tank"
        self.cfg.land_host = None
        self.github.issue_labels.add("host:ultron")
        original = self.github.gh_json

        def github(args):
            result = original(args)
            if args[:2] == ["pr", "list"]:
                return [{**pr, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"} for pr in result]
            if args[:2] == ["pr", "view"]:
                return {**result, "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
            return result

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=github), \
                mock.patch.object(dispatch, "host_claims", return_value=[{"host": "ultron"}]), \
                mock.patch.object(dispatch, "elected_host_claim", side_effect=lambda claims: claims[0]):
            dispatch.land_pass(False)
        [event] = self.events("conflict-requeue")
        self.assertEqual((event["ticket"], event["pr"], event["files"], event["round"]),
                         (9, 102, ["shared.txt"], 1))
        self.assertFalse(self.github.merged)
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate"), [])
