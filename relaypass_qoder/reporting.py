"""Report formatting, findings capping, and round-artifact persistence helpers for relaypass-Qoder."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from relaypass.core import RoundResult, extract_blocking_findings
from relaypass.policy import matches_any

_blocking_findings = extract_blocking_findings
_REPORT_FINDINGS_CAP = 20


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _cap_display_findings(findings: list[str], *, limit: int = _REPORT_FINDINGS_CAP) -> list[str]:
    """Keep all blocking P0-P2 findings first, filling any remaining display slots with advisories."""
    unique = _dedupe_preserve_order(list(findings))
    if len(unique) <= limit:
        return unique
    blocking = _blocking_findings(unique)
    if not blocking:
        return unique[:limit]
    blocking_set = set(blocking)
    advisories = [item for item in unique if item not in blocking_set]
    remaining = max(0, limit - len(blocking))
    return blocking + advisories[:remaining]


def _progress(quiet: bool, msg: str) -> None:
    if not quiet:
        sys.stderr.write(f"[relaypass-qoder] {msg}\n")
        sys.stderr.flush()


def _git_diff_stat(cwd: Path, touched_files: list[str]) -> str:
    if not touched_files:
        return ""
    try:
        r = subprocess.run(
            ["git", "-C", str(cwd), "--literal-pathspecs", "diff", "--stat", "HEAD", "--", *touched_files],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        stat_txt = (r.stdout or "").strip()
        r_un = subprocess.run(
            ["git", "-C", str(cwd), "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *touched_files],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        untracked = [x for x in (r_un.stdout or "").split("\0") if x]
        if untracked:
            extra = "\n".join(f" {p} (new untracked file)" for p in untracked)
            stat_txt = f"{stat_txt}\n{extra}".strip()
        return stat_txt
    except (OSError, subprocess.SubprocessError):
        return ""


def _gate_error_info(
    violations: list[str],
    touched_files: list[str],
    *,
    allow_globs: list[str],
    deny_globs: list[str],
    role: str,
) -> dict[str, Any]:
    info: dict[str, Any] = {"code": "gate_failed", "message": "; ".join(violations)}
    if allow_globs and role != "readonly":
        in_scope: list[str] = []
        out_of_scope: list[str] = []
        for rel in touched_files:
            if matches_any(rel, allow_globs) and not matches_any(rel, deny_globs):
                in_scope.append(rel)
            else:
                out_of_scope.append(rel)
        info["gate_details"] = {"in_scope_files": in_scope, "out_of_scope_files": out_of_scope}
    return info


def _save_round_files(round_dir: Path, prompt: str, result: RoundResult) -> str:
    round_dir.mkdir(parents=True, exist_ok=True)
    (round_dir / "prompt.md").write_text(prompt, encoding="utf-8", newline="\n")
    resp_path = round_dir / "response.md"
    resp_path.write_text(result.response_text, encoding="utf-8", newline="\n")
    meta = {
        "backend": result.backend,
        "model": result.model,
        "effort": result.effort,
        "verified_effort": result.verified_effort,
        "role": result.role,
        "native_session_id": result.native_session_id,
        "duration_ms": result.duration_ms,
        "credits": result.credits,
        "warnings": result.warnings,
        "transcript_path": result.transcript_path,
    }
    (round_dir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return str(resp_path)


def _format_verify_finding(text: str, *, max_chars: int = 2400) -> str:
    """Keep both command header and failure tail when verify output exceeds finding budget."""
    if len(text) <= max_chars:
        return text
    marker = f"\n... [truncated {len(text) - max_chars} chars] ...\n"
    budget = max(64, max_chars - len(marker))
    head_len = int(budget * 0.38)
    tail_len = budget - head_len
    return text[:head_len].rstrip() + marker + text[-tail_len:].lstrip()


def _format_verify_compact(vr_dict: dict[str, Any] | None) -> tuple[list[dict[str, Any]], str]:
    if not vr_dict:
        return [], ""
    compact: list[dict[str, Any]] = []
    lines: list[str] = []
    for item in vr_dict.get("results") or []:
        tail = [
            ln.strip()
            for ln in (item.get("stdout_tail") or item.get("stderr_tail") or "").splitlines()
            if ln.strip()
        ]
        summary = tail[-1] if tail else ""
        compact.append({
            "command": item["command"],
            "passed": bool(item["passed"]),
            "exit_code": item["exit_code"],
            "timed_out": bool(item["timed_out"]),
            "duration_ms": item["duration_ms"],
            "summary": summary[:300],
        })
        status = "PASS" if item["passed"] else f"FAIL(exit={item['exit_code']})"
        lines.append(f"- `{item['command']}` -> {status}: {summary[:240]}")
    return compact, "\n".join(lines)
