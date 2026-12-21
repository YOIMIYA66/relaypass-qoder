<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass-qoder icon" width="80" height="80" />

# relaypass-qoder

**Route Qoder CLI coding tasks across three models (`DeepSeek-Flash`, `GLM-5.4`, `Qwen4-Max`) with independent cross-review, automatic fallback, and verified reasoning effort.**

Built as an opinionated companion extension on top of strictly neutral [`relaypass`](https://github.com/YOIMIYA66/relaypass).

<p>
  <a href="https://github.com/YOIMIYA66/relaypass-qoder/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass-qoder/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" /></a>
  <a href="https://github.com/YOIMIYA66/relaypass"><img src="docs/assets/badges/relaypass-2-4.svg" alt="relaypass >= 2.4.1" height="20" /></a>
  <img src="docs/assets/badges/qoder-3-models-6-routes.svg" alt="Qoder: 3 Models · 6 Routes" height="20" />
  <img src="docs/assets/badges/python-3-11.svg" alt="Python 3.11+" height="20" />
  <img src="docs/assets/badges/platform-windows-macos-linux.svg" alt="Platforms" height="20" />
  <a href="LICENSE"><img src="docs/assets/badges/license-mit.svg" alt="MIT License" height="20" /></a>
</p>

**English** · [简体中文](README.zh-CN.md)

[Why relaypass-qoder](#why-relaypass-qoder) · [Workflow](#three-stage-six-route-workflow) · [Models & Routes](#three-model-pool--six-route-matrix) · [Real-World Output](#real-world-output--telemetry) · [Install](#installation) · [Quickstart](#quickstart) · [FAQ](#faq) · [Exit Codes](#exit-codes) · [Agent Skill](skills/relaypass-qoder/SKILL.md)

</div>

```bash
pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git
relaypass-qoder run --cwd /path/to/repo --allow "src/app.py" --allow "tests/test_app.py" \
  --verify-cmd "python -B -X utf8 -m pytest -q tests/test_app.py" \
  --brief "Fix edge-case handling in parse_config() and add regression tests." --pretty
```

---

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>Strict Three-Model Pool &amp; Verified Effort</strong><br />
      Allows only <code>DeepSeek-Flash</code>, <code>GLM-5.4</code>, and <code>Qwen4-Max</code>; rejects opaque tier aliases (<code>Auto</code>, <code>Ultimate</code>, <code>Fast</code>) pre-flight and checks <code>reasoningEffort</code> in Qoder's native transcript after every round (detects and fails loud on effort mismatches).
    </td>
    <td width="50%" valign="top">
      <strong>Tool-Restricted Read-Only Cross-Review</strong><br />
      Stage 2 reviewers run with <code>Read,Glob,Grep</code> only plus a post-round SHA-256 zero-diff git gate. Enforces <code>actual_reviewer != actual_executor</code> under the configured policy and trips an immediate circuit breaker (exit <code>7</code>) on double-fallback conflicts.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>v0.7.x Rework &amp; Non-Delivery Efficiency Pack</strong><br />
      Filters <code>P3</code>/<code>LOW</code> advisories out of fix rounds (and skips auto-fix on <code>P3</code>/<code>LOW</code>-only reviews), warms Stage 2 re-review via <code>--resume</code> with an incremental fix diff, caps each trailer-clarification attempt to <code>1</code> turn / <code>90s</code> (with 1 transient-network retry), syncs post-verify workspace changes, and resumes <code>NEED_INPUT</code> jobs via <code>reply &lt;run_id&gt;</code>.
    </td>
    <td width="50%" valign="top">
      <strong>Native <code>relaypass &gt;= 2.4.1</code> Interop &amp; 6 Slots</strong><br />
      Ships with <code>max_concurrent = 6</code>, content gates (<code>--block-secrets</code>, <code>--max-files-changed</code>, <code>--max-diff-lines</code>), NDJSON <code>--stream-events</code>, and schema-valid <code>job.json</code> directly readable by <code>relaypass apply</code>, <code>watch --job</code>, <code>report --format sarif</code>, and <code>revert</code>.
    </td>
  </tr>
</table>

---

## Why `relaypass-qoder`?

[`relaypass`](https://github.com/YOIMIYA66/relaypass) core stays strictly vendor- and model-neutral so any CLI user can compose primitives freely. **`relaypass-qoder`** lives in this dedicated companion repository to encode hard-won Qoder CLI guardrails, model effort bounds, and rework cost controls without polluting upstream `relaypass`:

| Dimension | Raw `qodercli` | Neutral [`relaypass`](https://github.com/YOIMIYA66/relaypass) | **`relaypass-qoder`** |
| :--- | :--- | :--- | :--- |
| **Model & Effort Guardrails** | Any model/tier; unsupported efforts silently degrade to `null` | Backend-agnostic; user supplies model & effort | **Strict 3-model allowlist + post-round native transcript effort verification** (fail-loud) |
| **Route & Fallback Matrix** | Manual per-run flags | User-defined `.relaypass.toml` profiles | **Frozen 6-route decision matrix** with automatic partial-edit fallback handoff & anti-self-review breaker |
| **Fix Round Cost Control** | Manual re-prompting | Feeds full review output into auto-fix | **Blocking-only (`P0–P2`) fix feedback** (strips `P3` bloat), pre-injected `--verify-cmd`, restated scope rules |
| **Re-Review Efficiency** | Full manual re-audit | Cold-start zero-context re-review | **Warm `--resume` read-only re-review** on incremental fix diff + anti-goalpost-shifting + 1-turn trailer clarify |
| **Mechanical Safety Gates** | CLI permission prompts only | Allow/deny globs, git/audit hash gates, content gates | **Inherits all `relaypass >= 2.4.1` gates** + `in_scope_files` / `out_of_scope_files` gate failure breakdown |
| **Telemetry & Multi-Slot Run** | Raw session JSONL only | `JobStore` (`max_concurrent=4` default) + `stats` | **Locked `trial_metrics.jsonl` + `JobStore` parity + 6 default concurrent slots** |

---

## Three-Stage Six-Route Workflow

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-light.svg" />
    <img alt="relaypass-qoder Three-Stage Six-Route Workflow" src="docs/assets/workflow-light.svg" width="100%" />
  </picture>
</p>

<p align="center">
  <sub>Interactive source-verified workflow diagram: <a href="docs/assets/workflow.html">docs/assets/workflow.html</a> (auto-switches between GitHub Light and Dark themes).</sub>
</p>

---

## Three-Model Pool & Six-Route Matrix

### Verified Model Tiers (`relaypass_qoder/profiles/qoder-cn-flagships.toml`)

| Model | Role | Default Effort | `--hard` Effort | Supported Efforts | Timeout / `max_turns` | Notes |
| :--- | :--- | :---: | :---: | :--- | :---: | :--- |
| **`DeepSeek-Flash`** | Daily primary executor | `high` | `max` | `["high", "max"]` | `900s` (`1200s` `--hard`) / `95` | Low-cost daily default; `high` + `400K` context window handles routine scoped changes without mid-run auto-compact; use `--hard` for complex state machines/bugs |
| **`GLM-5.4`** | Heavy refactor, greenfield, audit & scientific core | `high` | `high` *(locked)* | `["high"]` | `1200s` / `95` | Strictly locked to `high` (default `200K` context) to prevent marathon-thinking stalls; `max_turns=95` protects deep refactors |
| **`Qwen4-Max`** | Primary read-only reviewer & spec explorer | `high` | `xhigh` | `["high", "xhigh"]` | `480s` / `45` | Fast, disciplined read-only cross-family review with `400K` context window (`--reviewer-hard` promotes to `xhigh`) |

> [!NOTE]
> Any model outside this allowlist, any opaque alias (`Auto`, `Ultimate`, `Fast`, `Efficient`, etc.), or any reasoning effort that degrades to `null`/another tier in Qoder's native session transcript fails loudly (`model_not_allowed` / `unsupported_effort` / `effort_downgraded`).

### Six-Route Dispatch Matrix

| Route (`--task-type`) | Mode | Executor | Exec Fallback | Reviewer (`read_only`) | Review Fallback | Skip Review |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`backend_and_debug`** *(default)* | `edit` | `DeepSeek-Flash` | `GLM-5.4` | `Qwen4-Max` | `GLM-5.4` | `--skip-review` |
| **`frontend_and_scripts`** | `edit` | `DeepSeek-Flash` | `Qwen4-Max` | `Qwen4-Max` *(auto-switches to `GLM-5.4` on exec fallback)* | `GLM-5.4` | `--skip-review` |
| **`perf_and_greenfield`** | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `DeepSeek-Flash` | `--skip-review` |
| **`scientific_core`** | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **Forbidden** |
| **`security_and_review`** | `read_only` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **Forbidden** |
| **`explore_and_spec`** | `read_only` | `Qwen4-Max` | `DeepSeek-Flash` | *(none — direct to Coordinator)* | — | — |

<details>
<summary>Six-Route Decision Tree (click to expand)</summary>

```text
Does the task modify repository files?
├─ No (strict read_only: Read/Glob/Grep only + SHA-256 zero-diff git gate)
│   ├─ Security audit or dual-model deep code review ────────────► security_and_review
│   └─ Codebase research, spec reading, or pre-design inquiry ───► explore_and_spec
│
└─ Yes (edit route with allow/deny/verify/content gates)
    ├─ Evaluation metrics, Gold labels, leakage, or lab protocol ► scientific_core
    ├─ Frontend UI, visualization, scripts, or standalone module ► frontend_and_scripts
    ├─ Quantitative perf tuning or multi-file new subsystem ─────► perf_and_greenfield
    └─ All routine fixes, refactors, and existing-repo changes ──► backend_and_debug (default)
```

</details>

---

## `v0.7.x` Rework & Non-Delivery Efficiency Pack

1. **Blocking-Only Fix Feedback & `P3`/`LOW`-Only Triage** — Retains all findings internally (prioritizing `P0`–`P2` ahead of `P3`/`LOW` when capping `RelayReport.findings`), filters `Fix Round` prompts strictly to `P0`/`P1`/`P2`/`BLOCKER`/`HIGH`/`MEDIUM` defects, and skips auto-fix entirely on explicit `P3`/`LOW`-only `CHANGES_REQUESTED` reviews so the Coordinator can triage advisories directly.
2. **Warm Stage 2 Re-Review (`--resume`) + Incremental Fix Diff** — Resumes the Stage 2 reviewer's read-only native session with only the pure-stdlib incremental fix diff (`difflib.unified_diff`) and an explicit **anti-goalpost-shifting** rule (re-review may only reject unresolved prior blocking items or new `P0`/`P1` regressions). Automatically degrades once to a cold review on session errors without consuming reviewer fallback.
3. **Pre-Injected `--verify-cmd`, Post-Verify Gate Sync & Fail-Fast Preflight** — Injects `--verify-cmd` into Stage 1 prompts, re-snapshots and re-evaluates the mechanical/content gate after every local verify run (pre-review, `--skip-review`, and post-fix) with gate failures always taking precedence over verify failures while preserving verify failure details, and reports `error.gate_details.{in_scope_files, out_of_scope_files}` on `GATE_FAILED`.
4. **Findings-Scoped Review Parsing & Per-Attempt Trailer Clarification Cap (`review_clarify`)** — Scopes finding extraction to explicit `## Findings` sections when present (eliminating false-positive contradictory `PASS` overrides from upper verification checklists), and enforces `clarification_max_turns = 1` / `clarification_timeout = 90s` per attempt on the same session when a reviewer omits a valid `REVIEW_VERDICT:` trailer (allowing one transient-network recovery retry under the same per-attempt budget) while preserving all prior blocking `P0`–`P2` defects.
5. **Warm Session Resume (`relaypass-qoder reply <run_id>`)** — Continues `NEED_INPUT` / paused jobs in their recorded native session with cumulative credit deduplication and strictly incrementing `round_index` artifacts.
6. **`relaypass >= 1.7.1` Content Gates & 6 Slots** — Exposes `--block-secrets`, `--max-files-changed`, and `--max-diff-lines` (persisted across `reply`), raises default `max_concurrent` to `6`, and auto-widens `DeepSeek-Flash --hard` timeout to `1200s`.
7. **Native `relaypass >= 1.7.1` Upstream Reuse** — Removes duplicated local implementations and inherits upstream behavior directly:
   - Security-key `.git/config` fingerprinting (immune to benign concurrent worktree `[branch "<other>"]` writes)
   - `RELAYPASS_MAX_CONCURRENT` support
   - Shared `extract_blocking_findings` / `capture_text_files` / `build_incremental_fix_diff` primitives
   - Native `QoderAdapter` partial timeout telemetry (`assistant_turns` / `tool_calls` / `last_tool` / `stdout_bytes`) and `max_turns` streaming brake
   - `relaypass stats` `start` / `reply` rework telemetry
8. **Log-Driven Reliability, Pruning & Pure-CLI `ops` Toolkit** — Distilled from 100+ real local runs:
   - Calibrated `max_turns` (`DeepSeek-Flash=95`, `GLM-5.4=95`, `Qwen4-Max=45`), per-model `--context-window` (`400000` for `DeepSeek-Flash` & `Qwen4-Max` to prevent `200K` mid-run `auto-compact`; override via `--context-window N` or disable via `0`), and 32K reviewer diff cap with explicit truncation markers
   - Hardened `executor.md` & `reviewer.md` (forbidding out-of-workspace `Read`/`Glob`/`Grep` on `site-packages`/sibling repos under `dont_ask`, `PYTHONPATH=src` worktree hygiene, parallel read-only batching, no Bash read/search or `sleep` polling) + non-blocking preflight warnings on out-of-workspace brief paths
   - Smart `--worktree-mode {never,auto,always}` and `--protect-default-branch` (isolates default branch & peer writers without double-nesting pre-created task worktrees)
   - Full `~/.qoder` orphan & log pruning (`prune --include-qoder-transcripts` covers `projects/` including stale empty dirs, orphan `logs/sessions/`, stale `logs/runs/`, `file-history/`, and `tmp/`, with `auto_prune_qoder_orphans = true`)
   - Sandboxed pure-CLI `relaypass-qoder ops {read, outline, verify}` toolkit (workspace path jail, `--deny` enforcement, Python AST + regex outline, auto `PYTHONPATH=src` & bounded output truncation — zero MCP daemon overhead)

---

## Real-World Output & Telemetry

### Sample Sanitized `RelayReport` (`stdout`)

```json
{
  "run_id": "qoder-backend_and_debu-20261214_100537Z-3bd39e",
  "version": "0.7.7",
  "task_type": "backend_and_debug",
  "status": "READY_FOR_COORDINATOR",
  "review_status": "PASS",
  "first_pass_ok": true,
  "fix_rounds": 0,
  "executor": {"model": "DeepSeek-Flash", "effort": "high", "verified_effort": "high", "duration_ms": 127278, "credits": 1.66},
  "reviewer": {"model": "Qwen4-Max", "effort": "high", "verified_effort": "high", "duration_ms": 103146, "credits": 4.88},
  "touched_files": ["docs/REMOTE_MCP.md", "relaypass/mcp_repo_tools.py", "tests/test_mcp_repo_tools.py"],
  "verify": [{"command": "pytest -q tests/test_mcp_repo_tools.py", "passed": true}],
  "permission_denials_count": 0
}
```

### Observed `v0.7.4` Trial Samples (`trial_metrics.jsonl`, `n=4`, local `qodercli 1.1.110`)

| Sample Run (`backend_and_debug`) | Executor (`DeepSeek-Flash`, `high`) | Reviewer (`Qwen4-Max`, `high`) | Total Credits | Fix Rounds | Result |
| :--- | :---: | :---: | :---: | :---: | :--- |
| Scoped MCP tools + docs + 21 tests | `1.66 cr` · `127s` | `4.88 cr` · `103s` | `6.54 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| HTTP transport + policy + 28 tests | `3.69 cr` · `440s` | `4.32 cr` · `92s` | `8.01 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| Async reconcile manager + 28 tests | `3.36 cr` · `429s` | `6.03 cr` · `121s` | `9.39 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |
| Recovery scripts + 3 PS regression tests | `3.90 cr` · `227s` | `9.95 cr` · `117s` | `13.84 cr` | `0` | `READY_FOR_COORDINATOR` (`PASS`) |

*Small observational sample (`v0.7.4`, `n=4`, `backend_and_debug`, `0` fallbacks / `0` fix rounds, range `6.54–13.84 cr`); illustrative only and not a general guarantee of pass rate or spend across all task types.*

---

## Installation

Requires Python `>= 3.11`, [`relaypass >= 2.4.1`](https://pypi.org/project/relaypass/), and a local authenticated `qodercli` binary.

### Option 1: Install Directly from GitHub (Recommended)

```bash
pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git
relaypass-qoder --version
relaypass-qoder probe --pretty
```

Packaged wheels bundle `relaypass_qoder/profiles/qoder-cn-flagships.toml` and `relaypass_qoder/prompts/*.md` directly inside the package, so non-editable installs work out of the box.

### Option 2: Editable Install from Source (or Direct Windows Launcher)

```bash
git clone https://github.com/YOIMIYA66/relaypass-qoder.git
cd relaypass-qoder
pip install -e .
```

On Windows, you can also add `<clone-dir>\bin` to your User `PATH` to invoke `bin\relaypass-qoder.cmd` (`python -P -X utf8 -m relaypass_qoder.cli` with `NoDefaultCurrentDirectoryInExePath=1`).

### Option 3: One-Click AI Install Prompt

Copy and paste into **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI** to install, register the bundled Skill, and verify local models without spending credits:

```text
Please install and verify YOIMIYA66/relaypass-qoder on my machine:

1. Check prerequisites: `git --version`, Python `3.11+`, and local `qodercli` availability.
2. Install with `pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git` (or clone into a local folder and run `pip install -e .` if I want to customize the profile).
3. Register the bundled Agent Skill by copying `skills/relaypass-qoder/SKILL.md` to my agent skills directory (e.g. `~/.agents/skills/relaypass-qoder/SKILL.md` or `~/.gemini/config/skills/relaypass-qoder/SKILL.md`).
4. Run read-only verification (0 credits): `relaypass-qoder --version`, `relaypass-qoder routes --pretty`, and `relaypass-qoder probe --pretty`.
5. Guardrails: do NOT run paid model rounds during setup and do NOT modify existing CLI login tokens.
```

---

## Quickstart

```bash
# 1. Verify local qodercli availability and the three allowed models (0 credits)
relaypass-qoder probe --pretty

# 2. Inspect active routes, timeouts, and concurrency policy (max_concurrent=6)
relaypass-qoder routes --pretty

# 3. Dispatch a scoped edit task with content gates, local verification & NDJSON phase streaming
relaypass-qoder run \
  --cwd /path/to/repo \
  --task-type backend_and_debug \
  --allow "src/app.py" --allow "tests/test_app.py" \
  --block-secrets --max-files-changed 10 --max-diff-lines 400 \
  --verify-cmd "python -B -X utf8 -m pytest -q tests/test_app.py" \
  --brief "Fix edge-case handling in parse_config() and add regression tests." \
  --stream-events --pretty

# 4. Run a strictly read-only security audit or codebase exploration
relaypass-qoder run --cwd /path/to/repo --task-type security_and_review --brief "Audit auth and file-path boundaries."
relaypass-qoder run --cwd /path/to/repo --task-type explore_and_spec --brief "Map config loading and CLI dispatch."

# 5. Resume a NEED_INPUT run in the exact same native executor session
relaypass-qoder reply <run_id> \
  --message "Keep the existing public signature and fail closed on unknown keys." \
  --stream-events --pretty

# 6. Inspect trial telemetry & linked relaypass JobStore stats
relaypass-qoder stats --include-store --days 30 --pretty
relaypass-qoder stats --store-format markdown --raw --days 30

# 7. Preview or prune old job artifacts (auto-pruned post-run by default; pass --no-auto-prune to skip)
relaypass-qoder prune --keep-last 20 --dry-run --pretty
```

> [!NOTE]
> **Default post-run pruning**: By default (`auto_prune = true`, `prune_keep_last = 20`, `prune_max_age_days = 7`, `auto_prune_qoder_orphans = true` in the bundled profile), completed job directories beyond the retention window and confirmed orphan `~/.qoder` transcripts/logs are pruned after each run. Active slots, live worktrees, and `need_input`/`blocked` jobs are protected by default (pass `--no-auto-prune` to disable post-run pruning, or `prune --include-protected-states` for manual force cleanup).

### Companion `relaypass >= 2.4.1` Commands

Because `relaypass-qoder` writes schema-valid `job.json` and `events.jsonl` into `~/.config/relaypass-qoder/state`, all neutral `relaypass` inspection, eval export, and recovery commands work directly against it:

```bash
relaypass watch --state-dir ~/.config/relaypass-qoder/state --once
relaypass watch --state-dir ~/.config/relaypass-qoder/state --job <run_id> --once
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format html --output report.html
relaypass report --state-dir ~/.config/relaypass-qoder/state <run_id> --format sarif --output report.sarif.json
relaypass eval export --state-dir ~/.config/relaypass-qoder/state --summary
relaypass apply --state-dir ~/.config/relaypass-qoder/state --check-overlaps <job_a> <job_b> --pretty
relaypass revert --state-dir ~/.config/relaypass-qoder/state <run_id> --reason "gate_failed cleanup"
relaypass doctor --state-dir ~/.config/relaypass-qoder/state --backend qoder --fix-dry-run --pretty
```

---

## Configuration & Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `RELAYPASS_QODER_PROFILE` | `~/.config/relaypass-qoder/qoder-cn-flagships.toml` → packaged TOML | Override the frozen TOML profile path |
| `RELAYPASS_QODER_STATE_DIR` | `~/.config/relaypass-qoder/state` | Override job state, slots, and worktree root |
| `RELAYPASS_QODER_TRIAL_LOG` | `<state_dir>/../trial_metrics.jsonl` | Override locked JSONL telemetry path |
| `RELAYPASS_QODER_MAX_CONCURRENT` | `6` *(from `[policy].max_concurrent`)* | Override max concurrent worker/review slots (`>= 1`) |

---

## Exit Codes

`stdout` always emits a single compact `RelayReport` JSON object (`diff_stat`, `patch_path`, `verify` summary, `review_status`, `findings`, `attempts`, `fallback_events`, and artifact paths); phase progress streams to `stderr`.

| Exit | `status` | Coordinator Action |
| :---: | :--- | :--- |
| `0` | `READY_FOR_COORDINATOR` | Review `diff_stat` / `patch_path` & `verify` summary and land locally (read-only `security_and_review` returns both audit logs directly) |
| `2` | `NEED_INPUT` | Read `findings` question and continue in the same session via `relaypass-qoder reply <run_id> --message "..."` |
| `3` | `BLOCKED` | Hard blocker encountered; inspect `findings` and report to the user |
| `4` | `ESCALATED_MAX_FIX_ROUNDS` / `ESCALATED_*_EXHAUSTED` | Auto-fix budget (`1`) or fallback exhausted; inspect `patch_path` and finish in Coordinator |
| `5` | `GATE_FAILED` | Mechanical safety/content gate violation; inspect `error.gate_details` or run `relaypass revert` |
| `6` | `VERIFY_FAILED` | Local `--verify-cmd` still failed after the fix round; inspect `verify` output |
| `7` | `ESCALATED_FALLBACK_CONFLICT` | Double fallback would violate anti-self-review; escalated immediately to Coordinator |
| `1` | `error` | Invalid arguments, disallowed model, unsupported/downgraded effort, or runtime error |

---

## FAQ

- **Why only three models?** The pool is intentionally frozen to models empirically verified on local `qodercli` (`DeepSeek-Flash`, `GLM-5.4`, `Qwen4-Max`) with known reasoning-effort support, predictable timeouts, and cross-family review separation.
- **How do I customize timeouts, limits, or routes?** Copy `relaypass_qoder/profiles/qoder-cn-flagships.toml` to `~/.config/relaypass-qoder/qoder-cn-flagships.toml` (or set `RELAYPASS_QODER_PROFILE`). The profile loader validates types, efforts, and allowlisted models fail-loud.
- **Do I need to install `relaypass` separately?** No — `pip install` automatically installs `relaypass >= 2.4.1`, and `relaypass-qoder` writes standard `job.json` / `events.jsonl` files compatible with `relaypass` CLI commands (including `relaypass ui`, `relaypass eval export`, `relaypass hub`, and `relaypass tunnel`).
- **Which steps spend Qoder credits?** `probe`, `routes`, `stats`, `prune`, and `ops` spend `0` credits. `run` and `reply` spend credits on Stage 1 execution, Stage 2 independent review, optional fix round (max `1`), and trailer clarification (`1` turn / `90s` per attempt, with 1 transient-network retry) if the reviewer omits a verdict trailer.
- **What does auto-prune delete vs protect?** It prunes completed jobs beyond `keep_last = 20` or `max_age_days = 7` (plus orphan `~/.qoder` transcripts/logs when `auto_prune_qoder_orphans = true`). It protects active slots, live worktrees, and `need_input`/`blocked` jobs by default.
- **In-place edits vs git worktrees?** Use `--worktree-mode auto --protect-default-branch` to automatically isolate edits when on `main`/`master` or when peer workers share the same repo, without double-nesting pre-created task worktrees.
- **What happens if a model is unavailable or times out?** Recoverable errors trigger automatic fallback (preserving partial edits on Stage 1); if double fallback would cause self-review, the circuit breaker stops immediately with exit code `7` (`ESCALATED_FALLBACK_CONFLICT`).
- **How do I skip Stage 2 review?** Pass `--skip-review` (or `--no-review`) on routes where `allow_skip_review = true` (`backend_and_debug`, `frontend_and_scripts`, `perf_and_greenfield`). `scientific_core` and `security_and_review` forbid skipping review.

---

<details>
<summary>Repository Layout &amp; Development Commands</summary>

```text
relaypass-qoder/
├── .github/workflows/
│   ├── ci.yml                             # Ruff, mypy, min-deps (relaypass==2.4.1), wheel CLI smoke, Ubuntu/Windows/macOS Py 3.11-3.13
│   └── release.yml                        # Tag-driven Draft GitHub Release workflow backed by CHANGELOG.md
├── bin/relaypass-qoder.cmd                # Windows isolated launcher (-P -X utf8)
├── docs/assets/                           # Logo, self-hosted SVG badges, and Archify EN/ZH dark/light workflow SVGs
├── relaypass_qoder/
│   ├── cli.py                             # Pure UTF-8 JSON CLI (probe, routes, run, reply, stats, prune, ops)
│   ├── config.py                          # Strict TOML profile loader & fail-loud model/effort/slot validator
│   ├── context.py                         # Typed RunContext state, git/worktree isolation & job initialization
│   ├── executor.py                        # Stage 1 execution, fallback handoff & Fix Round
│   ├── ops.py                             # Sandboxed pure-CLI workspace helpers (read, outline, verify)
│   ├── prompt_builder.py                  # Prompt templates, diff formatting & external brief path detection
│   ├── prune.py                           # Fail-closed retention & ~/.qoder orphan pruner (protects need_input/blocked)
│   ├── recovery.py                        # Error enrichment, effort verification & resilient round retries
│   ├── reporting.py                       # Findings cap, job round persistence & RelayReport finalization
│   ├── reviewer.py                        # Verdict/findings parser, Stage 2 cross-review, warm re-review & clarification
│   ├── router.py                          # Public API, backward-compatible re-exports & top-level orchestration
│   ├── telemetry.py                       # Credits, permission denials, transcript metadata & trial stats
│   ├── verification.py                    # Local verify commands & post-verify workspace/gate sync
│   ├── profiles/qoder-cn-flagships.toml   # Frozen Three-Model Six-Route profile (bundled in wheel)
│   └── prompts/{executor,reviewer}.md     # Stage 1 & Stage 2 prompt templates (bundled in wheel)
├── scripts/release_notes.py               # CHANGELOG.md release-note extractor & SemVer guard
├── skills/relaypass-qoder/SKILL.md        # Ready-to-register Agent Skill
├── CHANGELOG.md                           # Keep a Changelog release history
└── tests/                                 # Deterministic scripted-adapter & real subprocess CLI smoke suite (142 tests)
```

```bash
pip install -e . pytest ruff mypy build
ruff check relaypass_qoder tests scripts
python -B -X utf8 -m mypy --ignore-missing-imports relaypass_qoder
python -B -X utf8 -m pytest -q
```

</details>

## License

[MIT](LICENSE)
