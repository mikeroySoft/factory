"""Owning-host recovery of escalations whose public marker was lost."""
import subprocess
from datetime import UTC, datetime, timedelta
from unittest import TestCase, mock

from tests.test_host_claims import HostClaimRaceTest


class DeadClaimRequeueTest(TestCase):
    setUp = HostClaimRaceTest.setUp
    dispatcher = HostClaimRaceTest.dispatcher
    launch = HostClaimRaceTest.launch

    def prepare(self):
        module = self.dispatcher("tank")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="dead")
        self.github.open_prs = [{"number": 954}]
        record = module.record
        self.enterContext(mock.patch.object(
            module, "record", side_effect=lambda event, **fields:
            record(event, **({"execution_id": "dead"} | fields))
        ))
        # Model failed cleanup too: the dead elected claim remains on GitHub.
        with mock.patch.object(module, "unclaim"), mock.patch.object(
            module, "escalation_packet", return_value=(module.FACTORY / "packet.md", 1)
        ), mock.patch.object(module, "run", return_value=subprocess.CompletedProcess(
            [], 1, "", "GraphQL: API rate limit already exceeded"
        )):
            module.escalate(7, "review failed", None, code="gh_failed")
        module._ESCALATED.clear()
        return module, nonce

    def test_failed_escalation_marker_retries_until_claimable(self):
        module, nonce = self.prepare()
        original = module.gh_json
        attempts = []

        def post(args):
            if "POST" in args:
                attempts.append(args)
                if len(attempts) == 1:
                    raise subprocess.CalledProcessError(1, args, stderr="rate limit")
            return original(args)

        with mock.patch.object(module, "gh_json", side_effect=post):
            self.assertEqual(module.frontier()[0].get("held"), "open PR")
            self.assertNotIn("held", module.frontier()[0])
            self.assertNotIn("held", module.frontier()[0])
        self.assertEqual(len(attempts), 2)
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))

    def test_owner_generation_supersedes_only_local_dead_claim(self):
        module, _ = self.prepare()
        module.record("generation", ticket=7, generation=1, intent="resume",
                      cause="owner_requeue", source="requeue_agent")
        claims = module.host_claims(7)
        with mock.patch.object(module, "gh_json", side_effect=AssertionError("no PR read needed")):
            self.assertIsNone(module.host_claim_hold(7, self.github.issue, claims))

    def test_foreign_live_claim_still_holds(self):
        module, _ = self.prepare()
        module.record("generation", ticket=7, generation=1, intent="resume",
                      cause="owner_requeue", source="requeue_agent")
        self.github.add_claim("ultron", datetime.now(UTC))
        self.assertEqual(module.host_claim_hold(7, self.github.issue, module.host_claims(7)),
                         "host claim (ultron)")

    def test_repair_sweep_continues_after_ticket_read_failure(self):
        module, nonce = self.prepare()
        module.record("escalate", ticket=6, code="gh_failed", reason="earlier failure")
        original = module.host_claims
        failures = iter([
            subprocess.CalledProcessError(1, ["gh"], stderr="rate limit"),
            OSError("connection unavailable"),
            None,
        ])
        reads = []

        def read(n):
            reads.append(n)
            if n == 6:
                if failure := next(failures):
                    raise failure
                return []
            return original(n)

        with mock.patch.object(module, "host_claims", side_effect=read), mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ) as active:
            for _ in range(3):
                module.ticket_pass(1, False)
        self.assertEqual(reads, [6, 7] * 3)
        self.assertEqual(active.call_count, 3)
        markers = [row for row in self.github.comments
                   if row["body"].startswith(f"Factory requeue: nonce={nonce}")]
        self.assertEqual(len(markers), 1)
        self.assertNotIn("held", module.frontier()[0])

    def test_claim_read_failure_retains_escalation_recovery_evidence(self):
        module = self.dispatcher("tank")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        claim = module.host_claims(7)[0]
        nonce = claim["nonce"]
        module._HOST_CLAIMS[7] = module.HostClaim(7, claim)
        with module.lifecycle.scope(module.EVENTS, "ticket", ticket=7):
            module.record("claimed", ticket=7, claim_nonce=nonce)
            with mock.patch.object(
                module, "escalation_packet", return_value=(module.FACTORY / "packet.md", 1)
            ), mock.patch.object(module, "host_claims", side_effect=subprocess.CalledProcessError(
                1, ["gh"], stderr="rate limit"
            )), self.assertRaises(subprocess.CalledProcessError):
                module.escalate(7, "review failed", None, code="gh_failed")
        module._HOST_CLAIMS.clear()
        rows = module.lifecycle.read_events(module.EVENTS)
        escalations = [row for row in rows if row.get("event") == "escalate"]
        self.assertEqual([(row["code"], row.get("claim_nonce")) for row in escalations],
                         [("gh_failed", nonce)])
        self.assertIn(raw, self.github.comments)
        self.github.open_prs = [{"number": 954}]
        self.assertNotIn("held", module.frontier()[0])
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))

    def test_interrupted_claim_without_attempt_repairs_failed_escalation_post(self):
        module = self.dispatcher("tank")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        self.github.open_prs = [{"number": 954}]
        with mock.patch.object(module, "unclaim"), mock.patch.object(
            module, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "GraphQL: API rate limit already exceeded"
            )
        ):
            module.process_ticket(module.frontier()[0], 1, False)
        rows = module.lifecycle.read_events(module.EVENTS)
        self.assertFalse(any(row.get("event") == "claimed" for row in rows))
        module._ESCALATED.clear()
        self.assertNotIn("held", module.frontier()[0])
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))

    def test_owner_requeue_during_recovered_claim_read_supersedes_escalation(self):
        module = self.dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        original = module.host_claims

        def read(n):
            module.record("generation", ticket=n, generation=1, intent="resume",
                          cause="owner_requeue", source="requeue_agent")
            return original(n)

        with mock.patch.object(module, "host_claims", side_effect=read), mock.patch.object(
            module, "unclaim"
        ), mock.patch.object(module, "run", return_value=subprocess.CompletedProcess(
            [], 1, "", "rate limit"
        )):
            module.escalate(7, "review failed", None, code="gh_failed")
        claims = original(7)
        with mock.patch.object(module, "gh_json", side_effect=AssertionError("no PR read needed")):
            self.assertIsNone(module.host_claim_hold(7, self.github.issue, claims))

    def test_recovered_nonce_cannot_release_newer_completed_claim(self):
        module, _ = self.prepare()
        raw = self.github.add_claim("tank", datetime.now(UTC))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="new")
        module.record("approved", ticket=7, execution_id="new")
        with mock.patch.object(module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            self.assertEqual(module.frontier()[0].get("held"), "open PR")
        self.assertFalse(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                             for row in self.github.comments))

    def test_claim_read_failure_retains_legacy_execution_binding(self):
        module = self.dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = module.host_claims(7)[0]["nonce"]
        self.github.open_prs = [{"number": 954}]
        with module.lifecycle.scope(module.EVENTS, "ticket", ticket=7):
            module.record("claimed", ticket=7, claim_nonce=nonce)
            with mock.patch.object(module, "host_claims", side_effect=subprocess.CalledProcessError(
                1, ["gh"], stderr="rate limit"
            )), self.assertRaises(subprocess.CalledProcessError):
                module.escalate(7, "review failed", None, code="gh_failed")
        module._ESCALATED.clear()
        self.assertNotIn("held", module.frontier()[0])
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))
