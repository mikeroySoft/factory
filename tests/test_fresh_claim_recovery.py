"""Consumed fresh intent must not hide PR recovery or shared rework."""
import copy
import unittest
from unittest import mock

from factory import lifecycle
from tests import test_dead_claim_release, test_host_claims


class FreshClaimRecoveryTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch
    setup_claim = test_dead_claim_release.DeadClaimReleaseTest.setup_claim

    def test_consumed_fresh_generation_recovers_released_existing_pr(self):
        module = self.setup_claim(pr=True)
        module.record("generation", ticket=7, generation=1, intent="fresh")
        module.record("claimed", ticket=7, generation=1,
                      claim_nonce=module.host_claims(7)[0]["nonce"])
        module.record("pr-opened", ticket=7, pr=960)
        self.assertTrue(module.release_dead_claim(7, reason="fresh worker died after publishing"))
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as refresh:
            module.process_ticket(module.frontier()[0], 1, False)
        refresh.assert_called_once_with(7, 960, True)
        self.assertEqual(self.launched, [])
        claims = [row for row in lifecycle.read_events(module.EVENTS) if row["event"] == "claimed"]
        self.assertEqual((claims[-1]["generation"], claims[-1]["recovery_pr"]), (1, 960))

    def test_shared_transition_context_reaches_worker_on_another_host(self):
        for consumed in (False, True):
            with self.subTest(consumed=consumed):
                self.github.comments.clear()
                self.github.issue["assignees"] = []
                self.github.issue["labels"] = [{"name": "ready-for-agent"}]
                host = "consumed" if consumed else "pending"
                module = self.dispatcher(host)
                module.record("generation", ticket=7, generation=1, intent="fresh")
                if consumed:
                    module.record("claimed", ticket=7, generation=1)
                # Another host publishes deferred review/conflict instructions via unclaim.
                context = "## Reviewer findings\nResolve the refresh conflict without widening scope."
                self.github.json("tank", ["api", "repos/local/claims/issues/7/comments",
                                         "--method", "POST", "-f",
                                         f"body=Factory requeue: nonce=prior-owner\n{context}"])
                with (
                    mock.patch.object(module, "restart_worktree", return_value=module.FACTORY / "wt-7"),
                    mock.patch.object(module, "worker_round", wraps=module.worker_round) as worker,
                    mock.patch.object(module, "sync_staged", return_value=("staged gate", "a" * 40)) as staged,
                ):
                    module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
                staged.assert_not_called()
                self.assertEqual(worker.call_args.args[4], context)
                self.assertEqual(self.launched[-1], host)
