"""Autouse reviewer admission isolation for unittest (also used by the mutation runner)."""
import unittest
from functools import wraps
from unittest import mock

from factory import dispatch


_run = unittest.TestCase.run


@wraps(_run)
def isolated_run(self, result=None):
    # unittest has no pytest autouse fixtures. Wrap the test lifetime so existing
    # setUp/tearDown patches still nest normally and no mock leaks to the next case.
    # Only probe tests using local fake reviewers explicitly opt out.
    if getattr(self, "reviewer_health_probe", False):
        return _run(self, result)
    with mock.patch.object(dispatch, "reviewer_auth_missing", return_value=False):
        return _run(self, result)


unittest.TestCase.run = isolated_run
