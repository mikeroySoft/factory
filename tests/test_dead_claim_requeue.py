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

    def test_foreign_expired_escalation_is_never_repaired_or_superseded(self):
        for host in ("aardvark", "zulu"):
            with self.subTest(host=host):
                module = self.dispatcher(host)
                raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
                nonce = raw["body"].split("nonce=", 1)[1].split()[0]
                self.github.open_prs = [{"number": 954}]
                with mock.patch.object(module, "unclaim"), mock.patch.object(
                    module, "run", return_value=subprocess.CompletedProcess([], 1, "", "rate limit")
                ):
                    module.escalate(7, "review failed", None, code="gh_failed")
                module.record("generation", ticket=7, generation=1, intent="resume",
                              cause="owner_requeue", source="requeue_agent")
                self.assertEqual(module.frontier()[0].get("held"), "open PR")
                self.assertFalse(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                                     for row in self.github.comments))

    def test_noninterned_ticket_escalation_repairs_its_marker(self):
        module = self.dispatcher("tank")
        self.github.issue["number"] = int("1000")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        self.github.open_prs = [{"number": 954}]
        module.record("escalate", ticket=int("1000"), claim_nonce=nonce,
                      code="gh_failed", reason="review failed")
        self.assertNotIn("held", module.frontier()[0])
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))

    def test_legacy_escalation_cannot_release_a_different_execution(self):
        module = self.dispatcher("tank")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        self.github.open_prs = [{"number": 954}]
        module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="completed")
        module.record("approved", ticket=7, execution_id="completed")
        module.record("claimed", ticket=7, claim_nonce="other", execution_id="failed")
        module.record("escalate", ticket=7, execution_id="failed",
                      code="gh_failed", reason="different execution")
        self.assertEqual(module.frontier()[0].get("held"), "open PR")
        self.assertFalse(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                             for row in self.github.comments))

    def test_only_a_later_guarded_owner_generation_releases_the_hold(self):
        module, _ = self.prepare()
        rows = module.lifecycle.read_events(module.EVENTS)
        for source, position in (("label", "after"), ("requeue_agent", "before")):
            with self.subTest(source=source, position=position):
                opened = {"event": "generation", "ticket": 7, "generation": 1,
                          "intent": "resume", "cause": "owner_requeue", "source": source}
                history = [opened, *rows] if position == "before" else [*rows, opened]
                with mock.patch.object(module.lifecycle, "read_events", return_value=history):
                    self.assertEqual(module.frontier(repair_markers=False)[0].get("held"), "open PR")

    def test_dry_run_never_posts_pending_markers_with_or_without_capacity(self):
        module, _ = self.prepare()
        comments = list(self.github.comments)
        for active in (list(range(module.MAX_ACTIVE)), []):
            with self.subTest(active=active), mock.patch.object(
                module, "active_tickets", return_value=active
            ):
                module.ticket_pass(1, True)
                self.assertEqual(self.github.comments, comments)

    def test_legacy_escalation_with_lower_nonce_and_execution_stays_held(self):
        module = self.dispatcher("tank")
        raw = self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        nonce = raw["body"].split("nonce=", 1)[1].split()[0]
        self.github.open_prs = [{"number": 954}]
        module.record("claimed", ticket=7, claim_nonce=nonce, execution_id="z-completed")
        module.record("approved", ticket=7, execution_id="z-completed")
        module.record("claimed", ticket=7, claim_nonce="000", execution_id="a-failed")
        module.record("escalate", ticket=7, execution_id="a-failed",
                      code="gh_failed", reason="different execution")
        self.assertEqual(module.frontier()[0].get("held"), "open PR")
        self.assertFalse(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                             for row in self.github.comments))

    def test_foreign_claim_holds_even_with_nonce_bound_local_recovery_evidence(self):
        module, nonce = self.prepare()
        module.record("generation", ticket=7, generation=1, intent="resume",
                      cause="owner_requeue", source="requeue_agent")
        for host in ("aardvark", "zulu"):
            with self.subTest(host=host):
                module.cfg.host_name = host
                self.assertEqual(module.frontier()[0].get("held"), "open PR")
                self.assertFalse(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                                     for row in self.github.comments))

    def test_sweep_reads_only_unresolved_latest_escalations(self):
        module, _ = self.prepare()
        for n in range(100, 200):
            module.record("escalate", ticket=n, reason="historical escalation")
            module.comment_receipt(
                n, "escalation", f"https://github.com/local/claims/issues/{n}#issuecomment-{n}"
            )
        # A receipt before the latest escalation cannot retire that escalation.
        module.record("escalate", ticket=6, reason="old escalation")
        module.comment_receipt(6, "escalation", "https://github.com/local/claims/issues/6#issuecomment-6")
        module.record("escalate", ticket=6, reason="new escalation")
        # Neither an unrelated comment nor a failed POST is a completion receipt.
        module.record("escalate", ticket=8, reason="pending escalation")
        module.comment_receipt(8, "manager", "https://github.com/local/claims/issues/8#issuecomment-8")
        module.comment_receipt(8, "escalation", "")
        with mock.patch.object(module, "host_claims", return_value=[]) as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
        self.assertEqual(reads.call_args_list, [mock.call(n) for n in (6, 7, 8) * 2])

    def test_successful_repair_receipt_retires_sweep_candidate_after_retry(self):
        module, nonce = self.prepare()
        original = module.gh_json
        attempts = []

        def post(args):
            if "POST" not in args:
                return original(args)
            attempts.append(args)
            if len(attempts) == 1:
                raise subprocess.CalledProcessError(1, args, stderr="rate limit")
            result = original(args)
            return {**result, "html_url": (
                f"https://github.com/local/claims/issues/7#issuecomment-{result['id']}"
            )}

        with mock.patch.object(module, "gh_json", side_effect=post), mock.patch.object(
            module, "host_claims", wraps=module.host_claims
        ) as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            self.assertFalse(any(row.get("event") == "comment"
                                 for row in module.lifecycle.read_events(module.EVENTS)))
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
            self.assertEqual(reads.call_args_list, [mock.call(7), mock.call(7)])
        self.assertEqual(len(attempts), 2)
        receipts = [row for row in module.lifecycle.read_events(module.EVENTS)
                    if row.get("event") == "comment"]
        self.assertEqual([(row["ticket"], row["kind"], row["round"]) for row in receipts],
                         [(7, "escalation", 1)])
        self.assertEqual(receipts[0]["url"], (
            f"https://github.com/local/claims/issues/7#issuecomment-{receipts[0]['comment']}"
        ))
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))
        self.assertNotIn("held", module.frontier()[0])

    def test_successful_escalation_post_needs_no_repair_sweep_read(self):
        module = self.dispatcher("tank")
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        with mock.patch.object(module, "unclaim"), mock.patch.object(
            module, "escalation_packet", return_value=(module.FACTORY / "packet.md", 1)
        ), mock.patch.object(module, "run", return_value=subprocess.CompletedProcess(
            [], 0, "https://github.com/local/claims/issues/7#issuecomment-2\n", ""
        )):
            module.escalate(7, "review failed", None, code="gh_failed")
        with mock.patch.object(module, "host_claims") as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
        reads.assert_not_called()

    def test_repair_receipt_never_supplies_the_human_takeover_boundary(self):
        from factory import manage

        module, _ = self.prepare()
        original = module.gh_json

        def post(args):
            result = original(args)
            if "POST" in args:
                result["html_url"] = (
                    f"https://github.com/local/claims/issues/7#issuecomment-{result['id']}"
                )
            return result

        with mock.patch.object(module, "gh_json", side_effect=post):
            module.frontier()
        rows = module.lifecycle.read_events(module.EVENTS)
        escalation = next(row for row in rows if row.get("event") == "escalate")
        receipt = next(row for row in rows if row.get("event") == "comment")
        at = datetime.fromisoformat(escalation["at"])
        repair = {"event": "commented", "id": receipt["comment"],
                  "created_at": (at + timedelta(seconds=2)).isoformat()}
        interventions = [
            {"event": "unassigned"},
            {"event": "unlabeled", "label": {"name": module.LABEL_AGENT}},
            {"event": "labeled", "label": {"name": module.LABEL_HUMAN}},
        ]
        for intervention in interventions:
            timeline = [{**intervention, "created_at": (at + timedelta(seconds=1)).isoformat()},
                        repair]
            with self.subTest(intervention=intervention), mock.patch.object(
                manage, "dispatch", module
            ), mock.patch.object(manage.handoff, "timeline", return_value=timeline):
                self.assertTrue(manage.human_activity(7, escalation, rows))

    def test_guarded_owner_release_is_observed_before_the_frontier_hold_without_manager(self):
        module, _ = self.prepare()
        module.cfg.manager = None
        original = module.gh_json

        def unavailable(args):
            if "POST" in args:
                raise subprocess.CalledProcessError(1, args, stderr="rate limit")
            return original(args)

        decision = {"ticket": 7, "actor": "owner", "proposal_id": "release-7",
                    "action": {"name": "requeue_agent", "args": {"number": 7, "intent": "resume"}}}
        module.record("human-decision", status="failure", **decision)
        with mock.patch.object(module, "gh_json", side_effect=unavailable):
            self.assertEqual(module.frontier()[0].get("held"), "open PR")
            module.record("human-decision", status="success", **decision)
            self.assertNotIn("held", module.frontier()[0])
            self.assertNotIn("held", module.frontier()[0])
            generations = [row for row in module.lifecycle.read_events(module.EVENTS)
                           if row.get("event") == "generation" and row.get("source") == "requeue_agent"]
            self.assertEqual(len(generations), 1)
            self.assertEqual(generations[0]["decision"], "release-7")
            self.github.add_claim("ultron", datetime.now(UTC))
            self.assertEqual(module.frontier()[0].get("held"), "host claim (ultron)")

    def test_manager_failure_diagnostics_do_not_reopen_or_create_sweep_candidates(self):
        module, _ = self.prepare()
        module.comment_receipt(7, "escalation", "https://github.com/local/claims/issues/7#issuecomment-2")
        module.record("escalate", ticket=7, code="manager_failed", reason="manager_failed")
        module.record("escalate", ticket=8, code="manager_failed", reason="manager_failed")
        module.record("escalate", ticket=9, code="gh_failed", reason="pending escalation")
        module.record("escalate", ticket=9, code="manager_failed", reason="manager_failed")
        with mock.patch.object(module, "host_claims", return_value=[]) as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
        self.assertEqual(reads.call_args_list, [mock.call(9), mock.call(9)])

    def test_frontier_initiative_never_repairs_or_reads_claims(self):
        module, _ = self.prepare()
        self.github.issue["labels"].append({"name": module.config.LABEL_INITIATIVE})
        before = list(self.github.comments)
        with mock.patch.object(module, "host_claims", wraps=module.host_claims) as reads:
            self.assertEqual(module.frontier()[0].get("held"), "initiative record")
        self.assertEqual(self.github.comments, before)
        reads.assert_not_called()

    def test_capacity_sweep_never_repairs_a_fresh_initiative(self):
        module, _ = self.prepare()
        self.github.issue["labels"].append({"name": module.config.LABEL_INITIATIVE})
        before = list(self.github.comments)
        with mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
        self.assertEqual(self.github.comments, before)

    def test_stale_frontier_cannot_bypass_fresh_initiative_repair_guard(self):
        module, _ = self.prepare()
        original = module.gh_json
        before = list(self.github.comments)

        def fresh_kind(args):
            result = original(args)
            if args[:2] == ["issue", "view"]:
                result["labels"].append({"name": module.config.LABEL_INITIATIVE})
            return result

        with mock.patch.object(module, "gh_json", side_effect=fresh_kind):
            module.frontier()
        self.assertEqual(self.github.comments, before)
