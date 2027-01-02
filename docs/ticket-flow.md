# Ticket flow map

Every path a ticket can take through factory. The native dashboard Atlas
(`/?view=atlas`, [implementation](../factory/workspace-tools.js))
shows the pieces; this map shows the paths. Edge labels cite the implementing
symbol in `factory/`; the tables below are the full index and
`tests/test_ticket_flow_map.py` fails when they drift from the code in either
direction. Operator commands live in the [README](../README.md) and skills, not here.

## Legend

| Kind | Meaning | Drawn as |
|------|---------|----------|
| View | A stage of the pipeline | subgraph |
| State | A label or durable outcome a ticket or PR can be in | stadium `([state])` |
| Action | What factory does | rectangle `[action]` |
| Out | Leaves factory: human, reporter, external CI | hexagon `{{out}}` |
| Gap | Path in code but not what the label suggests, or a path people expect that code lacks | dashed edge `-.->` |

## Map

```mermaid
flowchart TB
  subgraph intake["View: Intake and triage"]
    NV(["needs-viability"])
    NT(["needs-triage"])
    NI(["needs-info"])
    INIT(["initiative"])
    VIA["manager viability verdict"]
    TRI["triage: deterministic pre-check, then model decision"]
  end

  subgraph build["View: Build"]
    RFA(["ready-for-agent"])
    CLAIM["claim, assign, worktree agent/N"]
    WR["worker round: worker then gate"]
    PUSH["push branch, open PR"]
    REV["independent review: APPROVE or REVISE"]
  end

  subgraph approve["View: Approval and merge"]
    MAPP["manager PR frontier"]
    FA(["factory-approved"])
    REF["refresh onto main: re-gate, re-review, re-approve"]
    MERGE["merge one PR per pass"]
    MERGED(["merged, issue closed by PR"])
  end

  subgraph recover["View: Recovery"]
    ESC["escalate with packet"]
    RFH(["ready-for-human"])
    MGR["manager decision"]
    WONT(["wontfix-proposal"])
  end

  REPORTER{{"Reporter answers"}}
  HUMAN{{"Human decides"}}
  CI{{"GitHub CI checks"}}
  UPSTREAM{{"Upstream main moved"}}
  EXTPR{{"Opted-in external PR"}}

  %% Intake and triage
  NV -->|"manage.viability_pass"| VIA
  VIA -->|"BUILD: manage.viability_pass"| NT
  VIA -->|"DEFER, opt-in label removed: manage.viability_pass"| HUMAN
  INIT -->|"refused at every stage: plan.is_initiative"| HUMAN
  NT -->|"triage.execute"| TRI
  TRI -->|"too short or no acceptance: triage.deterministic_needs_info"| NI
  TRI -->|"triage.apply_decision"| NI
  TRI -->|"triage.apply_decision"| RFA
  TRI -->|"triage.apply_decision"| RFH
  TRI -->|"unparseable twice, label kept: triage.execute"| NT
  TRI -->|"triage.apply_decision"| WONT
  NI -->|"question comment: triage.apply_decision"| REPORTER
  REPORTER -.->|"no watcher re-queues needs-info; a human relabels: decisions.apply"| NT

  %% Build
  RFA -->|"open, unassigned, no open blockers: dispatch.frontier"| CLAIM
  RFA -->|"its PR's red CI completed before the release: no escalation, waits for a worker: manage.frontier_pass"| CLAIM
  RFA -->|"its PR's CI red after the release, or idle stale_days counted from the release: manage.frontier_pass, manage.released_at"| ESC
  CLAIM -->|"dispatch.process_ticket"| WR
  WR -->|"gate FAIL or worker stuck, attempts left, report fed back: dispatch.process_ticket"| WR
  WR -->|"gate FAIL or stuck max_attempts, protected paths, or budget with unfinished handoff: dispatch.process_ticket"| ESC
  WR -->|"gate PASS, including expired clean finish: dispatch.worker_round"| PUSH
  PUSH -->|"nothing ahead of main or PR target mismatch: dispatch.push_and_pr"| ESC
  PUSH -->|"dispatch.review"| REV
  REV -->|"REVISE or pr-tier gate FAIL, review_rounds left: dispatch.process_ticket"| WR
  REV -->|"rounds exhausted, reject, protected paths, bounce gate FAIL or stuck, or budget without actionable findings: dispatch.process_ticket"| ESC
  REV -->|"APPROVE, evidence bound to head: dispatch.approve_pr"| FA
  REV -->|"APPROVE but head or human review changed: dispatch.process_ticket"| ESC
  REV -->|"APPROVE, manager.review = all: dispatch.approve_pr waits"| MAPP

  %% Approval and merge
  MAPP -->|"manager APPROVE: manage.frontier_pass"| FA
  MAPP -->|"CI fail, late feedback, stale, rounds exhausted, HUMAN: manage.frontier_pass"| ESC
  FA -->|"late feedback or stale past stale_days, any manager.review mode: manage.frontier_pass"| ESC
  MAPP -.->|"CI cancel still treated as fail before approval: manage.frontier_pass"| ESC
  PUSH -->|"agent/<n> push refused, remote moved since the lease was read or leased head absent from starting and final history while starting head remains an ancestor of final: dispatch.push_agent"| ESC
  CLAIM -->|"any other dispatcher exception after the claim, then re-raised: dispatch.process_ticket"| ESC
  MAPP -->|"FIX or CLOSE: manage.apply"| MGR
  FA -->|"dispatch.pr_checks"| CI
  CI -->|"pending: dispatch.merge_pass_locked waits"| FA
  CI -->|"fail or cancel after steps ran, approval removed: dispatch.merge_pass_locked"| ESC
  CI -->|"cancel before any runner: rerun once, wait: dispatch.triage_cancelled"| FA
  CI -->|"rerun still found no runner, approval kept: dispatch.runner_unavailable"| ESC
  CI -->|"pass, behind main, approval removed: dispatch.refresh_pr_branch"| REF
  REF -->|"gate pass, including one passing re-run: dispatch.approve_pr"| FA
  REF -->|"named conflict, open ticket, rounds left, no unauthorized protected path: claim released, ready-for-human removed, ready-for-agent added, worker rebases on agent/N: dispatch.refresh_pr_branch"| RFA
  REF -->|"gate fails twice, open ticket, gate rounds left, no unauthorized protected/add-only path: reports and diff assessment recorded, claim released to same worker profile on agent/N: dispatch.refresh_pr_branch"| RFA
  REF -->|"actionable REVISE or completed survivors, open ticket and review rounds left: dispatch._record_rework"| RFA
  REV -->|"expired clean finish, actionable findings, rounds left: durable charge and claim released: dispatch._record_rework"| RFA
  REV -->|"pr-tier mutation proof base moved: no worker or review round charged: dispatch.defer_mutation_proof"| RFA
  REF -->|"pr-tier mutation proof base moved: no worker or review round charged: dispatch.defer_mutation_proof"| RFA
  REF -->|"empty or failed conflict-path query, protected paths, exhausted rounds, closed ticket, reject, non-actionable REVISE, or head moved: dispatch.refresh_pr_branch"| ESC
  CI -->|"pass, missing SHA-bound approval evidence: dispatch.merge_pass_locked"| ESC
  CI -->|"pass, up to date, no human CHANGES_REQUESTED: dispatch.merge_pass_locked"| MERGE
  MERGE -->|"dispatch.cleanup_after_merge"| MERGED
  TRI -->|"bug filed by factory watch (journaled issue, fingerprint, runtime title), no model, fixed investigation brief: triage.triage_issue"| RFA
  RFA -->|"unclaimed watch issue, newest evidence 24 hours old, issue closed completed: watch.run_pass"| HUMAN
  NT -->|"untriaged watch issue, newest evidence 24 hours old, issue closed completed: watch.run_pass"| HUMAN

  %% Recovery
  RFA -->|"completed own-host claim expired, confirmed unused resume: dispatch.process_ticket keeps existing PR and worktree"| CLAIM
  RFA -->|"expired own-host claim without completion and open PR (including missing local receipt): dispatch.process_ticket"| ESC
  RFA -->|"invalid shared owner requeue decision before claim: dispatch.process_ticket preserves host claims"| ESC
  ESC -->|"ready-for-agent swapped for ready-for-human: dispatch.escalate"| RFH
  UPSTREAM -->|"new sync ticket on a staged agent/N candidate; never moves main: dispatch.sync_pass"| RFA
  EXTPR -->|"review attempts exhausted, new issue: dispatch.review_intake_pass"| RFH
  EXTPR -->|"agent/lessons-*, agent/curate-*, agent/revert-lessons-* (same repository) admitted without a label: dispatch.review_intake_pass"| EXTPR
  EXTPR -->|"gate PASS + APPROVE bound to head, CI green: learn.promote_pass"| MERGED
  RFH -->|"packet and manager rounds left: manage.escalation_pass"| MGR
  RFH -->|"terminal, routed request published: handoff.handoff_pass"| HUMAN
  MGR -->|"RETRY, REWRITE, or ROUTE: manage.apply"| RFA
  MGR -->|"AUTHORIZE adds add-only authority before requeue: manage.apply"| RFA
  MGR -->|"SPLIT, children opened, parent stays: manage.apply"| NT
  MGR -->|"FIX: worker round, gate, review: manage.apply"| FA
  MGR -->|"FIX pr-tier mutation proof base moved: no round charged: dispatch.defer_mutation_proof"| RFA
  MGR -->|"FIX fails gate, pr-tier gate, or review; kept head not the PR head plus the worker's own commits, or their lease push refused: manage.apply"| ESC
  WR -->|"hard wall-clock cap, worker or gate stopped: dispatch.process_ticket"| ESC
  REV -->|"hard wall-clock cap, pr-tier gate or review stopped: dispatch.process_ticket"| ESC
  MGR -->|"hard wall-clock cap during FIX: manage.apply_fix"| ESC
  MGR -->|"CLOSE with or without a PR on an original ticket: manage.apply"| WONT
  MGR -->|"CLOSE with or without a PR on a SPLIT child, issue closed not planned: manage.apply"| HUMAN
  MGR -->|"RESOLVE: evidence comment, issue closed completed: manage.apply"| HUMAN
  MGR -->|"HUMAN or manager failed, label kept: manage.escalation_pass"| HUMAN
  WONT -->|"a human decides: config.LABELS"| HUMAN
  HUMAN -->|"relabel, comment, close, approve: decisions.apply"| RFA

  classDef state fill:#e8f5e9,stroke:#2e7d32
  classDef out fill:#fff3e0,stroke:#e65100
  class NV,NT,NI,INIT,RFA,FA,MERGED,RFH,WONT state
  class REPORTER,HUMAN,CI,UPSTREAM,EXTPR out
```

## Bug reproduction

`bug-repro` supports Python (pytest/unittest), Rust, and SwiftPM: Swift Testing
`@Test` functions (including custom target paths, parameterized functions and
`@Suite` members) and XCTest `test…` methods.
The handoff's `Repro test:` names the test, such as
`HomeMedicineCardTests.hiddenAfter24h` or
`packages/BenitoKit::HomeMedicineCardTests.hiddenAfter24h`.
A Swift repro requires an attempt-tier test check declaring `swift_package = "packages/BenitoKit"`
(or `"."` for a root package). For a test below a nested manifest, any enclosing
package counts. With no matching declaration, the gate fails and
names the setting to add; unrelated checks need no declaration. The gate appends
the filter and reporting options to `run` without rewriting it. Swift selects by
execution at HEAD and uses only the selected check at the test commit. The gate
requires red at the test-introduction commit and green at HEAD. XCTest wrappers
must forward the filter, `--enable-code-coverage`, `--scratch-path`,
`--disable-swift-testing`, and `--parallel --verbose --xunit-output <path>` to
`swift test` for the declared package. Each run needs one `Module.Suite/method`
in SwiftPM's xUnit report, a matching stdout completion and exit status, and
fresh LLVM coverage of the declared body. Linux stdout can omit the module;
the xUnit report cannot. A skip or compile error does not count. This evidence
does not defend against deliberate in-process XCTest subversion inside the
declared test target. Swift Build
needs SwiftPM 6.3 or later for coverage; packages that emit multiple `.xctest`
bundles fail closed. Introduce the repro in a new file and leave it unchanged
after the test commit; put later tests in a separate file. Existing Swift test
files and SwiftPM manifests at or above them are immutable on bug tickets,
independently of the configured checks and SwiftPM.
Semantic shadowing from another file is outside this static guarantee and
tracked separately for runtime test inventory on Swift hosts. See
[the gate contract](../README.md).

## Owner requeues

The human `RFH` to `RFA` edge opens a ticket generation (`dispatch.observe_owner_requeue`,
projected by `factory/generation.py`), unless the ticket merged or the manager closed or
resolved it after its latest escalation. `dispatch.observe_owner_requeues` checks released
tickets before `dispatch.land_pass`, on a direct read under the merge and ticket locks.
It does nothing on a host that `land_host` excludes from landing. A failed read skips the
ticket; a failed receipt write stops the pass before landing.
The land, manager and ticket stages each check again at their first live read of the
ticket, before they read a round budget. Factory `RFA` edges journal their release first
and never open one. See
[Owner requeues and ticket generations](../README.md#owner-requeues-and-ticket-generations).

### Generation receipt

Each release is journaled once, as one `events.jsonl` row with these fields. All are always
present except the last two.

| Field | Value |
|-------|-------|
| `at` | UTC time the release was observed, `YYYY-MM-DDTHH:MM:SSZ`. |
| `event` | `"generation"`. |
| `kind` | `"generation"`, for every intent and source. Rows written before #671 lack it. |
| `ticket` | Issue number, integer. |
| `cause` | `"owner_requeue"`. |
| `generation` | Integer, the previous generation plus one; a ticket starts in generation 0. |
| `intent` | `"resume"` or `"fresh"`. A plain relabel is `"resume"`. |
| `source` | `"label"` for a plain relabel, `"requeue_agent"` for the guarded action. |
| `actor` | Login that applied the guarded action; null for a plain relabel. |
| `decision` | ID of the guarded action's decision; null for a plain relabel. |
| `escalation_at` | `at` of the released escalation; null when this host's journal has no unreleased, unsettled escalation for the ticket (a guarded requeue after a factory release or a manager CLOSE, for example), or its row has no `at`. |
| `execution_id` | ID of the lifecycle execution that observed the release. Omitted outside an execution, never null. |
| `dispatcher_run_id` | ID of the dispatcher pass; null when the execution is not part of one. Omitted together with `execution_id`. |

## Manager CLOSE and command failures

`manage.apply` treats `gh pr view agent/<ticket>` reporting "no pull requests
found", or returning a `CLOSED` PR, as no PR. It posts the manager's reason on the
issue, then adds `wontfix-proposal` to an original human issue (leaving it open)
or closes a factory-created SPLIT child as `not planned`. This applies equally
after `no_change`, `pr_unpublished`, or `gate_failed`; escalation shape does not
grant authority to close a human issue.

A `MERGED` PR or an open PR targeting a base other than the configured target
remains a mechanism failure, not the no-PR path (#534, rocm-cli #69 shape).
A merged change is already landed; CLOSE must not reinterpret it as rejected
work. A different-base PR is outside the configured target's authority. Neither
case posts the CLOSE comment, closes the PR/issue, or adds `wontfix-proposal`;
the recorded decision is left for a human, never automatically replayed.
The escalation path records `github_command_failed`; the PR frontier retains
its existing `pr_frontier_failed` reason.

Manager lifecycle exits with `reason=github_command_failed` include an `error`
field: the failing command's stderr, token-redacted before retaining its last
2,000 characters, using the same `dispatch.stderr_tail` policy as command logs.
Without stderr (including validation and OS errors), the redacted exception
text is retained instead. Expected missing-PR errors consumed by a successful
CLOSE do not add an error to the exit.

## Gaps

- **CI `cancel` is `fail` before approval.** Since #164 the merge stage reruns a
  check cancelled before any runner picked it up (`dispatch.triage_cancelled`), but
  `manage.frontier_pass` still buckets `cancel` with `fail`, so an infrastructure
  cancel on an unapproved PR escalates as "CI failed".
- **`needs-info` has no re-entry.** Nothing watches for the reporter's answer; a human
  puts `needs-triage` back (`decisions.apply` or GitHub).
- **Data-driven labels.** Rows marked `*` below edit labels chosen at runtime:
  the triage decision, manager ROUTE, the viability opt-in label, the human
  decision, the `chore` PR label `learn.chore_pr` passes, and opt-in `host:<name>` claims.

## Label transitions

One row per function that edits labels (`--add-label`, `--remove-label`, or
`--label` on `gh ... create`). `*` is a label chosen at runtime.

The `dispatch/resolve_escalation` row is the #488 precursor contract: `/` marks
a transition indexed now and checked against its implementation once #488 lands.

| Code | Removes | Adds | Path |
|------|---------|------|------|
| `decisions._approve` | — | `factory-approved` | Human approve step; withdrawn again if the PR changed while labelling |
| `decisions._plan_request` | `*` | `*` | Human action; labels limited to `decisions.ACT_LABELS`, `factory-approved` routed to `decisions._approve` |
| `decisions._resume_unlabel` | `ready-for-agent` | — | When resuming an issue while lifting its PR hold, remove the label so re-adding it emits a fresh labeled event before the hold is lifted |
| `decisions._withdraw_approval` | `factory-approved` | — | Human approve step found the PR changed |
| `dispatch.acquire_host_claim` | — | `*` | Add this host's `host:<name>` label before the comment election |
| `dispatch.approve_pr` | `factory-approved` | `factory-approved` | Approve; withdraw again if the PR changed while labelling |
| `dispatch.delete_host_claim` | `*` | `*` | Remove the host label before deleting its last claim; restore it if comment deletion fails and the claim remains |
| `dispatch._record_rework` | `ready-for-human` | `ready-for-agent` | Deferred actionable findings: durable round charged, packet retained, owner queue cleared and assignee removed for the next pass |
| `dispatch.defer_mutation_proof` | `ready-for-human` | `ready-for-agent` | Mutation-proof base moved during review, refresh or manager FIX: claim released and requeued for the next pass without charging worker or review budget |
| `dispatch.escalate` | `ready-for-agent` | `ready-for-human` | Every escalation |
| `dispatch.merge_pass_locked` | `factory-approved` | — | CI fail, or cancel after steps ran; missing approval evidence; journaled REQUEST_CHANGES or REVISE |
| `dispatch.push_and_pr` | — | `*` | Caller's PR label; ticket PRs pass none |
| `dispatch.refresh_pr_branch` | `factory-approved`, `ready-for-human` | `ready-for-agent` | Behind main: approval withdrawn before refresh; eligible conflict and repeated-gate requeues restore agent flow |
| `dispatch/resolve_escalation` | `ready-for-human` | — | Successful autonomous recovery clears the escalation and posts its resolution; no second label edit when the caller already cleared it |
| `dispatch.review_intake_pass` | — | `ready-for-human` | New issue for an unresolved opted-in PR review |
| `dispatch.sync_issue` | — | `ready-for-agent` | New sync ticket for new upstream commits; its `agent/N` candidate carries the merge and gate evidence |
| `learn.promote` | — | `factory-approved` | `factory learn` PR (lessons, curate, revert-lessons) with head-bound gate PASS, reviewer APPROVE and green CI, then squash merge (`learn.promote_pass` runs it per PR); lessons/curate merges open a `promotion-open` that `learn.decide_promotions` keeps or reverts |
| `manage.apply` | `ready-for-human`, `*` | `factory-add-only-override`, `ready-for-agent`, `needs-triage`, `wontfix-proposal`, `*` | AUTHORIZE grants add-only authority and requeues; RETRY/REWRITE/ROUTE return to agent; SPLIT children; CLOSE; RESOLVE closes completed; ROUTE labels |
| `manage.viability_pass` | `*` | `needs-triage` | Opt-in label removed; BUILD queues triage |
| `triage.apply_decision` | `needs-triage` | `*` | `*` is the decision: `ready-for-agent`, `needs-info`, `ready-for-human`, or `wontfix-proposal` |
| `watch.run_pass` | — | `*` | New `bug` + `needs-triage` issue per runtime-failure fingerprint (`watch.LABELS`) |

## Escalate reasons

Every reason string passed to `dispatch.escalate`, the
`withdraw` helper in `dispatch.refresh_pr_branch`, or recorded as an `escalate`
event. `{}` is a runtime value.

High-risk review passes through a dynamic diagnostic when the recorded attempt
lacks `worker_model`. Ticket, refresh and manager FIX paths machine-escalate with
`missing_worker_provenance` before reviewer launch; configure an explicit worker
model and run a new worker attempt.

| Code | Reason | Edge |
|------|--------|------|
| `dispatch.escalate` | ``worker killed by {} (budget_exceeded, effective budget {} min) before gate; last gate passed; worktree kept at {}`` | Budget-killed worker after the current generation's last passing gate → escalate (`budget`, not `gate_failed`) |
| `dispatch.observe_owner_requeue` | ``shared requeue decision unavailable: {}; refusing to resume`` | Shared owner intent could not be read or validated → escalate before starting work; preserve unreadable host claims |
| `dispatch.process_ticket` | ``shared requeue decision unavailable: {}; refusing to resume`` | Invalid trusted owner decision in shared budget history → escalate before claiming; preserve host claims |
| `dispatch.process_ticket` | ``{}; worktree kept at {}`` | worker round or review bounce → escalate (`scope_conflict`: the native worker's own `blocked` reason, `worker blocked: …`; no gate, retry, push or PR; `factory watch` never files it) |
| `dispatch.process_ticket` | ``worker edited protected paths`` | worker round → escalate |
| `dispatch.process_ticket` | ``worker removed or changed existing tests`` | worker round → escalate (add-only or protected-tests check; the escalation detail names the check and clearing label) |
| `dispatch.process_ticket` | ``wall-clock budget ({} min) exceeded`` | worker round → escalate (`budget`; the minutes are the effective budget: floor plus measured gate and review time) |
| `dispatch.process_ticket` | ``hard wall-clock cap ({} min) exceeded; worktree kept at {}`` | worker round or review → escalate (`budget`; `budget_cap_min` over all passes of the generation ran out, and a running worker, gate or review was stopped) |
| `dispatch.process_ticket` | ``gate failed {} times; worktree kept at {}`` | worker round → escalate |
| `dispatch.process_ticket` | ``idle_timeout fired (worker stuck) on attempt {}; worktree kept at {}`` | worker round → escalate |
| `dispatch.process_ticket` | ``agent/{}: worker committed nothing over {}; read the handoff`` | push → escalate (`no_change`, only when the handoff exists; `factory watch` never files it) |
| `dispatch.process_ticket` | ``agent/{}: PR not published (no commits over main and no handoff, or existing PR targets a base other than {}); inspect dispatcher log`` | push → escalate |
| `dispatch.process_ticket` | ``wall-clock budget ({} min) exceeded before bounce {}`` | review → escalate |
| `dispatch.process_ticket` | ``gate failed after review bounce {}; worktree kept at {}`` | review → escalate |
| `dispatch.process_ticket` | ``idle_timeout fired (worker stuck) after review bounce {}; worktree kept at {}`` | review → escalate |
| `dispatch.process_ticket` | ``REVISE verdict after {} review round(s)`` | review → escalate |
| `dispatch.process_ticket` | ``reviewer unavailable after retries`` | review tooling retries exhausted → escalate (`reviewer_unavailable`) |
| `dispatch.process_ticket` | ``pr checks failed`` | review → escalate |
| `dispatch.process_ticket` | ``PR gate blocked by protected paths`` | PR-tier protected failure → escalate immediately |
| `dispatch.process_ticket` | ``High-risk machine checks disagreed on two successive heads`` | Non-actionable disagreement → one worker rework; next-head non-actionable disagreement → escalate (`risk_disagreement`) |
| `dispatch.process_ticket` | ``approval evidence, head, or human review state changed before approval`` | review → escalate |
| `dispatch.process_ticket` | ``dispatcher error: {}; worktree kept at {}`` | any post-claim exception → escalate (`dispatcher_error`), then re-raised; a `LeaseRefused` from `dispatch.push_agent` escalates as `lease_refused` with its own message |
| `dispatch.process_ticket` | ``own-host claim expired during an unfinished attempt with an open PR; worktree kept at {}; local HEAD {}; remote agent/{} {}; resume agent/{} after merging {}`` | Elected own-host attempt interrupted before completion, including missing local receipts → escalate (`dispatcher_error`) with a nonce-bearing requeue comment; keep PR/worktree and report retained local history (unpushed SHAs when readable, unavailable otherwise) |
| `dispatch.merge_pass_locked` | ``PR #{}: CI failed ({}); `{}` label removed`` | CI fail → escalate |
| `dispatch.runner_unavailable` | ``PR #{}: CI runner unavailable ({}) in run {}; `{}` kept`` | CI no runner after rerun → escalate |
| `dispatch.merge_pass_locked` | ``PR #{}: missing approval evidence bound to {}; `{}` label removed`` | CI pass, missing evidence → escalate |
| `dispatch.merge_pass_locked` | ``PR #{}: journaled {} at {}; `{}` label removed`` | Journaled REQUEST_CHANGES or REVISE at the listed head (including COMMENT-posted reviews) → escalate (`review_revise`); `factory-approved` removed |
| `dispatch.refresh_pr_branch` | ``PR #{}: could not remove stale `{}` approval`` | refresh → escalate |
| `dispatch.refresh_pr_branch` | ``PR #{}: {}; `{}` label removed`` | refresh → escalate (wraps the reasons below) |
| `dispatch.refresh_pr_branch` | ``kept worktree head {} differs from remote head {}`` | refresh → escalate |
| `dispatch.refresh_pr_branch` | ``{} onto moved main failed: could not list unmerged paths (git diff exit {}); worktree {}`` | Failed conflict-path query → escalate (`refresh_conflict`), pre-abort command diagnostics and Git status in the packet |
| `dispatch.refresh_pr_branch` | ``{} onto moved main failed: no unmerged paths reported (git diff exit 0); worktree {}`` | Empty conflict-path query, including rerere auto-staging → escalate (`refresh_conflict`) rather than issue an unnamed-conflict brief |
| `dispatch.refresh_pr_branch` | ``{} onto moved main conflicts (protected paths without `{}`); worktree {}`` | refresh → escalate immediately, conflict file list in the packet |
| `dispatch.refresh_pr_branch` | ``{} onto moved main conflicts (after {} conflict-resolution round(s)); worktree {}`` | refresh → escalate once `review_rounds` conflict requeues are used up, conflict file list in the packet |
| `dispatch.refresh_pr_branch` | ``{} onto moved main conflicts (ticket is not open); worktree {}`` | refresh → escalate (ticket is no longer open) |
| `dispatch.refresh_pr_branch` | ``nothing ahead of {} after {}; refusing to push`` | refresh → escalate |
| `dispatch.refresh_pr_branch` | ``gate failed after {} onto moved main`` | refresh → escalate when the first gate's head or worktree evidence is invalid |
| `dispatch.refresh_pr_branch` | ``gate failed after {} onto moved main (protected or add-only paths without authority)`` | refresh → escalate immediately without a re-run when the first report is an unauthorized protected/add-only failure |
| `dispatch.refresh_pr_branch` | ``gate re-run changed the refreshed head or worktree`` | refresh → escalate when retry evidence is not for the same clean head |
| `dispatch.refresh_pr_branch` | ``gate failed twice after {} onto moved main (after {} gate-resolution round(s)); worktree {}`` | refresh → escalate after `review_rounds` gate requeues; packet contains both reports and diff assessment |
| `dispatch.refresh_pr_branch` | ``gate failed twice after {} onto moved main (ticket is not open); worktree {}`` | refresh → escalate instead of requeueing a closed ticket; packet contains both reports and diff assessment |
| `dispatch.refresh_pr_branch` | ``remote head changed while refreshed evidence was being produced`` | refresh → escalate |
| `dispatch.refresh_pr_branch` | ``fresh review requested changes after {} onto moved main`` | refresh → escalate |
| `dispatch.refresh_pr_branch` | ``PR gate blocked by protected paths`` | Refreshed PR-tier protected failure → escalate immediately |
| `dispatch.refresh_pr_branch` | ``review rejected the refreshed head`` | Refreshed genuine reviewer rejection → escalate |
| `dispatch.refresh_pr_branch` | ``review round budget exhausted after refresh`` | Actionable refreshed findings cannot consume another review round, or ticket is no longer open → escalate |
| `dispatch.refresh_pr_branch` | ``reviewer unavailable after {} onto moved main`` | refreshed review tooling retries exhausted → escalate (`reviewer_unavailable`) |
| `dispatch.refresh_pr_branch` | ``approval evidence, head, or human review state changed before refreshed approval`` | refresh → escalate |
| `dispatch.review_intake_pass` | ``PR #{}: unresolved after {} automated review attempt(s)`` | external PR → ready-for-human |
| `manage.frontier_pass` | ``PR #{}: CI failed ({})`` | manager PR frontier → escalate |
| `manage.frontier_pass` | ``PR #{}: {} unresolved feedback item(s) on head {}`` | manager PR frontier → escalate |
| `manage.frontier_pass` | ``PR #{}: no activity for {} days (stale_days = {})`` | manager PR frontier → escalate |
| `manage.frontier_pass` | ``PR #{}: manager rounds exhausted before approval`` | manager PR frontier → escalate |
| `manage.frontier_pass` | ``PR #{}: approval evidence, head, or human review state changed before manager approval`` | manager PR frontier → escalate |
| `manage.frontier_pass` | ``PR #{}: manager requires a human: {}`` | manager PR frontier → escalate |
| `manage.apply_fix` | ``hard wall-clock cap ({} min) exceeded during manager FIX`` | manager FIX → escalate (`budget`) |
| `manage.apply` | ``gate failed after manager FIX`` | manager FIX → escalate |
| `manage.apply` | ``{}; worktree kept at {}`` | manager FIX → escalate (`scope_conflict`: the native worker's own `blocked` reason, `worker blocked: …`; no gate, push or review) |
| `manage.apply` | ``review requested changes after manager FIX`` | manager FIX → escalate |
| `manage.apply` | ``reviewer unavailable after manager FIX`` | manager FIX review tooling retries exhausted → escalate (`reviewer_unavailable`) |
| `manage.apply` | ``pr checks failed`` | manager FIX → escalate |
| `manage.apply` | ``approval evidence, head, or human review state changed before manager FIX approval`` | manager FIX → escalate |
| `manage.apply` | ``FIX worktree head {} is not the PR head {} plus the worker's own commits; worktree kept at {}`` | manager FIX → escalate (`refresh_head`) |
| `manage.apply` | ``FIX could not push the worker's own commits: origin/agent/{} moved since {}; worktree kept at {}`` | manager FIX → escalate (`lease_refused`) |
| `manage.escalation_pass` | ``manager_failed`` | manager decision → human |

### Reused-worktree refusals

`dispatch.ensure_worktree` raises `dispatch.WorktreeRefused` before any worker
or gate runs. The reason is passed unchanged to `dispatch.escalate`:

- `uncommitted changes; agent/{}: kept HEAD {}, origin/agent/{} {}; worktree kept at {}`
- `diverged history; agent/{}: kept HEAD {}, origin/agent/{} {}; worktree kept at {}`

`dispatch.process_ticket` records these as `lease_refused`.
`dispatch.refresh_pr_branch` removes `factory-approved` and records them as
`refresh_head`. Both paths retain the worktree and name both SHAs (or `(none)`
for an unpublished remote branch); neither discards changes or recuts the branch.
