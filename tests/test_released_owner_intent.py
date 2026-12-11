"""Owner intent survives removal of the last claiming-host label."""
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import generation, lifecycle
from tests import test_host_claims


class ReleasedOwnerIntentTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_authenticated_fresh_requeue_survives_actual_dead_claim_release(self):
        self.github.add_claim("ultron", datetime.now(UTC) - timedelta(hours=3))
        module = self.dispatcher("ultron")
        module.record("escalate", ticket=7, code="gate_failed", reason="old attempt")
        decision = {
            "repository": module.REPO, "ticket": 7, "actor": "alice",
            "intent": "fresh", "decision": "a" * 32,
        }
        comment = {
            "id": 100, "body": generation.SHARED_PREFIX + json.dumps(decision),
            "user": {"login": "alice"}, "author_association": "OWNER",
        }
        self.github.comments.append(comment)
        timeline = [
            {**comment, "event": "commented"},
            {"event": "labeled", "label": {"name": "ready-for-agent"},
             "actor": {"login": "alice"}},
        ]
        provider = module.gh_json

        def read(args):
            if any(arg.endswith("/timeline") for arg in args):
                return [timeline]
            return provider(args)

        with mock.patch.object(module, "gh_json", side_effect=read), \
                mock.patch.object(module, "claim_processes_alive", return_value=False):
            self.assertTrue(module.release_dead_claim(7, reason="owner process exited"))
            self.assertEqual(module.host_claims(7), [])
            self.assertNotIn({"name": "host:ultron"}, self.github.issue["labels"])
            self.assertEqual(self.github.issue["assignees"], [])
            self.assertTrue(module.observe_owner_requeue(7, self.github.issue))
            self.assertTrue(module.observe_owner_requeue(7, self.github.issue))
        rows = [row for row in lifecycle.read_events(module.EVENTS)
                if row.get("event") == "generation"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["intent"], rows[0].get("decision")),
                         ("fresh", decision["decision"]))
