"""Pure UTF-8 JSON CLI for relaypass-Qoder.

Exit codes:
  0 - READY_FOR_COORDINATOR (PASS / SKIPPED / NONE) or query commands (probe / routes / stats)
  1 - Error (invalid_args, model_not_allowed, unsupported_effort, effort_downgraded, skip_review_forbidden, etc.)
  2 - NEED_INPUT
  3 - BLOCKED
  4 - ESCALATED_MAX_FIX_ROUNDS / ESCALATED_REVIEWER_EXHAUSTED / ESCALATED_EXECUTOR_EXHAUSTED
  5 - GATE_FAILED
  6 - VERIFY_FAILED
  7 - ESCALATED_FALLBACK_CONFLICT (double fallback conflict circuit breaker -> hand straight to Coordinator)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn

from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import RelayError
from relaypass.runner_common import make_stderr_event_callback
from relaypass.stats import collect_stats, format_stats_output
from relaypass.store import JobStore

from . import __version__
from .config import (
    ALLOWED_MODELS,
    default_state_dir,
    default_trial_log_path,
    load_profile,
    resolve_max_concurrent,
)
from .ops import WorkspaceOps, parse_read_spec
from .prune import prune_jobs, prune_qoder_orphan_logs, prune_qoder_orphan_transcripts
from .router import load_trial_stats, reply_task, run_task

STATUS_EXIT_CODES: dict[str, int] = {
    "READY_FOR_COORDINATOR": 0,
    "NEED_INPUT": 2,
    "BLOCKED": 3,
    "ESCALATED_MAX_FIX_ROUNDS": 4,
    "ESCALATED_REVIEWER_EXHAUSTED": 4,
    "ESCALATED_EXECUTOR_EXHAUSTED": 4,
    "GATE_FAILED": 5,
    "VERIFY_FAILED": 6,
    "ESCALATED_FALLBACK_CONFLICT": 7,
}


class _StrictParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise RelayError("invalid_args", message)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if reconf is not None:
            try:
                reconf(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _emit(data: dict[str, Any], *, pretty: bool = False) -> None:
    payload = (
        json.dumps(data, indent=2, ensure_ascii=False)
        if pretty
        else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    ) + "\n"
    try:
        sys.stdout.write(payload)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(payload.encode("utf-8"))
    sys.stdout.flush()


def _positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if val < 1:
        raise argparse.ArgumentTypeError(f"value must be >= 1, got {val}")
    return val


def _non_negative_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if val < 0:
        raise argparse.ArgumentTypeError(f"value must be >= 0, got {val}")
    return val


def _read_brief(inline: str | None, brief_file: str | None) -> str:
    if inline and brief_file:
        raise RelayError("conflicting_args", "Specify either --brief or --brief-file, not both")
    if brief_file:
        p = Path(brief_file)
        if not p.is_file():
            raise RelayError("file_not_found", f"--brief-file not found: {p}")
        return p.read_text(encoding="utf-8-sig")
    return inline or ""


def _read_message(inline: str | None, message_file: str | None) -> str:
    if message_file:
        p = Path(message_file)
        if not p.is_file():
            raise RelayError("file_not_found", f"--message-file not found: {p}")
        return p.read_text(encoding="utf-8-sig")
    return inline or ""


def build_parser() -> argparse.ArgumentParser:
    parser = _StrictParser(
        prog="relaypass-qoder",
        description="Local Qoder three-model (DeepSeek-Flash, GLM-5.4, Qwen4-Max) six-route extension built on neutral relaypass.",
    )
    parser.add_argument("--version", action="version", version=f"relaypass-qoder {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_StrictParser)

    # probe
    p_probe = sub.add_parser("probe", help="Verify local qodercli availability and the three allowed Qoder models")
    p_probe.add_argument("--profile-file", type=Path, default=None)
    p_probe.add_argument("--binary", default=None)
    p_probe.add_argument("--pretty", action="store_true")

    # routes
    p_routes = sub.add_parser("routes", help="Show the frozen six-route matrix and verified model pool")
    p_routes.add_argument("--profile-file", type=Path, default=None)
    p_routes.add_argument("--pretty", action="store_true")

    # stats
    p_stats = sub.add_parser("stats", help="Summarize the 10-20 task trial telemetry log (with optional relaypass store telemetry)")
    p_stats.add_argument("--trial-log", type=Path, default=None)
    p_stats.add_argument("--state-dir", type=Path, default=None, help="Resolve trial metrics and persisted jobs under this state directory")
    p_stats.add_argument("--include-store", action="store_true", help="Include relaypass v1.5.0 JobStore telemetry (durations, gate pass rates, spend)")
    p_stats.add_argument("--days", type=_positive_int, default=None, help="Filter JobStore telemetry to the last N days (implies --include-store)")
    p_stats.add_argument(
        "--store-format",
        choices=("json", "markdown", "md", "csv"),
        default=None,
        help="Emit relaypass JobStore telemetry directly in json/markdown/csv format",
    )
    p_stats.add_argument("--raw", action="store_true", help="Print raw Markdown/CSV text when --store-format is set")
    p_stats.add_argument("--pretty", action="store_true")

    # prune
    p_prune = sub.add_parser("prune", help="Prune completed job directories by count or age")
    p_prune.add_argument("--state-dir", type=Path, default=None)
    p_prune.add_argument("--profile-file", type=Path, default=None)
    p_prune.add_argument("--keep-last", type=_non_negative_int, default=None)
    p_prune.add_argument(
        "--older-than-days",
        "--max-age-days",
        dest="max_age_days",
        type=_non_negative_int,
        default=None,
    )
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument(
        "--include-protected-states",
        action="store_true",
        help="Also allow pruning need_input/blocked jobs that are otherwise protected by default",
    )
    p_prune.add_argument(
        "--include-qoder-transcripts",
        action="store_true",
        help="Also prune confirmed orphan project transcript directories under ~/.qoder/projects",
    )
    p_prune.add_argument(
        "--qoder-projects-dir",
        type=Path,
        default=None,
        help="Override the Qoder projects directory (default: $QODER_CONFIG_DIR/projects or ~/.qoder/projects)",
    )
    p_prune.add_argument(
        "--qoder-config-dir",
        type=Path,
        default=None,
        help="Override the Qoder config directory for session/run log pruning (default: $QODER_CONFIG_DIR or ~/.qoder)",
    )
    p_prune.add_argument(
        "--keep-last-runs",
        type=_non_negative_int,
        default=50,
        help="Keep the newest N Qoder run log directories even when stale (default: 50)",
    )
    p_prune.add_argument("--pretty", action="store_true")

    # run
    p_run = sub.add_parser("run", help="Run a task through the frozen 6-route 3-stage Qoder workflow")
    p_run.add_argument("--cwd", type=Path, required=True, help="Target repository directory")
    p_run.add_argument(
        "--task-type",
        "--route",
        dest="task_type",
        default=None,
        help="Route key (security_and_review | explore_and_spec | scientific_core | frontend_and_scripts | perf_and_greenfield | backend_and_debug)",
    )
    p_run.add_argument("--brief", default=None, help="Inline task brief")
    p_run.add_argument("--brief-file", default=None, help="Path to UTF-8 task brief file")
    p_run.add_argument("--profile-file", type=Path, default=None, help="Override TOML profile path")
    p_run.add_argument("--state-dir", type=Path, default=None, help="Override runtime state directory")
    p_run.add_argument("--trial-log", type=Path, default=None, help="Override trial metrics JSONL path")
    p_run.add_argument("--effort", default=None, help="Explicit executor reasoning effort (default: high)")
    p_run.add_argument("--hard", action="store_true", help="Use each model's verified top tier (max for DeepSeek-Flash, high for GLM-5.4, xhigh for Qwen4-Max)")
    p_run.add_argument("--reviewer-effort", default=None, help="Explicit reviewer reasoning effort (default: high)")
    p_run.add_argument("--reviewer-hard", action="store_true", help="Use reviewer model's verified top tier")
    p_run.add_argument("--allow", action="append", default=[], help="Allowed file glob for edits (repeatable)")
    p_run.add_argument("--deny", action="append", default=[], help="Forbidden path glob (repeatable)")
    p_run.add_argument("--audit-log-unchanged", action="append", default=[], help="Protected audit-log relative path")
    p_run.add_argument("--verify-cmd", action="append", default=[], help="Local verification command run before review")
    p_run.add_argument(
        "--max-files-changed",
        type=_positive_int,
        default=None,
        help="Mechanical content gate: maximum touched files allowed on edit routes (>= 1)",
    )
    p_run.add_argument(
        "--max-diff-lines",
        type=_positive_int,
        default=None,
        help="Mechanical content gate: maximum cumulative added+deleted diff lines allowed (>= 1)",
    )
    p_run.add_argument(
        "--block-secrets",
        action="store_true",
        help="Mechanical content gate: fail when added lines contain high-confidence secret/token patterns",
    )
    p_run.add_argument(
        "--skip-review",
        "--no-review",
        dest="skip_review",
        action="store_true",
        help="Skip Stage 2 review (only on allowed non-core routes)",
    )
    p_run.add_argument("--worktree", action="store_true", help="Run edit routes inside an isolated git worktree")
    p_run.add_argument(
        "--worktree-mode",
        choices=("never", "auto", "always"),
        default=None,
        help="Worktree isolation policy: never (in-place), auto (isolate on default branch/peer writers), always",
    )
    p_run.add_argument(
        "--protect-default-branch",
        action="store_true",
        default=None,
        help="Refuse in-place edits on main/master when worktree isolation is not used",
    )
    p_run.add_argument("--allow-non-git", action="store_true", help="Allow running in a non-git directory")
    p_run.add_argument("--no-auto-prune", action="store_true", help="Disable post-run job retention pruning")
    p_run.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help="Override per-round timeout in seconds (>= 1); use --reviewer-timeout to adjust only Stage 2",
    )
    p_run.add_argument(
        "--reviewer-timeout",
        type=_positive_int,
        default=None,
        help="Override Stage 2 reviewer per-round timeout in seconds (>= 1) without shrinking executor timeout",
    )
    p_run.add_argument(
        "--verify-timeout",
        type=_positive_int,
        default=300,
        help="Local verification command timeout in seconds (default: 300; independent of model --timeout)",
    )
    p_run.add_argument("--max-output-tokens", type=_positive_int, default=None, help="Optional qodercli --max-output-tokens (>= 1)")
    p_run.add_argument("--max-model-request-retries", type=_non_negative_int, default=None, help="Optional qodercli --max-model-request-retries (>= 0)")
    p_run.add_argument("--max-turns", type=_positive_int, default=None, help="Override the per-model turn budget brake (>= 1)")
    p_run.add_argument(
        "--context-window",
        type=_non_negative_int,
        default=None,
        help="Override qodercli --context-window token budget (e.g. 400000 or 1000000; 0 disables profile default)",
    )
    p_run.add_argument("--binary", default=None, help="Explicit qodercli binary path")
    p_run.add_argument("--run-id", default=None, help="Optional custom run ID")
    p_run.add_argument(
        "--stream-events",
        action="store_true",
        help="Stream fine-grained lifecycle phase events as NDJSON on stderr (silences plain progress text)",
    )
    p_run.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress lines")
    p_run.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")

    # reply
    p_reply = sub.add_parser(
        "reply",
        help="Reply to a persisted job (NEED_INPUT/BLOCKED/READY_FOR_COORDINATOR) by resuming its native session",
    )
    p_reply.add_argument("run_id", help="Existing run/job ID to resume")
    msg_group = p_reply.add_mutually_exclusive_group(required=True)
    msg_group.add_argument("--message", default=None, help="Inline Coordinator reply message")
    msg_group.add_argument("--message-file", default=None, help="Path to UTF-8 Coordinator reply file")
    p_reply.add_argument("--state-dir", type=Path, default=None, help="Override runtime state directory")
    p_reply.add_argument("--profile-file", type=Path, default=None, help="Override TOML profile path")
    p_reply.add_argument("--trial-log", type=Path, default=None, help="Override trial metrics JSONL path")
    p_reply.add_argument(
        "--skip-review",
        "--no-review",
        dest="skip_review",
        action="store_true",
        help="Skip Stage 2 review (only on allowed non-core routes)",
    )
    p_reply.add_argument("--no-auto-prune", action="store_true", help="Disable post-reply job retention pruning")
    p_reply.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help="Override per-round timeout in seconds (>= 1); use --reviewer-timeout to adjust only Stage 2",
    )
    p_reply.add_argument(
        "--reviewer-timeout",
        type=_positive_int,
        default=None,
        help="Override Stage 2 reviewer per-round timeout in seconds (>= 1)",
    )
    p_reply.add_argument(
        "--verify-timeout",
        type=_positive_int,
        default=300,
        help="Local verification command timeout in seconds (default: 300; independent of model --timeout)",
    )
    p_reply.add_argument("--max-output-tokens", type=_positive_int, default=None, help="Optional qodercli --max-output-tokens (>= 1)")
    p_reply.add_argument("--max-model-request-retries", type=_non_negative_int, default=None, help="Optional qodercli --max-model-request-retries (>= 0)")
    p_reply.add_argument("--max-turns", type=_positive_int, default=None, help="Override the per-model turn budget brake (>= 1)")
    p_reply.add_argument(
        "--context-window",
        type=_non_negative_int,
        default=None,
        help="Override qodercli --context-window token budget (e.g. 400000 or 1000000; 0 disables profile default)",
    )
    p_reply.add_argument("--binary", default=None, help="Explicit qodercli binary path")
    p_reply.add_argument(
        "--stream-events",
        action="store_true",
        help="Stream fine-grained lifecycle phase events as NDJSON on stderr (silences plain progress text)",
    )
    p_reply.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr progress lines")
    p_reply.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")

    # ops (sandboxed pure-CLI token-efficiency toolkit)
    p_ops = sub.add_parser("ops", help="Sandboxed workspace-jailed read, outline, and verify CLI helpers")
    ops_sub = p_ops.add_subparsers(dest="ops_command", required=True)

    p_ops_read = ops_sub.add_parser("read", help="Batch-read numbered file ranges (path[:start-end])")
    p_ops_read.add_argument("--cwd", type=Path, default=Path.cwd())
    p_ops_read.add_argument("--deny", action="append", default=[], help="Forbidden path glob (repeatable)")
    p_ops_read.add_argument("--max-bytes", type=_positive_int, default=64000)
    p_ops_read.add_argument("specs", nargs="+", help="File specs: path, path:line, or path:start-end")

    p_ops_outline = ops_sub.add_parser("outline", help="AST/regex symbol outline for workspace files")
    p_ops_outline.add_argument("--cwd", type=Path, default=Path.cwd())
    p_ops_outline.add_argument("--deny", action="append", default=[], help="Forbidden path glob (repeatable)")
    p_ops_outline.add_argument("--max-symbols", type=_positive_int, default=200)
    p_ops_outline.add_argument("paths", nargs="+", help="Relative workspace file paths to outline")

    p_ops_verify = ops_sub.add_parser(
        "verify",
        help="Run a verification command with auto PYTHONPATH=src, PYTHONUTF8=1, and bounded output",
    )
    p_ops_verify.add_argument("--cwd", type=Path, default=Path.cwd())
    p_ops_verify.add_argument("--deny", action="append", default=[], help="Forbidden path glob (repeatable)")
    p_ops_verify.add_argument("--verify-cmd", action="append", default=[], help="Whitelisted verify command")
    p_ops_verify.add_argument("--index", type=_non_negative_int, default=0, help="Whitelist command index")
    p_ops_verify.add_argument("--extra-pytest-target", default=None)
    p_ops_verify.add_argument("--timeout", type=_positive_int, default=300)
    p_ops_verify.add_argument("--max-chars", type=_positive_int, default=12000)
    p_ops_verify.add_argument("cmd", nargs=argparse.REMAINDER, help="Direct command after `--`")

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    pretty = False
    try:
        args = parser.parse_args(argv)
        pretty = bool(getattr(args, "pretty", False))

        if args.command == "probe":
            profile = load_profile(args.profile_file)
            raw = QoderAdapter().probe(binary=args.binary)
            listed = set(raw.get("models") or [])
            missing_flagships = sorted(ALLOWED_MODELS - listed)
            out = {
                "available": bool(raw.get("available")) and not missing_flagships,
                "binary": raw.get("binary"),
                "version": raw.get("version"),
                "missing_flags": raw.get("missing_flags") or [],
                "flagship_models": {
                    m: {
                        "present": m in listed,
                        "default_effort": spec.default_effort,
                        "hard_effort": spec.hard_effort,
                        "supported_efforts": list(spec.supported_efforts),
                        "timeout": spec.timeout,
                        "hard_timeout": spec.hard_timeout,
                        "max_turns": spec.max_turns,
                        "context_window": spec.context_window,
                    }
                    for m, spec in profile.models.items()
                },
                "missing_flagships": missing_flagships,
                "profile_path": str(profile.source_path),
                "error": raw.get("error"),
            }
            _emit(out, pretty=pretty)
            return 0 if out["available"] else 1

        if args.command == "routes":
            profile = load_profile(args.profile_file)
            out = {
                "profile_path": str(profile.source_path),
                "policy": {
                    "default_route": profile.policy.default_route,
                    "default_effort": profile.policy.default_effort,
                    "max_concurrent": resolve_max_concurrent(profile),
                    "max_fix_rounds": profile.policy.max_fix_rounds,
                    "max_executor_fallbacks": profile.policy.max_executor_fallbacks,
                    "max_reviewer_fallbacks": profile.policy.max_reviewer_fallbacks,
                    "clarification_max_turns": profile.policy.clarification_max_turns,
                    "clarification_timeout": profile.policy.clarification_timeout,
                    "forbid_self_review": profile.policy.forbid_self_review,
                    "auto_prune": profile.policy.auto_prune,
                    "prune_keep_last": profile.policy.prune_keep_last,
                    "prune_max_age_days": profile.policy.prune_max_age_days,
                    "auto_prune_qoder_orphans": profile.policy.auto_prune_qoder_orphans,
                    "worktree_mode": profile.policy.worktree_mode,
                    "protect_default_branch": profile.policy.protect_default_branch,
                },
                "models": {
                    m: {
                        "default_effort": s.default_effort,
                        "hard_effort": s.hard_effort,
                        "supported_efforts": list(s.supported_efforts),
                        "timeout": s.timeout,
                        "hard_timeout": s.hard_timeout,
                        "max_turns": s.max_turns,
                        "context_window": s.context_window,
                    }
                    for m, s in profile.models.items()
                },
                "routes": {
                    k: {
                        "permission_mode": r.permission_mode,
                        "executor": r.executor,
                        "executor_fallback": r.executor_fallback,
                        "reviewer": r.reviewer,
                        "reviewer_fallback": r.reviewer_fallback,
                        "allow_skip_review": r.allow_skip_review,
                    }
                    for k, r in profile.routes.items()
                },
            }
            _emit(out, pretty=pretty)
            return 0

        if args.command == "stats":
            resolved_state = args.state_dir or default_state_dir()
            if args.store_format is not None:
                store_stats = collect_stats(JobStore(resolved_state), days=args.days, backend="qoder")
                formatted = format_stats_output(store_stats, fmt=args.store_format)
                if args.raw and formatted["format"] != "json":
                    text = formatted["content"] or ""
                    try:
                        sys.stdout.write(text)
                    except UnicodeEncodeError:
                        sys.stdout.buffer.write(text.encode("utf-8"))
                    sys.stdout.flush()
                elif formatted["format"] == "json":
                    _emit(store_stats, pretty=pretty)
                else:
                    _emit(formatted, pretty=pretty)
                return 0
            trial_log = args.trial_log or default_trial_log_path(args.state_dir)
            payload = load_trial_stats(trial_log)
            if args.include_store or args.days is not None:
                payload["store_telemetry"] = collect_stats(JobStore(resolved_state), days=args.days, backend="qoder")
            _emit(payload, pretty=pretty)
            return 0

        if args.command == "prune":
            keep_last = args.keep_last
            max_age_days = args.max_age_days
            if keep_last is None and max_age_days is None:
                profile = load_profile(args.profile_file)
                keep_last = profile.policy.prune_keep_last
                max_age_days = profile.policy.prune_max_age_days
            prune_kwargs: dict[str, Any] = {
                "keep_last": keep_last,
                "max_age_days": max_age_days,
                "dry_run": bool(args.dry_run),
            }
            if args.include_protected_states:
                prune_kwargs["protect_states"] = ()
            result = prune_jobs(
                args.state_dir or default_state_dir(),
                **prune_kwargs,
            )
            if args.include_qoder_transcripts:
                qoder_dir = args.qoder_config_dir
                if qoder_dir is None and args.qoder_projects_dir is not None:
                    qoder_dir = args.qoder_projects_dir.parent
                projects_dir = args.qoder_projects_dir
                if projects_dir is None and qoder_dir is not None:
                    projects_dir = qoder_dir / "projects"
                state = args.state_dir or default_state_dir()
                result["qoder_transcripts"] = prune_qoder_orphan_transcripts(
                    projects_dir,
                    state_dir=state,
                    dry_run=bool(args.dry_run),
                )
                result["qoder_logs"] = prune_qoder_orphan_logs(
                    qoder_dir,
                    state_dir=state,
                    dry_run=bool(args.dry_run),
                    keep_last_runs=args.keep_last_runs,
                )
            _emit(result, pretty=pretty)
            transcript_errors = bool((result.get("qoder_transcripts") or {}).get("errors"))
            log_errors = bool((result.get("qoder_logs") or {}).get("errors"))
            return 1 if result["errors"] or transcript_errors or log_errors else 0

        if args.command == "run":
            brief = _read_brief(args.brief, args.brief_file)
            report = run_task(
                cwd=args.cwd,
                brief=brief,
                task_type=args.task_type,
                profile_path=args.profile_file,
                state_dir=args.state_dir,
                trial_log_path=args.trial_log,
                effort=args.effort,
                hard=bool(args.hard),
                reviewer_effort=args.reviewer_effort,
                reviewer_hard=bool(args.reviewer_hard),
                allow_globs=args.allow,
                deny_globs=args.deny,
                audit_logs=args.audit_log_unchanged,
                verify_cmds=args.verify_cmd,
                max_files_changed=args.max_files_changed,
                max_diff_lines=args.max_diff_lines,
                block_secrets=bool(args.block_secrets),
                skip_review=bool(args.skip_review),
                use_worktree=bool(args.worktree),
                worktree_mode=args.worktree_mode,
                protect_default_branch=args.protect_default_branch,
                allow_non_git=bool(args.allow_non_git),
                auto_prune=False if args.no_auto_prune else None,
                timeout_override=args.timeout,
                reviewer_timeout_override=args.reviewer_timeout,
                verify_timeout=args.verify_timeout,
                max_output_tokens=args.max_output_tokens,
                max_model_request_retries=args.max_model_request_retries,
                max_turns_override=args.max_turns,
                context_window_override=args.context_window,
                binary=args.binary,
                quiet=bool(args.quiet or args.stream_events),
                run_id=args.run_id,
                on_event=make_stderr_event_callback() if args.stream_events else None,
            )
            _emit(report, pretty=pretty)
            return STATUS_EXIT_CODES.get(str(report.get("status") or ""), 1)

        if args.command == "reply":
            message = _read_message(args.message, args.message_file)
            report = reply_task(
                run_id=args.run_id,
                message=message,
                state_dir=args.state_dir,
                profile_path=args.profile_file,
                trial_log_path=args.trial_log,
                skip_review=bool(args.skip_review),
                auto_prune=False if args.no_auto_prune else None,
                timeout_override=args.timeout,
                reviewer_timeout_override=args.reviewer_timeout,
                verify_timeout=args.verify_timeout,
                max_output_tokens=args.max_output_tokens,
                max_model_request_retries=args.max_model_request_retries,
                max_turns_override=args.max_turns,
                context_window_override=args.context_window,
                binary=args.binary,
                quiet=bool(args.quiet or args.stream_events),
                on_event=make_stderr_event_callback() if args.stream_events else None,
            )
            _emit(report, pretty=pretty)
            return STATUS_EXIT_CODES.get(str(report.get("status") or ""), 1)

        if args.command == "ops":
            if not Path(args.cwd).is_dir():
                raise RelayError("invalid_cwd", f"Workspace directory does not exist: {args.cwd}")
            if args.ops_command == "read":
                ops = WorkspaceOps(Path(args.cwd), deny_globs=list(args.deny))
                res = ops.batch_read([parse_read_spec(s) for s in args.specs], max_total_bytes=args.max_bytes)
                print(res.text)
                return res.exit_code
            if args.ops_command == "outline":
                ops = WorkspaceOps(Path(args.cwd), deny_globs=list(args.deny))
                res = ops.repo_outline(list(args.paths), max_symbols=args.max_symbols)
                print(res.text)
                return res.exit_code
            if args.ops_command == "verify":
                raw_cmd = list(args.cmd or [])
                if raw_cmd and raw_cmd[0] == "--":
                    raw_cmd = raw_cmd[1:]
                ops = WorkspaceOps(Path(args.cwd), deny_globs=list(args.deny), verify_cmds=list(args.verify_cmd))
                res = ops.run_verify(
                    command_index=args.index,
                    command_argv=raw_cmd if raw_cmd else None,
                    extra_pytest_target=args.extra_pytest_target,
                    timeout=args.timeout,
                    max_chars=args.max_chars,
                )
                print(res.text)
                return res.exit_code
            raise RelayError("unknown_command", f"Unsupported ops subcommand: {args.ops_command}")

        raise RelayError("unknown_command", f"Unsupported command: {args.command}")
    except RelayError as exc:
        _emit({"error": exc.to_dict()}, pretty=pretty)
        return 1
    except Exception as exc:  # pragma: no cover  # noqa: BLE001 -- top-level CLI JSON error boundary
        _emit({"error": {"code": "unexpected_error", "message": str(exc)}}, pretty=pretty)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
