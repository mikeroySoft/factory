"""A confirmed requeue can publish the current election even without a host pin."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import actions, config, decisions, generation


class RequeueElectionPublishTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = config.Config(Path(tmp), "acme/widgets", host_name="ultron", claim_ttl="30m")
        self.actor = "Factory"
        self.issue = {
            "number": 7, "title": "Resume work", "body": "", "state": "OPEN",
            "labels": [{"name": config.LABEL_HUMAN}], "assignees": [{"login": "factory"}],
            "updatedAt": "2025-01-01T00:00:00Z", "url": "https://github.com/acme/widgets/issues/7",
        }
        self.comments = "[[]]"
        self.comments_status = 0
        self.commands = []
        self.enterContext(mock.patch.object(decisions, "_run", side_effect=self.transport))

    def transport(self, argv, **_kwargs):
        if argv[:2] == ["gh", "api"]:
            if "user" in argv:
                return subprocess.CompletedProcess(argv, 0, self.actor, "")
            if "repos/acme/widgets/issues/7/events" in argv:
                return subprocess.CompletedProcess(argv, 0, "[]", "")
            if "repos/acme/widgets/issues/7/comments" in argv and "--slurp" in argv:
                return subprocess.CompletedProcess(argv, self.comments_status, self.comments, "")
        if argv[:3] == ["gh", "issue", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.issue), "")
        if argv[:3] in (["gh", "issue", "comment"], ["gh", "issue", "edit"]):
            self.commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    @staticmethod
    def claim(comment_id, host, nonce, time, author="factory"):
        at = f"2025-01-01T{time}:00Z"
        return {"id": comment_id, "created_at": at, "user": {"login": author},
                "body": f"Factory claim: host={host} nonce={nonce} at={at}"}

    def prepare(self, **args):
        return actions.prepare(self.cfg, "requeue_agent", {"number": 7, **args}, caller="mcp")

    def confirm(self, **args):
        preview = self.prepare(**args)
        receipt = decisions.apply(self.cfg, preview["proposal_id"], preview["confirmation"])
        self.assertEqual(receipt["status"], "success", receipt)
        return preview["proposal_id"]

    def test_multiple_assignees_cannot_bind_a_single_claim(self):
        self.comments = json.dumps([[self.claim(1, "ultron", "nonce", "00:00")]])
        self.assertIsNone(decisions._requeue_election(self.cfg, 7, ["factory", "other"], 1e30))

    def test_only_resume_intent_reads_the_election(self):
        resume_parts = ["res", "ume"]
        for intent in ("".join(resume_parts), "fresh", "zzz"):
            with self.subTest(intent=intent), \
                    mock.patch.object(decisions, "_requeue_election", return_value=None) as election:
                decisions.prepare(
                    self.cfg, [{"op": "issue", "number": 7, "add": [config.LABEL_AGENT]}],
                    action={"name": "requeue_agent", "args": {"intent": intent}},
                )
                self.assertEqual(election.call_count, int(intent == "resume"))

    def test_same_account_without_pin_publishes_only_the_elected_nonce_before_release(self):
        self.comments = json.dumps([
            [self.claim(1, "tank", "previous", "00:00")],
            [self.claim(2, "ultron", "elected", "01:00"),
             self.claim(3, "zeta", "lost-election", "01:15"),
             self.claim(4, "tank", "forged", "02:00", author="outsider")],
        ])
        decision = self.confirm(comment="Verify-only: resume the existing branch.")
        publication, instructions, release = self.commands
        self.assertEqual(publication[:3], ["gh", "issue", "comment"])
        body = publication[publication.index("--body") + 1]
        self.assertTrue(body.startswith(generation.SHARED_PREFIX), body)
        self.assertEqual(json.loads(body.removeprefix(generation.SHARED_PREFIX)), {
            "repository": self.cfg.repo, "ticket": 7, "actor": self.actor,
            "decision": decision, "intent": "resume", "election": "elected",
        })
        self.assertIn("Verify-only: resume the existing branch.", instructions)
        self.assertIn(config.LABEL_AGENT, release)
        self.assertEqual(release[release.index("--remove-assignee") + 1], self.actor)

    def test_requeue_by_a_different_actor_binds_the_remaining_assignees_claim(self):
        self.actor = "maintainer"
        self.issue["assignees"].append({"login": self.actor})
        self.comments = json.dumps([[self.claim(1, "ultron", "factory-election", "00:00"),
                                     self.claim(2, "zeta", "maintainer-claim", "01:00", self.actor)]])
        self.confirm()
        publication, release = self.commands
        body = publication[publication.index("--body") + 1]
        self.assertEqual(json.loads(body.removeprefix(generation.SHARED_PREFIX))["election"], "factory-election")
        self.assertEqual(release[release.index("--remove-assignee") + 1], self.actor)

    def test_pinned_or_differently_assigned_requeues_still_publish_without_a_claim(self):
        for pin, assignee in (("host:ultron", "factory"), (None, "machine")):
            with self.subTest(pin=pin, assignee=assignee):
                self.issue["labels"] = [{"name": config.LABEL_HUMAN}] + ([{"name": pin}] if pin else [])
                self.issue["assignees"] = [{"login": assignee}]
                self.commands.clear()
                decision = self.confirm(intent="fresh")
                publication, release = self.commands
                body = publication[publication.index("--body") + 1]
                self.assertTrue(body.startswith(generation.SHARED_PREFIX), body)
                self.assertEqual(json.loads(body.removeprefix(generation.SHARED_PREFIX)), {
                    "repository": self.cfg.repo, "ticket": 7, "actor": self.actor,
                    "decision": decision, "intent": "fresh",
                })
                self.assertIn(config.LABEL_AGENT, release)

    def test_same_account_without_pin_or_claim_does_not_publish_shared_intent(self):
        self.confirm()
        [release] = self.commands
        self.assertEqual(release[:3], ["gh", "issue", "edit"])
        self.assertIn(config.LABEL_AGENT, release)

    def test_unreadable_claim_evidence_refuses_release(self):
        for status, evidence in (
            (0, "not JSON"), (0, '{"message":"not a page"}'), (0, '[["not a row"]]'),
            (0, '[[{"body":{"not":"text"}}]]'), (1, "unavailable"),
        ):
            with self.subTest(status=status, evidence=evidence):
                self.comments_status = status
                self.comments = evidence
                with self.assertRaises(decisions.DecisionError) as raised:
                    self.prepare()
                self.assertEqual(raised.exception.code, "provider_unavailable")
                self.assertEqual(self.commands, [])
