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
from relaypass.core import RelayError
from relaypass.policy import create_worktree, remove_worktree, run_verify_commands
from relaypass.policy_content import validate_content_gate_args
from relaypass.runner_rereview import build_incremental_fix_diff, capture_text_files
from relaypass.store import JobStore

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
    AttemptLedger,
    InvocationPolicy,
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
    initialize_job_state,
)
from .executor import run_fix_round, run_stage1_executor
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
from .prune import prune_jobs, prune_qoder_orphan_logs, prune_qoder_orphan_transcripts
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
    finalize_report,
    handle_unhandled_exception,
)
from .reviewer import (
    _ANY_HEADING_RE,
    _FENCE_RE,
    _FINDINGS_HEADING_RE,
    _SINGLE_VERDICT_RE,
    _VERDICT_RE,
    _parse_qoder_review,
    run_stage2_review_loop,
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
from .verification import evaluate_terminal_gate, run_pre_review_verify_loop

__all__ = [
    "RECOVERABLE_FALLBACK_CODES", "SESSION_RESUME_CODES", "_ANY_HEADING_RE", "_DIFF_MAX_CHARS", "_EXTERNAL_PATH_RE", "_EXTERNAL_PATH_TRAILING",
    "_FENCE_RE", "_FINDINGS_HEADING_RE", "_NETWORK_DROP_MARKERS", "_NON_NETWORK_STOP_MARKERS", "_REPORT_FINDINGS_CAP", "_SINGLE_VERDICT_RE",
    "_TRUNCATION_MARKER_PREFIX", "_VERDICT_RE", "QoderAdapter", "_ContextWindowQoderAdapter", "_append_error_detail", "_append_trial_metric",
    "_blocking_findings", "_build_credits_summary", "_build_executor_prompt", "_build_fix_feedback", "_build_prior_review_block", "_build_reply_prompt",
    "_build_rereview_resume_prompt", "_build_reviewer_prompt", "_cap_display_findings", "_current_branch", "_cwd_key", "_dedupe_preserve_order",
    "_default_branch_names", "_detect_external_brief_paths", "_enrich_qoder_error", "_error_credits", "_error_permission_denials", "_extract_partial_stream_telemetry",
    "_fence_block", "_format_diff_excerpt", "_format_verify_compact", "_format_verify_finding", "_gate_error_info", "_git_diff_stat",
    "_git_stdout", "_has_peer_writer", "_incremental_credits", "_is_default_branch", "_is_git_worktree_repo", "_is_linked_worktree",
    "_is_number", "_is_resumable_network_error", "_is_zero_turn_transient_error", "_load_prompt_template", "_parse_qoder_review", "_path_inside",
    "_permission_denial_count", "_progress", "_raise_deferred_effort_error", "_read_transcript_context_window", "_resolve_fallback_effort", "_resolve_should_isolate",
    "_result_permission_denials", "_run_round_accepts", "_save_round_files", "_unaccounted_timeout_rounds", "_verify_effort_post_round",
    "load_trial_stats", "prune_jobs", "reply_task", "run_task", "run_verify_commands",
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
            "invalid_args", f"worktree_mode must be one of 'never', 'auto', 'always'; got {worktree_mode!r}"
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
            "skip_review_forbidden", f"Route {route.name!r} strictly forbids skipping independent cross-review."
        )
    if verify_cmds and route.permission_mode == "read_only":
        raise RelayError(
            "conflicting_args", f"--verify-cmd is not supported on read-only route {route.name!r}."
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
            "invalid_args", f"context_window_override must be an integer >= 0 (0 disables profile default), got {context_window_override!r}"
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
                session_credits[str(prior_sid)] = round(session_credits.get(str(prior_sid), 0.0) + float(prior_credits), 6)
    events_log_path = run_dir / "events.jsonl"
    calls = InvocationPolicy(
        profile=profile, binary=binary, transient_retry_delay=transient_retry_delay,
        timeout_override=timeout_override, reviewer_timeout_override=reviewer_timeout_override,
        max_output_tokens=max_output_tokens, max_model_request_retries=max_model_request_retries,
        max_turns_override=max_turns_override, context_window_override=context_window_override,
        max_turns_supported=max_turns_supported, context_window_supported=context_window_supported,
    )
    ctx = RunContext(
        calls=calls, ledger=AttemptLedger(session_credits=session_credits),
        rid=rid, t_start=t_start, reply_mode=reply_mode, brief=brief, reply_message=_reply_message,
        source_cwd=source_cwd, exec_cwd=exec_cwd, report_source_cwd=report_source_cwd,
        report_worktree_path=report_worktree_path, worktree_info=worktree_info, route=route,
        store=store, run_dir=run_dir, events_log_path=events_log_path, tlog=tlog, adapter=adapter,
        slot_role=slot_role, allow_list=allow_list, deny_list=deny_list, audit_list=audit_list,
        verify_list=verify_list, forbid_commit=forbid_commit, allow_non_git=allow_non_git,
        eff_max_files=eff_max_files, eff_max_diff=eff_max_diff, eff_block_secrets=eff_block_secrets,
        effort=effort, hard=hard, exec_eff_primary=exec_eff_primary, exec_eff_fallback=exec_eff_fallback,
        exec_fb_deferred=exec_fb_deferred, reply_model=reply_model, reply_resume_sid=reply_resume_sid,
        reviewer_effort=reviewer_effort, reviewer_hard=reviewer_hard, rev_eff_primary=rev_eff_primary,
        rev_eff_fallback=rev_eff_fallback, rev_fb_deferred=rev_fb_deferred, skip_review=skip_review,
        effective_auto_prune=effective_auto_prune, verify_timeout=verify_timeout, quiet=quiet, on_event=on_event,
        preflight_paths=preflight_paths, preflight_warnings=preflight_warnings,
        run_verify_fn=run_verify_commands, append_trial_metric_fn=_append_trial_metric,
        prune_jobs_fn=prune_jobs, round_seq=round_seq,
    )

    try:
        initialize_job_state(ctx, reply_job=_reply_job)

        if ctx.preflight_paths:
            ctx.progress(
                "preflight warning: brief references external path(s) outside cwd: " + ", ".join(ctx.preflight_paths)
            )
            ctx.emit_phase("external_brief_paths_warning", paths=list(ctx.preflight_paths))

        early = run_stage1_executor(ctx)
        if early is not None:
            return early

        early = run_pre_review_verify_loop(ctx, run_fix_fn=run_fix_round)
        if early is not None:
            return early

        # Routes without Stage 2 Reviewer (explore_and_spec) or explicitly authorized skip_review
        if ctx.route.reviewer is None or ctx.skip_review:
            rstat = "NONE" if ctx.route.reviewer is None else "SKIPPED"
            return finalize_report(
                ctx, status="READY_FOR_COORDINATOR", review_status=rstat, first_pass_ok=(ctx.fix_rounds == 0),
                executor_meta=ctx.executor_meta, reviewer_meta=None, touched_files=ctx.exec_gate_touched,
                findings=[], executor_summary=ctx.exec_parsed_summary,
            )

        return run_stage2_review_loop(ctx)
    except BaseException as exc:
        handle_unhandled_exception(ctx, exc, evaluate_gate_fn=evaluate_terminal_gate)
        raise
    finally:
        ctx.store.release_slot(ctx.rid, pid=os.getpid())
        if ctx.effective_auto_prune:
            try:
                prune_result = ctx.prune_jobs_fn(
                    ctx.store.root, keep_last=ctx.profile.policy.prune_keep_last,
                    max_age_days=ctx.profile.policy.prune_max_age_days, exclude_run_ids=(ctx.rid,),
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
