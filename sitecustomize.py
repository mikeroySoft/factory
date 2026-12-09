"""Repository-only startup for unittest, including the gate's instrumented runner."""
import sys

if any(arg == "unittest" or "unittest.main(" in arg for arg in sys.orig_argv[1:]):
    import tests  # noqa: F401
