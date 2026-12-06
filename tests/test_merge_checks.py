"""Merge admission uses required CI, not an advisory rollup."""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class MergeChecksTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        dispatch.configure(config.Config(root=Path(temp.name), repo="acme/widgets", signoff=False))
        self.head = "a" * 40
        self.pr = {"number": 70, "headRefName": "agent/7", "headRefOid": self.head,
                   "baseRefName": "main", "isDraft": False, "state": "OPEN",
                   "labels": [{"name": "factory-approved"}], "reviewDecision": "APPROVED",
                   "title": "feature"}
        self.required = [{"name": "unit", "bucket": "pass", "link": ""}]
        self.all_checks = [*self.required, {"name": "GPU", "bucket": "pending", "link": ""}]
        self.commands = []
        self.job = {
            "head_sha": self.head, "status": "queued", "conclusion": None,
            "created_at": (datetime.now(UTC) - timedelta(hours=7)).isoformat(),
            "runner_name": None, "runner_id": None, "steps": [],
            "labels": ["self-hosted", "linux", "mi300x"],
        }
        self.inventory = [{"total_count": 0, "runners": []}]
        self.org_inventory = [{"total_count": 0, "runners": []}]
        self.groups = [{"total_count": 1, "runner_groups": [{"id": 9}]}]
        self.owner_type = "User"
        self.errors = {}
        self.required_error = None
        self.sequence = None
        self.enterContext(mock.patch.object(dispatch, "gh_json", side_effect=self.query))
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self.run_command))
        self.enterContext(mock.patch.object(dispatch, "_required_ci", return_value=[]))
        self.enterContext(mock.patch.object(dispatch, "cleanup_after_merge"))
        self.escalate = self.enterContext(mock.patch.object(dispatch, "escalate"))
        for row in (
            {"event": "attempt", "gate": "PASS", "actual_head": self.head},
            {"event": "review", "verdict": "APPROVE", "accepted": True, "actual_head": self.head},
            {"event": "approved", "pr": 70, "gate_head": self.head, "review_head": self.head},
        ):
            lifecycle.append(dispatch.EVENTS, {"ticket": 7, "head": self.head, **row})

    def query(self, args):
        if args[:2] == ["pr", "list"]:
            return [self.pr]
        if args[:2] == ["pr", "view"]:
            return self.pr
        if args[:2] == ["issue", "view"]:
            return {"labels": []}
        if args[0] == "api" and "/compare/" in args[1]:
            return {"behind_by": 0}
        raise AssertionError(args)

    def run_command(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] == ["gh", "api"]:
            endpoint = cmd[2]
            if endpoint in self.errors:
                if kwargs.get("check", True):
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "forbidden")
            if endpoint.endswith("/jobs/456"):
                value = self.job
            elif endpoint == "repos/acme/widgets":
                value = {"owner": {"type": self.owner_type}}
            elif endpoint == "repos/acme/widgets/actions/runners?per_page=100":
                self.assertIn("--paginate", cmd)
                self.assertIn("--slurp", cmd)
                value = self.inventory
            elif endpoint == "orgs/acme/actions/runner-groups?per_page=100&visible_to_repository=widgets":
                self.assertIn("--paginate", cmd)
                self.assertIn("--slurp", cmd)
                value = self.groups
            elif endpoint == "orgs/acme/actions/runner-groups/9/runners?per_page=100":
                self.assertIn("--paginate", cmd)
                self.assertIn("--slurp", cmd)
                value = self.org_inventory
            else:
                raise AssertionError(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")
        if cmd[:3] == ["gh", "pr", "checks"]:
            if "--required" in cmd:
                if self.required_error:
                    code, stdout = self.required_error
                    if kwargs.get("check", True):
                        raise subprocess.CalledProcessError(code, cmd)
                    return subprocess.CompletedProcess(cmd, code, stdout, "unavailable")
                if self.required is None:
                    if kwargs.get("check", True):
                        raise subprocess.CalledProcessError(1, cmd)
                    return subprocess.CompletedProcess(cmd, 1, "", "no required checks reported on the 'main' branch")
                rows = next(self.sequence) if self.sequence is not None else self.required
            else:
                rows = self.all_checks
            code = 8 if any(c["bucket"] == "pending" for c in rows) else 0
            if code and kwargs.get("check", True):
                raise subprocess.CalledProcessError(code, cmd)
            return subprocess.CompletedProcess(cmd, code, json.dumps(rows), "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def merged(self):
        return any(cmd[:3] == ["gh", "pr", "merge"] for cmd in self.commands)

    def test_merge_uses_required_checks_and_ignores_pending_nonrequired(self):
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())
        self.escalate.assert_not_called()

    def gpu(self, bucket="pending"):
        return {"name": "GPU", "bucket": bucket,
                "link": "https://github.com/acme/widgets/actions/runs/123/job/456"}

    def artifact_checks(self):
        decisions = [row for row in lifecycle.read_events(dispatch.EVENTS)
                     if row.get("event") == "decision" and row.get("stage") == "merge"]
        reference = next(item for item in decisions[-1]["inputs"] if item["kind"] == "ci_checks")
        data = (dispatch.ROOT / reference["ref"]).read_bytes()
        self.assertIn(hashlib.sha256(data).hexdigest(), reference["summary"])
        return json.loads(data)

    def test_advisory_pending_and_failure_never_withdraw_approval(self):
        dispatch.cfg.merge_advisory_checks = ["E2E tests (*"]
        self.required = None
        for bucket in ("pending", "fail", "cancel"):
            with self.subTest(bucket=bucket):
                self.commands.clear()
                self.all_checks = [{"name": "unit", "bucket": "pass"},
                                   {"name": "E2E tests (GPU)", "bucket": bucket}]
                dispatch.merge_pass_locked(False)
                self.assertTrue(self.merged())
                self.assertFalse(any("--remove-label" in cmd for cmd in self.commands))
                self.escalate.assert_not_called()
                ignored = self.artifact_checks()[1]
                self.assertEqual((ignored["bucket"], ignored["original_bucket"]), ("advisory", bucket))

    def test_required_pending_and_failure_are_not_advisory(self):
        dispatch.cfg.merge_advisory_checks = ["*"]
        for bucket in ("pending", "fail"):
            with self.subTest(bucket=bucket):
                self.commands.clear()
                self.escalate.reset_mock()
                self.required = [{"name": "required", "bucket": bucket}]
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())
                if bucket == "fail":
                    self.assertEqual(self.escalate.call_args.kwargs["code"], "ci_failed")
                    self.assertTrue(any("--remove-label" in cmd for cmd in self.commands))
                else:
                    self.escalate.assert_not_called()

    def test_proven_starvation_skips_without_rerun_or_escalation(self):
        self.required = None
        for bucket in ("pending", "cancel"):
            with self.subTest(bucket=bucket):
                self.commands.clear()
                self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu(bucket)]
                if bucket == "cancel":
                    self.job.update(status="completed", conclusion="cancelled")
                dispatch.merge_pass_locked(False)
                self.assertTrue(self.merged())
                self.escalate.assert_not_called()
                self.assertFalse(any(cmd[:3] == ["gh", "run", "rerun"] for cmd in self.commands))
                skipped = self.artifact_checks()[1]
                self.assertEqual(skipped["bucket"], "skipped-infra")
                self.assertEqual((skipped["run"], skipped["job"]), (123, 456))
                self.assertEqual(skipped["reason"], "no matching registered runner")

    def test_nonmatching_registered_runner_still_proves_starvation(self):
        self.required = None
        self.inventory = [{"total_count": 1, "runners": [
            {"labels": [{"name": name} for name in ("self-hosted", "linux", "w7900")]}]}]
        self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())
        self.assertEqual(self.artifact_checks()[1]["bucket"], "skipped-infra")

    def test_matching_repository_or_visible_org_runner_prevents_skip(self):
        labels = [{"name": label.upper()} for label in self.job["labels"]]
        for organization in (False, True):
            with self.subTest(organization=organization):
                self.commands.clear()
                self.owner_type = "Organization" if organization else "User"
                matching = [{"total_count": 1, "runners": [{"labels": labels}]}]
                self.inventory = [{"total_count": 0, "runners": []}] if organization else matching
                self.org_inventory = matching
                self.required = None
                self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())
                self.escalate.assert_not_called()

    def test_org_group_and_runner_pagination_are_complete(self):
        self.owner_type = "Organization"
        self.groups = [{"total_count": 1, "runner_groups": []},
                       {"total_count": 1, "runner_groups": [{"id": 9}]}]
        self.org_inventory = [{"total_count": 1, "runners": []},
                              {"total_count": 1, "runners": [{"labels": [
                                  {"name": label} for label in self.job["labels"]]}]}]
        self.required = None
        self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged())

    def test_inventory_errors_and_incomplete_pages_fail_closed(self):
        self.required = None
        self.owner_type = "Organization"
        self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
        endpoints = [
            "repos/acme/widgets/actions/jobs/456",
            "repos/acme/widgets/actions/runners?per_page=100",
            "repos/acme/widgets",
            "orgs/acme/actions/runner-groups?per_page=100&visible_to_repository=widgets",
            "orgs/acme/actions/runner-groups/9/runners?per_page=100",
        ]
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint):
                self.commands.clear()
                self.errors = {endpoint: True}
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())
                self.escalate.assert_not_called()
        self.errors = {}
        for inventory in ({}, [], [{"total_count": 1, "runners": []}],
                          [{"runners": []}], [{"total_count": 0, "runners": None}]):
            with self.subTest(inventory=inventory):
                self.inventory = inventory
                self.commands.clear()
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())

    def test_required_starvation_blocks_initial_and_final_recheck_even_after_escalation(self):
        starved = self.gpu()
        green = [{"name": "unit", "bucket": "pass"}]
        for final in (False, True):
            for already in (False, True):
                with self.subTest(final=final, already=already):
                    self.commands.clear()
                    self.escalate.reset_mock()
                    self.required = [starved] if not final else green
                    self.sequence = iter([green, [starved]]) if final else None
                    reason = ("PR #70: CI runner unavailable (GPU) in run 123; "
                              "blocks merge; `factory-approved` kept")
                    if already:
                        lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": 7,
                                                          "reason": reason, "code": "ci_runner"})
                    with mock.patch.object(dispatch, "runner_unavailable",
                                           wraps=dispatch.runner_unavailable) as unavailable:
                        dispatch.merge_pass_locked(False)
                    self.assertFalse(self.merged())
                    unavailable.assert_called_once()
                    if not already and not final:
                        self.assertEqual(self.escalate.call_args.kwargs["code"], "ci_runner")
                        self.assertIn("blocks merge", self.escalate.call_args.args[1])
                    rows = lifecycle.read_events(dispatch.EVENTS)
                    wait = [r for r in rows if r.get("event") == "lifecycle" and r.get("kind") == "wait"][-1]
                    self.assertEqual(wait["wait"]["reason"], "ci_runner")
                    self.assertFalse(any(cmd[:3] == ["gh", "run", "rerun"] for cmd in self.commands))

    def test_job_eligibility_and_timeout_boundaries(self):
        self.required = None
        original = dict(self.job)
        now = datetime(2026, 12, 5, tzinfo=UTC)
        for change in (
            {"head_sha": "other"}, {"status": "in_progress"}, {"status": "completed", "conclusion": "success"},
            {"runner_id": 1}, {"runner_name": "runner"},
            {"steps": [{"conclusion": "success"}]}, {"steps": [{"conclusion": None}]},
            {"labels": ["ubuntu-latest"]}, {"created_at": "bad"},
            {"created_at": "2026-12-05T00:00:00"}, {"steps": None}, {"labels": None},
            {"created_at": (now - timedelta(hours=6)).isoformat()},
            {"created_at": (now - timedelta(hours=5)).isoformat()},
        ):
            with self.subTest(change=change):
                self.job = {**original, **change}
                self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
                with mock.patch.object(dispatch, "datetime") as clock:
                    clock.now.return_value = now
                    clock.fromisoformat.side_effect = datetime.fromisoformat
                    rows = dispatch.pr_checks(70, self.head)
                self.assertEqual(rows[1]["bucket"], "pending")
        self.job = {**original, "created_at": (now - timedelta(hours=6, seconds=1)).isoformat()}
        with mock.patch.object(dispatch, "datetime") as clock:
            clock.now.return_value = now
            clock.fromisoformat.side_effect = datetime.fromisoformat
            self.assertEqual(dispatch.pr_checks(70, self.head)[1]["bucket"], "skipped-infra")

    def test_unreadable_required_checks_do_not_fall_back(self):
        for code, payload in ((1, ""), (1, '[{\"name\":\"unit\",\"bucket\":\"pass\"}]'),
                              (4, "[]"), (8, "not json"), (0, "null"),
                              (0, "[{}]"), (0, '[{\"name\":\"x\",\"bucket\":[]}]')):
            with self.subTest(code=code, payload=payload):
                self.commands.clear()
                self.required_error = (code, payload)
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())
                queries = [cmd for cmd in self.commands if cmd[:3] == ["gh", "pr", "checks"]]
                self.assertEqual(len(queries), 1)
                self.assertIn("--required", queries[0])

    def test_readiness_reports_same_ignored_policy_and_required_runner_wait(self):
        history = [{"event": "review-result", "pr": 70, "head": self.head, "verdict": "APPROVE"}]
        original = self.run_command

        def readiness_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"headRefOid": self.head}), "")
            return original(cmd, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=readiness_run):
            self.required = None
            self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
            dispatch.review_readiness(70, self.head, history)
            self.assertEqual(lifecycle.read_events(dispatch.EVENTS)[-1]["state"], "ready")
            self.required = [self.gpu()]
            dispatch.review_readiness(70, self.head, history)
            self.assertEqual(lifecycle.read_events(dispatch.EVENTS)[-1]["state"], "ci_runner")

    def test_ignored_checks_alone_cannot_establish_passing_ci(self):
        self.required = None
        dispatch.cfg.merge_advisory_checks = ["*"]
        self.all_checks = [self.gpu()]
        dispatch.merge_pass_locked(False)
        self.assertFalse(self.merged())

    def test_decision_artifacts_preserve_every_check_and_successive_writes(self):
        from factory import runtime_events, trace

        checks = [{"name": f"GPU {index} " + "界" * 500, "bucket": "advisory",
                   "link": "https://example.test/" + "x" * 300}
                  for index in range(201)]
        checks[0]["name"] = "ghp_" + "a" * 36
        ids = []
        for _ in range(2):
            with lifecycle.scope(dispatch.EVENTS, "merge-eligibility", ticket=7):
                ids.append(dispatch.record_merge_decision(
                    7, 70, "merge now", "required CI passed", self.head, self.head, checks,
                ))
            preserved = self.artifact_checks()
            self.assertEqual(len(preserved), 201)
            self.assertNotIn("ghp_", preserved[0]["name"])
            self.assertEqual(preserved[-1], checks[-1])
        self.assertNotEqual(*ids)
        decisions = [row for row in lifecycle.read_events(dispatch.EVENTS) if row.get("event") == "decision"]
        for row in decisions:
            trace.validate(row)
            self.assertLessEqual(len(json.dumps(row, ensure_ascii=False).encode()) + 1, runtime_events.ROW_LIMIT)
            reference = next(item for item in row["inputs"] if item["kind"] == "ci_checks")
            self.assertTrue((dispatch.ROOT / reference["ref"]).is_file())

    def test_visible_org_inventory_without_matching_runner_allows_merge(self):
        self.owner_type = "Organization"
        self.required = None
        self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu()]
        dispatch.merge_pass_locked(False)
        self.assertTrue(self.merged())
        self.assertEqual(self.artifact_checks()[1]["bucket"], "skipped-infra")
        self.escalate.assert_not_called()

    def test_required_check_becoming_pending_or_failed_at_final_check_blocks(self):
        green = [{"name": "unit", "bucket": "pass"}]
        for bucket in ("pending", "fail"):
            with self.subTest(bucket=bucket):
                self.commands.clear()
                self.escalate.reset_mock()
                self.sequence = iter([green, [{"name": "unit", "bucket": bucket}]])
                dispatch.merge_pass_locked(False)
                self.assertFalse(self.merged())
                if bucket == "fail":
                    self.assertEqual(self.escalate.call_args.kwargs["code"], "ci_failed")

    def test_promotion_accepts_ignored_checks_but_requires_a_pass(self):
        from factory import learn

        branch = "agent/lessons-test"
        pr = {"number": 70, "headRefName": branch, "headRefOid": self.head}
        events = [{"event": "gate", "branch": branch, "head": self.head, "gate": "PASS"},
                  {"event": "review-result", "pr": 70, "head": self.head, "verdict": "APPROVE"}]
        checks = [{"name": "unit", "bucket": "pass"},
                  {"name": "optional", "bucket": "advisory"},
                  {"name": "GPU", "bucket": "skipped-infra"}]
        with mock.patch.object(dispatch, "pr_checks", return_value=checks), \
                mock.patch.object(learn, "_promotion_blocked") as blocked:
            learn.promote(dispatch.cfg, pr, events, dry_run=True)
            blocked.assert_not_called()
        with mock.patch.object(dispatch, "pr_checks", return_value=checks[1:]), \
                mock.patch.object(learn, "_promotion_blocked") as blocked:
            learn.promote(dispatch.cfg, pr, events, dry_run=True)
            blocked.assert_called_once()

    def test_readiness_uses_one_strict_required_evidence_query(self):
        history = [{"event": "review-result", "pr": 70, "head": self.head, "verdict": "APPROVE"}]
        original = self.run_command

        def readiness_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"headRefOid": self.head}), "")
            return original(cmd, **kwargs)

        with mock.patch.object(dispatch, "run", side_effect=readiness_run), \
                mock.patch.object(dispatch, "_required_ci", return_value=[]) as evidence:
            dispatch.review_readiness(70, self.head, history)
        evidence.assert_called_once_with(70, expected=self.head, allow_behind=False)
        self.assertEqual(lifecycle.read_events(dispatch.EVENTS)[-1]["state"], "ready")

    def test_runner_inventory_is_reused_only_within_a_single_check_snapshot(self):
        self.required = None
        self.all_checks = [{"name": "unit", "bucket": "pass"}, self.gpu(),
                           {**self.gpu(), "name": "GPU second lane"}]
        rows = dispatch.pr_checks(70, self.head)
        self.assertEqual([r["bucket"] for r in rows], ["pass", "skipped-infra", "skipped-infra"])
        queries = [cmd for cmd in self.commands if "/actions/runners?" in cmd[2]]
        self.assertEqual(len(queries), 1)
        self.inventory = [{"total_count": 1, "runners": [{"labels": [
            {"name": label} for label in self.job["labels"]]}]}]
        self.assertEqual([r["bucket"] for r in dispatch.pr_checks(70, self.head)],
                         ["pass", "pending", "pending"])

    def test_dashboard_review_queue_consumes_new_check_buckets(self):
        from factory import dashboard

        pr = {**self.pr, "url": "https://github.com/acme/widgets/pull/70",
              "labels": {"nodes": [{"name": "needs-review"}]}, "reviewRequests": {"nodes": []}}
        review = {"event": "review-result", "pr": 70, "head": self.head, "verdict": "APPROVE"}
        for buckets, state, ci in (
            (["pass", "advisory", "skipped-infra", "skipping"], "ready", "pass"),
            (["pass", "infra"], "ci_runner", "infra"),
            (["pass", "fail", "infra"], "ci_failed", "fail"),
            (["advisory", "skipped-infra"], "ci_pending", "pending"),
        ):
            with self.subTest(buckets=buckets):
                readiness = {"event": "review-readiness", "pr": 70, "head": self.head,
                             "state": state, "checks": [{"bucket": b} for b in buckets]}
                [row] = dashboard.review_queue([pr], [review, readiness], "")
                self.assertEqual((row["state"], row["ci_state"]), (state, ci))
