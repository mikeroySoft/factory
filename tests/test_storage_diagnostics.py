"""Storage diagnostic prerequisite coverage for dispatch fixup consumers."""
import sys
import unittest


class StorageDiagnosticTest(unittest.TestCase):
    def test_classifier_accepts_bytes_and_none_and_excludes_expected_diagnostics(self) -> None:
        from factory import runner
        cases = [
            (None, None),
            (b"", None),
            (b"\xff\nIOError: [Errno 28] exhausted capacity\n",
             "IOError: [Errno 28] exhausted capacity"),
            ("ENOSPC: scratch allocation failed\n", "ENOSPC: scratch allocation failed"),
            ("runner_storage_low: scratch allocation failed\n",
             "runner_storage_low: scratch allocation failed"),
            (("warning: ENOSPC expected\nWARN: No space left on device\n"
              "expected: os error 28\ncheck.py:8: ResourceWarning: ENOSPC\n"), None),
            ("E   OSError: [Errno 28] exhausted capacity\n",
             "OSError: [Errno 28] exhausted capacity"),
            (("OSError: [Errno 2] missing file\n"
              "AssertionError: expected failure\nOSError: [Errno 28] quoted\n"), None),
        ]
        for output, expected in cases:
            with self.subTest(output=output):
                self.assertEqual(runner.storage_diagnostic(output), expected)

    def test_pytest_long_cleanup_chain_is_infrastructure(self) -> None:
        from factory import runner

        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                # pytest's default --tb=long has source excerpts, not Traceback headers.
                output = (
                    "_________________________________ test_cleanup _________________________________\n\n"
                    "    def test_cleanup():\n"
                    "        try:\n"
                    ">           raise AssertionError('ordinary product regression')\n"
                    "E           AssertionError: ordinary product regression\n\n"
                    "test_cleanup.py:3: AssertionError\n\n"
                    f"{marker}\n\n"
                    "    def test_cleanup():\n"
                    "        try:\n"
                    "            raise AssertionError('ordinary product regression')\n"
                    "        except AssertionError:\n"
                    ">           raise OSError(28, 'No space left on device')\n"
                    "E           OSError: [Errno 28] No space left on device\n\n"
                    "test_cleanup.py:5: OSError\n"
                )
                self.assertIsNotNone(runner.storage_diagnostic(output))

    def test_bare_assertion_quoting_complete_traceback_chain_is_product_failure(self) -> None:
        import subprocess

        from factory import runner

        for marker in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ):
            with self.subTest(marker=marker):
                message = (
                    "Traceback (most recent call last):\n"
                    '  File "inner.py", line 2, in check\n'
                    "AssertionError: nested regression\n\n"
                    f"{marker}\n\n"
                    "Traceback (most recent call last):\n"
                    '  File "inner.py", line 4, in cleanup\n'
                    "OSError: [Errno 28] quoted"
                )
                source = f"raise AssertionError({message!r})\n"
                proc = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, check=False)
                self.assertIsNone(runner.storage_diagnostic(proc.stderr))

    def test_expected_warning_does_not_hide_later_genuine_diagnostic(self) -> None:
        from factory import runner

        output = "warning: expected ENOSPC\nOSError: [Errno 28] exhausted capacity\n"
        self.assertEqual(
            runner.storage_diagnostic(output), "OSError: [Errno 28] exhausted capacity",
        )
