"""Keep the scripted runner clock separate from real startup recovery."""
from __future__ import annotations

import contextlib
import io
import subprocess
from unittest import mock

from scripts import mutation
from tests.test_mutation_proof import KILLED, NOT_STARTED_CLOCK, RunnerHarness, fake_runner


class MutationStartupTest(RunnerHarness):
    def setUp(self) -> None:
        super().setUp()
        self.registry = self.root.parent / "jobs"
        self.registry.mkdir()
        self.enterContext(mock.patch.object(mutation, "DarwinShardScope"))
        self.enterContext(mock.patch.object(mutation, "darwin_job_parent",
                                            return_value=(1, self.registry)))

    def test_scripted_clock_keeps_its_outcome_with_darwin_startup(self) -> None:
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform), \
                    mock.patch.object(mutation.sys, "platform", platform):
                clock = iter((*NOT_STARTED_CLOCK, 3))
                code, output, _ = self.runner(["--blocking"], clock=clock)
                record = self.record()
                self.assertEqual(code, 0, output)
                self.assertEqual((record["status"], record["reason"],
                                  record["counts"]["not_started"]), ("incomplete", "deadline", 1))
                self.assertEqual(next(clock), 3)

    def test_real_startup_sweep_precedes_enumeration_and_baseline(self) -> None:
        self.enterContext(mock.patch.object(mutation.sys, "platform", "darwin"))
        for clean in (True, False):
            with self.subTest(clean=clean), fake_runner(KILLED) as observed:
                job = self.registry / "factory-test-shards-abandoned"
                job.mkdir()
                if not clean:
                    (job / "job.plist").touch()
                def process(command, *, run=mutation.subprocess.run, **kwargs):
                    if command[:2] == ["/bin/launchctl", "bootout"]:
                        return subprocess.CompletedProcess(command, 1)
                    return run(command, **kwargs)

                def sample(*_args, job=job):
                    self.assertFalse(job.exists(), "enumerated before recovering the job")
                    return [], 0

                outcome = {}
                with mock.patch.object(mutation, "sample", side_effect=sample) as enumeration, \
                        mock.patch.object(mutation.subprocess, "run", side_effect=process), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    code = mutation._main(["--blocking"], outcome, self.base, proof=True)

                if clean:
                    self.assertEqual((code, outcome["status"]), (0, "complete"), output.getvalue())
                    enumeration.assert_called_once()
                    self.assertIn("env", [name for name, *_ in observed])
                else:
                    self.assertEqual((code, outcome["status"], outcome["reason"]),
                                     (1, "incomplete", "abandoned-mutation-jobs"))
                    enumeration.assert_not_called()
                    self.assertNotIn("env", [name for name, *_ in observed])
                    self.assertTrue((job / "retired.plist").exists())
