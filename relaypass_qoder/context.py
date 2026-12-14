"""Typed run context and git/worktree isolation helpers for relaypass-Qoder."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import relaypass.policy as _relaypass_policy
from relaypass.adapters.base import BackendAdapter
from relaypass.core import RelayError, RoundResult, utc_now
from relaypass.policy import WorkspaceSnapshot, backup_pre_dirty_files, capture_snapshot
from relaypass.store import JobStore

from .config import QoderProfile, RouteSpec
from .recovery import _verify_effort_post_round
from .reporting import _progress
from .telemetry import (
    _error_credits,
    _error_permission_denials,
    _incremental_credits,
    _is_number,
    _result_permission_denials,
)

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


@dataclass(frozen=True, slots=True)
class InvocationPolicy:
    """Resolved adapter capabilities and per-call overrides for one run."""

    profile: QoderProfile
    timeout_override: int | None
    reviewer_timeout_override: int | None
    max_output_tokens: int | None
    max_model_request_retries: int | None
    max_turns_override: int | None
    context_window_override: int | None
    max_turns_supported: bool
    context_window_supported: bool
    binary: str | None
    transient_retry_delay: float

    def max_turns_for(self, model_name: str) -> int | None:
        if self.max_turns_override is not None:
            return int(self.max_turns_override)
        spec = self.profile.models.get(model_name)
        return spec.max_turns if spec is not None else None

    def context_window_for(self, model_name: str) -> int | None:
        if self.context_window_override is not None:
            return None if int(self.context_window_override) == 0 else int(self.context_window_override)
        spec = self.profile.models.get(model_name)
        return spec.context_window if spec is not None else None

    def timeout_for(self, model_name: str, *, effort: str | None = None, is_reviewer: bool = False) -> int:
        if is_reviewer and self.reviewer_timeout_override is not None:
            return int(self.reviewer_timeout_override)
        if self.timeout_override is not None:
            return int(self.timeout_override)
        spec = self.profile.models[model_name]
        if (
            spec.hard_timeout is not None
            and effort == spec.hard_effort
            and spec.hard_effort != spec.default_effort
        ):
            return spec.hard_timeout
        return spec.timeout


@dataclass
class AttemptLedger:
    """Track per-session credit deltas and failed attempts across all stages."""

    session_credits: dict[str, float] = field(default_factory=dict)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    failed_credits_sum: float = 0.0
    has_failed_credits: bool = False
    failed_duration_ms: int = 0

    def account_attempt(
        self,
        *,
        stage: str,
        started: float,
        result: RoundResult | None = None,
        error: RelayError | None = None,
        **kwargs: Any,
    ) -> float | None:
        details = (error.details or {}) if error else {}
        reported = result.credits if result is not None else _error_credits(error) if error else None
        session_id = (
            result.native_session_id
            if result is not None
            else details.get("native_session_id") or kwargs.get("resume_session_id")
        )
        delta = _incremental_credits(session_id, reported, self.session_credits)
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
            "attempt_index": len(self.attempts) + 1,
        }
        self.attempts.append(attempt)
        if error is not None:
            self.failed_duration_ms += duration_ms
            if delta is not None:
                self.has_failed_credits = True
                self.failed_credits_sum = round(self.failed_credits_sum + delta, 6)
        return delta

    def attempts_permission_denials(self, *stages: str) -> int:
        wanted = set(stages)
        return sum(
            int(a.get("permission_denials_count") or 0)
            for a in self.attempts
            if isinstance(a, dict) and a.get("stage") in wanted
        )

    def total_permission_denials(self) -> int:
        return sum(
            int(a.get("permission_denials_count") or 0) for a in self.attempts if isinstance(a, dict)
        )

    def verify_accounted_effort(self, result: RoundResult, requested_effort: str) -> None:
        try:
            _verify_effort_post_round(result, requested_effort)
        except RelayError as exc:
            attempt = self.attempts[-1]
            attempt["outcome"] = "error"
            attempt["error_code"] = exc.code
            self.failed_duration_ms += attempt["duration_ms"]
            delta = attempt.get("delta_credits")
            if _is_number(delta):
                self.has_failed_credits = True
                self.failed_credits_sum = round(self.failed_credits_sum + float(delta), 6)
            raise


@dataclass
class RunContext:
    calls: InvocationPolicy
    ledger: AttemptLedger
    # Run inputs and workspace
    rid: str
    t_start: float
    reply_mode: bool
    brief: str
    reply_message: str
    source_cwd: Path
    exec_cwd: Path
    report_source_cwd: str | None
    report_worktree_path: str | None
    worktree_info: dict[str, str] | None
    route: RouteSpec
    store: JobStore
    run_dir: Path
    events_log_path: Path
    tlog: Path
    adapter: BackendAdapter
    slot_role: str
    allow_list: list[str]
    deny_list: list[str]
    audit_list: list[str]
    verify_list: list[str]
    forbid_commit: bool
    allow_non_git: bool
    eff_max_files: int | None
    eff_max_diff: int | None
    eff_block_secrets: bool
    effort: str | None
    hard: bool
    exec_eff_primary: str
    exec_eff_fallback: str | None
    exec_fb_deferred: bool
    reply_model: str | None
    reply_resume_sid: str | None
    reviewer_effort: str | None
    reviewer_hard: bool
    rev_eff_primary: str | None
    rev_eff_fallback: str | None
    rev_fb_deferred: bool
    skip_review: bool
    effective_auto_prune: bool
    verify_timeout: int
    quiet: bool
    on_event: Callable[[dict[str, Any]], None] | None
    preflight_paths: list[str]
    preflight_warnings: list[str]
    # Injectable hook callables
    run_verify_fn: Callable[..., Any]
    append_trial_metric_fn: Callable[[Path, dict[str, Any]], None]
    prune_jobs_fn: Callable[..., dict[str, Any]]
    # Mutable runtime state
    fallback_events: list[dict[str, Any]] = field(default_factory=list)
    fix_rounds: int = 0
    round_seq: int = 0
    executor_log: str | None = None
    reviewer_log: str | None = None
    verify_log: str | None = None
    last_verify_dict: dict[str, Any] | None = None
    patch_path: str | None = None
    job_record: dict[str, Any] | None = None
    initial_snap: Any = None
    active_gate_baseline: Any = None
    active_gate_reviewer: bool = False
    finalized: bool = False
    actual_executor: str | None = None
    actual_executor_effort: str | None = None
    actual_executor_sid: str | None = None
    executor_fallback_used: bool = False
    exec_result: RoundResult | None = None
    exec_gate_touched: list[str] = field(default_factory=list)
    exec_parsed_summary: str = ""
    executor_meta: dict[str, Any] | None = None
    reviewer_meta: dict[str, Any] | None = None
    active_review_status: str = "NONE"
    active_findings: list[str] = field(default_factory=list)
    active_review_summary: str = ""
    active_inferred_verdict: bool = False
    fix_unavailable_reason: str | None = None

    @property
    def profile(self) -> QoderProfile:
        return self.calls.profile

    def progress(self, message: str) -> None:
        _progress(self.quiet, message)

    def emit_phase(self, event_type: str, **fields: Any) -> dict[str, Any]:
        event: dict[str, Any] = {"ts": utc_now(), "event": event_type, "job_id": self.rid, **fields}
        with contextlib.suppress(OSError), self.events_log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        if self.on_event is not None:
            self.on_event(event)
        return event

def initialize_job_state(ctx: RunContext, *, reply_job: dict[str, Any] | None) -> None:
    if ctx.reply_mode:
        assert reply_job is not None
        initial_snap = WorkspaceSnapshot.from_dict(reply_job["initial_snapshot"])
        ctx.initial_snap = initial_snap
        ctx.active_gate_baseline = initial_snap
        ctx.active_gate_reviewer = False
        loaded_job = ctx.store.load_job(ctx.rid)
        if loaded_job is None:
            raise RelayError("job_not_found", f"Job {ctx.rid!r} could not be loaded for reply")
        ctx.job_record = loaded_job
        loaded_job.setdefault("rounds", [])
        loaded_job.setdefault("credits_summary", {})
        loaded_job.setdefault("allow_globs", ctx.allow_list)
        loaded_job.setdefault("deny_globs", ctx.deny_list)
        loaded_job.setdefault("audit_logs", ctx.audit_list)
        loaded_job.setdefault("verify_cmds", ctx.verify_list)
        loaded_job.setdefault("forbid_commit", bool(ctx.forbid_commit))
        loaded_job.setdefault("allow_non_git", bool(ctx.allow_non_git))
        loaded_job.setdefault("max_files_changed", ctx.eff_max_files)
        loaded_job.setdefault("max_diff_lines", ctx.eff_max_diff)
        loaded_job.setdefault("block_secrets", bool(ctx.eff_block_secrets))
        loaded_job.setdefault("initial_snapshot", initial_snap.to_dict())
        loaded_job.setdefault("task_type", ctx.route.name)
        loaded_job.setdefault("route_skip_review", bool(ctx.skip_review))
        loaded_job["state"] = "running"
        loaded_job["last_error"] = None
        ctx.store.save_job(loaded_job)
    else:
        initial_snap = capture_snapshot(ctx.exec_cwd, audit_logs=ctx.audit_list, deny_globs=ctx.deny_list)
        ctx.initial_snap = initial_snap
        ctx.active_gate_baseline = initial_snap
        ctx.active_gate_reviewer = False
        backup_dir = ctx.run_dir / "pre_dirty_backups"
        has_backup = bool(not ctx.worktree_info and initial_snap.files and ctx.route.permission_mode == "edit")
        if has_backup:
            backup_pre_dirty_files(ctx.exec_cwd, initial_snap, backup_dir)
        job_record = {
            "job_id": ctx.rid,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "state": "running",
            "cwd": str(ctx.exec_cwd),
            "source_cwd": str(ctx.source_cwd) if ctx.worktree_info else None,
            "worktree_path": ctx.worktree_info["worktree_path"] if ctx.worktree_info else None,
            "use_worktree": bool(ctx.worktree_info),
            "patch_path": None,
            "backup_dir": str(backup_dir) if has_backup else None,
            "role": ctx.slot_role,
            "backend": "qoder",
            "model": ctx.route.executor,
            "effort": ctx.exec_eff_primary,
            "allow_globs": ctx.allow_list,
            "deny_globs": ctx.deny_list,
            "audit_logs": ctx.audit_list,
            "verify_cmds": ctx.verify_list,
            "forbid_commit": bool(ctx.forbid_commit),
            "allow_non_git": bool(ctx.allow_non_git),
            "max_files_changed": ctx.eff_max_files,
            "max_diff_lines": ctx.eff_max_diff,
            "block_secrets": bool(ctx.eff_block_secrets),
            "reviewer_effort": ctx.reviewer_effort,
            "reviewer_hard": bool(ctx.reviewer_hard),
            "max_output_tokens": ctx.calls.max_output_tokens,
            "max_model_request_retries": ctx.calls.max_model_request_retries,
            "max_turns_override": ctx.calls.max_turns_override,
            "context_window_override": ctx.calls.context_window_override,
            "brief": ctx.brief.strip(),
            "task_type": ctx.route.name,
            "route_skip_review": bool(ctx.skip_review),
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
        ctx.job_record = job_record
        ctx.store.create_job(job_record)
