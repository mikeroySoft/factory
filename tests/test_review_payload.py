"""Real exec regression for OMP review packets beyond the host's ARG_MAX."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch


class ReviewPayloadTest(unittest.TestCase):
    def test_omp_review_payload_larger_than_arg_max(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            for args in (
                ["init", "-q", "-b", "main"],
                ["config", "user.name", "Fixture"],
                ["config", "user.email", "fixture@example.com"],
            ):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            (repo / "source.txt").write_text("base\n")
            for args in (["add", "."], ["-c", "commit.gpgsign=false", "commit", "-qm", "base"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            subprocess.run(["git", "update-ref", "refs/remotes/origin/main", head], cwd=repo, check=True)
            omp = root / "omp"
            receipt = root / "receipt.json"
            omp.write_text(f"#!{sys.executable}\n" + '''
import hashlib, json, sys
from pathlib import Path
argument = sys.argv[-1]
payload = Path(argument[1:]).read_text() if argument.startswith('@') else argument
Path(sys.argv[sys.argv.index('--receipt') + 1]).write_text(json.dumps({
    'sha256': hashlib.sha256(payload.encode()).hexdigest(),
    'argv_bytes': sum(len(arg.encode()) + 1 for arg in sys.argv),
    'cwd': str(Path.cwd()),
    'snapshot': Path('snapshot/source.txt').read_text(),
}))
reply = '```json\\n{"verdict":"APPROVE","findings":[]}\\n```\\nVERDICT: APPROVE'
mode = sys.argv[sys.argv.index('--mode') + 1]
print(json.dumps({'type': 'message_end', 'message': {
    'role': 'assistant', 'content': reply,
}}) if mode == 'json' else reply)
''')
            omp.chmod(0o755)
            arg_max = os.sysconf("SC_ARG_MAX")
            prompt = "Review packet: é\n" + "x" * (arg_max + 1)
            self.assertGreater(len(prompt.encode()), arg_max)
            cfg = config.Config(root=repo, repo="example/repo", reviewer=[
                str(omp), "-p", "--no-session", "--model", "fixture/model",
                "--receipt", str(receipt), "{prompt}",
            ])
            with mock.patch.object(dispatch, "cfg", cfg, create=True), \
                    mock.patch.object(dispatch, "_review_policy", return_value=("", 5)), \
                    mock.patch.object(dispatch, "_review_retry_delay", return_value=0):
                for json_mode in (True, False):
                    with self.subTest(json_mode=json_mode):
                        cfg.reviewer_json_mode = json_mode
                        cfg.reviewer[1:1] = ["--mode", "text"] if not json_mode else []
                        result = dispatch.run_reviewer(repo, prompt, head)
                        self.assertTrue(result["accepted"], result["findings"])
                        self.assertEqual(result["verdict"], "APPROVE")
                        self.assertEqual(result["attempts"], 1)
                        seen = json.loads(receipt.read_text())
                        self.assertEqual(seen["sha256"], hashlib.sha256(prompt.encode()).hexdigest())
                        self.assertLess(seen["argv_bytes"], arg_max)
                        self.assertEqual(seen["snapshot"], "base\n")
                        self.assertNotEqual(Path(seen["cwd"]), repo)
                        self.assertFalse(Path(seen["cwd"]).exists(), "review payload leaked after launch")


if __name__ == "__main__":
    unittest.main()
