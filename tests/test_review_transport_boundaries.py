"""Reviewer transport selection and the non-OMP external-prompt byte limit."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch


class ReviewTransportBoundariesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.receipt = self.root / "receipt.json"
        self.cfg = config.Config(
            root=self.root, repo="example/repo", reviewer_json_mode=False,
        )
        for name, value in (
            ("cfg", self.cfg), ("ROOT", self.root),
            ("EVENTS", self.root / "events.jsonl"), ("REPO", self.cfg.repo),
        ):
            self.enterContext(mock.patch.object(dispatch, name, value, create=True))
        self.enterContext(mock.patch.dict(os.environ, {"FACTORY_LIFECYCLE_CONTEXT": ""}))
        self.enterContext(mock.patch.object(dispatch, "_review_policy", return_value=("", 5)))
        self.enterContext(mock.patch.object(dispatch, "_review_retry_delay", return_value=0))

    def reviewer(self, name):
        executable = self.root / name
        executable.write_text(f"#!{sys.executable}\n" + '''
import json, sys
from pathlib import Path
argument = sys.argv[-1]
payload = Path(argument[1:]).read_text(encoding='utf-8') if argument.startswith('@') else argument
Path(sys.argv[1]).write_text(json.dumps({
    'argument': argument, 'payload': payload, 'cwd': str(Path.cwd()),
}))
print('```json\\n{"verdict":"APPROVE","findings":[]}\\n```\\nVERDICT: APPROVE')
''')
        executable.chmod(0o755)
        return [str(executable), str(self.receipt), "{prompt}"]

    def external_review(self, diff):
        self.receipt.unlink(missing_ok=True)
        publications = []
        real_run = dispatch.run

        def run(command, **kwargs):
            if command[:2] != ["gh", "api"]:
                return real_run(command, **kwargs)
            if "--method" in command:
                publications.append(command)
            return subprocess.CompletedProcess(command, 0, diff, "")

        with mock.patch.object(dispatch, "run", side_effect=run):
            dispatch.review_external_pr(1085, "base", "head")
        events = [json.loads(line) for line in dispatch.EVENTS.read_text().splitlines()]
        terminal = next(event for event in reversed(events) if event.get("kind") == "exit")
        return publications, terminal

    def test_non_omp_external_prompt_utf8_limit(self):
        self.cfg.reviewer = self.reviewer("alpha-reviewer")
        publications, terminal = self.external_review("")
        self.assertEqual(terminal["outcome"], "approved")
        self.assertEqual(len(publications), 1)
        overhead = len(json.loads(self.receipt.read_text())["payload"].encode())
        for size in (120 * 1024 - 1, 120 * 1024, 120 * 1024 + 1):
            with self.subTest(prompt_bytes=size):
                count, remainder = divmod(size - overhead, 2)
                diff = "é" * count + "x" * remainder
                publications, terminal = self.external_review(diff)
                if size > 120 * 1024:
                    self.assertEqual(publications, [])
                    self.assertFalse(self.receipt.exists())
                    self.assertEqual(
                        (terminal["outcome"], terminal["reason"]),
                        ("unknown", "prompt_too_large"),
                    )
                else:
                    self.assertEqual(terminal["outcome"], "approved")
                    self.assertEqual(len(publications), 1)
                    seen = json.loads(self.receipt.read_text())
                    self.assertEqual(len(seen["payload"].encode()), size)
                    self.assertIn(diff, seen["payload"])
                    self.assertEqual(seen["argument"], seen["payload"])
                    self.assertFalse(Path(seen["cwd"]).exists())

    def test_omp_external_prompt_uses_file(self):
        self.cfg.reviewer = self.reviewer("omp")
        diff = "é" * (120 * 1024)
        publications, terminal = self.external_review(diff)
        self.assertEqual(terminal["outcome"], "approved")
        self.assertEqual(len(publications), 1)
        seen = json.loads(self.receipt.read_text())
        self.assertEqual(seen["argument"], "@review-prompt.md")
        self.assertIn(diff, seen["payload"])
        self.assertFalse(Path(seen["cwd"]).exists())

    def test_ticket_transport_uses_selected_executable(self):
        for args in (
            ["init", "-q"], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "base"],
        ):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.root, text=True,
        ).strip()
        prompt = "Review the gated snapshot: é"
        for name in ("alpha-reviewer", "omp"):
            for explicit in (False, True):
                with self.subTest(executable=name, explicit=explicit):
                    selected = self.reviewer(name)
                    self.cfg.reviewer = self.reviewer("omp" if name != "omp" else "alpha-reviewer")
                    if not explicit:
                        self.cfg.reviewer = selected
                    result = dispatch.run_reviewer(
                        self.root, prompt, head, base_ref=head,
                        reviewer=selected if explicit else None,
                    )
                    self.assertTrue(result["accepted"], result["findings"])
                    self.assertEqual(result["verdict"], "APPROVE")
                    self.assertEqual(result["attempts"], 1)
                    seen = json.loads(self.receipt.read_text())
                    self.assertEqual(seen["payload"], prompt)
                    self.assertEqual(
                        seen["argument"], "@review-prompt.md" if name == "omp" else prompt,
                    )
                    self.assertFalse(Path(seen["cwd"]).exists())


if __name__ == "__main__":
    unittest.main()
