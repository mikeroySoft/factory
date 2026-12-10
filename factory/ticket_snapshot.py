"""Dispatcher-fetched ticket evidence for agents that have no GitHub identity."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from os.path import basename
from pathlib import Path

ENV = "FACTORY_ISSUE_SNAPSHOT"
EXTENSION = Path(__file__).with_name("issue-snapshot.mjs")


def fetch(n: int, repo: str, read, issue: dict | None = None) -> dict:
    if issue is None:
        issue = read(["issue", "view", str(n), "--repo", repo, "--json", "title,body,comments"])
    # An empty issue comment connection proves there are no comments. Otherwise use
    # REST pagination, not the bounded GraphQL window, and retain numeric source IDs.
    comments = []
    if issue.get("comments"):
        pages = read(["api", "--paginate", "--slurp", f"repos/{repo}/issues/{n}/comments"])
        comments = [{"id": c["id"], "author": c.get("user"), "body": c.get("body") or "",
                     "updated_at": c.get("updated_at")} for page in pages for c in page]
    at = datetime.now(UTC).isoformat()
    return {"repo": repo, "number": n, "fetched_at": at, "title": issue["title"],
            "body": issue.get("body") or "", "comments": [dict(c, fetched_at=at) for c in comments]}


def render(snapshot: dict) -> str:
    parts = [f"# Issue #{snapshot['number']}: {snapshot['title']}",
             f"Source: issue://{snapshot['repo']}/{snapshot['number']}",
             f"Fetched at: {snapshot['fetched_at']}", "", snapshot["body"]]
    for c in snapshot["comments"]:
        author = (c.get("author") or {}).get("login", "unknown")
        parts += ["", f"## Comment by {author}", "", f"Source comment id: {c['id']}",
                  f"Fetched at: {c['fetched_at']}", "", c["body"]]
    return "\n".join(parts) + "\n"


def write(path: Path, snapshot: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    path.with_suffix(".md").write_text(render(snapshot), encoding="utf-8")


def drift(before: dict, after: dict) -> str:
    changes = []
    for field in ("title", "body"):
        if before[field] != after[field]:
            changes.append(f"- {field} edited")
    old = {c["id"]: c for c in before["comments"]}
    new = {c["id"]: c for c in after["comments"]}
    for ident in sorted(old.keys() | new.keys()):
        if ident not in old:
            state = "added"
        elif ident not in new:
            state = "deleted"
        elif any(old[ident].get(k) != new[ident].get(k) for k in ("body", "author", "updated_at")):
            state = "edited"
        else:
            continue
        changes.append(f"- comment {ident}: {state}")
    if not changes:
        return ""
    return ("## Ticket ruling drift\n\n"
            f"Launch — Fetched at: {before['fetched_at']}\n"
            f"Before review — Fetched at: {after['fetched_at']}\n\n"
            + "\n".join(changes) + "\n")


def agent_command(command: list[str], snapshot: Path | None) -> list[str]:
    """Only OMP consumes this hook; other CLIs receive the same evidence inline."""
    if snapshot is not None:
        at = next((i for i, arg in enumerate(command, 1) if basename(arg) == "omp"), None)
        if at is not None:
            result = command.copy()
            result[at:at] = ["--extension", str(EXTENSION)]
            return result
    return command
