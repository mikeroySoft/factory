"""Sandbox for the native worker's shell: no network, clean environment, read-only git."""

import atexit
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

BWRAP = "/usr/bin/bwrap"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


class Unavailable(Exception):
    """No working sandbox on this host; str(exc) is a one-line reason."""


def _bwrap(worktree: str, git_dirs: list[str]) -> list[str]:
    # Binds apply in order: the worktree lands on top of the private /tmp, git on top of both.
    return [
        BWRAP, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
        "--new-session", "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--dir", "/home/worker", "--bind", worktree, worktree,
        *(arg for path in git_dirs for arg in ("--ro-bind", path, path)),
        "--chdir", worktree, "--clearenv", "--setenv", "PATH", "/usr/bin",
        "--setenv", "HOME", "/home/worker", "--setenv", "LANG", "C.UTF-8", "--",
    ]


def _sandbox_exec(worktree: str, git_dirs: list[str]) -> list[str]:
    private = os.path.realpath(tempfile.mkdtemp(prefix="factory-native-"))
    atexit.register(shutil.rmtree, private, ignore_errors=True)
    home, temp = private + "/home", private + "/tmp"
    os.mkdir(home)
    os.mkdir(temp)
    # The /usr/bin developer shims (git, make) need a cache in the shared temp directory;
    # the tools they stand for do not.
    tools = subprocess.run(["/usr/bin/xcode-select", "-p"], check=True, capture_output=True,
                           text=True, timeout=30).stdout.strip() + "/usr/bin"

    def rule(action: str, kind: str, *paths: str) -> str:
        return f"({action} {' '.join(f'({kind} {json.dumps(p, ensure_ascii=False)})' for p in paths)})"

    visible = (worktree, *git_dirs, private)
    # git and getcwd stat every directory above the paths they use.
    above = dict.fromkeys(str(parent) for path in visible for parent in Path(path).parents)
    # Later rules win. ponytail: (allow default) leaves Mach services reachable, and the
    # Apple Events, LaunchServices and launchd denials are untested; a (deny default)
    # allowlist if the shell must withstand a hostile command.
    profile = "\n".join((
        "(version 1)", "(allow default)", "(deny network*)",
        "(deny appleevent-send) (deny lsopen) (deny job-creation)",
        "(deny signal) (allow signal (target same-sandbox))",
        "(deny file-write*)",
        rule("allow file-write*", "subpath", worktree, private),
        '(allow file-write* (regex #"^/dev/(null|zero|tty|dtracehelper|stdout|stderr|fd/[0-9]+)$"))',
        rule("deny file-write*", "subpath", *git_dirs),
        rule("deny file-read*", "subpath", "/Users", "/Volumes", "/private/tmp",
             "/private/var/tmp", "/private/var/folders"),
        rule("allow file-read*", "subpath", *visible),
        rule("allow file-read-metadata", "literal", *above),
    ))
    return [
        SANDBOX_EXEC, "-p", profile, "/usr/bin/env", "-i",
        f"PATH=/opt/homebrew/bin:{tools}:/usr/bin:/bin:/usr/sbin:/sbin", f"HOME={home}",
        "LANG=C.UTF-8", f"TMPDIR={temp}", "/bin/sh", "-c", 'cd "$0" && exec "$@"', worktree,
    ]


@functools.cache
def _prefix(worktree: Path) -> tuple[str, ...]:
    build = {"linux": _bwrap, "darwin": _sandbox_exec}.get(sys.platform)
    if not build:
        raise Unavailable(f"no sandbox mechanism for {sys.platform}")
    try:
        git_dirs = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute",
             "--absolute-git-dir", "--git-common-dir"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.splitlines()
        git_dirs = [str(worktree / ".git"), *map(os.path.realpath, git_dirs)]
        # A `git clone --shared` checkout (Factory's replays) reads objects from another store.
        objects = Path(git_dirs[-1], "objects")
        with suppress(OSError):
            git_dirs += [os.path.realpath(objects / line) for line in
                         (objects / "info" / "alternates").read_text().splitlines() if line]
        prefix = build(str(worktree), list(dict.fromkeys(git_dirs)))
        subprocess.run([*prefix, "/bin/sh", "-c", "true"], stdin=subprocess.DEVNULL,
                       check=True, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = (getattr(exc, "stderr", None) or str(exc)).strip().splitlines()[-1:]
        raise Unavailable(f"sandbox unavailable: {' '.join(reason)}") from exc
    return tuple(prefix)


def argv(worktree: Path) -> list[str]:
    """Command prefix. `subprocess.Popen(argv(wt) + ["/bin/sh", "-c", command])`
    runs `command` inside the sandbox with cwd = worktree.
    Raises Unavailable when the host has no working mechanism (it probes once by
    running a trivial command through the prefix)."""
    return list(_prefix(worktree.resolve()))
