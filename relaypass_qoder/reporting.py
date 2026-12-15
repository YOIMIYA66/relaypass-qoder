"""Report formatting, findings capping, and round-artifact persistence helpers for relaypass-Qoder."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relaypass.core import RelayError, RoundResult, extract_blocking_findings, utc_now
from relaypass.policy import export_worktree_patch, matches_any, remove_worktree

from . import __version__
from .telemetry import (
    _build_credits_summary,
    _extract_partial_stream_telemetry,
    _result_permission_denials,
    _unaccounted_timeout_rounds,
)

if TYPE_CHECKING:
    from .context import RunContext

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


def _sync_current_patch(ctx: RunContext, touched_files: list[str]) -> str | None:
    patch_file = ctx.run_dir / "changes.patch"
    if touched_files:
        ctx.patch_path = export_worktree_patch(ctx.exec_cwd, touched_files, patch_file)
    else:
        ctx.patch_path = None
    if ctx.patch_path is None:
        with contextlib.suppress(OSError):
            patch_file.unlink(missing_ok=True)
    return ctx.patch_path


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


def record_job_round(
    ctx: RunContext,
    rdir: Path,
    *,
    round_index: int,
    kind: str,
    result: RoundResult,
    parsed_dict: dict[str, Any],
    gate_obj: Any,
    delta_credits: float | None,
    response_path: str,
    review_summary_entry: dict[str, Any] | None = None,
) -> None:
    if ctx.job_record is None:
        return
    gate_dict = gate_obj.to_dict() if hasattr(gate_obj, "to_dict") else dict(gate_obj)
    record = {
        "round_index": round_index,
        "kind": kind,
        "timestamp": utc_now(),
        "backend": result.backend,
        "model": result.model,
        "effort": result.effort,
        "role": result.role,
        "native_session_id": result.native_session_id,
        "exit_code": int(result.exit_code),
        "duration_ms": max(0, result.duration_ms),
        "credits": delta_credits,
        "cost_usd": result.cost_usd,
        "num_turns": result.num_turns,
        "native_model_keys": list(result.native_model_keys),
        "verified_effort": result.verified_effort,
        "transcript_path": result.transcript_path,
        "warnings": list(result.warnings),
        "parsed": parsed_dict,
        "gate": gate_dict,
        "prompt_path": str(rdir / "prompt.md"),
        "response_path": response_path,
        "artifacts_dir": str(rdir),
    }
    with contextlib.suppress(OSError):
        (rdir / "summary.json").write_text(
            json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )
    ctx.job_record["rounds"].append(record)
    ctx.job_record["credits_summary"] = _build_credits_summary(ctx.job_record["rounds"])
    if kind in ("start", "reply") and result.native_session_id:
        ctx.job_record["native_session_id"] = result.native_session_id
    if review_summary_entry is not None:
        ctx.job_record["last_review"] = review_summary_entry
    ctx.store.save_job(ctx.job_record)


def record_failed_round(
    ctx: RunContext,
    rdir: Path,
    *,
    round_index: int,
    model: str | None,
    effort: str | None,
    role: str | None,
    prompt: str,
    exc: RelayError,
    delta_credits: float | None,
    duration_ms: int,
    resume_session_id: str | None,
    result: RoundResult | None = None,
) -> None:
    if ctx.job_record is None:
        return
    details = exc.details or {}
    if exc.code == "qoder_timeout":
        status = kind = "timeout"
    elif exc.code == "qoder_max_turns_exceeded":
        status = kind = "max_turns"
    else:
        status = kind = "error"
    telemetry = _extract_partial_stream_telemetry(exc, rdir)
    perm_denials = telemetry["permission_denials_count"]
    if result is not None:
        perm_denials = max(perm_denials, _result_permission_denials(result))
    raw_exit = details.get("exit_code")
    if result is not None:
        exit_code = int(result.exit_code)
    else:
        try:
            exit_code = int(raw_exit) if raw_exit is not None else -1
        except (TypeError, ValueError):
            exit_code = -1
    native_sid = details.get("native_session_id")
    if not isinstance(native_sid, str) or not native_sid:
        native_sid = resume_session_id

    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "prompt.md").write_text(prompt, encoding="utf-8", newline="\n")
    response_path = ""
    if result is not None and result.response_text:
        response_path = str(rdir / "response.md")
        (rdir / "response.md").write_text(result.response_text, encoding="utf-8", newline="\n")
    meta = {
        "status": status,
        "error_code": exc.code,
        "error_message": exc.message,
        "duration_ms": max(0, int(duration_ms)),
        "credits": delta_credits,
        "native_session_id": native_sid,
        "assistant_turns": telemetry["assistant_turns"],
        "tool_calls": telemetry["tool_calls"],
        "last_tool": telemetry["last_tool"],
        "stdout_bytes": telemetry["stdout_bytes"],
        "permission_denials_count": perm_denials,
    }
    with contextlib.suppress(OSError):
        (rdir / "meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
        )

    record = {
        "round_index": round_index,
        "kind": kind,
        "timestamp": utc_now(),
        "backend": "qoder",
        "model": (result.model if result is not None else model) or "",
        "effort": (result.effort or effort) if result is not None else effort,
        "role": (result.role if result is not None else role) or "worker",
        "native_session_id": native_sid,
        "exit_code": exit_code,
        "duration_ms": max(0, int(duration_ms)),
        "credits": delta_credits,
        "cost_usd": result.cost_usd if result is not None else None,
        "num_turns": (
            result.num_turns
            if result is not None and result.num_turns is not None
            else telemetry["assistant_turns"]
        ),
        "native_model_keys": list(result.native_model_keys) if result is not None else [],
        "verified_effort": result.verified_effort if result is not None else None,
        "transcript_path": result.transcript_path if result is not None else None,
        "warnings": list(result.warnings) if result is not None else [],
        "parsed": {
            "status": "ERROR",
            "inferred": True,
            "summary": exc.message[:300],
            "question": "",
            "reason": exc.code,
        },
        "gate": {},
        "prompt_path": str(rdir / "prompt.md"),
        "response_path": response_path,
        "artifacts_dir": str(rdir),
        "assistant_turns": telemetry["assistant_turns"],
        "tool_calls": telemetry["tool_calls"],
        "last_tool": telemetry["last_tool"],
        "stdout_bytes": telemetry["stdout_bytes"],
        "error_code": exc.code,
        "error_message": exc.message,
        "permission_denials_count": perm_denials,
    }
    if kind in ("timeout", "max_turns") and delta_credits is None:
        record["credits_unknown"] = True

    if ctx.ledger.attempts:
        ctx.ledger.attempts[-1].update({
            "assistant_turns": telemetry["assistant_turns"],
            "tool_calls": telemetry["tool_calls"],
            "last_tool": telemetry["last_tool"],
            "stdout_bytes": telemetry["stdout_bytes"],
            "error_code": exc.code,
            "error_message": exc.message,
            "permission_denials_count": perm_denials,
        })

    ctx.job_record["rounds"].append(record)
    ctx.job_record["credits_summary"] = _build_credits_summary(ctx.job_record["rounds"])
    ctx.store.save_job(ctx.job_record)


def finalize_report(
    ctx: RunContext,
    *,
    status: str,
    review_status: str,
    first_pass_ok: bool,
    executor_meta: dict[str, Any] | None,
    reviewer_meta: dict[str, Any] | None,
    touched_files: list[str],
    findings: list[str],
    review_summary: str = "",
    executor_summary: str = "",
    error_info: dict[str, Any] | None = None,
    inferred_verdict: bool = False,
) -> dict[str, Any]:
    _sync_current_patch(ctx, touched_files)
    diff_stat = _git_diff_stat(ctx.exec_cwd, touched_files)
    verify_compact, _ = _format_verify_compact(ctx.last_verify_dict)
    wall_ms = round((time.perf_counter() - ctx.t_start) * 1000)
    primary_pass_ok = bool(first_pass_ok and not ctx.fallback_events)
    report_path = ctx.run_dir / "relay_report.json"
    report: dict[str, Any] = {
        "run_id": ctx.rid,
        "version": __version__,
        "task_type": ctx.route.name,
        "permission_mode": ctx.route.permission_mode,
        "status": status,
        "review_status": review_status,
        "first_pass_ok": first_pass_ok,
        "primary_pass_ok": primary_pass_ok,
        "inferred_verdict": bool(inferred_verdict),
        "fix_rounds": ctx.fix_rounds,
        "wall_clock_ms": wall_ms,
        "cwd": str(ctx.exec_cwd),
        "source_cwd": ctx.report_source_cwd,
        "worktree_path": ctx.report_worktree_path,
        "executor": executor_meta,
        "reviewer": reviewer_meta,
        "executor_summary": executor_summary,
        "review_summary": review_summary,
        "findings": _cap_display_findings(list(findings)),
        "touched_files": touched_files,
        "diff_stat": diff_stat,
        "patch_path": ctx.patch_path,
        "verify": verify_compact,
        "fallback_events": ctx.fallback_events,
        "attempts": ctx.ledger.attempts,
        "permission_denials_count": ctx.ledger.total_permission_denials(),
        "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(ctx.ledger.attempts),
        "failed_credits": ctx.ledger.failed_credits_sum if ctx.ledger.has_failed_credits else None,
        "failed_duration_ms": ctx.ledger.failed_duration_ms,
        "audit_delivered": bool(
            ctx.route.permission_mode == "read_only" and review_status in ("PASS", "CHANGES_REQUESTED")
        ),
        "review_pass_first_try": bool(review_status == "PASS" and ctx.fix_rounds == 0),
        "error": error_info,
        "preflight_warnings": list(ctx.preflight_warnings),
        "artifacts": {
            "run_dir": str(ctx.run_dir),
            "executor_log": ctx.executor_log,
            "reviewer_log": ctx.reviewer_log,
            "verify_log": ctx.verify_log,
            "events_log": str(ctx.events_log_path),
            "report_path": str(report_path),
            "trial_log": str(ctx.tlog),
        },
    }
    tmp_report = report_path.with_name(f"{report_path.name}.{os.getpid()}.tmp")
    try:
        tmp_report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp_report, report_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_report.unlink(missing_ok=True)
        raise
    if ctx.job_record is not None:
        state_map = {
            "READY_FOR_COORDINATOR": "ready_for_final_review",
            "GATE_FAILED": "gate_failed",
            "NEED_INPUT": "need_input",
            "BLOCKED": "blocked",
            "VERIFY_FAILED": "verify_failed",
        }
        ctx.job_record["state"] = state_map.get(status, status.lower())
        ctx.job_record["touched_files"] = list(touched_files)
        ctx.job_record["patch_path"] = ctx.patch_path
        if executor_meta:
            ctx.job_record["model"] = executor_meta.get("model") or ctx.job_record["model"]
            ctx.job_record["effort"] = executor_meta.get("effort") or ctx.job_record["effort"]
        ctx.job_record["last_error"] = error_info
        ctx.store.save_job(ctx.job_record)
    ctx.emit_phase(
        "completed",
        state=ctx.job_record["state"] if ctx.job_record is not None else status.lower(),
        status=status,
        review_status=review_status,
        operation="reply" if ctx.reply_mode else "run",
        rounds_count=len(ctx.job_record["rounds"]) if ctx.job_record is not None else ctx.round_seq,
    )
    ctx.finalized = True
    try:
        ctx.append_trial_metric_fn(ctx.tlog, report)
    except (OSError, RelayError) as exc:
        ctx.progress(f"warning: failed to append trial metric to {ctx.tlog}: {exc}")
    return report


def handle_unhandled_exception(
    ctx: RunContext,
    exc: BaseException,
    *,
    evaluate_gate_fn: Callable[..., tuple[Any, list[str]]],
) -> None:
    if ctx.job_record is not None and not ctx.finalized:
        error_info = exc.to_dict() if isinstance(exc, RelayError) else {"code": "unexpected_error", "message": str(exc)}
        gate_failed = False
        if ctx.active_gate_baseline is not None:
            with contextlib.suppress(Exception):
                err_gate, err_touched = evaluate_gate_fn(
                    ctx,
                    ctx.active_gate_baseline,
                    reviewer=ctx.active_gate_reviewer,
                    prior_touched=ctx.exec_gate_touched if ctx.active_gate_reviewer else [],
                )
                ctx.job_record["touched_files"] = err_touched
                _sync_current_patch(ctx, err_touched)
                ctx.job_record["patch_path"] = ctx.patch_path
                if not err_gate.passed:
                    gate_failed = True
                    error_info = _gate_error_info(
                        list(err_gate.violations),
                        err_touched,
                        allow_globs=ctx.allow_list,
                        deny_globs=ctx.deny_list,
                        role="readonly" if ctx.active_gate_reviewer else ctx.slot_role,
                    )
                    ctx.job_record["last_error"] = error_info
        ctx.job_record["state"] = "gate_failed" if gate_failed else "error"
        if not gate_failed:
            ctx.job_record["last_error"] = error_info
        with contextlib.suppress(Exception):
            ctx.store.save_job(ctx.job_record)
        with contextlib.suppress(Exception):
            ctx.emit_phase(
                "completed",
                state=ctx.job_record["state"],
                status="GATE_FAILED" if gate_failed else "ERROR",
                review_status=ctx.active_review_status,
                operation="reply" if ctx.reply_mode else "run",
                rounds_count=len(ctx.job_record["rounds"]),
            )
        if ctx.worktree_info:
            with contextlib.suppress(Exception):
                remove_worktree(ctx.source_cwd, Path(ctx.worktree_info["worktree_path"]))
        error_report = {
            "run_id": ctx.rid,
            "task_type": ctx.route.name,
            "permission_mode": ctx.route.permission_mode,
            "status": "ERROR",
            "review_status": ctx.active_review_status,
            "first_pass_ok": False,
            "primary_pass_ok": False,
            "inferred_verdict": bool(ctx.active_inferred_verdict),
            "fix_rounds": ctx.fix_rounds,
            "wall_clock_ms": round((time.perf_counter() - ctx.t_start) * 1000),
            "executor": ctx.executor_meta,
            "reviewer": ctx.reviewer_meta,
            "fallback_events": ctx.fallback_events,
            "attempts": ctx.ledger.attempts,
            "permission_denials_count": ctx.ledger.total_permission_denials(),
            "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(ctx.ledger.attempts),
            "failed_credits": ctx.ledger.failed_credits_sum if ctx.ledger.has_failed_credits else None,
            "failed_duration_ms": ctx.ledger.failed_duration_ms,
            "error": error_info,
            "preflight_warnings": list(ctx.preflight_warnings),
        }
        try:
            ctx.append_trial_metric_fn(ctx.tlog, error_report)
        except (OSError, RelayError):
            pass
    elif ctx.worktree_info and not ctx.finalized:
        with contextlib.suppress(Exception):
            remove_worktree(ctx.source_cwd, Path(ctx.worktree_info["worktree_path"]))
