"""Stage 1 executor execution, fallback handoff, reply mode, and fix-round helpers for relaypass-Qoder."""

from __future__ import annotations

from typing import Any

from relaypass.core import RelayError, parse_turn_response
from relaypass.policy import capture_snapshot, compute_delta, evaluate_gate, filter_peer_delta

from .context import RunContext
from .prompt_builder import (
    _build_executor_prompt,
    _build_fallback_handoff_brief,
    _build_fix_round_prompt,
    _build_reply_prompt,
)
from .recovery import (
    RECOVERABLE_FALLBACK_CODES,
    _raise_deferred_effort_error,
    run_round_resilient,
    verify_round_effort,
)
from .reporting import (
    _gate_error_info,
    _git_diff_stat,
    _save_round_files,
    record_job_round,
)
from .telemetry import _is_number
from .verification import finalize_report, finalize_terminal


def run_stage1_executor(ctx: RunContext) -> dict[str, Any] | None:
    if ctx.reply_mode:
        assert ctx.reply_model is not None
        exec_candidates: list[tuple[str, str | None]] = [(ctx.reply_model, ctx.exec_eff_primary)]
    else:
        exec_candidates = [(ctx.route.executor, ctx.exec_eff_primary)]
        if (
            ctx.route.executor_fallback
            and (ctx.exec_eff_fallback or ctx.exec_fb_deferred)
            and ctx.profile.policy.max_executor_fallbacks >= 1
        ):
            exec_candidates.append((ctx.route.executor_fallback, ctx.exec_eff_fallback))

    last_exec_err: RelayError | None = None

    for idx, (cand_model, cand_eff) in enumerate(exec_candidates):
        if cand_eff is None:
            _raise_deferred_effort_error(ctx.profile, cand_model, requested=ctx.effort, flag="--hard")
        assert cand_eff is not None
        ctx.round_seq += 1
        rdir = ctx.store.round_dir(ctx.rid, ctx.round_seq)
        peer_before = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
        cand_brief = ctx.brief
        if idx > 0 and ctx.route.permission_mode == "edit":
            partial_snap = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
            partial_files = filter_peer_delta(
                compute_delta(ctx.initial_snap, partial_snap),
                role=ctx.slot_role,
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                ignore_peer_globs=peer_before,
            )
            if partial_files:
                pstat = _git_diff_stat(ctx.exec_cwd, partial_files)
                cand_brief = _build_fallback_handoff_brief(
                    ctx.brief,
                    previous_model=exec_candidates[idx - 1][0],
                    error_code=last_exec_err.code if last_exec_err else "failed",
                    partial_files=partial_files,
                    diff_stat=pstat,
                )
        if ctx.reply_mode:
            prompt = _build_reply_prompt(
                ctx.reply_message,
                route=ctx.route,
                round_index=ctx.round_seq,
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                audit_logs=ctx.audit_list,
                forbid_commit=ctx.forbid_commit,
                verify_cmds=ctx.verify_list,
            )
            resume_sid = ctx.reply_resume_sid
            ctx.progress(
                f"Reply ({ctx.route.name}): resuming {cand_model} (effort={cand_eff})...",
            )
        else:
            prompt = _build_executor_prompt(
                cand_brief,
                route=ctx.route,
                round_index=ctx.round_seq,
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                audit_logs=ctx.audit_list,
                forbid_commit=ctx.forbid_commit,
                verify_cmds=ctx.verify_list,
            )
            resume_sid = None
            ctx.progress(
                f"Stage 1 ({ctx.route.name}): {cand_model} (effort={cand_eff}, mode={ctx.route.permission_mode})..."
            )
        ctx.emit_phase(
            "worker_started",
            round_index=ctx.round_seq,
            role=ctx.slot_role,
            backend="qoder",
            model=cand_model,
            effort=cand_eff,
            resuming=bool(resume_sid),
        )
        try:
            outcome = run_round_resilient(
                ctx,
                label=f"Stage 1 {cand_model}",
                stage="executor",
                round_index=ctx.round_seq,
                prompt=prompt,
                cwd=ctx.exec_cwd,
                role=ctx.slot_role,
                model=cand_model,
                effort=cand_eff,
                resume_session_id=resume_sid,
                round_dir=rdir,
                timeout=ctx.calls.timeout_for(cand_model, effort=cand_eff),
                binary=ctx.calls.binary,
                max_output_tokens=ctx.calls.max_output_tokens,
                max_model_request_retries=ctx.calls.max_model_request_retries,
            )
            res, rdir, active_prompt = outcome.result, outcome.round_dir, outcome.prompt
            verify_round_effort(
                ctx,
                result=res,
                requested_effort=cand_eff,
                round_dir=rdir,
                round_index=outcome.round_index,
                prompt=active_prompt,
                resume_session_id=res.native_session_id or resume_sid,
            )
            saved_response_path = _save_round_files(rdir, active_prompt, res)
            ctx.executor_log = saved_response_path
            after_round = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
            peer_after = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
            # Gate against initial_snap so partial edits from an earlier timed-out
            # candidate are still mechanically gated and preserved in diff/patch/review.
            gate = evaluate_gate(
                ctx.initial_snap,
                after_round,
                role=ctx.slot_role,
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                forbid_commit=ctx.forbid_commit,
                allow_non_git=ctx.allow_non_git,
                ignore_peer_globs=sorted(set(peer_before) | set(peer_after)),
                cwd=ctx.exec_cwd,
                max_files_changed=ctx.eff_max_files,
                max_diff_lines=ctx.eff_max_diff,
                block_secrets=ctx.eff_block_secrets,
            )
            parsed = parse_turn_response(res.response_text, role=ctx.slot_role)
            record_job_round(
                ctx,
                rdir,
                round_index=outcome.round_index,
                kind="reply" if ctx.reply_mode else "start",
                result=res,
                parsed_dict=parsed.to_dict(),
                gate_obj=gate,
                delta_credits=ctx.ledger.attempts[-1]["delta_credits"],
                response_path=saved_response_path,
            )
            ctx.emit_phase(
                "gate_checked",
                round_index=outcome.round_index,
                role=ctx.slot_role,
                passed=bool(gate.passed),
                touched_count=len(gate.touched_files),
                violations_count=len(gate.violations),
            )
            if not gate.passed:
                return finalize_report(
                    ctx,
                    status="GATE_FAILED",
                    review_status="NONE",
                    first_pass_ok=False,
                    executor_meta={
                        "model": cand_model,
                        "effort": cand_eff,
                        "verified_effort": res.verified_effort,
                        "fallback_used": idx > 0,
                        "duration_ms": res.duration_ms,
                        "credits": ctx.ledger.attempts[-1]["delta_credits"],
                        "permission_denials_count": ctx.ledger.attempts_permission_denials("executor", "fix"),
                    },
                    reviewer_meta=None,
                    touched_files=list(gate.touched_files),
                    findings=list(gate.violations),
                    error_info=_gate_error_info(
                        list(gate.violations),
                        list(gate.touched_files),
                        allow_globs=ctx.allow_list,
                        deny_globs=ctx.deny_list,
                        role=ctx.slot_role,
                    ),
                )
            ctx.actual_executor = cand_model
            ctx.actual_executor_effort = cand_eff
            ctx.actual_executor_sid = res.native_session_id
            ctx.executor_fallback_used = idx > 0
            ctx.exec_result = res
            ctx.exec_gate_touched = list(gate.touched_files)
            ctx.exec_parsed_summary = parsed.summary
            if parsed.status in ("NEED_INPUT", "BLOCKED"):
                return finalize_report(
                    ctx,
                    status=parsed.status,
                    review_status="NONE",
                    first_pass_ok=False,
                    executor_meta={
                        "model": ctx.actual_executor,
                        "effort": ctx.actual_executor_effort,
                        "verified_effort": res.verified_effort,
                        "fallback_used": ctx.executor_fallback_used,
                        "duration_ms": res.duration_ms,
                        "credits": ctx.ledger.attempts[-1]["delta_credits"],
                        "permission_denials_count": ctx.ledger.attempts_permission_denials("executor", "fix"),
                    },
                    reviewer_meta=None,
                    touched_files=ctx.exec_gate_touched,
                    findings=[parsed.question or parsed.reason] if (parsed.question or parsed.reason) else [],
                    executor_summary=ctx.exec_parsed_summary,
                )
            break
        except RelayError as exc:
            last_exec_err = exc
            if exc.code not in RECOVERABLE_FALLBACK_CODES:
                raise
            if idx + 1 < len(exec_candidates):
                next_model = exec_candidates[idx + 1][0]
                ctx.fallback_events.append({
                    "stage": "executor",
                    "from_model": cand_model,
                    "to_model": next_model,
                    "reason": exc.code,
                })
                ctx.emit_phase(
                    "fallback_triggered",
                    stage="executor",
                    from_model=cand_model,
                    to_model=next_model,
                    reason=exc.code,
                )
                ctx.progress(f"Stage 1 fallback: {cand_model} ({exc.code}) -> {next_model}")
                continue
            break

    if ctx.exec_result is None or ctx.actual_executor is None or ctx.actual_executor_effort is None:
        return finalize_terminal(
            ctx,
            status="ESCALATED_EXECUTOR_EXHAUSTED",
            baseline=ctx.initial_snap,
            review_status="NONE",
            first_pass_ok=False,
            executor_meta=None,
            reviewer_meta=None,
            touched_files=ctx.exec_gate_touched,
            findings=[],
            error_info=last_exec_err.to_dict() if last_exec_err else {"code": "executor_exhausted", "message": "Executor failed"},
        )

    ctx.executor_meta = {
        "model": ctx.actual_executor,
        "effort": ctx.actual_executor_effort,
        "verified_effort": ctx.exec_result.verified_effort,
        "fallback_used": ctx.executor_fallback_used,
        "duration_ms": ctx.exec_result.duration_ms,
        "credits": ctx.ledger.attempts[-1]["delta_credits"],
        "permission_denials_count": ctx.ledger.attempts_permission_denials("executor", "fix"),
    }
    return None


def run_fix_round(
    ctx: RunContext,
    feedback: str,
    *,
    reason: str = "review_changes_requested",
) -> tuple[bool, dict[str, Any] | None]:
    ctx.active_gate_baseline = ctx.initial_snap
    ctx.active_gate_reviewer = False
    if not ctx.actual_executor_sid:
        ctx.fix_unavailable_reason = "fix_unavailable: executor native_session_id is unavailable"
        return False, None
    if ctx.fix_rounds >= ctx.profile.policy.max_fix_rounds:
        return False, None
    assert ctx.actual_executor is not None
    assert ctx.actual_executor_effort is not None
    ctx.fix_rounds += 1
    ctx.round_seq += 1
    rdir = ctx.store.round_dir(ctx.rid, ctx.round_seq)
    fix_prompt = _build_fix_round_prompt(
        feedback,
        route=ctx.route,
        fix_round=ctx.fix_rounds,
        max_fix_rounds=ctx.profile.policy.max_fix_rounds,
        allow_globs=ctx.allow_list,
        deny_globs=ctx.deny_list,
        audit_logs=ctx.audit_list,
        forbid_commit=ctx.forbid_commit,
        verify_cmds=ctx.verify_list,
    )
    peer_before_fix = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
    ctx.progress(
        f"Fix round {ctx.fix_rounds}: resuming {ctx.actual_executor} ({ctx.actual_executor_sid[:8]})..."
    )
    ctx.emit_phase(
        "fix_round_started",
        attempt=ctx.fix_rounds,
        max_fixes=ctx.profile.policy.max_fix_rounds,
        reason=reason,
    )
    ctx.emit_phase(
        "worker_started",
        round_index=ctx.round_seq,
        role=ctx.slot_role,
        backend="qoder",
        model=ctx.actual_executor,
        effort=ctx.actual_executor_effort,
        resuming=True,
    )
    try:
        outcome = run_round_resilient(
            ctx,
            label=f"Fix round {ctx.fix_rounds} {ctx.actual_executor}",
            stage="fix",
            round_index=ctx.round_seq,
            prompt=fix_prompt,
            cwd=ctx.exec_cwd,
            role=ctx.slot_role,
            model=ctx.actual_executor,
            effort=ctx.actual_executor_effort,
            resume_session_id=ctx.actual_executor_sid,
            round_dir=rdir,
            timeout=ctx.calls.timeout_for(ctx.actual_executor, effort=ctx.actual_executor_effort),
            binary=ctx.calls.binary,
            max_output_tokens=ctx.calls.max_output_tokens,
            max_model_request_retries=ctx.calls.max_model_request_retries,
        )
    except RelayError as exc:
        if exc.code not in RECOVERABLE_FALLBACK_CODES:
            raise
        return False, finalize_terminal(
            ctx,
            status="ESCALATED_EXECUTOR_EXHAUSTED",
            baseline=ctx.initial_snap,
            review_status=ctx.active_review_status,
            first_pass_ok=False,
            executor_meta=ctx.executor_meta,
            reviewer_meta=ctx.reviewer_meta,
            touched_files=ctx.exec_gate_touched,
            findings=ctx.active_findings,
            executor_summary=ctx.exec_parsed_summary,
            review_summary=ctx.active_review_summary,
            inferred_verdict=ctx.active_inferred_verdict,
            error_info=exc.to_dict(),
        )
    res, rdir, active_fix_prompt = outcome.result, outcome.round_dir, outcome.prompt
    verify_round_effort(
        ctx,
        result=res,
        requested_effort=ctx.actual_executor_effort,
        round_dir=rdir,
        round_index=outcome.round_index,
        prompt=active_fix_prompt,
        resume_session_id=ctx.actual_executor_sid,
    )
    saved_fix_response_path = _save_round_files(rdir, active_fix_prompt, res)
    ctx.executor_log = saved_fix_response_path
    after_fix = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
    peer_after_fix = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
    gate = evaluate_gate(
        ctx.initial_snap,
        after_fix,
        role=ctx.slot_role,
        allow_globs=ctx.allow_list,
        deny_globs=ctx.deny_list,
        forbid_commit=ctx.forbid_commit,
        allow_non_git=ctx.allow_non_git,
        ignore_peer_globs=sorted(set(peer_before_fix) | set(peer_after_fix)),
        cwd=ctx.exec_cwd,
        max_files_changed=ctx.eff_max_files,
        max_diff_lines=ctx.eff_max_diff,
        block_secrets=ctx.eff_block_secrets,
    )
    ctx.exec_result = res
    ctx.actual_executor_sid = res.native_session_id or ctx.actual_executor_sid
    assert ctx.executor_meta is not None
    ctx.executor_meta["duration_ms"] = (ctx.executor_meta.get("duration_ms") or 0) + res.duration_ms
    ctx.executor_meta["permission_denials_count"] = ctx.ledger.attempts_permission_denials("executor", "fix")
    fix_delta_credits = ctx.ledger.attempts[-1]["delta_credits"]
    if _is_number(fix_delta_credits):
        ctx.executor_meta["credits"] = round(
            (ctx.executor_meta.get("credits") or 0.0) + float(fix_delta_credits), 6
        )
    ctx.exec_gate_touched = list(gate.touched_files)
    parsed_fix = parse_turn_response(res.response_text, role=ctx.slot_role)
    ctx.exec_parsed_summary = parsed_fix.summary or ctx.exec_parsed_summary
    record_job_round(
        ctx,
        rdir,
        round_index=outcome.round_index,
        kind="reply",
        result=res,
        parsed_dict=parsed_fix.to_dict(),
        gate_obj=gate,
        delta_credits=fix_delta_credits,
        response_path=saved_fix_response_path,
    )
    ctx.emit_phase(
        "gate_checked",
        round_index=outcome.round_index,
        role=ctx.slot_role,
        passed=bool(gate.passed),
        touched_count=len(gate.touched_files),
        violations_count=len(gate.violations),
    )
    if not gate.passed:
        return False, finalize_report(
            ctx,
            status="GATE_FAILED",
            review_status=ctx.active_review_status,
            first_pass_ok=False,
            executor_meta=ctx.executor_meta,
            reviewer_meta=ctx.reviewer_meta,
            touched_files=ctx.exec_gate_touched,
            findings=list(gate.violations),
            executor_summary=ctx.exec_parsed_summary,
            review_summary=ctx.active_review_summary,
            inferred_verdict=ctx.active_inferred_verdict,
            error_info=_gate_error_info(
                list(gate.violations),
                list(gate.touched_files),
                allow_globs=ctx.allow_list,
                deny_globs=ctx.deny_list,
                role=ctx.slot_role,
            ),
        )
    if parsed_fix.status in ("NEED_INPUT", "BLOCKED"):
        return False, finalize_report(
            ctx,
            status=parsed_fix.status,
            review_status=ctx.active_review_status,
            first_pass_ok=False,
            executor_meta=ctx.executor_meta,
            reviewer_meta=ctx.reviewer_meta,
            touched_files=ctx.exec_gate_touched,
            findings=(
                [parsed_fix.question or parsed_fix.reason]
                if (parsed_fix.question or parsed_fix.reason)
                else ctx.active_findings
            ),
            executor_summary=ctx.exec_parsed_summary,
            review_summary=ctx.active_review_summary,
            inferred_verdict=ctx.active_inferred_verdict,
        )
    return True, None
