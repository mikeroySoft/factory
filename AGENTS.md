# AGENTS.md

Factory is a label-driven ticket pipeline for GitHub repos. Commands, configuration,
and contracts live in [README.md](README.md); setup, ticket writing, and escalation
diagnosis live in [skills/factory/SKILL.md](skills/factory/SKILL.md). Read those
rather than copying them here. The native Atlas (`factory/workspace-tools.js`,
dashboard `/?view=atlas`) draws the pipeline; Codebase links extracted relationships.

**Evidence of done:** the dispatcher runs the gate itself after every worker attempt
and before review; that run is the evidence, not a worker's claim to have run
anything (`experiments/verification-claims/REPORT.md`).
Native-host acceptance: record revision-bound proof in the handoff as described
in README.md's **Review** step; the dispatcher posts it to the PR and review packet.

## Feature map

Gate checks come from `.factory.toml`: `test` runs `unittest discover -s tests`, so
it exercises every test listed below. The built-in `conflict-markers`,
`protected-paths` and `leak-scan` (default pattern) checks run on every diff.
`tests/test_agents_map.py` fails when a `factory/` module is missing from this
map or a path in it does not exist; update the map in the same change.

| Feature | Entry files | Tests | Gate checks |
|---|---|---|---|
| Mechanical gate repair and agent merge signing | `factory/config.py`, `factory/dispatch.py`, `factory/manage.py`, `factory/learn.py`, `factory/templates/factory.toml` | `tests/test_gate_fixups.py`, `tests/test_agent_merge_signoff.py` | `test` |
| CLI and package | `factory/cli.py`, `factory/__main__.py`, `factory/__init__.py` | `tests/test_runtime.py`, `tests/test_chat.py`, `tests/test_factory.py` | `test` |
| Test venv interpreter isolation | `tests/venv_helpers.py` | `tests/test_venv.py`, `tests/test_factory.py`, `tests/test_checkout_alias.py`, `tests/test_dispatch_lifecycle.py` | `test` |
| Host-claims capability probe | `factory/claims.py` | `tests/test_claims.py` | `test` |
| Dispatch host/login and GitHub budget preflight | `factory/claims.py`, `factory/dispatch.py`, `factory/onboard.py` | `tests/test_host_setup.py`, `tests/test_dispatch_preflight.py` | `test` |
| Configuration | `factory/config.py`, `factory/templates/factory.toml` | `tests/test_factory.py`, `tests/test_settings.py`, `tests/test_dashboard_port.py`, `tests/test_add_only_override.py`, `tests/test_llm_usage_local.py`, `tests/test_host_config.py`, `tests/test_host_mutation_duration.py`, `tests/test_engine_yield.py`, `tests/test_triage_requests.py` | `test` |
| Host mutation admission | `factory/config.py`, `factory/gate.py` | `tests/test_host_mutation_slots.py`, `tests/test_mutation_slot_ownership.py` | `test` |
| Mutation test-process signal classification | `scripts/mutation.py` | `tests/test_mutation_signals.py`, `tests/test_mutation_proof.py` | `test` |
| Darwin ABI health diagnostics | `factory/darwin_observer.py`, `factory/onboard.py`, `factory/watch.py` | `tests/test_darwin_abi_health.py` | `test` |
| Onboarding (`init`, `doctor`, `install`) | `factory/onboard.py`, `factory/templates/ci.yml` | `tests/test_factory.py`, `tests/test_onboard.py`, `tests/test_checkout_alias.py`, `tests/test_dashboard_port.py`, `tests/test_dashboard_port_bind.py`, `tests/test_dashboard_port_darwin.py`, `tests/test_plan.py`, `tests/test_factory_dir_safety.py`, `tests/test_learn.py`, `tests/test_host_config.py`, `tests/test_host_claim_mutations.py` | `test` |
| Scheduled-pass drain admission | `factory/drain.py`, `factory/cli.py`, `factory/onboard.py`, `factory/watch.py` | `tests/test_drain.py` | `test` |
| Triage | `factory/triage.py` | `tests/test_factory.py`, `tests/test_llm_usage.py`, `tests/test_idle_lifecycle.py`, `tests/test_triage.py`, `tests/test_triage_stalled.py`, `tests/test_watch_lifecycle.py`, `tests/test_llm_usage_local.py`, `tests/test_host_claims.py`, `tests/test_host_claim_boundaries.py`, `tests/test_triage_requests.py` | `test` |
| Held PR approval | `factory/dispatch.py` | `tests/test_held_approval.py` | `test` |
| Merge and triage queue listing limits | `factory/dispatch.py`, `factory/triage.py` | `tests/test_listing_limits.py` | `test` |
| Within-pass ticket refill | `factory/dispatch.py` | `tests/test_pass_refill.py`, `tests/test_concurrent_pass.py`, `tests/test_frontier_snapshot.py`, `tests/test_schedule.py` | `test` |
| Dispatcher and worker brief | `factory/dispatch.py`, `factory/brief.py`, `factory/templates/agent_task.md` | `tests/test_factory.py`, `tests/test_dispatch_lifecycle.py`, `tests/test_worktree_resume.py`, `tests/test_budget_escalation.py`, `tests/test_actionable_rework.py`, `tests/test_dispatch_identity.py`, `tests/test_worker_plan.py`, `tests/test_wait_decisions.py`, `tests/test_idle_lifecycle.py`, `tests/test_frontier.py`, `tests/test_frontier_snapshot.py`, `tests/test_add_only_override.py`, `tests/test_refresh_conflict.py`, `tests/test_review_isolation.py`, `tests/test_review_merge_base.py`, `tests/test_review_mutation_boundaries.py`, `tests/test_review_citation_edges.py`, `tests/test_review_diff_format.py`, `tests/test_review_submodule_format.py`, `tests/test_claim_failure.py`, `tests/test_llm_usage_local.py`, `tests/test_host_claims.py`, `tests/test_host_claim_revisions.py`, `tests/test_host_claim_transitions.py`, `tests/test_host_claim_context.py`, `tests/test_host_claim_cleanup.py`, `tests/test_host_claim_boundaries.py`, `tests/test_host_claim_recovery.py`, `tests/test_host_claim_interruption.py`, `tests/test_host_claim_mutations.py`, `tests/test_host_claim_rework.py`, `tests/test_host_claim_mutant_gaps.py`, `tests/test_concurrent_pass.py`, `tests/test_engine_yield.py`, `tests/test_native_proof.py`, `tests/test_cleanup_lock_identity.py` | `test` |
| Large reviewer payload transport | `factory/dispatch.py` | `tests/test_review_payload.py`, `tests/test_review_transport_boundaries.py` | `test` |
| Dispatcher resume queue safety | `factory/dispatch.py` | `tests/test_dispatch_resume_safety.py` | `test` |
| Required CI merge eligibility | `factory/dispatch.py`, `factory/learn.py` | `tests/test_readiness.py`, `tests/test_learn.py` | `test` |
| Host-scoped landing | `factory/config.py`, `factory/dispatch.py`, `factory/onboard.py` | `tests/test_land_host.py` | `test` |
| Independent landing timer | `factory/dispatch.py`, `factory/onboard.py` | `tests/test_land_timer.py` | `test` |
| Host-scoped release, review-intake, manager and learn | `factory/config.py`, `factory/dispatch.py`, `factory/manage.py`, `factory/learn.py`, `factory/onboard.py` | `tests/test_release_host.py` | `test` |
| PR risk tiers | `factory/risk.py`, `factory/mutation_scope.py`, `scripts/mutation.py` | `tests/test_risk_tiers.py`, `tests/test_risk_merge.py`, `tests/test_risk_stats.py`, `tests/test_mutation_scratch.py`, `tests/test_mutation_budget.py`, `tests/test_review_risk_merge_base.py`, `tests/test_review_mutation_boundaries.py`, `tests/test_mutation_equivalents.py`, `tests/test_mutation_relocation.py`, `tests/test_mutation_identity.py`, `tests/test_mutation_proof.py`, `tests/test_mutation_proof_caller.py`, `tests/test_mutation_caller_witness.py`, `tests/test_mutation_scope.py`, `tests/test_mutation_proof_config.py`, `tests/test_mutation_input_integrity.py`, `tests/test_mutation_nonhead_inputs.py`, `tests/test_mutation_gate_helper_caller.py`, `tests/test_mutation_duration.py`, `tests/test_mutation_duration_caller.py`, `tests/test_mutation_annotations.py` | `test` |
| High-risk worker provenance | `factory/config.py`, `factory/dispatch.py`, `factory/manage.py` | `tests/test_risk_merge.py`, `tests/test_worker_provenance_callers.py` | `test` |
| Mutation-proof gate integrity | `factory/mutation_scope.py`, `factory/gate.py`, `scripts/mutation.py`, `factory/dispatch.py`, `factory/manage.py` | `tests/test_mutation_integrity_scope.py`, `tests/test_mutation_integrity_gate.py`, `tests/test_mutation_integrity_dispatch.py`, `tests/test_mutation_integrity_revision_gate.py`, `tests/test_mutation_integrity_revision_dispatch.py`, `tests/test_mutation_hot.py` | `test` |
| Quality gate | `factory/gate.py` | `tests/test_factory.py`, `tests/test_gate.py`, `tests/test_bug_gate.py`, `tests/test_gate_resources.py`, `tests/test_fixture_isolation.py`, `tests/test_add_only_override.py`, `tests/test_add_only_allow.py`, `tests/test_protected_transition.py`, `tests/test_mutation_deadline.py`, `tests/test_tempdir_hygiene.py`, `tests/test_mutation_relocation.py`, `tests/test_mutation_identity.py` | `test`; implements `conflict-markers`, `mutation-equivalents`, `protected-paths` (with `[gate].add_only_paths`, blob-pinned `--add-only-allow`, and the single product-known reviewed `--protected-transition`), `protected-tests`, `bug-repro`, `leak-scan` |
| Runner storage and temp-root ownership | `factory/runner.py`, `factory/dispatch.py`, `factory/gate.py` | `tests/test_runner_runtime.py`, `tests/test_tempdir_hygiene.py` | `test` |
| Dispatcher exit safety and child outcomes | `factory/dispatch.py`, `factory/lifecycle.py`, `factory/gate.py`, `factory/triage.py` | `tests/test_dispatch_exit_safety.py`, `tests/test_child_exit.py` | `test` |
| Post-ship monitor (`watch`) | `factory/watch.py` | `tests/test_watch.py`, `tests/test_watch_lifecycle.py`, `tests/test_watch_routing.py`, `tests/test_triage_stalled.py`, `tests/test_factory.py`, `tests/test_learning_progress.py` | `test` |
| Manager and human handoffs | `factory/manage.py`, `factory/handoff.py` | `tests/test_viability.py`, `tests/test_handoff.py`, `tests/test_handoff_missing_pr.py`, `tests/test_manager_binding.py`, `tests/test_manager_resolve.py`, `tests/test_manager_close_journal.py`, `tests/test_frontier.py`, `tests/test_add_only_override.py`, `tests/test_refresh_conflict.py`, `tests/test_host_claim_transitions.py`, `tests/test_host_claim_boundaries.py`, `tests/test_host_claim_mutations.py` | `test` |
| Bot decision-owner roles | `factory/config.py`, `factory/plan.py`, `factory/handoff.py` | `tests/test_owner_roles.py`, `tests/test_handoff.py`, `tests/test_decision_owner.py`, `tests/test_plan.py` | `test` |
| Ticket generations (owner requeue) | `factory/generation.py`, `factory/dispatch.py`, `factory/manage.py`, `factory/handoff.py`, `factory/actions.py` | `tests/test_generation.py`, `tests/test_frontier.py`, `tests/test_refresh_conflict.py`, `tests/test_handoff.py`, `tests/test_actions.py`, `tests/test_requeue_host_pin.py` | `test` |
| Worker spec, health and infra outcomes | `factory/config.py`, `factory/dispatch.py`, `factory/manage.py`, `factory/settings.py`, `factory/learn.py` | `tests/test_worker_health.py`, `tests/test_settings.py`, `tests/test_factory.py`, `tests/test_wait_decisions.py` | `test` |
| Pinned worker model identity and post-FIX outcomes | `factory/config.py`, `factory/onboard.py`, `factory/dispatch.py`, `factory/manage.py`, `factory/stats.py` | `tests/test_worker_models.py`, `tests/test_post_fix_models.py`, `tests/test_manager_fix_outcomes.py`, `tests/test_post_fix_boundaries.py`, `tests/test_worker_model_boundaries.py`, `tests/test_post_fix_survivors.py` | `test` |
| Accepted-priority scheduling | `factory/schedule.py` | `tests/test_schedule.py`, `tests/test_schedule_fairness.py` | `test` |
| Lifecycle journal (`events.jsonl`) | `factory/lifecycle.py`, `factory/platform_identity.py`, `factory/darwin_observer.py` | `tests/test_lifecycle.py`, `tests/test_lifecycle_platform.py`, `tests/test_darwin_observer.py`, `tests/test_lifecycle_consumers.py`, `tests/test_events_rotation.py`, `tests/test_resources.py`, `tests/test_manager_close_journal.py` | `test` |
| Decision trace (`explain`) | `factory/trace.py` | `tests/test_trace.py`, `tests/test_worker_plan.py` | `test` |
| Initiatives, bindings, roadmap and outcomes | `factory/plan.py`, `factory/binding.py`, `factory/roadmap.py`, `factory/outcomes.py`, `factory/templates/initiative.md` | `tests/test_plan.py`, `tests/test_decision_owner.py`, `tests/test_binding.py`, `tests/test_binding_cli.py`, `tests/test_roadmap.py`, `tests/test_outcomes.py` | `test` |
| Project evidence and PR feedback | `factory/evidence.py`, `factory/feedback.py` | `tests/test_evidence.py`, `tests/test_evidence_budget.py`, `tests/test_evidence_transport.py`, `tests/test_feedback.py`, `tests/test_viability_evidence.py` | `test` |
| Operator workspace | `factory/dashboard.py`, `factory/dashboard.html`, `factory/workspace.py`, `factory/workspace.js`, `factory/workspace-api.js`, `factory/workspace-trace.js`, `factory/workspace.css`, `factory/themes.css`, `factory/motion.js` | `tests/test_workspace.py`, `tests/test_workspace_trace.py`, `tests/test_workspace_trace_graph.py`, `tests/test_workspace_trace_viewport.py`, `tests/test_worker_plan.py`, `tests/test_dashboard_passive.py`, `tests/test_dashboard_bind.py`, `tests/test_dashboard_port.py`, `tests/test_factory.py`, `tests/test_sync_requeue.py`, `tests/test_factory_dir_safety.py` | `test` |
| Guarded human decisions and named actions | `factory/decisions.py`, `factory/actions.py`, `factory/workspace-decisions.js` | `tests/test_decisions.py`, `tests/test_decisions_lock_race.py`, `tests/test_rename_noreplace.py`, `tests/test_decision_fallback.py`, `tests/test_actions.py`, `tests/test_mcp_approve_pr_failures.py`, `tests/test_requeue_host_pin.py`, `tests/test_requeue_event_history.py` | `test` |
| Runtime and flow projections | `factory/runtime_events.py`, `factory/runtime_local.py`, `factory/flow.py` | `tests/test_runtime.py`, `tests/test_native_capability.py`, `tests/test_lifecycle_platform.py`, `tests/test_flow.py`, `tests/test_factory.py`, `tests/test_listing_limits.py` | `test` |
| Inbox briefing | `factory/briefing.py` | `tests/test_briefing.py`, `tests/test_viability_evidence.py` | `test` |
| Settings | `factory/settings.py`, `factory/workspace-settings.js` | `tests/test_settings.py` | `test` |
| Manager console (`chat`) | `factory/chat.py`, `console/app` | `tests/test_chat.py` | `test` |
| Stdio MCP server (`mcp`) | `factory/mcp.py` | `tests/test_mcp.py`, `tests/test_actions.py`, `tests/test_mcp_approve_pr.py`, `tests/test_mcp_approve_pr_race.py`, `tests/test_mcp_approve_pr_failures.py` | `test` |
| Codebase history and Atlas | `factory/codebase.py`, `factory/workspace-codebase.js`, `factory/workspace-codebase.css`, `factory/workspace-tools.js` | `tests/test_codebase.py` | `test` |
| Accepted handoff retention | `factory/results.py` | `tests/test_results.py` | `test` |
| Metrics (`stats`) | `factory/stats.py` | `tests/test_factory.py`, `tests/test_human_corrections.py`, `tests/test_escapes.py`, `tests/test_stats.py`, `tests/test_stats_week.py`, `tests/test_stats_week_touches.py`, `tests/test_skill_stats.py` | `test` |
| Lessons (`learn`) | `factory/learn.py` | `tests/test_factory.py`, `tests/test_lifecycle_consumers.py`, `tests/test_escapes.py`, `tests/test_auto_learn.py`, `tests/test_learn.py`, `tests/test_learn_evaluation.py`, `tests/test_learn_candidate_review.py`, `tests/test_skill_learn.py`, `tests/test_learning_progress.py` | `test` |
| Attempt scoring (`score`) | `factory/score.py` | `tests/test_score.py`, `tests/test_skill_score.py`, `tests/test_learning_progress.py` | `test` |
| Automatic releases | `factory/release.py` | `tests/test_release.py`, `tests/test_release_bar_sample.py`, `tests/test_release_touch_rate.py` | `test` |
| Eval promotion | `factory/promotion.py`, `docs/eval-promotion-contract.md` | `tests/test_promotion.py` | `test` |
| Frozen worker eval suite | `factory/eval.py`, `factory/eval-suite.json` | `tests/test_eval.py` | `test` |
| Experiments | `experiments/b1-build/build.py`, `experiments/o1-observation/observer.py`, `experiments/escalation-reasons/classify.py`, `experiments/reviewer-calibration/run_calibration.py`, `experiments/reviewer-calibration/run_tools.py` | `tests/test_b1_build.py`, `tests/test_o1_observation.py`, `tests/test_escalation_reasons.py`, `tests/test_reviewer_calibration_model.py`, `tests/test_macos_portability_evidence.py` | `test` |
| Weekly fleet self-work shares | `factory/stats.py` | `tests/test_self_work.py` | `test` |
