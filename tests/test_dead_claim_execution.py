"""Dead-claim recovery must prove isolated execution descendants are gone."""
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from unittest import TestCase, mock

from factory import darwin_observer, lifecycle
from tests import test_darwin_observer, test_host_claims


class DeadClaimExecutionTest(TestCase):
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def setUp(self):
        test_host_claims.HostClaimRaceTest.setUp(self)
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        self.module = self.dispatcher("tank")
        self.claim = self.module.host_claims(7)[0]
        self.module.ticket_lock(7).touch()
        self.memory = test_darwin_observer.Memory()
        self.memory.procs[os.getpid()] = test_darwin_observer.ident(os.getpid(), start=1)
        darwin_observer.install(self.memory)
        self.addCleanup(darwin_observer.reset)
        self.enterContext(mock.patch.object(sys, "platform", "darwin"))
        original_run = self.module.run

        def run(command, *args, **kwargs):
            if command[0] in {"ps", "lsof"}:
                return subprocess.CompletedProcess(command, 0, "", "")
            return original_run(command, *args, **kwargs)

        self.enterContext(mock.patch.object(self.module, "run", side_effect=run))

    def execution(self, *, parent=None, bind=True, pid=424242, ticket=7):
        token = lifecycle._CURRENT.set(parent)
        try:
            execution = lifecycle.Execution(self.module.EVENTS, "review" if parent else "ticket",
                                            ticket=ticket)
        finally:
            lifecycle._CURRENT.reset(token)
        execution.process = test_darwin_observer.ident(pid, start=10)
        execution.emit("enter")
        if bind:
            self.module.record("claimed", ticket=ticket, claim_nonce=self.claim["nonce"],
                               execution_id=execution.execution_id)
        return execution

    def assert_release_blocked(self):
        comments = list(self.github.comments)
        self.assertFalse(self.module.release_dead_claim(7, reason="owner exited"))
        self.assertEqual(self.github.comments, comments)
        self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        self.assertFalse(any(row["event"] == "claim-released"
                             for row in lifecycle.read_events(self.module.EVENTS)))

    def test_isolated_live_reviewer_blocks_release_after_ticket_exit(self):
        ticket = self.execution()
        reviewer = self.execution(parent=ticket, bind=False, pid=424243)
        ticket.emit("exit")
        self.memory.procs[424243] = reviewer.process
        self.assert_release_blocked()

    def test_tagged_orphan_blocks_release_after_all_execution_exits(self):
        ticket = self.execution()
        reviewer = self.execution(parent=ticket, bind=False, pid=424243)
        reviewer.emit("handoff", handoff_id="review-launch")
        reviewer.emit("child_start", child_process=test_darwin_observer.ident(424244),
                      handoff_id="review-launch")
        reviewer.emit("child_exit", child_process=test_darwin_observer.ident(424244))
        reviewer.emit("exit")
        ticket.emit("exit")
        self.memory.procs[424245] = test_darwin_observer.ident(424245, start=20)
        self.memory.contexts[424245] = {"schema_version": 1,
                                       "execution_ids": reviewer.execution_ids}
        self.assert_release_blocked()

    def test_exited_execution_with_live_recorded_child_blocks_release(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("child_start", child_process=child)
        ticket.emit("exit")
        self.memory.procs[424244] = child
        self.assert_release_blocked()

    def test_unknown_process_identity_blocks_release(self):
        ticket = self.execution(bind=False)
        ticket.process["start_ticks"] = None
        # The retained exit is not proof that the recorded process has died.
        ticket.emit("exit")
        self.assert_release_blocked()

    def test_incomplete_descendant_scan_blocks_release_even_after_exit(self):
        self.execution().emit("exit")
        self.memory.complete = False
        self.assert_release_blocked()

    def test_pending_handoff_blocks_release(self):
        ticket = self.execution()
        ticket.emit("handoff", handoff_id="launch-not-recorded")
        ticket.emit("exit")
        self.assert_release_blocked()

    def test_reaped_launcher_does_not_prove_descendant_absence(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("handoff", handoff_id="launch")
        ticket.emit("child_start", child_process=child, handoff_id="launch")
        ticket.emit("child_exit", child_process=child)
        ticket.emit("exit")
        self.assert_release_blocked()

    def test_retained_terminal_child_evidence_is_checked(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("exit", evidence={"children": [{"process": child, "state": "dead"}]})
        self.memory.procs[424244] = child
        self.assert_release_blocked()

    def test_retained_terminal_descendant_evidence_is_checked(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("exit", evidence={"descendants": [child]})
        self.memory.procs[424244] = child
        self.assert_release_blocked()

    def test_retained_dead_descendant_does_not_prove_no_other_descendants(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("exit", evidence={"descendants": [child]})
        self.assert_release_blocked()

    def test_pre_election_legacy_execution_does_not_hold_current_claim(self):
        old = self.execution(bind=False)
        terminal = old.emit("exit")
        self.module.EVENTS.unlink()
        # Legacy evidence has no claim nonce; the election bounds its relevance.
        terminal["at"] = (self.claim["created"] - timedelta(days=30)).isoformat()
        lifecycle.append(self.module.EVENTS, terminal)
        self.execution(bind=False).emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="legacy owner exited"))

    def test_dead_same_boot_execution_with_ticket_lock_can_be_released(self):
        ticket = self.execution()
        ticket.locks = [lifecycle._lock(self.module.ticket_lock(7))]
        ticket.emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="owner exited"))
        self.assertEqual(self.module.host_claims(7), [])
        self.assertEqual(self.github.issue["assignees"], [])

    def test_other_held_lock_still_blocks_release(self):
        import fcntl

        ticket = self.execution()
        other = self.module.ticket_lock(8)
        with other.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ticket.locks = [
                lifecycle._lock(self.module.ticket_lock(7)), lifecycle._lock(other),
            ]
            ticket.emit("exit")
            self.assert_release_blocked()

    def test_mismatched_ticket_lock_identity_blocks_release(self):
        ticket = self.execution()
        lock = lifecycle._lock(self.module.ticket_lock(7))
        lock["inode"] += 1
        ticket.locks = [lock]
        ticket.emit("exit")
        self.assert_release_blocked()

    def test_proven_dead_execution_without_launches_can_be_released(self):
        self.execution().emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="owner exited"))
        self.assertEqual(self.module.host_claims(7), [])

    def test_previous_claim_unknown_evidence_does_not_hold_current_claim(self):
        old = self.execution(bind=False, pid=424240)
        old.emit("handoff", handoff_id="old-launch")
        old.emit("exit")
        self.module.record("claimed", ticket=7, claim_nonce="previous-owner",
                           execution_id=old.execution_id)
        self.execution().emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="owner exited"))

    def test_other_ticket_live_execution_does_not_hold_current_claim(self):
        other = self.execution(bind=False, ticket=8, pid=424240)
        self.memory.procs[424240] = other.process
        self.execution().emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="owner exited"))

    def test_reboot_proves_launched_descendants_dead(self):
        ticket = self.execution()
        ticket.emit("handoff", handoff_id="old-boot-launch")
        ticket.emit("exit")
        self.memory.boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertTrue(self.module.release_dead_claim(7, reason="host rebooted"))

    def test_truncated_execution_history_fails_closed(self):
        ticket = self.execution()
        terminal = ticket.emit("exit")
        self.module.EVENTS.unlink()
        lifecycle.append(self.module.EVENTS, terminal)
        self.assert_release_blocked()

    def test_missing_execution_evidence_blocks_release(self):
        self.assert_release_blocked()

    def test_rotated_legacy_owner_cannot_borrow_later_scope_evidence(self):
        owner = self.execution(bind=False)
        self.module.EVENTS.unlink()
        self.module.record("claimed", ticket=7, execution_id=owner.execution_id)
        # The old reviewer's lifecycle rows rotated away; its ownership did not.
        self.memory.procs[424243] = test_darwin_observer.ident(424243, start=20)
        self.execution(bind=False).emit("exit")
        self.assert_release_blocked()


class RetainedClaimExecutionTest(TestCase):
    setUp = DeadClaimExecutionTest.setUp
    dispatcher = DeadClaimExecutionTest.dispatcher
    launch = DeadClaimExecutionTest.launch
    execution = DeadClaimExecutionTest.execution
    assert_release_blocked = DeadClaimExecutionTest.assert_release_blocked

    def retained_execution(self):
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=6))
        older, elected = self.module.host_claims(7)
        self.assertEqual(self.module.elected_host_claim([older, elected]), self.claim)
        execution = self.execution(bind=False, pid=424240)
        self.module.record("claimed", ticket=7, claim_nonce=older["nonce"],
                           execution_id=execution.execution_id)
        self.execution().emit("exit")
        return execution

    def test_older_retained_claim_live_execution_blocks_all_release(self):
        execution = self.retained_execution()
        execution.emit("exit")
        self.memory.procs[424240] = execution.process
        self.assert_release_blocked()

    def test_older_retained_claim_unknown_descendants_block_all_release(self):
        execution = self.retained_execution()
        execution.emit("handoff", handoff_id="older-claim-launch")
        execution.emit("exit")
        self.assert_release_blocked()

    def test_all_retained_claims_with_proven_dead_executions_release(self):
        self.retained_execution().emit("exit")
        claims = self.module.host_claims(7)
        self.assertTrue(self.module.release_dead_claim(7, reason="both owners exited"))
        self.assertEqual(self.module.host_claims(7), [])
        self.assertEqual(self.github.issue["assignees"], [])
        releases = [row for row in lifecycle.read_events(self.module.EVENTS)
                    if row["event"] == "claim-released"]
        self.assertEqual({row["claim_nonce"] for row in releases},
                         {row["nonce"] for row in claims})


class NativeDeadClaimExecutionTest(TestCase):
    """Use real process identities and context scanning, never a live ticket."""

    setUp = test_host_claims.HostClaimRaceTest.setUp
    dispatcher = test_host_claims.HostClaimRaceTest.dispatcher
    launch = test_host_claims.HostClaimRaceTest.launch

    def test_native_orphan_reviewer_blocks_release_after_launcher_scope_exits(self):
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        module = self.dispatcher("tank")
        claim = module.host_claims(7)[0]
        isolated = self.root / "isolated-review"
        isolated.mkdir()
        launcher = """
import subprocess
import sys
from pathlib import Path
from factory import lifecycle

with lifecycle.scope(Path(sys.argv[1]), "review", ticket=7) as execution:
    lifecycle.append(Path(sys.argv[1]), {
        "event": "claimed", "ticket": 7, "claim_nonce": sys.argv[2],
        "execution_id": execution.execution_id, "at": lifecycle._now(),
    })
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
        cwd=sys.argv[3], env=execution.env(), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    assert child.stdout.readline().strip() == "ready"
    print(child.pid, flush=True)
"""
        result = subprocess.run(
            [sys.executable, "-c", launcher, str(module.EVENTS), claim["nonce"], str(isolated)],
            capture_output=True, text=True, check=True, timeout=10,
        )
        pid = int(result.stdout.strip())
        identity = lifecycle._identity(pid)
        try:
            rows = lifecycle.read_events(module.EVENTS)
            entry = next(row for row in rows if row.get("kind") == "enter")
            self.assertTrue(any(row.get("kind") == "exit" for row in rows))
            self.assertEqual(lifecycle._process_state(entry["process"]), "dead")
            descendants = lifecycle._descendants([entry])
            self.assertIn(pid, [process["pid"]
                               for process in descendants[entry["execution_id"]]["processes"]])
            original_run = module.run

            def run(command, *args, **kwargs):
                if command[0] in {"ps", "lsof"}:
                    return subprocess.CompletedProcess(command, 0, "", "")
                return original_run(command, *args, **kwargs)

            with mock.patch.object(module, "run", side_effect=run):
                self.assertFalse(module.release_dead_claim(7, reason="isolated launcher exited"))
            self.assertEqual(len(module.host_claims(7)), 1)
            self.assertEqual(self.github.issue["assignees"], [{"login": "@me"}])
        finally:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 2
            while lifecycle._process_state(identity) == "alive" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertNotEqual(lifecycle._process_state(identity), "alive",
                                "isolated native reviewer was not cleaned up")


class ExecutionEvidenceRecoveryTest(TestCase):
    setUp = DeadClaimExecutionTest.setUp
    dispatcher = DeadClaimExecutionTest.dispatcher
    launch = DeadClaimExecutionTest.launch
    execution = DeadClaimExecutionTest.execution
    assert_release_blocked = DeadClaimExecutionTest.assert_release_blocked

    def assert_broken_sequence_blocks_release(self, sequence):
        self.execution().emit("exit")
        rows = lifecycle.read_events(self.module.EVENTS)
        next(row for row in rows if row.get("kind") == "exit")["sequence"] = sequence
        self.module.EVENTS.unlink()
        for row in rows:
            lifecycle.append(self.module.EVENTS, row)
        self.assert_release_blocked()

    def test_missing_middle_sequence_blocks_release(self):
        self.assert_broken_sequence_blocks_release(3)

    def test_duplicate_sequence_blocks_release(self):
        self.assert_broken_sequence_blocks_release(1)

    def test_changed_execution_process_still_alive_blocks_release(self):
        ticket = self.execution()
        ticket.process = test_darwin_observer.ident(424243, start=20)
        ticket.emit("exit")
        # The replacement has no surviving ancestry or context tag to rediscover.
        self.memory.procs[424243] = ticket.process
        self.assert_release_blocked()

    def test_changed_execution_process_unknown_blocks_release(self):
        ticket = self.execution()
        ticket.process = test_darwin_observer.ident(424243, start=None)
        ticket.emit("exit")
        self.assert_release_blocked()

    def test_changed_execution_process_proven_dead_can_be_released(self):
        ticket = self.execution()
        ticket.process = test_darwin_observer.ident(424243, start=20)
        ticket.emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="both identities exited"))
        self.assertEqual(self.module.host_claims(7), [])

    def test_reboot_does_not_discard_unknown_retained_child_identity(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=None)
        ticket.emit("exit", evidence={"children": [{"process": child, "state": "unknown"}]})
        self.memory.boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assert_release_blocked()

    def test_reboot_does_not_discard_unknown_retained_descendant_identity(self):
        ticket = self.execution()
        descendant = test_darwin_observer.ident(424244, start=None)
        ticket.emit("exit", evidence={"descendants": [descendant]})
        self.memory.boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assert_release_blocked()

    def test_reboot_rechecks_retained_identities_instead_of_old_alive_states(self):
        ticket = self.execution()
        child = test_darwin_observer.ident(424244, start=20)
        ticket.emit("exit", evidence={
            "children": [{"process": child, "state": "alive"}],
            "descendants": [child],
        })
        self.memory.boot = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertTrue(self.module.release_dead_claim(7, reason="host rebooted"))
        self.assertEqual(self.module.host_claims(7), [])

    def test_retained_unproven_descendant_absence_blocks_release(self):
        ticket = self.execution()
        ticket.emit("exit", evidence={"descendant_absence_proven": False})
        self.assert_release_blocked()

    def test_terminal_outcome_does_not_override_live_execution_identity(self):
        ticket = self.execution()
        ticket.emit("exit")
        self.memory.procs[424242] = ticket.process
        self.assert_release_blocked()

    def test_unreadable_current_boot_blocks_release(self):
        self.execution().emit("exit")
        self.memory.boot = None
        self.assert_release_blocked()

    def test_older_lower_id_claim_live_execution_blocks_release(self):
        older = self.github.comments[0]
        at = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
        older["body"] = older["body"].split(" at=")[0] + " at=" + at
        older["created_at"] = at
        older_nonce = self.claim["nonce"]
        self.github.add_claim("tank", datetime.now(UTC) - timedelta(hours=3))
        self.claim = self.module.elected_host_claim(self.module.host_claims(7))
        prior = self.execution(bind=False, pid=424240)
        self.module.record("claimed", ticket=7, claim_nonce=older_nonce,
                           execution_id=prior.execution_id)
        prior.emit("exit")
        self.memory.procs[424240] = prior.process
        self.execution().emit("exit")
        self.assert_release_blocked()

    def test_long_complete_history_can_release_proven_dead_execution(self):
        ticket = self.execution()
        for _ in range(150):
            ticket.wait("ticket_lock_contended", mode="retry_next_pass")
            ticket.wait_end()
        ticket.emit("exit")
        self.assertTrue(self.module.release_dead_claim(7, reason="owner exited after retries"))
        self.assertEqual(self.module.host_claims(7), [])
