"""Bounded PR receipts transport journal premises, never an approval verdict."""
from __future__ import annotations

import json
import re
import socket

from factory.config import Config

PREFIX = "<!-- factory-approval-evidence:v1\n"
CAP = 16_000
KINDS = {"risk", "attempt", "refreshed", "gate-fixup", "review", "risk-check", "manage"}
FIELDS = {
    "event", "ticket", "head", "gate_head", "actual_head", "gate", "worker_model",
    "role", "model", "accepted", "verdict", "tier", "matched_rules", "mutation",
    "pr_gate", "mutation_proof", "mutation_scope", "decision",
}
_SHA = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\Z")


def with_receipts(events: list[dict]) -> list[dict]:
    """Keep imported premises in the approval audit, not as new worker attempts."""
    expanded = None
    for index, event in enumerate(events):
        receipt = event.get("approval_evidence") if event.get("event") == "approved" else None
        if (isinstance(receipt, dict) and receipt.get("ticket") == event.get("ticket")
                and receipt.get("head") == event.get("head")
                and isinstance(receipt.get("events"), list)):
            if expanded is None:
                expanded = events[:index]
            expanded.extend(receipt["events"])
        if expanded is not None:
            expanded.append(event)
    return events if expanded is None else expanded


def snapshot(cfg: Config, ticket: int, head: str, events: list[dict], *, host: str | None = None) -> dict:
    """Retain only the latest premises the existing approval predicates consume."""
    latest = {}
    worker = None
    for index, row in enumerate(events):
        kind = row.get("event")
        if row.get("ticket") != ticket or kind not in KINDS:
            continue
        if kind == "attempt":
            worker = index, row
        if row.get("gate_head" if kind == "refreshed" else "head") == head:
            latest[kind, row.get("role", "primary") if kind == "review" else ""] = index, row
    # Preserve the predicate's legacy worker-model fallback for a refreshed head.
    if ("attempt", "") not in latest and worker is not None:
        latest["worker", ""] = worker
    rows = [{key: row[key] for key in FIELDS if key in row}
            for _, row in sorted(latest.values(), key=lambda item: item[0])]
    if ("risk", "") not in latest:
        rows.insert(0, {"event": "risk", "ticket": ticket, "head": head,
                        "tier": "Medium", "matched_rules": ["medium:unclassified legacy head"]})
    return {
        "schema_version": 1, "repository": cfg.repo, "ticket": ticket, "head": head,
        "host": host or cfg.host_name or socket.gethostname(), "events": rows,
    }


def format_receipt(cfg: Config, ticket: int, events: list[dict]) -> str:
    """Attach the latest reviewed head's complete policy inputs to its review comment."""
    events = with_receipts(events)
    review = next((row for row in reversed(events)
                   if row.get("ticket") == ticket and row.get("event") == "review"), None)
    if review is None:
        return ""
    payload = json.dumps(
        snapshot(cfg, ticket, review["head"], events),
        separators=(",", ":"), allow_nan=False,
    ).replace("<", "\\u003c")
    if len(payload) > CAP:
        raise ValueError("approval evidence receipt exceeds its bound")
    return PREFIX + payload + "\n-->"


def load_receipt(cfg: Config, ticket: int, head: str, pr: int, read) -> tuple[list[dict], str | None]:
    """Use the caller's bounded GitHub reader, paging beyond gh's first 100 comments."""
    raw = read(["pr", "view", str(pr), "--repo", cfg.repo, "--json", "comments"])
    if not isinstance(raw, dict) or not isinstance(raw.get("comments", []), list):
        raise TypeError("invalid approval evidence comments")
    comments = raw.get("comments", [])
    pages = [comments]
    if len(comments) >= 100:
        pages = read(["api", f"repos/{cfg.repo}/issues/{pr}/comments", "--paginate", "--slurp"])
    return shared_receipt(pages, cfg, ticket, head)


def shared_receipt(pages: object, cfg: Config, ticket: int, head: str) -> tuple[list[dict], str | None]:
    """Use the latest scoped collaborator receipt, without combining partial snapshots."""
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise ValueError("invalid approval evidence comments")
    result = [], None
    for page in pages:
        for comment in page:
            if not isinstance(comment, dict):
                raise TypeError("invalid approval evidence comment")
            association = comment.get("authorAssociation", comment.get("author_association"))
            if association not in {"OWNER", "MEMBER", "COLLABORATOR"}:
                continue
            body = comment.get("body")
            if not isinstance(body, str) or PREFIX not in body:
                continue
            payload, end, tail = body.rpartition(PREFIX)[2].partition("\n-->")
            if not end or tail.strip() or len(payload) > CAP:
                raise ValueError("invalid approval evidence receipt")
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise TypeError("invalid approval evidence receipt")
            if (value.get("repository") != cfg.repo or type(value.get("ticket")) is not int
                    or value.get("ticket") != ticket or value.get("head") != head):
                continue
            rows, host = value.get("events"), value.get("host")
            if (type(value.get("schema_version")) is not int or value["schema_version"] != 1
                    or not isinstance(host, str) or not host or len(host) > 255
                    or not isinstance(rows, list) or not 1 <= len(rows) <= 10):
                raise ValueError("invalid approval evidence scope")
            for row in rows:
                if (not isinstance(row, dict) or set(row) - FIELDS
                        or type(row.get("ticket")) is not int or row["ticket"] != ticket
                        or not isinstance(row.get("event"), str) or row["event"] not in KINDS
                        or any(not isinstance(item, (str, bool, int, float, type(None)))
                               for key, item in row.items() if key != "matched_rules")):
                    raise ValueError("invalid approval evidence event")
                bound = row.get("gate_head" if row["event"] == "refreshed" else "head")
                if bound != head and not (row["event"] == "attempt"
                        and isinstance(bound, str) and _SHA.fullmatch(bound)):
                    raise ValueError("approval evidence event is not head-bound")
                if row["event"] == "review" and row.get("role", "primary") not in {"primary", "second"}:
                    raise ValueError("invalid approval review role")
            risks = [row for row in rows if row["event"] == "risk"]
            if (len(risks) != 1 or risks[0].get("tier") not in {"Low", "Medium", "High"}
                    or not isinstance(risks[0].get("matched_rules"), list)
                    or any(not isinstance(rule, str) for rule in risks[0]["matched_rules"])):
                raise ValueError("approval evidence risk classification is missing")
            result = rows, host
    return result
