"""A failed fixup gate must retain the actual newly committed candidate."""
import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class FixupCandidateStorageTest(unittest.TestCase):
    def test_refresh_keeps_new_fixup_commit_before_restoring_remote(self):
        for stage in ("protected", "rerun", "pr_gate"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                root, origin = build_fork(Path(directory))
                git(origin, "checkout", "-qb", "agent/9")
                (origin / "agent.txt").write_text("agent\n")
                git(origin, "add", "agent.txt")
                git(origin, "commit", "-qm", "agent")
                git(origin, "checkout", "-q", "main")
                (origin / "main.txt").write_text("main\n")
                git(origin, "add", "main.txt")
                git(origin, "commit", "-qm", "main")
                cfg = config.Config(root, "acme/widgets")
                cfg.fixups = [["repair"]]
                dispatch.configure(cfg)
                github = FakeGitHub(origin, dispatch.run)
                remote_heads = []
                candidates = []

                def fixup(wt, *args, _candidates=candidates, _remote_heads=remote_heads,
                          _github=github, **kwargs):
                    _remote_heads.append(_github.head())
                    (wt / "fixed.txt").write_text("fixed\n")
                    git(wt, "add", "fixed.txt")
                    git(wt, "commit", "-qm", "mechanical repair")
                    _candidates.append(git(wt, "rev-parse", "HEAD"))
                    raise OSError(errno.ENOSPC, "fixup gate journal full")

                gates = ([(True, "PASS")] if stage == "pr_gate" else
                         [(False, "- protected-paths: FAIL")] if stage == "protected"
                         else [(False, "test failed"), (False, "test failed again")])
                with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                        mock.patch.multiple(dispatch, gh_json=github.gh_json, run=github.run), \
                        mock.patch.object(dispatch, "run_gate", side_effect=gates), \
                        mock.patch.object(dispatch, "retry_gate_fixups", side_effect=fixup), \
                        mock.patch.object(dispatch, "risk_for_head", return_value=("High", [])), \
                        mock.patch.object(dispatch, "record_risk"), \
                        mock.patch.object(dispatch, "pr_gate_and_review", side_effect=fixup):
                    self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
                self.assertEqual(len(candidates), 1)
                wt = cfg.factory / "wt-9"
                ref = f"refs/factory-evidence/9-refreshed-{candidates[0][:12]}"
                self.assertEqual(git(wt, "rev-parse", ref), candidates[0])
                self.assertEqual(git(wt, "show", f"{ref}:fixed.txt"), "fixed")
                self.assertEqual(git(wt, "rev-parse", "HEAD"), remote_heads[0])
                self.assertEqual(github.head(), remote_heads[0])
                self.assertEqual(github.assignees, [])
                self.assertIn(config.LABEL_AGENT, github.issue_labels)
