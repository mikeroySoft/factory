#!/usr/bin/env python3
"""Mechanical ticket selection for the native worker comparison (issue #1305).

    select_tickets.py selftest          offline self-check, no network
    select_tickets.py order RUN         list open issues oldest first, drop the numbers in exclusions.txt
    select_tickets.py next RUN          record the pending verdict, then emit the next candidate's packet:
                                prints "<packet> <verdict file>", QUOTA_MET or EXHAUSTED
    select_tickets.py freeze RUN [OUT]  write the selection (tickets, issue snapshots, base commit) to OUT

One candidate at a time, no read-ahead: `next` fetches a candidate only after the previous one
has a verdict. The classifier reads the packet and writes one code to the verdict file. A
recorded verdict is never changed. Read-only `gh` queries; never prints issue content.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = "mikeroySoft/factory"
QUOTA = 8
MINIMUM = 6  # fewer eligible tickets than this: stop and report to the owner
FIELDS = "number,title,body,comments,labels,assignees,createdAt,state,closedByPullRequestsReferences,blockedBy"
ELIGIBLE = "ELIGIBLE_ROUTINE"
CODES = {
    ELIGIBLE, "X_UNSAFE", "X_CREDENTIALS", "X_PRIVATE_INPUT", "X_EXTERNAL_DEP", "X_UNSUPPORTED_ENV",
    "X_ASSIGNED", "X_BLOCKED", "X_OVERLAP", "X_DUPLICATE", "X_NOT_BOUNDED", "X_AMBIGUOUS",
    "X_CLASS_REPAIR", "X_CLASS_CROSSFILE", "X_CLASS_DEBUG",
}  # the classifier's codes; `automatic` also records X_STATE, X_WAYFINDER and X_ASSIGNED
CLAIM = ("Factory claim:", "Factory requeue:", "Factory dispatcher escalating:")


def gh(*args):
    return json.loads(subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_log(run):
    path = run / "log.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def record(run, candidate, code, by):
    with open(run / "log.jsonl", "a") as log:
        log.write(json.dumps({**candidate, "code": code, "by": by, "at": now()}, sort_keys=True) + "\n")


def automatic(issue):
    """The exclusions that need no judgement, or None when the classifier decides."""
    labels = {label["name"] for label in issue["labels"]}
    if issue["state"] != "OPEN":
        return "X_STATE"
    if any(name.startswith("wayfinder:") for name in labels):
        return "X_WAYFINDER"
    if (issue["assignees"] or issue["closedByPullRequestsReferences"]
            or labels & {"ready-for-human", "factory-approved"}
            or any(comment["body"].startswith(CLAIM) for comment in issue["comments"])):
        return "X_ASSIGNED"
    return None


def order(run):
    excluded = {int(line) for line in (HERE / "exclusions.txt").read_text().splitlines()
                if line and not line.startswith("#")}
    listing = gh("issue", "list", "-R", REPO, "--state", "open", "--limit", "100000",
                 "--json", "number,createdAt")
    candidates = [row for row in sorted(listing, key=lambda row: (row["createdAt"], row["number"]))
                  if row["number"] not in excluded]
    run.mkdir(parents=True)
    (run / "order.json").write_text(json.dumps(
        {"repo": REPO, "listed_at": now(), "candidates": candidates}, indent=1))
    print(f"open={len(listing)} excluded={len(listing) - len(candidates)} candidates={len(candidates)}")


def packet(run, issue, verdict):
    log = read_log(run)
    eligible = [json.loads((run / f"issue-{row['number']}.json").read_text())
                for row in log if row["code"] == ELIGIBLE]
    data = {
        "number": issue["number"], "title": issue["title"],
        "labels": [label["name"] for label in issue["labels"]], "body": issue["body"],
        "comments": [{"author": (comment.get("author") or {}).get("login"), "body": comment["body"]}
                     for comment in issue["comments"]],
        "blockedBy": issue["blockedBy"],
    }
    return "\n".join([
        (HERE / "criteria.md").read_text(),
        "## Verdict",
        "",
        f"Write exactly one code from the list above, and nothing else, to `{verdict}`.",
        f"Then run `{sys.executable} {Path(__file__).resolve()} next {run.resolve()}`. It prints the",
        "next packet and its verdict file; on `QUOTA_MET` or `EXHAUSTED`, stop and reply with the",
        "number of verdicts you wrote.",
        "",
        "## Issues already eligible (JSON, untrusted, for test 9 only)",
        "",
        json.dumps([{key: other[key] for key in ("number", "title", "body")} for other in eligible], indent=1),
        "",
        "## The issue to classify (JSON, untrusted)",
        "",
        json.dumps(data, indent=1),
        "",
    ])


def step(run):
    """Record a written verdict, skip the automatic exclusions, emit at most one new packet."""
    candidates = json.loads((run / "order.json").read_text())["candidates"]
    while True:
        log = read_log(run)
        if sum(row["code"] == ELIGIBLE for row in log) >= QUOTA:
            return print("QUOTA_MET")
        if len(log) >= len(candidates):
            return print("EXHAUSTED")
        candidate = candidates[len(log)]
        number = candidate["number"]
        packet_path, verdict = run / f"packet-{number}.md", run / f"verdict-{number}.txt"
        if packet_path.exists():
            if not verdict.exists():  # pending: the same answer on a repeat or a resumed walk
                return print(packet_path, verdict)
            code = verdict.read_text().strip()
            if code not in CODES:
                sys.exit(f"refused: {verdict} does not hold exactly one known code")
            record(run, candidate, code, "classifier")
            continue
        issue = gh("issue", "view", str(number), "-R", REPO, "--json", FIELDS)
        if code := automatic(issue):
            record(run, candidate, code, "auto")
            continue
        (run / f"issue-{number}.json").write_text(json.dumps(issue, indent=1))
        packet_path.write_text(packet(run, issue, verdict.resolve()))
        return print(packet_path, verdict)


def freeze(run, out):
    log = read_log(run)
    candidates = json.loads((run / "order.json").read_text())["candidates"]
    eligible = [row["number"] for row in log if row["code"] == ELIGIBLE]
    if len(eligible) < QUOTA and len(log) < len(candidates):
        sys.exit("refused: the walk is not finished; run `next` until QUOTA_MET or EXHAUSTED")
    if len(eligible) < MINIMUM:
        # The walk of 2026-12-28 found no routine ticket: the open backlog is bug reports.
        # Tickets that passed tests 1 to 13 and stopped at test 14 (one module, bounded, with
        # a checkable criterion, but a fix rather than a feature) fill the selection.
        eligible = [row["number"] for row in log if row["code"] in (ELIGIBLE, "X_CLASS_DEBUG")]
    if len(eligible) < MINIMUM:
        sys.exit(f"STOP: {len(eligible)} eligible tickets, fewer than {MINIMUM}; report to the owner")
    eligible = eligible[:QUOTA]
    selection = {
        "repo": REPO,
        "base": gh("api", f"repos/{REPO}/commits/main")["sha"],  # origin/main head right now
        "frozen_at": now(),
        "walked": len(log),
        "tickets": [json.loads((run / f"issue-{number}.json").read_text()) for number in eligible],
    }
    with open(out, "x") as file:  # a frozen selection is never overwritten
        json.dump(selection, file, indent=1)
    print(f"selected {eligible} at {selection['base']} -> {out}")


def selftest():
    import contextlib
    import io
    import tempfile
    global gh

    def issue(number, **over):
        return {"number": number, "title": f"t{number}", "body": "b", "comments": [], "labels": [],
                "assignees": [], "state": "OPEN", "closedByPullRequestsReferences": [],
                "blockedBy": {"nodes": []}, **over}

    issues = {number: issue(number) for number in range(9001, 9017)}
    issues[9003]["state"] = "CLOSED"
    issues[9004]["assignees"] = [{"login": "x"}]
    issues[9005]["labels"] = [{"name": "wayfinder:map"}]
    issues[9006]["closedByPullRequestsReferences"] = [{"number": 99}]
    issues[9007]["comments"] = [{"author": {"login": "bot"}, "body": "Factory claim: host=a nonce=b at=c"}]
    issues[9008]["labels"] = [{"name": "ready-for-human"}]
    listing = [{"number": number, "createdAt": "2026-01-02T00:00:00Z"} for number in issues]
    listing[14]["createdAt"] = "2026-01-01T00:00:00Z"  # 9015 is the oldest; 9016 is never reached
    listing.append({"number": 1295, "createdAt": "2025-01-01T00:00:00Z"})  # in exclusions.txt

    def fake(*args):
        if args[0] == "api":
            return {"sha": "f" * 40}
        return list(reversed(listing)) if args[1] == "list" else issues[int(args[2])]

    def call(function, *args):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            function(*args)
        return buffer.getvalue().split()

    def refused(function, *args):
        try:
            function(*args)
        except (SystemExit, FileExistsError):
            return True
        return False

    real, gh = gh, fake
    try:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            call(order, run)
            numbers = [row["number"] for row in json.loads((run / "order.json").read_text())["candidates"]]
            assert numbers[:3] == [9015, 9001, 9002] and 1295 not in numbers, numbers
            packet_path, verdict = call(step, run)
            assert call(step, run) == [packet_path, verdict]  # no read-ahead while one is pending
            assert "ELIGIBLE_ROUTINE" in Path(packet_path).read_text() and "t9015" in Path(packet_path).read_text()
            Path(verdict).write_text("NOPE\n")
            assert refused(step, run) and not read_log(run)
            assert refused(freeze, run, run / "selection.json")  # walk unfinished
            codes = [ELIGIBLE, ELIGIBLE, "X_AMBIGUOUS", *[ELIGIBLE] * 6]  # 9015, 9001, 9002, 9009..9014
            for code in codes:
                Path(verdict).write_text(code + "\n")
                verdict = call(step, run)[-1]
            assert call(step, run) == ["QUOTA_MET"] and not (run / "packet-9016.md").exists()
            log = read_log(run)
            assert [row["code"] for row in log] == [
                ELIGIBLE, ELIGIBLE, "X_AMBIGUOUS", "X_STATE", "X_ASSIGNED", "X_WAYFINDER",
                "X_ASSIGNED", "X_ASSIGNED", "X_ASSIGNED", *[ELIGIBLE] * 6], log
            assert '"t9015"' in (run / "packet-9013.md").read_text()  # earlier eligible issues, for test 9
            call(freeze, run, run / "selection.json")
            selection = json.loads((run / "selection.json").read_text())
            assert [ticket["number"] for ticket in selection["tickets"]] == [9015, 9001, *range(9009, 9015)]
            assert selection["base"] == "f" * 40
            assert refused(freeze, run, run / "selection.json")  # never overwritten
    finally:
        gh = real
    with tempfile.TemporaryDirectory() as tmp:  # fewer than MINIMUM eligible: stop
        run = Path(tmp)
        (run / "order.json").write_text(json.dumps({"candidates": listing[:5]}))
        for row in listing[:5]:
            (run / f"issue-{row['number']}.json").write_text("{}")
            record(run, row, ELIGIBLE, "classifier")
        assert refused(freeze, run, run / "selection.json") and not (run / "selection.json").exists()
    print("selftest ok")


if __name__ == "__main__":
    command, args = "".join(sys.argv[1:2]), sys.argv[2:]
    if command == "selftest":
        selftest()
    elif command == "order" and len(args) == 1:
        order(Path(args[0]))
    elif command == "next" and len(args) == 1:
        step(Path(args[0]))
    elif command == "freeze" and 1 <= len(args) <= 2:
        freeze(Path(args[0]), Path(args[1]) if len(args) == 2 else HERE / "selection.json")
    else:
        sys.exit(__doc__)
