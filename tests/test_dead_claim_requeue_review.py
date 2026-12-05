"""Blocking review regressions for delayed dead-claim recovery."""
import subprocess
from unittest import TestCase, mock

from factory import handoff, manage
from tests import test_dead_claim_requeue as recovery


class DeadClaimReviewTest(TestCase):
    setUp = recovery.DeadClaimRequeueTest.setUp
    dispatcher = recovery.DeadClaimRequeueTest.dispatcher
    launch = recovery.DeadClaimRequeueTest.launch
    prepare = recovery.DeadClaimRequeueTest.prepare

    def decision(self, module, status="success"):
        module.record("human-decision", ticket=7, status=status, actor="owner",
                      proposal_id="owner-requeue", action={"name": "requeue_agent",
                                                          "args": {"number": 7, "intent": "resume"}})

    def test_manager_failure_does_not_revive_completed_escalations(self):
        module, _ = self.prepare()
        module.comment_receipt(7, "escalation", "https://github.com/local/claims/issues/7#issuecomment-99",
                               round=1)
        module.record("escalate", ticket=7, reason="manager_failed", round=1)
        module.record("escalate", ticket=8, reason="manager_failed", round=1)
        with mock.patch.object(module, "host_claims") as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
        reads.assert_not_called()

    def test_manager_failure_does_not_discard_original_pending_marker(self):
        module, _ = self.prepare()
        module.record("escalate", ticket=7, reason="manager_failed", round=1)
        with mock.patch.object(module, "host_claims", wraps=module.host_claims) as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
        reads.assert_called_once_with(7)
        self.assertTrue(any(row["body"].startswith("Factory requeue:") for row in self.github.comments))

    def test_guarded_owner_requeue_admits_draft_pr_despite_failed_marker_post(self):
        module, _ = self.prepare()
        self.github.open_prs[0]["isDraft"] = True
        self.decision(module)
        original = module.gh_json

        def limited_marker(args):
            if any(arg.startswith("body=Factory requeue:") for arg in args):
                raise subprocess.CalledProcessError(1, args, stderr="rate limit")
            return original(args)

        with mock.patch.object(module, "gh_json", side_effect=limited_marker):
            [issue] = module.frontier()
            self.assertNotIn("held", issue)
            module.process_ticket(issue, 1, False)
        self.assertEqual(self.launched, ["tank"])
        rows = module.lifecycle.read_events(module.EVENTS)
        opened = [row for row in rows if row.get("event") == "generation"]
        self.assertEqual([(row["source"], row["decision"]) for row in opened],
                         [("requeue_agent", "owner-requeue")])

    def test_labels_or_failed_decision_cannot_release_open_pr_hold(self):
        module, _ = self.prepare()
        for status in (None, "failure", "stale", "refused"):
            with self.subTest(status=status):
                if status:
                    self.decision(module, status)
                self.assertEqual(module.frontier(repair_markers=False)[0].get("held"), "open PR")
        self.assertFalse(any(row.get("event") == "generation"
                             for row in module.lifecycle.read_events(module.EVENTS)))

    def test_dry_run_with_guarded_requeue_never_writes_generation(self):
        module, _ = self.prepare()
        self.decision(module)
        before = module.EVENTS.read_bytes()
        comments = list(self.github.comments)
        module.ticket_pass(1, True)
        self.assertEqual(module.EVENTS.read_bytes(), before)
        self.assertEqual(self.github.comments, comments)
        self.assertEqual(self.launched, [])

    def test_delayed_repair_cannot_hide_human_actions_or_remove_terminal_handoff(self):
        module, _ = self.prepare()
        rows = module.lifecycle.read_events(module.EVENTS)
        escalation = next(row for row in rows if row.get("event") == "escalate")
        original = module.gh_json

        def with_url(args):
            result = original(args)
            if "POST" in args:
                return {**result, "html_url": (
                    f"https://github.com/local/claims/issues/7#issuecomment-{result['id']}"
                )}
            return result

        with mock.patch.object(module, "gh_json", side_effect=with_url):
            module.repair_claim_requeue(7, module.host_claims(7))
        rows = module.lifecycle.read_events(module.EVENTS)
        receipt = next(row for row in rows if row.get("event") == "comment")
        timeline = [{"event": "commented", "id": receipt["comment"],
                     "created_at": receipt["at"], "updated_at": receipt["at"]}]
        for activity in (None, {"event": "unassigned"},
                         {"event": "labeled", "label": {"name": "ready-for-human"}}):
            with self.subTest(activity=activity):
                items = ([{**activity, "created_at": escalation["at"],
                           "actor": {"login": "owner"}}] if activity else []) + timeline
                with mock.patch.object(manage.handoff, "timeline", return_value=items):
                    self.assertTrue(manage.human_activity(7, escalation, rows))
        module.cfg.manager = ["manager"]
        module.FACTORY.joinpath("packet.md").write_text("escalation evidence\n")
        self.assertIsNotNone(handoff.terminal(module.cfg, rows, escalation))

    def test_repair_receipt_uses_latest_escalation_round(self):
        module, _ = self.prepare()
        module.comment_receipt(7, "escalation",
                               "https://github.com/local/claims/issues/7#issuecomment-99", round=1)
        # The newer failure has no nonce binding; recovery still needs the older election evidence.
        module.record("escalate", ticket=7, reason="new failure", round=2,
                      execution_id="new-execution")
        original = module.gh_json

        def with_url(args):
            result = original(args)
            if "POST" in args:
                result["html_url"] = (
                    f"https://github.com/local/claims/issues/7#issuecomment-{result['id']}"
                )
            return result

        with mock.patch.object(module, "gh_json", side_effect=with_url), mock.patch.object(
            module, "host_claims", wraps=module.host_claims
        ) as reads, mock.patch.object(
            module, "active_tickets", return_value=list(range(module.MAX_ACTIVE))
        ):
            module.ticket_pass(1, False)
            module.ticket_pass(1, False)
        receipts = [row for row in module.lifecycle.read_events(module.EVENTS)
                    if row.get("event") == "comment" and row.get("repair")]
        self.assertEqual([row["round"] for row in receipts], [2])
        reads.assert_called_once_with(7)

    def test_real_pass_frontier_retries_marker_after_sweep_post_failure(self):
        module, nonce = self.prepare()
        original = module.gh_json
        attempts = []

        def limited_marker(args):
            if any(arg.startswith("body=Factory requeue:") for arg in args):
                attempts.append(args)
                if len(attempts) == 1:
                    raise subprocess.CalledProcessError(1, args, stderr="rate limit")
            return original(args)

        with mock.patch.object(module, "gh_json", side_effect=limited_marker):
            module.ticket_pass(1, False)
        self.assertEqual(self.launched, ["tank"])
        self.assertEqual(len(attempts), 2)
        self.assertTrue(any(row["body"].startswith(f"Factory requeue: nonce={nonce}")
                            for row in self.github.comments))
