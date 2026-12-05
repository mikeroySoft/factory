"""Exact-head owner verification never launches implementation or repair workers."""
import unittest
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_refresh_conflict as fixture


class VerifyDispatchTest(unittest.TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def requeue(self, head=None):
        self.github.assignees = []
        self.github.pr_labels = set()
        head = head or self.github.head()
        lifecycle.append(dispatch.EVENTS, {"event": "escalate", "ticket": 9, "reason": "stop", "code": "review_revise"})
        lifecycle.append(dispatch.EVENTS, {"event": "human-decision", "ticket": 9, "status": "success",
            "action": {"name": "requeue_agent", "args": {"number": 9, "intent": "verify", "head": head}}})
        return head

    def process(self):
        return dispatch.process_ticket(self.github.issue(), 30, False)

    def test_verify_runs_fresh_gates_two_reviews_and_exact_head_ci_without_worker(self):
        head = self.requeue()
        self.cfg.checks = [config.Check(name="mutation", run=["true"], when="pr")]
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "- mutation: PASS")) as gate, \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "review", wraps=dispatch.review) as review, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}]) as ci:
            self.process()
        worker.assert_not_called()
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(gate.call_args.kwargs["tier"], "pr")
        self.assertTrue(gate.call_args.kwargs["blocking_mutation"])
        self.assertEqual(review.call_count, 2)
        self.assertEqual([call.args[3] for call in review.call_args_list], [head, head])
        ci.assert_called_once_with(102, head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("attempt"), [])
        self.assertFalse(self.events("generation")[0]["worker_ran"])
        self.assertEqual(self.events("verify-gate")[0]["head"], head)

    def test_dispatch_refuses_changed_head_before_gate_or_worker(self):
        self.requeue("0" * 40)
        with self.patched(), mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")

    def test_failed_gate_never_repairs_or_bounces(self):
        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "failed")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "retry_gate_fixups") as repair:
            self.process()
        worker.assert_not_called()
        repair.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")

    def test_revise_never_starts_a_review_bounce(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "review", return_value=("REVISE", "required fix")), \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "review_revise")

    def test_non_green_exact_head_ci_prevents_approval(self):
        head = self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "pending"}]) as ci:
            self.process()
        worker.assert_not_called()
        ci.assert_called_once_with(102, head)
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "ci_failed")

    def test_head_changed_during_gate_refuses_reviews_and_approval(self):
        self.requeue()

        def changed(*args, **kwargs):
            fixture.git(self.origin, "checkout", "-q", "agent/9")
            fixture.git(self.origin, "commit", "-q", "--allow-empty", "-m", "racing push")
            fixture.git(self.origin, "checkout", "-q", "main")
            return True, "gate ok"

        with self.patched(), mock.patch.object(dispatch, "run_gate", side_effect=changed), \
                mock.patch.object(dispatch, "review") as review, \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        review.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_verify_does_not_require_an_available_worker(self):
        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "gate failed")) as gate, \
                mock.patch.object(dispatch, "fallback_worker", side_effect=AssertionError("worker selection forbidden")):
            self.process()
        gate.assert_called_once()
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")

    def test_verify_generation_never_refreshes_to_a_new_head(self):
        self.requeue()
        with self.patched():
            dispatch.observe_owner_requeue(9, self.github.issue())
            self.assertFalse(dispatch.refresh_pr_branch(9, 102, False))
        self.assertEqual(self.github.head(), self.approved_head)
        self.assertEqual(self.events("escalate")[-1]["code"], "verify_head_mismatch")

    def test_manager_fix_refuses_a_failed_verify_generation(self):
        from factory import manage

        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(False, "failed")):
            self.process()
        packet = self.cfg.factory / "manager-packet.md"
        packet.write_text("Repair the gate")
        with self.patched(), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "push_agent") as push, \
                self.assertRaisesRegex(ValueError, "verify"):
            manage.apply(9, self.github.issue(), "FIX", "", {
                "worker": "default", "guidance": "Repair the gate",
            }, packet)
        worker.assert_not_called()
        push.assert_not_called()
        self.assertEqual(self.events("attempt"), [])
        self.assertEqual(self.github.head(), self.approved_head)

    def test_manager_fix_refuses_verify_before_a_generation_is_opened(self):
        from factory import manage

        self.requeue()
        with self.patched(), mock.patch.object(dispatch, "worker_round") as worker, \
                self.assertRaisesRegex(ValueError, "verify"):
            manage.apply(9, self.github.issue(), "FIX", "", {
                "worker": "default", "guidance": "Repair the gate",
            }, self.cfg.factory / "unused-packet.md")
        worker.assert_not_called()
        self.assertEqual(self.events("generation"), [])

    def test_verify_without_escalation_history_cannot_fall_back_to_a_worker(self):
        self.requeue()
        [decision] = self.events("human-decision")
        dispatch.EVENTS.unlink()
        lifecycle.append(dispatch.EVENTS, decision)
        with self.patched(), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_owner_requeue_none_cannot_downgrade_verify_to_resume(self):
        from factory import generation

        self.requeue()
        with self.patched(), mock.patch.object(generation, "owner_requeue", return_value=None), \
                mock.patch.object(dispatch, "worker_round", side_effect=AssertionError("worker forbidden")) as worker, \
                mock.patch.object(dispatch, "run_gate") as gate:
            self.process()
        worker.assert_not_called()
        gate.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_skipped_checks_do_not_block_passing_exact_head_ci(self):
        head = self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[
                    {"name": "ci", "bucket": "pass"}, {"name": "optional", "bucket": "skipping"},
                ]) as ci:
            self.process()
        worker.assert_not_called()
        ci.assert_called_once_with(102, head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertTrue(self.events("verify-ci")[-1]["passed"])

    def test_only_skipped_checks_are_not_green_ci(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "gate ok")), \
                mock.patch.object(dispatch, "worker_round") as worker, \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "skipping"}]):
            self.process()
        worker.assert_not_called()
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)
        self.assertEqual(self.events("escalate")[-1]["code"], "ci_failed")


import json


class VerifyEvidenceTest(unittest.TestCase):
    setUp = fixture.RefreshConflictTest.setUp
    patched = fixture.RefreshConflictTest.patched
    events = fixture.RefreshConflictTest.events

    def requeue(self, head=None):
        self.github.assignees = []
        self.github.pr_labels = set()
        head = head or self.github.head()
        lifecycle.append(dispatch.EVENTS, {
            "event": "escalate", "ticket": 9, "reason": "stop", "code": "review_revise",
        })
        lifecycle.append(dispatch.EVENTS, {
            "event": "human-decision", "ticket": 9, "status": "success",
            "action": {"name": "requeue_agent", "args": {
                "number": 9, "intent": json.loads('"verify"'), "head": head,
            }},
        })
        return head

    def process(self):
        return dispatch.process_ticket(self.github.issue(), 30, False)

    def evidence(self, head):
        dynamic = lambda value: json.loads(json.dumps(value))
        return [
            {"event": "generation", "ticket": 9, "generation": 1,
             "intent": dynamic("verify"), "head": dynamic(head), "worker_ran": False},
            {"event": "verify-gate", "ticket": 9, "gate": "PASS",
             "head": head, "actual_head": head, "clean": True, "worker_ran": False},
            {"event": "review", "ticket": 9, "role": "primary", "verdict": "APPROVE",
             "accepted": True, "head": head, "actual_head": head, "model": "primary"},
            {"event": "review", "ticket": 9, "role": dynamic("second"),
             "verdict": dynamic("APPROVE"), "accepted": True,
             "head": dynamic(head), "actual_head": dynamic(head), "model": "second"},
            {"event": dynamic("verify-ci"), "ticket": 9, "head": dynamic(head),
             "passed": True, "worker_ran": False},
            {"event": "manage", "ticket": 9, "head": head, "decision": "APPROVE"},
        ]

    def install(self, rows):
        dispatch.EVENTS.unlink(missing_ok=True)
        for row in rows:
            lifecycle.append(dispatch.EVENTS, row)

    def approve(self, head):
        self.github.pr_labels.discard(config.LABEL_APPROVED)
        with self.patched():
            result = dispatch.approve_pr(9, head)
        labelled = config.LABEL_APPROVED in self.github.pr_labels
        self.github.pr_labels.discard(config.LABEL_APPROVED)
        return result, labelled

    def test_current_verify_generation_exact_evidence_approves(self):
        head = self.github.head()
        self.install(self.evidence(head))
        self.assertEqual(self.approve(head), (True, True))

    def test_each_verify_evidence_premise_is_required(self):
        head = self.github.head()
        cases = [
            ("generation pin", 0, "head", "0" * 40),
            ("second role missing", 3, "role", None),
            ("second role invalid", 3, "role", json.loads('"primary"')),
            ("second expected lower", 3, "head", "0" * 40),
            ("second expected higher", 3, "head", "f" * 40),
            ("second actual lower", 3, "actual_head", "0" * 40),
            ("second actual higher", 3, "actual_head", "f" * 40),
            ("accepted integer", 3, "accepted", 1),
            ("accepted false", 3, "accepted", False),
            ("nonapprove verdict", 3, "verdict", json.loads('"REVISE"')),
            ("ci event", 4, "event", json.loads('"verify-cj"')),
            ("ci lower head", 4, "head", "0" * 40),
            ("ci higher head", 4, "head", "f" * 40),
            ("ci integer passed", 4, "passed", 1),
            ("ci false", 4, "passed", False),
        ]
        for name, index, key, value in cases:
            with self.subTest(name=name):
                rows = self.evidence(head)
                if value is None:
                    rows[index].pop(key)
                else:
                    rows[index][key] = value
                self.install(rows)
                self.assertEqual(self.approve(head), (False, False))

    def test_verify_ci_is_required_and_later_unrelated_events_do_not_replace_it(self):
        head = self.github.head()
        rows = self.evidence(head)
        rows.insert(-1, {"event": json.loads('"zz"'), "ticket": 9, "head": head})
        self.install(rows)
        self.assertEqual(self.approve(head), (True, True))

        self.install([row for row in self.evidence(head) if row["event"] != "verify-ci"])
        self.assertEqual(self.approve(head), (False, False))

    def test_old_generation_evidence_cannot_complete_current_generation(self):
        head = self.github.head()
        old = self.evidence(head)
        current = self.evidence(head)[:2]
        current[0]["generation"] = 2
        self.install(old + current)
        self.assertEqual(self.approve(head), (False, False))

        old = self.evidence(head)
        old[3]["verdict"] = "REVISE"
        current = self.evidence(head)
        current[0]["generation"] = 2
        self.install(old + current)
        self.assertEqual(self.approve(head), (True, True))

    def test_verify_pr_identity_fields_are_exact_dynamic_strings(self):
        head = self.requeue()
        original = self.github.gh_json
        cases = [
            ("state", json.loads('"CLOSED"')),
            ("headRefName", json.loads('"agent/8"')),
            ("baseRefName", json.loads('"release"')),
            ("headRefOid", "0" * 40),
            ("headRefOid", "f" * 40),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                def altered(args, field=field, value=value):
                    result = original(args)
                    if args[:2] == ["pr", "view"]:
                        result = {**result, field: value}
                    return result
                def run(cmd, *args, **kwargs):
                    if cmd[:3] == ["git", "rev-parse", "HEAD"] and kwargs.get("cwd") == self.root:
                        return fixture.subprocess.CompletedProcess(cmd, 0, head + "\n", "")
                    return self.github.run(cmd, *args, **kwargs)
                with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=altered), \
                        mock.patch.object(dispatch, "run", side_effect=run), \
                        mock.patch.object(dispatch, "run_gate") as gate:
                    dispatch.verify_ticket(9, self.root, set(), self.github.issue(), head)
                gate.assert_not_called()
                self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_verify_records_failed_gate_without_worker_or_selection(self):
        self.requeue()
        with self.patched(), mock.patch.object(
            dispatch, "run_gate", return_value=(False, "failed"),
        ):
            self.process()
        [gate] = self.events("verify-gate")
        self.assertEqual((gate["gate"], gate["worker_ran"]), ("FAIL", False))
        self.assertEqual(self.events("worker-selection"), [])
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_dirty_verify_gate_is_failed_and_never_runs_a_worker(self):
        self.requeue()

        def dirty(wt, *_args, **_kwargs):
            (wt / "dirty.txt").write_text("dirty")
            return True, "gate claimed success"

        with self.patched(), mock.patch.object(dispatch, "run_gate", side_effect=dirty), \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        [gate] = self.events("verify-gate")
        self.assertEqual((gate["gate"], gate["clean"], gate["worker_ran"]),
                         ("FAIL", False, False))
        self.assertNotIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_verify_ci_records_worker_never_ran(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "ok")), \
                mock.patch.object(dispatch, "pr_checks", return_value=[{"bucket": "pending"}]):
            self.process()
        [ci] = self.events("verify-ci")
        self.assertIs(ci["worker_ran"], False)

    def test_pending_verify_request_with_wrong_generation_intent_refuses_worker(self):
        self.requeue()
        lifecycle.append(dispatch.EVENTS, {
            "event": "generation", "ticket": 9, "generation": 1, "intent": json.loads('"zz"'),
        })
        lifecycle.append(dispatch.EVENTS, {
            "event": "human-decision", "ticket": 9, "status": "success",
            "action": {"name": "requeue_agent", "args": {
                "intent": json.loads('"verify"'), "head": self.github.head(),
            }},
        })
        with self.patched(), mock.patch.object(dispatch, "observe_owner_requeue"), \
                mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        worker.assert_not_called()
        self.assertEqual(self.events("escalate")[-1]["code"], "dispatcher_error")

    def test_bug_issue_body_supplies_verify_gate_reproduction_flags(self):
        head = self.requeue()
        issue = self.github.issue()
        issue["labels"].append({"name": "bug"})
        issue["body"] = "No repro test: hardware unavailable"
        with self.patched(), mock.patch.object(self.github, "issue", return_value=issue), \
                mock.patch.object(
                    dispatch, "run_gate", return_value=(False, "failed"),
                ) as gate:
            self.process()
        gate.assert_called_once()
        self.assertEqual(gate.call_args.kwargs["no_repro_test"], "hardware unavailable")
        self.assertEqual(self.events("verify-gate")[0]["head"], head)

    def test_dynamic_valid_pr_identity_reaches_verify_gate(self):
        head = self.github.head()
        original = self.github.gh_json

        def dynamic_pr(args):
            result = original(args)
            if args[:2] == ["pr", "view"]:
                result = {
                    **result,
                    "state": json.loads('"OPEN"'),
                    "headRefName": json.loads('"agent/9"'),
                    "baseRefName": json.loads('"main"'),
                }
            return result

        def run(cmd, *args, **kwargs):
            if cmd[:3] == ["git", "rev-parse", "HEAD"] and kwargs.get("cwd") == self.root:
                return fixture.subprocess.CompletedProcess(cmd, 0, head + "\n", "")
            return self.github.run(cmd, *args, **kwargs)

        with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=dynamic_pr), \
                mock.patch.object(dispatch, "run", side_effect=run), \
                mock.patch.object(dispatch, "run_gate", return_value=(False, "stop")) as gate:
            dispatch.verify_ticket(9, self.root, set(), self.github.issue(), head)
        gate.assert_called_once()

    def test_lexically_ordered_wrong_branch_and_base_never_reach_gate(self):
        head = self.github.head()
        original = self.github.gh_json
        for field, value in (("headRefName", "agent/z"), ("baseRefName", "aaa")):
            with self.subTest(field=field):
                def altered(args, field=field, value=value):
                    result = original(args)
                    return {**result, field: value} if args[:2] == ["pr", "view"] else result

                def run(cmd, *args, **kwargs):
                    if cmd[:3] == ["git", "rev-parse", "HEAD"] and kwargs.get("cwd") == self.root:
                        return fixture.subprocess.CompletedProcess(cmd, 0, head + "\n", "")
                    return self.github.run(cmd, *args, **kwargs)

                with self.patched(), mock.patch.object(dispatch, "gh_json", side_effect=altered), \
                        mock.patch.object(dispatch, "run", side_effect=run), \
                        mock.patch.object(dispatch, "run_gate") as gate:
                    dispatch.verify_ticket(9, self.root, set(), self.github.issue(), head)
                gate.assert_not_called()

    def test_gate_row_fails_when_local_head_moves_lexically_either_way(self):
        head = self.github.head()
        for moved in ("0" * 40, "f" * 40):
            with self.subTest(moved=moved):
                reads = 0

                def run(cmd, *args, moved=moved, **kwargs):
                    nonlocal reads
                    if cmd[:3] == ["git", "rev-parse", "HEAD"] and kwargs.get("cwd") == self.root:
                        reads += 1
                        value = head if reads == 1 else moved
                        return fixture.subprocess.CompletedProcess(cmd, 0, value + "\n", "")
                    return self.github.run(cmd, *args, **kwargs)

                dispatch.EVENTS.unlink(missing_ok=True)
                with self.patched(), mock.patch.object(dispatch, "run", side_effect=run), \
                        mock.patch.object(dispatch, "run_gate", return_value=(True, "ok")):
                    dispatch.verify_ticket(9, self.root, set(), self.github.issue(), head)
                [gate] = self.events("verify-gate")
                self.assertEqual(
                    (gate["gate"], gate["actual_head"], gate["worker_ran"]),
                    ("FAIL", moved, False),
                )

    def test_dynamic_pass_ci_bucket_is_green(self):
        self.requeue()
        self.cfg.second_reviewer = self.cfg.reviewer
        with self.patched(), mock.patch.object(dispatch, "run_gate", return_value=(True, "ok")), \
                mock.patch.object(dispatch, "pr_checks", return_value=[
                    {"bucket": json.loads('"pass"')},
                ]):
            self.process()
        [ci] = self.events("verify-ci")
        self.assertIs(ci["passed"], True)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_noninterned_approve_reaches_ci_and_real_approval(self):
        head = self.requeue()
        fixture.git(self.root, "fetch", "origin", "agent/9")
        fixture.git(self.root, "checkout", "--detach", head)
        evidence = self.evidence(head)
        self.install([evidence[0], evidence[2], evidence[3]])
        verdict = "".join(["APPR", "OVE"])  # noqa: FLY002 - exercise a non-interned verdict
        self.assertIsNot(verdict, evidence[2]["verdict"])
        with self.patched(), mock.patch.object(
            dispatch, "run_gate", return_value=(True, "gate passed"),
        ), mock.patch.object(
            dispatch, "pr_gate_and_review", return_value=(verdict, "findings", False),
        ), mock.patch.object(
            dispatch, "pr_checks", return_value=[{"name": "ci", "bucket": "pass"}],
        ) as ci:
            dispatch.verify_ticket(9, self.root, set(), self.github.issue(), head)
        self.assertEqual(self.events("escalate"), [])
        [row] = self.events("verify-ci")
        self.assertEqual((row["head"], row["passed"]), (head, True))
        ci.assert_called_once_with(102, head)
        self.assertIn(config.LABEL_APPROVED, self.github.pr_labels)

    def test_verify_process_does_not_select_or_run_a_worker(self):
        head = self.requeue()
        with self.patched(), mock.patch.object(
            dispatch, "run_gate", return_value=(False, "gate failed"),
        ), mock.patch.object(
            dispatch, "record_worker_selection", wraps=dispatch.record_worker_selection,
        ) as selection, mock.patch.object(dispatch, "worker_round") as worker:
            self.process()
        selection.assert_not_called()
        worker.assert_not_called()
        self.assertEqual([
            row for row in self.events("decision") if row.get("stage") == "worker_select"
        ], [])
        [gate] = self.events("verify-gate")
        self.assertEqual((gate["head"], gate["gate"]), (head, "FAIL"))

    def test_ordinary_process_selects_configured_worker_once(self):
        self.github.assignees = []
        self.github.pr_labels = set()
        labels = set(self.github.issue_labels)
        with self.patched(), mock.patch.object(
            dispatch, "record_worker_selection", wraps=dispatch.record_worker_selection,
        ) as selection, mock.patch.object(
            dispatch, "worker_round",
            return_value=(False, "gate failed", None, self.github.head()),
        ) as worker, mock.patch.object(dispatch, "MAX_ATTEMPTS", 1):
            self.process()
        selection.assert_called_once()
        worker.assert_called_once()
        [decision] = [
            row for row in self.events("decision") if row.get("stage") == "worker_select"
        ]
        self.assertEqual(decision["chosen"], self.cfg.worker_key(labels))
        self.assertEqual(self.events("escalate")[-1]["code"], "gate_failed")

    def test_risk_tiers_keep_the_public_severity_order(self):
        from factory import risk

        self.assertEqual(risk.TIERS, ("Low", "Medium", "High"))
