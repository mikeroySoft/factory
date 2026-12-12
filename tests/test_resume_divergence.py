"""#1231: an owner resume must explain a retained cross-host fork without losing work."""
from __future__ import annotations

import unittest

from factory import lifecycle
from tests import test_worktree_resume as resume


class ResumeDivergenceTest(unittest.TestCase):
    setUp = resume.WorktreeResumeTest.setUp
    git = resume.WorktreeResumeTest.git
    write_config = resume.WorktreeResumeTest.write_config
    commit_config = resume.WorktreeResumeTest.commit_config
    cli = resume.WorktreeResumeTest.cli
    prepare = resume.WorktreeResumeTest.prepare
    advance_remote = resume.WorktreeResumeTest.advance_remote
    events_named = resume.WorktreeResumeTest.events_named

    def generation_two(self):
        for row in (
            {"event": "generation", "ticket": 7, "generation": 1, "intent": "resume"},
            {"event": "claimed", "ticket": 7, "host": "tank", "base": self.parent},
            {"event": "escalate", "ticket": 7, "code": "gate_failed", "reason": "gate failed"},
            {"event": "generation", "ticket": 7, "generation": 2, "intent": "resume", "source": "label"},
        ):
            lifecycle.append(self.events, row)

    def test_generation_two_retained_fork_names_cause_and_preserves_both_histories(self):
        self.prepare()
        self.generation_two()
        for _ in range(3):
            self.git("-C", str(self.wt), "commit", "--allow-empty", "-qm", "retained local work")
        local = self.git("rev-parse", "agent/7").stdout.strip()
        remote = self.git("rev-parse", f"{self.parent}^").stdout.strip()
        tree = self.git("rev-parse", f"{remote}^{{tree}}").stdout.strip()
        for _ in range(12):
            remote = self.git("commit-tree", tree, "-p", remote, "-m", "other host history").stdout.strip()
        self.git("--git-dir", str(self.base / "origin.git"), "fetch", str(self.repo), remote)
        self.git("--git-dir", str(self.base / "origin.git"), "update-ref", "refs/heads/agent/7", remote)
        prior = self.events_named("escalate")
        self.cli("dispatch", "--ticket", "7")
        [escalation] = self.events_named("escalate")[len(prior):]
        reason = escalation["reason"]
        self.assertIn("retained local branch diverged from remote agent branch", reason)
        self.assertIn("4 local-only", reason)
        self.assertIn("12 remote-only", reason)
        self.assertIn("resume cannot fast-forward", reason)
        self.assertNotIn("prior claim host", reason)
        self.assertIn("remote writer is not recorded", reason)
        self.assertIn("fresh", reason)
        self.assertIn(local, reason)
        self.assertIn(remote, reason)
        self.assertEqual(escalation["code"], "lease_refused")
        self.assertFalse(self.worker_head.exists())
        self.assertFalse(self.gate_head.exists())
        self.assertEqual(self.events_named("attempt"), [])
        self.assertEqual(self.git("-C", str(self.wt), "rev-parse", "HEAD").stdout.strip(), local)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent/7").stdout.split()[0], remote)
        self.assertTrue(self.wt.is_dir())

    def test_generation_two_clean_ancestor_resumes_at_remote_head(self):
        self.prepare()
        remote = self.advance_remote()
        self.generation_two()
        self.cli("dispatch", "--ticket", "7")
        self.assertEqual(self.worker_head.read_text(), remote)
        self.assertEqual(self.gate_head.read_text(), remote)
        self.assertEqual(self.events_named("claimed")[-1]["base"], remote)
        self.assertEqual(self.events_named("claimed")[-1]["generation"], 2)
        self.assertEqual(len(self.events_named("escalate")), 1)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent/7").stdout.split()[0], remote)
