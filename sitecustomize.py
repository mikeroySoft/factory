"""Repository-only startup for unittest, including the gate's instrumented runner."""
import sys

if any(
    arg == "unittest" or "unittest.main(" in arg or "unittest.TextTestRunner(" in arg
    for arg in sys.orig_argv[1:]
):
    import _factory_test_environment  # noqa: F401
