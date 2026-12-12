"""Adversarial exact-head admission through the approval and merge boundaries."""
from __future__ import annotations

import json
import subprocess
import unittest
from contextlib import contextmanager
from unittest import mock

from factory import config, dispatch, lifecycle
from tests import test_merge_head_requirements as requirements


@contextmanager
def isolated():
    harness = requirements.MergeHeadRequirementsTest()
    try:
        harness.setUp()
        yield harness
    finally:
        harness.doCleanups()


def append_row(event, **fields):
    dispatch.record(event, ticket=889, head=requirements.HEAD, **fields)


class MergeHeadAdversarialTest(unittest.TestCase):
    def test_reviews_need_both_acceptance_and_approve(self):
        for role in ("primary", "second"):
            for accepted, verdict in (
                (True, "REJECT"), (False, "REJECT"),
                (True, "REVISE"), (False, "REVISE"), (False, "APPROVE"),
            ):
                with self.subTest(role=role, accepted=accepted, verdict=verdict), isolated() as h:
                    h.evidence()
                    append_row("review", role=role, accepted=accepted,
                               verdict=json.loads(json.dumps(verdict)),
                               actual_head=requirements.HEAD, model=f"{role}/model")
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused("REVISE" if verdict == "REVISE" else "reviews")

    def test_gate_and_each_review_reject_actual_heads_on_either_side(self):
        for actual_head in ("0" * 40, "f" * 40):
            for premise in ("attempt", "primary", "second"):
                with self.subTest(actual_head=actual_head, premise=premise), isolated() as h:
                    h.evidence()
                    if premise == "attempt":
                        append_row("attempt", gate="PASS", actual_head=actual_head,
                                   worker_model="worker/model")
                    else:
                        append_row("review", role=premise, accepted=True, verdict="APPROVE",
                                   actual_head=actual_head, model=f"{premise}/model")
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused("attempt gate" if premise == "attempt" else "reviews")

    def test_low_still_merges_with_one_review_and_no_pr_tiers(self):
        with isolated() as h:
            h.pr["files"] = [{"path": "README.md"}]
            h.evidence(tier="Low", mutation=None, pr_gate=None, second=False)
            self.assertTrue(dispatch.approve_pr(889, requirements.HEAD))
            dispatch.merge_pass_locked(False)
            self.assertTrue(h.merged())

    def test_vacuous_proof_requires_integer_zero_and_known_proof_token(self):
        for n, token, allowed in (
            (-1, config.MUTATION_PROOF, False),
            (False, config.MUTATION_PROOF, False),
            (True, config.MUTATION_PROOF, False),
            (0, "unverified-zero-line-claim", False),
            (0, config.MUTATION_PROOF, True),
        ):
            with self.subTest(n=n, token=token), isolated() as h:
                h.evidence()
                append_row("risk-check", mutation="VACUOUS", mutation_n=n,
                           mutation_proof=json.loads(json.dumps(token)),
                           mutation_base="c" * 40, mutation_scope="d" * 64,
                           pr_gate="PASS", pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
                self.assertEqual(dispatch.approve_pr(889, requirements.HEAD), allowed)
                if allowed:
                    dispatch.merge_pass_locked(False)
                    self.assertTrue(h.merged())
                else:
                    h.assert_refused("mutation")

    def test_high_requires_three_distinct_nonempty_string_models(self):
        for role, duplicate in (
            ("primary", "second/model"), ("second", "worker/model"),
            ("worker", "primary/model"),
        ):
            for value in (duplicate, None, "", 42):
                with self.subTest(role=role, model=value), isolated() as h:
                    h.evidence()
                    if role == "worker":
                        fields = {"gate": "PASS", "actual_head": requirements.HEAD}
                        if value is not None:
                            fields["worker_model"] = json.loads(json.dumps(value))
                        append_row("attempt", **fields)
                    else:
                        fields = {"role": role, "accepted": True, "verdict": "APPROVE",
                                  "actual_head": requirements.HEAD}
                        if value is not None:
                            fields["model"] = json.loads(json.dumps(value))
                        append_row("review", **fields)
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused("distinct primary, second, and worker models")

    def test_only_exact_hold_label_blocks_approval_and_merge(self):
        for location in ("pr", "issue"):
            for label in ("factory-approved", "host:tank", "factory-held"):
                with self.subTest(location=location, label=label), isolated() as h:
                    h.evidence()
                    target = h.pr if location == "pr" else h.issue
                    target["labels"].append({"name": json.loads(json.dumps(label))})
                    self.assertTrue(dispatch.approve_pr(889, requirements.HEAD))
                    added = any("--add-label" in call.args[0] for call in h.commands.call_args_list)
                    self.assertEqual(added, label != "factory-held")
                    if label == "factory-held":
                        h.assert_refused("factory-held")
                    else:
                        dispatch.merge_pass_locked(False)
                        self.assertTrue(h.merged())

    def test_final_evidence_change_withdraws_and_scans_next_candidate(self):
        for withdrawal_code in (0, 1):
            with self.subTest(withdrawal_code=withdrawal_code), isolated() as h:
                h.evidence()
                later = {**h.pr, "number": 1029, "headRefName": "agent/890"}
                for row in lifecycle.read_events(dispatch.EVENTS):
                    lifecycle.append(dispatch.EVENTS, {
                        **row, "ticket": 890,
                        **({"pr": 1029} if "pr" in row else {}),
                    })

                def github(args, later=later):
                    if args[:2] == ["pr", "list"]:
                        return [h.pr, later]
                    if args[:3] == ["pr", "view", "1029"]:
                        return later
                    result = h.github(args)
                    if args[:3] == ["pr", "view", "1028"] and h.views == 2:
                        append_row("risk-check", mutation="SKIP", pr_gate="PASS",
                                   pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
                    return result

                def command(args, withdrawal_code=withdrawal_code, **kwargs):
                    code = withdrawal_code if "--remove-label" in args else 0
                    if code and kwargs.get("check", True):
                        raise subprocess.CalledProcessError(code, args)
                    return subprocess.CompletedProcess(args, code, "", "")

                h.commands.side_effect = command
                with mock.patch.object(dispatch, "gh_json", side_effect=github):
                    dispatch.merge_pass_locked(False)
                merges = [call.args[0][3] for call in h.commands.call_args_list
                          if call.args[0][:3] == ["gh", "pr", "merge"]]
                self.assertEqual(merges, ["1029"])
                withdrawals = [call for call in h.commands.call_args_list
                               if "--remove-label" in call.args[0]]
                self.assertEqual(len(withdrawals), 1)
                self.assertEqual(withdrawals[0].args[0][3], "1028")
                self.assertIs(withdrawals[0].kwargs.get("check"), False)
                self.assertIn("mutation", h.refusal())

    def test_refusal_names_each_missing_or_skipped_tier(self):
        for name in ("integration.py", "test-pr-tier"):
            for status in ("SKIP", None):
                with self.subTest(check=name, status=status), isolated() as h:
                    h.cfg.checks[0] = config.Check(
                        name, ["test"], when=json.loads('"pr"'),
                    )
                    h.evidence()
                    append_row("risk-check", mutation="PASS", pr_gate="PASS",
                               pr_checks={name: status, "mutation": "PASS"})
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused(f"{name}: {status or 'MISSING'}")
        for field, diagnostic in (("pr_gate", "PR tier"), ("mutation", "mutation")):
            for status in ("SKIP", None):
                with self.subTest(field=field, status=status), isolated() as h:
                    h.evidence()
                    fields = {"mutation": "PASS", "pr_gate": "PASS",
                              "pr_checks": {"test-pr-tier": "PASS", "mutation": "PASS"}}
                    fields[field] = status
                    append_row("risk-check", **fields)
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused(f"{diagnostic}: {status or 'MISSING'}")

    def test_other_tier_checks_do_not_block_high_merge(self):
        with isolated() as h:
            h.cfg.checks.extend([
                config.Check("attempt check", ["test"], when=json.loads('"attempt"')),
                config.Check("release check", ["test"], when=json.loads('"release"')),
            ])
            h.evidence()
            self.assertTrue(dispatch.approve_pr(889, requirements.HEAD))
            dispatch.merge_pass_locked(False)
            self.assertTrue(h.merged())

    def test_deserialized_legacy_mutation_name_keeps_bound_vacuity(self):
        with isolated() as h:
            h.cfg.checks[1].name = json.loads('"mutation"')
            h.evidence()
            append_row("risk-check", mutation="VACUOUS", mutation_n=0,
                       mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                       mutation_scope="d" * 64, pr_gate="PASS",
                       pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
            self.assertTrue(dispatch.approve_pr(889, requirements.HEAD))
            dispatch.merge_pass_locked(False)
            self.assertTrue(h.merged())

    def test_agreed_revisions_do_not_escalate_as_repeated_model_disagreement(self):
        with isolated() as h:
            h.evidence()

            def revise(*_args, role="primary", **_kwargs):
                pending = dispatch._PENDING_SECOND_REVIEWS if role == "second" else dispatch._PENDING_REVIEWS
                pending[889] = {"verdict": "REVISE", "model": f"{role}/model"}
                return "REVISE", "Important: fix the changed behavior"

            with mock.patch.object(dispatch, "review", side_effect=revise), \
                    mock.patch.object(dispatch, "run_gate", return_value=(True, "- test-pr-tier: PASS\n")), \
                    mock.patch.dict(dispatch._PENDING_REVIEWS, clear=True), \
                    mock.patch.dict(dispatch._PENDING_SECOND_REVIEWS, clear=True), \
                    mock.patch.dict(dispatch._PENDING_RISK, clear=True):
                verdict, _, _ = dispatch.pr_gate_and_review(h.cfg.root, 889, "attempt", requirements.HEAD, {})
                self.assertEqual(verdict, "REVISE")
                self.assertEqual(dispatch.risk_disagreement_transition(
                    requirements.OLD, dispatch._PENDING_RISK[889], requirements.HEAD,
                ), (None, False))

    def test_bound_zero_line_skip_is_not_a_vacuous_outcome(self):
        for outcome in ("SKIP", None):
            with self.subTest(outcome=outcome), isolated() as h:
                h.evidence()
                append_row("risk-check", mutation=outcome, mutation_n=0,
                           mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                           mutation_scope="d" * 64, pr_gate="PASS",
                           pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
                self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                h.assert_refused(f"mutation: {outcome or 'MISSING'}")

    def test_bound_positive_mutation_count_cannot_be_vacuous(self):
        with isolated() as h:
            h.evidence()
            append_row("risk-check", mutation="VACUOUS", mutation_n=1,
                       mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                       mutation_scope="d" * 64, pr_gate="PASS",
                       pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
            self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
            h.assert_refused("mutation: VACUOUS")

    def test_deserialized_custom_proof_keeps_bound_vacuous_merge(self):
        with isolated() as h:
            h.cfg.checks[1] = config.Check(
                "proofs/mutation v1.py", ["mutation"], when="pr",
                proof=json.loads('"mutation-v1"'),
            )
            h.pr["files"] = [{"path": ".factory.toml"}]
            h.evidence()
            append_row("risk-check", mutation="VACUOUS", mutation_n=0,
                       mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                       mutation_scope="d" * 64, pr_gate="PASS",
                       pr_checks={"test-pr-tier": "PASS", "proofs/mutation v1.py": "SKIP"})
            self.assertTrue(dispatch.approve_pr(889, requirements.HEAD))
            dispatch.merge_pass_locked(False)
            self.assertTrue(h.merged())

    def test_journal_review_requires_literal_acceptance_and_complete_verdict(self):
        for role in ("primary", "second"):
            for accepted, verdict in ((1, "APPROVE"), (True, ""), (True, "APPROV")):
                with self.subTest(role=role, accepted=accepted, verdict=verdict), isolated() as h:
                    h.evidence()
                    append_row("review", role=role, accepted=accepted, verdict=verdict,
                               actual_head=requirements.HEAD, model=f"{role}/model")
                    self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
                    h.assert_refused("1 of 2 required")

    def test_vacuity_rejects_floating_point_zero_from_journal(self):
        with isolated() as h:
            h.evidence()
            append_row("risk-check", mutation="VACUOUS", mutation_n=0.0,
                       mutation_proof=config.MUTATION_PROOF, mutation_base="c" * 40,
                       mutation_scope="d" * 64, pr_gate="PASS",
                       pr_checks={"test-pr-tier": "PASS", "mutation": "SKIP"})
            self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
            h.assert_refused("mutation: VACUOUS")

    def test_keyword_head_policy_agrees_with_approval_and_merge(self):
        for mutation, allowed in (("PASS", True), ("SKIP", False)):
            with self.subTest(mutation=mutation), isolated() as h:
                h.evidence(mutation=mutation)
                self.assertEqual(dispatch._head_evidence_matches(
                    events=lifecycle.read_events(dispatch.EVENTS), n=889,
                    head=requirements.HEAD, changed_paths=["factory/dispatch.py"],
                ), allowed)
                self.assertEqual(dispatch.approve_pr(889, requirements.HEAD), allowed)
                if allowed:
                    dispatch.merge_pass_locked(False)
                    self.assertTrue(h.merged())
                else:
                    h.assert_refused("mutation: SKIP")

    def test_missing_gate_refuses_without_comparing_unknown_to_boolean(self):
        with isolated() as h:
            h.evidence()
            rows = lifecycle.read_events(dispatch.EVENTS)
            dispatch.EVENTS.unlink()
            for row in rows:
                if row.get("event") not in {"attempt", "refreshed"}:
                    lifecycle.append(dispatch.EVENTS, row)
            self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
            h.assert_refused("attempt gate is missing or failed")

    def test_multiple_invalid_models_report_one_provenance_failure(self):
        with isolated() as h:
            h.evidence()
            for role in ("primary", "second"):
                append_row("review", role=role, accepted=True, verdict="APPROVE",
                           actual_head=requirements.HEAD, model="")
            self.assertFalse(dispatch.approve_pr(889, requirements.HEAD))
            h.assert_refused("distinct primary, second, and worker models")
            self.assertEqual(h.refusal().count("High requires distinct"), 1)
