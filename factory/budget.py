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
# Another host's journal does not have these totals. Read only a dedicated header line.
_HANDOVER = re.compile(r"\n<!-- factory-budget (\{[^\n]*\}) -->(?=\n|\Z)")
_MANAGER_RELEASE = "<!-- factory-manager-release -->"
_ESCALATION = "Factory dispatcher escalating:"
REQUEUE = "Factory requeue:"
FIX_CHECKPOINT = "Factory manager FIX: saved dispatch budget before approval."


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


def handover(row: dict | None) -> str:
    """Budget header line for a factory transition comment."""
    if row is None:
        return ""
    totals = {"generation_key": row.get("generation_key", ""), "elapsed_seconds": row["elapsed_seconds"],
              "measured_seconds": row["measured_seconds"]}
    return f"\n<!-- factory-budget {json.dumps(totals)} -->"


def manager_release(text: str, row: dict | None) -> str:
    return f"{_MANAGER_RELEASE}{handover(row)}\n{text}"


def strip_handover(text: str) -> str:
    return _HANDOVER.sub("", "\n" + text)[1:]


def _read_handover(header: str) -> dict | None:
    match = _HANDOVER.fullmatch("\n" + header)
    if match is None:
        return None
    try:
        totals = json.loads(match[1])
    except (ValueError, RecursionError):
        return None
    measured = totals.get("measured_seconds")
    if (
        not isinstance(totals.get("generation_key"), str)
        or not isinstance(measured, dict) or not measured.keys() <= set(INPUTS)
        or not all(
            type(value) in (int, float) and 0 <= value <= sys.float_info.max
            for value in (totals.get("elapsed_seconds"), *measured.values())
        )
        or sum(float(value) for value in measured.values()) > sys.float_info.max
    ):
        return None
    return {"generation_key": totals["generation_key"], "elapsed_seconds": totals["elapsed_seconds"],
            "measured_seconds": measured}


def shared_state(comments: list[dict], timeline: Callable[[], list[dict]], repo: str, n: int,
                 login: str) -> tuple[str, dict | None]:
    """Use provider-ordered owner releases as the shared generation key, not host-local counters."""
    receipts = []
    factory_releases = set()
    escalations = set()
    for comment in comments:
        if (comment.get("user") or {}).get("login", "").casefold() != login:
            continue
        first, _, rest = (comment.get("body") or "").partition("\n")
        escalated = first.startswith(_ESCALATION)
        if escalated:
            if rest.startswith(f"{REQUEUE} nonce="):
                rest = rest.partition("\n")[2]
        elif first in (REQUEUE, _MANAGER_RELEASE) or first.startswith(f"{REQUEUE} nonce="):
            factory_releases.add(comment.get("id"))
        elif first != FIX_CHECKPOINT:
            continue
        if (row := _read_handover(rest.partition("\n")[0])) is not None:
            receipts.append(row)
        if escalated and receipts:
            escalations.add(comment.get("id"))

    decisions = generation.shared_decisions(comments, repo, n)
    key = ""
    # Legacy escalations before any saved totals cannot reset a budget. Don't read their timeline.
    if escalations or decisions:
        tracking, human, factory_release, pending = False, False, False, None
        for event in timeline():
            label, actor = event.get("label"), event.get("actor")
            if (label is not None and (
                not isinstance(label, dict) or not isinstance(label.get("name"), str)
            ) or actor is not None and (
                not isinstance(actor, dict) or not isinstance(actor.get("login", ""), str)
            )):
                raise ValueError("invalid shared requeue timeline event")
            match event.get("event"), (label or {}).get("name"):
                case "commented", _:
                    comment = event.get("id")
                    if type(comment) is not int:
                        raise ValueError("invalid shared requeue timeline comment")
                    if comment in escalations:
                        tracking = human = True
                    if (decision := decisions.get(comment)) is not None:
                        pending = decision
                    if comment in factory_releases:
                        factory_release = True
                case "labeled", "ready-for-human":
                    human, factory_release, pending = tracking, False, None
                case "closed", _:
                    human, factory_release, pending = False, False, None
                case "labeled", "ready-for-agent":
                    actor = (actor or {}).get("login", "").casefold()
                    if pending and actor == pending["actor"].casefold():
                        key = f"decision:{pending['decision']}"
                    elif human and not (factory_release and actor == login) and type(event.get("id")) is int:
                        key = f"label:{event['id']}"
                    human, factory_release, pending = False, False, None

    shared = max((row for row in receipts if row["generation_key"] == key),
                 key=lambda row: row["elapsed_seconds"], default=None)
    return key, shared


def continued(rows: list[dict], totals: dict | None, key: str) -> list[dict]:
    """Keep the largest recorded total only within the admitted generation."""
    local = next((row for row in reversed(rows) if row.get("event") == "dispatch-budget"
                  and row.get("generation_key", "") == key), None)
    earlier = max((row for row in (local, totals) if row and row.get("generation_key", "") == key),
                  key=lambda row: row["elapsed_seconds"], default=None)
    return [{"event": "dispatch-budget", **earlier}] if earlier is not None else []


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
                 record: Callable[..., None], rows: list[dict], *, generation_key: str = ""):
        """`rows`: the ticket's budget history in its current generation."""
        earlier = latest(rows) or {"elapsed_seconds": 0.0, "measured_seconds": {}}
        self.ticket = ticket
        self.generation_key = generation_key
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
            "dispatch-budget", ticket=self.ticket, attempt=self.attempt, generation_key=self.generation_key,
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
        if lifecycle.process_is_alive(enter["process"]):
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
def active(budget: Budget | None):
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
