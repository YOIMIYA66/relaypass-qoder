# relaypass-qoder

**Qoder CLI three-model (`DeepSeek-Flash`, `GLM-5.4`, `Qwen4-Max`) six-route companion extension built on top of neutral [`relaypass`](https://github.com/YOIMIYA66/relaypass).**

`relaypass` core stays 100% vendor- and model-neutral with zero third-party dependencies. `relaypass-qoder` lives in this separate companion repository to provide an opinionated, battle-tested Qoder CLI routing matrix, strict fail-loud reasoning-effort validation, cross-family read-only review, warm re-review, and trial telemetry—without polluting upstream `relaypass`.

## Highlights (`v0.6.0`)

- **Strict Three-Model Pool (`DeepSeek-Flash`, `GLM-5.4`, `Qwen4-Max`)**: Rejects unverified, legacy, or opaque tier aliases (`Auto`, `Ultimate`, `Fast`, etc.) pre-flight.
- **Fail-Loud Reasoning Effort**: Explicitly validates every model's supported effort pre-flight AND verifies `reasoningEffort` in the native Qoder transcript post-round (zero silent downgrades).
  - `DeepSeek-Flash` (`0.1x`): defaults to `high` (`600s`), supports `--hard` (`max`, auto-widened to `900s`).
  - `GLM-5.4` (`0.8x`): locked strictly to `high` (`1200s`) to prevent runaway marathon thinking.
  - `Qwen4-Max` (`0.4x`): defaults to `high` (`480s`), supports `--hard` / `--reviewer-hard` (`xhigh`).
- **True Tool-Level Read-Only Isolation**: Stage 2 reviewers and read-only routes (`security_and_review`, `explore_and_spec`) run with `Read,Glob,Grep` only plus a post-round SHA-256 zero-diff git gate.
- **Anti-Self-Review & Double-Fallback Circuit Breaker**: Guarantees `actual_reviewer != actual_executor` and escalates immediately (`ESCALATED_FALLBACK_CONFLICT`, exit `7`) instead of self-reviewing.
- **Rework & Non-Delivery Efficiency Pack (`v0.6.0`)**:
  - **Blocking-only fix feedback**: Strips advisory `P3` notes from fix rounds (`P0`/`P1`/`P2` only) while preserving full findings in `RelayReport`.
  - **Warm Stage 2 re-review (`--resume`)**: Resumes the reviewer's read-only session with only the incremental fix diff and an anti-goalpost-shifting rule, with automatic one-shot cold-start degrade on session errors.
  - **Pre-injected `--verify-cmd` & Fail-Fast preflight**: Injects local verification commands into Stage 1, restates `--allow`/`--deny` scope in fix rounds, and surfaces `in_scope_files` / `out_of_scope_files` on `GATE_FAILED`.
  - **One-turn trailer clarification**: Recovers omitted `REVIEW_VERDICT:` trailers in one cheap read-only turn without bypassing blocking-finding guards.
  - **`reply <run_id>` resume command**: Resumes `NEED_INPUT` / paused jobs in their native session with cumulative credit deduplication.
- **Native `relaypass >= 1.6.0` Interoperability**: Writes schema-valid `job.json` + `events.jsonl` (`--stream-events`), supports content gates (`--block-secrets`, `--max-files-changed`, `--max-diff-lines`), 6 default concurrent slots (`max_concurrent = 6`, overridable via `RELAYPASS_QODER_MAX_CONCURRENT`), and pairs directly with `relaypass apply`, `watch --job`, `report --format html|sarif`, `stats`, `revert`, and `doctor --fix`.

## Six-Route Matrix

| Route (`--task-type`) | Mode | Executor | Exec Fallback | Reviewer (Read-Only) | Review Fallback | Skip Review |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `backend_and_debug` *(default)* | `edit` | `DeepSeek-Flash` | `GLM-5.4` | `Qwen4-Max` | `GLM-5.4` | `--skip-review` |
| `frontend_and_scripts` | `edit` | `DeepSeek-Flash` | `Qwen4-Max` | `Qwen4-Max` *(auto-switches to `GLM-5.4` on exec fallback)* | `GLM-5.4` | `--skip-review` |
| `perf_and_greenfield` | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `DeepSeek-Flash` | `--skip-review` |
| `scientific_core` | `edit` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **Forbidden** |
| `security_and_review` | `read_only` | `GLM-5.4` | `DeepSeek-Flash` | `Qwen4-Max` | `GLM-5.4` | **Forbidden** |
| `explore_and_spec` | `read_only` | `Qwen4-Max` | `DeepSeek-Flash` | *(none)* | — | — |

## Installation

Requires Python `>= 3.11`, [`relaypass >= 1.6.0`](https://pypi.org/project/relaypass/), and a local authenticated `qodercli` binary.

```bash
# Install directly from GitHub
pip install git+https://github.com/YOIMIYA66/relaypass-qoder.git

# Or editable install from a local clone
git clone https://github.com/YOIMIYA66/relaypass-qoder.git
cd relaypass-qoder
pip install -e .
```

## Quick Start

```bash
# 1. Verify local qodercli binary and the three allowed models
relaypass-qoder probe --pretty

# 2. Inspect active routes, timeouts, and concurrency policy
relaypass-qoder routes --pretty

# 3. Dispatch a scoped edit task with local verification & content gates
relaypass-qoder run \
  --cwd /path/to/repo \
  --task-type backend_and_debug \
  --allow "src/app.py" --allow "tests/test_app.py" \
  --block-secrets --max-files-changed 10 \
  --verify-cmd "python -m pytest -q tests/test_app.py" \
  --brief "Fix edge-case handling in parse_config() and add regression tests." \
  --stream-events --pretty

# 4. Resume a NEED_INPUT run in the same native session
relaypass-qoder reply <run_id> --message "Use strict mode for unknown keys." --stream-events --pretty

# 5. Inspect trial telemetry & JobStore stats
relaypass-qoder stats --include-store --days 30 --pretty

# 6. Preview or prune old job artifacts
relaypass-qoder prune --keep-last 20 --dry-run --pretty
```

## Agent Skill Integration

This repository bundles an agent skill at [`skills/relaypass-qoder/SKILL.md`](skills/relaypass-qoder/SKILL.md). Copy or symlink `skills/relaypass-qoder/` into your coding agent's skills directory (for example `~/.gemini/config/skills/relaypass-qoder/` or `~/.agents/skills/relaypass-qoder/`) so your Coordinator agent follows the six-route decision tree and dispatch guardrails automatically.

## Configuration & Environment Variables

- `RELAYPASS_QODER_PROFILE`: Override the TOML profile path (also auto-checks `~/.config/relaypass-qoder/qoder-cn-flagships.toml` before falling back to the packaged profile).
- `RELAYPASS_QODER_STATE_DIR`: Override state directory (default: `~/.config/relaypass-qoder/state`).
- `RELAYPASS_QODER_TRIAL_LOG`: Override trial telemetry JSONL path (default: `<state_dir>/../trial_metrics.jsonl`).
- `RELAYPASS_QODER_MAX_CONCURRENT`: Override max concurrent slots (`>= 1`, default from profile: `6`).

## Exit Codes

| Exit Code | `status` | Meaning |
| :---: | :--- | :--- |
| `0` | `READY_FOR_COORDINATOR` | Passed gate, verify, and review (or read-only audit delivered) |
| `1` | `error` | Invalid args, disallowed model, unsupported/downgraded effort, or runtime error |
| `2` | `NEED_INPUT` | Worker asked a clarification question (resume via `relaypass-qoder reply <run_id>`) |
| `3` | `BLOCKED` | Worker hit a hard blocker |
| `4` | `ESCALATED_*` | Max fix rounds reached or executor/reviewer fallback exhausted |
| `5` | `GATE_FAILED` | Mechanical safety gate violation (scope, deny, secret, diff/file limit, or readonly write) |
| `6` | `VERIFY_FAILED` | Local verification commands failed after auto-fix |
| `7` | `ESCALATED_FALLBACK_CONFLICT` | Double fallback would self-review; escalated straight to Coordinator |

## Development

```bash
pip install -e . pytest ruff build
ruff check relaypass_qoder tests
python -B -X utf8 -m pytest -q
```

## License

[MIT](LICENSE)
