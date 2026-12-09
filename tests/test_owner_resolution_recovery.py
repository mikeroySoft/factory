"""Resolution publication survives provider failures, including after a ticket leaves landing."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class ResolutionRecoveryTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        dispatch.configure(config.Config(Path(scratch.name), "acme/widgets"))
        self.labels = {config.LABEL_HUMAN, "priority"}
        self.comments = []
        self.writes = []
        self.failure = None
        self.read_failure = False
        for patch in (mock.patch.object(dispatch, "run", side_effect=self.run_command),
                      mock.patch.object(dispatch, "gh_json", side_effect=self.query),
                      mock.patch.object(dispatch, "sync_pass")):
            patch.start()
            self.addCleanup(patch.stop)

    def query(self, args):
        if self.read_failure and args[0] == "api" and "/timeline" in args[1]:
            raise subprocess.CalledProcessError(1, args)
        if args[:2] == ["issue", "view"]:
            return {"labels": [{"name": label} for label in self.labels]}
        if args[:2] == ["pr", "list"]:
            return []  # The successfully merged PR is no longer in the landing queue.
        if args[0] == "api" and "/timeline" in args[1]:
            return [[{"event": "commented", "id": index, "body": body,
                      "html_url": f"https://github.com/acme/widgets/issues/7#issuecomment-{index}"}
                     for index, body in enumerate(self.comments, 1)]]
        raise AssertionError(args)

    def run_command(self, args, **kwargs):
        self.writes.append(args)
        action = args[2]
        if self.failure == action:
            raise subprocess.CalledProcessError(1, args)
        if action == "edit":
            self.labels.discard(config.LABEL_HUMAN)
        elif action == "comment":
            self.comments.append(args[-1])
            if self.failure == "after-post":
                raise subprocess.CalledProcessError(1, args)
            if self.failure == "missing-receipt":
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0,
                f"https://github.com/acme/widgets/issues/7#issuecomment-{len(self.comments)}", "")
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def resolve(self):
        dispatch.resolve_escalation(7, set(self.labels), "merged PR #70")

    def test_failed_comment_is_retried_after_closed_ticket_leaves_landing(self):
        self.failure = "comment"
        self.resolve()
        self.assertEqual(self.labels, {"priority"})
        self.assertEqual(self.comments, [])
        self.failure = None
        dispatch.land_pass(False)
        dispatch.land_pass(False)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Factory resolved the escalation without a human: merged PR #70.", self.comments[0])
        self.assertEqual(self.labels, {"priority"})

    def test_uncertain_post_is_reconciled_without_duplicate(self):
        for failure in ("after-post", "missing-receipt"):
            with self.subTest(failure=failure):
                self.labels.add(config.LABEL_HUMAN)
                before = len(self.comments)
                self.failure = failure
                self.resolve()
                self.failure = None
                dispatch.land_pass(False)
                dispatch.land_pass(False)
                self.assertEqual(len(self.comments), before + 1)
                receipts = [row for row in lifecycle.read_events(dispatch.EVENTS)
                            if row.get("kind") == "escalation-resolved"]
                self.assertEqual(len(receipts), before + 1)

    def test_label_edit_failure_is_retried_before_publication(self):
        self.failure = "edit"
        self.resolve()
        self.assertIn(config.LABEL_HUMAN, self.labels)
        self.assertEqual(self.comments, [])
        self.failure = None
        dispatch.land_pass(False)
        self.assertEqual(self.labels, {"priority"})
        self.assertEqual(len(self.comments), 1)

    def test_unreadable_reconciliation_never_reposts_uncertain_comment(self):
        self.failure = "after-post"
        self.resolve()
        self.failure = None
        self.read_failure = True
        writes = len(self.writes)
        dispatch.land_pass(False)
        self.assertEqual(len(self.writes), writes)
        self.assertEqual(len(self.comments), 1)
        self.read_failure = False
        dispatch.land_pass(False)
        self.assertEqual(len(self.comments), 1)

    def test_new_owner_hold_refuses_pending_label_cleanup(self):
        self.failure = "edit"
        self.resolve()
        self.failure = None
        self.labels.add("factory-held")
        writes = len(self.writes)
        dispatch.land_pass(False)
        self.assertEqual(len(self.writes), writes)
        self.assertEqual(self.labels, {"priority", "factory-held", config.LABEL_HUMAN})
        self.assertEqual(self.comments, [])

    def test_dry_run_does_not_reconcile_pending_note(self):
        self.failure = "comment"
        self.resolve()
        self.failure = None
        writes = len(self.writes)
        dispatch.land_pass(True)
        self.assertEqual(len(self.writes), writes)
        self.assertEqual(self.comments, [])

    def test_no_human_gate_creates_no_resolution(self):
        self.labels.discard(config.LABEL_HUMAN)
        self.resolve()
        dispatch.land_pass(False)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.comments, [])

    def test_malformed_reconciliation_defers_without_duplicate(self):
        self.failure = "after-post"
        self.resolve()
        self.failure = None
        writes = len(self.writes)
        query = self.query

        def malformed(args):
            if args[0] == "api" and "/timeline" in args[1]:
                return [[None]]
            return query(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=malformed):
            dispatch.land_pass(False)
        self.assertEqual(len(self.writes), writes)
        dispatch.land_pass(False)
        self.assertEqual(len(self.comments), 1)

    def test_concurrent_reconciliation_does_not_publish_twice(self):
        run = self.run_command

        def overlapping(args, **kwargs):
            if args[:3] == ["gh", "issue", "comment"]:
                dispatch.reconcile_escalation_resolutions()
            return run(args, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=overlapping):
            self.resolve()
        dispatch.land_pass(False)
        self.assertEqual(len(self.comments), 1)
