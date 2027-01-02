"""One ticket's dispatch wall clock (#564): a working-time floor, extended by the time its gates
and reviews were measured to take, under a hard cap.

Each pass over a ticket gets `[dispatch].budget_min` of working time. Time spent in the inputs
below extends it, so slower gates never use it up. `[dispatch].budget_cap_min` bounds everything,
gates included, over all passes of the ticket's generation: a pass starts from the totals in the
generation's last `dispatch-budget` row, never from zero.

Only a worker, a gate and a review are ever cut at the cap, with every process they started.
Escalation, claim release and the git and GitHub commands around them run without a limit, and
the dispatcher turns the budget off before it ends a ticket, so an expired one cannot strand it.
"""
from __future__ import annotations

import contextvars
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Container
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from factory import generation, lifecycle

# Seconds measured, each counted once: `worker_gate` is a worker running `factory gate` itself,
# and `pr_gate` excludes the mutation checks it runs.
INPUTS = ("worker_gate", "attempt_gate", "pr_gate", "mutation", "review")
CURRENT = contextvars.ContextVar("dispatch_budget", default=None)
# Ends the comment that requeues a ticket: another host's journal does not have these totals.
_HANDOVER = re.compile(r"\n<!-- factory-budget (\{.*\}) -->\Z")


class BudgetExceeded(Exception):
    """`budget_cap_min` ran out. Its text is the cap in minutes."""


def minutes(seconds: float) -> str:
    return f"{round(seconds / 60, 1):g}"


def latest(rows: list[dict]) -> dict | None:
    return next((row for row in reversed(rows) if row.get("event") == "dispatch-budget"), None)


def effective_minutes(rows: list[dict]) -> str:
    """The budget an escalation names, from the ticket's last row; rows older than #564 have none."""
    row = latest(rows)
    return minutes(row["effective_seconds"]) if row else "unknown"


def handover(rows: list[dict], host: str) -> str:
    """The line a requeue comment ends with, from the ticket's rows in its current generation."""
    row = latest(rows)
    if row is None:
        return ""
    totals = {"host": host, **{key: row[key] for key in ("elapsed_seconds", "measured_seconds")}}
    return f"\n<!-- factory-budget {json.dumps(totals)} -->"


def strip_handover(text: str) -> str:
    return _HANDOVER.sub("", text)


def split_handover(text: str) -> tuple[str, dict | None]:
    """Strip a trailing marker, accepting only usable totals."""
    match = _HANDOVER.search(text)
    if match is None:
        return text, None
    context = text[:match.start()]
    try:
        totals = json.loads(match[1])
    except (ValueError, RecursionError):
        return context, None
    measured = totals.get("measured_seconds")
    if (
        not isinstance(totals.get("host"), str) or not totals["host"]
        or not isinstance(measured, dict) or not measured.keys() <= set(INPUTS)
        or not all(
            type(value) in (int, float) and 0 <= value <= sys.float_info.max
            for value in (totals.get("elapsed_seconds"), *measured.values())
        )
        or sum(float(value) for value in measured.values()) > sys.float_info.max
    ):
        return context, None
    return context, totals


def handed_over(comments: list[dict], login: str) -> str:
    """The last `handover` line in the ticket's comments (oldest first) by the factory's `login`.
    An escalation or an owner requeue since then ended it."""
    line = ""
    for comment in comments:
        body = comment.get("body") or ""
        if generation.owner_decision(comment):
            line = ""
        elif (comment.get("user") or {}).get("login", "").casefold() == login.casefold():
            if body.startswith("Factory dispatcher escalating:"):
                line = ""
            elif (body.startswith("Factory requeue: nonce=") and (match := _HANDOVER.search(body))
                  and split_handover(match[0])[1] is not None):
                line = match[0]
    return line


def continued(rows: list[dict], totals: dict | None, host: str | None) -> list[dict]:
    """`rows`, continued from the totals another host handed over unless this one counted more."""
    if totals is None or totals["host"] == host:
        return rows
    known = [row for row in (latest(rows), {"event": "dispatch-budget", **totals}) if row]
    return [max(known, key=lambda row: row["elapsed_seconds"])]


def _mark(journal: Path) -> tuple:
    """Where and when `_gate_seconds` starts counting."""
    return lifecycle.journal_mark(journal), time.time()


def _at(row: dict) -> float:
    return datetime.fromisoformat(row["at"]).timestamp()


def _gate_seconds(
    journal: Path, mark: tuple, wanted: Callable[[dict], bool],
    open_end: Callable[[dict, list[dict], float], float] = lambda enter, rows, now: now,
) -> float:
    """Wall time since `mark` during which an execution with a `wanted` row ran; time several
    share counts once. `open_end` says when one without an `exit` row stopped: by default now."""
    position, since = mark
    rows = [row for row in lifecycle.rows_since(journal, position) if row.get("event") == "lifecycle"]
    ids = {row["execution_id"] for row in rows if wanted(row)}
    entered, exited = (
        {row["execution_id"]: row for row in rows if row["kind"] == kind} for kind in ("enter", "exit")
    )
    now = time.time()
    spans = [
        (_at(entered[execution]),
         _at(exited[execution]) if execution in exited else open_end(entered[execution], rows, now))
        for execution in ids & entered.keys()
    ]
    seconds, covered = 0.0, since
    for start, end in sorted(span for span in spans if span[0] >= since):
        seconds += max(0, end - max(start, covered))
        covered = max(covered, end)
    return seconds


class Budget:
    def __init__(self, ticket: int, floor_min: float, cap_min: float, journal: Path,
                 record: Callable[..., None], rows: list[dict]):
        """`rows`: the ticket's journal rows in its current generation."""
        earlier = latest(rows) or {"elapsed_seconds": 0.0, "measured_seconds": {}}
        self.ticket = ticket
        self.attempt = None
        self.floor = floor_min * 60
        self.cap = cap_min * 60
        self.journal = journal
        self.record = record
        self.measured = {**dict.fromkeys(INPUTS, 0.0), **earlier["measured_seconds"]}
        self.spent = earlier["elapsed_seconds"]
        # Working time earlier passes used: this pass gets its own floor on top of it.
        self.earlier_work = self.spent - sum(self.measured.values())
        self.started = time.monotonic()
        self._worker = None  # set by `worker`, read by `credit_worker`
        self._seen_running = {}  # a worker's own gates, by execution: when their process was last alive

    def elapsed(self) -> float:
        return self.spent + time.monotonic() - self.started

    def effective(self) -> float:
        return min(self.cap, self.floor + self.earlier_work + sum(self.measured.values()))

    def deadline(self) -> float:
        return self.started + self.effective() - self.spent

    def remaining(self) -> float:
        """Seconds left under the cap; raises once there are none."""
        left = self.cap - self.elapsed()
        if left <= 0:
            raise BudgetExceeded(minutes(self.cap))
        return left

    def write(self) -> None:
        self.record(
            "dispatch-budget", ticket=self.ticket, attempt=self.attempt,
            effective_seconds=self.effective(), cap_seconds=self.cap, floor_seconds=self.floor,
            earlier_work_seconds=self.earlier_work, measured_seconds=dict(self.measured),
            elapsed_seconds=self.elapsed(),
        )

    def begin_attempt(self, attempt: int) -> None:
        self.remaining()
        self.attempt = attempt
        self.write()

    @contextmanager
    def worker(self, execution_id: str):
        """Around one worker process; `credit_worker` measures the gates it runs."""
        self._worker = execution_id, _mark(self.journal), time.monotonic(), self.measured["worker_gate"]
        try:
            yield
        finally:
            self.credit_worker()
            self.write()

    def credit_worker(self) -> float:
        """Count the running worker's own gates so far; returns the deadline they move."""
        execution_id, mark, started, before = self._worker
        seconds = _gate_seconds(self.journal, mark, lambda row: (
            (row["stage"], row["parent_execution_id"]) == ("gate", execution_id)), self._open_gate_end)
        # Journal times are wall clock: a clock step must not buy the worker time.
        self.measured["worker_gate"] = before + min(seconds, time.monotonic() - started)
        return self.deadline()

    def _open_gate_end(self, enter: dict, rows: list[dict], now: float) -> float:
        """A worker can kill its own gate, which then never journals its exit. It ran until it was
        last seen alive, or until the last row it or one of its checks wrote."""
        execution = enter["execution_id"]
        match lifecycle._process_state(enter["process"]):
            case "alive":
                self._seen_running[execution] = now
        return max(self._seen_running.get(execution, _at(enter)), *(
            _at(row) for row in rows if execution in (row["execution_id"], row["parent_execution_id"])))


@contextmanager
def measured(stage: str, timeout: float | None = None, mutations: Container[str] = ()):
    """Count the block as `stage` time and yield its time limit: `timeout`, cut to what is left
    under the cap. Outside a ticket's budget it only passes `timeout` through. In a PR gate the
    checks named in `mutations` count as `mutation` instead."""
    budget = CURRENT.get()
    if budget is None:
        yield timeout
        return
    left = budget.remaining()
    started, mark = time.monotonic(), _mark(budget.journal)
    try:
        yield left if timeout is None else min(timeout, left)
        budget.remaining()
    except subprocess.TimeoutExpired:
        budget.remaining()  # the cap cut it short, unless the caller's own timeout did
        raise
    finally:
        seconds = time.monotonic() - started
        if stage == "pr_gate":
            mutation = min(seconds, _gate_seconds(budget.journal, mark, lambda row: (
                (row["ticket"], row["kind"]) == (budget.ticket, "check") and row["check"] in mutations)))
            budget.measured["mutation"] += mutation
            seconds -= mutation
        budget.measured[stage] += seconds
        budget.write()


@contextmanager
def active(budget: Budget):
    token = CURRENT.set(budget)
    try:
        yield budget
    finally:
        CURRENT.reset(token)


def describe(floor_min: float, cap_min: float, events: list[dict]) -> str:
    """`factory doctor`: the last journaled effective budget, or the floor before any attempt."""
    row = latest(events)
    limits = f"floor {floor_min:g} min (budget_min); hard cap {cap_min:g} min (budget_cap_min)"
    if row is None:
        return f"effective {floor_min:g} min, no attempt measured yet; {limits}"
    inputs = ", ".join(f"{name} {minutes(row['measured_seconds'][name])}" for name in INPUTS)
    # An upstream sync's staged candidate reaches review without an attempt.
    attempt = f" attempt {row['attempt']}" if row["attempt"] else ""
    return (
        f"effective {minutes(row['effective_seconds'])} min for #{row['ticket']}{attempt} "
        f"(measured min: {inputs}; earlier passes' work {minutes(row['earlier_work_seconds'])}); {limits}"
    )
