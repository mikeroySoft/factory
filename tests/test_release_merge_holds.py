"""#783: release holds apply at the merge boundary and at dispatcher entry points."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, release


class ReleaseMergeHoldsTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(root=root, repo="acme/widgets", release_auto=True)
        self.pull = {
            "number": 7, "state": "open", "draft": False, "labels": [],
            "head": {"sha": "release-head", "ref": "release/v0.4.14"},
            "mergeable": True, "mergeable_state": "clean",
        }
        self.enterContext(mock.patch.object(release, "_git", return_value=
                                          subprocess.CompletedProcess([], 0, "main-head", "")))
        self.enterContext(mock.patch.object(release, "_latest", return_value={
            "tag": "v0.4.13", "version": (0, 4, 13), "sha": "old-head",
            "message": "Release 0.4.13", "date": "2026-11-12T00:00:00Z",
        }))
        self.enterContext(mock.patch.object(release, "_version_at", return_value=(0, 4, 13)))
        self.enterContext(mock.patch.object(release, "measure", return_value={
            "tickets": 10, "human_rate": 0.0, "first_pass": 1.0,
        }))
        self.enterContext(mock.patch.object(release, "_unpublished", return_value=False))
        self.pulls = self.enterContext(mock.patch.object(release, "_pulls", return_value=[self.pull]))
        self.view = self.enterContext(mock.patch.object(release, "_pull", return_value=self.pull))
        self.ci = self.enterContext(mock.patch.object(release, "ci_passes", return_value=True))
        self.api = self.enterContext(mock.patch.object(release, "_gh", return_value={"merged": True}))

    def test_merge_pull_refuses_held_and_draft(self) -> None:
        for veto in ({"labels": [{"name": "factory-held"}]}, {"draft": True}):
            with self.subTest(veto=veto):
                self.view.return_value = {**self.pull, **veto}
                self.api.reset_mock()
                result = release._merge_pull(self.cfg, 7, "Release 0.4.14")
                self.assertFalse(result.get("merged"))
                self.api.assert_not_called()

    def test_release_refuses_held_and_draft_before_merge_call(self) -> None:
        for veto in ({"labels": [{"name": "factory-held"}]}, {"draft": True}):
            with self.subTest(veto=veto):
                self.view.return_value = {**self.pull, **veto}
                with mock.patch.object(release, "_merge_pull") as merge:
                    release.run(self.cfg, open_pr=True)
                merge.assert_not_called()

    def test_release_refuses_hold_or_draft_applied_during_ci(self) -> None:
        for veto in ({"labels": [{"name": "factory-held"}]}, {"draft": True}):
            with self.subTest(veto=veto):
                self.view.side_effect = [self.pull, {**self.pull, **veto}]
                self.api.reset_mock()
                reason = release.run(self.cfg, open_pr=True)
                self.assertNotIn("merged release", reason)
                self.api.assert_not_called()

    def test_unheld_ready_release_still_merges(self) -> None:
        reason = release.run(self.cfg, open_pr=True)
        self.assertIn("merged release PR #7", reason)
        self.api.assert_called_once_with(
            self.cfg, "repos/acme/widgets/pulls/7/merge", "-X", "PUT",
            "-f", "merge_method=squash", "-f", "commit_title=Release 0.4.14",
        )

    def test_dispatch_release_steps_refuse_held_and_draft(self) -> None:
        self.enterContext(mock.patch.multiple(
            dispatch, cfg=self.cfg, ROOT=self.cfg.root, FACTORY=self.cfg.factory,
            EVENTS=self.cfg.factory / "events.jsonl", create=True,
        ))
        self.enterContext(mock.patch.object(config, "load", return_value=self.cfg))
        self.enterContext(mock.patch.object(config, "engine_commit", return_value=None))
        self.enterContext(mock.patch.object(config, "engine_target", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "configure"))
        self.enterContext(mock.patch.object(dispatch, "pin_root", return_value=[]))
        self.enterContext(mock.patch.object(dispatch, "github_preflight", return_value=None))
        self.enterContext(mock.patch.object(dispatch, "log"))
        for name in ("_sweep_stale_factory_tempdirs", "worker_health_pass", "land_pass",
                     "review_intake_pass", "ticket_pass"):
            self.enterContext(mock.patch.object(dispatch, name))
        self.enterContext(mock.patch("factory.results.prune", return_value={"status": "complete"}))
        self.enterContext(mock.patch("factory.manage.manage_pass"))
        self.enterContext(mock.patch("factory.learn.learn_pass"))
        for argv in ([], ["--land-only"]):
            for veto in ({"labels": [{"name": "factory-held"}]}, {"draft": True}):
                with self.subTest(argv=argv, veto=veto):
                    # Normal dispatch sees this PR only in release_step(open_pr=True).
                    self.pulls.side_effect = [[self.pull]] if argv else [[], [self.pull]]
                    self.view.return_value = {**self.pull, **veto}
                    self.api.reset_mock()
                    self.assertEqual(dispatch.main(argv), 0)
                    self.view.assert_called_with(self.cfg, 7)
                    self.api.assert_not_called()

    def test_unrelated_labels_do_not_block_ready_release(self) -> None:
        for name in ("bug", "factory-ready"):
            for entry in ("direct", "run"):
                with self.subTest(label=name, entry=entry):
                    self.view.return_value = {**self.pull, "labels": [{"name": name}]}
                    self.api.reset_mock()
                    if entry == "direct":
                        result = release._merge_pull(self.cfg, 7, "Release 0.4.14")
                        self.assertTrue(result["merged"])
                    else:
                        self.assertIn("merged release PR #7", release.run(self.cfg, open_pr=True))
                    self.api.assert_called_once_with(
                        self.cfg, "repos/acme/widgets/pulls/7/merge", "-X", "PUT",
                        "-f", "merge_method=squash", "-f", "commit_title=Release 0.4.14",
                    )
