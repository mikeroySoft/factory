"""Classify real exception chains without promoting quoted reports to infrastructure."""
from __future__ import annotations

import io
import traceback
import unittest

from factory import runner
from scripts import mutation

CLASSIFIERS = (runner.storage_diagnostic, mutation.storage_diagnostic)
CHAIN_MARKERS = (
    "During handling of the above exception, another exception occurred:",
    "The above exception was the direct cause of the following exception:",
)
TRACEBACK = "Traceback (most recent call last):"
STORAGE = "OSError: [Errno 28] No space left on device"


class StorageClassifierEdgesTest(unittest.TestCase):
    def assert_report(self, report: str, expected: str | None) -> None:
        for classifier in CLASSIFIERS:
            with self.subTest(classifier=classifier.__module__):
                self.assertEqual(classifier(report), expected, report)

    def test_leading_chain_markers_do_not_require_an_earlier_exception(self):
        # Captured stderr can start at the chain separator or its preceding blank.
        for prefix in ("", "\n"):
            for marker in CHAIN_MARKERS:
                with self.subTest(prefix=prefix, marker=marker):
                    self.assert_report(f"{prefix}{marker}\n\n{TRACEBACK}\n{STORAGE}\n", STORAGE)

    def test_real_cleanup_chain_preserves_captured_line_endings(self):
        for newline in ("\r\n", "\r"):
            for marker in CHAIN_MARKERS:
                with self.subTest(newline=newline, marker=marker):
                    report = (
                        f"{TRACEBACK}\nAssertionError: product regression\n\n{marker}\n\n"
                        f"{TRACEBACK}\n{STORAGE}\n"
                    )
                    self.assert_report(report.replace("\n", newline), STORAGE)

    def test_real_traceback_chains_clear_the_previous_product_assertion(self):
        # The marker is at indices 2, 3 and 4, exercising short and full tracebacks.
        for prefix in ("", TRACEBACK + "\n", "stderr follows:\n" + TRACEBACK + "\n"):
            for marker in CHAIN_MARKERS:
                with self.subTest(prefix=prefix, marker=marker):
                    self.assert_report(
                        f"{prefix}AssertionError: product regression\n\n{marker}\n\n"
                        f'{TRACEBACK}\n  File "cleanup.py", line 8, in cleanup\n{STORAGE}\n',
                        STORAGE,
                    )

    def test_truncated_chain_markers_remain_product_failures(self):
        # A last/penultimate marker or a header at EOF is not a storage diagnostic.
        for prefix in ("", "\n", "AssertionError: incomplete captured report\n\n"):
            for marker in CHAIN_MARKERS:
                for suffix in ("", "\n", "\n\n", f"\n\n{TRACEBACK}\n"):
                    with self.subTest(prefix=prefix, marker=marker, suffix=suffix):
                        self.assert_report(prefix + marker + suffix, None)

    def test_quoted_chain_requires_both_adjacent_blank_lines(self):
        for before, after in (("\n", "\n\n"), ("\n\n", "\n"), ("\n", "\n")):
            for marker in CHAIN_MARKERS:
                with self.subTest(before=before, after=after, marker=marker):
                    self.assert_report(
                        f"AssertionError: malformed captured report{before}{marker}{after}"
                        f"{TRACEBACK}\n{STORAGE}\n",
                        None,
                    )

    def test_pytest_source_excerpt_chain_is_a_real_cleanup_error(self):
        for marker in CHAIN_MARKERS:
            with self.subTest(marker=marker):
                self.assert_report(
                    "____________________________ test_cleanup ____________________________\n\n"
                    "    def test_cleanup():\n"
                    ">       assert ready\n"
                    "E       AssertionError: product regression\n\n"
                    "test_cleanup.py:3: AssertionError\n\n"
                    f"{marker}\n\n"
                    "    def test_cleanup():\n"
                    "        try:\n"
                    "            assert ready\n"
                    "        finally:\n"
                    ">           write_result()\n"
                    f"E           {STORAGE}\n\n"
                    "test_cleanup.py:7: OSError\n",
                    STORAGE,
                )

    def test_bare_assertion_quoting_pytest_location_is_still_product(self):
        # A location inside an unprefixed message is not a pytest exception boundary.
        for marker in CHAIN_MARKERS:
            with self.subTest(marker=marker):
                self.assert_report(
                    "AssertionError: unexpected captured pytest output:\n"
                    "inner.py:3: AssertionError\n\n"
                    f"{marker}\n\n"
                    "    def test_inner():\n"
                    f"{STORAGE}\n",
                    None,
                )

    def test_pytest_location_alone_does_not_validate_a_quoted_chain(self):
        for marker in CHAIN_MARKERS:
            with self.subTest(marker=marker):
                self.assert_report(
                    "E       AssertionError: unexpected captured output:\n"
                    "test_outer.py:5: AssertionError\n\n"
                    f"{marker}\n\n"
                    "captured cleanup output, not a traceback or source excerpt\n"
                    f"{STORAGE}\n",
                    None,
                )

    def test_indented_quoted_source_without_pytest_location_stays_product(self):
        for marker in CHAIN_MARKERS:
            with self.subTest(marker=marker):
                self.assert_report(
                    "AssertionError: unexpected captured source:\n\n"
                    f"{marker}\n\n"
                    "    def test_inner():\n"
                    f"{STORAGE}\n",
                    None,
                )

    def test_nested_assertion_and_traceback_lines_do_not_end_the_outer_assertion(self):
        for nested in (TRACEBACK, "AssertionError: nested product regression"):
            for marker in CHAIN_MARKERS:
                with self.subTest(nested=nested, marker=marker):
                    self.assert_report(
                        f"AssertionError: unexpected nested output:\n{nested}\n\n"
                        f"{marker}\n\n{TRACEBACK}\n{STORAGE}\n",
                        None,
                    )

    def test_later_pytest_failure_section_exposes_its_real_storage_error(self):
        self.assert_report(
            "____________________________ test_product ____________________________\n"
            "E       AssertionError: unexpected report:\n"
            f"E       {TRACEBACK}\n"
            f"E       {STORAGE}\n"
            "test_product.py:3: AssertionError\n"
            "____________________________ test_storage ____________________________\n"
            f"E       {STORAGE}\n"
            "test_storage.py:7: OSError\n",
            STORAGE,
        )

    def test_later_real_storage_report_after_unittest_failure_summary(self):
        def product_failure():
            raise AssertionError("ordinary product regression")

        def storage_failure():
            raise OSError(28, "No space left on device")

        output = io.StringIO()
        reporter = unittest.TextTestRunner(stream=output, verbosity=1)
        reporter.run(unittest.FunctionTestCase(product_failure))
        reporter.run(unittest.FunctionTestCase(storage_failure))
        self.assert_report(output.getvalue(), STORAGE)

    def test_bare_multiline_assertion_quoting_a_chain_stays_product(self):
        for marker in CHAIN_MARKERS:
            for first_line in (TRACEBACK, "unexpected nested report:\n" + TRACEBACK):
                with self.subTest(marker=marker, first_line=first_line):
                    message = (
                        f'{first_line}\n  File "inner.py", line 2, in check\n'
                        "AssertionError: nested product regression\n\n"
                        f'{marker}\n\n{TRACEBACK}\n  File "inner.py", line 4, in cleanup\n'
                        f"{STORAGE}\n"
                    )
                    try:
                        raise AssertionError(message)
                    except AssertionError as error:
                        report = "".join(traceback.format_exception(error))
                    self.assert_report(report, None)

    def test_displaced_traceback_does_not_validate_a_quoted_chain(self):
        for prefix in ("AssertionError: captured report\n",
                       "AssertionError: captured report\nquoted context\n"):
            for marker in CHAIN_MARKERS:
                for before, after in (("quoted context\n", "\n"), ("\n", "quoted context\n")):
                    with self.subTest(prefix=prefix, marker=marker, before=before, after=after):
                        self.assert_report(
                            f"{prefix}{before}{marker}\n{after}{TRACEBACK}\n{STORAGE}\n",
                            None,
                        )
