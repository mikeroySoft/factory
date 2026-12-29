# Native worker against OMP: paired comparison (#1305)

8 tickets at base `feb95ecf55a026f1b2f26424fc1333f9a88a84dd`, one trial per arm, serial. Seconds are end to end: clone, worker attempts, gates, reviews and revisions. Tokens are prompt plus completion of workers and reviewer; `>=` marks a partial total.

| Ticket | Arm | Run | First gate | Approved | Review rounds | Revise findings | Tokens | Cost | Seconds | Worker runs | Failed gates |
|---|---|---|---|---|---|---|---|---|---|---|---|
| #512 | omp | 1 | pass | yes | 1 | 0 | 1067403 |  | 2340 | 0 |  |
| #512 | native | 2 | pass | yes | 1 | 0 | 440003 |  | 2333 | 0 completed |  |
| #714 | omp | 4 | pass | yes | 1 | 0 | 1879166 |  | 2475 | 0 |  |
| #714 | native | 3 | pass | yes | 1 | 0 | 1375310 |  | 2442 | 0 completed |  |
| #715 | omp | 5 | pass | yes | 1 | 0 | 4798924 |  | 3483 | 0 |  |
| #715 | native | 6 | pass | yes | 1 | 0 | 2273529 |  | 3294 | 0 completed |  |
| #716 | omp | 8 | fail | no | 0 | 0 | 8254016 |  | 5009 | 0; 0; 0 | attempt: test; attempt: test; attempt: test |
| #716 | native | 7 | fail | no | 0 | 0 | 481820 |  | 2366 | 1 scope_conflict; 1 scope_conflict; 1 scope_conflict | attempt: test; attempt: test; attempt: test |
| #720 | omp | 9 | pass | yes | 1 | 0 | 1745015 |  | 2413 | 0 |  |
| #720 | native | 10 | pass | yes | 1 | 0 | 491079 |  | 2324 | 0 completed |  |
| #751 | omp | 12 | pass | no | 0 | 1 | 2370946 |  | 2687 | 0 | pr: test-pr-tier |
| #751 | native | 11 | fail | no | 0 | 1 | 2735538 |  | 2703 | 1 scope_conflict; 1 budget_exhausted | attempt: test, ruff; pr: test-pr-tier |
| #753 | omp | 13 | pass | yes | 1 | 0 | 4846593 |  | 3693 | 0 |  |
| #753 | native | 14 | fail | yes | 2 | 1 | 5469665 |  | 6821 | 1 budget_exhausted; 0 completed; 0 completed | attempt: test, ruff |
| #767 | omp | 16 | fail | no | 0 | 0 | 8212408 |  | 5409 | 0; 0; 0 | attempt: test; attempt: test; attempt: test |
| #767 | native | 15 | pass | no | 4 | 14 | 1329727 |  | 6173 | 1 scope_conflict; 1 scope_conflict; 1 scope_conflict; 1 scope_conflict |  |

## Verdict: PASS

- Quality parity holds: native approved on 5 of 8 tickets, omp on 5.
- Seconds: native 28456, omp 27510 (+3.4%); at least 15% lower: no.
- Tokens: native 14596671, omp 33174471 (-56.0%); at least 15% lower: yes.
- Seconds per approved ticket, omp: 5502.
- Seconds per approved ticket, native: 5691.
