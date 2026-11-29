"""Release channel admission and odd highest-tag public waits."""
from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from test_release import ReleaseTest

from factory import decisions, lifecycle, release


class ReleaseChannelsTest(ReleaseTest):
    def prepare(self, patch=13):
        self.tag_and_advance(None)
        self.git(self.repo, "tag", "-a", f"v0.4.{patch}", "HEAD~1", "-m", "release")
        self.git(self.repo, "push", "-q", "origin", f"v0.4.{patch}")
        self.events()

    def test_public_versions(self):
        for patch, expected in ((12, "v0.4.14"), (13, "experimental (odd); public release waits"), (15, "experimental (odd); public release waits"), (16, "v0.4.18")):
            with self.subTest(patch=patch):
                self.new_repo()
                self.prepare(patch)
                with mock.patch.object(release, "_pulls", return_value=[]), mock.patch.object(release, "ci_passes", return_value=True):
                    reason = release.run(self.cfg, dry_run=True)
                self.assertIn(expected, reason)

    def test_experimental_admission(self):
        self.prepare()
        head = "a" * 40
        pull = {"number": 7, "state": "open", "draft": False,
                "head": {"sha": head, "ref": "release/v0.4.15", "repo": {"full_name": self.cfg.repo}},
                "base": {"ref": "main", "sha": "b" * 40}, "labels": [{"name": "factory-approved"}],
                "mergeable": True, "mergeable_state": "clean", "user": {"login": "bot"}}
        for event in (
            {"event": "release-gate", "pr": 7, "head": head, "gate": "PASS"},
            {"event": "review-result", "pr": 7, "head": head, "verdict": "APPROVE"},
            {"event": "approved", "pr": 7, "head": head, "gate_head": head, "review_head": head},
        ):
            lifecycle.append(self.cfg.factory / "events.jsonl", event)
        for change, allowed in (({}, True), ({"draft": True}, False),
                                ({"labels": [{"name": "factory-held"}]}, False),
                                ({"labels": []}, False), ({"head": {**pull["head"], "sha": "c" * 40}}, False)):
            with self.subTest(change=change):
                with mock.patch.object(release, "_pulls", side_effect=lambda cfg, branch: [{"number": 7}] if branch == "release/v0.4.15" else []), \
                     mock.patch.object(release, "_pull", return_value={**pull, **change}), \
                     mock.patch.object(release, "ci_passes", return_value=True), \
                     mock.patch.object(release, "_experimental_evidence", return_value=None), \
                     mock.patch.object(release, "_gh", return_value={"merged": True}) as gh:
                    reason = release.run(self.cfg, open_pr=False)
                self.assertEqual("merged release PR #7" in reason, allowed)
                self.assertEqual(any("/merge" in call.args[1] for call in gh.call_args_list), allowed)

    def test_merge_pull_refuses_hold_and_journals(self):
        with mock.patch.object(release, "_pull", return_value={"labels": [{"name": "factory-held"}]}), \
             mock.patch.object(release, "_gh") as gh:
            result = release._merge_pull(self.cfg, 7, "Release 0.4.15")
        self.assertFalse(result["merged"])
        gh.assert_not_called()
        rows = lifecycle.read_events(self.cfg.factory / "events.jsonl")
        self.assertTrue(any("factory-held" in row.get("reason", "") for row in rows))

    def test_obsolete_public_pr_is_not_merged(self):
        self.prepare()
        with mock.patch.object(release, "_pulls", side_effect=lambda cfg, branch: [{"number": 8}] if branch == "release/v0.4.14" else []), \
             mock.patch.object(release, "_merge_pull") as merged:
            reason = release.run(self.cfg)
        self.assertIn("experimental (odd); public release waits", reason)
        merged.assert_not_called()
        self.assertTrue(any("experimental (odd); public release waits" in row.get("reason", "") for row in lifecycle.read_events(self.cfg.factory / "events.jsonl")))

    def test_experimental_landed_version_is_tagged(self):
        self.prepare()
        (self.repo / "factory/__init__.py").write_text('__version__ = "0.4.15"\n')
        self.git(self.repo, "add", "factory/__init__.py")
        self.git(self.repo, "commit", "-qm", "Release 0.4.15")
        self.git(self.repo, "push", "-q", "origin", "main")
        with mock.patch.object(release, "_gh_release", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.assertIn("released v0.4.15", release.run(self.cfg))
        self.assertEqual(self.git(self.origin, "rev-parse", "v0.4.15^{}"), self.git(self.repo, "rev-parse", "HEAD"))

    def test_dashboard_release_approval_uses_exact_evidence(self):
        head = "a" * 40
        target = {"number": 7, "ticket": None, "head_branch": "release/v0.4.15", "head": head,
                  "state": "OPEN", "draft": False, "labels": [], "base": "main"}
        events = [{"event": "release-gate", "pr": 7, "head": head, "gate": "PASS"},
                  {"event": "review-result", "pr": 7, "head": head, "verdict": "APPROVE"}]
        with mock.patch.object(lifecycle, "read_events", return_value=events):
            decisions._approval_policy(self.cfg, target)
            with self.assertRaises(decisions.DecisionError):
                decisions._approval_policy(self.cfg, {**target, "head": "b" * 40})

    def test_gate_review_dashboard_approval_and_merge(self):
        from factory import dashboard, dispatch

        self.prepare()
        (self.repo / "factory/__init__.py").write_text('__version__ = "0.4.15"\n')
        self.git(self.repo, "add", "factory/__init__.py")
        self.git(self.repo, "commit", "-qm", "Release 0.4.15")
        head = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/pull/7/head")
        pull = {"number": 7, "state": "open", "draft": False, "labels": [],
                "head": {"sha": head, "ref": "release/v0.4.15", "repo": {"full_name": self.cfg.repo}},
                "base": {"ref": "main", "sha": self.git(self.origin, "rev-parse", "main")},
                "mergeable": True, "mergeable_state": "clean"}
        def review(number, base, sha, branch, author=""):
            dispatch.record("review-result", pr=number, head=sha, verdict="APPROVE")
        with mock.patch.object(release, "_pulls", side_effect=lambda cfg, branch: [{"number": 7}] if branch == "release/v0.4.15" else []), \
             mock.patch.object(release, "_pull", return_value=pull), \
             mock.patch.object(release, "gate_passes", return_value=True) as gate, \
             mock.patch.object(dispatch, "review_external_pr", side_effect=review), \
             mock.patch.object(release, "ci_passes", return_value=True), \
             mock.patch.object(release, "_gh", return_value={"merged": True}) as gh:
            self.assertIn("approval_missing", release.run(self.cfg))
            gate.assert_called_once()
            gh.assert_not_called()
            target = {"number": 7, "ticket": None, "head_branch": "release/v0.4.15", "head": head,
                      "state": "OPEN", "draft": False, "labels": ["factory-approved"], "base": "main"}
            with mock.patch.object(decisions, "_mutation", return_value={"status": "applied"}), \
                 mock.patch.object(decisions, "_pr_target", return_value=(target, {})):
                decisions._approve(self.cfg, {"target": target}, 9999999999)
            pull["labels"] = [{"name": "factory-approved"}]
            self.assertIn("merged release PR #7", release.run(self.cfg))
            self.assertIn(f"sha={head}", gh.call_args.args)
        rows = lifecycle.read_events(self.cfg.factory / "events.jsonl")
        projected = dashboard.review_queue([{
            "number": 7, "title": "Release", "url": "https://github.com/acme/widgets/pull/7",
            "headRefName": "release/v0.4.15", "headRefOid": head, "state": "OPEN",
            "isDraft": False, "labels": {"nodes": []},
        }], rows, "")
        self.assertTrue(projected[0]["experimental"])
        self.assertTrue(projected[0]["approval_ready"])

    def test_merge_rejects_head_race(self):
        pull = {"head": {"ref": "release/v0.4.16", "sha": "b" * 40}}
        with mock.patch.object(release, "_pull", return_value=pull), mock.patch.object(release, "_gh") as gh:
            result = release._merge_pull(self.cfg, 7, "Release", expected_head="a" * 40,
                                         expected_branch="release/v0.4.15")
        self.assertFalse(result["merged"])
        gh.assert_not_called()

    def test_public_uses_both_tags(self):
        self.prepare()
        self.git(self.repo, "tag", "-a", "v0.4.15", "HEAD~1", "-m", "experimental")
        self.git(self.repo, "push", "-q", "origin", "v0.4.15")
        with mock.patch.object(release, "_pulls", return_value=[]), mock.patch.object(release, "ci_passes", return_value=True):
            self.assertIn("experimental (odd); public release waits", release.run(self.cfg, dry_run=True))

    def candidate(self, head="a" * 40):
        return {"number": 7, "state": "open", "draft": False,
                "head": {"sha": head, "ref": "release/v0.4.15",
                         "repo": {"full_name": self.cfg.repo}},
                "base": {"ref": "main", "sha": self.git(self.repo, "rev-parse", "HEAD")},
                "labels": [{"name": "factory-approved"}],
                "mergeable": True, "mergeable_state": "clean"}

    def approve_candidate(self, head):
        for event in (
            {"event": "release-gate", "pr": 7, "head": head, "gate": "PASS"},
            {"event": "review-result", "pr": 7, "head": head, "verdict": "APPROVE"},
            {"event": "approved", "pr": 7, "head": head, "gate_head": head, "review_head": head},
        ):
            lifecycle.append(self.cfg.factory / "events.jsonl", event)

    def test_refusals_have_distinct_journal_outcomes(self):
        cases = (({"draft": True}, True, "held", "draft"),
                 ({"labels": [{"name": "factory-held"}]}, True, "held", "factory-held"),
                 ({"labels": []}, True, "held", "approval_missing"),
                 ({}, True, "held", "approval_stale_head"),
                 ({}, False, "waiting", "ci_pending"))
        for change, ci, outcome, reason in cases:
            with self.subTest(reason=reason):
                self.new_repo()
                self.prepare()
                pull = self.candidate()
                self.approve_candidate("b" * 40 if reason == "approval_stale_head" else pull["head"]["sha"])
                with mock.patch.object(release, "_pulls", return_value=[{"number": 7}]), \
                     mock.patch.object(release, "_pull", return_value={**pull, **change}), \
                     mock.patch.object(release, "_experimental_evidence", return_value=None), \
                     mock.patch.object(release, "ci_passes", return_value=ci), \
                     mock.patch.object(release, "_gh") as gh:
                    self.assertEqual(release.run(self.cfg, open_pr=False), reason)
                gh.assert_not_called()
                rows = [e for e in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                        if e["event"] == "release"]
                self.assertEqual([(e["outcome"], e["reason"]) for e in rows], [(outcome, reason)])

    def test_hold_added_before_merge_is_not_merged(self):
        self.prepare()
        pull = self.candidate()
        self.approve_candidate(pull["head"]["sha"])
        with mock.patch.object(release, "_pulls", return_value=[{"number": 7}]), \
             mock.patch.object(release, "_pull", side_effect=[pull, {**pull, "labels": [{"name": "factory-held"}]}]), \
             mock.patch.object(release, "_experimental_evidence", return_value=None), \
             mock.patch.object(release, "_gh") as gh:
            self.assertEqual(release.run(self.cfg, open_pr=False), "factory-held")
        gh.assert_not_called()

    def test_even_tag_at_main_still_discovers_experimental(self):
        self.prepare(14)
        self.git(self.repo, "tag", "-f", "-a", "v0.4.14", "-m", "release")
        self.git(self.repo, "push", "-q", "--force", "origin", "v0.4.14")
        pull = self.candidate()
        self.approve_candidate(pull["head"]["sha"])
        with mock.patch.object(release, "_pulls", return_value=[{"number": 7}]), \
             mock.patch.object(release, "_pull", return_value=pull), \
             mock.patch.object(release, "_experimental_evidence", return_value=None), \
             mock.patch.object(release, "ci_passes", return_value=True), \
             mock.patch.object(release, "_gh", return_value={"merged": True}):
            self.assertEqual(release.run(self.cfg, open_pr=False), "merged release PR #7")

    def test_unreachable_tag_does_not_freeze_public_line(self):
        self.prepare(12)
        self.git(self.repo, "checkout", "-qb", "unreachable")
        (self.repo / "other").write_text("unreachable")
        self.git(self.repo, "add", "other")
        self.git(self.repo, "commit", "-qm", "unreachable")
        self.git(self.repo, "tag", "v9.9.99")
        self.git(self.repo, "push", "-q", "origin", "v9.9.99")
        with mock.patch.object(release, "ci_passes", return_value=True):
            self.assertIn("v0.4.14", release.run(self.cfg, dry_run=True))

    def test_odd_highest_never_opens_public(self):
        for tags in ((13,), (13, 15), (15, 16)):
            with self.subTest(tags=tags):
                self.new_repo()
                self.prepare(tags[0])
                for patch in tags[1:]:
                    self.git(self.repo, "tag", "-a", f"v0.4.{patch}", "HEAD~1", "-m", "release")
                    self.git(self.repo, "push", "-q", "origin", f"v0.4.{patch}")
                with mock.patch.object(release, "_open_pull") as opened, \
                     mock.patch.object(release, "ci_passes", return_value=True):
                    reason = release.run(self.cfg, dry_run=tags[-1] % 2 == 0)
                opened.assert_not_called()
                self.assertIn("v0.4.18" if tags[-1] == 16 else "experimental (odd); public release waits", reason)
                if tags[-1] % 2:
                    rows = [e for e in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                            if e["event"] == "release"]
                    self.assertEqual([e["outcome"] for e in rows], ["skipped"])

    def test_experimental_diff_allowlist_including_cached_gate(self):
        self.prepare()
        base = self.git(self.repo, "rev-parse", "HEAD")
        for path, allowed in (("factory/__init__.py", True), ("CHANGELOG.md", True),
                              ("README.md", True), ("docs/index.html", True),
                              ("work.txt", False), ("docs/other.html", False)):
            with self.subTest(path=path):
                self.git(self.repo, "checkout", "--detach", base)
                (self.repo / path).write_text('__version__ = "0.4.15"\n')
                self.git(self.repo, "add", path)
                self.git(self.repo, "commit", "-qm", "candidate")
                head = self.git(self.repo, "rev-parse", "HEAD")
                self.git(self.repo, "push", "-q", "--force", "origin", "HEAD:refs/pull/7/head")
                pull = self.candidate(head)
                pull["base"]["sha"] = base
                self.approve_candidate(head)
                with mock.patch.object(release, "_pulls", return_value=[{"number": 7}]), \
                     mock.patch.object(release, "_pull", return_value=pull), \
                     mock.patch.object(release, "ci_passes", return_value=True), \
                     mock.patch.object(release, "_gh", return_value={"merged": True}) as gh:
                    reason = release.run(self.cfg, open_pr=False)
                self.assertEqual(reason, "merged release PR #7" if allowed else "release_diff_not_allowed")
                self.assertEqual(gh.called, allowed)


# Do not collect the imported fixture class a second time.
del ReleaseTest

if __name__ == "__main__":
    unittest.main()
