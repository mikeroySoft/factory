"""#1091: the two-minute landing pass never produces new gate evidence."""
from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, learn, lifecycle
from tests import test_land_host as fixtures

PROMOTE_PASS = learn.promote_pass


class LandOnlyRefreshTest(unittest.TestCase):
    dispatcher = fixtures.LandHostTest.dispatcher
    approve = fixtures.LandHostTest.approve
    move_main = fixtures.LandHostTest.move_main

    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": home, "XDG_CONFIG_HOME": str(Path(home) / ".config"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }))
        fixtures.LandHostTest.setUp(self)
        self.module = self.dispatcher(None)
        for name, value in (("pin_root", []), ("github_preflight", None)):
            self.enterContext(mock.patch.object(self.module, name, return_value=value))
        self.enterContext(mock.patch.object(config, "load", return_value=self.module.cfg))
        self.enterContext(mock.patch.object(config, "engine_commit", return_value=None))
        self.enterContext(mock.patch.object(config, "engine_target", return_value=None))
        for name in ("worker_health_pass", "review_intake_pass", "ticket_pass"):
            self.enterContext(mock.patch.object(self.module, name))
        for name in ("factory.results.prune", "factory.manage.manage_pass", "factory.learn.learn_pass"):
            self.enterContext(mock.patch(name))

    def rows(self, event):
        return [row for row in lifecycle.read_events(self.module.EVENTS)
                if row.get("event") == event]

    def no_gates(self):
        gate = self.enterContext(mock.patch.object(
            self.module, "run_gate", side_effect=AssertionError("land-only ran a gate"),
        ))
        review = self.enterContext(mock.patch.object(
            self.module, "pr_gate_and_review", side_effect=AssertionError("land-only ran PR checks"),
        ))
        return gate, review

    def assert_handoff(self, head):
        self.assertEqual(self.github.head(), head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertFalse(self.github.merged)
        self.assertEqual(self.rows("refreshed"), [])
        self.assertTrue(any(row.get("chosen") == "refresh branch" for row in self.rows("decision")))
        [handoff] = self.rows("landing-deferred")
        self.assertEqual((handoff["pr"], handoff["ticket"], handoff["reason"]), (102, 9, "refresh required"))
        self.assertEqual(handoff["resume"], "regular dispatch")
        commands = self.commands["single"]
        self.assertFalse(any(cmd[:2] in (["git", "rebase"], ["git", "push"]) for cmd in commands))
        self.assertFalse((self.module.FACTORY / "wt-9").exists())

    def test_land_only_defers_behind_main_without_gate_or_branch_mutation(self):
        head = self.approve(self.module)
        self.move_main()
        gate, review = self.no_gates()
        self.assertEqual(self.module.main(["--land-only"]), 0)
        gate.assert_not_called()
        review.assert_not_called()
        self.assert_handoff(head)

    def test_land_only_defers_main_race_at_final_freshness_check(self):
        head = self.approve(self.module)
        original = self.module.gh_json.side_effect
        comparisons = 0

        def gh_json(args):
            nonlocal comparisons
            if args[0] == "api" and "/compare/" in args[1]:
                comparisons += 1
                if comparisons == 2:
                    self.move_main()
            return original(args)

        gate, review = self.no_gates()
        with mock.patch.object(self.module, "gh_json", side_effect=gh_json):
            self.assertEqual(self.module.main(["--land-only"]), 0)
        self.assertEqual(comparisons, 2)
        gate.assert_not_called()
        review.assert_not_called()
        self.assert_handoff(head)

    def test_land_only_merges_unchanged_exact_head_without_gate(self):
        head = self.approve(self.module)
        gate, review = self.no_gates()
        self.assertEqual(self.module.main(["--land-only"]), 0)
        gate.assert_not_called()
        review.assert_not_called()
        self.assertTrue(self.github.merged)
        self.assertEqual([row["head"] for row in self.rows("merged")], [head])
        self.assertEqual(self.rows("landing-deferred"), [])

    def test_handoff_releases_merge_lock_for_next_tick(self):
        self.approve(self.module)
        self.move_main()
        gate, review = self.no_gates()
        for tick in range(2):
            with self.subTest(tick=tick):
                self.assertEqual(self.module.main(["--land-only"]), 0)
                with (self.module.FACTORY / "locks" / "merge.lock").open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(len(self.rows("landing-deferred")), 2)
        gate.assert_not_called()
        review.assert_not_called()

    def test_regular_dispatch_refreshes_and_reearns_exact_head_evidence(self):
        old = self.approve(self.module)
        self.move_main()
        with mock.patch.object(self.module, "run_gate", return_value=(True, "gate passed")) as gate:
            self.assertEqual(self.module.main([]), 0)
        gate.assert_called_once()
        head = self.github.head()
        self.assertNotEqual(head, old)
        self.assertFalse(self.github.merged)
        [refreshed] = self.rows("refreshed")
        self.assertEqual((refreshed["head"], refreshed["gate_head"], refreshed["actual_head"]), (head,) * 3)
        self.assertTrue(any(row.get("head") == head and row.get("accepted")
                            for row in self.rows("review")))
        self.assertTrue(any(row.get("head") == row.get("gate_head") == row.get("review_head") == head
                            for row in self.rows("approved")))
        gate, review = self.no_gates()
        self.assertEqual(self.module.main(["--land-only"]), 0)
        gate.assert_not_called()
        review.assert_not_called()
        self.assertTrue(self.github.merged)

    def test_handoff_does_not_disable_refresh_in_next_regular_pass(self):
        self.approve(self.module)
        self.move_main()
        with mock.patch.object(self.module, "run_gate", return_value=(True, "gate passed")) as gate:
            self.assertEqual(self.module.main(["--land-only"]), 0)
            gate.assert_not_called()
            self.assertEqual(self.module.main([]), 0)
        gate.assert_called_once()
        self.assertEqual(len(self.rows("refreshed")), 1)

    def test_landing_continues_to_other_pr_after_refresh_handoff(self):
        self.approve(self.module)
        self.move_main()
        original = self.module.gh_json.side_effect
        visited = []

        def gh_json(args):
            if args[:2] == ["pr", "list"]:
                return [self.github.pr(), {**self.github.pr(), "number": 103, "headRefName": "agent/10"}]
            return original(args)

        def initiative(n):
            visited.append(n)
            return n == 10

        self.no_gates()
        with mock.patch.object(self.module, "gh_json", side_effect=gh_json), \
                mock.patch.object(self.module, "initiative_kind", side_effect=initiative):
            self.assertEqual(self.module.main(["--land-only"]), 0)
        self.assertEqual(visited, [9, 10])

    def lessons_case(self, kind):
        branch = "agent/lessons-2026-12-03-t9"
        head = self.github.head()
        pr = {**self.github.pr(), "headRefName": branch}
        self.module.record("review-result", pr=102, branch=branch, head=head, verdict="APPROVE")
        if kind != "regate":
            self.module.record("gate", branch=branch, head=head, gate="PASS")
        if kind == "refresh":
            self.move_main()
        original_json = self.module.gh_json.side_effect
        original_run = self.module.run.side_effect

        def gh_json(args):
            return [pr] if args[:2] == ["pr", "list"] else original_json(args)

        def run(cmd, *args, **kwargs):
            if kind == "race" and cmd[:3] == ["gh", "pr", "merge"]:
                raise subprocess.CalledProcessError(1, cmd, stderr="head is not up to date")
            return original_run(cmd, *args, **kwargs)

        gate, review = self.no_gates()
        with mock.patch.object(learn, "dispatch", self.module), \
                mock.patch.object(learn, "promote_pass", side_effect=PROMOTE_PASS), \
                mock.patch.object(learn, "gate_head", side_effect=AssertionError("lessons gate ran")) as lesson_gate, \
                mock.patch.object(self.module, "gh_json", side_effect=gh_json), \
                mock.patch.object(self.module, "run", side_effect=run):
            self.assertEqual(self.module.main(["--land-only"]), 0)
        gate.assert_not_called()
        review.assert_not_called()
        lesson_gate.assert_not_called()
        return head

    def test_lessons_missing_gate_is_handed_to_regular_pass(self):
        head = self.lessons_case("regate")
        self.assertFalse(self.github.merged)
        [handoff] = self.rows("landing-deferred")
        self.assertEqual((handoff["pr"], handoff["head"], handoff["reason"]),
                         (102, head, "gate required"))

    def test_lessons_refresh_is_handed_to_regular_pass(self):
        head = self.lessons_case("refresh")
        self.assertFalse(self.github.merged)
        [handoff] = self.rows("landing-deferred")
        self.assertEqual((handoff["pr"], handoff["head"], handoff["reason"]),
                         (102, head, "refresh required"))
        self.assertFalse(any(cmd[:2] == ["git", "merge"] for cmd in self.commands["single"]))

    def test_lessons_strict_base_race_is_handed_to_regular_pass(self):
        head = self.lessons_case("race")
        self.assertFalse(self.github.merged)
        [handoff] = self.rows("landing-deferred")
        self.assertEqual((handoff["pr"], handoff["head"], handoff["reason"]),
                         (102, head, "refresh required"))
        self.assertEqual([row for row in self.rows("promotion-blocked")
                          if row.get("reason") == "refresh failed"], [])

    def test_lessons_with_existing_evidence_can_still_merge(self):
        self.lessons_case("ready")
        self.assertTrue(self.github.merged)
        self.assertEqual(self.rows("landing-deferred"), [])

    def upstream_ahead(self):
        upstream = self.tmp / "upstream"
        fixtures.git(self.tmp, "clone", "-q", str(self.origin), str(upstream))
        fixtures.git(upstream, "config", "user.name", "Upstream")
        fixtures.git(upstream, "config", "user.email", "upstream@example.com")
        (upstream / "upstream.txt").write_text("new upstream change\n")
        fixtures.git(upstream, "add", "upstream.txt")
        fixtures.git(upstream, "commit", "-qm", "upstream change")
        fixtures.git(self.module.ROOT, "remote", "add", "upstream", str(upstream))
        self.module.UPSTREAM = "upstream"
        self.module.cfg.upstream = "upstream"
        self.enterContext(mock.patch.object(config, "remote_slug", return_value="acme/upstream-widgets"))
        return fixtures.git(upstream, "rev-parse", "HEAD")

    def test_land_only_defers_upstream_gate_but_lands_ready_pr_and_releases_lock(self):
        head = self.approve(self.module)
        tip = self.upstream_ahead()
        gate, review = self.no_gates()
        for tick in range(2):
            with self.subTest(tick=tick):
                self.assertEqual(self.module.main(["--land-only"]), 0)
                with (self.module.FACTORY / "locks" / "merge.lock").open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_UN)
        gate.assert_not_called()
        review.assert_not_called()
        self.assertTrue(self.github.merged)
        self.assertEqual([row["head"] for row in self.rows("merged")], [head])
        handoffs = self.rows("landing-deferred")
        self.assertEqual(len(handoffs), 2)
        for handoff in handoffs:
            self.assertEqual((handoff["reason"], handoff["upstream"], handoff["resume"]),
                             ("upstream sync required", tip, "regular dispatch"))
        self.assertEqual(self.rows("upstream-sync"), [])
        self.assertFalse((self.module.FACTORY / "wt-upstream").exists())
        self.assertFalse(any(cmd[:2] in (["git", "worktree"], ["git", "merge"],
                                        ["git", "rebase"], ["git", "push"])
                             or cmd[:3] == ["gh", "issue", "create"]
                             for cmd in self.commands["single"]))

    def test_regular_dispatch_stages_and_gates_upstream_after_land_only_handoff(self):
        tip = self.upstream_ahead()
        self.github.merged = True  # No ticket PRs; only upstream work is pending.
        main = fixtures.git(self.origin, "rev-parse", "main")
        with mock.patch.object(self.module, "run_gate", return_value=(True, "gate passed")) as gate, \
                mock.patch.object(self.module, "pr_gate_and_review") as review, \
                mock.patch.object(self.module, "sync_issue", return_value=42) as issue:
            self.assertEqual(self.module.main(["--land-only"]), 0)
            gate.assert_not_called()
            review.assert_not_called()
            issue.assert_not_called()
            self.assertEqual(self.module.main([]), 0)
        wt = self.module.FACTORY / "wt-42"
        gate.assert_called_once_with(self.module.FACTORY / "wt-upstream", "upstream",
                                     skip="leak-scan", protected_override=True)
        issue.assert_called_once()
        self.assertEqual(fixtures.git(wt, "show", "HEAD:upstream.txt"), "new upstream change")
        self.assertEqual(fixtures.git(wt, "merge-base", tip, "HEAD"), tip)
        self.assertEqual(fixtures.git(self.origin, "rev-parse", "main"), main)
        [staged] = self.rows("upstream-sync")
        self.assertEqual((staged["ticket"], staged["upstream"], staged["result"], staged["gate"]),
                         (42, tip, "staged", "PASS"))


if __name__ == "__main__":
    unittest.main()
