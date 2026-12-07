"""Shared GitHub fixtures must answer the read-only #488 owner-state probe."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_factory import stub_bin
from tests.test_host_claims import FakeGitHub


class OwnerDefaultsTest(unittest.TestCase):
    def test_shared_fakes_answer_owner_reads(self):
        labels = ["issue", "view", "7", "--repo", "acme/widgets", "--json", "labels"]
        timeline = ["api", "repos/acme/widgets/issues/7/timeline", "--paginate", "--slurp"]
        github = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(stub_bin(Path(tmp), gh="echo unsupported >&2; exit 1")) / "gh"
            for args, expected in ((labels, {"labels": []}), (timeline, [[]])):
                with self.subTest(adapter="shell", args=args):
                    result = subprocess.run([str(gh), *args], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
            with self.subTest(adapter="in-process"):
                self.assertEqual(github.json("tank", labels)["labels"], github.issue["labels"])
                self.assertEqual(github.json("tank", timeline), [[]])


if __name__ == "__main__":
    unittest.main()
