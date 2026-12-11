"""Supported claiming-host recovery of dead assigned claims."""
import copy
import fcntl
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from factory import lifecycle
from tests import test_host_claims


class DeadClaimReleaseTest(unittest.TestCase):
    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def setup_claim(self, pr=False):
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        self.github.open_prs = [{"number": 960}] if pr else []
        module = self.dispatcher("tank")
        self.enterContext(mock.patch.object(module, "claim_processes_alive", return_value=False, create=True))
        return module

    def test_expired_assigned_release_journals_reason_without_strike(self):
        module = self.setup_claim()
        self.assertTrue(module.release_dead_claim(7, reason="owner exited after rate limit"))
        self.assertEqual(module.host_claims(7), [])
        self.assertEqual(self.github.issue["assignees"], [])
        events = lifecycle.read_events(module.EVENTS)
        release = next(row for row in events if row["event"] == "claim-released")
        self.assertEqual(release["reason"], "owner exited after rate limit")
        self.assertFalse(any(row["event"] == "escalate" for row in events))

    def test_released_open_pr_resumes_without_worker(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        issue = module.frontier()[0]
        self.assertNotIn("held", issue)
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as resume:
            module.process_ticket(copy.deepcopy(issue), 1, False)
        resume.assert_called_once_with(7, 960, True)
        self.assertEqual(self.launched, [])

    def test_live_lock_is_never_released(self):
        module = self.setup_claim()
        with module.ticket_lock(7).open("w") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
        self.assertEqual(len(module.host_claims(7)), 1)

    def test_live_process_is_never_released(self):
        module = self.setup_claim()
        with mock.patch.object(module, "claim_processes_alive", return_value=True):
            self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
        self.assertEqual(len(module.host_claims(7)), 1)

    def test_live_ttl_and_foreign_host_are_never_released(self):
        module = self.dispatcher("tank")
        for host, age in (("tank", 0), ("ultron", 3)):
            with self.subTest(host=host):
                self.github.comments.clear()
                self.github.add_claim(host, datetime.now(UTC) - timedelta(hours=age))
                self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
                self.assertEqual(len(module.host_claims(7)), 1)

    def test_process_probe_failure_refuses_release(self):
        module = self.setup_claim()
        with (
            mock.patch.object(module, "claim_processes_alive", side_effect=subprocess.CalledProcessError(1, "lsof")),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            module.release_dead_claim(7, reason="dead owner")
        self.assertEqual(len(module.host_claims(7)), 1)

    def test_process_probe_detects_command_and_cwd(self):
        from factory import dispatch

        with mock.patch.object(dispatch, "FACTORY", self.root, create=True):
            wt = str((self.root / "wt-7").resolve())
            for command, cwd, expected in (
                (f"worker {wt}/.factory-prompt.md", "", True),
                ("worker", f"p123\nn{wt}/child\n", True),
                ("worker", "p123\nn/elsewhere\n", False),
            ):
                with self.subTest(command=command, cwd=cwd):
                    replies = [subprocess.CompletedProcess([], 0, command, ""),
                               subprocess.CompletedProcess([], 0, cwd, "")]
                    with mock.patch.object(dispatch, "run", side_effect=replies):
                        self.assertEqual(dispatch.claim_processes_alive(7), expected)

    def test_successful_recovery_is_not_repeated_on_second_pass(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as resume:
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
            module.process_ticket(module.frontier()[0], 1, False)
        resume.assert_called_once_with(7, 960, True)
        self.assertEqual(self.launched, [])
        # Even after TTL expiry, normal open-PR admission must remain held.
        with mock.patch.object(module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(hours=3)
            self.assertEqual(module.frontier()[0]["held"], "open PR")

    def test_recovery_signals_admission_before_gate_and_review(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        admitted, reviewing, finish = (threading.Event() for _ in range(3))
        issue = module.frontier()[0]
        issue["_factory_admitted"] = admitted

        def refresh(*args):
            reviewing.set()
            self.assertTrue(finish.wait(5))
            return True

        with (
            mock.patch.object(module, "refresh_pr_branch", side_effect=refresh),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(module.process_ticket, issue, 1, False)
            try:
                self.assertTrue(reviewing.wait(5))
                self.assertTrue(admitted.is_set(), "next ticket blocked by recovery review")
                rows = lifecycle.read_events(module.EVENTS)
                claim = [row for row in rows if row["event"] == "claimed"][-1]
                self.assertEqual(claim["recovery_pr"], 960)
                self.assertEqual(claim["claim_nonce"], module.host_claims(7)[0]["nonce"])
            finally:
                finish.set()
            self.assertIsNone(future.result(timeout=5))

    def test_failed_recovery_can_retry_without_worker(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        with mock.patch.object(module, "refresh_pr_branch", side_effect=[False, True]) as resume:
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
        self.assertEqual(resume.call_count, 2)
        self.assertEqual(self.launched, [])

    def test_recovery_rework_uses_worker_instead_of_repeating_refresh(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))

        def rework(*args):
            module.unclaim(7, "--add-label", module.LABEL_AGENT)
            return False

        with mock.patch.object(module, "refresh_pr_branch", side_effect=rework) as resume:
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
        resume.assert_called_once_with(7, 960, True)
        self.assertEqual(self.launched, ["tank"])

    def test_successful_recovery_consumes_shared_receipt(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        with mock.patch.object(module, "refresh_pr_branch", return_value=True):
            module.process_ticket(module.frontier()[0], 1, False)
        module.delete_host_claim(7, module.host_claims(7)[0])
        self.assertEqual(module.host_claim_state(7), ([], ""))


class RecoverySchedulingTest(unittest.TestCase):
    setUp = DeadClaimReleaseTest.setUp
    dispatcher = DeadClaimReleaseTest.dispatcher
    launch = DeadClaimReleaseTest.launch
    setup_claim = DeadClaimReleaseTest.setup_claim

    def test_recovery_preserves_experiment_priority_and_admission_order(self):
        from factory import binding, schedule
        from tests.test_roadmap import initiative_body, issue

        module = self.setup_claim(pr=True)
        parent = issue(50, initiative_body("NOW #7"), labels=("initiative",))
        self.github.issue["body"] = binding.render(binding.from_issue(module.cfg, 50, parent))
        self.github.issue["labels"].append({"name": "experiment"})
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        candidate = module.frontier()[0]
        admission = module.record_direct_admission(candidate)
        candidate["_factory_admission_id"] = admission
        # A later admission claims first. Recovery must not reorder fairness.
        module.record("claimed", ticket=8, priority=None)
        observed = []

        def refresh(*args):
            rows = lifecycle.read_events(module.EVENTS)
            observed.append((
                [row for row in rows if row["event"] == "claimed"][-1],
                schedule.active_experiments(rows, set(module.active_tickets())),
                schedule.explicit_streak(rows),
            ))
            return True

        with mock.patch.object(module, "refresh_pr_branch", side_effect=refresh) as resume:
            self.assertIsNone(module.process_ticket(candidate, 1, False))
        resume.assert_called_once_with(7, 960, True)
        claim, experiments, streak = observed[0]
        self.assertEqual(
            {key: claim.get(key) for key in
             ("experiment", "priority", "priority_source", "admission_id")},
            {"experiment": True, "priority": "NOW",
             "priority_source": "NOW in initiative #50 Plan baseline", "admission_id": admission},
        )
        self.assertEqual(experiments, 1)
        self.assertEqual(streak, 0)
        self.assertEqual(self.launched, [])


class OwnHost1037ReleaseTest(unittest.TestCase):
    """#1037 / PR #1046: completed ownership still holds an expired open PR."""

    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def setUp(self):
        from tests import test_dead_claim_execution

        test_dead_claim_execution.DeadClaimExecutionTest.setUp(self)
        self.github.issue.update(number=1037, title="Expired own-host claim with open PR")
        self.github.open_prs = [{"number": 1046}]
        (self.module.FACTORY / "wt-1037").mkdir()
        self.execution = test_dead_claim_execution.DeadClaimExecutionTest.execution(
            self, ticket=1037,
        )
        self.execution.emit("exit", outcome="completed")

    def test_expired_own_host_open_pr_releases_and_resumes_1037(self):
        module = self.module
        self.assertEqual(module.frontier()[0]["held"], "open PR")
        module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        self.assertEqual(self.launched, [])
        self.assertEqual(len(module.host_claims(1037)), 1)

        self.assertTrue(module.release_dead_claim(1037, reason="completed owner is dead"))
        self.assertEqual(module.host_claims(1037), [])
        self.assertEqual(self.github.issue["assignees"], [])
        events = lifecycle.read_events(module.EVENTS)
        releases = [row for row in events if row["event"] == "claim-released"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["reason"], "completed owner is dead")
        self.assertTrue(releases[0]["interrupted"])
        self.assertFalse(any(row["event"] == "escalate" for row in events))

        issue = module.frontier()[0]
        self.assertNotIn("held", issue)
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as resume:
            self.assertIsNone(module.process_ticket(issue, 1, False))
            module.process_ticket(module.frontier()[0], 1, False)
        resume.assert_called_once_with(1037, 1046, True)
        self.assertEqual(self.launched, [])

    def test_live_execution_preserves_1037_claim_and_assignment(self):
        self.memory.procs[self.execution.process["pid"]] = self.execution.process
        comments = copy.deepcopy(self.github.comments)
        self.assertFalse(self.module.release_dead_claim(1037, reason="expired owner"))
        self.assertEqual(self.github.comments, comments)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertEqual(self.module.frontier()[0]["held"], "open PR")

    def test_live_lock_preserves_1037_claim_and_assignment(self):
        comments = copy.deepcopy(self.github.comments)
        with self.module.ticket_lock(1037).open("w") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(self.module.release_dead_claim(1037, reason="expired owner"))
        self.assertEqual(self.github.comments, comments)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
