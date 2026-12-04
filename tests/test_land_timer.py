"""#926: landing does not wait for the ticket pool or its gates."""
# ruff: noqa: BLE001
# The reproducing test relays ticket-thread failures to the main test thread.
from __future__ import annotations

import fcntl
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from factory import config, lifecycle, onboard
from tests import test_land_host as fixtures
from tests import test_onboard as install_fixtures


class LandTimerTest(unittest.TestCase):
    setUp = fixtures.LandHostTest.setUp
    dispatcher = fixtures.LandHostTest.dispatcher
    claim = fixtures.LandHostTest.claim
    approve = fixtures.LandHostTest.approve

    def main_context(self, module):
        self.enterContext(mock.patch.object(module, "pin_root", return_value=[]))
        self.enterContext(mock.patch.object(config, "load", return_value=module.cfg))
        self.enterContext(mock.patch.object(config, "engine_commit", return_value=None))
        self.enterContext(mock.patch.object(config, "engine_target", return_value=None))
        self.enterContext(mock.patch.object(module, "github_preflight", return_value=None))
        # These can be slow or mutate unrelated pipeline state; landing must not call them.
        for name in ("worker_health_pass", "ticket_pass", "review_intake_pass",
                     "_sweep_stale_factory_tempdirs"):
            self.enterContext(mock.patch.object(module, name, side_effect=AssertionError(name)))
        for name in ("factory.results.prune", "factory.manage.manage_pass",
                     "factory.learn.learn_pass", "factory.release.run"):
            self.enterContext(mock.patch(name, side_effect=AssertionError(name)))

    def test_land_only_merges_pending_release_before_ticket(self):
        from factory import release

        fixtures.git(self.origin, "tag", "-a", "v0.0.1", "-m", "Release 0.0.1")
        (self.origin / "version.py").write_text('__version__ = "0.0.1"\n')
        fixtures.git(self.origin, "add", "version.py")
        fixtures.git(self.origin, "commit", "-qm", "work since release")
        fixtures.git(self.origin, "checkout", "-q", "agent/9")
        fixtures.git(self.origin, "rebase", "main")
        fixtures.git(self.origin, "checkout", "-q", "main")
        module = self.dispatcher("tank")
        module.cfg.release_auto = True
        module.cfg.release_host = "tank"
        module.cfg.release_version_file = "version.py"
        self.claim("tank")
        self.approve(module)
        run_release = release.run
        self.main_context(module)
        merged_releases = []

        def merge_release(cfg, number, title):
            # A ticket landing first makes the pending release conflict on CHANGELOG.md.
            if self.github.merged:
                return {"merged": False, "message": "CHANGELOG.md conflict"}
            merged_releases.append(number)
            return {"merged": True}

        with mock.patch.object(release, "run", new=run_release), \
                mock.patch.object(release, "_pulls", return_value=[{"number": 7}]), \
                mock.patch.object(release, "_pull", return_value={
                    "number": 7, "head": {"sha": "release-head"},
                    "mergeable": True, "mergeable_state": "clean",
                }), \
                mock.patch.object(release, "ci_passes", return_value=True), \
                mock.patch.object(release, "_merge_pull", side_effect=merge_release), \
                mock.patch.object(release, "_open_pull") as opened:
            self.assertEqual(module.main(["--land-only"]), 0)
        self.assertEqual(merged_releases, [7])
        self.assertTrue(self.github.merged)
        opened.assert_not_called()

    def test_land_only_preserves_release_auto_dry_run_and_host_guards(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        for enabled, host, dry_run in (
            (False, "tank", False), (True, "tank", True), (True, "ultron", False),
        ):
            with self.subTest(enabled=enabled, host=host, dry_run=dry_run):
                module.cfg.release_auto = enabled
                module.cfg.release_host = host
                with mock.patch("factory.release.run") as release_run, \
                        mock.patch.object(module, "land_pass") as land:
                    args = ["--land-only"] + (["--dry-run"] if dry_run else [])
                    self.assertEqual(module.main(args), 0)
                release_run.assert_not_called()
                land.assert_called_once_with(dry_run)

    def test_land_only_lands_approved_ticket_after_release_failure(self):
        module = self.dispatcher("tank")
        module.cfg.release_auto = True
        module.cfg.release_host = "tank"
        self.claim("tank")
        self.approve(module)
        self.main_context(module)
        with mock.patch("factory.release.run", side_effect=RuntimeError("release unavailable")):
            self.assertEqual(module.main(["--land-only"]), 0)
        self.assertTrue(self.github.merged)
        self.assertEqual(fixtures.git(self.origin, "show", "main:feature.txt"), "feature")

    def test_land_only_does_not_open_eligible_release_before_landing_ticket(self):
        from factory import release

        (self.origin / "version.py").write_text('__version__ = "0.0.1"\n')
        (self.origin / "CHANGELOG.md").write_text("## Unreleased\n\n- shipped work\n")
        (self.origin / "README.md").write_text(
            "uv tool install git+https://github.com/mikeroySoft/factory@v0.0.1"
            "   # a specific release\n"
        )
        (self.origin / "docs").mkdir(exist_ok=True)
        (self.origin / "docs" / "index.html").write_text(
            "uv tool install git+https://github.com/mikeroySoft/factory@v0.0.1</code>\n"
            "Latest release: v0.0.1 · November 1, 2026\n"
            '<ol class="history">\n<span class="chip chip-success">Latest release</span>\n'
        )
        fixtures.git(self.origin, "add", ".")
        fixtures.git(self.origin, "commit", "-qm", "release metadata")
        fixtures.git(self.origin, "tag", "-a", "v0.0.1", "-m", "Release 0.0.1")
        (self.origin / "work.txt").write_text("eligible release work\n")
        fixtures.git(self.origin, "add", "work.txt")
        fixtures.git(self.origin, "commit", "-qm", "work since release")
        fixtures.git(self.origin, "checkout", "-q", "agent/9")
        fixtures.git(self.origin, "rebase", "main")
        fixtures.git(self.origin, "checkout", "-q", "main")
        module = self.dispatcher("tank")
        module.cfg.release_auto = True
        module.cfg.release_host = "tank"
        module.cfg.release_version_file = "version.py"
        module.cfg.release_min_tickets = 1
        self.claim("tank")
        self.approve(module)
        run_release = release.run
        self.main_context(module)
        with mock.patch.object(release, "run", new=run_release), \
                mock.patch.object(release, "measure", return_value={
                    "tickets": 1, "human_rate": 0.0, "first_pass": 1.0,
                }), \
                mock.patch.object(release, "_pulls", return_value=[]), \
                mock.patch.object(release, "ci_passes", return_value=True), \
                mock.patch.object(release, "gate_passes", return_value=True), \
                mock.patch.object(release, "_open_pull", return_value={"number": 7}) as opened:
            self.assertEqual(module.main(["--land-only"]), 0)
        opened.assert_not_called()
        self.assertEqual(
            fixtures.git(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads/release/"),
            "",
        )
        self.assertTrue(self.github.merged)
        self.assertEqual(fixtures.git(self.origin, "show", "main:feature.txt"), "feature")

    def test_land_only_merges_while_ticket_pool_waits_for_gate(self):
        module = self.dispatcher("tank")
        self.claim("tank")
        head = self.approve(module)
        entered, release = threading.Event(), threading.Event()
        errors = []
        issue = {"number": 10, "title": "long gate", "body": "unbound",
                 "labels": [], "assignees": []}

        def gate(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the ticket gate")
            return True, "gate passed"

        def work(issue, budget_min, dry_run):
            with module.ticket_lock(10).open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                issue["_factory_admitted"].set()
                module.run_gate(module.ROOT, 10)

        def tickets():
            try:
                module.ticket_pass(90, False)
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(module, "frontier", return_value=[issue]), \
                mock.patch.object(module, "fairness_session", return_value={}), \
                mock.patch.object(module, "process_ticket", side_effect=work), \
                mock.patch.object(module, "run_gate", side_effect=gate), \
                mock.patch.object(module, "pin_root", return_value=[]), \
                mock.patch.object(config, "load", return_value=module.cfg), \
                mock.patch.object(config, "engine_commit", return_value=None), \
                mock.patch.object(config, "engine_target", return_value=None), \
                mock.patch.object(module, "github_preflight", return_value=None), \
                mock.patch.object(module, "worker_health_pass") as health:
            pool = threading.Thread(target=tickets)
            pool.start()
            try:
                self.assertTrue(entered.wait(2), "ticket gate never started")
                self.assertTrue(pool.is_alive())
                self.assertEqual(module.main(["--land-only"]), 0)
                self.assertTrue(self.github.merged)
                self.assertEqual(fixtures.git(self.origin, "show", "main:feature.txt"), "feature")
                merged = [row for row in lifecycle.read_events(module.EVENTS)
                          if row.get("event") == "merged"]
                self.assertEqual([row["head"] for row in merged], [head])
                self.assertTrue(pool.is_alive(), "landing waited for ticket pool shutdown")
                self.assertEqual(module.active_tickets(), [10])
                health.assert_not_called()
            finally:
                release.set()
                pool.join(2)
            self.assertFalse(pool.is_alive())
            self.assertEqual(errors, [])

    def test_land_only_preserves_foreign_claim_and_host_boundaries(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        self.approve(module)
        self.claim("ultron")
        self.assertEqual(module.main(["--land-only"]), 0)
        self.assertFalse(self.github.merged)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "checks"]
                             for cmd in self.commands["tank"]))
        self.commands["tank"].clear()
        self.reads["tank"].clear()
        module.cfg.land_host = "ultron"
        self.assertEqual(module.main(["--land-only"]), 0)
        self.assertEqual(self.commands["tank"], [])
        self.assertEqual(self.reads["tank"], [])

    def test_land_only_requires_sha_bound_approval(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        self.assertEqual(module.main(["--land-only"]), 0)
        self.assertFalse(self.github.merged)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        rows = lifecycle.read_events(module.EVENTS)
        self.assertTrue(any(row.get("event") == "escalate"
                            and row.get("code") == "approval_missing" for row in rows))

    def test_land_only_waits_for_exact_head_ci(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        head = self.approve(module)
        with mock.patch.object(module, "pr_checks", return_value=[
            {"name": "ci", "bucket": "pending"},
        ]) as checks:
            self.assertEqual(module.main(["--land-only"]), 0)
        checks.assert_called_once_with(102, head)
        self.assertFalse(self.github.merged)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_land_only_refreshes_stale_head_instead_of_merging(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        self.approve(module)
        (self.origin / "main.txt").write_text("moved main")
        fixtures.git(self.origin, "add", "main.txt")
        fixtures.git(self.origin, "commit", "-qm", "main moved")
        with mock.patch.object(module, "refresh_pr_branch", return_value=True) as refresh:
            self.assertEqual(module.main(["--land-only"]), 0)
        refresh.assert_called_once_with(9, 102, False, main_head=fixtures.git(self.origin, "rev-parse", "main"))
        self.assertFalse(self.github.merged)

    def test_land_only_skips_contended_merge_lock_without_waiting(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        self.approve(module)
        locks = module.FACTORY / "locks"
        locks.mkdir(exist_ok=True)
        with (locks / "merge.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.commands["tank"].clear()
            self.reads["tank"].clear()
            self.assertEqual(module.main(["--land-only"]), 0)
        self.assertFalse(self.github.merged)
        self.assertEqual(self.commands["tank"], [])
        self.assertEqual(self.reads["tank"], [])

    def test_land_only_dry_run_and_stale_engine_skip_ticket_stages(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        with mock.patch.object(module, "sync_pass") as sync, \
                mock.patch.object(module, "merge_pass_locked") as merge:
            self.assertEqual(module.main(["--land-only", "--dry-run"]), 0)
            sync.assert_called_once_with(True)
            merge.assert_called_once_with(True)
        self.assertFalse(module.FACTORY.exists())
        module.cfg.engine_yield_for_update = True
        with mock.patch.object(config, "engine_commit", return_value="a" * 40), \
                mock.patch.object(config, "engine_target", return_value="b" * 40), \
                mock.patch.object(module, "land_pass") as land:
            self.assertEqual(module.main(["--land-only"]), 0)
            land.assert_called_once_with(False)

    def test_land_only_cannot_bypass_preflight_or_dirty_root(self):
        module = self.dispatcher("tank")
        self.main_context(module)
        with mock.patch.object(module, "github_preflight", return_value=1), \
                mock.patch.object(module, "land_pass") as land:
            self.assertEqual(module.main(["--land-only"]), 1)
            land.assert_not_called()
        with mock.patch.object(module, "pin_root", return_value=["dirty.txt"]), \
                mock.patch.object(config, "repo_root", return_value=module.ROOT), \
                mock.patch.object(module, "land_pass") as land:
            self.assertEqual(module.main(["--land-only"]), 1)
            land.assert_not_called()

    def test_land_only_rejects_ticket_and_public_help_describes_mode(self):
        module = self.dispatcher("tank")
        with self.assertRaises(SystemExit) as error:
            module.main(["--land-only", "--ticket", "9"])
        self.assertEqual(error.exception.code, 2)
        result = subprocess.run(
            [sys.executable, "-m", "factory", "dispatch", "--help"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--land-only", result.stdout)


class LandingUnitTest(unittest.TestCase):
    def test_two_minute_timer_has_independent_service_and_dispatch_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config.Config(Path(directory), "acme/widgets")
            cfg.install = {"env": {"BASE": "shared"}, "python": "/venv with space/bin/python",
                           "dispatch_env": {"GH_CONFIG_DIR": "/bot/gh"}}
            units = onboard.units(cfg, "10min", "127.0.0.1")
        service = units[f"{cfg.unit}-land.service"]
        timer = units[f"{cfg.unit}-land.timer"]
        self.assertIn('ExecStart="/venv with space/bin/python" -P -m factory dispatch --land-only\n', service)
        self.assertIn('ExecCondition="/venv with space/bin/python" -P -m factory drain-check\n', service)
        self.assertIn("Type=oneshot\n", service)
        self.assertIn(f"WorkingDirectory={cfg.root}\n", service)
        self.assertIn("Environment=BASE=shared\nEnvironment=GH_CONFIG_DIR=/bot/gh\n", service)
        self.assertNotIn("/bot/gh", units[f"{cfg.unit}-dashboard.service"])
        self.assertIn("OnBootSec=2min\nOnUnitInactiveSec=2min\n", timer)
        self.assertIn("WantedBy=timers.target\n", timer)
        self.assertNotIn("Requires=", service)
        self.assertNotIn("After=", service)
        self.assertNotIn("Conflicts=", service)


class LandingInstallTest(unittest.TestCase):
    setUp = install_fixtures.InstallStateTest.setUp
    existing = install_fixtures.InstallStateTest.existing
    command = install_fixtures.InstallStateTest.command
    install = install_fixtures.InstallStateTest.install

    def test_fresh_landing_timer_is_enabled_alongside_ticket_timer(self):
        self.install()
        name = f"{self.cfg.unit}-land.timer"
        self.assertTrue((self.udir / name).is_file())
        self.assertTrue((self.udir / f"{self.cfg.unit}-land.service").is_file())
        self.assertIn(["systemctl", "--user", "enable", "--now", name], self.calls)

    def test_paused_landing_timer_stays_paused_independently(self):
        name = f"{self.cfg.unit}-land.timer"
        self.existing(name, "disabled", "inactive")
        output = self.install()
        self.assertIn(f"left paused {name}", output)
        self.assertNotIn(["systemctl", "--user", "enable", "--now", name], self.calls)
        self.assertIn(["systemctl", "--user", "enable", "--now", self.timer], self.calls)
        self.install("--enable")
        self.assertIn(["systemctl", "--user", "enable", "--now", name], self.calls)


if __name__ == "__main__":
    unittest.main()
