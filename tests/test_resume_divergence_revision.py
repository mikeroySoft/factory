"""#1231 revision: report observed ref movement, not a claimant guessed from local history."""
from __future__ import annotations

import unittest
from contextlib import chdir
from unittest import mock

from factory import config, dispatch
from tests import test_resume_divergence as divergence
from tests import test_worktree_resume as resume


class ResumeDivergenceRevisionTest(unittest.TestCase):
    setUp = resume.WorktreeResumeTest.setUp
    git = resume.WorktreeResumeTest.git
    write_config = resume.WorktreeResumeTest.write_config
    commit_config = resume.WorktreeResumeTest.commit_config
    cli = resume.WorktreeResumeTest.cli
    prepare = resume.WorktreeResumeTest.prepare
    advance_remote = resume.WorktreeResumeTest.advance_remote
    events_named = resume.WorktreeResumeTest.events_named
    generation_two = divergence.ResumeDivergenceTest.generation_two

    def rewrite_remote(self):
        self.git("-C", str(self.wt), "commit", "--allow-empty", "-qm", "retained local work")
        local = self.git("rev-parse", "agent/7").stdout.strip()
        base = self.git("rev-parse", f"{self.parent}^").stdout.strip()
        tree = self.git("rev-parse", f"{base}^{{tree}}").stdout.strip()
        remote = self.git("commit-tree", tree, "-p", base, "-m", "replacement remote history").stdout.strip()
        origin = str(self.base / "origin.git")
        self.git("--git-dir", origin, "fetch", str(self.repo), remote)
        self.git("--git-dir", origin, "update-ref", "refs/heads/agent/7", remote)
        return local, remote

    def assert_kept(self, local, remote):
        self.assertEqual(self.git("-C", str(self.wt), "rev-parse", "HEAD").stdout.strip(), local)
        self.assertEqual(self.git("rev-parse", "agent/7").stdout.strip(), local)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent/7").stdout.split()[0], remote)
        self.assertEqual(self.git("-C", str(self.wt), "status", "--porcelain").stdout, "")
        self.assertFalse(self.worker_head.exists())
        self.assertFalse(self.gate_head.exists())
        self.assertEqual(self.events_named("attempt"), [])

    def refusal(self):
        with chdir(self.repo), mock.patch.dict("os.environ", self.env):
            dispatch.configure(config.load(self.repo))
            with self.assertRaises(dispatch.WorktreeRefused) as refused:
                dispatch.ensure_worktree(7)
        return str(refused.exception)

    def test_process_ticket_names_generation_and_remote_rewrite_without_guessing_prior_host(self):
        self.prepare()
        self.generation_two()
        local, remote = self.rewrite_remote()
        self.cli("dispatch", "--ticket", "7")
        escalation = self.events_named("escalate")[-1]
        reason = escalation["reason"]
        self.assertEqual(escalation["code"], "lease_refused")
        self.assertIn("generation 2 (resume)", reason)
        self.assertNotIn("prior claim host", reason)
        self.assertNotIn("tank", reason)
        self.assertIn(f"origin/agent/7 changed from {self.parent} to {remote}", reason)
        self.assertIn("non-fast-forward", reason)
        self.assertIn(f"retained checked-out agent/7 remains at {local}", reason)
        self.assertIn("remote writer is not recorded", reason)
        self.assertNotIn("possible cross-host update or rewritten history", reason)
        self.assert_kept(local, remote)

    def test_without_host_provenance_does_not_claim_cross_host_cause(self):
        self.prepare()
        local, remote = self.rewrite_remote()
        reason = self.refusal()
        self.assertIn("generation 0 (resume)", reason)
        self.assertNotIn("prior claim host", reason)
        self.assertNotIn("cross-host", reason)
        self.assertIn(f"origin/agent/7 changed from {self.parent} to {remote}", reason)
        self.assert_kept(local, remote)

    def test_fast_forward_remote_update_with_local_fork_is_not_called_remote_rewrite(self):
        self.prepare()
        remote = self.advance_remote()
        self.git("-C", str(self.wt), "commit", "--allow-empty", "-qm", "unpublished local fork")
        local = self.git("rev-parse", "agent/7").stdout.strip()
        reason = self.refusal()
        self.assertIn("fast-forward remote-tracking update", reason)
        self.assertNotIn("non-fast-forward", reason)
        self.assertNotIn("rewritten", reason)
        self.assert_kept(local, remote)

    def test_missing_tracking_history_does_not_invent_a_previous_remote_head(self):
        self.prepare()
        local, remote = self.rewrite_remote()
        self.git("update-ref", "-d", "refs/remotes/origin/agent/7")
        reason = self.refusal()
        self.assertIn("previous remote-tracking head unavailable", reason)
        self.assertNotIn("changed from", reason)
        self.assertNotIn("non-fast-forward", reason)
        self.assert_kept(local, remote)

    def test_prior_fetch_reflog_still_explains_remote_rewrite_on_repeated_refusal(self):
        self.prepare()
        self.generation_two()
        local, remote = self.rewrite_remote()
        self.git("fetch", "origin")
        for _ in range(2):
            reason = self.refusal()
            self.assertIn(f"origin/agent/7 changed from {self.parent} to {remote}", reason)
            self.assertIn("non-fast-forward remote-tracking update", reason)
            self.assertIn("remote-tracking reflog", reason)
            self.assertNotIn("prior claim host", reason)
            self.assertNotIn("tank", reason)
            self.assert_kept(local, remote)

    def test_generation_two_ancestor_still_runs_worker_gate_and_leased_push(self):
        self.prepare()
        self.generation_two()
        remote = self.advance_remote()
        self.cli("dispatch", "--ticket", "7")
        self.assertEqual(self.worker_head.read_text(), remote)
        self.assertEqual(self.gate_head.read_text(), remote)
        self.assertEqual(self.events_named("claimed")[-1]["generation"], 2)
        self.assertEqual(self.events_named("claimed")[-1]["base"], remote)
        self.assertEqual(len(self.events_named("escalate")), 1)
        self.assertTrue(self.events_named("approved"))

    def test_refresh_refusal_carries_provenance_and_preserves_histories(self):
        self.prepare()
        self.generation_two()
        local, remote = self.rewrite_remote()
        with chdir(self.repo), mock.patch.dict("os.environ", self.env), \
                mock.patch.object(dispatch, "run_gate") as gate:
            dispatch.configure(config.load(self.repo))
            self.assertFalse(dispatch.refresh_pr_branch(7, 70, False))
        gate.assert_not_called()
        escalation = self.events_named("escalate")[-1]
        self.assertEqual(escalation["code"], "refresh_head")
        self.assertNotIn("prior claim host", escalation["reason"])
        self.assertIn("remote writer is not recorded", escalation["reason"])
        self.assertIn("generation 2 (resume)", escalation["reason"])
        self.assert_kept(local, remote)
