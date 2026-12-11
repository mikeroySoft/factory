"""Repository-only startup for unittest, including the gate's instrumented runner."""
import os
import sys

if any(
    arg == "unittest" or "unittest.main(" in arg or "unittest.TextTestRunner(" in arg
    for arg in sys.orig_argv[1:]
):
    import _factory_test_environment  # noqa: F401

# Gate children are not unittest entry points. Inherit the disposable account
# independently of HOME/XDG fixture overrides; production imports never set it.
if account_home := os.environ.get("FACTORY_TEST_ACCOUNT_HOME"):
    import pwd

    _getpwuid = pwd.getpwuid

    def _sandbox_getpwuid(uid):
        account = _getpwuid(uid)
        if uid == os.getuid():
            return pwd.struct_passwd((*account[:5], account_home, *account[6:]))
        return account

    pwd.getpwuid = _sandbox_getpwuid
