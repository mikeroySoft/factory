"""Process-local test sandbox; child commands inherit it unless a fixture overrides it."""
import atexit
import os
import site
import tempfile
from pathlib import Path

# Offline uv fixtures still need the warmed dependency cache, not operator config.
os.environ.setdefault(
    "UV_CACHE_DIR", str(Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "uv"),
)
# Keep pip --user dependencies importable in children after redirecting HOME.
os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
_home = tempfile.TemporaryDirectory(prefix="factory-test-home-")
atexit.register(_home.cleanup)
root = Path(_home.name)
config_home = root / ".config"
config_home.mkdir()
bin_dir = root / "bin"
bin_dir.mkdir()
for command in ("gh", "launchctl"):
    stub = bin_dir / command
    stub.write_text(
        f'#!/bin/sh\nprintf "Unstubbed {command} call: {command} %s\\n" "$*" >&2\nexit 97\n',
    )
    stub.chmod(0o755)
os.environ.update({
    "HOME": str(root),
    "XDG_CONFIG_HOME": str(config_home),
    "FACTORY_TEST_ACCOUNT_HOME": str(root),
    "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
})
