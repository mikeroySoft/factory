# Eval promotion contract (#126)

Any claim that a prompt, skill, rubric, model, effort or gate-check change improves a stage follows these rules. `factory learn --promotion claim.json` records the claim; `factory/promotion.py` owns claim validation and the keep/revert decision.

## Lockbox

- The lockbox is sealed and scored rarely, before a promotion claim. Never use it to choose the climb; its cases never leave it.
- Keep decisions and published scores come from the lockbox or fresh tickets only: re-scoring one test set every round overfits.

## Grader hygiene, before climbing

- Grade the same output twice to check grader stability.
- Plumbing failures (non-zero exits, timeouts, missing evidence) are re-run, not scored.
- If the baseline is near-saturated on train, do not climb.

## Climb loop

- Only the meta loop (`factory learn` CURATE) changes the harness, and a human merges it. The worker, attempt gate, reviewer and merge stage never do.
- On stall, bucket the root cause (ambiguous task, bad grader, harness, real miss) before another round.
- Lessons are generalized rules only. Never paste raw failing transcripts into prompts.
- Climb cost or latency only after quality holds, at quality parity.

Worker regression claims set `objective: "regression"` and use the same
train/lockbox split and repeat-noise calculation. They keep parity or a drop
within the larger per-arm noise margin; a drop beyond noise in either split
reverts. This is distinct from an improvement claim, which still requires a
train gain beyond noise and a positive held-out delta.

## Frozen worker suite

`factory/eval-suite.json` version 1 pins 20 merged Factory and rocm-cli tickets,
including the real tickets behind reviewer-calibration plus recent merged work.
Each case carries the repository, issue snapshot, exact pre-work base, accepted
merge, gate checks, acceptance criteria, and train/lockbox membership. Later
versions may add cases; a lockbox case never leaves lockbox.

`factory eval --profile NAME --dry-run` lists all cases and the `[eval]`
case/token/wall budget. A real run uses `MIN_REPEATS`, the selected worker
profile, each target repository's normal gate and reviewer, and the sandboxed
no-GitHub/no-push replay path shared with `factory learn`. Current worker
context is committed before replay, except that Factory cases retain their
pinned `AGENTS.md` because their historical gate validates that file's feature
map. The run journals one `eval` row per case/repeat and one `eval-summary`
containing split means, population-stdev noise, usage, wall time, candidate
head, worker-context fingerprint, and any Prime `scope: global` entries read at
run start. An accepted-main run establishes the baseline. Rejected or unmerged
candidate runs never replace it, and any `revert` summary permanently rejects
that candidate head.

Budget exhaustion or unavailable replay evidence journals `not_tested` and
does not escalate. `[eval] schedule = true` opts the repository into exact-head
merge claims for `.factory.toml`, `.factory-lessons.md`, `AGENTS.md`,
`CLAUDE.md`, the worker setup modules and prompt template, and `SKILL.md` files.
Missing evidence reports the exact `factory eval` command instead of launching
the suite synchronously in the dispatcher. The same setting installs a
persistent weekly `factory eval --scheduled` timer; a scheduled drop beyond
noise is journaled with `flagged: true`.

## Gate

The deterministic gate remains the hard product verifier. Eval promotion never weakens the gate, independent review or merge policy, and never auto-promotes settings to production.