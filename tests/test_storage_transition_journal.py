"""Human ownership changes survive post-subprocess journal exhaustion."""
import errno
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, lifecycle


class TransitionChildJournalStorageTest(unittest.TestCase):
    def test_human_transition_child_exit_storage_preserves_success_but_retries_failure(self):
        original_unclaim = dispatch.unclaim
        popen = subprocess.Popen
        for code in (0, 1):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                dispatch.configure(config.Config(root, "acme/widgets"))
                receipt = root / "command-completed"
                script = f"from pathlib import Path; Path({str(receipt)!r}).write_text('done'); raise SystemExit({code})"
                commands = []

                def launch(argv, *args, _commands=commands, _script=script, **kwargs):
                    _commands.append(argv)
                    return popen([sys.executable, "-c", _script], *args, **kwargs)

                with mock.patch.dict(os.environ, {lifecycle.CONTEXT_ENV: ""}), \
                        mock.patch.object(dispatch.subprocess, "Popen", side_effect=launch), \
                        mock.patch.object(lifecycle.Execution, "child_done", side_effect=OSError(
                            errno.ENOSPC, "child-exit journal full",
                        )) as child_done, \
                        mock.patch.object(dispatch, "unclaim") as recovery_release, \
                        lifecycle.scope(dispatch.EVENTS, "ticket", ticket=7), \
                        dispatch.runner_storage_recovery(7):
                    original_unclaim(7, "--remove-label", config.LABEL_AGENT,
                                     "--add-label", config.LABEL_HUMAN)
                self.assertEqual(receipt.read_text(), "done")
                child_done.assert_called_once()
                self.assertEqual(len(commands), 1)
                self.assertIn(config.LABEL_HUMAN, commands[0])
                if code == 0:
                    recovery_release.assert_not_called()
                else:
                    recovery_release.assert_called_once_with(
                        7, "--remove-label", config.LABEL_HUMAN, "--add-label", config.LABEL_AGENT,
                        assignee_last=True, check=True,
                    )
