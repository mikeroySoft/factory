"""Two gate invocations continue real mutation trials on one exact reviewed checkout."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import gate, mutation_scope
from tests.test_mutation_scope import build_repo, commit

ROOT = Path(__file__).resolve().parents[1]
# Only the clock is synthetic: sampling, copies, baseline, Cosmic Ray trials,
# authenticated checkpoints, trusted launcher and gate verdict all run for real.
CLOCK = '''
_real_run = subprocess.run
_now = [1000.0]
time.monotonic = lambda: _now[0]
WORKERS = 1

def _measured_run(command, **kwargs):
    result = _real_run(command, **kwargs)
    if command[:1] == ["env"]:
        _now[0] += 0.5
    return result

subprocess.run = _measured_run
from cosmic_ray import mutating
_real_mutate = mutating.mutate_and_test

def _measured_mutate(*args):
    result = _real_mutate(*args)
    _now[0] += 1.1
    return result

mutating.mutate_and_test = _measured_mutate
'''


class MutationResumeGateTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = directory / "repo"
        home = directory / "home"
        home.mkdir()
        self.home = home
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(home), "UV_OFFLINE": "1"}))
        files = {name: (ROOT / name).read_text() for name in (
            "factory/__init__.py", "factory/mutation_scope.py", "factory/mutation_checkpoint.py",
            "scripts/mutation.py", "pyproject.toml", "uv.lock",
        )}
        source = files["scripts/mutation.py"]
        files["scripts/mutation.py"] = source.replace(
            'if __name__ == "__main__":\n    sys.exit(main())',
            'if __name__ == "__main__":\n' + "\n".join("    " + row for row in CLOCK.splitlines())
            + '\n    sys.exit(main())')
        command = ["uv", "run", "--frozen", "--no-managed-python", "--group", "mutation",
                   "python", "scripts/mutation.py"]
        files.update({
            ".factory.toml": '[repo]\nslug = "local/resume"\n'
                '[[gate.check]]\nname = "mutation"\nwhen = "pr"\nproof = "mutation-v1"\n'
                'run = ' + json.dumps(command) + '\n',
            "factory/example.py": "value = 0\n",
            "AGENTS.md": "`factory/example.py` `tests/test_example.py`\n",
            "tests/test_example.py": "import unittest\nfrom factory.example import value\n"
                "class ExampleTest(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(value, 1)\n",
        })
        self.files = files
        self.base, self.head = build_repo(self.root, files, {"factory/example.py": "value = 1\n"})

    def invoke(self, name, duration):
        report = self.root / ".factory" / (name + ".md")
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()):
            code = gate.main(["--base", self.base, "--tier", "pr", "--mutation-proof",
                              "--blocking-mutation", "--mutation-duration", duration,
                              "--report", str(report)])
        return code, report.read_text()

    def test_actual_legacy_producer_is_rejected_before_running_head_tests(self):
        # The kept implementation before authentication/isolation, not a head stub.
        legacy = mutation_scope._git(
            ROOT, "show", "75500843527ef431f4a13a29317f3e427b5c7490:scripts/mutation.py")
        marker = self.root.parent / "legacy-baseline-ran"
        self.root = self.root.parent / "legacy-repo"
        files = {**self.files, "scripts/mutation.py": legacy}
        self.base, self.head = build_repo(self.root, files, {
            "factory/example.py": "value = 1\n",
            "tests/test_example.py": self.files["tests/test_example.py"]
                + f"\nfrom pathlib import Path\nPath({str(marker)!r}).touch()\n",
        })
        code, report = self.invoke("legacy", "80")
        self.assertEqual(code, 1, report)
        self.assertIn("base-pinned mutation producer lacks checkpoint isolation", report)
        self.assertFalse(marker.exists())

    def test_gate_does_not_accept_fabricated_terminal_results(self):
        self.head = commit(self.root, {"tests/test_example.py":
            "import unittest\nclass ExampleTest(unittest.TestCase):\n"
            "    def test_value(self): self.assertTrue(True)\n"}, "surviving control")
        code, first = self.invoke("survivors", "80")
        self.assertEqual(code, 1, first)
        checkpoints = list(self.home.glob(".cache/factory/mutation-resume/*/*.json"))
        self.assertTrue(checkpoints)
        for path in checkpoints:
            record = json.loads(path.read_text())
            record["result"].update(test_outcome="killed", output="", diff="")
            path.write_text(json.dumps(record))
        code, forged = self.invoke("forged", "80")
        self.assertEqual(code, 1, forged)
        self.assertNotIn("resumed ", forged)
        self.assertIn("blocking survivors", forged)

    def test_two_gates_resume_then_match_uninterrupted_and_reject_other_head(self):
        code, partial = self.invoke("first", "62")
        self.assertEqual(code, 1, partial)
        self.assertIn("ran 1 of", partial)
        self.assertIn("incomplete", partial)
        code, resumed = self.invoke("second", "80")
        self.assertEqual(code, 0, resumed)
        self.assertIn("resumed 1 of", resumed)
        self.assertIn(f"head={self.head}", resumed)
        checkpoint = self.home / ".cache/factory/mutation-resume"
        for path in checkpoint.iterdir():
            if path.is_dir():
                shutil.rmtree(path)
        code, uninterrupted = self.invoke("uninterrupted", "80")
        self.assertEqual(code, 0, uninterrupted)
        self.assertNotIn("resumed ", uninterrupted)
        def verdict(report):
            return [row for row in report.splitlines()
                    if row.startswith(("Mutation proof:", "mutation proof:"))]
        self.assertEqual(verdict(resumed), verdict(uninterrupted))
        self.head = commit(self.root, {"docs/guide.md": "different head\n"}, "other head")
        code, other_head = self.invoke("other-head", "80")
        self.assertEqual(code, 0, other_head)
        self.assertNotIn("resumed ", other_head)
        self.assertIn(f"head={self.head}", other_head)
