"""Drift reads pinned ticket baselines even before a local dispatch admission."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from factory import binding, config, lifecycle, plan
from factory.evidence import EvidenceError
from tests.test_plan import BODY, issue


class PlanDriftTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = config.Config(self.root, "mikeroySoft/district")
        self.responses = {}

    def fixture(self, repo="district", initiative=177, tickets=(175, 176)):
        self.cfg = config.Config(self.root, f"mikeroySoft/{repo}")
        body = BODY.replace("Ordered steps or phases, each one future ticket.",
                            "\n".join(f"NOW #{ticket} bounded work" for ticket in tickets))
        body = body.replace("- #N", "\n".join(f"- #{ticket}" for ticket in tickets))
        parent = issue(initiative, body, ["initiative"])
        baseline = binding.from_issue(self.cfg, initiative, parent)
        self.responses = {f"repos/{self.cfg.repo}/issues/{initiative}": parent}
        for ticket in tickets:
            self.responses[f"repos/{self.cfg.repo}/issues/{ticket}"] = issue(
                ticket, binding.render(baseline))
        return parent, baseline

    def read(self, endpoint, deadline):
        if "?labels=initiative&" in endpoint:
            return [row for row in self.responses.values()
                    if {"name": "initiative"} in row.get("labels", [])], False
        value = self.responses[endpoint]
        if isinstance(value, EvidenceError):
            raise value
        return value, False

    def cli(self, *args, code=0):
        output = io.StringIO()
        with (
            patch.object(config, "load", return_value=self.cfg),
            patch.object(plan, "github_read", side_effect=self.read),
            patch.object(binding, "github_read", side_effect=self.read),
            patch.object(lifecycle, "append", side_effect=AssertionError("drift must be read-only")),
            redirect_stdout(output),
        ):
            result = plan.main(list(args))
        data = json.loads(output.getvalue())
        self.assertEqual(result, code, data)
        self.assertEqual(data["ok"], code == 0, data)
        return data

    def test_list_inspect_and_drift_agree_without_local_admission(self):
        for repo, initiative, tickets in (("district", 177, (175, 176)),
                                          ("factory", 537, (619,))):
            with self.subTest(repo=repo):
                parent, baseline = self.fixture(repo, initiative, tickets)
                listed = self.cli("list")["plans"][0]
                inspected = self.cli("inspect", str(initiative))["plan"]
                for row in (listed, inspected):
                    self.assertFalse(row["malformed"], row["problems"])
                    self.assertEqual(row["links"], list(tickets))
                    for ticket in tickets:
                        self.assertIn(f"NOW #{ticket}", row["sections"]["Plan"])
                for ticket in tickets:
                    result = self.cli("drift", str(ticket))
                    self.assertEqual(result["errors"], [])
                    self.assertEqual(result["drift"]["status"], "unchanged")
                    self.assertEqual(result["drift"]["baseline"], baseline)
                parent["body"] = parent["body"].replace("bounded work", "changed scope")
                for ticket in tickets:
                    report = self.cli("drift", str(ticket))["drift"]
                    self.assertEqual(report["status"], "changed")
                    self.assertEqual(report["changed_sections"], ["Plan"])
                    self.assertEqual(report["baseline"], baseline)
        self.assertFalse((self.cfg.factory / "events.jsonl").exists())

    def test_missing_and_invalid_ticket_baselines_still_fail(self):
        _, baseline = self.fixture()
        ticket = self.responses[f"repos/{self.cfg.repo}/issues/175"]
        for body in ("No binding", "Initiative: #177", binding.render(baseline).replace(
                baseline["sha256"], "0" * 64)):
            with self.subTest(body=body):
                ticket["body"] = body
                result = self.cli("drift", "175", code=1)
                self.assertEqual(result["error"]["code"], "invalid_binding")
                self.assertIsNone(result["drift"])

    def test_ticket_source_failures_are_not_missing_bindings(self):
        self.fixture()
        endpoint = f"repos/{self.cfg.repo}/issues/175"
        for value in (None, {}, {"number": 176, "body": "wrong ticket"},
                      {"number": 175, "body": None}):
            with self.subTest(value=value):
                self.responses[endpoint] = value
                result = self.cli("drift", "175", code=1)
                self.assertEqual(result["error"]["code"], "incomplete_source")
        self.responses[endpoint] = EvidenceError("github_unavailable", "offline", endpoint)
        result = self.cli("drift", "175", code=1)
        self.assertEqual(result["error"]["code"], "github_unavailable")

    def test_unavailable_initiative_retains_ticket_baseline(self):
        _, baseline = self.fixture()
        endpoint = f"repos/{self.cfg.repo}/issues/177"
        self.responses[endpoint] = EvidenceError("github_unavailable", "offline", endpoint)
        result = self.cli("drift", "175", code=1)
        self.assertEqual(result["drift"]["status"], "unavailable")
        self.assertEqual(result["drift"]["baseline"], baseline)
        self.assertIsNone(result["drift"]["observed"])
        self.assertEqual(result["error"]["code"], "partial_collection")
        self.assertEqual(result["errors"][-1]["code"], "source_unavailable")

    def test_retained_admission_wins_over_changed_ticket(self):
        parent, baseline = self.fixture()
        event = {"event": "plan-bound", "ticket": 175, "schema_version": 1,
                 "baseline": baseline,
                 "issue": {"title": "Slice", "body": binding.render(baseline), "comments": []}}
        lifecycle.append(self.cfg.factory / "events.jsonl", event)
        parent["body"] = parent["body"].replace("bounded work", "changed scope")
        replacement = binding.from_issue(self.cfg, 177, parent)
        self.responses[f"repos/{self.cfg.repo}/issues/175"]["body"] = binding.render(replacement)
        result = self.cli("drift", "175")
        self.assertEqual(result["drift"]["status"], "changed")
        self.assertEqual(result["drift"]["baseline"], baseline)
        self.assertEqual(result["drift"]["observed"]["sha256"], replacement["sha256"])
        self.assertEqual(result["sources"][0]["path"], ".factory/events.jsonl")
        lifecycle.append(self.cfg.factory / "events.jsonl", {**event, "schema_version": 2})
        result = self.cli("drift", "175", code=1)
        self.assertEqual(result["error"]["code"], "invalid_binding")


if __name__ == "__main__":
    unittest.main()
