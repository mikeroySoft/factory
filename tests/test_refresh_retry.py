"""Refresh deferrals retain ownership and permit later landing candidates."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch


class RefreshRetryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        dispatch.configure(config.Config(root=Path(temp.name), repo="acme/widgets"))

    def test_refresh_mutation_deferral_preserves_host(self):
        with mock.patch.object(dispatch, "unclaim") as unclaim, \
                mock.patch.object(dispatch, "record"), mock.patch.object(dispatch, "log"):
            dispatch.defer_mutation_proof(9, "head", "refresh")
        self.assertTrue(unclaim.call_args.kwargs.get("preserve_host", False))

    def test_deferred_review_rework_preserves_host(self):
        with mock.patch.object(dispatch, "unclaim") as unclaim, \
                mock.patch.object(dispatch, "record"), \
                mock.patch.object(dispatch, "_review_rounds_used", return_value=0):
            dispatch._record_rework(9, "head", "fix required", deferred=True)
        self.assertTrue(unclaim.call_args.kwargs.get("preserve_host", False))
