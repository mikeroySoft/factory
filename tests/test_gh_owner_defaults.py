"""Shared GitHub fixtures must answer the read-only #488 owner-state probe."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.gh_helpers import owner_state_default, owner_state_json
from tests.test_factory import stub_bin
from tests.test_host_claims import FakeGitHub


class OwnerDefaultsTest(unittest.TestCase):
    def test_shared_fakes_default_unhandled_owner_reads(self):
        labels = ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]
        timeline = ["api", "repos/acme/widgets/issues/7/timeline", "--paginate", "--slurp"]
        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(stub_bin(Path(tmp), gh=":")) / "gh"
            for args, expected in ((labels, {"labels": []}), (timeline, [[]])):
                with self.subTest(adapter="shell", args=args):
                    result = subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
            with self.subTest(adapter="in-process"):
                self.assertEqual(github.json("tank", labels)["labels"], github.issue["labels"])
                self.assertEqual(github.json("tank", timeline), [[]])

    def test_shared_fakes_answer_owner_reads(self):
        labels = ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]
        timeline = ["api", "repos/acme/widgets/issues/7/timeline", "--paginate", "--slurp"]
        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(stub_bin(Path(tmp), gh='''
case "$1 $2" in
  "pr view") echo unsupported >&2; exit 1;;
esac
''')) / "gh"
            for args, expected in ((labels, {"labels": []}), (timeline, [[]])):
                with self.subTest(adapter="shell", args=args):
                    result = subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
            with self.subTest(adapter="in-process"):
                self.assertEqual(github.json("tank", labels)["labels"], github.issue["labels"])
                self.assertEqual(github.json("tank", timeline), [[]])

            result = subprocess.run([str(gh), "pr", "view", "7"], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("unsupported", result.stderr)

    def test_explicit_shell_owner_responses_and_errors_win(self):
        labels = ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]
        timeline = ["api", "repos/acme/widgets/issues/7/timeline", "--paginate", "--slurp"]
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(stub_bin(Path(tmp), gh='''
case "$1" in
  issue) echo '{"labels":[{"name":"factory-held"}]}';;
  api) echo '[[{"event":"commented","body":"Owner decision: hold"}]]';;
esac
''')) / "gh"
            for args, expected in (
                (labels, {"labels": [{"name": "factory-held"}]}),
                (timeline, [[{"event": "commented", "body": "Owner decision: hold"}]]),
            ):
                with self.subTest(args=args):
                    result = subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
            for payload in ("not-json", "[]", '{"labels":null}', '{"labels" : [] }'):
                stub_bin(Path(tmp), gh=f"printf '%s\\n' '{payload}'")
                result = subprocess.run([str(gh), *labels], capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, payload + "\n")
            stub_bin(Path(tmp), gh="echo provider-unavailable >&2; exit 23")
            result = subprocess.run([str(gh), *timeline], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 23)
            self.assertEqual(result.stdout, "")
            self.assertIn("provider-unavailable", result.stderr)

    def test_broad_issue_fixture_gets_only_missing_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(stub_bin(Path(tmp), gh="""echo '{"title":"Fixture","body":"Scope"}'""")) / "gh"
            for fields, expected in (
                ("labels", {"title": "Fixture", "body": "Scope", "labels": []}),
                ("title,body", {"title": "Fixture", "body": "Scope"}),
            ):
                args = ["issue", "view", "7", "--repo", "acme/widgets", "--json", fields]
                result = subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)
        args = ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]
        query = owner_state_json(return_value={"title": "Fixture"})
        self.assertEqual(query(args), {"title": "Fixture", "labels": []})
        explicit = {"labels": [{"name": "factory-held"}]}
        self.assertIs(owner_state_json(return_value=explicit)(args), explicit)

    def test_owner_probes_do_not_consume_legacy_sequence(self):
        query = owner_state_json(side_effect=[{"number": 70}, ValueError("provider failed")])
        self.assertEqual(query(["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]),
                         {"labels": []})
        self.assertEqual(query(["api", "repos/acme/widgets/issues/7/timeline", "--paginate", "--slurp"]),
                         [[]])
        self.assertEqual(query(["pr", "view", "70"]), {"number": 70})
        with self.assertRaisesRegex(ValueError, "provider failed"):
            query(["pr", "view", "70"])

    def test_only_exact_owner_reads_get_defaults(self):
        for args in (
            ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels,assignees"],
            ["api", "repos/acme/widgets/issues/7/comments", "--paginate", "--slurp"],
            ["api", "repos/acme/widgets/issues/7/timeline", "--method", "POST"],
            ["api", "repos/acme/widgets/issues/7/timeline", "--paginate"],
        ):
            with self.subTest(args=args):
                self.assertIs(owner_state_default(args), NotImplemented)
        self.assertEqual(owner_state_json(return_value={"labels": ["explicit"]})(["issue", "view"]),
                         {"labels": ["explicit"]})
        self.assertEqual(owner_state_json(side_effect=lambda args: args)(["pr", "list"]), ["pr", "list"])


if __name__ == "__main__":
    unittest.main()
