# Changelog

All notable changes to `relaypass-qoder` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Each released section uses `## [X.Y.Z] - YYYY-MM-DD — <Short Theme>` with a `### Highlights` subsection. `.github/workflows/release.yml` extracts the title (`vX.Y.Z — <Short Theme>`) and promotes `### ` headings to `## ` automatically when generating GitHub Release notes.

## [0.7.7] - 2026-12-14 — Credit Accounting Consistency & Stale Patch Cleanup

### Highlights
- **Consistent Credit Accounting Across Abnormal Clarification, Effort Failures, Network Retries & Multi-Reply**:
  - Persist completed Stage 2 Reviewer metadata (`reviewer_meta` and active review state) immediately after the read-only gate passes and before trailer clarification runs so a non-recoverable clarification failure (such as `effort_unverified`) never drops completed Reviewer credits from `trial_metrics.jsonl`.
  - Record effort-verification failures (`effort_unverified` / `effort_downgraded`) across Stage 1, Fix, Reviewer, and Clarification via a shared `verify_round_effort()` helper into `job.json["rounds"]` and `credits_summary` while preserving `RoundResult` metadata and unknown (`None`) credit semantics.
  - Record interrupted mid-run resumable network drops before warm-resuming, allocating a dedicated sequential `round_index` and artifact directory (`rounds/round_XX`) for the retry so original failed round metadata/prompt/logs stay untouched and the actual recovery prompt is persisted, while partial spent credits reconcile across `attempts`, `job.json["credits_summary"]`, and `trial_metrics.jsonl`.
  - Unify per-run `trial_metrics.jsonl` `total_credits` summation over `attempts` incremental deltas (preserving `None` when no numeric credits exist), cleanly separating single-run incremental credits from multi-`reply` cumulative task totals in `job.json["credits_summary"]`.
- **Clean Stale `changes.patch` When Final Workspace Diff Is Empty**:
  - Synchronize `<run_dir>/changes.patch` in both `finalize_report()` and `handle_unhandled_exception()`: when a `reply` restores previously edited files back to baseline (`touched_files=[]` / `patch_path=None`), remove the stale current `changes.patch` without touching historical `rounds/round_XX/` artifacts or sibling jobs, and avoid carrying stale `job_record["touched_files"]` into unhandled-error gate evaluation.

## [0.7.6] - 2026-12-14 — Internal Architecture Refactoring, macOS CI & Real CLI Smoke Tests

### Highlights
- **Bounded Internal Refactoring of `router.py` (Behavior-Preserving)**: Split the monolithic 3,657-line `router.py` (2,236-line `run_task()` with 17 `nonlocal` variables) across 9 acyclic, single-responsibility modules in three independently verified phases while preserving all CLI contracts, exit codes, prompts, JSON schemas, routing/fallback policies, and backward-compatible re-exports in `relaypass_qoder.router`:
  - `context.py` (`RunContext`, frozen `InvocationPolicy`, per-run `AttemptLedger`, git/worktree isolation, and job initialization; zero `nonlocal` or `locals()` remaining in `router.py`)
  - `executor.py` (Stage 1 execution, fallback handoff, and Fix Round)
  - `reviewer.py` (verdict/findings parsing, Stage 2 independent cross-review, warm re-review, trailer clarification, P3/LOW triage, and double-fallback conflict circuit breaker)
  - `verification.py` (local verify commands, post-verify workspace sync & gate precedence, and terminal gate evaluation)
  - `recovery.py` (error classification/enrichment, effort verification, `_ContextWindowQoderAdapter`, and resilient round retry)
  - `telemetry.py` (credits, permission denials, partial stream telemetry, transcript `contextWindow`, and `load_trial_stats`)
  - `reporting.py` (blocking-priority findings cap, round/failed-round persistence, `finalize_report`, and unhandled-exception cleanup)
  - `prompt_builder.py` (centralized prompt templates, diff truncation formatting, and external brief path detection)
  - `router.py` coordinates the stages without nested workflow functions.
- **macOS CI Matrix & End-to-End Real CLI Smoke Tests**: Added `macos-latest` (Python 3.11–3.13) alongside Ubuntu and Windows in `.github/workflows/ci.yml`, upgraded the non-editable wheel smoke step on all three OSes to exercise the installed `relaypass-qoder` console script end-to-end (`--version`, `routes`, `ops`, `run` with a cross-platform `qodercli` stream-json + transcript shim, `stats`, `prune --dry-run`), and reused `tests/test_cli_smoke.py` for both source and installed runs covering real subprocess `run`/`reply`/`ops`/`stats`/`prune`, pre-review verify-failure fix-round recovery, and refactoring architecture invariants.

## [0.7.5] - 2026-12-14 — Findings Preservation, Post-Verify Gate Sync & Lifecycle Pruning

### Highlights
- **Untruncated Internal Findings & Blocking-Priority Display Cap**: `_parse_qoder_review()` now retains all extracted findings internally (removing the premature `[:20]` slice that could drop a tail `P0`/`P1`/`P2` finding during trailer clarification or fix-feedback generation). Clarification merges original and clarification findings without allowing clarification output to overwrite prior blocking defects, and `_cap_display_findings()` prioritizes all blocking findings first when capping `RelayReport.findings`.
- **Post-Verify Workspace Snapshot & Mechanical Gate Sync**: Re-captures the workspace snapshot and re-evaluates the mechanical/content gate after every local `--verify-cmd` run (pre-review, `--skip-review`, and post-fix) via a single unified helper. Gate violations always take precedence over verify failures (immediately returning `GATE_FAILED` without launching an extra fix round, while preserving verify failure details, `gate_details`, `touched_files`, `patch_path`, and reviewer context), and clean verify-generated or modified files sync into `touched_files`, `diff_stat`, `changes.patch`, Stage 2 review diffs, and Warm Re-Review incremental fix diffs.
- **Lifecycle-Aware Retention Pruning**: `prune_jobs()` now protects `need_input` and `blocked` jobs (plus recently touched `<600s` `running` jobs) from count/age pruning by default via `skipped["protected_state"]`, while continuing to prune completed `ready_for_final_review` jobs and stale dead `running` orphans. Added `--include-protected-states` on `relaypass-qoder prune` for explicit manual cleanup.
- **Per-Attempt Clarification Cap**: Enforces `clarification_max_turns = 1` and `clarification_timeout = 90` per attempt (configurable under `[policy]` and exposed by `routes`) on `review_clarify` rounds instead of inheriting the full reviewer turn budget (`45`) and timeout (`480s`), while keeping one transient-network recovery retry under the same per-attempt budget.
- **Skip Auto-Fix on Advisory-Only (`P3`/`LOW`) `CHANGES_REQUESTED`**: When an edit-route reviewer emits an explicit `CHANGES_REQUESTED` verdict containing only structured non-blocking (`P3`/`LOW`) findings, `run_task()` skips the wasted fix round and hands the preserved `CHANGES_REQUESTED` verdict and advisories directly to the Coordinator for triage.
- **Minimum Dependency CI & Documentation Polish**: Added a dedicated `min-deps` CI job verifying `mypy` and the full test suite against `relaypass==1.7.1`, and streamlined the English/Chinese READMEs with sanitized real-world telemetry and an FAQ.

## [0.7.4] - 2026-12-14 — Findings-Section Review Parsing & Prompt Tightening

### Highlights
- **Findings-Section Scoping for Review Verdicts**: `_parse_qoder_review()` now scopes finding extraction to explicit unfenced Findings sections (`## Findings`, `## Review Findings`, etc., preserving nested subheadings while stopping at sibling headings) and delegates line matching to `relaypass.core.extract_findings`. Eliminates false-positive `Contradictory PASS` overrides when a reviewer references `P0`/`P1`/`P2` brief items in an upper verification checklist before a clean or P3-only `## Findings` section; stays backward-compatible with `relaypass >= 1.7.1` and unstructured reviews without headings.
- **Tighter Reviewer & Executor Prompt Contracts**: Updated `prompts/reviewer.md` to require an explicit `## Findings` section (`- None` when clean) and forbid `P0`/`P1`/`P2` prefixes on non-defect checklist bullets outside `## Findings`; updated `prompts/executor.md` to discourage `ls` / `git diff | sed` Bash micro-turns and combine related verification commands (`ruff && mypy && pytest` or `relaypass-qoder ops verify`).
- **Synced Agent Skill Metadata**: Updated `skills/relaypass-qoder/SKILL.md` to `v0.7.4`.

## [0.7.3] - 2026-12-14 — Clean ops verify Output & Head+Tail VERIFY_FAILED Findings

### Highlights
- **Clean `ops verify` Output**: Omit empty `--- stderr ---\n<empty>` footers when stderr is empty so `RelayReport.verify[].summary` always surfaces the real trailing test result line instead of `<empty>`.
- **Head+Tail `VERIFY_FAILED` Excerpts**: Replaced `[:800]` head-only truncation of `VERIFY_FAILED` findings with a 2,400-char head+tail excerpt (`_format_verify_finding`) and blank-line stripping in `_format_verify_compact` so failing test names and assertions stay visible even with long `--verify-cmd` lines.

## [0.7.2] - 2026-12-14 — Verified Context Window, Flat-Layout ops verify, Full reply Inheritance & Orphan tmp Pruning

### Highlights
- **Native Transcript `contextWindow` Verification**: `_ContextWindowQoderAdapter` now reads back `runtime-config.contextWindow` from Qoder's session transcript into `raw_meta["verified_context_window"]` and emits an explicit warning on silent fallback/mismatch.
- **Flat-Layout Worktree `PYTHONPATH` Support in `ops verify`**: Auto-injects workspace root into `PYTHONPATH` for flat-layout Python repos (`pyproject.toml` / `setup.py` / `setup.cfg`) as well as `src/`-layout repos so worktree test runs never import from another checkout.
- **Full `reply` Flag Inheritance**: Persists and inherits `context_window_override`, `reviewer_effort`, `reviewer_hard`, `max_turns_override`, `max_output_tokens`, and `max_model_request_retries` across `relaypass-qoder reply` resumes.
- **Immediate Orphan `~/.qoder/tmp/<project_slug>` Pruning**: Prunes deleted-worktree project slug directories under `~/.qoder/tmp` once `projects/<slug>` is gone (after `min_age_seconds`) while protecting live projects and non-project entries; forwards `profile.policy.prune_max_age_days` into post-run cleanup.
- **Synced Agent Skill Metadata**: Updated `skills/relaypass-qoder/SKILL.md` frontmatter and docs to `v0.7.2`.

## [0.7.1] - 2026-12-14 — 400K Context Window, Workspace-Only Prompt Guards & Routes Policy Output

### Highlights
- **400K Default Context Window (`DeepSeek-Flash` & `Qwen4-Max`)**: Empirically verified on local `qodercli 1.1.110` with zero extra credit multiplier (`0.1x` / `0.4x`), preventing mid-run `auto-compact` KV-cache resets on heavy multi-file tasks (`GLM-5.4` stays on default `200K` unless explicitly overridden). Added `--context-window <N>` on `run` and `reply` (pass `0` to disable profile defaults).
- **Strict `cwd`-Only Read/Search Guards**: Hardened `reviewer.md` and `executor.md` to forbid `Read`/`Glob`/`Grep` calls targeting external paths (`site-packages`, sibling repos, external drive/home roots) that trigger `dont_ask` denial chains and reviewer timeouts.
- **Complete `routes` & `probe` JSON Output**: Exposed `auto_prune_qoder_orphans`, `worktree_mode`, `protect_default_branch`, and per-model `context_window`.

## [0.7.0] - 2026-12-14 — Native relaypass >= 1.7.1 Slimming, Log-Driven Hardening & Pure-CLI ops Toolkit

### Highlights
- **Native `relaypass >= 1.7.1` Reuse & Slimming (#3)**: Bumped minimum dependency to `relaypass >= 1.7.1` and removed duplicated local implementations in favor of upstream primitives (`extract_blocking_findings`, `capture_text_files`, `build_incremental_fix_diff`, security-key `.git/config` fingerprinting, `RELAYPASS_MAX_CONCURRENT`, native `QoderAdapter` partial timeout telemetry & `max_turns` streaming brake, and `start`/`reply` rework stats).
- **Reliability Hardening & Partial Timeout Telemetry (#2, #4)**: Calibrated `max_turns` & timeouts (`DeepSeek-Flash` `900s`/`1200s` & `95`, `GLM-5.4` `1200s` & `95`, `Qwen4-Max` `480s` & `45`), raised Stage 2 diff cap to `32,000` chars with explicit truncation markers, added single same-session `--resume` retry on transient network drops, and added smart `--worktree-mode {never,auto,always}` + `--protect-default-branch`.
- **Prompt & Coordinator Preflight Efficiency (#2, #4)**: Hardened `prompts/executor.md` (`dont_ask` Bash hygiene, worktree `PYTHONPATH=src`, parallel batching, no `sleep` polling) and added non-blocking `external_brief_paths_warning` preflight warnings.
- **Extended `~/.qoder` Orphan Cleanup & Sandboxed Pure-CLI `ops` Toolkit (#2, #4)**: Extended `prune --include-qoder-transcripts` across `projects/`, `logs/sessions/`, `logs/runs/`, `file-history/`, and `tmp/`; added zero-daemon stdlib `relaypass-qoder ops {read, outline, verify}`.

## [0.6.0] - 2026-12-14 — Initial Open-Source Release: Three-Model Six-Route Companion & Efficiency Pack

### Highlights
- **Strict Three-Model Pool & Fail-Loud Reasoning Effort**: Enforces an explicit allowlist (`DeepSeek-Flash`, `GLM-5.4`, `Qwen4-Max`), rejects opaque tier aliases pre-flight, locks `GLM-5.4` at `high`, and verifies `reasoningEffort` in Qoder's native transcript after every round.
- **Frozen Six-Route Dispatch & Anti-Self-Review Isolation**: Routes `backend_and_debug`, `frontend_and_scripts`, `perf_and_greenfield`, `scientific_core`, `security_and_review`, and `explore_and_spec` with tool-level read-only Stage 2 review (`Read,Glob,Grep` + SHA-256 zero-diff git gate) and double-fallback conflict circuit breaker (exit `7`).
- **Rework & Non-Delivery Efficiency Pack**: Blocking-only (`P0`–`P2`) fix feedback, warm `--resume` Stage 2 re-review with incremental fix diffs and anti-goalpost-shifting rules, pre-injected `--verify-cmd`, one-turn trailer clarification (`review_clarify`), warm session continuation (`reply <run_id>`), 6 concurrent slots, and bundled Agent Skill (`skills/relaypass-qoder/SKILL.md`).
