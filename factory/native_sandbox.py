"""Sandbox for the native worker's shell: no network, clean environment, read-only git."""

import functools
import subprocess
import sys
from pathlib import Path

BWRAP = "/usr/bin/bwrap"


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


@functools.cache
def _prefix(worktree: Path) -> tuple[str, ...]:
    build = {"linux": _bwrap}.get(sys.platform)
    if not build:
        raise Unavailable(f"no sandbox mechanism for {sys.platform}")
    try:
        git_dirs = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--path-format=absolute",
             "--absolute-git-dir", "--git-common-dir"],
            check=True, capture_output=True, text=True, timeout=30,
        ).stdout.splitlines()
        prefix = build(str(worktree), list(dict.fromkeys([str(worktree / ".git"), *git_dirs])))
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
