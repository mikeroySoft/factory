"""Exact-head verify-only owner requeues through the named action boundary."""
from __future__ import annotations

import json
import subprocess
import unittest

from factory import config, decisions, generation, lifecycle
from tests import test_actions as action_suite

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
ESCALATED = {"event": "escalate", "ticket": 7, "code": "gate_failed", "reason": "gate failed"}


class VerifyRequeueActionTest(unittest.TestCase):
    via_dashboard = action_suite.ActionPathsTest.via_dashboard
    apply_dashboard = action_suite.ActionPathsTest.apply_dashboard
    via_mcp = action_suite.ActionPathsTest.via_mcp
    apply_mcp = action_suite.ActionPathsTest.apply_mcp
    refusals = action_suite.ActionPathsTest.refusals
    journal = action_suite.ActionPathsTest.journal

    def setUp(self) -> None:
        self.prs = [{"number": 42, "state": "OPEN", "headRefName": "agent/7", "headRefOid": HEAD}]
        self.pr_reads: list[list[str]] = []
        action_suite.ActionPathsTest.setUp(self)

    def transport(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["gh", "pr", "list"]:
            self.pr_reads.append(list(argv))
            self.assertEqual(argv[argv.index("--repo") + 1], action_suite.SLUG)
            self.assertEqual(argv[argv.index("--head") + 1], "agent/7")
            self.assertEqual(argv[argv.index("--state") + 1], "open")
            self.assertGreater(kwargs["timeout"], 0)
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.prs), "")
        return action_suite.ActionPathsTest.transport(self, argv, **kwargs)

    def test_verify_head_is_required_and_must_be_full_on_both_transports(self) -> None:
        for head in (None, "", HEAD[:12], "g" * 40, HEAD + "0"):
            with self.subTest(head=head):
                args = {"number": 7, "intent": "verify"}
                if head is not None:
                    args["head"] = head
                self.assertEqual(self.refusals("requeue_agent", args)[0], "invalid_args")
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.mutations, [])

    def test_exact_head_verify_requeue_journals_a_worker_free_generation(self) -> None:
        lifecycle.append(self.cfg.factory / "events.jsonl", ESCALATED)
        args = {"number": 7, "intent": "verify", "head": HEAD, "comment": "Rerun gates only"}
        dashboard = self.via_dashboard("requeue_agent", args)
        preview = self.via_mcp("requeue_agent", args)
        self.assertEqual(dashboard["requests"], preview["requests"])
        self.assertEqual(preview["requests"], [{
            "op": "issue", "number": 7, "add": [config.LABEL_AGENT],
            "remove": [config.LABEL_HUMAN], "unassign": True, "comment": "Rerun gates only",
        }])
        self.assertEqual(preview["action"]["args"], args)
        receipt = self.apply_mcp(preview)
        self.assertEqual(receipt["status"], "success")
        opened = generation.owner_requeue(lifecycle.read_events(self.cfg.factory / "events.jsonl"), 7)
        self.assertEqual({key: opened[key] for key in ("intent", "head", "worker_ran", "actor", "decision")}, {
            "intent": "verify", "head": HEAD, "worker_ran": False, "actor": "alice",
            "decision": preview["proposal_id"],
        })
        self.assertEqual(self.journal()[-1]["action"]["args"]["head"], HEAD)
        self.assertTrue(self.pr_reads)

    def test_runtime_json_verify_strings_normalize_uppercase_heads_on_both_transports(self) -> None:
        wire = json.dumps({"number": 7, "intent": "verify", "head": HEAD.upper()})
        for prepare in (self.via_dashboard, self.via_mcp):
            with self.subTest(transport=prepare.__name__):
                preview = prepare("requeue_agent", json.loads(wire))
                self.assertEqual(preview["action"]["args"]["head"], HEAD)

    def test_non_requeue_actions_never_trigger_verify_head_reads(self) -> None:
        self.issue["labels"] = []
        cases = (
            ("add_needs_triage", {"number": 7}),
            ("resolve_and_close", {"number": 7, "reason": "not planned"}),
        )
        for action, args in cases:
            with self.subTest(action=action):
                dashboard = self.via_dashboard(action, args)
                mcp = self.via_mcp(action, args)
                self.assertEqual(mcp["requests"], dashboard["requests"])
        self.assertEqual(self.pr_reads, [])


    def test_prepare_refuses_changed_missing_or_wrong_branch_pr(self) -> None:
        for prs in (
            [],
            [{**self.prs[0], "headRefOid": OTHER_HEAD}],
            [{**self.prs[0], "state": "CLOSED"}],
            [{**self.prs[0], "headRefName": "agent/8"}],
            [self.prs[0], {**self.prs[0], "number": 43}],
        ):
            with self.subTest(prs=prs):
                self.prs = prs
                self.assertEqual(self.refusals("requeue_agent", {
                    "number": 7, "intent": "verify", "head": HEAD,
                })[0], "precondition_failed")
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.mutations, [])

    def test_apply_rechecks_head_even_when_issue_did_not_change(self) -> None:
        preview = self.via_dashboard("requeue_agent", {"number": 7, "intent": "verify", "head": HEAD})
        self.prs[0]["headRefOid"] = OTHER_HEAD
        with self.assertRaises(decisions.DecisionError) as raised:
            self.apply_dashboard(preview)
        self.assertEqual(raised.exception.code, "precondition_failed")
        self.assertEqual(self.mutations, [])
        self.assertEqual([row["status"] for row in self.journal()], ["prepared"])

    def test_apply_refuses_a_pr_closed_after_prepare(self) -> None:
        preview = self.via_dashboard("requeue_agent", {"number": 7, "intent": "verify", "head": HEAD})
        self.prs = []
        with self.assertRaises(decisions.DecisionError) as raised:
            self.apply_dashboard(preview)
        self.assertEqual(raised.exception.code, "precondition_failed")
        self.assertEqual(self.mutations, [])

    def test_provider_failure_does_not_prepare_or_mutate(self) -> None:
        self.prs = {"error": "not a pull request list"}
        self.assertEqual(self.refusals("requeue_agent", {
            "number": 7, "intent": "verify", "head": HEAD,
        })[0], "provider_unavailable")
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.mutations, [])

    def test_malformed_pr_fields_are_provider_failures_on_both_transports(self) -> None:
        valid = self.prs[0]
        for field in ("headRefName", "headRefOid"):
            with self.subTest(field=field):
                self.prs = [{**valid, field: None}]
                self.assertEqual(self.refusals("requeue_agent", {
                    "number": 7, "intent": "verify", "head": HEAD,
                })[0], "provider_unavailable")
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.mutations, [])

    def test_host_pinned_verify_requeue_still_checks_live_head(self) -> None:
        self.issue["labels"].append({"name": "host:builder"})
        self.prs[0]["headRefOid"] = OTHER_HEAD
        self.assertEqual(self.refusals("requeue_agent", {
            "number": 7, "intent": "verify", "head": HEAD,
        })[0], "precondition_failed")
        self.assertEqual(self.mutations, [])

    def test_sibling_verify_actions_do_not_read_pr_heads(self) -> None:
        from unittest.mock import patch

        for name in ("zzz", "aaa"):
            with self.subTest(name=name), patch.object(decisions, "_read_json") as read_json:
                decisions._verify_requeue_head(
                    self.cfg, {"name": name, "args": {"number": 7, "intent": "verify", "head": HEAD}}, 123,
                )
                read_json.assert_not_called()

    def test_sibling_verify_actions_preserve_args_without_requeue_head_rules(self) -> None:
        from unittest.mock import patch

        from factory import actions

        for name in ("zzz", "aaa"):
            for head in (None, HEAD.upper()):
                with self.subTest(name=name, head=head):
                    args = {"number": 7, "intent": "verify"}
                    if head is not None:
                        args["head"] = head
                    with (
                        patch.dict(actions.ACTIONS, {name: dict(actions.ACTIONS["requeue_agent"])}),
                        patch.object(decisions, "prepare", return_value={"proposal_id": "sibling"}) as prepare,
                    ):
                        result = actions.prepare(self.cfg, name, args, caller="dashboard")
                    self.assertEqual(result, {"proposal_id": "sibling"})
                    prepare.assert_called_once()
                    self.assertEqual(prepare.call_args.kwargs["action"], {"name": name, "args": args})


class VerifyGenerationTest(unittest.TestCase):
    def test_verify_generation_retains_the_requested_head_for_every_applied_status(self) -> None:
        for status in ("success", "partial", "uncertain"):
            with self.subTest(status=status):
                decision = {
                    "event": "human-decision", "ticket": 7, "status": status, "actor": "alice",
                    "proposal_id": "p1", "action": {"name": "requeue_agent", "args": {
                        "number": 7, "intent": "verify", "head": HEAD,
                    }},
                }
                opened = generation.owner_requeue([ESCALATED, decision], 7)
                self.assertEqual((opened["intent"], opened["head"], opened["worker_ran"]), ("verify", HEAD, False))

    def test_nonverify_generations_do_not_gain_verification_fields(self) -> None:
        for intent in ("resume", "fresh"):
            with self.subTest(intent=intent):
                decision = {
                    "event": "human-decision", "ticket": 7, "status": "success",
                    "action": {"name": "requeue_agent", "args": {"number": 7, "intent": intent}},
                }
                opened = generation.owner_requeue([ESCALATED, decision], 7)
                self.assertNotIn("head", opened)
                self.assertNotIn("worker_ran", opened)

    def test_unknown_and_null_intents_resume_without_verification_fields(self) -> None:
        for args in (
            {"number": 7, "intent": "zzz"},
            {"number": 7, "intent": "zzz", "head": HEAD},
            {"number": 7, "intent": None},
        ):
            with self.subTest(args=args):
                decision = {
                    "event": "human-decision", "ticket": 7, "status": "success",
                    "action": {"name": "requeue_agent", "args": args},
                }
                opened = generation.owner_requeue([ESCALATED, decision], 7)
                self.assertIsNotNone(opened)
                self.assertEqual(opened["intent"], "resume")
                self.assertNotIn("head", opened)
                self.assertNotIn("worker_ran", opened)


class VerifyHeadSchemaTest(unittest.TestCase):
    def test_mcp_head_pattern_accepts_full_hashes_in_javascript(self) -> None:
        import shutil

        from factory import mcp

        node = shutil.which("node")
        if node is None:
            self.skipTest("JavaScript runtime unavailable")
        tool = next(tool for tool in mcp.TOOLS if tool["name"] == "factory_prepare_action")
        action = next(alt for alt in tool["inputSchema"]["oneOf"]
                      if alt["properties"]["action"]["const"] == "requeue_agent")
        pattern = action["properties"]["args"]["properties"]["head"]["pattern"]
        script = """
const pattern = new RegExp(process.argv[1]);
for (const value of ["a".repeat(40), "F".repeat(40), "b".repeat(64)]) {
    if (!pattern.test(value)) throw new Error("valid head refused: " + value);
}
for (const value of ["", "a".repeat(39), "a".repeat(41), "b".repeat(65),
                     "g".repeat(40), "x" + "a".repeat(40), "a".repeat(40) + "Z"]) {
    if (pattern.test(value)) throw new Error("invalid head accepted: " + value);
}
"""
        result = subprocess.run([node, "-e", script, pattern], capture_output=True, text=True, timeout=5, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_requeue_agent_schema_accepts_intent(self) -> None:
        from factory import actions

        self.assertEqual(
            {name for name, action in actions.ACTIONS.items() if "intent" in action["schema"]["properties"]},
            {"requeue_agent"},
        )


if __name__ == "__main__":
    unittest.main()
