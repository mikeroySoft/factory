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


class DeadClaimReleaseRegressionTest(unittest.TestCase):
    setUp = DeadClaimReleaseTest.setUp
    dispatcher = DeadClaimReleaseTest.dispatcher
    launch = DeadClaimReleaseTest.launch
    setup_claim = DeadClaimReleaseTest.setup_claim

    def test_missing_host_and_blank_reason_leave_ownership_unchanged(self):
        module = self.setup_claim()
        for host, reason in (("", "dead owner"), ("tank", ""), ("tank", " \n\t")):
            with self.subTest(host=host, reason=reason):
                module.cfg.host_name = host
                before = copy.deepcopy((self.github.comments, self.github.issue))
                with self.assertRaises(ValueError):
                    module.release_dead_claim(7, reason=reason)
                self.assertEqual((self.github.comments, self.github.issue), before)

    def test_absent_claim_refuses_without_mutating_assignment(self):
        module = self.dispatcher("tank")
        self.github.issue["assignees"] = [{"login": "@me"}]
        before = copy.deepcopy((self.github.comments, self.github.issue))
        self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
        self.assertEqual((self.github.comments, self.github.issue), before)
        self.assertFalse(any(row["event"] == "claim-released"
                             for row in lifecycle.read_events(module.EVENTS)))

    def test_retained_foreign_claim_refuses_in_either_election_order(self):
        module = self.dispatcher("tank")
        with (
            mock.patch.object(module, "claim_processes_alive", return_value=False),
            mock.patch.object(module, "claim_executions_alive", return_value=False),
        ):
            for hosts in (("tank", "alpha"), ("tank", "ultron"), ("ultron", "tank")):
                with self.subTest(hosts=hosts):
                    self.github.comments.clear()
                    for index, host in enumerate(hosts):
                        self.github.add_claim(
                            host, datetime.now(UTC) - timedelta(hours=4 - index))
                    before = copy.deepcopy((self.github.comments, self.github.issue))
                    self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
                    self.assertEqual((self.github.comments, self.github.issue), before)

    def test_nonfactory_assignee_refuses_in_either_order(self):
        module = self.setup_claim()
        for comment in self.github.comments:
            comment["user"]["login"] = "m-bot"
        with mock.patch.object(module, "host_claim_login", return_value="m-bot"):
            for login in ("a-human", "z-human"):
                with self.subTest(login=login):
                    self.github.issue["assignees"] = [{"login": "m-bot"}, {"login": login}]
                    before = copy.deepcopy((self.github.comments, self.github.issue))
                    self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
                    self.assertEqual((self.github.comments, self.github.issue), before)

    def test_expired_late_heartbeat_invalidates_dead_process_proof(self):
        module = self.setup_claim()

        def heartbeat(*args, **kwargs):
            comment = self.github.comments[0]
            comment["body"] = comment["body"].split(" at=")[0] + (
                " at=" + (datetime.now(UTC) - timedelta(hours=2, minutes=30)).isoformat())
            return False

        with mock.patch.object(module, "claim_processes_alive", side_effect=heartbeat):
            self.assertFalse(module.release_dead_claim(7, reason="dead owner"))
        self.assertEqual(len(module.host_claims(7)), 1)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertFalse(any("Factory requeue:" in row["body"]
                             for row in self.github.comments))

    def test_cwd_probe_distinguishes_exact_worktree_from_sibling(self):
        module = self.dispatcher("tank")
        wt = str((module.FACTORY / "wt-7").resolve())
        for cwd, expected in ((wt, True), (wt + "0", False), (wt + "-old/child", False)):
            with self.subTest(cwd=cwd):
                replies = [subprocess.CompletedProcess([], 0, "worker\n", ""),
                           subprocess.CompletedProcess([], 0, f"p123\nn{cwd}\n", "")]
                with mock.patch.object(module, "run", side_effect=replies):
                    self.assertEqual(module.claim_processes_alive(7), expected)

    def test_warning_bearing_process_probes_preserve_claim(self):
        module = self.setup_claim()
        # Restore the real probe rather than setup_claim's dead-process shortcut.
        from factory import dispatch

        for probe in ("commands", "cwd"):
            with self.subTest(probe=probe):
                replies = [subprocess.CompletedProcess([], 0, "", "partial listing")]
                if probe == "cwd":
                    replies.insert(0, subprocess.CompletedProcess([], 0, "", ""))
                before = copy.deepcopy((self.github.comments, self.github.issue))
                with (
                    mock.patch.object(module, "claim_processes_alive",
                                      side_effect=lambda *a, **kw: dispatch.claim_processes_alive(*a, **kw)),
                    mock.patch.object(dispatch, "FACTORY", module.FACTORY, create=True),
                    mock.patch.object(dispatch, "run", side_effect=replies),
                    self.assertRaises(RuntimeError),
                ):
                    module.release_dead_claim(7, reason="dead owner")
                self.assertEqual((self.github.comments, self.github.issue), before)

    def test_cli_requires_ticket_and_reason_before_loading_provider(self):
        module = self.dispatcher("tank")
        with mock.patch.object(module.config, "load") as load:
            for argv in ([], ["--ticket", "7"], ["--reason", "dead owner"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised:
                    module.release_claim_main(argv)
                self.assertEqual(raised.exception.code, 2)
            load.assert_not_called()

    def test_cli_status_reports_release_and_refusal(self):
        module = self.setup_claim()
        with mock.patch.object(module.config, "load", return_value=module.cfg):
            self.assertEqual(module.release_claim_main(
                ["--ticket", "7", "--reason", "operator proved owner dead"]), 0)
            self.assertEqual(self.github.issue["assignees"], [])
            self.assertEqual(module.host_claims(7), [])
            self.assertEqual(module.release_claim_main(
                ["--ticket", "7", "--reason", "already released"]), 1)
        releases = [row for row in lifecycle.read_events(module.EVENTS)
                    if row["event"] == "claim-released"]
        self.assertEqual([row["reason"] for row in releases],
                         ["operator proved owner dead"])

    def assert_other_pr_is_not_recovered(self, number):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        self.github.open_prs = [{"number": number}]
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as refresh:
            module.process_ticket(copy.deepcopy(self.github.issue), 1, False)
        refresh.assert_not_called()
        self.assertEqual(self.launched, ["tank"])

    def test_recovery_receipt_does_not_resume_older_open_pr(self):
        self.assert_other_pr_is_not_recovered(959)

    def test_recovery_receipt_does_not_resume_newer_open_pr(self):
        self.assert_other_pr_is_not_recovered(961)

    def test_recovery_records_admitted_plan_and_issue_snapshot(self):
        from factory import binding
        from tests.test_roadmap import initiative_body, issue

        module = self.setup_claim(pr=True)
        parent = issue(50, initiative_body("NOW #7"), labels=("initiative",))
        baseline = binding.from_issue(module.cfg, 50, parent)
        self.github.issue["body"] = binding.render(baseline)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        with (
            mock.patch.object(module, "admit_plan", return_value=baseline),
            mock.patch.object(module, "refresh_pr_branch", return_value=True),
        ):
            self.assertIsNone(module.process_ticket(module.frontier()[0], 1, False))
        events = lifecycle.read_events(module.EVENTS)
        bound = [row for row in events if row["event"] == "plan-bound"]
        self.assertEqual(len(bound), 1)
        self.assertEqual(bound[0]["ticket"], 7)
        self.assertEqual(bound[0]["baseline"], baseline)
        self.assertEqual(binding.accepted(module.cfg, 7)["baseline"], baseline)
        self.assertEqual(bound[0]["issue"], {
            key: self.github.issue.get(key) for key in ("title", "body", "comments")})
        self.assertLess(events.index(bound[0]), next(
            index for index, row in enumerate(events)
            if row["event"] == "claimed" and row.get("recovery_pr") == 960))

    def test_forced_recovery_cannot_steal_competing_host_claim(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        self.github.add_claim("ultron", datetime.now(UTC))
        before = copy.deepcopy((self.github.comments, self.github.issue))
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as refresh:
            self.assertIsNone(module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True))
        refresh.assert_not_called()
        self.assertEqual(self.launched, [])
        self.assertEqual((self.github.comments, self.github.issue), before)

    def test_failed_recovery_unassigns_and_returns_no_worker_result(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        with mock.patch.object(module, "refresh_pr_branch", return_value=False):
            result = module.process_ticket(module.frontier()[0], 1, False)
        self.assertIsNone(result)
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(self.launched, [])
        self.assertIn("Factory dead-claim resume: pr=960", module.host_claim_state(7)[1])

    def test_forced_recovery_still_requires_ready_label(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        self.github.issue["labels"] = []
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as refresh:
            self.assertIsNone(module.process_ticket(copy.deepcopy(self.github.issue), 1, False, forced=True))
        refresh.assert_not_called()
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertEqual(module.host_claims(7), [])
        self.assertEqual(self.launched, [])

    def test_recovery_crash_after_claim_escalates_instead_of_stranding_ticket(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        original_run = module.run

        def run(command, *args, **kwargs):
            if command[:3] == ["gh", "issue", "comment"]:
                body = command[command.index("--body") + 1]
                self.github.json("tank", [
                    "api", f"repos/{module.REPO}/issues/7/comments", "--method", "POST",
                    "-f", f"body={body}",
                ])
                return subprocess.CompletedProcess(command, 0, "", "")
            return original_run(command, *args, **kwargs)

        with (
            mock.patch.object(module, "run", side_effect=run),
            mock.patch.object(module, "refresh_pr_branch", side_effect=RuntimeError("review failed")),
            self.assertRaisesRegex(RuntimeError, "review failed"),
        ):
            module.process_ticket(module.frontier()[0], 1, False)
        self.assertIn({"name": module.LABEL_HUMAN}, self.github.issue["labels"])
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertTrue(any(row["event"] == "escalate" and row.get("code") == "dispatcher_error"
                            for row in lifecycle.read_events(module.EVENTS)))
        self.assertTrue(any("Factory dispatcher escalating:" in row["body"]
                            for row in self.github.comments))

    def test_assignment_failure_cleans_up_recovery_claim(self):
        module = self.setup_claim(pr=True)
        self.assertTrue(module.release_dead_claim(7, reason="dead owner"))
        original_run = module.run

        def run(command, *args, **kwargs):
            if command[:3] == ["gh", "issue", "edit"] and "--add-assignee" in command:
                raise subprocess.CalledProcessError(1, command, stderr="assignment unavailable")
            return original_run(command, *args, **kwargs)

        with (
            mock.patch.object(module, "run", side_effect=run),
            mock.patch.object(module, "refresh_pr_branch") as refresh,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            module.process_ticket(module.frontier()[0], 1, False)
        refresh.assert_not_called()
        self.assertEqual(module.host_claims(7), [])
        self.assertEqual(self.github.issue["assignees"], [])
        self.assertIn("Factory dead-claim resume: pr=960", module.host_claim_state(7)[1])


class ArgvWorktreeBoundaryTest(unittest.TestCase):
    setUp = DeadClaimReleaseTest.setUp
    dispatcher = DeadClaimReleaseTest.dispatcher
    launch = DeadClaimReleaseTest.launch

    def test_argv_sibling_paths_do_not_block_release(self):
        module = self.dispatcher("tank")
        wt = str((module.FACTORY / "wt-7").resolve())
        original_run = module.run
        for suffix in ("0", "-old/child"):
            with self.subTest(suffix=suffix):
                self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))

                def run(command, *args, suffix=suffix, **kwargs):
                    if command[0] == "ps":
                        return subprocess.CompletedProcess(
                            command, 0, f"worker --cwd={wt}{suffix}\n", "")
                    if command[0] == "lsof":
                        return subprocess.CompletedProcess(command, 0, "p123\nn/elsewhere\n", "")
                    return original_run(command, *args, **kwargs)

                with (
                    mock.patch.object(module, "run", side_effect=run),
                    mock.patch.object(module, "claim_executions_alive", return_value=False),
                ):
                    self.assertTrue(module.release_dead_claim(7, reason="unrelated sibling worker"))
                self.assertEqual(module.host_claims(7), [])
                self.assertEqual(self.github.issue["assignees"], [])

    def test_exact_and_descendant_argv_paths_still_block(self):
        module = self.dispatcher("tank")
        wt = str((module.FACTORY / "wt-7").resolve())
        for command in (wt, f"worker {wt}", f"worker --cwd={wt}",
                        f"worker '{wt}/.factory-prompt.md'", f'worker "{wt}"'):
            with (
                self.subTest(command=command),
                mock.patch.object(module, "run", return_value=subprocess.CompletedProcess(
                    [], 0, command, "",
                )),
            ):
                self.assertTrue(module.claim_processes_alive(7))


class OwnerIntentRecoveryTest(unittest.TestCase):
    from tests.test_cross_host_requeue import CrossHostRequeueTest as _fixture

    setUp = _fixture.setUp
    events = _fixture.events
    publish = _fixture.publish
    provider = _fixture.provider
    process = _fixture.process
    committing_worker = _fixture.committing_worker

    def add_recovery_receipt(self):
        self.comments.insert(0, {
            "id": 100, "user": {"login": "alice"},
            "body": "Factory requeue: nonce=expired\nFactory dead-claim resume: pr=102\nRelease reason: dead owner",
        })

    def test_fresh_owner_intent_preserves_heads_and_restarts_instead_of_recovering(self):
        from factory import dispatch
        from tests.test_refresh_conflict import git

        stale = dispatch.ensure_worktree(9)
        (stale / "unpublished.txt").write_text("local only\n")
        git(stale, "add", "unpublished.txt")
        git(stale, "commit", "-qm", "unpublished")
        local, remote = git(stale, "rev-parse", "HEAD"), self.github.head()
        main = git(self.origin, "rev-parse", "main")
        self.publish("fresh")
        self.add_recovery_receipt()
        self.github.pr_labels = set()
        with mock.patch.object(dispatch, "refresh_pr_branch", return_value=True) as refresh:
            self.process()
        refresh.assert_not_called()
        [restart] = self.events("generation-restart")
        self.assertEqual((restart["local"], restart["remote"], restart["base"]),
                         (local, remote, main))
        for kind, head in (("local", local), ("remote", remote)):
            self.assertEqual(git(self.root, "rev-parse",
                                 f"refs/factory-evidence/9-generation-1-{kind}-{head[:12]}"), head)
        [claimed] = self.events("claimed")
        self.assertEqual((claimed["generation"], claimed["base"]), (1, main))
        self.assertEqual(git(self.origin, "rev-parse", "agent/9^"), main)

    def test_resume_owner_generation_is_observed_before_recovery_claim(self):
        from factory import dispatch

        self.publish("resume")
        self.add_recovery_receipt()
        with mock.patch.object(dispatch, "refresh_pr_branch", return_value=True) as refresh:
            self.process()
        refresh.assert_called_once_with(9, 102, True)
        [claimed] = self.events("claimed")
        self.assertEqual((claimed["generation"], claimed["recovery_pr"]), (1, 102))
        self.assertEqual(self.events("attempt"), [])

    def test_unreadable_owner_intent_refuses_recovery_without_touching_heads(self):
        from factory import dispatch
        from tests.test_refresh_conflict import git

        self.publish("fresh")
        self.add_recovery_receipt()
        before = self.github.head(), git(self.origin, "rev-parse", "main")
        provider = self.provider

        def unavailable(args):
            if any(arg.endswith("/timeline") for arg in args):
                raise subprocess.CalledProcessError(1, args, stderr="timeline unavailable")
            return provider(args)

        self.provider = unavailable
        with mock.patch.object(dispatch, "refresh_pr_branch", return_value=True) as refresh:
            self.process()
        refresh.assert_not_called()
        self.assertEqual(self.events("claimed"), [])
        self.assertEqual(self.events("attempt"), [])
        self.assertEqual((self.github.head(), git(self.origin, "rev-parse", "main")), before)
        self.assertIn("shared requeue decision unavailable", self.events("escalate")[-1]["reason"])
