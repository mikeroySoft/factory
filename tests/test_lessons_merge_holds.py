"""Human holds and draft state veto every lessons promotion entry point."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, learn, lifecycle


class LessonsMergeHoldsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.Config(self.root, "acme/widgets")
        self.cfg.factory.mkdir()
        self.events_path = self.cfg.factory / "events.jsonl"
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))
        self.enterContext(mock.patch.multiple(
            dispatch, create=True, cfg=self.cfg, EVENTS=self.events_path,
        ))
        self.enterContext(mock.patch.object(dispatch, "log"))
        self.enterContext(mock.patch.object(learn, "_reconcile_human_merges"))
        self.run = self.enterContext(mock.patch.object(dispatch, "run"))
        self.enterContext(mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "pass"}]))
        self.pr = {
            "number": 42, "headRefName": "agent/lessons-2026-10-17-t10",
            "headRefOid": "a" * 40, "baseRefName": "main", "isDraft": False,
            "labels": [], "reviewDecision": "",
        }
        self.fresh = dict(self.pr)
        self.gh = self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.gh_json))
        self.events = [
            {"event": "gate", "branch": self.pr["headRefName"], "head": self.pr["headRefOid"], "gate": "PASS"},
            {"event": "review-result", "pr": 42, "head": self.pr["headRefOid"], "verdict": "APPROVE"},
        ]

    def gh_json(self, args: list[str]) -> dict:
        if args[:2] == ["pr", "view"]:
            return self.fresh
        if args[:1] == ["api"] and "/compare/" in args[1]:
            return {"behind_by": 0, "files": [{"filename": config.LESSONS_NAME}]}
        raise AssertionError(f"Unexpected gh query: {args}")

    def promote(self, entry: str) -> None:
        self.events_path.write_text("")
        for event in self.events:
            lifecycle.append(self.events_path, {"at": "2026-10-17T00:00:00Z", **event})
        if entry == "direct":
            learn.promote(self.cfg, self.pr, list(self.events), dry_run=False)
        else:
            learn.promote_pass([self.pr])

    def assert_vetoed(self) -> None:
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "merge"] for cmd in commands), commands)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "edit"] and "--add-label" in cmd
                             and dispatch.FACTORY_APPROVED in cmd for cmd in commands), commands)
        self.assertFalse(any(row.get("event") in {"approved", "merged"}
                             for row in lifecycle.read_events(self.events_path)))

    def test_listed_hold_or_draft_vetoes_pass_and_direct_promotion(self) -> None:
        for entry in ("pass", "direct"):
            for veto in ({"labels": [{"name": "factory-held"}]}, {"isDraft": True}):
                with self.subTest(entry=entry, veto=veto):
                    self.pr.update(labels=[], isDraft=False)
                    self.pr.update(veto)
                    self.run.reset_mock()
                    self.promote(entry)
                    self.assert_vetoed()

    def test_fresh_hold_or_draft_vetoes_pass_and_direct_promotion(self) -> None:
        for entry in ("pass", "direct"):
            for veto in ({"labels": [{"name": "factory-held"}]}, {"isDraft": True}):
                with self.subTest(entry=entry, veto=veto):
                    self.fresh = {**self.pr, **veto}
                    self.run.reset_mock()
                    self.promote(entry)
                    self.assert_vetoed()

    def test_fresh_changed_head_is_not_approved_or_merged(self) -> None:
        self.fresh["headRefOid"] = "b" * 40
        self.promote("direct")
        self.assert_vetoed()

    def test_unheld_ready_pr_merges_with_checked_head(self) -> None:
        self.promote("pass")
        commands = [call.args[0] for call in self.run.call_args_list]
        self.assertIn(["gh", "pr", "edit", "42", "--repo", self.cfg.repo,
                       "--add-label", dispatch.FACTORY_APPROVED], commands)
        self.assertIn(["gh", "pr", "merge", "42", "--repo", self.cfg.repo,
                       "--squash", "--match-head-commit", self.pr["headRefOid"]], commands)

    def test_unrelated_labels_do_not_block_ready_lessons(self) -> None:
        for entry in ("pass", "direct"):
            for name in ("bug", "factory-ready"):
                with self.subTest(entry=entry, label=name):
                    self.pr["labels"] = [{"name": name}]
                    self.fresh = {**self.pr, "headRefOid": self.pr["headRefOid"].encode().decode()}
                    self.assertIsNot(self.fresh["headRefOid"], self.pr["headRefOid"])
                    self.run.reset_mock()
                    self.promote(entry)
                    self.run.assert_any_call([
                        "gh", "pr", "edit", "42", "--repo", self.cfg.repo,
                        "--add-label", dispatch.FACTORY_APPROVED,
                    ])
                    self.run.assert_any_call([
                        "gh", "pr", "merge", "42", "--repo", self.cfg.repo,
                        "--squash", "--match-head-commit", self.pr["headRefOid"],
                    ])

    def test_fresh_lexically_smaller_head_is_not_approved_or_merged(self) -> None:
        self.fresh["headRefOid"] = "0" * 40
        for entry in ("pass", "direct"):
            with self.subTest(entry=entry):
                self.run.reset_mock()
                self.promote(entry)
                self.assert_vetoed()


if __name__ == "__main__":
    unittest.main()
