"""Three-stage six-route orchestrator for relaypass-Qoder built directly on neutral relaypass primitives.

Hard engineering invariants enforced in code:
1. Strict three-model pool: DeepSeek-Flash, GLM-5.4, Qwen4-Max (rejects Kimi/MiniMax/Step-5/old/opaque tiers pre-flight).
2. Fail-loud reasoning effort validation: pre-flight per-model allowlist + post-round native transcript check.
3. True tool-level read-only isolation (`role='readonly'` -> Read,Glob,Grep only; zero Edit/Write/Bash/MCP)
   plus post-round `git status` SHA-256 zero-diff gate.
4. Absolute prohibition of self-review (`actual_reviewer != actual_executor`) + Double-Fallback Conflict
   Circuit Breaker (`ESCALATED_FALLBACK_CONFLICT`) handing directly to the Coordinator.
5. Compact structured `RelayReport` output + automatic 10-20 task trial telemetry JSONL logging.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import (
    RelayError,
    RoundResult,
    parse_turn_response,
    utc_now,
)
from relaypass.policy import (
    capture_snapshot,
    compute_delta,
    create_worktree,
    evaluate_gate,
    export_worktree_patch,
    filter_peer_delta,
    format_verify_failure,
    git_diff_excerpt,
    remove_worktree,
    run_verify_commands,
)
from relaypass.policy_content import validate_content_gate_args
from relaypass.runner_rereview import build_incremental_fix_diff, capture_text_files
from relaypass.store import JobStore

from . import __version__
from .config import (
    default_state_dir,
    default_trial_log_path,
    load_profile,
    resolve_effort_strict,
    resolve_max_concurrent,
    resolve_route,
    validate_model_allowed,
)
from .context import (
    RunContext,
    _current_branch,
    _cwd_key,
    _default_branch_names,
    _git_stdout,
    _has_peer_writer,
    _is_default_branch,
    _is_git_worktree_repo,
    _is_linked_worktree,
    _resolve_should_isolate,
    _upstream_worktree_decision,
    initialize_job_state,
)
from .prompt_builder import (
    _DIFF_MAX_CHARS,
    _EXTERNAL_PATH_RE,
    _EXTERNAL_PATH_TRAILING,
    _TRUNCATION_MARKER_PREFIX,
    _build_executor_prompt,
    _build_fix_feedback,
    _build_prior_review_block,
    _build_reply_prompt,
    _build_rereview_resume_prompt,
    _build_reviewer_prompt,
    _detect_external_brief_paths,
    _fence_block,
    _format_diff_excerpt,
    _load_prompt_template,
    _path_inside,
)
from .prune import (
    prune_jobs,
    prune_qoder_orphan_logs,
    prune_qoder_orphan_transcripts,
)
from .recovery import (
    _NETWORK_DROP_MARKERS,
    _NON_NETWORK_STOP_MARKERS,
    RECOVERABLE_FALLBACK_CODES,
    SESSION_RESUME_CODES,
    _append_error_detail,
    _ContextWindowQoderAdapter,
    _enrich_qoder_error,
    _is_resumable_network_error,
    _is_zero_turn_transient_error,
    _raise_deferred_effort_error,
    _resolve_fallback_effort,
    _run_round_accepts,
    _verify_effort_post_round,
)
from .reporting import (
    _REPORT_FINDINGS_CAP,
    _blocking_findings,
    _cap_display_findings,
    _dedupe_preserve_order,
    _format_verify_compact,
    _format_verify_finding,
    _gate_error_info,
    _git_diff_stat,
    _progress,
    _save_round_files,
)
from .reviewer import (
    _ANY_HEADING_RE,
    _FENCE_RE,
    _FINDINGS_HEADING_RE,
    _SINGLE_VERDICT_RE,
    _VERDICT_RE,
    _parse_qoder_review,
)
from .telemetry import (
    _append_trial_metric,
    _build_credits_summary,
    _error_credits,
    _error_permission_denials,
    _extract_partial_stream_telemetry,
    _incremental_credits,
    _is_number,
    _permission_denial_count,
    _read_transcript_context_window,
    _result_permission_denials,
    _unaccounted_timeout_rounds,
    load_trial_stats,
)

__all__ = [
    "RECOVERABLE_FALLBACK_CODES",
    "SESSION_RESUME_CODES",
    "_ANY_HEADING_RE",
    "_DIFF_MAX_CHARS",
    "_EXTERNAL_PATH_RE",
    "_EXTERNAL_PATH_TRAILING",
    "_FENCE_RE",
    "_FINDINGS_HEADING_RE",
    "_NETWORK_DROP_MARKERS",
    "_NON_NETWORK_STOP_MARKERS",
    "_REPORT_FINDINGS_CAP",
    "_SINGLE_VERDICT_RE",
    "_TRUNCATION_MARKER_PREFIX",
    "_VERDICT_RE",
    "QoderAdapter",
    "_ContextWindowQoderAdapter",
    "_append_error_detail",
    "_append_trial_metric",
    "_blocking_findings",
    "_build_credits_summary",
    "_build_executor_prompt",
    "_build_fix_feedback",
    "_build_prior_review_block",
    "_build_reply_prompt",
    "_build_rereview_resume_prompt",
    "_build_reviewer_prompt",
    "_cap_display_findings",
    "_current_branch",
    "_cwd_key",
    "_dedupe_preserve_order",
    "_default_branch_names",
    "_detect_external_brief_paths",
    "_enrich_qoder_error",
    "_error_credits",
    "_error_permission_denials",
    "_extract_partial_stream_telemetry",
    "_fence_block",
    "_format_diff_excerpt",
    "_format_verify_compact",
    "_format_verify_finding",
    "_gate_error_info",
    "_git_diff_stat",
    "_git_stdout",
    "_has_peer_writer",
    "_incremental_credits",
    "_is_default_branch",
    "_is_git_worktree_repo",
    "_is_linked_worktree",
    "_is_number",
    "_is_resumable_network_error",
    "_is_zero_turn_transient_error",
    "_load_prompt_template",
    "_parse_qoder_review",
    "_path_inside",
    "_permission_denial_count",
    "_progress",
    "_raise_deferred_effort_error",
    "_read_transcript_context_window",
    "_resolve_fallback_effort",
    "_resolve_should_isolate",
    "_result_permission_denials",
    "_run_round_accepts",
    "_save_round_files",
    "_unaccounted_timeout_rounds",
    "_upstream_worktree_decision",
    "_verify_effort_post_round",
    "load_trial_stats",
    "prune_jobs",
    "reply_task",
    "run_task",
    "run_verify_commands",
]

_REAL_QODER_ADAPTER = QoderAdapter


def _build_default_adapter() -> BackendAdapter:
    base = QoderAdapter()
    if type(base) is _REAL_QODER_ADAPTER and not _run_round_accepts(base, "context_window"):
        return _ContextWindowQoderAdapter()
    return base


_capture_text_files = capture_text_files
_build_incremental_fix_diff = build_incremental_fix_diff


def run_task(
    *,
    cwd: Path,
    brief: str,
    task_type: str | None = None,
    profile_path: Path | None = None,
    state_dir: Path | None = None,
    trial_log_path: Path | None = None,
    effort: str | None = None,
    hard: bool = False,
    reviewer_effort: str | None = None,
    reviewer_hard: bool = False,
    allow_globs: list[str] | None = None,
    deny_globs: list[str] | None = None,
    audit_logs: list[str] | None = None,
    verify_cmds: list[str] | None = None,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
    skip_review: bool = False,
    use_worktree: bool = False,
    worktree_mode: str | None = None,
    protect_default_branch: bool | None = None,
    allow_non_git: bool = False,
    auto_prune: bool | None = None,
    timeout_override: int | None = None,
    reviewer_timeout_override: int | None = None,
    verify_timeout: int = 300,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    max_turns_override: int | None = None,
    context_window_override: int | None = None,
    binary: str | None = None,
    quiet: bool = False,
    run_id: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    adapter_factory: Callable[[], BackendAdapter] | None = None,
    transient_retry_delay: float = 3.0,
    _reply_job: dict[str, Any] | None = None,
    _reply_message: str = "",
) -> dict[str, Any]:
    """Execute the frozen relaypass-Qoder 3-stage workflow and return a compact `RelayReport`."""
    t_start = time.perf_counter()
    reply_mode = _reply_job is not None
    if not (brief or "").strip():
        raise RelayError("empty_brief", "Task brief cannot be empty")
    source_cwd = Path(cwd).expanduser().resolve()
    if not source_cwd.is_dir():
        raise RelayError("invalid_cwd", f"Workspace directory does not exist: {source_cwd}")

    profile = load_profile(profile_path)
    route = resolve_route(profile, task_type)
    effective_auto_prune = profile.policy.auto_prune if auto_prune is None else bool(auto_prune)

    if worktree_mode is not None and worktree_mode not in ("never", "auto", "always"):
        raise RelayError(
            "invalid_args",
            f"worktree_mode must be one of 'never', 'auto', 'always'; got {worktree_mode!r}",
        )
    if use_worktree and worktree_mode == "never":
        raise RelayError("conflicting_args", "use_worktree=True conflicts with worktree_mode='never'")
    effective_worktree_mode = (
        worktree_mode
        if worktree_mode is not None
        else ("always" if use_worktree else profile.policy.worktree_mode)
    )
    effective_protect_default_branch = (
        profile.policy.protect_default_branch
        if protect_default_branch is None
        else bool(protect_default_branch)
    )
    preflight_paths = _detect_external_brief_paths(brief, source_cwd)
    preflight_warnings = [
        f"brief references external path outside cwd: {path}" for path in preflight_paths
    ]

    # Hard guard: scientific_core and security_and_review may NEVER skip independent review.
    if skip_review and not route.allow_skip_review:
        raise RelayError(
            "skip_review_forbidden",
            f"Route {route.name!r} strictly forbids skipping independent cross-review.",
        )
    if verify_cmds and route.permission_mode == "read_only":
        raise RelayError(
            "conflicting_args",
            f"--verify-cmd is not supported on read-only route {route.name!r}.",
        )
    if (
        (max_files_changed is not None or max_diff_lines is not None or block_secrets)
        and route.permission_mode == "read_only"
    ):
        raise RelayError(
            "conflicting_args",
            f"Content gates (--max-files-changed/--max-diff-lines/--block-secrets) are not supported on read-only route {route.name!r}.",
        )
    validate_content_gate_args(
        max_files_changed=max_files_changed,
        max_diff_lines=max_diff_lines,
        block_secrets=block_secrets,
    )

    # Pre-flight fail-loud effort validation for primary models; defer unsupported explicit
    # strings on fallback models until fallback actually triggers (zero silent rewrite).
    reply_model: str | None = None
    reply_resume_sid: str | None = None
    if reply_mode:
        assert _reply_job is not None
        reply_model = validate_model_allowed(str(_reply_job.get("model") or route.executor))
        stored_effort = _reply_job.get("effort")
        exec_eff_primary = resolve_effort_strict(
            profile,
            reply_model,
            requested=str(stored_effort) if stored_effort is not None else None,
        )
        exec_eff_fallback, exec_fb_deferred = None, False
        reply_resume_sid = str(_reply_job.get("native_session_id") or "") or None
    else:
        exec_eff_primary = resolve_effort_strict(profile, route.executor, requested=effort, hard=hard)
        exec_eff_fallback, exec_fb_deferred = _resolve_fallback_effort(
            profile, route.executor_fallback, requested=effort, hard=hard
        )
    rev_eff_primary = (
        resolve_effort_strict(profile, route.reviewer, requested=reviewer_effort, hard=reviewer_hard)
        if (route.reviewer and not skip_review)
        else None
    )
    rev_eff_fallback, rev_fb_deferred = (
        _resolve_fallback_effort(profile, route.reviewer_fallback, requested=reviewer_effort, hard=reviewer_hard)
        if (route.reviewer_fallback and not skip_review)
        else (None, False)
    )

    store = JobStore(state_dir or default_state_dir(), max_concurrent=resolve_max_concurrent(profile))
    if reply_mode:
        assert _reply_job is not None
        rid = store.validate_job_id(str(_reply_job["job_id"]))
    else:
        rid = store.validate_job_id(run_id) if run_id else store.make_job_id(f"qoder-{route.name[:16]}")
        if store.job_file(rid).exists() or (store.job_dir(rid) / "relay_report.json").exists():
            raise RelayError("job_exists", f"Run {rid!r} already exists")

    tlog = trial_log_path or default_trial_log_path(store.root)
    adapter = adapter_factory() if adapter_factory else _build_default_adapter()
    max_turns_supported = _run_round_accepts(adapter, "max_turns")
    context_window_supported = _run_round_accepts(adapter, "context_window")
    if context_window_override is not None and (
        isinstance(context_window_override, bool)
        or not isinstance(context_window_override, int)
        or context_window_override < 0
    ):
        raise RelayError(
            "invalid_args",
            f"context_window_override must be an integer >= 0 (0 disables profile default), got {context_window_override!r}",
        )

    if reply_mode:
        assert _reply_job is not None
        allow_list = list(_reply_job.get("allow_globs") or [])
        deny_list = list(_reply_job.get("deny_globs") or [])
        audit_list = list(_reply_job.get("audit_logs") or [])
        verify_list = list(_reply_job.get("verify_cmds") or [])
        forbid_commit = bool(_reply_job.get("forbid_commit", profile.policy.forbid_commit))
        allow_non_git = bool(_reply_job.get("allow_non_git", allow_non_git))
        eff_max_files = _reply_job.get("max_files_changed")
        eff_max_diff = _reply_job.get("max_diff_lines")
        eff_block_secrets = bool(_reply_job.get("block_secrets", False))
    else:
        allow_list = list(allow_globs or [])
        deny_list = list(deny_globs or [])
        audit_list = list(audit_logs or [])
        verify_list = list(verify_cmds or [])
        forbid_commit = profile.policy.forbid_commit
        eff_max_files = max_files_changed
        eff_max_diff = max_diff_lines
        eff_block_secrets = bool(block_secrets)
    validate_content_gate_args(
        max_files_changed=eff_max_files,
        max_diff_lines=eff_max_diff,
        block_secrets=eff_block_secrets,
    )

    # Worktree only applies to fresh write-route runs; replies always operate in the recorded job cwd.
    worktree_info: dict[str, str] | None = None
    exec_cwd = source_cwd
    if not reply_mode and route.permission_mode == "edit":
        should_isolate, worktree_reason = _resolve_should_isolate(
            mode=effective_worktree_mode, source_cwd=source_cwd, store=store, rid=rid
        )
        if effective_protect_default_branch and not should_isolate and _is_default_branch(source_cwd):
            raise RelayError(
                "default_branch_protected",
                f"protect_default_branch is enabled but worktree_mode={effective_worktree_mode!r} "
                f"resolves to in-place edits on the default branch of {source_cwd}.",
            )
        if should_isolate:
            wt_path = store.root / "worktrees" / rid
            wt_info = create_worktree(source_cwd, wt_path)
            worktree_info = wt_info
            exec_cwd = Path(wt_info["worktree_path"])
            _progress(quiet, f"created isolated worktree at {exec_cwd} ({worktree_reason})")
    if reply_mode:
        assert _reply_job is not None
        report_source_cwd = _reply_job.get("source_cwd")
        report_worktree_path = _reply_job.get("worktree_path")
    else:
        report_source_cwd = str(source_cwd) if worktree_info else None
        report_worktree_path = worktree_info["worktree_path"] if worktree_info else None

    slot_role = "readonly" if route.permission_mode == "read_only" else "worker"
    run_dir = store.job_dir(rid)
    slot_acquired = False
    try:
        store.acquire_slot(rid, cwd=exec_cwd, role=slot_role, allow_globs=allow_list)
        slot_acquired = True
        run_dir.mkdir(parents=True, exist_ok=True)
    except BaseException:
        if slot_acquired:
            store.release_slot(rid, pid=os.getpid())
        if worktree_info:
            remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
        raise

    round_seq = 0
    if reply_mode:
        assert _reply_job is not None
        prior_rounds = list(_reply_job.get("rounds") or [])
        round_seq = max(
            (int(r.get("round_index") or 0) for r in prior_rounds if isinstance(r, dict)),
            default=len(prior_rounds),
        )
    session_credits: dict[str, float] = {}
    if reply_mode:
        # Seed cumulative Qoder session credits from prior rounds so resumed totals are not double-counted.
        for prior_round in _reply_job.get("rounds") or []:  # type: ignore[union-attr]
            prior_sid = prior_round.get("native_session_id")
            prior_credits = prior_round.get("credits")
            if prior_sid and _is_number(prior_credits):
                session_credits[str(prior_sid)] = round(
                    session_credits.get(str(prior_sid), 0.0) + float(prior_credits), 6
                )
    events_log_path = run_dir / "events.jsonl"
    ctx = RunContext(
        rid=rid,
        t_start=t_start,
        reply_mode=reply_mode,
        brief=brief,
        reply_message=_reply_message,
        source_cwd=source_cwd,
        exec_cwd=exec_cwd,
        report_source_cwd=report_source_cwd,
        report_worktree_path=report_worktree_path,
        worktree_info=worktree_info,
        profile=profile,
        route=route,
        store=store,
        run_dir=run_dir,
        events_log_path=events_log_path,
        tlog=tlog,
        adapter=adapter,
        slot_role=slot_role,
        allow_list=allow_list,
        deny_list=deny_list,
        audit_list=audit_list,
        verify_list=verify_list,
        forbid_commit=forbid_commit,
        allow_non_git=allow_non_git,
        eff_max_files=eff_max_files,
        eff_max_diff=eff_max_diff,
        eff_block_secrets=eff_block_secrets,
        effort=effort,
        hard=hard,
        exec_eff_primary=exec_eff_primary,
        exec_eff_fallback=exec_eff_fallback,
        exec_fb_deferred=exec_fb_deferred,
        reply_model=reply_model,
        reply_resume_sid=reply_resume_sid,
        reviewer_effort=reviewer_effort,
        reviewer_hard=reviewer_hard,
        rev_eff_primary=rev_eff_primary,
        rev_eff_fallback=rev_eff_fallback,
        rev_fb_deferred=rev_fb_deferred,
        skip_review=skip_review,
        effective_auto_prune=effective_auto_prune,
        timeout_override=timeout_override,
        reviewer_timeout_override=reviewer_timeout_override,
        verify_timeout=verify_timeout,
        max_output_tokens=max_output_tokens,
        max_model_request_retries=max_model_request_retries,
        max_turns_override=max_turns_override,
        context_window_override=context_window_override,
        max_turns_supported=max_turns_supported,
        context_window_supported=context_window_supported,
        binary=binary,
        quiet=quiet,
        on_event=on_event,
        transient_retry_delay=transient_retry_delay,
        preflight_paths=preflight_paths,
        preflight_warnings=preflight_warnings,
        run_verify_fn=run_verify_commands,
        append_trial_metric_fn=_append_trial_metric,
        prune_jobs_fn=prune_jobs,
        round_seq=round_seq,
        session_credits=session_credits,
    )

    def _record_job_round(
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

    def _record_failed_round(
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
        raw_exit = details.get("exit_code")
        try:
            exit_code = int(raw_exit) if raw_exit is not None else -1
        except (TypeError, ValueError):
            exit_code = -1
        native_sid = details.get("native_session_id")
        if not isinstance(native_sid, str) or not native_sid:
            native_sid = resume_session_id

        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "prompt.md").write_text(prompt, encoding="utf-8", newline="\n")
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
            "permission_denials_count": telemetry["permission_denials_count"],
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
            "model": model or "",
            "effort": effort,
            "role": role or "worker",
            "native_session_id": native_sid,
            "exit_code": exit_code,
            "duration_ms": max(0, int(duration_ms)),
            "credits": delta_credits,
            "cost_usd": None,
            "num_turns": telemetry["assistant_turns"],
            "native_model_keys": [],
            "verified_effort": None,
            "transcript_path": None,
            "warnings": [],
            "parsed": {
                "status": "ERROR",
                "inferred": True,
                "summary": exc.message[:300],
                "question": "",
                "reason": exc.code,
            },
            "gate": {},
            "prompt_path": str(rdir / "prompt.md"),
            "response_path": "",
            "artifacts_dir": str(rdir),
            "assistant_turns": telemetry["assistant_turns"],
            "tool_calls": telemetry["tool_calls"],
            "last_tool": telemetry["last_tool"],
            "stdout_bytes": telemetry["stdout_bytes"],
            "error_code": exc.code,
            "error_message": exc.message,
            "permission_denials_count": telemetry["permission_denials_count"],
        }
        if kind in ("timeout", "max_turns") and delta_credits is None:
            record["credits_unknown"] = True

        if ctx.attempts:
            ctx.attempts[-1].update({
                "assistant_turns": telemetry["assistant_turns"],
                "tool_calls": telemetry["tool_calls"],
                "last_tool": telemetry["last_tool"],
                "stdout_bytes": telemetry["stdout_bytes"],
                "error_code": exc.code,
                "error_message": exc.message,
                "permission_denials_count": telemetry["permission_denials_count"],
            })

        ctx.job_record["rounds"].append(record)
        ctx.job_record["credits_summary"] = _build_credits_summary(ctx.job_record["rounds"])
        ctx.store.save_job(ctx.job_record)

    def _run_and_save_verify() -> Any:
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

    def _run_round_resilient(
        *, round_dir: Path, label: str, stage: str, round_index: int, **kwargs: Any
    ) -> RoundResult:
        if ctx.max_turns_supported and "max_turns" not in kwargs:
            effective_max_turns = ctx.max_turns_for(str(kwargs.get("model") or ""))
            if effective_max_turns is not None:
                kwargs["max_turns"] = effective_max_turns
        if ctx.context_window_supported and "context_window" not in kwargs:
            effective_cw = ctx.context_window_for(str(kwargs.get("model") or ""))
            if effective_cw is not None:
                kwargs["context_window"] = effective_cw

        def _record_failure(
            exc: RelayError,
            delta: float | None,
            started_at: float,
            record_dir: Path,
            call_kwargs: dict[str, Any] | None = None,
        ) -> None:
            active_kwargs = call_kwargs if call_kwargs is not None else kwargs
            _record_failed_round(
                record_dir,
                round_index=round_index,
                model=active_kwargs.get("model"),
                effort=active_kwargs.get("effort"),
                role=active_kwargs.get("role"),
                prompt=str(active_kwargs.get("prompt") or ""),
                exc=exc,
                delta_credits=delta,
                duration_ms=max(0, round((time.perf_counter() - started_at) * 1000)),
                resume_session_id=active_kwargs.get("resume_session_id"),
            )

        started = time.perf_counter()
        try:
            result = ctx.adapter.run_round(round_dir=round_dir, **kwargs)
            ctx.account_attempt(stage=stage, started=started, result=result, **kwargs)
            return result
        except RelayError as exc:
            enriched = _enrich_qoder_error(exc, round_dir)
            delta = ctx.account_attempt(
                stage=stage,
                started=started,
                error=enriched,
                **kwargs,
            )
            resume_sid = _is_resumable_network_error(enriched)
            if resume_sid is not None:
                ctx.progress(
                    f"{label}: transient network drop ({enriched.code}); warm-resuming session {resume_sid[:8]} once...",
                )
                if ctx.transient_retry_delay > 0:
                    time.sleep(ctx.transient_retry_delay)
                ctx.emit_phase(
                    "transient_resume_retry",
                    stage=stage,
                    model=kwargs.get("model"),
                    session_id=resume_sid,
                    error_code=enriched.code,
                )
                retry_dir = round_dir / "retry_resume"
                retry_dir.mkdir(parents=True, exist_ok=True)
                retry_kwargs = dict(kwargs)
                retry_kwargs["resume_session_id"] = resume_sid
                retry_kwargs["prompt"] = (
                    "The previous turn was interrupted by a transient network error before completion. "
                    "Continue from where you left off in this session, verify your work, and finish with the "
                    "required final trailer."
                )
                retry_started = time.perf_counter()
                try:
                    result = ctx.adapter.run_round(round_dir=retry_dir, **retry_kwargs)
                    ctx.account_attempt(stage=stage, started=retry_started, result=result, **retry_kwargs)
                    return result
                except RelayError as retry_exc:
                    retry_enriched = _enrich_qoder_error(retry_exc, retry_dir)
                    retry_delta = ctx.account_attempt(
                        stage=stage,
                        started=retry_started,
                        error=retry_enriched,
                        **retry_kwargs,
                    )
                    _record_failure(retry_enriched, retry_delta, retry_started, retry_dir, retry_kwargs)
                    raise retry_enriched from exc
            if not _is_zero_turn_transient_error(enriched):
                _record_failure(enriched, delta, started, round_dir)
                raise enriched from exc
            ctx.progress(f"{label}: zero-turn transient error ({exc.message}); retrying once...")
            if ctx.transient_retry_delay > 0:
                time.sleep(ctx.transient_retry_delay)
            started = time.perf_counter()
            try:
                result = ctx.adapter.run_round(round_dir=round_dir, **kwargs)
                ctx.account_attempt(stage=stage, started=started, result=result, **kwargs)
                return result
            except RelayError as exc2:
                exc2 = _enrich_qoder_error(exc2, round_dir)
                delta2 = ctx.account_attempt(
                    stage=stage,
                    started=started,
                    error=exc2,
                    **kwargs,
                )
                _record_failure(exc2, delta2, started, round_dir)
                raise exc2 from exc

    def _finalize(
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
        if touched_files:
            ctx.patch_path = export_worktree_patch(ctx.exec_cwd, touched_files, ctx.run_dir / "changes.patch")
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
            "attempts": ctx.attempts,
            "permission_denials_count": ctx.total_permission_denials(),
            "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(ctx.attempts),
            "failed_credits": ctx.failed_credits_sum if ctx.has_failed_credits else None,
            "failed_duration_ms": ctx.failed_duration_ms,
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

    def _evaluate_terminal_gate(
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

    def _finalize_terminal(*, status: str, baseline: Any, reviewer: bool = False, **report_kwargs: Any) -> dict[str, Any]:
        gate, touched = _evaluate_terminal_gate(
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
        return _finalize(status=status, **report_kwargs)

    try:
        initialize_job_state(ctx, reply_job=_reply_job)

        if ctx.preflight_paths:
            ctx.progress(
                "preflight warning: brief references external path(s) outside cwd: "
                + ", ".join(ctx.preflight_paths),
            )
            ctx.emit_phase("external_brief_paths_warning", paths=list(ctx.preflight_paths))

        # ---------------- Stage 1: Executor (with at most 1 fallback) ----------------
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
                    files_bullet = "\n".join(f"- `{p}`" for p in partial_files[:30])
                    stat_block = f"\n{_fence_block(pstat[:3000])}\n" if pstat else "\n"
                    cand_brief = (
                        f"{ctx.brief.strip()}\n\n"
                        "[Fallback Handoff Note]\n"
                        f"The previous primary executor ({exec_candidates[idx - 1][0]}) did not complete "
                        f"({last_exec_err.code if last_exec_err else 'failed'}), leaving partial edits already in the workspace:\n"
                        f"{files_bullet}\n"
                        f"{stat_block}"
                        "Inspect the existing working-tree changes first and complete/fix only what remains."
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
                res = _run_round_resilient(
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
                    timeout=ctx.timeout_for(cand_model, effort=cand_eff),
                    binary=ctx.binary,
                    max_output_tokens=ctx.max_output_tokens,
                    max_model_request_retries=ctx.max_model_request_retries,
                )
                ctx.verify_accounted_effort(res, cand_eff)
                saved_response_path = _save_round_files(rdir, prompt, res)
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
                _record_job_round(
                    rdir,
                    round_index=ctx.round_seq,
                    kind="reply" if ctx.reply_mode else "start",
                    result=res,
                    parsed_dict=parsed.to_dict(),
                    gate_obj=gate,
                    delta_credits=ctx.attempts[-1]["delta_credits"],
                    response_path=saved_response_path,
                )
                ctx.emit_phase(
                    "gate_checked",
                    round_index=ctx.round_seq,
                    role=ctx.slot_role,
                    passed=bool(gate.passed),
                    touched_count=len(gate.touched_files),
                    violations_count=len(gate.violations),
                )
                if not gate.passed:
                    return _finalize(
                        status="GATE_FAILED",
                        review_status="NONE",
                        first_pass_ok=False,
                        executor_meta={
                            "model": cand_model,
                            "effort": cand_eff,
                            "verified_effort": res.verified_effort,
                            "fallback_used": idx > 0,
                            "duration_ms": res.duration_ms,
                            "credits": ctx.attempts[-1]["delta_credits"],
                            "permission_denials_count": ctx.attempts_permission_denials("executor", "fix"),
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
                    return _finalize(
                        status=parsed.status,
                        review_status="NONE",
                        first_pass_ok=False,
                        executor_meta={
                            "model": ctx.actual_executor,
                            "effort": ctx.actual_executor_effort,
                            "verified_effort": res.verified_effort,
                            "fallback_used": ctx.executor_fallback_used,
                            "duration_ms": res.duration_ms,
                            "credits": ctx.attempts[-1]["delta_credits"],
                            "permission_denials_count": ctx.attempts_permission_denials("executor", "fix"),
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
            return _finalize_terminal(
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
            "credits": ctx.attempts[-1]["delta_credits"],
            "permission_denials_count": ctx.attempts_permission_denials("executor", "fix"),
        }

        # ---------------- Helper: run local verify + Stage 2 Cross-Review (with fix loop <= 1) ----------------
        def _run_fix_round(feedback: str, *, reason: str = "review_changes_requested") -> tuple[bool, dict[str, Any] | None]:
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
            scope_lines: list[str] = []
            if ctx.route.permission_mode == "read_only":
                scope_lines.append("- STRICTLY READ-ONLY: do NOT modify any file.")
            else:
                if ctx.allow_list:
                    scope_lines.append(
                        f"- Allowed file modifications (globs): {', '.join(ctx.allow_list)}. Do NOT touch files outside this allowlist."
                    )
                if ctx.deny_list:
                    scope_lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(ctx.deny_list)}.")
                if ctx.audit_list:
                    scope_lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(ctx.audit_list)}.")
                if ctx.forbid_commit:
                    scope_lines.append(
                        "- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits."
                    )
                if ctx.verify_list:
                    scope_lines.append(
                        "- Local verification commands (must pass before finishing): "
                        + ", ".join(f"`{c}`" for c in ctx.verify_list)
                    )
            restated = "\n".join(scope_lines) if scope_lines else "- (no additional scope restrictions)"
            fix_prompt = (
                f"[relaypass-qoder · Fix Round {ctx.fix_rounds}/{ctx.profile.policy.max_fix_rounds}]\n\n"
                "Restated scope rules (unchanged from Stage 1):\n"
                f"{restated}\n\n"
                f"{feedback.strip()}\n\n"
                "Fix ONLY the concrete issues above while keeping changes minimal, then finish with the required RELAY_STATUS trailer."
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
                res = _run_round_resilient(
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
                    timeout=ctx.timeout_for(ctx.actual_executor, effort=ctx.actual_executor_effort),
                    binary=ctx.binary,
                    max_output_tokens=ctx.max_output_tokens,
                    max_model_request_retries=ctx.max_model_request_retries,
                )
            except RelayError as exc:
                if exc.code not in RECOVERABLE_FALLBACK_CODES:
                    raise
                return False, _finalize_terminal(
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
            ctx.verify_accounted_effort(res, ctx.actual_executor_effort)
            saved_fix_response_path = _save_round_files(rdir, fix_prompt, res)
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
            ctx.executor_meta["permission_denials_count"] = ctx.attempts_permission_denials("executor", "fix")
            fix_delta_credits = ctx.attempts[-1]["delta_credits"]
            if _is_number(fix_delta_credits):
                ctx.executor_meta["credits"] = round(
                    (ctx.executor_meta.get("credits") or 0.0) + float(fix_delta_credits), 6
                )
            ctx.exec_gate_touched = list(gate.touched_files)
            parsed_fix = parse_turn_response(res.response_text, role=ctx.slot_role)
            ctx.exec_parsed_summary = parsed_fix.summary or ctx.exec_parsed_summary
            _record_job_round(
                rdir,
                round_index=ctx.round_seq,
                kind="reply",
                result=res,
                parsed_dict=parsed_fix.to_dict(),
                gate_obj=gate,
                delta_credits=fix_delta_credits,
                response_path=saved_fix_response_path,
            )
            ctx.emit_phase(
                "gate_checked",
                round_index=ctx.round_seq,
                role=ctx.slot_role,
                passed=bool(gate.passed),
                touched_count=len(gate.touched_files),
                violations_count=len(gate.violations),
            )
            if not gate.passed:
                return False, _finalize(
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
                return False, _finalize(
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

        def _run_verify_and_gate(
            *,
            review_status: str,
            reviewer_meta_arg: dict[str, Any] | None = None,
            review_summary_arg: str = "",
            inferred_verdict_arg: bool = False,
        ) -> tuple[Any, dict[str, Any] | None]:
            peer_before_verify = ctx.store.peer_worker_allow_globs(ctx.rid, cwd=ctx.exec_cwd)
            vr = _run_and_save_verify()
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
                return vr, _finalize(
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

        # Pre-review local verification loop (edit routes only)
        while ctx.route.permission_mode == "edit" and ctx.verify_list:
            ctx.progress(f"Local verify running {len(ctx.verify_list)} command(s)...")
            vr, gate_early = _run_verify_and_gate(review_status="NONE")
            if gate_early is not None:
                return gate_early
            if vr.passed:
                ctx.progress("Local verify -> PASS")
                break
            ctx.progress("Local verify -> FAIL")
            fail_msg = "Local verification commands failed:\n\n" + format_verify_failure(vr)
            ok_fix, early = _run_fix_round(fail_msg, reason="verify_failed")
            if early is not None:
                return early
            if not ok_fix:
                return _finalize(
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

        # Routes without Stage 2 Reviewer (explore_and_spec) or explicitly authorized skip_review
        if ctx.route.reviewer is None or ctx.skip_review:
            rstat = "NONE" if ctx.route.reviewer is None else "SKIPPED"
            return _finalize(
                status="READY_FOR_COORDINATOR",
                review_status=rstat,
                first_pass_ok=(ctx.fix_rounds == 0),
                executor_meta=ctx.executor_meta,
                reviewer_meta=None,
                touched_files=ctx.exec_gate_touched,
                findings=[],
                executor_summary=ctx.exec_parsed_summary,
            )

        # ---------------- Stage 2: Independent Read-Only Cross-Reviewer ----------------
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
                    return _finalize_terminal(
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
                        res = _run_round_resilient(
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
                            timeout=ctx.timeout_for(rmodel, effort=reff, is_reviewer=True),
                            binary=ctx.binary,
                            max_output_tokens=ctx.max_output_tokens,
                            max_model_request_retries=ctx.max_model_request_retries,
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
                        res = _run_round_resilient(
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
                            timeout=ctx.timeout_for(rmodel, effort=reff, is_reviewer=True),
                            binary=ctx.binary,
                            max_output_tokens=ctx.max_output_tokens,
                            max_model_request_retries=ctx.max_model_request_retries,
                        )
                    ctx.verify_accounted_effort(res, reff)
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
                    rev_delta_credits = ctx.attempts[-1]["delta_credits"]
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
                        "permission_denials_count": ctx.attempts_permission_denials("reviewer", "reviewer_clarify"),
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
                    _record_job_round(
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
                        return _finalize(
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
                        clar_prompt = (
                            "Your previous review omitted a valid final trailer. Do NOT re-read the codebase or add "
                            "new findings; output ONLY the final trailer lines:\n"
                            "REVIEW_VERDICT: PASS | CHANGES_REQUESTED | BLOCKED\n"
                            "REVIEW_SUMMARY: <one concise sentence>\n"
                            "RELAY_REASON: <only if BLOCKED, else blank>"
                        )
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
                        try:
                            clar_timeout = min(
                                ctx.timeout_for(rmodel, effort=reff, is_reviewer=True),
                                ctx.profile.policy.clarification_timeout,
                            )
                            clar_kwargs: dict[str, Any] = {}
                            if ctx.max_turns_supported:
                                clar_kwargs["max_turns"] = ctx.profile.policy.clarification_max_turns
                            clar_res = _run_round_resilient(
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
                                binary=ctx.binary,
                                max_output_tokens=ctx.max_output_tokens,
                                max_model_request_retries=ctx.max_model_request_retries,
                                **clar_kwargs,
                            )
                            ctx.verify_accounted_effort(clar_res, reff)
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
                            clar_delta_credits = ctx.attempts[-1]["delta_credits"]
                            next_reviewer_meta["duration_ms"] = int(
                                next_reviewer_meta.get("duration_ms") or 0
                            ) + clar_res.duration_ms
                            next_reviewer_meta["permission_denials_count"] = ctx.attempts_permission_denials(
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
                                review_summary_entry = {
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
                            _record_job_round(
                                clar_dir,
                                round_index=ctx.round_seq,
                                kind="review_clarify",
                                result=clar_res,
                                parsed_dict=parsed_clar_turn,
                                gate_obj=clar_gate,
                                delta_credits=clar_delta_credits,
                                response_path=clar_response_path,
                                review_summary_entry=review_summary_entry if clar_adopted else None,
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
                                return _finalize(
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
                return _finalize_terminal(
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
                return _finalize_terminal(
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
                return _finalize(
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
                return _finalize(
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
                return _finalize(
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
                return _finalize(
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
                return _finalize(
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
            ok_fix, early = _run_fix_round(feedback)
            if early is not None:
                return early
            if not ok_fix:
                return _finalize(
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
                vr, gate_early = _run_verify_and_gate(
                    review_status="CHANGES_REQUESTED",
                    reviewer_meta_arg=ctx.reviewer_meta,
                    review_summary_arg=rev_parsed["summary"],
                    inferred_verdict_arg=inferred_v,
                )
                if gate_early is not None:
                    return gate_early
                if not vr.passed:
                    return _finalize(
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
    except BaseException as exc:
        if ctx.job_record is not None and not ctx.finalized:
            error_info = exc.to_dict() if isinstance(exc, RelayError) else {"code": "unexpected_error", "message": str(exc)}
            gate_failed = False
            if ctx.active_gate_baseline is not None:
                with contextlib.suppress(Exception):
                    err_gate, err_touched = _evaluate_terminal_gate(
                        ctx.active_gate_baseline,
                        reviewer=ctx.active_gate_reviewer,
                        prior_touched=ctx.job_record.get("touched_files") or [],
                    )
                    ctx.job_record["touched_files"] = err_touched
                    if err_touched:
                        ctx.patch_path = export_worktree_patch(ctx.exec_cwd, err_touched, ctx.run_dir / "changes.patch")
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
                "attempts": ctx.attempts,
                "permission_denials_count": ctx.total_permission_denials(),
                "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(ctx.attempts),
                "failed_credits": ctx.failed_credits_sum if ctx.has_failed_credits else None,
                "failed_duration_ms": ctx.failed_duration_ms,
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
        raise
    finally:
        ctx.store.release_slot(ctx.rid, pid=os.getpid())
        if ctx.effective_auto_prune:
            try:
                prune_result = ctx.prune_jobs_fn(
                    ctx.store.root,
                    keep_last=ctx.profile.policy.prune_keep_last,
                    max_age_days=ctx.profile.policy.prune_max_age_days,
                    exclude_run_ids=(ctx.rid,),
                )
                if prune_result["pruned_count"] > 0:
                    ctx.progress(
                        f"auto-pruned {prune_result['pruned_count']} job(s); "
                        f"freed {prune_result['freed_bytes']} bytes",
                    )
            except Exception as exc:  # noqa: BLE001 -- pruning must never break a finished run
                ctx.progress(f"warning: auto-prune failed: {exc}")
        if ctx.effective_auto_prune and ctx.profile.policy.auto_prune_qoder_orphans:
            try:
                prune_qoder_orphan_transcripts(state_dir=ctx.store.root)
                prune_qoder_orphan_logs(
                    state_dir=ctx.store.root,
                    max_age_days=ctx.profile.policy.prune_max_age_days,
                )
            except Exception as exc:  # noqa: BLE001 -- cleanup must never fail a completed run
                ctx.progress(f"warning: qoder orphan prune failed: {exc}")


def reply_task(
    *,
    run_id: str,
    message: str,
    state_dir: Path | None = None,
    profile_path: Path | None = None,
    trial_log_path: Path | None = None,
    skip_review: bool = False,
    auto_prune: bool | None = None,
    timeout_override: int | None = None,
    reviewer_timeout_override: int | None = None,
    verify_timeout: int = 300,
    max_output_tokens: int | None = None,
    max_model_request_retries: int | None = None,
    max_turns_override: int | None = None,
    context_window_override: int | None = None,
    binary: str | None = None,
    quiet: bool = False,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    adapter_factory: Callable[[], BackendAdapter] | None = None,
    transient_retry_delay: float = 3.0,
) -> dict[str, Any]:
    """Resume a persisted job's native session with a Coordinator reply and rerun the shared pipeline."""
    if not (message or "").strip():
        raise RelayError("empty_message", "Reply message cannot be empty")
    profile = load_profile(profile_path)
    store = JobStore(state_dir or default_state_dir(), max_concurrent=resolve_max_concurrent(profile))
    job = store.load_job(run_id)
    state = str(job.get("state") or "")
    if state == "gate_failed":
        raise RelayError(
            "job_gate_failed",
            f"Job {run_id!r} failed the mechanical gate; run `relaypass revert` before replying.",
        )
    if state in ("accepted", "cancelled", "reverted"):
        raise RelayError("job_terminal", f"Job {run_id!r} is terminal ({state}); it cannot be resumed.")
    resume_sid = job.get("native_session_id")
    if not resume_sid:
        raise RelayError(
            "session_unavailable",
            f"Job {run_id!r} has no recorded native_session_id; the session cannot be resumed.",
        )

    task_type = job.get("task_type")
    if not task_type:
        report_file = store.job_dir(run_id) / "relay_report.json"
        if report_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                prior_report = json.loads(report_file.read_text(encoding="utf-8"))
                if isinstance(prior_report, dict) and prior_report.get("task_type"):
                    task_type = str(prior_report["task_type"])
    task_type = str(task_type or profile.policy.default_route)
    route = resolve_route(profile, task_type)
    if skip_review and not route.allow_skip_review:
        raise RelayError(
            "skip_review_forbidden",
            f"Route {route.name!r} strictly forbids skipping independent cross-review.",
        )

    job_model = validate_model_allowed(str(job.get("model") or route.executor))
    stored_effort = job.get("effort")
    resolve_effort_strict(
        profile,
        job_model,
        requested=str(stored_effort) if stored_effort is not None else None,
    )
    exec_cwd = Path(str(job.get("cwd") or ""))
    if not exec_cwd.is_dir():
        raise RelayError("invalid_cwd", f"Recorded workspace directory does not exist: {exec_cwd}")

    original_brief = str(job.get("brief") or "").strip()
    reply_brief = (
        f"{original_brief}\n\n[Coordinator Reply]\n{message.strip()}".strip()
        if original_brief
        else message.strip()
    )
    saved_rev_effort = job.get("reviewer_effort")
    saved_rev_hard = bool(job.get("reviewer_hard", False))
    eff_rev_effort = str(saved_rev_effort) if isinstance(saved_rev_effort, str) and saved_rev_effort.strip() else None
    eff_rev_hard = saved_rev_hard if eff_rev_effort is None else False
    eff_max_output = max_output_tokens if max_output_tokens is not None else job.get("max_output_tokens")
    eff_max_retries = (
        max_model_request_retries
        if max_model_request_retries is not None
        else job.get("max_model_request_retries")
    )
    eff_max_turns = max_turns_override if max_turns_override is not None else job.get("max_turns_override")
    eff_context_window = (
        context_window_override if context_window_override is not None else job.get("context_window_override")
    )
    return run_task(
        cwd=exec_cwd,
        brief=reply_brief,
        task_type=task_type,
        profile_path=profile_path,
        state_dir=state_dir,
        trial_log_path=trial_log_path,
        reviewer_effort=eff_rev_effort,
        reviewer_hard=eff_rev_hard,
        skip_review=skip_review,
        auto_prune=auto_prune,
        timeout_override=timeout_override,
        reviewer_timeout_override=reviewer_timeout_override,
        verify_timeout=verify_timeout,
        max_output_tokens=eff_max_output,
        max_model_request_retries=eff_max_retries,
        max_turns_override=eff_max_turns,
        context_window_override=eff_context_window,
        binary=binary,
        quiet=quiet,
        run_id=run_id,
        on_event=on_event,
        adapter_factory=adapter_factory,
        transient_retry_delay=transient_retry_delay,
        _reply_job=job,
        _reply_message=message.strip(),
    )
