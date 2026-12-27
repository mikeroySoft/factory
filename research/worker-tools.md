# Which tools workers actually use today

Research for [#1299](https://github.com/mikeroySoft/factory/issues/1299), on the native-harness map [#1297](https://github.com/mikeroySoft/factory/issues/1297). Measured 2026-12-26. Facts only; no recommendation.

## Answer in brief

- Across 2,191 OMP worker sessions on 534 tickets in 5 repositories, workers made 119,890 top-level tool calls. Four tools carry 73% of them: `read` (37.5%), `bash` (18.6%), `grep` (9.0%), `edit` (7.8%).
- The native worker offers `shell`, `read_file`, `write_file` (`factory/native_worker.py:31-33`). Of the 2,120 OMP sessions that made any tool call, 7 stayed inside the equivalent set (`bash`, `read`, `write`); of the 603 accepted sessions that made any tool call, 3 did.
- No single tool beyond a shell was strictly required: every tool has accepted sessions that never called it. `edit` was absent from 72 of 603 accepted sessions, `grep` from 63, `find` from 288, `eval` from 269, `task` from 553.
- The shell stands in for dedicated tools mostly for test runs (81% of sessions) and git (95%); shell-based search (26% of sessions) and shell-based file edits (17%) are the minority path next to `grep` (86%) and `edit` (81%).

"Accepted" here means: the session's attempt passed the gate **and** the ticket's closing pull request merged.

## Sample and how sessions were identified

| | |
|---|---|
| Sessions | 2,191 worker sessions (71 of them made no tool call) |
| Tickets | 534 |
| Repositories | factory 1,885 sessions / 406 tickets; district 170 / 70; rocm-cli 108 / 33; gpuflo 15 / 14; rocm-app 13 / 11 |
| Period | 2026-08-31 to 2026-12-25 (by month: Aug 5, Sep 133, Oct 607, Nov 1,023, Dec 403; 20 files carry no date in their name) |
| Model provider | openai-codex 1,897 sessions; anthropic 274; not recorded 20 |

Two stores hold worker sessions, and both were read in full (not sampled):

1. `~/.omp/agent/sessions/<encoded-cwd>/*.jsonl` where the encoded working directory ends in `.factory-wt-<n>`: 250 sessions, 2026-08-31 to 2026-10-17.
2. `<root>/.factory/transcripts/<ticket>/*.jsonl` under `~/.local/share/district/roots/{factory,district,rocm-cli,gpuflo,rocm-app}`: 1,941 sessions, October to December. The dispatcher redirects worker sessions here with `--session-dir` (`factory/dispatch.py`, `_with_transcript`), which is why the first store stops in mid-October.

A file counts as a worker session when its `session` record's `cwd` is a `.factory/wt-<n>` worktree and its first user message attaches that worktree's `.factory-prompt.md`. Four files failed that test and were dropped. Reviewer runs use `--no-session` (`factory/config.py:68-69`) and leave no transcript, so they are not in the sample.

Tool calls are `content` items with `type == "toolCall"` in assistant messages; the count uses the item's `name`. Calls made by subagents live in nested session files and are counted separately (last table).

Outcomes come from two sources:

- **Gate result per session**: the journal's `attempt` events (`events.jsonl` plus its `.gz` segments in each root) carry the transcript path and the gate result. 1,926 of the 1,941 transcript-store sessions matched an event: PASS 1,290, FAIL 564, no gate run 72. None of the 250 older `~/.omp` sessions has a journal event.
- **Ticket result**: GitHub state of each ticket, read once per ticket. Closing pull request merged and the ticket never carried `ready-for-human`: 122 tickets (205 sessions). Merged after at least one `ready-for-human` label: 196 tickets (852 sessions). Closed without a merged closing pull request: 91 tickets (301 sessions). Still open: 125 tickets (833 sessions).

## Tools by call count, all sessions

n = 2191 sessions, 119890 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 44975 | 37.5% | 2064 | 94% | 19 |
| `bash` | 22256 | 18.6% | 2098 | 96% | 9 |
| `grep` | 10774 | 9.0% | 1876 | 86% | 5 |
| `todo` | 9484 | 7.9% | 1818 | 83% | 5 |
| `edit` | 9355 | 7.8% | 1767 | 81% | 3 |
| `wait` | 8330 | 6.9% | 1718 | 78% | 3 |
| `write` | 7011 | 5.8% | 2029 | 93% | 2 |
| `eval` | 3697 | 3.1% | 1162 | 53% | 2 |
| `find` | 1470 | 1.2% | 1086 | 50% | 1 |
| `ipython` | 961 | 0.8% | 20 | 1% | 33 |
| `glob` | 816 | 0.7% | 664 | 30% | 1 |
| `task` | 353 | 0.3% | 313 | 14% | 1 |
| `hub` | 255 | 0.2% | 82 | 4% | 2 |
| `learn` | 116 | 0.1% | 114 | 5% | 1 |
| `web_search` | 36 | 0.0% | 20 | 1% | 2 |
| `proc_kill` | 1 | 0.0% | 1 | 0% | 1 |

Calls per session: median 49, 90th percentile 100, maximum 313.

What the less obvious names are (`wait`, `eval`, `find`, `glob` from the current OMP tool descriptions; `todo`, `ipython`, `hub`, `task` and `learn` inferred from their names and call patterns, not confirmed against OMP documentation): `todo` is the worker's own task list; `wait` blocks on a background shell job; `eval` runs code in a persistent Python or JavaScript kernel (2,786 Python and 911 JavaScript calls); `ipython` appears only in 20 rocm-cli sessions and looks like an earlier Python kernel tool; `find` is descriptive code search; `glob` is filename matching; `task` spawns a subagent; `hub` is inter-agent messaging; `learn` stores a lesson.

## Accepted sessions

Gate PASS sessions on tickets whose closing pull request merged.

n = 607 sessions, 33544 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 11847 | 35.3% | 595 | 98% | 17 |
| `bash` | 6845 | 20.4% | 598 | 99% | 10 |
| `todo` | 3244 | 9.7% | 562 | 93% | 5 |
| `grep` | 2998 | 8.9% | 540 | 89% | 4 |
| `edit` | 2655 | 7.9% | 531 | 87% | 3 |
| `wait` | 2259 | 6.7% | 569 | 94% | 2 |
| `write` | 1755 | 5.2% | 580 | 96% | 2 |
| `eval` | 918 | 2.7% | 334 | 55% | 2 |
| `find` | 437 | 1.3% | 315 | 52% | 1 |
| `ipython` | 258 | 0.8% | 5 | 1% | 65 |
| `glob` | 230 | 0.7% | 170 | 28% | 1 |
| `task` | 51 | 0.2% | 50 | 8% | 1 |
| `learn` | 39 | 0.1% | 38 | 6% | 1 |
| `web_search` | 8 | 0.0% | 2 | 0% | 6 |
zero-call sessions by gate Counter({'FAIL': 39, 'PASS': 30, None: 1, 'NONE': 1})
accepted nonzero 603
bash accepted nonzero sessions without it: 5
read accepted nonzero sessions without it: 8
edit accepted nonzero sessions without it: 72
write accepted nonzero sessions without it: 23
grep accepted nonzero sessions without it: 63
find accepted nonzero sessions without it: 288
glob accepted nonzero sessions without it: 433
todo accepted nonzero sessions without it: 41
eval accepted nonzero sessions without it: 269
wait accepted nonzero sessions without it: 34
task accepted nonzero sessions without it: 553
accepted only bash/read/write: 3 only +edit+grep 3
accepted: no edit tool 72 of which bash edit 8 write 66
journal-linked 1926 by src Counter({('transcripts', True): 1926, ('omp', False): 250, ('transcripts', False): 15})

Of these 607 sessions, 603 made at least one tool call. Among those 603, the number that never called each tool:

| tool | accepted sessions that never called it | share |
|---|---:|---:|
| `bash` | 5 | 1% |
| `read` | 8 | 1% |
| `write` | 23 | 4% |
| `wait` | 34 | 6% |
| `todo` | 41 | 7% |
| `grep` | 63 | 10% |
| `edit` | 72 | 12% |
| `eval` | 269 | 45% |
| `find` | 288 | 48% |
| `glob` | 433 | 72% |
| `task` | 553 | 92% |

Of the 72 accepted sessions without `edit`, 66 used `write` and 8 edited files through the shell. Three accepted sessions used only `bash`, `read` and `write`; the same three are the only ones inside `bash`, `read`, `write`, `edit`, `grep`.

## Split by gate result

### Gate PASS

n = 1290 sessions, 74337 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 27862 | 37.5% | 1239 | 96% | 20 |
| `bash` | 13767 | 18.5% | 1253 | 97% | 9 |
| `grep` | 6483 | 8.7% | 1126 | 87% | 5 |
| `todo` | 6310 | 8.5% | 1168 | 91% | 5 |
| `wait` | 5723 | 7.7% | 1127 | 87% | 3 |
| `edit` | 5525 | 7.4% | 1090 | 84% | 3 |
| `write` | 4289 | 5.8% | 1231 | 95% | 3 |
| `eval` | 2299 | 3.1% | 770 | 60% | 2 |
| `find` | 927 | 1.2% | 679 | 53% | 1 |
| `glob` | 480 | 0.6% | 390 | 30% | 1 |
| `ipython` | 362 | 0.5% | 7 | 1% | 65 |
| `task` | 203 | 0.3% | 179 | 14% | 1 |
| `learn` | 87 | 0.1% | 85 | 7% | 1 |
| `web_search` | 20 | 0.0% | 9 | 1% | 2 |

### Gate FAIL

n = 564 sessions, 31137 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 12483 | 40.1% | 503 | 89% | 21 |
| `bash` | 5262 | 16.9% | 511 | 91% | 9 |
| `grep` | 2919 | 9.4% | 469 | 83% | 5 |
| `todo` | 2364 | 7.6% | 491 | 87% | 4 |
| `edit` | 2204 | 7.1% | 411 | 73% | 3 |
| `write` | 2074 | 6.7% | 510 | 90% | 3 |
| `wait` | 1546 | 5.0% | 394 | 70% | 3 |
| `eval` | 834 | 2.7% | 280 | 50% | 2 |
| `ipython` | 599 | 1.9% | 13 | 2% | 26 |
| `find` | 437 | 1.4% | 329 | 58% | 1 |
| `glob` | 266 | 0.9% | 217 | 38% | 1 |
| `task` | 111 | 0.4% | 99 | 18% | 1 |
| `learn` | 25 | 0.1% | 25 | 4% | 1 |
| `web_search` | 13 | 0.0% | 9 | 2% | 1 |

### Gate NONE

n = 72 sessions, 4363 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 1755 | 40.2% | 71 | 99% | 24 |
| `bash` | 678 | 15.5% | 70 | 97% | 9 |
| `wait` | 621 | 14.2% | 56 | 78% | 9 |
| `grep` | 330 | 7.6% | 64 | 89% | 5 |
| `edit` | 288 | 6.6% | 44 | 61% | 5 |
| `todo` | 244 | 5.6% | 69 | 96% | 3 |
| `write` | 217 | 5.0% | 65 | 90% | 3 |
| `eval` | 117 | 2.7% | 41 | 57% | 2 |
| `find` | 66 | 1.5% | 48 | 67% | 1 |
| `glob` | 24 | 0.6% | 21 | 29% | 1 |
| `task` | 20 | 0.5% | 18 | 25% | 1 |
| `learn` | 3 | 0.1% | 3 | 4% | 1 |

Gate NONE means the attempt ended without the gate running (idle timeout or deadline, per `factory/dispatch.py` around the `attempt` records). Those sessions spend twice the share of calls on `wait` (14.2% against 7.7% for PASS).

Thirty PASS and 39 FAIL sessions made no tool call at all.

## Split by ticket result

### Ticket merged_clean

n = 205 sessions, 10904 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 3592 | 32.9% | 205 | 100% | 15 |
| `bash` | 2361 | 21.7% | 205 | 100% | 10 |
| `edit` | 1162 | 10.7% | 199 | 97% | 3 |
| `todo` | 1025 | 9.4% | 159 | 78% | 6 |
| `grep` | 1011 | 9.3% | 190 | 93% | 4 |
| `write` | 563 | 5.2% | 196 | 96% | 2 |
| `wait` | 439 | 4.0% | 156 | 76% | 2 |
| `eval` | 415 | 3.8% | 98 | 48% | 3 |
| `hub` | 118 | 1.1% | 33 | 16% | 2 |
| `find` | 117 | 1.1% | 87 | 42% | 1 |
| `glob` | 78 | 0.7% | 58 | 28% | 1 |
| `task` | 18 | 0.2% | 15 | 7% | 1 |
| `learn` | 3 | 0.0% | 3 | 1% | 1 |
| `web_search` | 1 | 0.0% | 1 | 0% | 1 |
| `proc_kill` | 1 | 0.0% | 1 | 0% | 1 |

### Ticket merged_after_escalation

n = 852 sessions, 43002 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 14883 | 34.6% | 802 | 94% | 17 |
| `bash` | 8974 | 20.9% | 820 | 96% | 9 |
| `grep` | 3952 | 9.2% | 716 | 84% | 4 |
| `todo` | 3675 | 8.5% | 656 | 77% | 5 |
| `edit` | 3485 | 8.1% | 689 | 81% | 3 |
| `wait` | 2682 | 6.2% | 712 | 84% | 2 |
| `write` | 2260 | 5.3% | 774 | 91% | 2 |
| `eval` | 1176 | 2.7% | 395 | 46% | 2 |
| `ipython` | 835 | 1.9% | 17 | 2% | 33 |
| `find` | 532 | 1.2% | 380 | 45% | 1 |
| `glob` | 293 | 0.7% | 228 | 27% | 1 |
| `hub` | 125 | 0.3% | 41 | 5% | 2 |
| `task` | 79 | 0.2% | 78 | 9% | 1 |
| `learn` | 41 | 0.1% | 40 | 5% | 1 |
| `web_search` | 10 | 0.0% | 3 | 0% | 2 |

### Ticket not_merged

n = 301 sessions, 16102 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 6116 | 38.0% | 271 | 90% | 18 |
| `bash` | 3326 | 20.7% | 286 | 95% | 10 |
| `grep` | 1629 | 10.1% | 259 | 86% | 5 |
| `edit` | 1351 | 8.4% | 198 | 66% | 5 |
| `todo` | 1192 | 7.4% | 221 | 73% | 5 |
| `write` | 933 | 5.8% | 277 | 92% | 2 |
| `wait` | 642 | 4.0% | 223 | 74% | 2 |
| `eval` | 492 | 3.1% | 129 | 43% | 3 |
| `find` | 220 | 1.4% | 161 | 53% | 1 |
| `glob` | 136 | 0.8% | 109 | 36% | 1 |
| `task` | 40 | 0.2% | 35 | 12% | 1 |
| `learn` | 13 | 0.1% | 13 | 4% | 1 |
| `hub` | 12 | 0.1% | 8 | 3% | 1 |

### Ticket open

n = 833 sessions, 49882 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 20384 | 40.9% | 786 | 94% | 24 |
| `bash` | 7595 | 15.2% | 787 | 94% | 8 |
| `wait` | 4567 | 9.2% | 627 | 75% | 4 |
| `grep` | 4182 | 8.4% | 711 | 85% | 5 |
| `todo` | 3592 | 7.2% | 782 | 94% | 5 |
| `edit` | 3357 | 6.7% | 681 | 82% | 3 |
| `write` | 3255 | 6.5% | 782 | 94% | 3 |
| `eval` | 1614 | 3.2% | 540 | 65% | 2 |
| `find` | 601 | 1.2% | 458 | 55% | 1 |
| `glob` | 309 | 0.6% | 269 | 32% | 1 |
| `task` | 216 | 0.4% | 185 | 22% | 1 |
| `ipython` | 126 | 0.3% | 3 | 0% | 22 |
| `learn` | 59 | 0.1% | 58 | 7% | 1 |
| `web_search` | 25 | 0.1% | 16 | 2% | 1 |

## Split by repository

### factory

n = 1885 sessions, 105270 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 40603 | 38.6% | 1796 | 95% | 20 |
| `bash` | 18751 | 17.8% | 1816 | 96% | 9 |
| `grep` | 9528 | 9.1% | 1635 | 87% | 5 |
| `todo` | 8229 | 7.8% | 1627 | 86% | 5 |
| `edit` | 8113 | 7.7% | 1558 | 83% | 3 |
| `wait` | 7911 | 7.5% | 1524 | 81% | 3 |
| `write` | 6196 | 5.9% | 1774 | 94% | 3 |
| `eval` | 3311 | 3.1% | 1068 | 57% | 2 |
| `find` | 1329 | 1.3% | 985 | 52% | 1 |
| `glob` | 702 | 0.7% | 579 | 31% | 1 |
| `task` | 301 | 0.3% | 267 | 14% | 1 |
| `hub` | 154 | 0.1% | 43 | 2% | 3 |
| `learn` | 109 | 0.1% | 108 | 6% | 1 |
| `web_search` | 32 | 0.0% | 17 | 1% | 2 |
| `proc_kill` | 1 | 0.0% | 1 | 0% | 1 |

### district

n = 170 sessions, 9594 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 3177 | 33.1% | 162 | 95% | 18 |
| `bash` | 2211 | 23.0% | 167 | 98% | 12 |
| `edit` | 969 | 10.1% | 137 | 81% | 4 |
| `todo` | 885 | 9.2% | 135 | 79% | 6 |
| `grep` | 766 | 8.0% | 143 | 84% | 4 |
| `write` | 665 | 6.9% | 163 | 96% | 3 |
| `eval` | 320 | 3.3% | 79 | 46% | 2 |
| `wait` | 288 | 3.0% | 130 | 76% | 2 |
| `find` | 107 | 1.1% | 77 | 45% | 1 |
| `glob` | 90 | 0.9% | 63 | 37% | 1 |
| `hub` | 56 | 0.6% | 12 | 7% | 3 |
| `task` | 49 | 0.5% | 44 | 26% | 1 |
| `learn` | 7 | 0.1% | 6 | 4% | 1 |
| `web_search` | 4 | 0.0% | 3 | 2% | 1 |

### rocm-cli

n = 108 sessions, 4281 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 1006 | 23.5% | 79 | 73% | 9 |
| `bash` | 989 | 23.1% | 87 | 81% | 9 |
| `ipython` | 961 | 22.4% | 20 | 19% | 33 |
| `grep` | 413 | 9.6% | 76 | 70% | 3 |
| `todo` | 337 | 7.9% | 51 | 47% | 7 |
| `edit` | 202 | 4.7% | 59 | 55% | 2 |
| `wait` | 119 | 2.8% | 58 | 54% | 1 |
| `write` | 116 | 2.7% | 64 | 59% | 1 |
| `eval` | 50 | 1.2% | 10 | 9% | 2 |
| `hub` | 38 | 0.9% | 26 | 24% | 1 |
| `find` | 26 | 0.6% | 17 | 16% | 1 |
| `glob` | 21 | 0.5% | 19 | 18% | 1 |
| `task` | 3 | 0.1% | 2 | 2% | 2 |

### gpuflo

n = 15 sessions, 429 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `bash` | 143 | 33.3% | 15 | 100% | 9 |
| `read` | 124 | 28.9% | 15 | 100% | 7 |
| `edit` | 44 | 10.3% | 9 | 60% | 5 |
| `grep` | 39 | 9.1% | 13 | 87% | 3 |
| `todo` | 33 | 7.7% | 5 | 33% | 7 |
| `write` | 21 | 4.9% | 15 | 100% | 1 |
| `find` | 7 | 1.6% | 6 | 40% | 1 |
| `hub` | 7 | 1.6% | 1 | 7% | 7 |
| `eval` | 5 | 1.2% | 2 | 13% | 4 |
| `wait` | 4 | 0.9% | 3 | 20% | 1 |
| `glob` | 2 | 0.5% | 2 | 13% | 1 |

### rocm-app

n = 13 sessions, 316 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `bash` | 162 | 51.3% | 13 | 100% | 10 |
| `read` | 65 | 20.6% | 12 | 92% | 4 |
| `grep` | 28 | 8.9% | 9 | 69% | 2 |
| `edit` | 27 | 8.5% | 4 | 31% | 8 |
| `write` | 13 | 4.1% | 13 | 100% | 1 |
| `eval` | 11 | 3.5% | 3 | 23% | 4 |
| `wait` | 8 | 2.5% | 3 | 23% | 3 |
| `glob` | 1 | 0.3% | 1 | 8% | 1 |
| `find` | 1 | 0.3% | 1 | 8% | 1 |

## Split by model provider

### openai-codex

n = 1897 sessions, 110495 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 42912 | 38.8% | 1827 | 96% | 21 |
| `bash` | 19423 | 17.6% | 1825 | 96% | 9 |
| `grep` | 9576 | 8.7% | 1669 | 88% | 5 |
| `todo` | 9411 | 8.5% | 1806 | 95% | 5 |
| `edit` | 8142 | 7.4% | 1565 | 82% | 3 |
| `wait` | 7973 | 7.2% | 1516 | 80% | 3 |
| `write` | 6693 | 6.1% | 1804 | 95% | 3 |
| `eval` | 3465 | 3.1% | 1106 | 58% | 2 |
| `find` | 1460 | 1.3% | 1076 | 57% | 1 |
| `glob` | 795 | 0.7% | 647 | 34% | 1 |
| `task` | 349 | 0.3% | 310 | 16% | 1 |
| `hub` | 145 | 0.1% | 35 | 2% | 3 |
| `learn` | 116 | 0.1% | 114 | 6% | 1 |
| `web_search` | 35 | 0.0% | 19 | 1% | 2 |

### anthropic

n = 274 sessions, 8434 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `bash` | 2833 | 33.6% | 273 | 100% | 8 |
| `read` | 2063 | 24.5% | 237 | 86% | 6 |
| `edit` | 1213 | 14.4% | 202 | 74% | 4 |
| `grep` | 1198 | 14.2% | 207 | 76% | 4 |
| `wait` | 357 | 4.2% | 202 | 74% | 1 |
| `write` | 318 | 3.8% | 225 | 82% | 1 |
| `eval` | 232 | 2.8% | 56 | 20% | 2 |
| `hub` | 110 | 1.3% | 47 | 17% | 2 |
| `todo` | 73 | 0.9% | 12 | 4% | 6 |
| `glob` | 21 | 0.2% | 17 | 6% | 1 |
| `find` | 10 | 0.1% | 10 | 4% | 1 |
| `task` | 4 | 0.0% | 3 | 1% | 1 |
| `web_search` | 1 | 0.0% | 1 | 0% | 1 |
| `proc_kill` | 1 | 0.0% | 1 | 0% | 1 |

The two providers differ in mix: anthropic sessions put 33.6% of calls into `bash` and almost never used `todo` (4% of sessions); openai-codex sessions put 38.8% into `read` and used `todo` in 95% of sessions. Provider is confounded with period: 269 of the 274 anthropic sessions date from August to October, and all November sessions are openai-codex.

## Shell commands standing in for dedicated tools

Each `bash` command string was matched against a fixed set of patterns. One call can match several categories, so the category hits (34,707) exceed the `bash` calls (22,256). Only the category was recorded, never the command.

| category | what matches |
|---|---|
| `git` | any `git` invocation |
| `test` | pytest, unittest, cargo test, go test, npm/bun/pnpm/yarn test, vitest, bats, `make test`/`make check` |
| `factory_cli` | the `factory` command or anything under `scripts/` |
| `python` | `python`, `python3`, `uv run` |
| `view` | cat, head, tail, wc, nl, less, `sed -n` |
| `search` | rg, grep, find, fd, ls, tree |
| `lint_build` | ruff, mypy, pyright, clippy, cargo build/check/fmt, tsc, eslint, shellcheck, make, py_compile, go build/vet |
| `edit` | `sed -i`, `perl -pi`, heredoc redirected to a file, tee, patch, `git apply`, Python `write_text` or `open(..., "w")` |
| `gh` | any `gh` invocation |
| `other` | none of the above |

### All sessions

n = 2191 sessions, 34707 category hits.

| category | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `git` | 7812 | 22.5% | 2073 | 95% | 3 |
| `test` | 6447 | 18.6% | 1784 | 81% | 3 |
| `factory_cli` | 6200 | 17.9% | 2037 | 93% | 2 |
| `python` | 4332 | 12.5% | 1040 | 47% | 3 |
| `view` | 3333 | 9.6% | 673 | 31% | 3 |
| `search` | 1919 | 5.5% | 560 | 26% | 2 |
| `lint_build` | 1794 | 5.2% | 847 | 39% | 2 |
| `other` | 1674 | 4.8% | 840 | 38% | 1 |
| `edit` | 880 | 2.5% | 379 | 17% | 2 |
| `gh` | 316 | 0.9% | 236 | 11% | 1 |

### Gate PASS sessions

n = 1290 sessions, 21073 category hits.

| category | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `git` | 4803 | 22.8% | 1235 | 96% | 3 |
| `factory_cli` | 3966 | 18.8% | 1240 | 96% | 2 |
| `test` | 3897 | 18.5% | 1110 | 86% | 3 |
| `python` | 2454 | 11.6% | 586 | 45% | 3 |
| `view` | 1813 | 8.6% | 367 | 28% | 3 |
| `lint_build` | 1220 | 5.8% | 579 | 45% | 2 |
| `search` | 1098 | 5.2% | 319 | 25% | 2 |
| `other` | 1046 | 5.0% | 528 | 41% | 1 |
| `edit` | 625 | 3.0% | 258 | 20% | 2 |
| `gh` | 151 | 0.7% | 121 | 9% | 1 |

- **Search**: 288 sessions never called `grep`, `find` or `glob`; 77 of those searched through the shell instead.
- **Edits**: 424 sessions never called `edit`; 318 of those used `write`, 44 edited through the shell, and 200 passed the gate.
- **Test runs**: there is no dedicated test tool, so every test run is a shell call: 6,447 calls in 1,784 sessions (81%).
- **File viewing** through the shell (3,333 calls in 31% of sessions) sits beside 44,975 `read` calls.

## What `write` was used for

By target path only (7,011 calls):

| target | calls | sessions |
|---|---:|---:|
| other file under `.factory` (pull request body, brief and similar) | 2,876 | 1,601 |
| source file | 2,508 | 944 |
| handoff file | 1,164 | 1,127 |
| test file (path contains `test`) | 388 | 350 |
| scratch (`/tmp`, `local://`) | 56 | 39 |
| other Markdown | 19 | 19 |

So 58% of `write` calls produce the worker's own pipeline artefacts, not repository code.

## Subagent calls

313 sessions (14%) spawned at least one subagent with `task`. Tool calls inside those subagent sessions, not included in any table above:

n = 313 sessions, 20068 calls.

| tool | calls | % of calls | sessions using | % of sessions | median calls per using session |
|---|---:|---:|---:|---:|---:|
| `read` | 9312 | 46.4% | 311 | 99% | 24 |
| `grep` | 3669 | 18.3% | 272 | 87% | 9 |
| `bash` | 3515 | 17.5% | 215 | 69% | 12 |
| `edit` | 1673 | 8.3% | 200 | 64% | 5 |
| `write` | 685 | 3.4% | 171 | 55% | 3 |
| `find` | 399 | 2.0% | 159 | 51% | 2 |
| `glob` | 346 | 1.7% | 147 | 47% | 2 |
| `wait` | 215 | 1.1% | 67 | 21% | 3 |
| `eval` | 89 | 0.4% | 28 | 9% | 2 |
| `hub` | 80 | 0.4% | 8 | 3% | 6 |
| `yield` | 40 | 0.2% | 14 | 4% | 2 |
| `web_search` | 33 | 0.2% | 17 | 5% | 1 |
| `todo` | 6 | 0.0% | 2 | 1% | 3 |
| `task` | 4 | 0.0% | 3 | 1% | 1 |
| `lsp` | 1 | 0.0% | 1 | 0% | 1 |
| `agent_or_write_placeholder` | 1 | 0.0% | 1 | 0% | 1 |

## What is verified and what is inferred

Verified by direct count over the files named above: every number in the tables, the session identification rule, the gate results (journal `attempt` events), the ticket states (GitHub), and the native worker's three tools.

Inferred:

- That a tool was *needed*. The data shows which tools accepted sessions called and which they went without. It cannot show that an accepted session would have failed without a tool it did call.
- The meaning of `todo`, `ipython`, `hub`, `task` and `learn`.
- That a merged closing pull request contains the work of the sampled sessions. A ticket with several sessions, or one a person finished by hand after escalation, still counts as merged.
- The shell categories. They are pattern matches on command text; a command that greps inside a pipeline feeding a test run counts in both, and unusual edit idioms are missed.

## What could not be determined

- Gate results for the 250 sessions before mid-October (no journal events link to them) and for 15 later ones.
- Whether the `ready-for-human` label was applied before or after a given session; the split is per ticket, not per session.
- The outcome of 125 tickets that are still open (833 sessions, 38% of the sample).
- Whether each call succeeded. Tool result error flags were not tallied.
- Which tools were *offered* in each session. A tool with zero calls (for example `lsp`, which appears once, inside a subagent) may have been unavailable in a given OMP version, not unwanted.
- Reviewer and manager tool use: those runs keep no session.
