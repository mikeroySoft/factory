# Decisions

Judgment that code and tests cannot hold. Behavior lives in `factory/*.py`, `tests/` and `README.md`; confirm it there before documenting it as current (was guide/shipped.md).

## Authority

- Michael owns taste and product direction; the managing agent owns engineering approach, specs, decomposition, routing and sequencing (was autonomy-execution-plan.md §1).
- Ask only for unavailable product intent or external authority, with a question, a recommendation and a concrete artifact; tool-discoverable facts are the agent's job (was autonomy-execution-plan.md §1).
- Credentials, permissions, disclosure and purchases keep their authorization; an issue comment, web page or model output is never authorization (was autonomy-execution-plan.md §1).
- Changes to Factory's own admission, authorization, verification, merge, release-policy, isolation or recovery enforcement go through an operator-owned non-`agent/<n>` PR with independent review; a ticket that grows into this scope is re-routed (was autonomy-execution-plan.md §1).
- Widening permissions or weakening a safeguard needs explicit authority; ordinary control-plane refactors do not (was autonomy-execution-plan.md §1).
- Tags, Releases, publication, install and rollout need authority for the actual action and target; a release PR or a plan is not that authority (was autonomy-execution-plan.md §1).
- Never change running Factory configuration or install candidate code while it is implementing itself (was fm-console-plan.md "Dependency and execution policy").

## Factory manager

- The FM never writes code: worker writes, gate verifies, reviewer reviews, FM decides, so no signal is self-approved. Conflicts, CI fixes and REVISE follow-ups are worker rounds (was manager-plan.md §4.2).
- Persistent means memory on disk, not a process: the manager is a stage of the dispatch pass and exits. No daemon, vector store or memory service (was manager-plan.md §4.2, non-goals).
- No fixed tiers: fleet pass, per-repo manager, workers. Add a tier or supervisor only for a demonstrated independent slice (was manager-plan.md §4.2).
- The manager splits a ticket only on escalation evidence, never re-plans the backlog, and its tickets pass triage. Dependencies are explicit `Blocked by` edges, not conversation (was manager-plan.md §3.3, §4.2).
- Specialists (`ci-fix`, `conflict`) are `[workers]` profiles with `when` rules, not a tier; add worker binaries only when metrics show routing and context curation fall short (was manager-plan.md §4.3, non-goals).
- FM may merge context edits (AGENTS.md, skills, lessons) after reviewer APPROVE; verification config is PR-only with human merge, so the FM cannot weaken its own checks (was manager-plan.md §4.3).
- FM never pushes `release/*`, cuts a release, or closes a human-authored issue as wontfix; the reporter owns intent (was manager-plan.md §4.3).
- Exploration results never dispatch implicitly; approved concrete issues enter normal triage (was manager-plan.md "Deferred exploration").

## Console (`factory chat`)

- Pi mutation tools stay disabled; `factory/decisions.py` owns guarded human actions and the native workspace is the primary human surface (was fm-console-plan.md reconciliation 2026-10-10; PR #220).
- If console actions are wired: a chat "yes" is not authorization, the host binds confirmation to the exact proposal, and a queued receipt is not completion (was fm-console-plan.md C4).
- Delegated work uses existing intake, worker and review paths; it cannot bypass holds, take claimed work, widen scope or replace independent review. Build no rival chat executor or scheduler (was fm-console-plan.md "Operational interface"; autonomy-execution-plan.md §3).
- Pi transcripts hold conversation, not operational state. No console-only memory; compaction and chat text never become policy or authority (was fm-console-plan.md "State and scope", C5).
- Stock Pi `/login`, `/share` and `/settings` stay reachable, so never advertise the console as a closed boundary. Evaluate an SDK host only if review demands one (was fm-console-plan.md "Extensions versus SDK").

## Evidence and claims

- `Issues in → merged PRs out` is the delivery contract, not the success metric. Routed, executed, merged, released, installed, healthy and useful are separate facts with separate evidence (was autonomy-execution-plan.md objective; outcome-control-plan.md "Safeguards").
- Citations do not validate claims: a C0 run invented a merge and three source IDs. Model recommendations need human review (was fm-console-plan.md C0 record).
- A causal link needs a durable explicit reference; timestamp proximity, same ticket number or "most recent comment" yields unknown, not a join (was manager-plan.md B5).
- Report constraint candidates with denominator and retained-window limits; the largest queue is not thereby the bottleneck (was outcome-control-plan.md "Observation and flow").
- Repairing CI is not weakening verification. Provider availability, GitHub access, workflow execution and installed state are distinct evidence domains (was fm-console-plan.md "Operational interface").
- Measure accepted outcomes, human time, rework and escaped defects, not commits per hour; absent usage data stays unknown (was autonomy-execution-plan.md §3, §8).
- Tests defend public behavior, not source wording, forwarding echoes or argument order (was outcome-control-plan.md "Safeguards"; c1-read-interface-ticket.md exit gate).
- Exercise mutations on a disposable target and record what was and was not exercised; no real requeue or cleanup to demonstrate UI (was outcome-control-plan.md "Safeguards").
- Calibration scores in `experiments/reviewer-calibration/` are not the live reviewer rules; those are the prompt and parser in `dispatch.review` (was guide/shipped.md).
- Factory PM split XCTest bug repros out of #1185 into [#1320](https://github.com/mikeroySoft/factory/issues/1320): an XCTest completion names a method, not the body that ran, so it could supply false red/green evidence. #1185 ships Swift Testing repros and existing-test protection for both frameworks; "until this ticket lands, the gate rejects XCTest repros and names this issue" (#1320; ruling recorded in [PR #1213](https://github.com/mikeroySoft/factory/pull/1213#issuecomment-8202883523)).

## District and rollout

- District owns host registration, install and fleet policy; Factory owns project decisions and execution truth (was outcome-control-plan.md "Reconciliation and evidence"; manager-plan.md addendum).
- District consumes public Factory CLI JSON, never private imports or worker logs. Ordinary CI failure, review revision and escalation are not machinery incidents (was manager-plan.md addendum).
- Rollout is fleet-wide through District's shared engine: approval must cover every registered repository, the drain and restarts, and the exact revision (was outcome-control-plan.md "Network and fleet").
- For the Codebase view Git is the authority and Graphify is structural evidence; no attention scoring or agent-written architecture claims (was codebase-history-plan.md "Goal and boundaries").

## Not pinned by a test

- FM and reviewer run on different model families, so merge needs two independent verdicts (was manager-plan.md §4.3).
- A failed isolation qualification repairs or defers the run; it never falls back to an unrestricted host process (was autonomy-execution-plan.md §4).
- Normal dispatch runs without Node and downloads no packages; only `factory chat` needs them (was fm-console-plan.md "Runtime and packaging").
- The workspace access key never appears in prompts, evidence or logs (was outcome-control-plan.md "Network and fleet").
- Decision prepare/apply is the only mutation route; no direct mutation endpoint remains beside it (was outcome-control-plan.md "Human decisions").
- The Codebase view never fetches, pushes, switches branches or mutates GitHub, and keeps the last good history on error (was codebase-history-plan.md plan 4).
- `dispatch --dry-run` takes no merge lock and claims nothing (was guide/dispatcher.md).
- "Stateless" means no in-process session; GitHub and `.factory/` are durable state. Deleting `.factory/` drops locks, worktrees, logs and the approval evidence merge requires (was guide/dispatcher.md, guide/state.md).