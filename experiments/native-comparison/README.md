# Native worker against OMP: one paired comparison (#1305)

Decided with the owner on 2026-12-28. It runs once; `REPORT.md` is its result.

## Protocol

- **Tickets.** Open issues of `mikeroySoft/factory`, oldest first. Never candidates: the numbers in `exclusions.txt` (1295 among them), pull requests, and, checked when a candidate is fetched, any `wayfinder:*` label, an open linked pull request, an assignee, a Factory claim comment, `ready-for-human` or `factory-approved`. A separate classifier codes each remaining candidate against the 15 tests in `criteria.md`, one at a time, from a packet holding only that instruction and the issue's title, body, comments and labels. The first 8 `ELIGIBLE_ROUTINE` are the selection. With fewer than 6, tickets coded `X_CLASS_DEBUG` (they passed tests 1 to 13: one module, bounded, checkable, but a fix rather than a feature) fill it in the same order; still fewer than 6: stop and tell the owner. The walk of 2026-12-28 coded 124 candidates and found no routine ticket and 17 of the debug class, so this comparison is on bug tickets. A verdict is never changed and a ticket never replaced.
- **Freeze.** `selection.json` holds the tickets, their issue snapshots and the base commit (`main` on GitHub at freeze time).
- **Arms.** Both on `openai-codex/gpt-6.2-sol`. `omp` is `omp -p`; `native` is the template's `native-codex` profile (48 turns, 2700 s of model work, 2 gate rounds).
- **Trial.** `learn.replay_ticket`, unchanged: the snapshot's text at the base commit in an isolated clone, the arm's worker profile, the dispatcher's gate and the configured reviewer, no GitHub credential, pushes blocked. Same prompt, gate, reviewer, `max_attempts`, `review_rounds` and wall-clock budget (`budget_min`) for both arms.
- **Order.** Each ticket once per arm, serial: ticket 1 omp then native, ticket 2 native then omp, and so on. 16 trials.
- **Clock.** `seconds` runs from before the clone to the last review or gate: worker attempts, gates, reviews and revision rounds. Tokens are prompt plus completion of workers and reviewer.
- **Failures.** A finished trial counts as it ended, timeouts and rejected changes included, and is never run again. A replay that raises records nothing and runs again on the next start. A recorded trial that failed for a host reason (login, sandbox: `environment_failure` or the exits in the report's `Worker runs` column) is plumbing: delete its line from `trials.jsonl`, run again, and say so next to the report.
- **Pass.** Quality parity (native reviewer-approved on at least as many tickets as omp) and efficiency (native's summed seconds, or summed tokens, at least 15% lower). Missing trials make the verdict `INCOMPLETE`. Every number is reported per ticket either way; the decision stays with the owner.

## Commands

From a checkout of this branch inside the repository whose main root is replayed:

```sh
cd experiments/native-comparison
python3 select_tickets.py selftest          # offline
python3 select_tickets.py order walk        # lists open issues
python3 select_tickets.py next walk         # prints "<packet> <verdict file>", QUOTA_MET or EXHAUSTED
python3 select_tickets.py freeze walk       # writes selection.json; refuses below 6 eligible
git -C "$(git rev-parse --path-format=absolute --git-common-dir)/.." fetch origin
uv run --frozen --no-managed-python python run.py --dry-run   # order, profiles, commands, refusals
uv run --frozen --no-managed-python python run.py --only 2 </dev/null   # read both rows before going on
uv run --frozen --no-managed-python python run.py </dev/null            # appends trials.jsonl; start again to resume
python3 report.py > REPORT.md
```

The classifier is a separate agent whose whole prompt is "Read the packet at `<packet>` and do what it says." The packet tells it to write one code to the verdict file and to run `next` for the following packet, so one agent can walk to the end; `next` never fetches past a pending verdict.

One departure from the replay as `factory learn` runs it: its push-blocking hook is set in the clone's own git config rather than through git's environment (`run.py`). Through the environment it reaches the gate's test suite whenever a worker starts the gate, and every test that pushes in its own temporary repository fails; the native harness always starts the gate, so its runs could never pass. Both arms get the same treatment. The same would happen to a native profile under `factory eval` today.

A second departure: the PR tier's `mutation` check is skipped in both arms. On the first ticket it used its whole 59 minutes in each arm and did not finish, which fails the PR tier, and the replay ends a trial there without a review. With it skipped a trial reaches the reviewer, whose verdict is the quality measure. The first ticket's two trials with the check in place are kept beside the report, not counted.

Two things the first attempt got wrong, both plumbing: `omp -p` waits on an open standard input, so run with `</dev/null`; and the root needs a local `main` branch at the base commit, because the replay's clone takes `origin/main` from it and both arms' own gate runs need that ref.

`uv run` is needed, not plain `python3`: the gate starts as `<python> -P -E -m factory gate` and `factory-native-worker` is called by name, so the interpreter and `PATH` must hold this checkout's install. `--budget-min N` overrides the per-trial budget for every trial started with it.

## Host config

`run.py` loads `host/factory/config.toml` (or `--host-config <dir>/factory/config.toml`) by pointing `XDG_CONFIG_HOME` at it while the configuration loads; the host's own config is not read for workers or reviewer. `replay_ticket` picks the profile from the case's labels, so each trial carries its arm's profile name as its only label.

```toml
[defaults.workers.default]  # arm omp
command = ["omp", "-p", "--model", "openai-codex/gpt-6.2-sol", "--cwd", "{cwd}", "@{prompt}"]

[defaults.workers.native-codex]  # arm native
when = { label = "native-codex" }
command = ["factory-native-worker", "--codex", "--model", "openai-codex/gpt-6.2-sol", "--cwd", "{cwd}", "--max-turns", "48", "--timeout", "2700", "--gate-rounds", "2", "{prompt}"]
version = "native-1"
transcript = "omp-session"
usage = { match = { type = "native-usage" }, model = "model", prompt_tokens = "prompt_tokens", completion_tokens = "completion_tokens", cached_tokens = "cached_tokens" }

[defaults.review]
command = ["omp", "-p", "--no-session", "--model", "anthropic/claude-opus-5-5", "{prompt}"]
```

## Reading the result

`REPORT.md` is generated; these are the facts its verdict line does not show.

- **Same five tickets approved in both arms:** #512, #714, #715, #720, #753. On those five, native used 29.9% fewer tokens (10.05M against 14.34M) and 19.5% more seconds (17,215 against 14,404); #753 is the whole time difference (6,821 s against 3,693 s: the native worker hit the 48-turn limit on its first attempt and needed one review revision).
- **Half of the token saving is two tickets neither arm finished.** On #716 and #767 OMP ran three full attempts and failed the gate's `test` check each time (16.5M tokens). The native worker stopped with `scope_conflict` after 6 to 12 turns each time: existing tests under the add-only `tests/**` assert the behaviour the ticket replaces. Without those two tickets native is 23.5% lower on tokens and 16.5% higher on seconds.
- **#767 native, `First gate: pass`, is a gate run on an unchanged branch.** The worker committed nothing; the replay still gated, ran the PR tier and four review rounds (14 findings) on a blocked result. The replay loop (`learn.replay_ticket`) does not act on `scope_conflict`; the dispatcher's ticket loop escalates at once (#1313). The same holds for #716's three attempts. So native's seconds and tokens on those two tickets are higher here than they would be in production.
- **#751:** native hit the turn limit on its second attempt; both arms failed `test-pr-tier` and were not reviewed.
- **Seconds are dominated by the gate,** about 12 minutes per attempt-tier run on tank plus the PR tier, the same in both arms.
- **No cost.** The subscription route reports none, so tokens are the efficiency measure.
- **One trial per arm per ticket.** There is no estimate of run-to-run variation.

## Single dispatcher gate re-run

`single-gate-trials.jsonl` is the native arm run again on the five tickets both arms finished, with the worker leaving the test suite to the dispatcher's gate (issue #1318). Same tickets, model, limits, reviewer and host as the comparison; one trial each; harness at `bf05a13`.

| Ticket | Approved | Seconds | Comparison seconds | Tokens | Comparison tokens | Worker attempts |
|---|---|---|---|---|---|---|
| #512 | yes | 1,677 | 2,333 | 481,433 | 440,003 | 1 |
| #714 | yes | 1,728 | 2,442 | 1,329,820 | 1,375,310 | 1 |
| #715 | yes | 2,691 | 3,294 | 2,569,241 | 2,273,529 | 2 |
| #720 | yes | 1,602 | 2,324 | 429,041 | 491,079 | 1 |
| #753 | yes | 4,212 | 6,821 | 6,249,665 | 5,469,665 | 2 |
| Total | 5 of 5 | 11,910 | 17,215 | 11,059,200 | 10,049,586 | |

- Seconds are 30.8% lower; tokens are 10.0% higher.
- #715 shows the cost: the dispatcher's gate failed `test` on the first attempt's head, a failure the worker's matching test modules did not cover, and a second worker attempt fixed it. It was still faster than the comparison's single attempt with two gate runs inside the worker.
- #753's first attempt hit the 48-turn limit in both runs. Here the dispatcher's gate passed on what it had committed and the reviewer asked for one revision; in the comparison that gate failed and a second attempt came first.
- An earlier run of these five trials was discarded: its root had no local `main`, so every worker's own gate failed `protected-paths` and the rows did not test the change.
