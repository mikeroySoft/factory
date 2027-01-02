#!/usr/bin/env python3
"""Per-ticket table and pass-rule verdict of the native worker comparison, as Markdown.

    report.py [--selection FILE] [--trials FILE] > REPORT.md

Pass = quality parity (native is reviewer-approved on at least as many tickets as omp) and
efficiency (native's summed end-to-end seconds, or its summed tokens, at least 15% lower).
Every selected ticket needs one trial per arm: anything else is INCOMPLETE, as is a verdict
that would hang on a token total some trial did not fully report.
"""
import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ARMS = ("omp", "native")


def lower(native, omp):
    """Whether `native` is at least 15% below `omp`."""
    return native * 100 <= omp * 85


def verdict(tickets, rows):
    """(PASS, FAIL or INCOMPLETE; the Markdown lines that justify it)."""
    by = {(row["ticket"], row["arm"]): row for row in rows}
    missing = [f"#{ticket} {arm}" for ticket in tickets for arm in ARMS if (ticket, arm) not in by]
    if missing:
        return "INCOMPLETE", [f"- Trials not finished: {', '.join(missing)}."]
    if len(rows) != len(tickets) * len(ARMS):
        return "INCOMPLETE", ["- The trials hold a repeated or unselected ticket and arm."]
    column = {arm: {key: [by[ticket, arm][key] for ticket in tickets]
                    for key in ("approved", "seconds", "tokens", "reported_tokens")} for arm in ARMS}
    approved = {arm: sum(map(bool, column[arm]["approved"])) for arm in ARMS}
    seconds = {arm: sum(column[arm]["seconds"]) for arm in ARMS}
    parity = approved["native"] >= approved["omp"]
    faster = lower(seconds["native"], seconds["omp"])
    lines = [
        (f"- Quality parity {'holds' if parity else 'fails'}: native approved on "
         f"{approved['native']} of {len(tickets)} tickets, omp on {approved['omp']}."),
        (f"- Seconds: native {seconds['native']:.0f}, omp {seconds['omp']:.0f} "
         f"({seconds['native'] / seconds['omp'] - 1:+.1%}); at least 15% lower: {'yes' if faster else 'no'}."),
    ]
    if any(value is None for arm in ARMS for value in column[arm]["tokens"]):
        cheaper = None
        lines.append("- Tokens: not fully reported (reported: native "
                     f"{sum(column['native']['reported_tokens'])}, omp {sum(column['omp']['reported_tokens'])}).")
    else:
        tokens = {arm: sum(column[arm]["tokens"]) for arm in ARMS}
        cheaper = lower(tokens["native"], tokens["omp"])
        lines.append(f"- Tokens: native {tokens['native']}, omp {tokens['omp']} "
                     f"({tokens['native'] / tokens['omp'] - 1:+.1%}); at least 15% lower: "
                     f"{'yes' if cheaper else 'no'}.")
    for arm in ARMS:
        if approved[arm]:
            lines.append(f"- Seconds per approved ticket, {arm}: {seconds[arm] / approved[arm]:.0f}.")
    if not parity:
        return "FAIL", lines
    if faster or cheaper:
        return "PASS", lines
    return ("INCOMPLETE" if cheaper is None else "FAIL"), lines


def workers(row):
    """Each worker run of a trial: exit status, the timeout that stopped it, native disposition."""
    return "; ".join(" ".join(str(part) for part in (
        run["exit"], run["timeout"], (run["result"] or {}).get("disposition")) if part is not None)
        for run in row["workers"])


def gates(row):
    """The gate runs of a trial that failed: tier and failing checks."""
    return "; ".join(f"{gate['tier']}: {', '.join(gate['failed']) or 'no report'}"
                     for gate in row.get("gates", []) if not gate["ok"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--selection", type=Path, default=HERE / "selection.json")
    parser.add_argument("--trials", type=Path, default=HERE / "trials.jsonl")
    args = parser.parse_args()
    selection = json.loads(args.selection.read_text())
    tickets = [issue["number"] for issue in selection["tickets"]]
    rows = [json.loads(line) for line in args.trials.read_text().splitlines()] if args.trials.exists() else []
    status, lines = verdict(tickets, rows)
    print("# Native worker against OMP: paired comparison (#1305)\n")
    print(f"{len(tickets)} tickets at base `{selection['base']}`, one trial per arm, serial. "
          "Seconds are end to end: clone, worker attempts, gates, reviews and revisions. "
          "Tokens are prompt plus completion of workers and reviewer; `>=` marks a partial total.\n")
    print("| Ticket | Arm | Run | First gate | Approved | Review rounds | Revise findings "
          "| Tokens | Cost | Seconds | Worker runs | Failed gates |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in sorted(rows, key=lambda row: (tickets.index(row["ticket"]), ARMS.index(row["arm"]))):
        tokens = row["tokens"] if row["tokens"] is not None else f">={row['reported_tokens']}"
        print(f"| #{row['ticket']} | {row['arm']} | {row['position']} "
              f"| {'pass' if row['first_gate_pass'] else 'fail'} | {'yes' if row['approved'] else 'no'} "
              f"| {row['review_rounds']} | {row['revise_findings']} | {tokens} "
              f"| {'' if row['cost'] is None else row['cost']} | {row['seconds']:.0f} | {workers(row)} "
              f"| {gates(row)} |")
    print(f"\n## Verdict: {status}\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
