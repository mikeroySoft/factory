"""#1221: admission must not reuse assignees from pass-wide discovery."""
from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from factory import config, dispatch


class AdmissionAssigneesTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root, "acme/widgets", signoff=False)
        self.enterContext(patch.multiple(dispatch, create=True, cfg=self.cfg, REPO=self.cfg.repo))
        self.issue = {
            "number": 7, "title": "ready ticket", "labels": [{"name": config.LABEL_AGENT}],
            "assignees": [{"login": "alice"}], "createdAt": "2026-01-01T00:00:00Z",
            "body": "", "updatedAt": "v1",
        }
        self.lists = []
        self.enterContext(patch.object(dispatch, "gh_json", side_effect=self.github))
        self.enterContext(patch.object(dispatch, "open_blockers", return_value=[]))
        self.enterContext(patch.object(dispatch, "host_claim_login", return_value="bot"))
        self.enterContext(patch.object(dispatch, "_open_ticket_prs", return_value=[]))

    def github(self, args):
        fields = args[args.index("--json") + 1].split(",")
        row = copy.deepcopy({key: self.issue[key] for key in fields})
        if args[:2] == ["issue", "list"]:
            self.lists.append(row)
            return [row]
        self.assertEqual(args[:3], ["issue", "view", "7"])
        return row

    def claim(self):
        old = datetime.now(UTC) - timedelta(seconds=self.cfg.claim_ttl_seconds + 60)
        return {"host": "ultron", "heartbeat": old, "created": old, "id": 1,
                "nonce": "expired", "requeue": "owner requeued"}

    def test_unassigned_after_discovery_is_admitted_on_refresh(self):
        for host, claims in ((None, []), ("tank", []), ("tank", [self.claim()])):
            with self.subTest(host=host, claims=bool(claims)), \
                    patch.object(self.cfg, "host_name", host), \
                    patch.object(dispatch, "host_claims", return_value=claims), \
                    dispatch.issue_list_session():
                self.lists.clear()
                self.issue["assignees"] = [{"login": "alice"}]
                self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
                self.issue["assignees"] = []
                refreshed = dispatch.frontier()[0]
                self.assertEqual(len(self.lists), 1)
                self.assertEqual(self.lists[0]["assignees"], [{"login": "alice"}])
                self.assertNotIn("held", refreshed)
                self.assertEqual(refreshed["assignees"], [])

    def test_genuinely_assigned_issue_stays_held(self):
        for host, claims in ((None, []), ("tank", []), ("tank", [self.claim()])):
            with self.subTest(host=host, claims=bool(claims)), \
                    patch.object(self.cfg, "host_name", host), \
                    patch.object(dispatch, "host_claims", return_value=claims), \
                    dispatch.issue_list_session():
                self.lists.clear()
                self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
                self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
                self.assertEqual(len(self.lists), 1)

    def test_assignment_after_discovery_is_held_on_refresh(self):
        with dispatch.issue_list_session():
            self.issue["assignees"] = []
            self.assertNotIn("held", dispatch.frontier()[0])
            self.issue["assignees"] = [{"login": "alice"}]
            self.assertEqual(dispatch.frontier()[0]["held"], "assigned")
            self.assertEqual(len(self.lists), 1)
