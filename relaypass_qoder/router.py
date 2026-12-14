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
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import relaypass.policy as _relaypass_policy
from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import (
    RelayError,
    RoundResult,
    parse_turn_response,
    utc_now,
)
from relaypass.policy import (
    WorkspaceSnapshot,
    backup_pre_dirty_files,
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
    "_dedupe_preserve_order",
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
    "_incremental_credits",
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
    "_result_permission_denials",
    "_run_round_accepts",
    "_save_round_files",
    "_unaccounted_timeout_rounds",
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


# Optional forward-compatible resolver; relaypass 1.7.1 has no such helper.
_upstream_worktree_decision: Any = getattr(_relaypass_policy, "resolve_worktree_decision", None)


def _git_stdout(cwd: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def _is_git_worktree_repo(cwd: Path) -> bool:
    return _git_stdout(cwd, "rev-parse", "--is-inside-work-tree") == "true"


def _current_branch(cwd: Path) -> str | None:
    return _git_stdout(cwd, "rev-parse", "--abbrev-ref", "HEAD")


def _default_branch_names(cwd: Path) -> set[str]:
    names = {"main", "master"}
    sym = _git_stdout(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if sym:
        names.add(sym.rsplit("/", 1)[-1])
    return names


def _is_default_branch(cwd: Path) -> bool:
    branch = _current_branch(cwd)
    if not branch or branch == "HEAD":
        return False
    return branch in _default_branch_names(cwd)


def _is_linked_worktree(cwd: Path) -> bool:
    if (cwd / ".git").is_file():
        return True
    git_dir = _git_stdout(cwd, "rev-parse", "--git-dir")
    common_dir = _git_stdout(cwd, "rev-parse", "--git-common-dir")
    if not git_dir or not common_dir:
        return False
    try:
        return Path(git_dir).resolve() != Path(common_dir).resolve()
    except (OSError, RuntimeError):
        return False


def _cwd_key(cwd: Path) -> str:
    try:
        norm = str(cwd.resolve())
    except (OSError, RuntimeError):
        norm = str(cwd)
    return norm.casefold() if os.name == "nt" or sys.platform == "darwin" else norm


def _has_peer_writer(store: JobStore, rid: str, cwd: Path) -> bool:
    """Detect a live peer worker on the same checkout.

    Slot presence is authoritative, not allow-glob contents: unrestricted workers
    registered without --allow contribute an empty glob list.
    """
    try:
        key = _cwd_key(cwd)
        for other_id, slot in store.active_slots().items():
            if other_id == rid or not isinstance(slot, dict):
                continue
            if slot.get("role") == "worker" and slot.get("cwd_key") == key:
                return True
        return False
    except Exception:  # noqa: BLE001 -- peer probing is advisory only
        return False


def _resolve_should_isolate(
    *, mode: str, source_cwd: Path, store: JobStore, rid: str
) -> tuple[bool, str]:
    """Resolve whether to create an isolated worktree for an edit route."""
    if mode == "never":
        return False, "disabled"
    if mode == "always":
        return True, "forced"
    peer_writer = _has_peer_writer(store, rid, source_cwd)
    if _upstream_worktree_decision is not None:  # pragma: no cover - absent on 1.7.1
        try:
            should_isolate, reason = _upstream_worktree_decision(
                source_cwd,
                worktree_mode=mode,
                has_peer_writer=peer_writer,
                role="worker",
            )
            return bool(should_isolate), str(reason or "upstream")
        except Exception:  # noqa: BLE001, S110 -- fall back to the local resolver
            pass
    if not _is_git_worktree_repo(source_cwd):
        return False, "non_git"
    if peer_writer:
        return True, "peer_writer"
    if _is_default_branch(source_cwd):
        return True, "default_branch"
    if _is_linked_worktree(source_cwd):
        return False, "already_linked_worktree"
    return False, "task_branch"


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

    def _max_turns_for(model_name: str) -> int | None:
        if max_turns_override is not None:
            return int(max_turns_override)
        spec = profile.models.get(model_name)
        return spec.max_turns if spec is not None else None

    def _context_window_for(model_name: str) -> int | None:
        if context_window_override is not None:
            return None if int(context_window_override) == 0 else int(context_window_override)
        spec = profile.models.get(model_name)
        return spec.context_window if spec is not None else None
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

    fallback_events: list[dict[str, Any]] = []
    fix_rounds = 0
    if reply_mode:
        assert _reply_job is not None
        prior_rounds = list(_reply_job.get("rounds") or [])
        round_seq = max(
            (int(r.get("round_index") or 0) for r in prior_rounds if isinstance(r, dict)),
            default=len(prior_rounds),
        )
    else:
        round_seq = 0
    executor_log: str | None = None
    reviewer_log: str | None = None
    verify_log: str | None = None
    last_verify_dict: dict[str, Any] | None = None
    patch_path: str | None = None
    job_record: dict[str, Any] | None = None
    initial_snap: Any = None
    active_gate_baseline: Any = None
    active_gate_reviewer = False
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
    attempts: list[dict[str, Any]] = []
    failed_credits_sum = 0.0
    has_failed_credits = False
    failed_duration_ms = 0
    finalized = False
    events_log_path = run_dir / "events.jsonl"

    def _emit_phase(event_type: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {"ts": utc_now(), "event": event_type, "job_id": rid, **fields}
        with contextlib.suppress(OSError), events_log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        if on_event is not None:
            on_event(event)
        return event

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
        if job_record is None:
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
        job_record["rounds"].append(record)
        job_record["credits_summary"] = _build_credits_summary(job_record["rounds"])
        if kind in ("start", "reply") and result.native_session_id:
            job_record["native_session_id"] = result.native_session_id
        if review_summary_entry is not None:
            job_record["last_review"] = review_summary_entry
        store.save_job(job_record)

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
        if job_record is None:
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

        if attempts:
            attempts[-1].update({
                "assistant_turns": telemetry["assistant_turns"],
                "tool_calls": telemetry["tool_calls"],
                "last_tool": telemetry["last_tool"],
                "stdout_bytes": telemetry["stdout_bytes"],
                "error_code": exc.code,
                "error_message": exc.message,
                "permission_denials_count": telemetry["permission_denials_count"],
            })

        job_record["rounds"].append(record)
        job_record["credits_summary"] = _build_credits_summary(job_record["rounds"])
        store.save_job(job_record)

    def _account_attempt(
        *,
        stage: str,
        started: float,
        result: RoundResult | None = None,
        error: RelayError | None = None,
        **kwargs: Any,
    ) -> float | None:
        nonlocal failed_credits_sum, has_failed_credits, failed_duration_ms
        details = (error.details or {}) if error else {}
        reported = result.credits if result is not None else _error_credits(error) if error else None
        session_id = (
            result.native_session_id
            if result is not None
            else details.get("native_session_id") or kwargs.get("resume_session_id")
        )
        delta = _incremental_credits(session_id, reported, session_credits)
        duration_ms = (
            int(result.duration_ms)
            if result is not None
            else max(0, round((time.perf_counter() - started) * 1000))
        )
        attempt = {
            "stage": stage,
            "model": result.model if result is not None else kwargs.get("model"),
            "effort": result.effort if result is not None else kwargs.get("effort"),
            "verified_effort": result.verified_effort if result is not None else None,
            "timeout": kwargs.get("timeout"),
            "duration_ms": duration_ms,
            "reported_credits": float(reported) if _is_number(reported) else None,
            "delta_credits": delta,
            "outcome": "success" if error is None else "error",
            "error_code": error.code if error else None,
            "permission_denials_count": (
                _result_permission_denials(result)
                if result is not None
                else (_error_permission_denials(error) if error is not None else 0)
            ),
            "attempt_index": len(attempts) + 1,
        }
        attempts.append(attempt)
        if error is not None:
            failed_duration_ms += duration_ms
            if delta is not None:
                has_failed_credits = True
                failed_credits_sum = round(failed_credits_sum + delta, 6)
        return delta

    def _attempts_permission_denials(*stages: str) -> int:
        wanted = set(stages)
        return sum(
            int(a.get("permission_denials_count") or 0)
            for a in attempts
            if isinstance(a, dict) and a.get("stage") in wanted
        )

    def _verify_accounted_effort(result: RoundResult, requested_effort: str) -> None:
        nonlocal failed_credits_sum, has_failed_credits, failed_duration_ms
        try:
            _verify_effort_post_round(result, requested_effort)
        except RelayError as exc:
            attempt = attempts[-1]
            attempt["outcome"] = "error"
            attempt["error_code"] = exc.code
            failed_duration_ms += attempt["duration_ms"]
            delta = attempt.get("delta_credits")
            if _is_number(delta):
                has_failed_credits = True
                failed_credits_sum = round(failed_credits_sum + float(delta), 6)
            raise

    def _timeout_for(model_name: str, *, effort: str | None = None, is_reviewer: bool = False) -> int:
        if is_reviewer and reviewer_timeout_override is not None:
            return int(reviewer_timeout_override)
        if timeout_override is not None:
            return int(timeout_override)
        spec = profile.models[model_name]
        if (
            spec.hard_timeout is not None
            and effort == spec.hard_effort
            and spec.hard_effort != spec.default_effort
        ):
            return spec.hard_timeout
        return spec.timeout

    def _run_and_save_verify() -> Any:
        nonlocal last_verify_dict, verify_log
        _emit_phase("verify_started", commands_count=len(verify_list))
        vr = run_verify_commands(exec_cwd, verify_list, timeout=int(verify_timeout))
        verify_dict = vr.to_dict()
        last_verify_dict = verify_dict
        vp = store.round_dir(rid, max(1, round_seq)) / "verify.json"
        vp.write_text(json.dumps(verify_dict, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        verify_log = str(vp)
        if job_record is not None:
            verify_results = list(verify_dict.get("results") or [])
            failed_cmds = [str(item["command"]) for item in verify_results if not item.get("passed")]
            job_record["last_verify"] = {
                "passed": bool(vr.passed),
                "commands_count": len(verify_results),
                "failed_commands": failed_cmds,
                "report_path": verify_log,
                "results": verify_results,
            }
            store.save_job(job_record)
        _emit_phase(
            "verify_completed",
            passed=bool(vr.passed),
            commands_count=len(vr.results),
            failed_count=sum(1 for item in vr.results if not item.get("passed")),
        )
        return vr

    def _run_round_resilient(
        *, round_dir: Path, label: str, stage: str, round_index: int, **kwargs: Any
    ) -> RoundResult:
        if max_turns_supported and "max_turns" not in kwargs:
            effective_max_turns = _max_turns_for(str(kwargs.get("model") or ""))
            if effective_max_turns is not None:
                kwargs["max_turns"] = effective_max_turns
        if context_window_supported and "context_window" not in kwargs:
            effective_cw = _context_window_for(str(kwargs.get("model") or ""))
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
            result = adapter.run_round(round_dir=round_dir, **kwargs)
            _account_attempt(stage=stage, started=started, result=result, **kwargs)
            return result
        except RelayError as exc:
            enriched = _enrich_qoder_error(exc, round_dir)
            delta = _account_attempt(
                stage=stage,
                started=started,
                error=enriched,
                **kwargs,
            )
            resume_sid = _is_resumable_network_error(enriched)
            if resume_sid is not None:
                _progress(
                    quiet,
                    f"{label}: transient network drop ({enriched.code}); warm-resuming session {resume_sid[:8]} once...",
                )
                if transient_retry_delay > 0:
                    time.sleep(transient_retry_delay)
                _emit_phase(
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
                    result = adapter.run_round(round_dir=retry_dir, **retry_kwargs)
                    _account_attempt(stage=stage, started=retry_started, result=result, **retry_kwargs)
                    return result
                except RelayError as retry_exc:
                    retry_enriched = _enrich_qoder_error(retry_exc, retry_dir)
                    retry_delta = _account_attempt(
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
            _progress(quiet, f"{label}: zero-turn transient error ({exc.message}); retrying once...")
            if transient_retry_delay > 0:
                time.sleep(transient_retry_delay)
            started = time.perf_counter()
            try:
                result = adapter.run_round(round_dir=round_dir, **kwargs)
                _account_attempt(stage=stage, started=started, result=result, **kwargs)
                return result
            except RelayError as exc2:
                exc2 = _enrich_qoder_error(exc2, round_dir)
                delta2 = _account_attempt(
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
        nonlocal patch_path, finalized
        if touched_files:
            patch_path = export_worktree_patch(exec_cwd, touched_files, run_dir / "changes.patch")
        diff_stat = _git_diff_stat(exec_cwd, touched_files)
        verify_compact, _ = _format_verify_compact(last_verify_dict)
        wall_ms = round((time.perf_counter() - t_start) * 1000)
        primary_pass_ok = bool(first_pass_ok and not fallback_events)
        report_path = run_dir / "relay_report.json"
        report: dict[str, Any] = {
            "run_id": rid,
            "version": __version__,
            "task_type": route.name,
            "permission_mode": route.permission_mode,
            "status": status,
            "review_status": review_status,
            "first_pass_ok": first_pass_ok,
            "primary_pass_ok": primary_pass_ok,
            "inferred_verdict": bool(inferred_verdict),
            "fix_rounds": fix_rounds,
            "wall_clock_ms": wall_ms,
            "cwd": str(exec_cwd),
            "source_cwd": report_source_cwd,
            "worktree_path": report_worktree_path,
            "executor": executor_meta,
            "reviewer": reviewer_meta,
            "executor_summary": executor_summary,
            "review_summary": review_summary,
            "findings": _cap_display_findings(list(findings)),
            "touched_files": touched_files,
            "diff_stat": diff_stat,
            "patch_path": patch_path,
            "verify": verify_compact,
            "fallback_events": fallback_events,
            "attempts": attempts,
            "permission_denials_count": sum(
                int(a.get("permission_denials_count") or 0) for a in attempts if isinstance(a, dict)
            ),
            "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(attempts),
            "failed_credits": failed_credits_sum if has_failed_credits else None,
            "failed_duration_ms": failed_duration_ms,
            "audit_delivered": bool(
                route.permission_mode == "read_only" and review_status in ("PASS", "CHANGES_REQUESTED")
            ),
            "review_pass_first_try": bool(review_status == "PASS" and fix_rounds == 0),
            "error": error_info,
            "preflight_warnings": list(preflight_warnings),
            "artifacts": {
                "run_dir": str(run_dir),
                "executor_log": executor_log,
                "reviewer_log": reviewer_log,
                "verify_log": verify_log,
                "events_log": str(events_log_path),
                "report_path": str(report_path),
                "trial_log": str(tlog),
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
        if job_record is not None:
            state_map = {
                "READY_FOR_COORDINATOR": "ready_for_final_review",
                "GATE_FAILED": "gate_failed",
                "NEED_INPUT": "need_input",
                "BLOCKED": "blocked",
                "VERIFY_FAILED": "verify_failed",
            }
            job_record["state"] = state_map.get(status, status.lower())
            job_record["touched_files"] = list(touched_files)
            job_record["patch_path"] = patch_path
            if executor_meta:
                job_record["model"] = executor_meta.get("model") or job_record["model"]
                job_record["effort"] = executor_meta.get("effort") or job_record["effort"]
            job_record["last_error"] = error_info
            store.save_job(job_record)
        _emit_phase(
            "completed",
            state=job_record["state"] if job_record is not None else status.lower(),
            status=status,
            review_status=review_status,
            operation="reply" if reply_mode else "run",
            rounds_count=len(job_record["rounds"]) if job_record is not None else round_seq,
        )
        finalized = True
        try:
            _append_trial_metric(tlog, report)
        except (OSError, RelayError) as exc:
            _progress(quiet, f"warning: failed to append trial metric to {tlog}: {exc}")
        return report

    def _evaluate_terminal_gate(
        baseline: Any,
        *,
        reviewer: bool,
        prior_touched: list[str] | None = None,
    ) -> tuple[Any, list[str]]:
        after = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
        peers = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
        gate = evaluate_gate(
            baseline,
            after,
            role="readonly" if reviewer else slot_role,
            allow_globs=None if reviewer else allow_list,
            deny_globs=deny_list,
            forbid_commit=True if reviewer else forbid_commit,
            allow_non_git=allow_non_git,
            ignore_peer_globs=peers,
            cwd=None if reviewer else exec_cwd,
            max_files_changed=None if reviewer else eff_max_files,
            max_diff_lines=None if reviewer else eff_max_diff,
            block_secrets=False if reviewer else eff_block_secrets,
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
                allow_globs=allow_list,
                deny_globs=deny_list,
                role="readonly" if reviewer else slot_role,
            )
        return _finalize(status=status, **report_kwargs)

    try:
        if reply_mode:
            assert _reply_job is not None
            initial_snap = WorkspaceSnapshot.from_dict(_reply_job["initial_snapshot"])
            active_gate_baseline = initial_snap
            active_gate_reviewer = False
            loaded_job = store.load_job(rid)
            if loaded_job is None:
                raise RelayError("job_not_found", f"Job {rid!r} could not be loaded for reply")
            job_record = loaded_job
            loaded_job.setdefault("rounds", [])
            loaded_job.setdefault("credits_summary", {})
            loaded_job.setdefault("allow_globs", allow_list)
            loaded_job.setdefault("deny_globs", deny_list)
            loaded_job.setdefault("audit_logs", audit_list)
            loaded_job.setdefault("verify_cmds", verify_list)
            loaded_job.setdefault("forbid_commit", bool(forbid_commit))
            loaded_job.setdefault("allow_non_git", bool(allow_non_git))
            loaded_job.setdefault("max_files_changed", eff_max_files)
            loaded_job.setdefault("max_diff_lines", eff_max_diff)
            loaded_job.setdefault("block_secrets", bool(eff_block_secrets))
            loaded_job.setdefault("initial_snapshot", initial_snap.to_dict())
            loaded_job.setdefault("task_type", route.name)
            loaded_job.setdefault("route_skip_review", bool(skip_review))
            loaded_job["state"] = "running"
            loaded_job["last_error"] = None
            store.save_job(loaded_job)
        else:
            initial_snap = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
            active_gate_baseline = initial_snap
            active_gate_reviewer = False
            backup_dir = run_dir / "pre_dirty_backups"
            has_backup = bool(not worktree_info and initial_snap.files and route.permission_mode == "edit")
            if has_backup:
                backup_pre_dirty_files(exec_cwd, initial_snap, backup_dir)
            job_record = {
                "job_id": rid,
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "state": "running",
                "cwd": str(exec_cwd),
                "source_cwd": str(source_cwd) if worktree_info else None,
                "worktree_path": worktree_info["worktree_path"] if worktree_info else None,
                "use_worktree": bool(worktree_info),
                "patch_path": None,
                "backup_dir": str(backup_dir) if has_backup else None,
                "role": slot_role,
                "backend": "qoder",
                "model": route.executor,
                "effort": exec_eff_primary,
                "allow_globs": allow_list,
                "deny_globs": deny_list,
                "audit_logs": audit_list,
                "verify_cmds": verify_list,
                "forbid_commit": bool(forbid_commit),
                "allow_non_git": bool(allow_non_git),
                "max_files_changed": eff_max_files,
                "max_diff_lines": eff_max_diff,
                "block_secrets": bool(eff_block_secrets),
                "reviewer_effort": reviewer_effort,
                "reviewer_hard": bool(reviewer_hard),
                "max_output_tokens": max_output_tokens,
                "max_model_request_retries": max_model_request_retries,
                "max_turns_override": max_turns_override,
                "context_window_override": context_window_override,
                "brief": brief.strip(),
                "task_type": route.name,
                "route_skip_review": bool(skip_review),
                "native_session_id": None,
                "initial_snapshot": initial_snap.to_dict(),
                "gate_baseline": {
                    "cwd": initial_snap.cwd,
                    "is_git": initial_snap.is_git,
                    "head": initial_snap.head,
                    "audit_logs": initial_snap.audit_logs,
                    "index_flags": initial_snap.index_flags,
                    "exclude_hash": initial_snap.exclude_hash,
                    "config_hash": initial_snap.config_hash,
                },
                "touched_files": [],
                "rounds": [],
                "credits_summary": {},
                "last_verify": None,
                "last_review": None,
                "last_error": None,
            }
            store.create_job(job_record)

        if preflight_paths:
            _progress(
                quiet,
                "preflight warning: brief references external path(s) outside cwd: "
                + ", ".join(preflight_paths),
            )
            _emit_phase("external_brief_paths_warning", paths=list(preflight_paths))

        # ---------------- Stage 1: Executor (with at most 1 fallback) ----------------
        if reply_mode:
            assert reply_model is not None
            exec_candidates: list[tuple[str, str | None]] = [(reply_model, exec_eff_primary)]
        else:
            exec_candidates = [(route.executor, exec_eff_primary)]
            if route.executor_fallback and (exec_eff_fallback or exec_fb_deferred) and profile.policy.max_executor_fallbacks >= 1:
                exec_candidates.append((route.executor_fallback, exec_eff_fallback))

        actual_executor: str | None = None
        actual_executor_effort: str | None = None
        actual_executor_sid: str | None = None
        executor_fallback_used = False
        exec_result: RoundResult | None = None
        exec_gate_touched: list[str] = []
        exec_parsed_summary = ""
        last_exec_err: RelayError | None = None

        for idx, (cand_model, cand_eff) in enumerate(exec_candidates):
            if cand_eff is None:
                _raise_deferred_effort_error(profile, cand_model, requested=effort, flag="--hard")
            assert cand_eff is not None
            round_seq += 1
            rdir = store.round_dir(rid, round_seq)
            peer_before = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            cand_brief = brief
            if idx > 0 and route.permission_mode == "edit":
                partial_snap = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
                partial_files = filter_peer_delta(
                    compute_delta(initial_snap, partial_snap),
                    role=slot_role,
                    allow_globs=allow_list,
                    deny_globs=deny_list,
                    ignore_peer_globs=peer_before,
                )
                if partial_files:
                    pstat = _git_diff_stat(exec_cwd, partial_files)
                    files_bullet = "\n".join(f"- `{p}`" for p in partial_files[:30])
                    stat_block = f"\n{_fence_block(pstat[:3000])}\n" if pstat else "\n"
                    cand_brief = (
                        f"{brief.strip()}\n\n"
                        "[Fallback Handoff Note]\n"
                        f"The previous primary executor ({exec_candidates[idx - 1][0]}) did not complete "
                        f"({last_exec_err.code if last_exec_err else 'failed'}), leaving partial edits already in the workspace:\n"
                        f"{files_bullet}\n"
                        f"{stat_block}"
                        "Inspect the existing working-tree changes first and complete/fix only what remains."
                    )
            if reply_mode:
                prompt = _build_reply_prompt(
                    _reply_message,
                    route=route,
                    round_index=round_seq,
                    allow_globs=allow_list,
                    deny_globs=deny_list,
                    audit_logs=audit_list,
                    forbid_commit=forbid_commit,
                    verify_cmds=verify_list,
                )
                resume_sid = reply_resume_sid
                _progress(
                    quiet,
                    f"Reply ({route.name}): resuming {cand_model} (effort={cand_eff})...",
                )
            else:
                prompt = _build_executor_prompt(
                    cand_brief,
                    route=route,
                    round_index=round_seq,
                    allow_globs=allow_list,
                    deny_globs=deny_list,
                    audit_logs=audit_list,
                    forbid_commit=forbid_commit,
                    verify_cmds=verify_list,
                )
                resume_sid = None
                _progress(quiet, f"Stage 1 ({route.name}): {cand_model} (effort={cand_eff}, mode={route.permission_mode})...")
            _emit_phase(
                "worker_started",
                round_index=round_seq,
                role=slot_role,
                backend="qoder",
                model=cand_model,
                effort=cand_eff,
                resuming=bool(resume_sid),
            )
            try:
                res = _run_round_resilient(
                    label=f"Stage 1 {cand_model}",
                    stage="executor",
                    round_index=round_seq,
                    prompt=prompt,
                    cwd=exec_cwd,
                    role=slot_role,
                    model=cand_model,
                    effort=cand_eff,
                    resume_session_id=resume_sid,
                    round_dir=rdir,
                    timeout=_timeout_for(cand_model, effort=cand_eff),
                    binary=binary,
                    max_output_tokens=max_output_tokens,
                    max_model_request_retries=max_model_request_retries,
                )
                _verify_accounted_effort(res, cand_eff)
                executor_log = _save_round_files(rdir, prompt, res)
                after_round = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
                peer_after = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
                # Gate against initial_snap so partial edits from an earlier timed-out
                # candidate are still mechanically gated and preserved in diff/patch/review.
                gate = evaluate_gate(
                    initial_snap,
                    after_round,
                    role=slot_role,
                    allow_globs=allow_list,
                    deny_globs=deny_list,
                    forbid_commit=forbid_commit,
                    allow_non_git=allow_non_git,
                    ignore_peer_globs=sorted(set(peer_before) | set(peer_after)),
                    cwd=exec_cwd,
                    max_files_changed=eff_max_files,
                    max_diff_lines=eff_max_diff,
                    block_secrets=eff_block_secrets,
                )
                parsed = parse_turn_response(res.response_text, role=slot_role)
                _record_job_round(
                    rdir,
                    round_index=round_seq,
                    kind="reply" if reply_mode else "start",
                    result=res,
                    parsed_dict=parsed.to_dict(),
                    gate_obj=gate,
                    delta_credits=attempts[-1]["delta_credits"],
                    response_path=executor_log,
                )
                _emit_phase(
                    "gate_checked",
                    round_index=round_seq,
                    role=slot_role,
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
                            "credits": attempts[-1]["delta_credits"],
                            "permission_denials_count": _attempts_permission_denials("executor", "fix"),
                        },
                        reviewer_meta=None,
                        touched_files=list(gate.touched_files),
                        findings=list(gate.violations),
                        error_info=_gate_error_info(
                            list(gate.violations),
                            list(gate.touched_files),
                            allow_globs=allow_list,
                            deny_globs=deny_list,
                            role=slot_role,
                        ),
                    )
                actual_executor = cand_model
                actual_executor_effort = cand_eff
                actual_executor_sid = res.native_session_id
                executor_fallback_used = idx > 0
                exec_result = res
                exec_gate_touched = list(gate.touched_files)
                exec_parsed_summary = parsed.summary
                if parsed.status in ("NEED_INPUT", "BLOCKED"):
                    return _finalize(
                        status=parsed.status,
                        review_status="NONE",
                        first_pass_ok=False,
                        executor_meta={
                            "model": actual_executor,
                            "effort": actual_executor_effort,
                            "verified_effort": res.verified_effort,
                            "fallback_used": executor_fallback_used,
                            "duration_ms": res.duration_ms,
                            "credits": attempts[-1]["delta_credits"],
                            "permission_denials_count": _attempts_permission_denials("executor", "fix"),
                        },
                        reviewer_meta=None,
                        touched_files=exec_gate_touched,
                        findings=[parsed.question or parsed.reason] if (parsed.question or parsed.reason) else [],
                        executor_summary=exec_parsed_summary,
                    )
                break
            except RelayError as exc:
                last_exec_err = exc
                if exc.code not in RECOVERABLE_FALLBACK_CODES:
                    raise
                if idx + 1 < len(exec_candidates):
                    next_model = exec_candidates[idx + 1][0]
                    fallback_events.append({
                        "stage": "executor",
                        "from_model": cand_model,
                        "to_model": next_model,
                        "reason": exc.code,
                    })
                    _emit_phase(
                        "fallback_triggered",
                        stage="executor",
                        from_model=cand_model,
                        to_model=next_model,
                        reason=exc.code,
                    )
                    _progress(quiet, f"Stage 1 fallback: {cand_model} ({exc.code}) -> {next_model}")
                    continue
                break

        if exec_result is None or actual_executor is None or actual_executor_effort is None:
            return _finalize_terminal(
                status="ESCALATED_EXECUTOR_EXHAUSTED",
                baseline=initial_snap,
                review_status="NONE",
                first_pass_ok=False,
                executor_meta=None,
                reviewer_meta=None,
                touched_files=exec_gate_touched,
                findings=[],
                error_info=last_exec_err.to_dict() if last_exec_err else {"code": "executor_exhausted", "message": "Executor failed"},
            )

        executor_meta: dict[str, Any] = {
            "model": actual_executor,
            "effort": actual_executor_effort,
            "verified_effort": exec_result.verified_effort,
            "fallback_used": executor_fallback_used,
            "duration_ms": exec_result.duration_ms,
            "credits": attempts[-1]["delta_credits"],
            "permission_denials_count": _attempts_permission_denials("executor", "fix"),
        }

        reviewer_meta: dict[str, Any] | None = None
        active_review_status = "NONE"
        active_findings: list[str] = []
        active_review_summary = ""
        active_inferred_verdict = False
        fix_unavailable_reason: str | None = None

        # ---------------- Helper: run local verify + Stage 2 Cross-Review (with fix loop <= 1) ----------------
        def _run_fix_round(feedback: str, *, reason: str = "review_changes_requested") -> tuple[bool, dict[str, Any] | None]:
            nonlocal fix_rounds, round_seq, exec_result, exec_gate_touched, exec_parsed_summary, executor_log, actual_executor_sid
            nonlocal active_gate_baseline, active_gate_reviewer, fix_unavailable_reason
            active_gate_baseline = initial_snap
            active_gate_reviewer = False
            if not actual_executor_sid:
                fix_unavailable_reason = "fix_unavailable: executor native_session_id is unavailable"
                return False, None
            if fix_rounds >= profile.policy.max_fix_rounds:
                return False, None
            fix_rounds += 1
            round_seq += 1
            rdir = store.round_dir(rid, round_seq)
            scope_lines: list[str] = []
            if route.permission_mode == "read_only":
                scope_lines.append("- STRICTLY READ-ONLY: do NOT modify any file.")
            else:
                if allow_list:
                    scope_lines.append(
                        f"- Allowed file modifications (globs): {', '.join(allow_list)}. Do NOT touch files outside this allowlist."
                    )
                if deny_list:
                    scope_lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_list)}.")
                if audit_list:
                    scope_lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_list)}.")
                if forbid_commit:
                    scope_lines.append(
                        "- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits."
                    )
                if verify_list:
                    scope_lines.append(
                        "- Local verification commands (must pass before finishing): "
                        + ", ".join(f"`{c}`" for c in verify_list)
                    )
            restated = "\n".join(scope_lines) if scope_lines else "- (no additional scope restrictions)"
            fix_prompt = (
                f"[relaypass-qoder · Fix Round {fix_rounds}/{profile.policy.max_fix_rounds}]\n\n"
                "Restated scope rules (unchanged from Stage 1):\n"
                f"{restated}\n\n"
                f"{feedback.strip()}\n\n"
                "Fix ONLY the concrete issues above while keeping changes minimal, then finish with the required RELAY_STATUS trailer."
            )
            peer_before_fix = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            _progress(quiet, f"Fix round {fix_rounds}: resuming {actual_executor} ({actual_executor_sid[:8]})...")
            _emit_phase(
                "fix_round_started",
                attempt=fix_rounds,
                max_fixes=profile.policy.max_fix_rounds,
                reason=reason,
            )
            _emit_phase(
                "worker_started",
                round_index=round_seq,
                role=slot_role,
                backend="qoder",
                model=actual_executor,
                effort=actual_executor_effort,
                resuming=True,
            )
            try:
                res = _run_round_resilient(
                    label=f"Fix round {fix_rounds} {actual_executor}",
                    stage="fix",
                    round_index=round_seq,
                    prompt=fix_prompt,
                    cwd=exec_cwd,
                    role=slot_role,
                    model=actual_executor,
                    effort=actual_executor_effort,
                    resume_session_id=actual_executor_sid,
                    round_dir=rdir,
                    timeout=_timeout_for(actual_executor, effort=actual_executor_effort),
                    binary=binary,
                    max_output_tokens=max_output_tokens,
                    max_model_request_retries=max_model_request_retries,
                )
            except RelayError as exc:
                if exc.code not in RECOVERABLE_FALLBACK_CODES:
                    raise
                return False, _finalize_terminal(
                    status="ESCALATED_EXECUTOR_EXHAUSTED",
                    baseline=initial_snap,
                    review_status=active_review_status,
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=active_findings,
                    executor_summary=exec_parsed_summary,
                    review_summary=active_review_summary,
                    inferred_verdict=active_inferred_verdict,
                    error_info=exc.to_dict(),
                )
            _verify_accounted_effort(res, actual_executor_effort)
            executor_log = _save_round_files(rdir, fix_prompt, res)
            after_fix = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
            peer_after_fix = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            gate = evaluate_gate(
                initial_snap,
                after_fix,
                role=slot_role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                forbid_commit=forbid_commit,
                allow_non_git=allow_non_git,
                ignore_peer_globs=sorted(set(peer_before_fix) | set(peer_after_fix)),
                cwd=exec_cwd,
                max_files_changed=eff_max_files,
                max_diff_lines=eff_max_diff,
                block_secrets=eff_block_secrets,
            )
            exec_result = res
            actual_executor_sid = res.native_session_id or actual_executor_sid
            executor_meta["duration_ms"] = (executor_meta.get("duration_ms") or 0) + res.duration_ms
            executor_meta["permission_denials_count"] = _attempts_permission_denials("executor", "fix")
            fix_delta_credits = attempts[-1]["delta_credits"]
            if _is_number(fix_delta_credits):
                executor_meta["credits"] = round(
                    (executor_meta.get("credits") or 0.0) + float(fix_delta_credits), 6
                )
            exec_gate_touched = list(gate.touched_files)
            parsed_fix = parse_turn_response(res.response_text, role=slot_role)
            exec_parsed_summary = parsed_fix.summary or exec_parsed_summary
            _record_job_round(
                rdir,
                round_index=round_seq,
                kind="reply",
                result=res,
                parsed_dict=parsed_fix.to_dict(),
                gate_obj=gate,
                delta_credits=fix_delta_credits,
                response_path=executor_log,
            )
            _emit_phase(
                "gate_checked",
                round_index=round_seq,
                role=slot_role,
                passed=bool(gate.passed),
                touched_count=len(gate.touched_files),
                violations_count=len(gate.violations),
            )
            if not gate.passed:
                return False, _finalize(
                    status="GATE_FAILED",
                    review_status=active_review_status,
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=list(gate.violations),
                    executor_summary=exec_parsed_summary,
                    review_summary=active_review_summary,
                    inferred_verdict=active_inferred_verdict,
                    error_info=_gate_error_info(
                        list(gate.violations),
                        list(gate.touched_files),
                        allow_globs=allow_list,
                        deny_globs=deny_list,
                        role=slot_role,
                    ),
                )
            if parsed_fix.status in ("NEED_INPUT", "BLOCKED"):
                return False, _finalize(
                    status=parsed_fix.status,
                    review_status=active_review_status,
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=([parsed_fix.question or parsed_fix.reason] if (parsed_fix.question or parsed_fix.reason) else active_findings),
                    executor_summary=exec_parsed_summary,
                    review_summary=active_review_summary,
                    inferred_verdict=active_inferred_verdict,
                )
            return True, None

        def _run_verify_and_gate(
            *,
            review_status: str,
            reviewer_meta_arg: dict[str, Any] | None = None,
            review_summary_arg: str = "",
            inferred_verdict_arg: bool = False,
        ) -> tuple[Any, dict[str, Any] | None]:
            nonlocal exec_gate_touched
            peer_before_verify = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            vr = _run_and_save_verify()
            after_verify = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
            peer_after_verify = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            vgate = evaluate_gate(
                initial_snap,
                after_verify,
                role=slot_role,
                allow_globs=allow_list,
                deny_globs=deny_list,
                forbid_commit=forbid_commit,
                allow_non_git=allow_non_git,
                ignore_peer_globs=sorted(set(peer_before_verify) | set(peer_after_verify)),
                cwd=exec_cwd,
                max_files_changed=eff_max_files,
                max_diff_lines=eff_max_diff,
                block_secrets=eff_block_secrets,
            )
            exec_gate_touched = list(vgate.touched_files)
            _emit_phase(
                "gate_checked",
                round_index=max(1, round_seq),
                role=slot_role,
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
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta_arg,
                    touched_files=exec_gate_touched,
                    findings=gate_findings,
                    executor_summary=exec_parsed_summary,
                    review_summary=review_summary_arg,
                    inferred_verdict=inferred_verdict_arg,
                    error_info=_gate_error_info(
                        list(vgate.violations),
                        list(vgate.touched_files),
                        allow_globs=allow_list,
                        deny_globs=deny_list,
                        role=slot_role,
                    ),
                )
            return vr, None

        # Pre-review local verification loop (edit routes only)
        while route.permission_mode == "edit" and verify_list:
            _progress(quiet, f"Local verify running {len(verify_list)} command(s)...")
            vr, gate_early = _run_verify_and_gate(review_status="NONE")
            if gate_early is not None:
                return gate_early
            if vr.passed:
                _progress(quiet, "Local verify -> PASS")
                break
            _progress(quiet, "Local verify -> FAIL")
            fail_msg = "Local verification commands failed:\n\n" + format_verify_failure(vr)
            ok_fix, early = _run_fix_round(fail_msg, reason="verify_failed")
            if early is not None:
                return early
            if not ok_fix:
                return _finalize(
                    status="VERIFY_FAILED",
                    review_status="NONE",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=None,
                    touched_files=exec_gate_touched,
                    findings=[_format_verify_finding(fail_msg)]
                    + ([fix_unavailable_reason] if fix_unavailable_reason else []),
                    executor_summary=exec_parsed_summary,
                    error_info=(
                        {"code": "fix_unavailable", "message": fix_unavailable_reason}
                        if fix_unavailable_reason
                        else None
                    ),
                )

        # Routes without Stage 2 Reviewer (explore_and_spec) or explicitly authorized skip_review
        if route.reviewer is None or skip_review:
            rstat = "NONE" if route.reviewer is None else "SKIPPED"
            return _finalize(
                status="READY_FOR_COORDINATOR",
                review_status=rstat,
                first_pass_ok=(fix_rounds == 0),
                executor_meta=executor_meta,
                reviewer_meta=None,
                touched_files=exec_gate_touched,
                findings=[],
                executor_summary=exec_parsed_summary,
            )

        # ---------------- Stage 2: Independent Read-Only Cross-Reviewer ----------------
        review_iteration = 0
        last_reviewer_sid: str | None = None
        last_reviewer_model: str | None = None
        last_reviewer_effort: str | None = None
        fix_diff_excerpt = ""
        while True:
            assert route.reviewer is not None and rev_eff_primary is not None
            review_iteration += 1
            diff_excerpt = (
                _format_diff_excerpt(
                    git_diff_excerpt(exec_cwd, exec_gate_touched, max_chars=_DIFF_MAX_CHARS + 1)
                )
                if exec_gate_touched
                else ""
            )
            _, verify_txt = _format_verify_compact(last_verify_dict)
            before_stage2 = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
            stage2_peer_globs: set[str] = set(store.peer_worker_allow_globs(rid, cwd=exec_cwd))
            active_gate_baseline = before_stage2
            active_gate_reviewer = True
            prior_review_block = (
                _build_prior_review_block(active_findings, active_review_summary, exec_parsed_summary)
                if review_iteration > 1
                else ""
            )

            # Determine Stage 2 reviewer candidate sequence enforcing:
            # 1) actual_reviewer != actual_executor (NEVER self-review)
            # 2) Double-Fallback Conflict Circuit Breaker -> ESCALATED_FALLBACK_CONFLICT
            chosen_candidates: list[tuple[str, str | None, bool]] = []
            if profile.policy.forbid_self_review and route.reviewer == actual_executor:
                # Primary reviewer equals actual executor (e.g. perf_and_greenfield after executor fallback).
                if (
                    profile.policy.max_reviewer_fallbacks < 1
                    or not route.reviewer_fallback
                    or (not rev_eff_fallback and not rev_fb_deferred)
                    or route.reviewer_fallback == actual_executor
                ):
                    fallback_events.append({
                        "stage": "reviewer",
                        "from_model": route.reviewer,
                        "to_model": route.reviewer_fallback,
                        "reason": "double_fallback_conflict",
                    })
                    return _finalize_terminal(
                        status="ESCALATED_FALLBACK_CONFLICT",
                        baseline=before_stage2,
                        reviewer=True,
                        review_status="ESCALATED_FALLBACK_CONFLICT" if reviewer_meta is None else active_review_status,
                        first_pass_ok=False,
                        executor_meta=executor_meta,
                        reviewer_meta=reviewer_meta,
                        touched_files=exec_gate_touched,
                        findings=active_findings,
                        executor_summary=exec_parsed_summary,
                        review_summary=active_review_summary or "Both reviewer candidates conflict with actual_executor; escalated directly to Coordinator.",
                        inferred_verdict=active_inferred_verdict,
                    )
                fallback_events.append({
                    "stage": "reviewer",
                    "from_model": route.reviewer,
                    "to_model": route.reviewer_fallback,
                    "reason": "reviewer_matches_actual_executor",
                })
                chosen_candidates.append((route.reviewer_fallback, rev_eff_fallback, True))
            else:
                chosen_candidates.append((route.reviewer, rev_eff_primary, False))
                if profile.policy.max_reviewer_fallbacks >= 1 and route.reviewer_fallback and (rev_eff_fallback or rev_fb_deferred):
                    chosen_candidates.append((route.reviewer_fallback, rev_eff_fallback, True))

            rev_result: RoundResult | None = None
            rev_parsed: dict[str, Any] | None = None
            last_rev_err: RelayError | None = None
            escalated_conflict = False

            for idx, (rmodel, reff, is_fb) in enumerate(chosen_candidates):
                # Hard constraint #1: NEVER allow self-review (double-fallback conflict circuit breaker).
                if profile.policy.forbid_self_review and rmodel == actual_executor:
                    fallback_events.append({
                        "stage": "reviewer",
                        "from_model": chosen_candidates[idx - 1][0] if idx > 0 else rmodel,
                        "to_model": rmodel,
                        "reason": "double_fallback_conflict",
                    })
                    escalated_conflict = True
                    break
                if reff is None:
                    _raise_deferred_effort_error(profile, rmodel, requested=reviewer_effort, flag="--reviewer-hard")
                assert reff is not None

                round_seq += 1
                rdir = store.round_dir(rid, round_seq)
                warm_resume = bool(
                    review_iteration > 1
                    and last_reviewer_sid
                    and rmodel == last_reviewer_model
                    and reff == last_reviewer_effort
                )
                if warm_resume:
                    rev_prompt = _build_rereview_resume_prompt(
                        _blocking_findings(active_findings),
                        fix_summary=exec_parsed_summary,
                        fix_diff=fix_diff_excerpt,
                        verify_summary=verify_txt,
                        deny_globs=deny_list,
                    )
                    resume_sid = last_reviewer_sid
                else:
                    rev_prompt = _build_reviewer_prompt(
                        brief,
                        route=route,
                        round_index=round_seq,
                        executor_report=exec_result.response_text,
                        touched_files=exec_gate_touched,
                        diff_excerpt=diff_excerpt,
                        verify_summary=verify_txt,
                        deny_globs=deny_list,
                        prior_review_block=prior_review_block,
                    )
                    resume_sid = None
                stage2_peer_globs.update(store.peer_worker_allow_globs(rid, cwd=exec_cwd))
                if warm_resume:
                    _progress(quiet, f"Stage 2 warm re-review ({route.name}): resuming {rmodel} ({str(last_reviewer_sid)[:8]})...")
                else:
                    _progress(quiet, f"Stage 2 Reviewer ({route.name}): {rmodel} (effort={reff}, strict read_only)...")
                _emit_phase(
                    "review_started",
                    round_index=round_seq,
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
                            round_index=round_seq,
                            prompt=rev_prompt,
                            cwd=exec_cwd,
                            role="readonly",  # Strict tool-level isolation: Read,Glob,Grep ONLY
                            model=rmodel,
                            effort=reff,
                            resume_session_id=resume_sid,
                            round_dir=rdir,
                            timeout=_timeout_for(rmodel, effort=reff, is_reviewer=True),
                            binary=binary,
                            max_output_tokens=max_output_tokens,
                            max_model_request_retries=max_model_request_retries,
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
                        _progress(
                            quiet,
                            f"Warm re-review resume failed ({warm_exc.code}); retrying {rmodel} cold...",
                        )
                        round_seq += 1
                        rdir = store.round_dir(rid, round_seq)
                        rev_prompt = _build_reviewer_prompt(
                            brief,
                            route=route,
                            round_index=round_seq,
                            executor_report=exec_result.response_text,
                            touched_files=exec_gate_touched,
                            diff_excerpt=diff_excerpt,
                            verify_summary=verify_txt,
                            deny_globs=deny_list,
                            prior_review_block=prior_review_block,
                        )
                        stage2_peer_globs.update(store.peer_worker_allow_globs(rid, cwd=exec_cwd))
                        _emit_phase(
                            "review_started",
                            round_index=round_seq,
                            backend="qoder",
                            model=rmodel,
                            effort=reff,
                            resuming=False,
                        )
                        res = _run_round_resilient(
                            label=f"Stage 2 cold retry {rmodel}",
                            stage="reviewer",
                            round_index=round_seq,
                            prompt=rev_prompt,
                            cwd=exec_cwd,
                            role="readonly",
                            model=rmodel,
                            effort=reff,
                            resume_session_id=None,
                            round_dir=rdir,
                            timeout=_timeout_for(rmodel, effort=reff, is_reviewer=True),
                            binary=binary,
                            max_output_tokens=max_output_tokens,
                            max_model_request_retries=max_model_request_retries,
                        )
                    _verify_accounted_effort(res, reff)
                    reviewer_log = _save_round_files(rdir, rev_prompt, res)
                    after_rev = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
                    stage2_peer_globs.update(store.peer_worker_allow_globs(rid, cwd=exec_cwd))
                    rev_gate = evaluate_gate(
                        before_stage2,
                        after_rev,
                        role="readonly",
                        deny_globs=deny_list,
                        forbid_commit=True,
                        allow_non_git=allow_non_git,
                        ignore_peer_globs=sorted(stage2_peer_globs),
                    )
                    prev_rev_dur = (reviewer_meta.get("duration_ms") or 0) if reviewer_meta else 0
                    prev_rev_cred = reviewer_meta.get("credits") if reviewer_meta else None
                    rev_delta_credits = attempts[-1]["delta_credits"]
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
                        "permission_denials_count": _attempts_permission_denials("reviewer", "reviewer_clarify"),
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
                        "round_index": round_seq,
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
                        "report_path": reviewer_log,
                        "credits": rev_delta_credits,
                    }
                    _record_job_round(
                        rdir,
                        round_index=round_seq,
                        kind="review",
                        result=res,
                        parsed_dict=parsed_rev_turn,
                        gate_obj=rev_gate,
                        delta_credits=rev_delta_credits,
                        response_path=reviewer_log,
                        review_summary_entry=review_summary_entry,
                    )
                    _emit_phase(
                        "gate_checked",
                        round_index=round_seq,
                        role="readonly",
                        passed=bool(rev_gate.passed),
                        touched_count=len(rev_gate.touched_files),
                        violations_count=len(rev_gate.violations),
                    )
                    _emit_phase(
                        "review_completed",
                        round_index=round_seq,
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
                            executor_meta=executor_meta,
                            reviewer_meta=next_reviewer_meta,
                            touched_files=sorted(set(exec_gate_touched) | set(rev_gate.touched_files)),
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
                        round_seq += 1
                        clar_dir = store.round_dir(rid, round_seq)
                        _progress(
                            quiet,
                            f"Reviewer omitted a valid trailer; requesting one-turn clarification from {rmodel}...",
                        )
                        _emit_phase(
                            "review_started",
                            round_index=round_seq,
                            backend="qoder",
                            model=rmodel,
                            effort=reff,
                            resuming=True,
                            clarification=True,
                        )
                        try:
                            clar_timeout = min(
                                _timeout_for(rmodel, effort=reff, is_reviewer=True),
                                profile.policy.clarification_timeout,
                            )
                            clar_kwargs: dict[str, Any] = {}
                            if max_turns_supported:
                                clar_kwargs["max_turns"] = profile.policy.clarification_max_turns
                            clar_res = _run_round_resilient(
                                label=f"Stage 2 clarification {rmodel}",
                                stage="reviewer_clarify",
                                round_index=round_seq,
                                prompt=clar_prompt,
                                cwd=exec_cwd,
                                role="readonly",
                                model=rmodel,
                                effort=reff,
                                resume_session_id=res.native_session_id,
                                round_dir=clar_dir,
                                timeout=clar_timeout,
                                binary=binary,
                                max_output_tokens=max_output_tokens,
                                max_model_request_retries=max_model_request_retries,
                                **clar_kwargs,
                            )
                            _verify_accounted_effort(clar_res, reff)
                            clar_response_path = _save_round_files(clar_dir, clar_prompt, clar_res)
                            after_clar = capture_snapshot(exec_cwd, audit_logs=audit_list, deny_globs=deny_list)
                            stage2_peer_globs.update(store.peer_worker_allow_globs(rid, cwd=exec_cwd))
                            clar_gate = evaluate_gate(
                                after_rev,
                                after_clar,
                                role="readonly",
                                deny_globs=deny_list,
                                forbid_commit=True,
                                allow_non_git=allow_non_git,
                                ignore_peer_globs=sorted(stage2_peer_globs),
                            )
                            clar_delta_credits = attempts[-1]["delta_credits"]
                            next_reviewer_meta["duration_ms"] = int(
                                next_reviewer_meta.get("duration_ms") or 0
                            ) + clar_res.duration_ms
                            next_reviewer_meta["permission_denials_count"] = _attempts_permission_denials(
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
                                    "round_index": round_seq,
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
                                round_index=round_seq,
                                kind="review_clarify",
                                result=clar_res,
                                parsed_dict=parsed_clar_turn,
                                gate_obj=clar_gate,
                                delta_credits=clar_delta_credits,
                                response_path=clar_response_path,
                                review_summary_entry=review_summary_entry if clar_adopted else None,
                            )
                            _emit_phase(
                                "review_completed",
                                round_index=round_seq,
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
                                    executor_meta=executor_meta,
                                    reviewer_meta=next_reviewer_meta,
                                    touched_files=sorted(
                                        set(exec_gate_touched) | set(clar_gate.touched_files)
                                    ),
                                    findings=list(clar_gate.violations),
                                    error_info={
                                        "code": "readonly_violation",
                                        "message": "; ".join(clar_gate.violations),
                                    },
                                )
                            if not clar_adopted:
                                _progress(
                                    quiet,
                                    "Reviewer clarification still omitted a valid trailer; keeping fail-closed CHANGES_REQUESTED.",
                                )
                        except RelayError as clar_exc:
                            if (
                                clar_exc.code in RECOVERABLE_FALLBACK_CODES
                                or clar_exc.code in SESSION_RESUME_CODES
                            ):
                                _progress(
                                    quiet,
                                    f"Reviewer clarification failed ({clar_exc.code}); keeping fail-closed inferred verdict.",
                                )
                            else:
                                raise
                    rev_result = res
                    rev_parsed = parsed_rev_now
                    reviewer_meta = next_reviewer_meta
                    active_review_status = rev_parsed["verdict"]
                    active_findings = list(rev_parsed["findings"])
                    active_review_summary = rev_parsed["summary"]
                    active_inferred_verdict = bool(rev_parsed["inferred"])
                    break
                except RelayError as exc:
                    last_rev_err = exc
                    if exc.code not in RECOVERABLE_FALLBACK_CODES:
                        raise
                    if idx + 1 < len(chosen_candidates):
                        nxt_model = chosen_candidates[idx + 1][0]
                        if profile.policy.forbid_self_review and nxt_model == actual_executor:
                            fallback_events.append({
                                "stage": "reviewer",
                                "from_model": rmodel,
                                "to_model": nxt_model,
                                "reason": f"double_fallback_conflict (primary_error={exc.code})",
                            })
                            escalated_conflict = True
                            break
                        fallback_events.append({
                            "stage": "reviewer",
                            "from_model": rmodel,
                            "to_model": nxt_model,
                            "reason": exc.code,
                        })
                        _emit_phase(
                            "fallback_triggered",
                            stage="reviewer",
                            from_model=rmodel,
                            to_model=nxt_model,
                            reason=exc.code,
                        )
                        _progress(quiet, f"Stage 2 fallback: {rmodel} ({exc.code}) -> {nxt_model}")
                        continue
                    break

            if escalated_conflict:
                conflict_note = (
                    f"Double fallback conflict: actual_executor={actual_executor} and reviewer fallback "
                    "would self-review. Escalated immediately to Coordinator with diff/patch."
                )
                return _finalize_terminal(
                    status="ESCALATED_FALLBACK_CONFLICT",
                    baseline=before_stage2,
                    reviewer=True,
                    review_status=active_review_status if reviewer_meta is not None else "ESCALATED_FALLBACK_CONFLICT",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=active_findings,
                    executor_summary=exec_parsed_summary,
                    review_summary=f"{active_review_summary} {conflict_note}".strip(),
                    inferred_verdict=active_inferred_verdict,
                )

            if rev_result is None or rev_parsed is None:
                return _finalize_terminal(
                    status="ESCALATED_REVIEWER_EXHAUSTED",
                    baseline=before_stage2,
                    reviewer=True,
                    review_status=active_review_status if reviewer_meta is not None else "ESCALATED_REVIEWER_EXHAUSTED",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=active_findings,
                    executor_summary=exec_parsed_summary,
                    review_summary=active_review_summary,
                    inferred_verdict=active_inferred_verdict,
                    error_info=last_rev_err.to_dict() if last_rev_err else {"code": "reviewer_exhausted", "message": "Reviewer failed"},
                )

            verdict = rev_parsed["verdict"]
            inferred_v = bool(rev_parsed["inferred"])
            if verdict == "PASS":
                return _finalize(
                    status="READY_FOR_COORDINATOR",
                    review_status="PASS",
                    first_pass_ok=(fix_rounds == 0),
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
                    review_summary=rev_parsed["summary"],
                    inferred_verdict=inferred_v,
                )

            if verdict == "BLOCKED":
                return _finalize(
                    status="BLOCKED",
                    review_status="BLOCKED",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
                    review_summary=rev_parsed["summary"] or rev_parsed["reason"],
                    inferred_verdict=inferred_v,
                )

            # Read-only dual-audit routes (e.g. security_and_review) cannot edit files to "fix"
            # findings; return both independent audit reports directly to the Coordinator.
            if route.permission_mode == "read_only":
                return _finalize(
                    status="READY_FOR_COORDINATOR",
                    review_status="CHANGES_REQUESTED",
                    first_pass_ok=(not inferred_v),
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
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
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
                    review_summary=summary_text,
                    inferred_verdict=False,
                )

            # CHANGES_REQUESTED: allow at most max_fix_rounds (frozen = 1), then escalate to Coordinator.
            if fix_rounds >= profile.policy.max_fix_rounds:
                return _finalize(
                    status="ESCALATED_MAX_FIX_ROUNDS",
                    review_status="CHANGES_REQUESTED",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
                    review_summary=rev_parsed["summary"],
                    inferred_verdict=inferred_v,
                )

            feedback = _build_fix_feedback(
                rev_result,
                rev_parsed,
                reviewer_meta["model"] if reviewer_meta else "reviewer",
            )
            pre_fix_texts = _capture_text_files(exec_cwd, exec_gate_touched)
            ok_fix, early = _run_fix_round(feedback)
            if early is not None:
                return early
            if not ok_fix:
                return _finalize(
                    status="ESCALATED_MAX_FIX_ROUNDS",
                    review_status="CHANGES_REQUESTED",
                    first_pass_ok=False,
                    executor_meta=executor_meta,
                    reviewer_meta=reviewer_meta,
                    touched_files=exec_gate_touched,
                    findings=rev_parsed["findings"],
                    executor_summary=exec_parsed_summary,
                    review_summary=rev_parsed["summary"],
                    inferred_verdict=inferred_v,
                    error_info=(
                        {"code": "fix_unavailable", "message": fix_unavailable_reason}
                        if fix_unavailable_reason
                        else None
                    ),
                )

            # Re-verify locally after fix before re-reviewing (edit routes only)
            if route.permission_mode == "edit" and verify_list:
                vr, gate_early = _run_verify_and_gate(
                    review_status="CHANGES_REQUESTED",
                    reviewer_meta_arg=reviewer_meta,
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
                        executor_meta=executor_meta,
                        reviewer_meta=reviewer_meta,
                        touched_files=exec_gate_touched,
                        findings=[_format_verify_finding(format_verify_failure(vr))],
                        executor_summary=exec_parsed_summary,
                        review_summary=rev_parsed["summary"],
                        inferred_verdict=inferred_v,
                    )

            fix_diff_excerpt = _format_diff_excerpt(
                _build_incremental_fix_diff(
                    pre_fix_texts, exec_cwd, exec_gate_touched, max_chars=_DIFF_MAX_CHARS + 1
                )
            )
    except BaseException as exc:
        if job_record is not None and not finalized:
            error_info = exc.to_dict() if isinstance(exc, RelayError) else {"code": "unexpected_error", "message": str(exc)}
            gate_failed = False
            if active_gate_baseline is not None:
                with contextlib.suppress(Exception):
                    err_gate, err_touched = _evaluate_terminal_gate(
                        active_gate_baseline,
                        reviewer=active_gate_reviewer,
                        prior_touched=job_record.get("touched_files") or [],
                    )
                    job_record["touched_files"] = err_touched
                    if err_touched:
                        patch_path = export_worktree_patch(exec_cwd, err_touched, run_dir / "changes.patch")
                        job_record["patch_path"] = patch_path
                    if not err_gate.passed:
                        gate_failed = True
                        error_info = _gate_error_info(
                            list(err_gate.violations),
                            err_touched,
                            allow_globs=allow_list,
                            deny_globs=deny_list,
                            role="readonly" if active_gate_reviewer else slot_role,
                        )
                        job_record["last_error"] = error_info
            job_record["state"] = "gate_failed" if gate_failed else "error"
            if not gate_failed:
                job_record["last_error"] = error_info
            with contextlib.suppress(Exception):
                store.save_job(job_record)
            with contextlib.suppress(Exception):
                _emit_phase(
                    "completed",
                    state=job_record["state"],
                    status="GATE_FAILED" if gate_failed else "ERROR",
                    review_status=locals().get("active_review_status", "NONE"),
                    operation="reply" if reply_mode else "run",
                    rounds_count=len(job_record["rounds"]),
                )
            if worktree_info:
                with contextlib.suppress(Exception):
                    remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
            error_report = {
                "run_id": rid,
                "task_type": route.name,
                "permission_mode": route.permission_mode,
                "status": "ERROR",
                "review_status": locals().get("active_review_status", "NONE"),
                "first_pass_ok": False,
                "primary_pass_ok": False,
                "inferred_verdict": bool(locals().get("active_inferred_verdict", False)),
                "fix_rounds": fix_rounds,
                "wall_clock_ms": round((time.perf_counter() - t_start) * 1000),
                "executor": locals().get("executor_meta"),
                "reviewer": locals().get("reviewer_meta"),
                "fallback_events": fallback_events,
                "attempts": attempts,
                "permission_denials_count": sum(
                    int(a.get("permission_denials_count") or 0) for a in attempts if isinstance(a, dict)
                ),
                "unaccounted_timeout_rounds": _unaccounted_timeout_rounds(attempts),
                "failed_credits": failed_credits_sum if has_failed_credits else None,
                "failed_duration_ms": failed_duration_ms,
                "error": error_info,
                "preflight_warnings": list(preflight_warnings),
            }
            try:
                _append_trial_metric(tlog, error_report)
            except (OSError, RelayError):
                pass
        elif worktree_info and not finalized:
            with contextlib.suppress(Exception):
                remove_worktree(source_cwd, Path(worktree_info["worktree_path"]))
        raise
    finally:
        store.release_slot(rid, pid=os.getpid())
        if effective_auto_prune:
            try:
                prune_result = prune_jobs(
                    store.root,
                    keep_last=profile.policy.prune_keep_last,
                    max_age_days=profile.policy.prune_max_age_days,
                    exclude_run_ids=(rid,),
                )
                if prune_result["pruned_count"] > 0:
                    _progress(
                        quiet,
                        f"auto-pruned {prune_result['pruned_count']} job(s); "
                        f"freed {prune_result['freed_bytes']} bytes",
                    )
            except Exception as exc:  # noqa: BLE001 -- pruning must never break a finished run
                _progress(quiet, f"warning: auto-prune failed: {exc}")
        if effective_auto_prune and profile.policy.auto_prune_qoder_orphans:
            try:
                prune_qoder_orphan_transcripts(state_dir=store.root)
                prune_qoder_orphan_logs(
                    state_dir=store.root,
                    max_age_days=profile.policy.prune_max_age_days,
                )
            except Exception as exc:  # noqa: BLE001 -- cleanup must never fail a completed run
                _progress(quiet, f"warning: qoder orphan prune failed: {exc}")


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
