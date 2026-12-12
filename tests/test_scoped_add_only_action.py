"""Scoped add-only authorization shares policy across confirmed action surfaces."""
import json
import unittest
from pathlib import Path
from unittest import mock

from factory import config, decisions, manage
from tests import test_actions


class ScopedAddOnlyActionTest(unittest.TestCase):
    setUp = test_actions.ActionPathsTest.setUp
    transport = test_actions.ActionPathsTest.transport
    via_dashboard = test_actions.ActionPathsTest.via_dashboard
    via_mcp = test_actions.ActionPathsTest.via_mcp
    apply_dashboard = test_actions.ActionPathsTest.apply_dashboard
    apply_mcp = test_actions.ActionPathsTest.apply_mcp
    refusals = test_actions.ActionPathsTest.refusals
    args = {"number": 7, "ruling_id": "ruling-1228", "scope": ["tests/test_parser.py:42"], "comment": "Correct an obsolete assertion"}

    def test_confirmed_actions_record_scoped_audit_before_label(self):
        for surface in ("dashboard", "mcp"):
            with self.subTest(surface=surface):
                preview = getattr(self, "via_" + surface)("authorize_add_only", self.args)
                self.assertEqual(preview["requests"][0]["op"], "authorize_add_only")
                result = getattr(self, "apply_" + surface)(preview)
                self.assertEqual(result["status"], "success")
                comment, edit = self.mutations[-2:]
                self.assertEqual(comment[:3], ["gh", "issue", "comment"])
                body = comment[comment.index("--body") + 1]
                audit = json.loads(body.removeprefix("Factory add-only authorization: "))
                self.assertEqual((audit["actor"], audit["ruling_id"], audit["scope"]), ("alice", "ruling-1228", self.args["scope"]))
                self.assertTrue(audit["at"].endswith("Z"))
                self.assertEqual((audit["repository"], audit["ticket"]), (test_actions.SLUG, 7))
                self.assertIn(config.LABEL_ADD_ONLY_OVERRIDE, edit)

    def test_shared_policy_rejects_prepare_and_apply_without_mutations(self):
        from factory import add_only
        with mock.patch.object(add_only, "check_authorization", side_effect=ValueError("policy denied")):
            self.assertIn("policy denied", self.refusals("authorize_add_only", self.args)[1])
        for surface in ("dashboard", "mcp"):
            preview = getattr(self, "via_" + surface)("authorize_add_only", self.args)
            with mock.patch.object(add_only, "check_authorization", side_effect=ValueError("policy denied")):
                if surface == "dashboard":
                    with self.assertRaisesRegex(decisions.DecisionError, "policy denied"):
                        self.apply_dashboard(preview)
                else:
                    self.assertIn("policy denied", self.apply_mcp(preview)["error"]["message"])
            self.assertEqual(self.mutations, [])

    def test_invalid_scope_and_missing_ruling_are_rejected(self):
        for change in ({"scope": []}, {"ruling_id": ""}):
            self.assertEqual(self.refusals("authorize_add_only", {**self.args, **change})[0], "invalid_args")

    def test_generic_decision_cannot_add_override(self):
        with self.assertRaises(decisions.DecisionError):
            decisions.prepare(self.cfg, [{"op": "issue", "number": 7, "add": [config.LABEL_ADD_ONLY_OVERRIDE]}])
        self.assertEqual(self.mutations, [])

    def test_manager_parse_and_apply_use_shared_policy(self):
        from factory import add_only
        data = {"justification": "Correct assertion", "guidance": "Only line 42", "ruling_id": "ruling-1228", "scope": self.args["scope"]}
        with mock.patch.object(add_only, "check_authorization", side_effect=ValueError("policy denied")), mock.patch.object(manage.dispatch, "run") as run:
            self.assertEqual(manage.parse("DECISION: AUTHORIZE\n" + json.dumps(data), {})[0], "HUMAN")
            with self.assertRaisesRegex(ValueError, "policy denied"):
                manage.apply(7, {}, "AUTHORIZE", "", data, Path("packet"))
            run.assert_not_called()
