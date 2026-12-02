"""Dead-claim recovery must prove isolated execution descendants are gone."""
import os
import subprocess
import sys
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

    def test_no_execution_history_keeps_legacy_process_probes(self):
        self.assertTrue(self.module.release_dead_claim(7, reason="legacy owner exited"))
