"""#517: recover sole-test gate failures only after that test file changes on main."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle
from factory import gate as factory_gate
from tests.test_gate import gate
from tests.test_refresh_conflict import FakeGitHub, build_fork, git


class RecoveryGitHub(FakeGitHub):
    def __init__(self, origin, real_run):
        super().__init__(origin, real_run)
        self.comments = []
        self.fail_write = None
        self.apply_failed_write = False

    def gh_json(self, args):
        if args[0] == "api" and args[1].endswith("/issues/9/comments"):
            return [self.comments]
        return super().gh_json(args)

    def run(self, cmd, *args, **kwargs):
        write = cmd[1:3] if cmd[0] == "gh" else []
        failed = self.fail_write == write
        if failed:
            self.fail_write = None
        if failed and not self.apply_failed_write:
            self.calls.append(cmd)
            result = subprocess.CompletedProcess(cmd, 1, "", "provider unavailable")
        else:
            result = super().run(cmd, *args, **kwargs)
            if write == ["issue", "comment"]:
                self.comments.append({"body": cmd[cmd.index("--body") + 1]})
        if failed:
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, cmd, stderr="provider unavailable")
            return subprocess.CompletedProcess(cmd, 1, "", "provider unavailable")
        return result


class MainTestRequeueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(subprocess.check_output(["mktemp", "-d"], text=True).strip())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root, self.origin = build_fork(self.tmp)
        (self.origin / ".factory.toml").write_text(
            '[repo]\nslug = "acme/widgets"\n'
            '[[gate.check]]\nname = "test"\n'
            f'run = [{json.dumps(sys.executable)}, "-m", "unittest", "discover", "-s", "tests"]\n'
        )
        (self.origin / "tests").mkdir()
        self.test_path = "tests/test_known.py"
        self.test_id = "test_known.Known.test_bad"
        (self.origin / self.test_path).write_text(
            "import unittest\nclass Known(unittest.TestCase):\n"
            "    def test_bad(self): self.assertTrue(False)\n"
            "    def test_good(self): self.assertTrue(True)\n"
        )
        git(self.origin, "add", ".")
        git(self.origin, "commit", "-qm", "known failing test")
        self.main = git(self.origin, "rev-parse", "HEAD")
        git(self.origin, "checkout", "-qb", "agent/9")
        (self.origin / "feature.txt").write_text("retained implementation\n")
        git(self.origin, "add", "feature.txt")
        git(self.origin, "commit", "-qm", "agent work")
        git(self.origin, "checkout", "-q", "main")
        git(self.root, "fetch", "-q", "origin")
        git(self.root, "merge", "-q", "--ff-only", "origin/main")
        self.cfg = config.Config(root=self.root, repo="acme/widgets", review_rounds=0)
        dispatch.configure(self.cfg)
        self.github = RecoveryGitHub(self.origin, dispatch.run)
        self.addCleanup(mock.patch.stopall)
        mock.patch.multiple(dispatch, gh_json=self.github.gh_json, run=self.github.run).start()
        self.wt = dispatch.ensure_worktree(9)
        (self.wt / ".factory").mkdir(exist_ok=True)
        self.log = dispatch.LOGS / "9.log"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text("worker exhausted retries\n")

    def rows(self, event):
        return [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == event]

    def park(self, extra_failure=False, other_test=False, report_transform=None):
        if other_test:
            with (self.wt / self.test_path).open("a") as stream:
                stream.write("    def test_other(self): self.fail('other failure')\n")
            git(self.wt, "add", self.test_path)
            git(self.wt, "commit", "-qm", "second failure")
        if extra_failure:
            with (self.wt / ".factory.toml").open("a") as stream:
                stream.write('\n[[gate.check]]\nname = "other"\n'
                             f'run = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(1)"]\n')
            git(self.wt, "add", ".factory.toml")
            git(self.wt, "commit", "-qm", "another check")
            (self.root / ".factory.toml").write_text((self.wt / ".factory.toml").read_text())
        code, out, report = gate(self.wt)
        self.assertEqual(code, 1, out + report)
        self.assertIn("- test: FAIL", report, out)
        if report_transform:
            report = report_transform(report)
        (self.wt / ".factory" / "gate-report-9.md").write_text(report)
        dispatch.escalate(9, "gate failed 3 times", self.log, code="gate_failed")
        return report

    def advance(self, path, text="main changed\n"):
        (self.origin / path).write_text(text)
        git(self.origin, "add", path)
        git(self.origin, "commit", "-qm", "main file change")
        return git(self.origin, "rev-parse", "HEAD")

    def recover(self):
        dispatch.requeue_parked_tests(False)

    def recovery_comments(self):
        return [row["body"] for row in self.github.comments if "factory-test-requeue" in row["body"]]

    def test_sole_failure_recovers_only_after_test_file_change_without_round(self):
        report = self.park()
        [marker] = [json.loads(line.removeprefix("Parked test: "))
                    for line in report.splitlines() if line.startswith("Parked test: ")]
        self.assertEqual(marker, {"test": self.test_id, "path": self.test_path,
                                  "main": self.main, "head": git(self.wt, "rev-parse", "HEAD")})
        self.assertEqual(len(self.rows("parked-test")), 1)
        self.recover()
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.advance("unrelated.txt")
        self.recover()
        self.assertEqual(self.recovery_comments(), [])
        changed = self.advance(self.test_path, "# fixed on main\n")
        self.recover()
        self.recover()
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_HUMAN, self.github.issue_labels)
        [comment] = self.recovery_comments()
        self.assertIn(self.test_id, comment)
        self.assertIn(changed, comment)
        self.assertEqual(len(self.rows("test-requeue")), 1)
        self.assertEqual(len(self.rows("escalate")), 1)
        self.assertEqual(self.rows("manager"), [])
        self.assertEqual(self.rows("generation"), [])
        dispatch._ESCALATED.clear()
        self.assertTrue(dispatch.observe_owner_requeue(9, self.github.issue()))
        self.assertEqual(self.rows("generation"), [])
        self.assertEqual(dispatch._review_rounds_used(9), 0)
        self.assertIn("rebase", dispatch.refresh_requeue_context(9))
        self.assertEqual((self.wt / "feature.txt").read_text(), "retained implementation\n")

    def assert_worker_host_recovers(self, pinned):
        self.park()
        changed = self.advance(self.test_path, "# fixed on main\n")
        self.cfg.host_name = "ultron"
        self.cfg.land_host = "tank"
        if pinned:
            self.github.issue_labels.add("host:ultron")
        with (
            mock.patch.object(dispatch, "host_claims", return_value=[]),
            mock.patch.object(dispatch, "active_tickets", return_value=list(range(dispatch.MAX_ACTIVE))),
            mock.patch.object(dispatch, "sync_pass") as sync,
        ):
            dispatch.land_pass(False)
            dispatch.ticket_pass(1, False)
        sync.assert_not_called()
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        self.assertNotIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.assertIn(changed, self.recovery_comments()[0])
        self.assertEqual(len(self.rows("test-requeue")), 1)
        self.assertEqual(self.rows("generation"), [])
        self.assertEqual(self.rows("manage"), [])

    def test_non_land_worker_recovers_its_local_unpinned_parked_ticket(self):
        self.assert_worker_host_recovers(pinned=False)

    def test_non_land_worker_recovers_its_local_host_pinned_parked_ticket(self):
        self.assert_worker_host_recovers(pinned=True)

    def test_test_plus_another_failure_stays_parked(self):
        self.park(extra_failure=True)
        self.advance(self.test_path, "# fixed\n")
        self.recover()
        self.assertEqual(self.rows("parked-test"), [])
        self.assertEqual(self.recovery_comments(), [])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)

    def test_two_failed_tests_stay_parked(self):
        self.park(other_test=True)
        self.advance(self.test_path, "# fixed\n")
        self.recover()
        self.assertEqual(self.rows("parked-test"), [])
        self.assertEqual(self.recovery_comments(), [])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)

    def test_provider_write_failures_retry_without_duplicate_requeue_comments(self):
        self.park()
        changed = self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "edit"]
        self.recover()
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.advance(self.test_path, "# another main change while retrying\n")
        self.recover()
        self.recover()
        [comment] = self.recovery_comments()
        self.assertIn(changed, comment)
        self.assertEqual(len(self.rows("test-requeue")), 1)
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)

    def test_pending_label_retry_survives_next_dispatch_pass(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "edit"]
        self.recover()
        self.assertEqual(len(self.rows("test-requeue-pending")), 1)
        dispatch._ESCALATED.clear()
        dispatch.configure(self.cfg)
        self.recover()
        self.assertEqual(len(self.recovery_comments()), 1)
        self.assertEqual(len(self.rows("test-requeue")), 1)
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)

    def test_missing_gate_marker_does_not_park_recovery_evidence(self):
        self.park(report_transform=lambda report: "\n".join(
            line for line in report.splitlines() if not line.startswith("Parked test: ")))
        self.assertEqual(self.rows("parked-test"), [])

    def test_stale_gate_marker_does_not_park_recovery_evidence(self):
        def stale(report):
            lines = []
            for line in report.splitlines():
                if line.startswith("Parked test: "):
                    marker = json.loads(line.removeprefix("Parked test: "))
                    marker["head"] = self.main
                    line = "Parked test: " + json.dumps(marker)
                lines.append(line)
            return "\n".join(lines)
        self.park(report_transform=stale)
        self.assertEqual(self.rows("parked-test"), [])

    def test_partial_test_output_does_not_park_recovery_evidence(self):
        command = f"print('FAIL: test_bad ({self.test_id})'); raise SystemExit(1)"
        (self.root / ".factory.toml").write_text(
            '[repo]\nslug = "acme/widgets"\n[[gate.check]]\nname = "test"\n'
            f'run = [{json.dumps(sys.executable)}, "-c", {json.dumps(command)}]\n'
        )
        self.park()
        self.assertEqual(self.rows("parked-test"), [])

    def test_comment_timeout_after_provider_applies_write_is_repeat_safe(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "comment"]
        self.github.apply_failed_write = True
        self.recover()
        self.recover()
        self.assertEqual(len(self.recovery_comments()), 1)
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)

    def test_comment_failure_before_write_retries(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "comment"]
        self.recover()
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.recover()
        self.assertEqual(len(self.recovery_comments()), 1)
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)

    def test_label_timeout_after_provider_applies_write_is_repeat_safe(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "edit"]
        self.github.apply_failed_write = True
        self.recover()
        self.recover()
        self.assertEqual(len(self.recovery_comments()), 1)
        self.assertEqual(len(self.rows("test-requeue")), 1)

    def test_new_failure_or_owner_hold_does_not_release_old_evidence(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.issue_labels.add("factory-held")
        self.recover()
        self.assertEqual(self.recovery_comments(), [])
        self.github.issue_labels.remove("factory-held")
        dispatch.record("escalate", ticket=9, code="review_revise", reason="another failure")
        self.recover()
        self.assertEqual(self.recovery_comments(), [])

    def test_pytest_failure_message_ending_in_bracket_preserves_recovery_id(self):
        test_id = "tests/test_known.py::Known::test_bad[value with spaces]"
        self.assertEqual(factory_gate.failed_test_ids(
            f"FAILED {test_id} - AssertionError: expected [value]\n1 failed in 0.1s\n"
        ), [test_id])

    def test_pytest_parameter_recovery_comment_retains_full_id(self):
        test_id = "tests/test_known.py::Known::test_bad[value with spaces]"
        command = (
            f"print('FAILED {test_id} - AssertionError: expected [value]'); "
            "print('1 failed in 0.1s'); raise SystemExit(1)"
        )
        (self.root / ".factory.toml").write_text(
            '[repo]\nslug = "acme/widgets"\n[[gate.check]]\nname = "test"\n'
            f'run = [{json.dumps(sys.executable)}, "-c", {json.dumps(command)}]\n'
        )
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.recover()
        [comment] = self.recovery_comments()
        self.assertIn(f"`{test_id}`", comment)

    def test_failed_provider_write_does_not_abort_landing_pass(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        self.github.fail_write = ["issue", "edit"]
        provider = self.github.gh_json
        listed = []

        def read(args):
            if args[:2] == ["pr", "list"]:
                listed.append(True)
                return []
            return provider(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=read):
            dispatch.merge_pass_locked(False)
        self.assertEqual(listed, [True])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.recover()
        self.assertEqual(len(self.recovery_comments()), 1)

    def test_provider_comment_read_failure_defers_without_writes(self):
        self.park()
        self.advance(self.test_path, "# fixed\n")
        provider = self.github.gh_json

        def read(args):
            if args[0] == "api" and args[1].endswith("/issues/9/comments"):
                raise subprocess.CalledProcessError(1, args)
            return provider(args)

        with mock.patch.object(dispatch, "gh_json", side_effect=read):
            self.recover()
        self.assertEqual(self.recovery_comments(), [])
        self.assertIn(config.LABEL_HUMAN, self.github.issue_labels)
        self.recover()
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)

    def test_real_gate_recovery_smoke_rebases_retained_work_and_passes(self):
        self.park()
        self.advance("unrelated.txt")
        self.recover()
        self.assertEqual(self.recovery_comments(), [])
        self.advance(self.test_path, (self.origin / self.test_path).read_text().replace(
            "self.assertTrue(False)", "self.assertTrue(True)"))
        self.recover()
        self.assertIn(config.LABEL_AGENT, self.github.issue_labels)
        git(self.wt, "fetch", "origin")
        git(self.wt, "rebase", "origin/main")
        code, out, report = gate(self.wt)
        self.assertEqual(code, 0, out + report)
        self.assertIn("- test: PASS", report)
        self.assertEqual((self.wt / "feature.txt").read_text(), "retained implementation\n")


class SoleFailedTestEvidenceTest(unittest.TestCase):
    test_id = "test_known.Known.test_bad"
    path = "tests/test_known.py"
    source = "class Known:\n    def test_bad(self): assert False\n"
    failure = f"FAIL: test_bad ({test_id})\n"

    def classify(self, output, *, paths=None, tree_error="", main_exists=True):
        tests = {}
        for path in paths if paths is not None else [self.path]:
            tests.update(factory_gate._python_tests(path, self.source))
        with (
            mock.patch.object(factory_gate, "_tests_at", return_value=(tests, tree_error)),
            mock.patch.object(factory_gate, "timed", return_value=subprocess.CompletedProcess(
                [], 0 if main_exists else 1, "", "")),
        ):
            return factory_gate.sole_failed_test(
                [("test", "FAIL", output)], "main-commit", "head-commit")

    def test_only_complete_single_failure_evidence_is_recoverable(self):
        pytest_failure = "FAILED tests/test_known.py::Known::test_bad - AssertionError\n"
        cases = {
            "unittest failure": (self.failure + "FAILED (failures=1)\n", self.test_id),
            "unittest error": (
                f"ERROR: test_bad ({self.test_id})\nFAILED (errors=1)\n", self.test_id),
            "pytest failure": (pytest_failure + "1 failed in 0.1s\n",
                               "tests/test_known.py::Known::test_bad"),
            "missing unittest summary": (self.failure, None),
            "incomplete unittest summary": (self.failure + "FAILED (failures=\n", None),
            "zero unittest failures": (self.failure + "FAILED (failures=0)\n", None),
            "unexpected success and failure": (
                self.failure + "FAILED (failures=1, unexpected successes=1)\n", None),
            "multiple unittest summaries": (
                self.failure + "FAILED (failures=1)\nFAILED (failures=1)\n", None),
            "missing failed id": ("FAILED (failures=1)\n", None),
            "multiple failed ids": (
                self.failure + "FAIL: test_other (test_known.Known.test_other)\n"
                "FAILED (failures=2)\n", None),
            "multiple ids despite sole summary": (
                self.failure + "FAIL: test_other (test_known.Known.test_other)\n"
                "FAILED (failures=1)\n", None),
            "missing pytest summary": (pytest_failure, None),
            "incomplete pytest summary": (pytest_failure + "1 fail", None),
            "pytest failure and collection error": (
                pytest_failure + "1 failed, 1 error in 0.1s\n", None),
            "multiple pytest summaries": (
                pytest_failure + "1 failed in 0.1s\n1 failed in 0.2s\n", None),
            "timed out after summary": (
                self.failure + "FAILED (failures=1)\ncheck timed out\n", None),
            "missing result record after summary": (
                self.failure + "FAILED (failures=1)\nunittest result record unavailable\n", None),
        }
        for name, (output, test_id) in cases.items():
            with self.subTest(name=name):
                expected = None if test_id is None else {
                    "test": test_id, "path": self.path,
                    "main": "main-commit", "head": "head-commit",
                }
                self.assertEqual(self.classify(output), expected)

    def test_recovery_requires_an_unambiguous_test_in_an_existing_main_file(self):
        output = self.failure + "FAILED (failures=1)\n"
        cases = {
            "unmapped test": {"paths": ["tests/test_other.py"]},
            "ambiguous discovery module": {
                "paths": ["tests/unit/test_known.py", "tests/integration/test_known.py"]},
            "unreadable head tree": {"tree_error": "missing git object"},
            "test added only on branch": {"main_exists": False},
        }
        for name, kwargs in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(self.classify(output, **kwargs))
