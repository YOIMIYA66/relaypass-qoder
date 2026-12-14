"""Local verification commands, terminal gate evaluation, and report finalization helpers for relaypass-Qoder."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from relaypass.policy import capture_snapshot, evaluate_gate, format_verify_failure

from .context import RunContext
from .reporting import (
    _format_verify_finding,
    _gate_error_info,
    finalize_report,
)


def evaluate_terminal_gate(
    ctx: RunContext,
    baseline: Any,
    *,
    reviewer: bool,
    prior_touched: list[str] | None = None,
) -> tuple[Any, list[str]]:
    after = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
    peers = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
    gate = evaluate_gate(
        baseline,
        after,
        role="readonly" if reviewer else ctx.slot_role,
        allow_globs=None if reviewer else ctx.allow_list,
        deny_globs=ctx.deny_list,
        forbid_commit=True if reviewer else ctx.forbid_commit,
        allow_non_git=ctx.allow_non_git,
        ignore_peer_globs=peers,
        cwd=None if reviewer else ctx.exec_cwd,
        max_files_changed=None if reviewer else ctx.eff_max_files,
        max_diff_lines=None if reviewer else ctx.eff_max_diff,
        block_secrets=False if reviewer else ctx.eff_block_secrets,
    )
    touched = sorted(set(prior_touched or []) | set(gate.touched_files))
    return gate, touched


def finalize_terminal(
    ctx: RunContext,
    *,
    status: str,
    baseline: Any,
    reviewer: bool = False,
    **report_kwargs: Any,
) -> dict[str, Any]:
    gate, touched = evaluate_terminal_gate(
        ctx,
        baseline,
        reviewer=reviewer,
        prior_touched=report_kwargs.get("touched_files"),
    )
    report_kwargs["touched_files"] = touched
    if not gate.passed:
        status = "GATE_FAILED"
        report_kwargs["findings"] = list(gate.violations)
        report_kwargs["error_info"] = _gate_error_info(
            list(gate.violations),
            touched,
            allow_globs=ctx.allow_list,
            deny_globs=ctx.deny_list,
            role="readonly" if reviewer else ctx.slot_role,
        )
    return finalize_report(ctx, status=status, **report_kwargs)


def run_and_save_verify(ctx: RunContext) -> Any:
    ctx.emit_phase("verify_started", commands_count=len(ctx.verify_list))
    vr = ctx.run_verify_fn(ctx.exec_cwd, ctx.verify_list, timeout=int(ctx.verify_timeout))
    verify_dict = vr.to_dict()
    ctx.last_verify_dict = verify_dict
    vp = ctx.store.round_dir(ctx.rid, max(1, ctx.round_seq)) / "verify.json"
    vp.write_text(json.dumps(verify_dict, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    ctx.verify_log = str(vp)
    if ctx.job_record is not None:
        verify_results = list(verify_dict.get("results") or [])
        failed_cmds = [str(item["command"]) for item in verify_results if not item.get("passed")]
        ctx.job_record["last_verify"] = {
            "passed": bool(vr.passed),
            "commands_count": len(verify_results),
            "failed_commands": failed_cmds,
            "report_path": ctx.verify_log,
            "results": verify_results,
        }
        ctx.store.save_job(ctx.job_record)
    ctx.emit_phase(
        "verify_completed",
        passed=bool(vr.passed),
        commands_count=len(vr.results),
        failed_count=sum(1 for item in vr.results if not item.get("passed")),
    )
    return vr


def run_verify_and_gate(
    ctx: RunContext,
    *,
    review_status: str,
    reviewer_meta_arg: dict[str, Any] | None = None,
    review_summary_arg: str = "",
    inferred_verdict_arg: bool = False,
) -> tuple[Any, dict[str, Any] | None]:
    peer_before_verify = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
    vr = run_and_save_verify(ctx)
    after_verify = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
    peer_after_verify = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
    vgate = evaluate_gate(
        ctx.initial_snap,
        after_verify,
        role=ctx.slot_role,
        allow_globs=ctx.allow_list,
        deny_globs=ctx.deny_list,
        forbid_commit=ctx.forbid_commit,
        allow_non_git=ctx.allow_non_git,
        ignore_peer_globs=sorted(set(peer_before_verify) | set(peer_after_verify)),
        cwd=ctx.exec_cwd,
        max_files_changed=ctx.eff_max_files,
        max_diff_lines=ctx.eff_max_diff,
        block_secrets=ctx.eff_block_secrets,
    )
    ctx.exec_gate_touched = list(vgate.touched_files)
    ctx.emit_phase(
        "gate_checked",
        round_index=max(1, ctx.round_seq),
        role=ctx.slot_role,
        stage="verify",
        passed=bool(vgate.passed),
        touched_count=len(vgate.touched_files),
        violations_count=len(vgate.violations),
    )
    if not vgate.passed:
        gate_findings = list(vgate.violations)
        if not vr.passed:
            gate_findings.append(_format_verify_finding(format_verify_failure(vr)))
        return vr, finalize_report(
            ctx,
            status="GATE_FAILED",
            review_status=review_status,
            first_pass_ok=False,
            executor_meta=ctx.executor_meta,
            reviewer_meta=reviewer_meta_arg,
            touched_files=ctx.exec_gate_touched,
            findings=gate_findings,
            executor_summary=ctx.exec_parsed_summary,
            review_summary=review_summary_arg,
            inferred_verdict=inferred_verdict_arg,
            error_info=_gate_error_info(
                list(vgate.violations),
                list(vgate.touched_files),
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                role=ctx.slot_role,
            ),
        )
    return vr, None


def run_pre_review_verify_loop(
    ctx: RunContext,
    *,
    run_fix_fn: Callable[..., tuple[bool, dict[str, Any] | None]],
) -> dict[str, Any] | None:
    while ctx.route.permission_mode == "edit" and ctx.verify_list:
        ctx.progress(f"Local verify running {len(ctx.verify_list)} command(s)...")
        vr, gate_early = run_verify_and_gate(ctx, review_status="NONE")
        if gate_early is not None:
            return gate_early
        if vr.passed:
            ctx.progress("Local verify -> PASS")
            return None
        ctx.progress("Local verify -> FAIL")
        fail_msg = "Local verification commands failed:\n\n" + format_verify_failure(vr)
        ok_fix, early = run_fix_fn(ctx, fail_msg, reason="verify_failed")
        if early is not None:
            return early
        if not ok_fix:
            return finalize_report(
                ctx,
                status="VERIFY_FAILED",
                review_status="NONE",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=None,
                touched_files=ctx.exec_gate_touched,
                findings=[_format_verify_finding(fail_msg)]
                + ([ctx.fix_unavailable_reason] if ctx.fix_unavailable_reason else []),
                executor_summary=ctx.exec_parsed_summary,
                error_info=(
                    {"code": "fix_unavailable", "message": ctx.fix_unavailable_reason}
                    if ctx.fix_unavailable_reason
                    else None
                ),
            )
    return None
