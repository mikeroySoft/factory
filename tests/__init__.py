import os

from factory import lifecycle
from tests import environment  # noqa: F401

# `python -m unittest tests.test_x` imports this package first; `discover -s tests` does not,
# so tests/test_factory.py repeats the scrub. See the comment there.
os.environ.pop(lifecycle.CONTEXT_ENV, None)
