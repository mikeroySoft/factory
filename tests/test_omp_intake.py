"""External PR intake transports reviewer prompts without exceeding argv limits."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle

APPROVE = '```json\n{"verdict":"APPROVE","findings":[]}\n```\nVERDICT: APPROVE'
LIMIT = 120 * 1024


class OmpIntakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=self.root, check=True)
        (self.root / "README").write_text("base\n")
        subprocess.run(["git", "add", "README"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.root, check=True)
        self.base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.root, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        self.diff = "seed"
        self.posts: list[list[str]] = []
        self.real_run = dispatch.run
        self.enterContext(mock.patch.object(dispatch, "run", side_effect=self._run))
        self.cfg = config.Config(root=self.root, repo="acme/widgets", reviewer_json_mode=False)
        self.enterContext(mock.patch.multiple(
            dispatch, cfg=self.cfg, ROOT=self.root, REPO=self.cfg.repo,
            FACTORY=self.cfg.factory, EVENTS=self.cfg.factory / "events.jsonl", create=True,
        ))
        self.cfg.factory.mkdir(exist_ok=True)
        self.enterContext(mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}))

    def _run(self, command: list[str], **kwargs):
        if command[:2] == ["gh", "api"] and "compare" in command[2]:
            return subprocess.CompletedProcess(command, 0, self.diff, "")
        if command[:4] == ["gh", "api", "--method", "POST"]:
            self.posts.append(command)
            return subprocess.CompletedProcess(command, 0, "{}", "")
        return self.real_run(command, **kwargs)

    def _configure(self, name: str) -> Path:
        receipt = self.root / f"{name}.json"
        probe = self.root / name
        probe.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "prompt = sys.stdin.read() if Path(sys.argv[0]).name == 'omp' else sys.argv[-1]\n"
            f"Path({str(receipt)!r}).write_text(json.dumps({{"
            "'prompt': prompt, 'argv': sys.argv[1:], 'cwd': str(Path.cwd())}))\n"
            f"print({APPROVE!r})\n"
        )
        probe.chmod(0o700)
        self.cfg.reviewer = [str(probe), "--probe-flag", "{prompt}"]
        return receipt

    def _review(self, number: int = 17) -> None:
        dispatch.review_external_pr(number, self.base, f"head-{number}")

    def _prompt_for_size(
        self, receipt: Path, size: int, prefix: str = "", number: int = 17,
    ) -> str:
        self.diff = "seed"
        self._review(number)
        initial = json.loads(receipt.read_text())["prompt"]
        self.posts.clear()
        receipt.unlink()
        fixed = len(initial.encode()) - len("seed")
        self.assertLessEqual(fixed + len(prefix.encode()), size)
        self.diff = prefix + "x" * (size - fixed - len(prefix.encode()))
        return initial

    def _exit(self) -> dict:
        return next(
            row for row in reversed(lifecycle.read_events(dispatch.EVENTS))
            if row.get("kind") == "exit" and row.get("stage") == "review"
        )

    def test_omp_multimegabyte_diff_reaches_intact_stdin_and_publishes_review(self) -> None:
        receipt = self._configure("omp")
        baseline = self._prompt_for_size(receipt, 3 * 1024 * 1024, "π\n")

        class NoninternedPath(type(Path())):
            @property
            def name(self):
                return super().name.encode().decode()

        basename = NoninternedPath(self.root / "omp").name
        self.assertEqual(basename, "omp")
        self.assertIsNot(basename, sys.intern("omp"))
        with mock.patch.object(dispatch, "Path", NoninternedPath):
            self._review()

        seen = json.loads(receipt.read_text())
        self.assertGreater(len(seen["prompt"].encode()), 128 * 1024)
        self.assertEqual(seen["prompt"], baseline.replace("seed", self.diff))
        self.assertEqual(seen["argv"], ["--probe-flag"])
        self.assertLess(sum(map(len, seen["argv"])), 1024)
        self.assertFalse(Path(seen["cwd"]).exists())
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][4], "repos/acme/widgets/pulls/17/reviews")
        self.assertIn("commit_id=head-17", self.posts[0])
        self.assertIn("event=APPROVE", self.posts[0])
        body = next(arg for arg in self.posts[0] if arg.startswith("body="))
        self.assertIn("VERDICT: APPROVE", body)
        self.assertEqual((self._exit()["outcome"], self._exit()["reason"]), ("approved", "APPROVE"))

    def test_non_omp_names_on_both_sides_of_omp_keep_permitted_prompt_in_argv(self) -> None:
        for index, name in enumerate(("aaa", "zzz"), 20):
            with self.subTest(name=name):
                receipt = self._configure(name)
                baseline = self._prompt_for_size(receipt, LIMIT, number=index)
                self._review(index)
                seen = json.loads(receipt.read_text())
                expected = baseline.replace("seed", self.diff)
                self.assertEqual(seen["prompt"], expected)
                self.assertEqual(seen["argv"], ["--probe-flag", expected])
                self.assertEqual(self.posts[0][4], f"repos/acme/widgets/pulls/{index}/reviews")
                self.assertIn(f"commit_id=head-{index}", self.posts[0])
                self.assertEqual(self._exit()["outcome"], "approved")

    def test_non_omp_utf8_prompt_boundary_is_measured_in_bytes(self) -> None:
        receipt = self._configure("aaa")
        cases = (LIMIT - 121, LIMIT - 1, LIMIT, LIMIT + 1, LIMIT + 121)
        for index, size in enumerate(cases, 30):
            with self.subTest(size=size):
                baseline = self._prompt_for_size(receipt, size, "π", number=index)
                self._review(index)
                if size <= LIMIT:
                    seen = json.loads(receipt.read_text())
                    self.assertEqual(seen["prompt"], baseline.replace("seed", self.diff))
                    self.assertEqual(len(seen["prompt"].encode()), size)
                    self.assertEqual(len(self.posts), 1)
                    self.assertIn(f"commit_id=head-{index}", self.posts[0])
                    self.assertEqual(self._exit()["outcome"], "approved")
                else:
                    self.assertFalse(receipt.exists())
                    self.assertEqual(self.posts, [])
                    self.assertEqual(
                        (self._exit()["outcome"], self._exit()["reason"]),
                        ("unknown", "prompt_too_large"),
                    )


if __name__ == "__main__":
    unittest.main()
