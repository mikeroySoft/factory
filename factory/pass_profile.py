"""Low-overhead timing for the independently scheduled idle pass stages."""
from __future__ import annotations

import json
import os
import resource
import sys
import threading
import time
from contextlib import contextmanager

_DETAIL_ENV = "FACTORY_PASS_PROFILE"
# ponytail: one stage owns a CLI process; use a recorder registry if stages are ever embedded concurrently.
_ACTIVE: _Recorder | None = None
_LAST: dict | None = None
_STATE_LOCK = threading.Lock()


def _cpu(who: int) -> float:
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


class _Recorder:
    def __init__(self, stage: str, detailed: bool) -> None:
        self.stage = stage
        self.detailed = detailed
        self.wall = time.perf_counter()
        self.self_cpu = _cpu(resource.RUSAGE_SELF)
        self.child_cpu = _cpu(resource.RUSAGE_CHILDREN)
        self.metrics: dict[str, dict[str, float | int]] = {}
        self.lock = threading.Lock()

    def add(self, name: str, wall: float, self_cpu: float, child_cpu: float) -> None:
        with self.lock:
            metric = self.metrics.setdefault(name, {
                "count": 0,
                "wall_seconds": 0.0,
                "self_cpu_seconds": 0.0,
                "child_cpu_seconds": 0.0,
            })
            metric["count"] += 1
            metric["wall_seconds"] += wall
            metric["self_cpu_seconds"] += self_cpu
            metric["child_cpu_seconds"] += child_cpu

    def summary(self) -> dict:
        self_cpu = _cpu(resource.RUSAGE_SELF) - self.self_cpu
        child_cpu = _cpu(resource.RUSAGE_CHILDREN) - self.child_cpu
        result = {
            "stage": self.stage,
            "wall_seconds": time.perf_counter() - self.wall,
            "self_cpu_seconds": self_cpu,
            "child_cpu_seconds": child_cpu,
            "total_cpu_seconds": self_cpu + child_cpu,
        }
        if self.detailed:
            result.update({
                name: {
                    **values,
                    "total_cpu_seconds":
                        values["self_cpu_seconds"] + values["child_cpu_seconds"],
                }
                for name, values in self.metrics.items()
            })
            for name in ("gh", "journal"):
                result.setdefault(name, {
                    "count": 0,
                    "wall_seconds": 0.0,
                    "self_cpu_seconds": 0.0,
                    "child_cpu_seconds": 0.0,
                    "total_cpu_seconds": 0.0,
                })
        return result

@contextmanager
def stage(name: str, *, detailed: bool | None = None, emit: bool = True):
    """Measure one CLI stage, always including failures and child CPU."""
    if detailed is None:
        detailed = os.environ.get(_DETAIL_ENV, "").lower() not in ("", "0", "false", "no")
    recorder = _Recorder(name, detailed)
    global _ACTIVE
    with _STATE_LOCK:
        previous, _ACTIVE = _ACTIVE, recorder
    try:
        yield recorder
    finally:
        summary = recorder.summary()
        global _LAST
        with _STATE_LOCK:
            _ACTIVE = previous
            _LAST = summary
        if emit:
            print("[pass-profile] " + json.dumps(summary, separators=(",", ":")), file=sys.stderr)


@contextmanager
def _measure(name: str):
    with _STATE_LOCK:
        recorder = _ACTIVE
    if recorder is None or not recorder.detailed:
        yield
        return
    wall = time.perf_counter()
    self_cpu = _cpu(resource.RUSAGE_SELF)
    child_cpu = _cpu(resource.RUSAGE_CHILDREN)
    try:
        yield
    finally:
        recorder.add(
            name,
            time.perf_counter() - wall,
            _cpu(resource.RUSAGE_SELF) - self_cpu,
            _cpu(resource.RUSAGE_CHILDREN) - child_cpu,
        )


def gh_call():
    """Context for one physical ``gh`` child invocation."""
    return _measure("gh")




def journal_read():
    """Context for one physical full-journal read (cache hits stay outside it)."""
    return _measure("journal")


def take_last() -> dict | None:
    """Return and clear the last completed stage summary (profiling harness API)."""
    global _LAST
    with _STATE_LOCK:
        summary, _LAST = _LAST, None
    return summary
