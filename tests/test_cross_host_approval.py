"""Exact-head approval can consume the other host's trusted PR receipt."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from factory import approval_evidence, config, decisions, dispatch, lifecycle, manage
from tests import test_frontier as frontier
from tests import test_mcp_approve_pr as approval

PREFIX = "<!-- factory-approval-evidence:v1\n"


class CrossHostApprovalTest(unittest.TestCase):
    setUp = approval.McpApprovePrTest.setUp
    call = approval.McpApprovePrTest.call
    prepare = approval.McpApprovePrTest.prepare
    apply = approval.McpApprovePrTest.apply

    def comment_page(self, argv):
        from urllib.parse import parse_qs, urlsplit

        if argv[0] == "pr":
            comments = self.comments[:100]
        else:
            query = parse_qs(urlsplit(argv[1]).query)
            size, page = int(query["per_page"][0]), int(query["page"][0])
            comments = self.comments[(page - 1) * size:page * size]
        return {"count": len(comments), "comments": comments}

    def transport(self, argv, **kwargs):
        if (argv[:3] == ["gh", "pr", "view"] and "--json" in argv
                and argv[argv.index("--json") + 1] == "comments"):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.comment_page(argv[1:])), "")
        if argv[:2] == ["gh", "api"] and any("/comments" in arg for arg in argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.comment_page(argv[1:])), "")
        return approval.McpApprovePrTest.transport(self, argv, **kwargs)

    def other_host(self, *, head=approval.HEAD):
        remote = self.cfg.root / "ultron" / ".factory" / "events.jsonl"
        self.rows = [
            {"event": "risk", "ticket": approval.TICKET, "head": head,
             "tier": "Medium", "matched_rules": ["medium:default"]},
            {"event": "attempt", "ticket": approval.TICKET, "head": head,
             "actual_head": head, "gate": "PASS", "worker_model": "worker/model"},
            {"event": "review", "ticket": approval.TICKET, "head": head,
             "actual_head": head, "accepted": True, "verdict": "APPROVE",
             "role": "primary", "model": "primary/model"},
        ]
        for row in self.rows:
            lifecycle.append(remote, row)
        self.remote = remote
        (self.cfg.factory / "events.jsonl").unlink()
        self.share()

    def share(self):
        value = {"schema_version": 1, "repository": self.cfg.repo,
                 "ticket": approval.TICKET, "head": self.rows[0]["head"],
                 "host": "ultron", "events": self.rows}
        self.comments = [{"id": 1, "author_association": "COLLABORATOR",
                          "user": {"login": "factory-bot"},
                          "body": PREFIX + json.dumps(value) + "\n-->"}]

    def test_mcp_approves_exact_head_with_evidence_only_on_other_host(self):
        self.other_host()
        self.assertEqual(lifecycle.read_events(self.cfg.factory / "events.jsonl"), [])
        preview = self.prepare(ruling_id="r6-1540")
        self.assertNotIn("error", preview, preview)
        receipt = self.apply(preview)
        self.assertEqual(receipt["status"], "success", receipt)
        self.assertIn({"name": config.LABEL_APPROVED}, self.pr["labels"])
        approved = [row for row in lifecycle.read_events(self.cfg.factory / "events.jsonl")
                    if row.get("event") == "approved"]
        self.assertEqual([(row["head"], row["source"]) for row in approved],
                         [(approval.HEAD, "mcp")])

    def test_landing_retains_shared_premises_without_importing_remote_attempts(self):
        self.other_host()
        self.assertEqual(self.apply(self.prepare())["status"], "success")
        events = lifecycle.read_events(self.cfg.factory / "events.jsonl")
        self.assertTrue(dispatch._head_evidence_matches(events, approval.TICKET, approval.HEAD))
        self.assertFalse(any(row.get("event") == "attempt" for row in events))

    def test_review_comment_publishes_evidence_consumable_on_the_other_host(self):
        self.other_host()
        remote_cfg = config.Config(self.remote.parent.parent, self.cfg.repo, host_name="ultron")
        captured = []

        def publish(argv, **kwargs):
            body = (self.remote.parent / argv[argv.index("--body-file") + 1]).read_text()
            captured.append(body)
            return subprocess.CompletedProcess(argv, 0, "https://github.com/acme/widgets/pull/257#issuecomment-2", "")

        with patch.multiple(dispatch, cfg=remote_cfg, FACTORY=self.remote.parent,
                            EVENTS=self.remote, REPO=self.cfg.repo, _PENDING_REVIEWS={},
                            _PENDING_SECOND_REVIEWS={}, create=True), \
                patch.object(dispatch, "run", side_effect=publish):
            dispatch.pr_comment(approval.TICKET, "Independent review: APPROVE")
        self.assertEqual(
            (self.remote.parent / f"review-{approval.TICKET}.md").read_text(),
            "Independent review: APPROVE\n",
        )
        self.comments[0]["body"] = captured[0]
        self.assertEqual(self.apply(self.prepare())["status"], "success")

    def test_final_manager_comment_publishes_its_exact_head_approval(self):
        fixture = frontier.FrontierTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.cfg.manager_review = "all"
        fixture.quiet_provider()
        fixture.approved_head(frontier.H)
        fixture.manager_output = "DECISION: APPROVE\nLooks right"
        manage.frontier_pass()
        bodies = [argv[argv.index("--body") + 1] for argv in fixture.mutations
                  if argv[:3] == ["gh", "pr", "comment"]]
        self.assertTrue(bodies)
        rows, _ = approval_evidence.shared_receipt([[{
            "author_association": "COLLABORATOR", "body": bodies[0],
        }]], fixture.cfg, 79, frontier.H)
        self.assertTrue(dispatch._head_evidence_matches(rows, 79, frontier.H))
        self.assertTrue(dispatch.manager_approval(rows, 79, frontier.H))

    def test_receipt_after_first_hundred_comments_is_still_available(self):
        self.other_host()
        receipt = self.comments[0]
        self.comments = [{"body": "discussion", "authorAssociation": "MEMBER"}] * 100 + [receipt]
        self.assertEqual(self.apply(self.prepare())["status"], "success")

    def test_empty_shared_record_still_refuses(self):
        self.other_host()
        self.comments = []
        result = self.prepare()
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertIn("locally", result["error"]["message"])
        self.assertEqual(self.mutations, [])

    def test_local_failed_gate_overrides_shared_success(self):
        self.other_host()
        lifecycle.append(self.cfg.factory / "events.jsonl", {
            "event": "attempt", "ticket": approval.TICKET, "head": approval.HEAD,
            "actual_head": approval.HEAD, "gate": "FAIL",
        })
        result = self.prepare()
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertIn("ultron", result["error"]["message"])
        self.assertEqual(self.mutations, [])

    def test_malformed_or_partial_receipts_fail_closed(self):
        self.other_host()
        for failure in ("json", "scope", "risk", "rows", "nested"):
            with self.subTest(failure=failure):
                self.share()
                if failure == "json":
                    self.comments[0]["body"] = PREFIX + "{" + "\n-->"
                else:
                    value = json.loads(self.comments[0]["body"][len(PREFIX):-4])
                    if failure == "scope":
                        value["events"][1]["actual_head"] = "b" * 40
                    elif failure == "risk":
                        value["events"].pop(0)
                    elif failure == "rows":
                        value["events"] = []
                    else:
                        value["events"][1]["gate"] = ["PASS"]
                    self.comments[0]["body"] = PREFIX + json.dumps(value) + "\n-->"
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertEqual(self.mutations, [])

    def test_latest_shared_snapshot_cannot_borrow_an_older_review(self):
        self.other_host()
        old = self.comments[0]
        self.rows[-1]["verdict"] = "REVISE"
        self.share()
        self.comments.insert(0, old)
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_receipt_publication_is_bounded_and_omits_findings(self):
        self.other_host()
        rows = self.rows + [{**self.rows[-1], "findings": "private " * 100_000}]
        text = approval_evidence.format_receipt(self.cfg, approval.TICKET, rows)
        self.assertNotIn("private", text)
        self.assertLess(len(text), approval_evidence.CAP)
        rows[0]["matched_rules"] = ["x" * approval_evidence.CAP]
        with self.assertRaises(ValueError):
            approval_evidence.format_receipt(self.cfg, approval.TICKET, rows)

    def test_mcp_refuses_when_no_host_has_exact_head_evidence(self):
        self.other_host(head="b" * 40)
        result = self.prepare()
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_untrusted_or_wrong_repository_receipt_does_not_authorize(self):
        self.other_host()
        for change in ("untrusted", "repository", "ticket"):
            with self.subTest(change=change):
                self.share()
                if change == "untrusted":
                    self.comments[0]["author_association"] = "NONE"
                else:
                    value = json.loads(self.comments[0]["body"][len(PREFIX):-4])
                    value[change] = "elsewhere" if change == "repository" else 1
                    self.comments[0]["body"] = PREFIX + json.dumps(value) + "\n-->"
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertEqual(self.mutations, [])

    def test_shared_evidence_is_rechecked_at_apply(self):
        self.other_host()
        preview = self.prepare()
        self.assertNotIn("error", preview, preview)
        self.rows[-1]["verdict"] = "REVISE"
        self.share()
        result = self.apply(preview)
        self.assertEqual(result["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_high_risk_requires_bound_mutation_and_distinct_second_review(self):
        self.other_host()
        self.cfg.checks = [config.Check("mutation", ["mutation"], when="pr",
                                        proof=config.MUTATION_PROOF)]
        self.rows[0]["tier"] = "High"
        self.rows += [
            {**self.rows[-1], "role": "second", "model": "second/model"},
            {"event": "risk-check", "ticket": approval.TICKET, "head": approval.HEAD,
             "mutation": "PASS", "pr_gate": "PASS", "mutation_scope": "c" * 64,
             "mutation_proof": config.MUTATION_PROOF},
        ]
        complete = json.loads(json.dumps(self.rows))
        for failure in ("second", "model", "scope", "proof", "gate", "actual_head", "mutation", "pr_gate"):
            with self.subTest(failure=failure):
                self.rows = json.loads(json.dumps(complete))
                if failure == "second":
                    self.rows.pop(3)
                elif failure == "model":
                    self.rows[3]["model"] = "worker/model"
                elif failure in {"scope", "proof"}:
                    self.rows[-1].pop("mutation_" + failure)
                elif failure == "gate":
                    self.rows[1]["gate"] = "FAIL"
                elif failure in {"mutation", "pr_gate"}:
                    self.rows[-1][failure] = "FAIL"
                else:
                    self.rows[2]["actual_head"] = "b" * 40
                self.share()
                self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
                self.assertEqual(self.mutations, [])
        self.rows = complete
        self.share()
        self.assertEqual(self.apply(self.prepare())["status"], "success")
        self.assertTrue(dispatch._head_evidence_matches(
            lifecycle.read_events(self.cfg.factory / "events.jsonl"),
            approval.TICKET, approval.HEAD, proof_required=True,
        ))

    def test_required_manager_evidence_must_also_cross_hosts(self):
        self.other_host()
        self.cfg.manager = ["manager"]
        self.cfg.manager_review = "all"
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.rows.append({"event": "manage", "ticket": approval.TICKET,
                          "head": approval.HEAD, "decision": "APPROVE"})
        self.share()
        self.assertEqual(self.apply(self.prepare())["status"], "success")
        self.assertTrue(dispatch.manager_approval(
            lifecycle.read_events(self.cfg.factory / "events.jsonl"), approval.TICKET, approval.HEAD,
        ))

    def test_legacy_shared_evidence_cannot_downgrade_high_risk_changed_paths(self):
        self.other_host()
        self.rows[0]["matched_rules"] = ["medium:unclassified legacy head"]
        self.pr["files"] = [{"path": "factory/dispatch.py"}]
        self.share()
        self.assertEqual(self.prepare()["error"]["code"], "approval_evidence")
        self.assertEqual(self.mutations, [])

    def test_shared_read_failure_after_label_edit_withdraws_approval(self):
        self.other_host()
        preview = self.prepare()
        self.assertNotIn("error", preview, preview)

        def transport(argv, **kwargs):
            if "--remove-label" in argv:
                self.mutations.append(argv)
                self.pr["labels"] = [{"name": "keep-me"}]
                return subprocess.CompletedProcess(argv, 0, "ok", "")
            if (config.LABEL_APPROVED in [label["name"] for label in self.pr["labels"]]
                    and argv[:3] == ["gh", "pr", "view"] and "--json" in argv
                    and argv[argv.index("--json") + 1] == "comments"):
                return subprocess.CompletedProcess(argv, 1, "", "unavailable")
            return self.transport(argv, **kwargs)

        with patch.object(decisions, "_run", side_effect=transport):
            result = self.apply(preview)
        self.assertEqual(result["status"], "failure", result)
        self.assertEqual(self.pr["labels"], [{"name": "keep-me"}])
        self.assertFalse(any(row.get("event") == "approved" for row in
                             lifecycle.read_events(self.cfg.factory / "events.jsonl")))

    def test_dispatcher_uses_the_same_shared_receipt(self):
        self.other_host()
        pr = {**self.pr, "files": []}
        def provider(args):
            if (args[0] == "api" or ("--json" in args
                    and args[args.index("--json") + 1] == "comments")):
                return self.comment_page(args)
            return pr
        with patch.multiple(dispatch, cfg=self.cfg, REPO=self.cfg.repo,
                            EVENTS=self.cfg.factory / "events.jsonl", create=True), \
                patch.object(dispatch, "gh_json", side_effect=provider), \
                patch.object(dispatch, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                patch.object(dispatch, "record"), patch.object(dispatch, "retain_handoff"), \
                patch.object(dispatch, "_latest_decision_id", return_value=None):
            self.assertTrue(dispatch.approve_pr(approval.TICKET, approval.HEAD))
            run.assert_called_once_with([
                "gh", "pr", "edit", str(approval.NUMBER), "--repo", self.cfg.repo,
                "--add-label", config.LABEL_APPROVED,
            ], check=False)


if __name__ == "__main__":
    unittest.main()
