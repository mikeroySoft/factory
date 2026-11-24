"""Dispatch fixtures must never spend real reviewer calls on the pre-pass probe."""
import os
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = """
import sys
import unittest
from unittest import mock
from factory import dispatch

names = [
    "tests.test_engine_yield.EngineYieldTest",
    "tests.test_stage_success.StageSuccessTest",
    "tests.test_drain.DrainPassTest.test_running_pass_ignores_flag_written_mid_pass",
    "tests.test_factory.DispatchTest.test_dispatch_intakes_opted_in_pr_heads_once",
]
loader = unittest.TestLoader()
if sys.argv[1] == "discover":
    # Import the same modules as the attempt gate and mutation runner, then run
    # the affected entrypoint fixtures without recursively running this test.
    loader.discover("tests")
suite = loader.loadTestsFromNames(names)
with mock.patch.object(dispatch, "_run_reviewer", side_effect=AssertionError(
    "dispatch.main fixture reached a real reviewer/model invocation"
)):
    result = unittest.TextTestRunner().run(suite)
sys.exit(not result.wasSuccessful())
"""


class ReviewerFixtureIsolationTest(unittest.TestCase):
    def test_dispatch_fixtures_never_invoke_a_real_reviewer(self):
        for mode in ("named", "discover"):
            with self.subTest(mode=mode):
                proc = subprocess.run(
                    [sys.executable, "-c", SCRIPT, mode], cwd=ROOT,
                    env=os.environ | {"PYTHONPATH": str(ROOT)},
                    capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
