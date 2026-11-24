import os

from factory import lifecycle

# Both named unittest runs and full discovery import this package before tests run.
from . import conftest as conftest

# `python -m unittest tests.test_x` imports this package first; `discover -s tests` does not,
# so tests/test_factory.py repeats the scrub. See the comment there.
os.environ.pop(lifecycle.CONTEXT_ENV, None)
