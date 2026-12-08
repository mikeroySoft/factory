"""A failed refill read must not turn a long PR gate into an admission barrier."""
from __future__ import annotations

import fcntl
import os
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from factory import config, dispatch, lifecycle
from tests.test_schedule import REPO, ticket


class LongGateRefillTest(unittest.TestCase):
    def test_refill_recovers_while_pr_proof_is_running(self):
        with TemporaryDirectory() as directory:
            cfg = config.Config(root=Path(directory), repo=REPO, max_active=2)
            gate_started = threading.Event()
            gate_release = threading.Event()
            admitted = {n: threading.Event() for n in range(1, 5)}
            release = {n: threading.Event() for n in range(2, 5)}
            failed_read = threading.Event()
            errors = []
            reads = 0
            claims = []

            def frontier():
                nonlocal reads
                reads += 1
                if reads == 2:
                    failed_read.set()
                    raise OSError("temporary frontier transport failure")
                if reads > 2:
                    failures = [row for row in lifecycle.read_events(dispatch.EVENTS)
                                if row.get("admission_error")]
                    self.assertEqual(len(failures), 1, "admission failure was not journaled before retry")
                    self.assertEqual(failures[0]["retry_in_seconds"], 0.01)
                numbers = (1, 2) if reads == 1 else (1, 2, 3, 4)
                return [ticket(n, f"2026-01-{n:02d}", body="unbound") for n in numbers]

            def command(argv, **kwargs):
                if "gate" in argv:
                    self.assertIn("--tier", argv)
                    self.assertIn("pr", argv)
                    self.assertIn("--mutation-proof", argv)
                    self.assertIn("--mutation-duration=10800", argv)
                    gate_started.set()
                    if not gate_release.wait(4):
                        raise AssertionError("test did not release PR proof")
                return subprocess.CompletedProcess(argv, 0, "head", "")

            def work(issue, budget_min, dry_run):
                n = issue["number"]
                with dispatch.ticket_lock(n).open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    dispatch.record("claimed", ticket=n, priority=None, experiment=False)
                    claims.append((n, set(dispatch.active_tickets())))
                    issue["_factory_admitted"].set()
                    admitted[n].set()
                    if n == 1:
                        wt = cfg.factory / "wt-1"
                        wt.mkdir()
                        dispatch.run_gate(wt, "1-pr", tier="pr", blocking_mutation=True,
                                          mutation_proof=True, mutation_duration=10800)
                    elif not release[n].wait(4):
                        raise AssertionError(f"test did not release ticket {n}")

            def run_pass():
                try:
                    dispatch.ticket_pass(300, False)
                except BaseException as error:  # noqa: BLE001 - relay scheduler thread errors
                    errors.append(error)

            with patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), patch.multiple(
                dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=REPO, FACTORY=cfg.factory,
                EVENTS=cfg.factory / "events.jsonl", MAX_ACTIVE=2, WATCH_POLL=0.01,
            ), patch.object(dispatch, "fairness_session", return_value={}), \
                    patch.object(dispatch, "frontier", side_effect=frontier), \
                    patch.object(dispatch, "process_ticket", side_effect=work), \
                    patch.object(dispatch, "run", side_effect=command), \
                    patch.object(dispatch, "_record_gate_decision"), patch.object(dispatch, "log"):
                runner = threading.Thread(target=run_pass)
                runner.start()
                try:
                    self.assertTrue(gate_started.wait(2), "PR proof never started")
                    self.assertTrue(admitted[2].wait(2), "initial free slot was not filled")
                    release[2].set()
                    self.assertTrue(failed_read.wait(2), "refill never refreshed its frontier")
                    self.assertTrue(admitted[3].wait(2), "failed refill stopped admission behind the PR proof")
                    self.assertFalse(gate_release.is_set())
                    release[3].set()
                    self.assertTrue(admitted[4].wait(2), "next freed slot was not refilled")
                    self.assertEqual(claims, [(1, {1}), (2, {1, 2}), (3, {1, 3}), (4, {1, 4})])
                finally:
                    gate_release.set()
                    for event in release.values():
                        event.set()
                    runner.join(3)
                self.assertFalse(runner.is_alive())
                self.assertEqual(errors, [])

    def test_admission_failure_without_running_siblings_still_raises(self):
        with TemporaryDirectory() as directory:
            cfg = config.Config(root=Path(directory), repo=REPO, max_active=2)
            rows = [ticket(1, "2026-01-01", body="unbound")]
            with patch.multiple(
                dispatch, create=True, cfg=cfg, ROOT=cfg.root, REPO=REPO, FACTORY=cfg.factory,
                EVENTS=cfg.factory / "events.jsonl", MAX_ACTIVE=2,
            ), patch.object(dispatch, "fairness_session", return_value={}), \
                    patch.object(dispatch, "frontier", return_value=rows), \
                    patch.object(dispatch, "active_tickets", side_effect=[[], OSError("unavailable")]), \
                    patch.object(dispatch, "log"), self.assertRaisesRegex(OSError, "unavailable"):
                dispatch.ticket_pass(300, False)
