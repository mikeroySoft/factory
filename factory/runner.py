"""Host storage admission and crash-recoverable runner scratch directories."""
from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

MIN_FREE_BYTES = 1024**3
MIN_FREE_INODES = 10_000


class RunnerStorageLow(RuntimeError):
    """A gate could not produce product evidence because runner storage is full."""


def storage_diagnostic(output: str | bytes | None) -> str | None:
    """Find real storage diagnostics, excluding assertion messages quoting reports."""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    # A FAIL body can quote complete reports. Keep nested/outer summaries in
    # that body, but never jump across the next independent report header.
    summary = r"^-{70}\nRan \d+ tests? in [^\n]+\n\nFAILED \([^\n]+\)\n?"
    output = re.sub(
        r"(?ms)^={70}\nFAIL: [^\n]+\n-{70}\n"
        r"(?:.*?" + summary + r"(?:(?:(?!^={70}\n).)*?" + summary + r")*|.*\Z)",
        "", output or "",
    )
    assertion = quoted_traceback = pytest_assertion = pytest_location = False
    lines = output.splitlines()
    for index, raw in enumerate(lines):
        if re.match(r"^_{3,} .+ _{3,}$", raw):
            assertion = quoted_traceback = pytest_assertion = pytest_location = False
        if raw in (
            "During handling of the above exception, another exception occurred:",
            "The above exception was the direct cause of the following exception:",
        ) and 0 < index < len(lines) - 2 and not lines[index - 1] and not lines[index + 1]:
            following = lines[index + 2]
            # A traceback already inside the assertion belongs to its quoted
            # message, not a new exception. Byte-identical forged chains remain
            # indistinguishable without a structured producer protocol.
            if not quoted_traceback and (
                following == "Traceback (most recent call last):"
                or (pytest_location and following.startswith("    "))
            ):
                assertion = pytest_assertion = pytest_location = False
        line = re.sub(r"^E\s+", "", raw)
        if assertion and (
            "Traceback (most recent call last):" in line
            or line.startswith("AssertionError:")
        ):
            quoted_traceback = True
        if not assertion and line.startswith("AssertionError:"):
            assertion = True
            quoted_traceback = "Traceback (most recent call last):" in line
            pytest_assertion = raw != line
        if pytest_assertion and re.match(r"^.+:\d+: AssertionError$", raw):
            pytest_location = True
        if assertion or re.match(r"(?i)^(?:warning|warn|expected)\b", line) or (
            re.match(r"^[^\n]+:\d+:\s*\w*Warning:", line)
        ):
            continue
        if re.match(r"^(?:OSError|IOError): \[Errno 28\]", line) or (
            re.match(r"^(?:ENOSPC|runner_storage_low)\b", line)
        ) or (
            re.match(r"^[^\s:'\"]+:", line)
            and re.search(r"(?i)no space left on device|\bENOSPC\b|\bos error 28\b", line)
        ):
            return line
    return None


def _within(value: str, root: Path) -> bool:
    return value == str(root) or value.startswith(str(root) + os.sep)


def _users(root: Path) -> bool:
    """Protect roots with live users or an inconclusive non-Linux probe."""
    root = root.resolve()
    if sys.platform != "linux":
        # Inspect process file names, not the scratch tree. Each probe has a
        # deadline; uncertainty retains the root rather than risking live data.
        try:
            result = subprocess.run(
                ["lsof", "-nP", "-Fpn"], capture_output=True, text=True, timeout=10, check=False,
            )
            if result.returncode or result.stderr:
                return True
            other_process = False
            for field in result.stdout.splitlines():
                if field.startswith("p"):
                    other_process = field[1:].isdecimal() and int(field[1:]) != os.getpid()
                elif other_process and field.startswith("n") and _within(field[1:], root):
                    return True
            result = subprocess.run(
                ["ps", "axeww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10, check=False,
            )
            if result.returncode or result.stderr:
                return True
            for line in result.stdout.splitlines():
                parts = line.split(None, 1)
                if (len(parts) == 2 and parts[0].isdecimal() and int(parts[0]) != os.getpid()
                        and any(f"{key}={root}" in parts[1] for key in ("TMPDIR", "GH_CONFIG_DIR"))):
                    return True
        except (OSError, subprocess.TimeoutExpired):
            return True
        return False
    try:
        processes = list(Path("/proc").iterdir())
    except OSError:
        return False
    for process in processes:
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid != os.geteuid():
                continue
            stat = (process / "stat").read_bytes()
            if stat[stat.rfind(b")") + 2:].split()[0] in {b"Z", b"X"}:
                continue
        except (OSError, IndexError):
            continue
        with suppress(OSError):
            if _within(os.readlink(process / "cwd"), root):
                return True
        with suppress(OSError):
            for item in (process / "environ").read_bytes().split(b"\0"):
                key, _, value = item.partition(b"=")
                if key in {b"TMPDIR", b"GH_CONFIG_DIR"} and _within(os.fsdecode(value), root):
                    return True
        with suppress(OSError):
            for descriptor in (process / "fd").iterdir():
                with suppress(OSError):
                    if _within(os.readlink(descriptor), root):
                        return True
    return False


def _remove(root: Path) -> None:
    # Crashed reviewers can leave a read-only snapshot. Only directory write
    # permission is needed to unlink files; never chmod through symlinks.
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink() and path.is_dir():
            path.chmod(path.stat().st_mode | 0o700)
    shutil.rmtree(root)


def reap() -> None:
    for root in Path(tempfile.gettempdir()).glob("factory-runner-*"):
        try:
            info = root.lstat()
            if root.is_symlink() or not root.is_dir() or info.st_uid != os.geteuid():
                continue
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not _users(root):
                    _remove(root)
            finally:
                os.close(descriptor)
        except OSError:
            continue  # Held owner, concurrent reap, or unavailable directory.


@contextmanager
def temp_root(kind: str):
    while True:
        root = Path(tempfile.mkdtemp(prefix=f"factory-runner-{kind}-")).resolve()
        try:
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue  # A preflight won the create/lock race; publish a fresh root.
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if root.exists():
            break
        os.close(descriptor)
    try:
        yield str(root)
    finally:
        try:
            if not _users(root):
                _remove(root)
        finally:
            os.close(descriptor)


def preflight(repository: Path) -> dict | None:
    reap()
    for path in (repository, Path(tempfile.gettempdir())):
        try:
            stats = os.statvfs(path)
        except OSError as exc:
            return {"reason": "runner_storage_unavailable", "path": str(path), "detail": str(exc)}
        available = {"bytes": stats.f_bavail * stats.f_frsize, "inodes": stats.f_favail}
        for resource, minimum in (("bytes", MIN_FREE_BYTES), ("inodes", MIN_FREE_INODES)):
            if resource == "inodes" and stats.f_files == 0:
                continue  # Filesystems without an inode limit report zero total inodes.
            if available[resource] < minimum:
                return {"reason": "runner_storage_low", "path": str(path), "resource": resource,
                        "available": available[resource], "minimum": minimum}
    return None
