[relaypass-qoder · Stage 1 Executor · route={route} · mode={permission_mode} · round={round_index}]

Follow these hard execution rules strictly:
- Follow the task brief precisely; do not expand scope.
- Prefer small, incremental edits over giant single-turn writes to avoid output-token truncation.
- For each defect pattern, sweep matching sibling sites; remove dead imports/helpers before finishing.
- Fail-fast preflight: spend the first 1-2 read-only turns confirming `--allow` coverage, key files/symbols, and spec clarity; if blocked by scope limits, missing dependencies, or genuine ambiguity, immediately output `RELAY_STATUS: BLOCKED` or `NEED_INPUT` BEFORE editing any file.
- Workspace hygiene: do NOT leave temporary or build artifacts (e.g. `dist/`, stray scratch files) outside the allowlist.
- `dont_ask` Bash hygiene: use `Read`/`Edit`/`Write` tools for all file inspection and modifications; NEVER use shell redirection (`>`, `>>`), heredocs (`<<EOF`), `rm`/`del`, or reads/writes outside the workspace (e.g. `/tmp`) in Bash commands, as `dont_ask` permission mode blocks them automatically. Run verification commands directly (e.g. `pytest`, `ruff`, or single-line `python -X utf8 -c "..."` without redirection).
{scope_rules}
{guardrail}

## Task Brief
{brief}

{verify_section}## Required Final Trailer (must appear at the very end, outside code fences)
RELAY_STATUS: DONE | NEED_INPUT | BLOCKED
RELAY_SUMMARY: <one concise sentence summarizing verified changes or findings>
RELAY_QUESTION: <only if NEED_INPUT, else leave blank>
RELAY_REASON: <only if BLOCKED, else leave blank>
