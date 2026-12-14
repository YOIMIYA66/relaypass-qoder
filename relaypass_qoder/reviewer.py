"""Pure review-verdict parsing layer for relaypass-Qoder."""

from __future__ import annotations

import re
from typing import Any

from relaypass.core import RelayError, RoundResult, extract_findings
from relaypass.policy import capture_snapshot, evaluate_gate, format_verify_failure, git_diff_excerpt
from relaypass.runner_rereview import build_incremental_fix_diff as _build_incremental_fix_diff
from relaypass.runner_rereview import capture_text_files as _capture_text_files

from .context import RunContext
from .executor import run_fix_round
from .prompt_builder import (
    _DIFF_MAX_CHARS,
    _build_clarification_prompt,
    _build_fix_feedback,
    _build_prior_review_block,
    _build_rereview_resume_prompt,
    _build_reviewer_prompt,
    _format_diff_excerpt,
)
from .recovery import (
    RECOVERABLE_FALLBACK_CODES,
    SESSION_RESUME_CODES,
    _raise_deferred_effort_error,
    run_round_resilient,
)
from .reporting import (
    _blocking_findings,
    _dedupe_preserve_order,
    _format_verify_compact,
    _format_verify_finding,
    _save_round_files,
    record_job_round,
)
from .telemetry import _is_number
from .verification import finalize_report, finalize_terminal, run_verify_and_gate

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_VERDICT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*|`)?(REVIEW_VERDICT|REVIEW_SUMMARY|RELAY_REASON)(?:\*\*|`)?\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
_FINDINGS_HEADING_RE = re.compile(
    r"^\s{0,3}(#{1,6})\s+(?:(?:review|blocking|advisory|new|remaining|open)\s+)?findings\b",
    re.IGNORECASE,
)
_ANY_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+\S")
_SINGLE_VERDICT_RE = re.compile(r"^(PASS|CHANGES_REQUESTED|FAIL|BLOCKED)[.,;:!?]?$", re.IGNORECASE)


def _parse_qoder_review(text: str) -> dict[str, Any]:
    """Parse Stage 2 review verdict (PASS / CHANGES_REQUESTED / BLOCKED) ignoring fenced code blocks.

    When an explicit Findings heading (`## Findings`, `### Review Findings`, etc.) appears outside code
    fences, findings are extracted only from that section so verified-checklist bullets earlier in the
    summary never trigger false-positive contradictory-PASS overrides. Fails closed to
    CHANGES_REQUESTED when no explicit verdict trailer is emitted.
    """
    found: dict[str, str] = {}
    visible_lines: list[str] = []
    scoped_lines: list[str] = []
    has_findings_section = False
    section_level: int | None = None
    fence_char = ""
    fence_len = 0
    for line in (text or "").splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            run = fm.group(1)
            if not fence_char:
                fence_char, fence_len = run[0], len(run)
                continue
            if run[0] == fence_char and len(run) >= fence_len and not line.strip().strip(run[0]):
                fence_char, fence_len = "", 0
                continue
        if fence_char:
            continue
        visible_lines.append(line)
        m = _VERDICT_RE.match(line)
        if m:
            found[m.group(1).upper()] = m.group(2).strip().strip("`")
        hm = _ANY_HEADING_RE.match(line)
        if section_level is not None and hm and len(hm.group(1)) <= section_level:
            section_level = None
        if section_level is None:
            fh = _FINDINGS_HEADING_RE.match(line)
            if fh:
                has_findings_section = True
                section_level = len(fh.group(1))
                continue
        if section_level is not None and not hm:
            scoped_lines.append(line)

    findings = extract_findings("\n".join(scoped_lines if has_findings_section else visible_lines))

    summary = found.get("REVIEW_SUMMARY") or ""
    reason = found.get("RELAY_REASON") or ""
    raw_v = (found.get("REVIEW_VERDICT") or "").strip().strip("*`\"' ")
    m_tok = _SINGLE_VERDICT_RE.match(raw_v)
    tok = m_tok.group(1).upper() if m_tok else ""

    if tok == "PASS":
        verdict, inferred = "PASS", False
    elif tok in ("CHANGES_REQUESTED", "FAIL"):
        verdict, inferred = "CHANGES_REQUESTED", False
    elif tok == "BLOCKED":
        verdict, inferred = "BLOCKED", False
    else:
        verdict, inferred = "CHANGES_REQUESTED", True
        if raw_v:
            summary = summary or f"Reviewer emitted ambiguous/template REVIEW_VERDICT={raw_v!r} (fail-closed)."
        else:
            summary = summary or "Reviewer omitted an explicit REVIEW_VERDICT trailer (fail-closed)."

    blocking_findings = _blocking_findings(findings)
    contradictory_pass = tok == "PASS" and bool(blocking_findings)
    if contradictory_pass:
        verdict, inferred = "CHANGES_REQUESTED", True
        annotation = "Contradictory PASS with P0/P1/P2 findings; failed closed to CHANGES_REQUESTED."
        summary = f"{summary} {annotation}".strip() if summary else annotation

    return {
        "verdict": verdict,
        "inferred": inferred,
        "contradictory_pass": contradictory_pass,
        "summary": summary,
        "reason": reason,
        "findings": findings,
        "blocking_findings": blocking_findings,
    }


def _resolve_reviewer_candidates(
    ctx: RunContext,
    *,
    before_stage2: Any,
) -> tuple[list[tuple[str, str | None, bool]], dict[str, Any] | None]:
    assert ctx.route.reviewer is not None
    chosen_candidates: list[tuple[str, str | None, bool]] = []
    if ctx.profile.policy.forbid_self_review and ctx.route.reviewer == ctx.actual_executor:
        # Primary reviewer equals actual executor (e.g. perf_and_greenfield after executor fallback).
        if (
            ctx.profile.policy.max_reviewer_fallbacks < 1
            or not ctx.route.reviewer_fallback
            or (not ctx.rev_eff_fallback and not ctx.rev_fb_deferred)
            or ctx.route.reviewer_fallback == ctx.actual_executor
        ):
            ctx.fallback_events.append({
                "stage": "reviewer",
                "from_model": ctx.route.reviewer,
                "to_model": ctx.route.reviewer_fallback,
                "reason": "double_fallback_conflict",
            })
            return [], finalize_terminal(
                ctx,
                status="ESCALATED_FALLBACK_CONFLICT",
                baseline=before_stage2,
                reviewer=True,
                review_status="ESCALATED_FALLBACK_CONFLICT" if ctx.reviewer_meta is None else ctx.active_review_status,
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=ctx.active_findings,
                executor_summary=ctx.exec_parsed_summary,
                review_summary=ctx.active_review_summary or "Both reviewer candidates conflict with actual_executor; escalated directly to Coordinator.",
                inferred_verdict=ctx.active_inferred_verdict,
            )
        ctx.fallback_events.append({
            "stage": "reviewer",
            "from_model": ctx.route.reviewer,
            "to_model": ctx.route.reviewer_fallback,
            "reason": "reviewer_matches_actual_executor",
        })
        chosen_candidates.append((ctx.route.reviewer_fallback, ctx.rev_eff_fallback, True))
    else:
        chosen_candidates.append((ctx.route.reviewer, ctx.rev_eff_primary, False))
        if ctx.profile.policy.max_reviewer_fallbacks >= 1 and ctx.route.reviewer_fallback and (ctx.rev_eff_fallback or ctx.rev_fb_deferred):
            chosen_candidates.append((ctx.route.reviewer_fallback, ctx.rev_eff_fallback, True))
    return chosen_candidates, None


def _run_trailer_clarification(
    ctx: RunContext,
    *,
    res: RoundResult,
    rmodel: str,
    reff: str,
    after_rev: Any,
    stage2_peer_globs: set[str],
    next_reviewer_meta: dict[str, Any],
    parsed_rev_now: dict[str, Any],
    review_summary_entry: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    clar_prompt = _build_clarification_prompt()
    ctx.round_seq += 1
    clar_dir = ctx.store.round_dir(ctx.rid, ctx.round_seq)
    ctx.progress(
        f"Reviewer omitted a valid trailer; requesting one-turn clarification from {rmodel}...",
    )
    ctx.emit_phase(
        "review_started",
        round_index=ctx.round_seq,
        backend="qoder",
        model=rmodel,
        effort=reff,
        resuming=True,
        clarification=True,
    )
    updated_summary_entry = review_summary_entry
    try:
        clar_timeout = min(
            ctx.calls.timeout_for(rmodel, effort=reff, is_reviewer=True),
            ctx.profile.policy.clarification_timeout,
        )
        clar_kwargs: dict[str, Any] = {}
        if ctx.calls.max_turns_supported:
            clar_kwargs["max_turns"] = ctx.profile.policy.clarification_max_turns
        clar_res = run_round_resilient(
            ctx,
            label=f"Stage 2 clarification {rmodel}",
            stage="reviewer_clarify",
            round_index=ctx.round_seq,
            prompt=clar_prompt,
            cwd=ctx.exec_cwd,
            role="readonly",
            model=rmodel,
            effort=reff,
            resume_session_id=res.native_session_id,
            round_dir=clar_dir,
            timeout=clar_timeout,
            binary=ctx.calls.binary,
            max_output_tokens=ctx.calls.max_output_tokens,
            max_model_request_retries=ctx.calls.max_model_request_retries,
            **clar_kwargs,
        )
        ctx.ledger.verify_accounted_effort(clar_res, reff)
        clar_response_path = _save_round_files(clar_dir, clar_prompt, clar_res)
        after_clar = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
        stage2_peer_globs.update(ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd))
        clar_gate = evaluate_gate(
            after_rev,
            after_clar,
            role="readonly",
            deny_globs=ctx.deny_list,
            forbid_commit=True,
            allow_non_git=ctx.allow_non_git,
            ignore_peer_globs=sorted(stage2_peer_globs),
        )
        clar_delta_credits = ctx.ledger.attempts[-1]["delta_credits"]
        next_reviewer_meta["duration_ms"] = int(
            next_reviewer_meta.get("duration_ms") or 0
        ) + clar_res.duration_ms
        next_reviewer_meta["permission_denials_count"] = ctx.ledger.attempts_permission_denials(
            "reviewer", "reviewer_clarify"
        )
        if _is_number(clar_delta_credits):
            base_cred = next_reviewer_meta.get("credits")
            next_reviewer_meta["credits"] = round(
                (float(base_cred) if _is_number(base_cred) else 0.0)
                + float(clar_delta_credits),
                6,
            )
        parsed_clar = _parse_qoder_review(clar_res.response_text)
        clar_adopted = not parsed_clar["inferred"]
        if clar_adopted:
            original_findings = list(parsed_rev_now["findings"])
            clar_findings = list(parsed_clar["findings"])
            merged_findings = _dedupe_preserve_order(original_findings + clar_findings)
            combined_blocking = _blocking_findings(merged_findings)
            if parsed_clar["verdict"] == "PASS" and combined_blocking:
                parsed_clar["verdict"] = "CHANGES_REQUESTED"
                parsed_clar["inferred"] = True
                parsed_clar["contradictory_pass"] = True
                annotation = (
                    "Contradictory PASS with P0/P1/P2 findings; failed closed to CHANGES_REQUESTED."
                )
                parsed_clar["summary"] = (
                    f"{parsed_clar['summary']} {annotation}".strip()
                    if parsed_clar["summary"]
                    else annotation
                )
            parsed_clar["findings"] = merged_findings
            parsed_clar["blocking_findings"] = combined_blocking
            parsed_rev_now = parsed_clar
            updated_summary_entry = {
                "round_index": ctx.round_seq,
                "backend": clar_res.backend,
                "model": rmodel,
                "effort": reff,
                "verdict": parsed_rev_now["verdict"],
                "inferred": bool(parsed_rev_now["inferred"]),
                "summary": parsed_rev_now["summary"],
                "question": "",
                "reason": parsed_rev_now["reason"],
                "gate_passed": bool(clar_gate.passed),
                "gate_violations": list(clar_gate.violations),
                "report_path": clar_response_path,
                "credits": clar_delta_credits,
            }
        parsed_clar_turn = {
            "status": parsed_clar["verdict"],
            "inferred": bool(parsed_clar["inferred"]),
            "summary": parsed_clar["summary"],
            "question": "",
            "reason": parsed_clar["reason"],
        }
        record_job_round(
            ctx,
            clar_dir,
            round_index=ctx.round_seq,
            kind="review_clarify",
            result=clar_res,
            parsed_dict=parsed_clar_turn,
            gate_obj=clar_gate,
            delta_credits=clar_delta_credits,
            response_path=clar_response_path,
            review_summary_entry=updated_summary_entry if clar_adopted else None,
        )
        ctx.emit_phase(
            "review_completed",
            round_index=ctx.round_seq,
            backend=clar_res.backend,
            model=rmodel,
            verdict=parsed_clar["verdict"],
            gate_passed=bool(clar_gate.passed),
            duration_ms=clar_res.duration_ms,
            clarification=True,
        )
        if not clar_gate.passed:
            return parsed_rev_now, finalize_report(
                ctx,
                status="GATE_FAILED",
                review_status="GATE_FAILED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=next_reviewer_meta,
                touched_files=sorted(
                    set(ctx.exec_gate_touched) | set(clar_gate.touched_files)
                ),
                findings=list(clar_gate.violations),
                error_info={
                    "code": "readonly_violation",
                    "message": "; ".join(clar_gate.violations),
                },
            )
        if not clar_adopted:
            ctx.progress(
                "Reviewer clarification still omitted a valid trailer; keeping fail-closed CHANGES_REQUESTED.",
            )
    except RelayError as clar_exc:
        if (
            clar_exc.code in RECOVERABLE_FALLBACK_CODES
            or clar_exc.code in SESSION_RESUME_CODES
        ):
            ctx.progress(
                f"Reviewer clarification failed ({clar_exc.code}); keeping fail-closed inferred verdict.",
            )
        else:
            raise
    return parsed_rev_now, None


def run_stage2_review_loop(ctx: RunContext) -> dict[str, Any]:
    review_iteration = 0
    last_reviewer_sid: str | None = None
    last_reviewer_model: str | None = None
    last_reviewer_effort: str | None = None
    fix_diff_excerpt = ""
    while True:
        assert ctx.route.reviewer is not None and ctx.rev_eff_primary is not None
        review_iteration += 1
        diff_excerpt = (
            _format_diff_excerpt(
                git_diff_excerpt(ctx.exec_cwd, ctx.exec_gate_touched, max_chars=_DIFF_MAX_CHARS + 1)
            )
            if ctx.exec_gate_touched
            else ""
        )
        _, verify_txt = _format_verify_compact(ctx.last_verify_dict)
        before_stage2 = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
        stage2_peer_globs: set[str] = set(ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd))
        ctx.active_gate_baseline = before_stage2
        ctx.active_gate_reviewer = True
        prior_review_block = (
            _build_prior_review_block(ctx.active_findings, ctx.active_review_summary, ctx.exec_parsed_summary)
            if review_iteration > 1
            else ""
        )

        # Determine Stage 2 reviewer candidate sequence enforcing:
        # 1) actual_reviewer != actual_executor (NEVER self-review)
        # 2) Double-Fallback Conflict Circuit Breaker -> ESCALATED_FALLBACK_CONFLICT
        chosen_candidates, early_report = _resolve_reviewer_candidates(ctx, before_stage2=before_stage2)
        if early_report is not None:
            return early_report

        rev_result: RoundResult | None = None
        rev_parsed: dict[str, Any] | None = None
        last_rev_err: RelayError | None = None
        escalated_conflict = False

        for idx, (rmodel, reff, is_fb) in enumerate(chosen_candidates):
            # Hard constraint #1: NEVER allow self-review (double-fallback conflict circuit breaker).
            if ctx.profile.policy.forbid_self_review and rmodel == ctx.actual_executor:
                ctx.fallback_events.append({
                    "stage": "reviewer",
                    "from_model": chosen_candidates[idx - 1][0] if idx > 0 else rmodel,
                    "to_model": rmodel,
                    "reason": "double_fallback_conflict",
                })
                escalated_conflict = True
                break
            if reff is None:
                _raise_deferred_effort_error(
                    ctx.profile, rmodel, requested=ctx.reviewer_effort, flag="--reviewer-hard"
                )
            assert reff is not None

            ctx.round_seq += 1
            rdir = ctx.store.round_dir(ctx.rid, ctx.round_seq)
            warm_resume = bool(
                review_iteration > 1
                and last_reviewer_sid
                and rmodel == last_reviewer_model
                and reff == last_reviewer_effort
            )
            if warm_resume:
                rev_prompt = _build_rereview_resume_prompt(
                    _blocking_findings(ctx.active_findings),
                    fix_summary=ctx.exec_parsed_summary,
                    fix_diff=fix_diff_excerpt,
                    verify_summary=verify_txt,
                    deny_globs=ctx.deny_list,
                )
                resume_sid = last_reviewer_sid
            else:
                assert ctx.exec_result is not None
                rev_prompt = _build_reviewer_prompt(
                    ctx.brief,
                    route=ctx.route,
                    round_index=ctx.round_seq,
                    executor_report=ctx.exec_result.response_text,
                    touched_files=ctx.exec_gate_touched,
                    diff_excerpt=diff_excerpt,
                    verify_summary=verify_txt,
                    deny_globs=ctx.deny_list,
                    prior_review_block=prior_review_block,
                )
                resume_sid = None
            stage2_peer_globs.update(ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd))
            if warm_resume:
                ctx.progress(
                    f"Stage 2 warm re-review ({ctx.route.name}): resuming {rmodel} ({str(last_reviewer_sid)[:8]})..."
                )
            else:
                ctx.progress(
                    f"Stage 2 Reviewer ({ctx.route.name}): {rmodel} (effort={reff}, strict read_only)..."
                )
            ctx.emit_phase(
                "review_started",
                round_index=ctx.round_seq,
                backend="qoder",
                model=rmodel,
                effort=reff,
                resuming=bool(resume_sid),
            )
            try:
                try:
                    res = run_round_resilient(
                        ctx,
                        label=f"Stage 2 {rmodel}",
                        stage="reviewer",
                        round_index=ctx.round_seq,
                        prompt=rev_prompt,
                        cwd=ctx.exec_cwd,
                        role="readonly",  # Strict tool-level isolation: Read,Glob,Grep ONLY
                        model=rmodel,
                        effort=reff,
                        resume_session_id=resume_sid,
                        round_dir=rdir,
                        timeout=ctx.calls.timeout_for(rmodel, effort=reff, is_reviewer=True),
                        binary=ctx.calls.binary,
                        max_output_tokens=ctx.calls.max_output_tokens,
                        max_model_request_retries=ctx.calls.max_model_request_retries,
                    )
                except RelayError as warm_exc:
                    # Safe automatic cold-start degrade: one cold retry on the same model/effort
                    # before burning the reviewer fallback.
                    if not (
                        warm_resume
                        and (
                            warm_exc.code in RECOVERABLE_FALLBACK_CODES
                            or warm_exc.code in SESSION_RESUME_CODES
                        )
                    ):
                        raise
                    ctx.progress(
                        f"Warm re-review resume failed ({warm_exc.code}); retrying {rmodel} cold...",
                    )
                    ctx.round_seq += 1
                    rdir = ctx.store.round_dir(ctx.rid, ctx.round_seq)
                    assert ctx.exec_result is not None
                    rev_prompt = _build_reviewer_prompt(
                        ctx.brief,
                        route=ctx.route,
                        round_index=ctx.round_seq,
                        executor_report=ctx.exec_result.response_text,
                        touched_files=ctx.exec_gate_touched,
                        diff_excerpt=diff_excerpt,
                        verify_summary=verify_txt,
                        deny_globs=ctx.deny_list,
                        prior_review_block=prior_review_block,
                    )
                    stage2_peer_globs.update(ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd))
                    ctx.emit_phase(
                        "review_started",
                        round_index=ctx.round_seq,
                        backend="qoder",
                        model=rmodel,
                        effort=reff,
                        resuming=False,
                    )
                    res = run_round_resilient(
                        ctx,
                        label=f"Stage 2 cold retry {rmodel}",
                        stage="reviewer",
                        round_index=ctx.round_seq,
                        prompt=rev_prompt,
                        cwd=ctx.exec_cwd,
                        role="readonly",
                        model=rmodel,
                        effort=reff,
                        resume_session_id=None,
                        round_dir=rdir,
                        timeout=ctx.calls.timeout_for(rmodel, effort=reff, is_reviewer=True),
                        binary=ctx.calls.binary,
                        max_output_tokens=ctx.calls.max_output_tokens,
                        max_model_request_retries=ctx.calls.max_model_request_retries,
                    )
                ctx.ledger.verify_accounted_effort(res, reff)
                saved_reviewer_path = _save_round_files(rdir, rev_prompt, res)
                ctx.reviewer_log = saved_reviewer_path
                after_rev = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
                stage2_peer_globs.update(ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd))
                rev_gate = evaluate_gate(
                    before_stage2,
                    after_rev,
                    role="readonly",
                    deny_globs=ctx.deny_list,
                    forbid_commit=True,
                    allow_non_git=ctx.allow_non_git,
                    ignore_peer_globs=sorted(stage2_peer_globs),
                )
                prev_rev_dur = (ctx.reviewer_meta.get("duration_ms") or 0) if ctx.reviewer_meta else 0
                prev_rev_cred = ctx.reviewer_meta.get("credits") if ctx.reviewer_meta else None
                rev_delta_credits = ctx.ledger.attempts[-1]["delta_credits"]
                merged_rev_cred = (
                    round((float(prev_rev_cred) if _is_number(prev_rev_cred) else 0.0) + float(rev_delta_credits), 6)
                    if _is_number(rev_delta_credits)
                    else prev_rev_cred
                )
                next_reviewer_meta = {
                    "model": rmodel,
                    "effort": reff,
                    "verified_effort": res.verified_effort,
                    "fallback_used": is_fb,
                    "duration_ms": prev_rev_dur + res.duration_ms,
                    "credits": merged_rev_cred,
                    "permission_denials_count": ctx.ledger.attempts_permission_denials("reviewer", "reviewer_clarify"),
                }
                parsed_rev_now = _parse_qoder_review(res.response_text)
                parsed_rev_turn = {
                    "status": parsed_rev_now["verdict"],
                    "inferred": bool(parsed_rev_now["inferred"]),
                    "summary": parsed_rev_now["summary"],
                    "question": "",
                    "reason": parsed_rev_now["reason"],
                }
                review_summary_entry = {
                    "round_index": ctx.round_seq,
                    "backend": res.backend,
                    "model": rmodel,
                    "effort": reff,
                    "verdict": parsed_rev_now["verdict"],
                    "inferred": bool(parsed_rev_now["inferred"]),
                    "summary": parsed_rev_now["summary"],
                    "question": "",
                    "reason": parsed_rev_now["reason"],
                    "gate_passed": bool(rev_gate.passed),
                    "gate_violations": list(rev_gate.violations),
                    "report_path": saved_reviewer_path,
                    "credits": rev_delta_credits,
                }
                record_job_round(
                    ctx,
                    rdir,
                    round_index=ctx.round_seq,
                    kind="review",
                    result=res,
                    parsed_dict=parsed_rev_turn,
                    gate_obj=rev_gate,
                    delta_credits=rev_delta_credits,
                    response_path=saved_reviewer_path,
                    review_summary_entry=review_summary_entry,
                )
                ctx.emit_phase(
                    "gate_checked",
                    round_index=ctx.round_seq,
                    role="readonly",
                    passed=bool(rev_gate.passed),
                    touched_count=len(rev_gate.touched_files),
                    violations_count=len(rev_gate.violations),
                )
                ctx.emit_phase(
                    "review_completed",
                    round_index=ctx.round_seq,
                    backend=res.backend,
                    model=rmodel,
                    verdict=parsed_rev_now["verdict"],
                    gate_passed=bool(rev_gate.passed),
                    duration_ms=res.duration_ms,
                )
                if not rev_gate.passed:
                    return finalize_report(
                        ctx,
                        status="GATE_FAILED",
                        review_status="GATE_FAILED",
                        first_pass_ok=False,
                        executor_meta=ctx.executor_meta,
                        reviewer_meta=next_reviewer_meta,
                        touched_files=sorted(set(ctx.exec_gate_touched) | set(rev_gate.touched_files)),
                        findings=list(rev_gate.violations),
                        error_info={"code": "readonly_violation", "message": "; ".join(rev_gate.violations)},
                    )
                last_reviewer_sid = res.native_session_id or last_reviewer_sid
                last_reviewer_model = rmodel
                last_reviewer_effort = reff

                # One-turn cheap trailer clarification when the reviewer failed to emit a valid trailer.
                if (
                    parsed_rev_now["inferred"]
                    and not parsed_rev_now["contradictory_pass"]
                    and res.native_session_id
                ):
                    parsed_rev_now, clar_early = _run_trailer_clarification(
                        ctx,
                        res=res,
                        rmodel=rmodel,
                        reff=reff,
                        after_rev=after_rev,
                        stage2_peer_globs=stage2_peer_globs,
                        next_reviewer_meta=next_reviewer_meta,
                        parsed_rev_now=parsed_rev_now,
                        review_summary_entry=review_summary_entry,
                    )
                    if clar_early is not None:
                        return clar_early
                rev_result = res
                rev_parsed = parsed_rev_now
                ctx.reviewer_meta = next_reviewer_meta
                ctx.active_review_status = rev_parsed["verdict"]
                ctx.active_findings = list(rev_parsed["findings"])
                ctx.active_review_summary = rev_parsed["summary"]
                ctx.active_inferred_verdict = bool(rev_parsed["inferred"])
                break
            except RelayError as exc:
                last_rev_err = exc
                if exc.code not in RECOVERABLE_FALLBACK_CODES:
                    raise
                if idx + 1 < len(chosen_candidates):
                    nxt_model = chosen_candidates[idx + 1][0]
                    if ctx.profile.policy.forbid_self_review and nxt_model == ctx.actual_executor:
                        ctx.fallback_events.append({
                            "stage": "reviewer",
                            "from_model": rmodel,
                            "to_model": nxt_model,
                            "reason": f"double_fallback_conflict (primary_error={exc.code})",
                        })
                        escalated_conflict = True
                        break
                    ctx.fallback_events.append({
                        "stage": "reviewer",
                        "from_model": rmodel,
                        "to_model": nxt_model,
                        "reason": exc.code,
                    })
                    ctx.emit_phase(
                        "fallback_triggered",
                        stage="reviewer",
                        from_model=rmodel,
                        to_model=nxt_model,
                        reason=exc.code,
                    )
                    ctx.progress(f"Stage 2 fallback: {rmodel} ({exc.code}) -> {nxt_model}")
                    continue
                break

        if escalated_conflict:
            conflict_note = (
                f"Double fallback conflict: actual_executor={ctx.actual_executor} and reviewer fallback "
                "would self-review. Escalated immediately to Coordinator with diff/patch."
            )
            return finalize_terminal(
                ctx,
                status="ESCALATED_FALLBACK_CONFLICT",
                baseline=before_stage2,
                reviewer=True,
                review_status=ctx.active_review_status if ctx.reviewer_meta is not None else "ESCALATED_FALLBACK_CONFLICT",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=ctx.active_findings,
                executor_summary=ctx.exec_parsed_summary,
                review_summary=f"{ctx.active_review_summary} {conflict_note}".strip(),
                inferred_verdict=ctx.active_inferred_verdict,
            )

        if rev_result is None or rev_parsed is None:
            return finalize_terminal(
                ctx,
                status="ESCALATED_REVIEWER_EXHAUSTED",
                baseline=before_stage2,
                reviewer=True,
                review_status=ctx.active_review_status if ctx.reviewer_meta is not None else "ESCALATED_REVIEWER_EXHAUSTED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=ctx.active_findings,
                executor_summary=ctx.exec_parsed_summary,
                review_summary=ctx.active_review_summary,
                inferred_verdict=ctx.active_inferred_verdict,
                error_info=last_rev_err.to_dict() if last_rev_err else {"code": "reviewer_exhausted", "message": "Reviewer failed"},
            )

        verdict = rev_parsed["verdict"]
        inferred_v = bool(rev_parsed["inferred"])
        if verdict == "PASS":
            return finalize_report(
                ctx,
                status="READY_FOR_COORDINATOR",
                review_status="PASS",
                first_pass_ok=(ctx.fix_rounds == 0),
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=rev_parsed["summary"],
                inferred_verdict=inferred_v,
            )

        if verdict == "BLOCKED":
            return finalize_report(
                ctx,
                status="BLOCKED",
                review_status="BLOCKED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=rev_parsed["summary"] or rev_parsed["reason"],
                inferred_verdict=inferred_v,
            )

        # Read-only dual-audit routes (e.g. security_and_review) cannot edit files to "fix"
        # findings; return both independent audit reports directly to the Coordinator.
        if ctx.route.permission_mode == "read_only":
            return finalize_report(
                ctx,
                status="READY_FOR_COORDINATOR",
                review_status="CHANGES_REQUESTED",
                first_pass_ok=(not inferred_v),
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=rev_parsed["summary"],
                inferred_verdict=inferred_v,
            )

        # Advisory-only (P3/LOW) CHANGES_REQUESTED with explicit trailer:
        # preserve the reviewer's verdict & advisories for Coordinator triage without wasting a fix round.
        if (
            rev_parsed["findings"]
            and not rev_parsed["blocking_findings"]
            and not inferred_v
        ):
            advisory_note = "Advisory-only (P3/LOW) findings; skipped auto-fix round for Coordinator triage."
            summary_text = (
                f"{rev_parsed['summary']} {advisory_note}".strip()
                if rev_parsed["summary"]
                else advisory_note
            )
            return finalize_report(
                ctx,
                status="READY_FOR_COORDINATOR",
                review_status="CHANGES_REQUESTED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=summary_text,
                inferred_verdict=False,
            )

        # CHANGES_REQUESTED: allow at most max_fix_rounds (frozen = 1), then escalate to Coordinator.
        if ctx.fix_rounds >= ctx.profile.policy.max_fix_rounds:
            return finalize_report(
                ctx,
                status="ESCALATED_MAX_FIX_ROUNDS",
                review_status="CHANGES_REQUESTED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=rev_parsed["summary"],
                inferred_verdict=inferred_v,
            )

        feedback = _build_fix_feedback(
            rev_result,
            rev_parsed,
            ctx.reviewer_meta["model"] if ctx.reviewer_meta else "reviewer",
        )
        pre_fix_texts = _capture_text_files(ctx.exec_cwd, ctx.exec_gate_touched)
        ok_fix, early = run_fix_round(ctx, feedback)
        if early is not None:
            return early
        if not ok_fix:
            return finalize_report(
                ctx,
                status="ESCALATED_MAX_FIX_ROUNDS",
                review_status="CHANGES_REQUESTED",
                first_pass_ok=False,
                executor_meta=ctx.executor_meta,
                reviewer_meta=ctx.reviewer_meta,
                touched_files=ctx.exec_gate_touched,
                findings=rev_parsed["findings"],
                executor_summary=ctx.exec_parsed_summary,
                review_summary=rev_parsed["summary"],
                inferred_verdict=inferred_v,
                error_info=(
                    {"code": "fix_unavailable", "message": ctx.fix_unavailable_reason}
                    if ctx.fix_unavailable_reason
                    else None
                ),
            )

        # Re-verify locally after fix before re-reviewing (edit routes only)
        if ctx.route.permission_mode == "edit" and ctx.verify_list:
            vr, gate_early = run_verify_and_gate(
                ctx,
                review_status="CHANGES_REQUESTED",
                reviewer_meta_arg=ctx.reviewer_meta,
                review_summary_arg=rev_parsed["summary"],
                inferred_verdict_arg=inferred_v,
            )
            if gate_early is not None:
                return gate_early
            if not vr.passed:
                return finalize_report(
                    ctx,
                    status="VERIFY_FAILED",
                    review_status="CHANGES_REQUESTED",
                    first_pass_ok=False,
                    executor_meta=ctx.executor_meta,
                    reviewer_meta=ctx.reviewer_meta,
                    touched_files=ctx.exec_gate_touched,
                    findings=[_format_verify_finding(format_verify_failure(vr))],
                    executor_summary=ctx.exec_parsed_summary,
                    review_summary=rev_parsed["summary"],
                    inferred_verdict=inferred_v,
                )

        fix_diff_excerpt = _format_diff_excerpt(
            _build_incremental_fix_diff(
                pre_fix_texts, ctx.exec_cwd, ctx.exec_gate_touched, max_chars=_DIFF_MAX_CHARS + 1
            )
        )
