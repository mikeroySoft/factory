"""Bounded process identity fallback for Darwin ABIs without a measured native layout."""
from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime


def process(pid: int, boot_id: str | None) -> dict:
    if type(pid) is not int or pid <= 0:
        raise ValueError("invalid process pid")
    if not isinstance(boot_id, str) or not boot_id:
        raise OSError("boot identity is unavailable")
    try:
        result = subprocess.run(
            ["/bin/ps", "-o", "lstart=,ppid=,uid=,stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise OSError("process probe failed") from exc
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        raise ProcessLookupError(pid)
    if result.returncode != 0 or result.stderr.strip():
        raise OSError("process probe failed")
    fields = result.stdout.split()
    if len(fields) != 8:
        raise ValueError("invalid process identity")
    start = datetime.strptime(" ".join(fields[:5]), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
    ticks, ppid, uid, state = int(start.timestamp()), int(fields[5]), int(fields[6]), fields[7][0]
    if ticks < 0 or ppid < 0 or uid < 0 or state not in "RSDITUXZ":
        raise ValueError("invalid process identity")
    return {"pid": pid, "boot_id": boot_id, "start_ticks": ticks, "pid_namespace": "darwin",
            "ppid": ppid, "uid": uid, "state": state}
