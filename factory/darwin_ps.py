"""Bounded process identity fallback for Darwin ABIs without a measured native layout."""
from __future__ import annotations

import os
import subprocess
import time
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


def scan(context_env: str, uids=(), origins=()):
    """Use ps identities and public sysctl contexts without an unmeasured struct."""
    from factory import darwin_observer, platform_identity

    valid = {uid for uid in uids if type(uid) is int and uid >= 0}
    if not valid:
        return {}, {}, set(), False
    boot = platform_identity.boot_id()
    if not boot:
        return {}, {}, set(), False
    deadline = time.monotonic() + darwin_observer.SCAN_DEADLINE_SECONDS
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,lstart=,ppid=,uid=,stat="],
            capture_output=True, text=True, timeout=2, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        if result.returncode != 0 or result.stderr.strip():
            return {}, {}, set(), False
        libc = darwin_observer._sysctl_lib()
        capacity = darwin_observer._argmax(libc)
        if capacity is None:
            return {}, {}, set(), False
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return {}, {}, set(), False
    infos = []
    complete = True
    for line in result.stdout.splitlines():
        if len(infos) >= darwin_observer.SCAN_IDENTITY_LIMIT or time.monotonic() > deadline:
            complete = False
            break
        try:
            fields = line.split()
            if len(fields) != 9:
                raise ValueError("invalid ps row")
            pid, ppid, uid = int(fields[0]), int(fields[6]), int(fields[7])
            start = datetime.strptime(" ".join(fields[1:6]), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
            sec, state = int(start.timestamp()), fields[8][0]
            if pid <= 0 or ppid < 0 or uid < 0 or sec < 0 or state not in "RSDITUXZ":
                raise ValueError("invalid ps identity")
            if uid in valid and state not in "ZX":
                infos.append({"pid": pid, "ppid": ppid, "uid": uid, "sec": sec, "usec": 0,
                              "status": darwin_observer.SSLEEP})
        except (ValueError, IndexError):
            complete = False
    known = darwin_observer._uid_starts(origins, boot)
    priority = [info for info in infos if darwin_observer._priority(info, known)]
    deferred = [info for info in infos if not darwin_observer._priority(info, known)]
    priority.sort(key=darwin_observer._stamp, reverse=True)
    deferred.sort(key=darwin_observer._stamp, reverse=True)
    plan = darwin_observer._plan_reads(
        priority, deferred, darwin_observer._scope_key(origins, boot), boot)
    processes = {info["pid"]: darwin_observer._public(info, boot) for info in infos}
    contexts, unknown, attempted = {}, set(), []
    for info in plan["chosen"]:
        if time.monotonic() > deadline:
            complete = False
            break
        attempted.append(darwin_observer._stamp(info))
        pid = info["pid"]
        blob = darwin_observer._procargs(libc, pid, capacity)
        kind, context = darwin_observer.classify_procargs(
            blob, capacity=capacity, context_env=context_env, aligned=False)
        if kind == "unknown":
            unknown.add(pid)
            complete = False
        elif kind == "tagged":
            try:
                again = process(pid, boot)
            except (OSError, ValueError, IndexError):
                processes.pop(pid, None)
                complete = False
                continue
            if (any(again[key] != processes[pid][key] for key in ("start_ticks", "ppid", "uid"))
                    or again["state"] in "ZX"):
                processes.pop(pid, None)
                complete = False
                continue
            processes[pid] = again
            contexts[pid] = context
    if darwin_observer._commit_reads(plan, attempted):
        complete = False
    return processes, contexts, unknown, complete
