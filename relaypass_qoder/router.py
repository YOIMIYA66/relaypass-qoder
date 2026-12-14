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
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeGuard

import relaypass.policy as _relaypass_policy
from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.qoder import QoderAdapter, parse_stream_json
from relaypass.core import (
    RelayError,
    RoundResult,
    extract_blocking_findings,
    extract_findings,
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
    matches_any,
    remove_worktree,
    run_verify_commands,
)
from relaypass.policy_content import validate_content_gate_args
from relaypass.process import file_lock
from relaypass.runner_rereview import build_incremental_fix_diff, capture_text_files
from relaypass.store import JobStore

from . import __version__
from .config import (
    RouteSpec,
    default_state_dir,
    default_trial_log_path,
    load_profile,
    package_root,
    resolve_effort_strict,
    resolve_max_concurrent,
    resolve_route,
    validate_model_allowed,
)
from .prune import (
    prune_jobs,
    prune_qoder_orphan_logs,
    prune_qoder_orphan_transcripts,
)

# Errors eligible for 1 fallback switch (runtime / upstream availability / truncation / timeout).
# Policy, effort-downgrade, tool-leak, and safety-gate errors NEVER silently fall back.
RECOVERABLE_FALLBACK_CODES = frozenset({
    "qoder_timeout",
    "qoder_max_turns_exceeded",
    "qoder_nonzero_exit",
    "qoder_result_invalid",
    "qoder_output_truncated",
    "qoder_model_unavailable",
    "process_spawn_failed",
})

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
# Resume failures on a stale/mismatched native session are safe to degrade to a cold start.
SESSION_RESUME_CODES = frozenset({"qoder_session_mismatch", "qoder_session_invalid"})


def _is_zero_turn_transient_error(exc: RelayError) -> bool:
    """Detect zero-turn, zero-credit upstream glitches (e.g. HTTP 502 on models.list) safe to retry once."""
    if exc.code != "qoder_nonzero_exit":
        return False
    parsed = (exc.details or {}).get("parsed")
    if not isinstance(parsed, dict):
        return False
    return (
        parsed.get("init_count") == 0
        and parsed.get("num_turns") == 0
        and (parsed.get("credits") in (0, 0.0, None))
        and parsed.get("subtype") == "error_during_execution"
    )


def _is_number(val: Any) -> TypeGuard[int | float]:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _permission_denial_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, (list, tuple)):
        return len(value)
    return 0


def _result_permission_denials(result: RoundResult) -> int:
    raw_meta = getattr(result, "raw_meta", None) or {}
    return _permission_denial_count(raw_meta.get("permission_denials"))


def _error_permission_denials(exc: RelayError) -> int:
    details = exc.details or {}
    if "permission_denials_count" in details:
        return _permission_denial_count(details.get("permission_denials_count"))
    if "permission_denials" in details:
        return _permission_denial_count(details.get("permission_denials"))
    parsed = details.get("parsed")
    if isinstance(parsed, dict):
        return _permission_denial_count(parsed.get("permission_denials"))
    return 0


def _unaccounted_timeout_rounds(attempts: list[dict[str, Any]]) -> int:
    return sum(
        1
        for a in attempts
        if isinstance(a, dict)
        and a.get("error_code") in ("qoder_timeout", "qoder_max_turns_exceeded")
        and a.get("delta_credits") is None
    )


def _run_round_accepts(adapter: BackendAdapter, parameter: str) -> bool:
    try:
        params = inspect.signature(adapter.run_round).parameters
    except (TypeError, ValueError):
        return False
    if parameter in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _read_transcript_context_window(path: Path) -> tuple[bool, int | None]:
    """Read last runtime-config contextWindow recorded in Qoder's session transcript."""
    found = False
    value: int | None = None
    try:
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "runtime-config" and "contextWindow" in ev:
                found = True
                raw = ev.get("contextWindow")
                value = raw if (isinstance(raw, int) and not isinstance(raw, bool)) else None
    except OSError:
        return False, None
    return found, value


class _ContextWindowQoderAdapter(QoderAdapter):
    """Forward-compatible QoderAdapter subclass injecting --context-window until upstream relaypass exposes it."""

    def __init__(self) -> None:
        super().__init__()
        self._local = threading.local()

    def build_argv(self, **kwargs: Any) -> list[str]:
        argv = super().build_argv(**kwargs)
        cw = getattr(self._local, "context_window", None)
        if cw is not None and "--context-window" not in argv:
            argv = [*argv, "--context-window", str(cw)]
        return argv

    def run_round(self, *args: Any, context_window: int | None = None, **kwargs: Any) -> RoundResult:
        if context_window is not None and (
            isinstance(context_window, bool) or not isinstance(context_window, int) or context_window < 1
        ):
            raise RelayError("invalid_args", f"context_window must be an integer >= 1 (got {context_window!r})")
        prev = getattr(self._local, "context_window", None)
        self._local.context_window = context_window
        try:
            res = super().run_round(*args, **kwargs)
        finally:
            self._local.context_window = prev
        if context_window is not None:
            res.raw_meta["requested_context_window"] = context_window
            if res.transcript_path:
                found, actual_cw = _read_transcript_context_window(Path(res.transcript_path))
                if found:
                    res.raw_meta["verified_context_window"] = actual_cw
                    if actual_cw != context_window:
                        res.warnings.append(
                            f"Requested context_window={context_window}, but Qoder transcript recorded "
                            f"contextWindow={actual_cw!r}"
                        )
        return res


_REAL_QODER_ADAPTER = QoderAdapter


def _build_default_adapter() -> BackendAdapter:
    base = QoderAdapter()
    if type(base) is _REAL_QODER_ADAPTER and not _run_round_accepts(base, "context_window"):
        return _ContextWindowQoderAdapter()
    return base


# Optional forward-compatible resolver; relaypass 1.7.1 has no such helper.
_upstream_worktree_decision: Any = getattr(_relaypass_policy, "resolve_worktree_decision", None)

_DIFF_MAX_CHARS = 32000
_EXTERNAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|,;)]*"  # Windows drive-absolute path
    r"|(?<![\w:/])/(?:tmp|Users|home|var|etc|opt)/[^\s\"'<>|,;)]*"  # POSIX well-known roots
)
_EXTERNAL_PATH_TRAILING = ".,;:)]}\"'"
_TRUNCATION_MARKER_PREFIX = "\n... [diff truncated: showing "


def _format_diff_excerpt(diff_text: str, *, max_chars: int = _DIFF_MAX_CHARS) -> str:
    """Cap a diff excerpt and append an explicit, countable truncation marker."""
    if _TRUNCATION_MARKER_PREFIX in diff_text or len(diff_text) <= max_chars:
        return diff_text
    return (
        diff_text[:max_chars]
        + f"{_TRUNCATION_MARKER_PREFIX}{max_chars:,} / {len(diff_text):,} chars — "
        "inspect remaining touched files directly via Read]"
    )


def _path_inside(path: Path, root: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def _detect_external_brief_paths(brief: str, cwd: Path) -> list[str]:
    """Find absolute paths referenced by a brief that live outside the workspace.

    URLs and paths resolving inside ``cwd`` are ignored; results are deduplicated and capped.
    """
    found: list[str] = []
    seen: set[str] = set()
    text = brief or ""
    for match in _EXTERNAL_PATH_RE.finditer(text):
        raw = match.group(0).rstrip(_EXTERNAL_PATH_TRAILING)
        if not raw or raw in seen:
            continue
        window = text[max(0, match.start() - 8) : match.start() + len(raw)]
        if "://" in window or raw.startswith("//"):
            continue
        if _path_inside(Path(raw), cwd):
            continue
        seen.add(raw)
        found.append(raw)
        if len(found) >= 10:
            break
    return found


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


_NETWORK_DROP_MARKERS = (
    "connect eacces",
    "econnreset",
    "etimedout",
    "econnrefused",
    "eai_again",
    "enotfound",
    "socket hang up",
    "network error",
    "fetch failed",
    "tls handshake",
    "tls error",
    "ssl error",
    "http 502",
    "http 503",
    "http 504",
    "status 502",
    "status 503",
    "status 504",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "epipe",
    "enetunreach",
    "ehostunreach",
)
_NON_NETWORK_STOP_MARKERS = (
    "repeated tool execution",
    "max_tokens",
    "effort_downgraded",
    "qoder_tool_leak",
)


def _is_resumable_network_error(exc: RelayError) -> str | None:
    """Return the native session id when a mid-run transient network drop is safe to warm-resume once."""
    if exc.code not in ("qoder_nonzero_exit", "qoder_result_invalid"):
        return None
    details = exc.details or {}
    if details.get("resumable") is not True:
        return None
    session_id = details.get("native_session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    parsed = details.get("parsed")
    parsed_errors: list[str] = []
    if isinstance(parsed, dict):
        raw_errors = parsed.get("errors")
        if isinstance(raw_errors, list):
            parsed_errors = [str(x) for x in raw_errors]
    text = f"{exc.message} {' '.join(parsed_errors)}".lower()
    if any(marker in text for marker in _NON_NETWORK_STOP_MARKERS):
        return None
    if any(marker in text for marker in _NETWORK_DROP_MARKERS):
        return session_id
    return None


def _extract_partial_stream_telemetry(exc: RelayError, round_dir: Path) -> dict[str, Any]:
    """Recover partial round telemetry from error details or the round's stdout.jsonl transcript."""
    details = exc.details or {}
    assistant_turns = details.get("assistant_turns")
    tool_calls = details.get("tool_calls")
    last_tool = details.get("last_tool")
    stdout_bytes = details.get("stdout_bytes")
    telemetry: dict[str, Any] = {
        "assistant_turns": assistant_turns if isinstance(assistant_turns, int) and not isinstance(assistant_turns, bool) else None,
        "tool_calls": tool_calls if isinstance(tool_calls, int) and not isinstance(tool_calls, bool) else None,
        "last_tool": last_tool if isinstance(last_tool, str) and last_tool else None,
        "stdout_bytes": stdout_bytes if isinstance(stdout_bytes, int) and not isinstance(stdout_bytes, bool) else None,
        "permission_denials_count": _error_permission_denials(exc),
    }
    stdout_log = round_dir / "stdout.jsonl"
    if not stdout_log.is_file():
        if telemetry["stdout_bytes"] is None:
            telemetry["stdout_bytes"] = 0
        return telemetry

    try:
        raw_text = stdout_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        if telemetry["stdout_bytes"] is None:
            telemetry["stdout_bytes"] = 0
        return telemetry

    if telemetry["stdout_bytes"] is None:
        telemetry["stdout_bytes"] = len(raw_text.encode("utf-8"))

    parsed_events = parse_stream_json(raw_text)
    parsed_assistant_turns = int(parsed_events.get("assistant_turns") or 0)
    parsed_tool_calls = int(parsed_events.get("tool_calls") or 0)
    parsed_last_tool = parsed_events.get("last_tool")
    if not isinstance(parsed_last_tool, str) or not parsed_last_tool:
        parsed_last_tool = None

    parsed_denials = 0
    standalone_tool_calls = 0
    chronological_last_tool: str | None = None
    saw_structured_event = False
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        with contextlib.suppress(ValueError):
            event = json.loads(stripped)
            if not isinstance(event, dict):
                continue
            saw_structured_event = True
            event_type = str(event.get("type") or "")
            if event_type == "assistant":
                msg = event.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            blk_name = blk.get("name")
                            if isinstance(blk_name, str) and blk_name:
                                chronological_last_tool = blk_name
            # `parse_stream_json` only counts nested `message.content` tool_use blocks;
            # count standalone top-level tool events here without double-counting.
            if event_type in ("tool_use", "tool_call"):
                standalone_tool_calls += 1
                tool_name = event.get("tool_name") or event.get("name")
                if isinstance(tool_name, str) and tool_name:
                    chronological_last_tool = tool_name
            parsed_denials += _permission_denial_count(event.get("permission_denials"))
            if "permission_denials_count" in event:
                parsed_denials += _permission_denial_count(event.get("permission_denials_count"))

    if saw_structured_event:
        if telemetry["assistant_turns"] is None:
            telemetry["assistant_turns"] = parsed_assistant_turns
        if telemetry["tool_calls"] is None:
            telemetry["tool_calls"] = parsed_tool_calls + standalone_tool_calls
        if telemetry["last_tool"] is None:
            telemetry["last_tool"] = chronological_last_tool or parsed_last_tool
        if not telemetry["permission_denials_count"]:
            telemetry["permission_denials_count"] = parsed_denials
    return telemetry


def _incremental_credits(
    session_id: str | None,
    reported: float | None,
    seen: dict[str, float],
) -> float | None:
    if not _is_number(reported):
        return None
    value = float(reported)
    if session_id and session_id in seen:
        previous = seen[session_id]
        seen[session_id] = value
        return round(value - previous, 6) if value >= previous else round(value, 6)
    if session_id:
        seen[session_id] = value
    return round(value, 6)


def _fence_block(text: str, lang: str = "") -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def _error_credits(exc: RelayError) -> float | None:
    parsed = (exc.details or {}).get("parsed")
    if isinstance(parsed, dict) and _is_number(parsed.get("credits")):
        return float(parsed["credits"])
    return None


def _append_error_detail(message: str, detail: str) -> str:
    base = message.rstrip()
    if detail in base:
        return base
    return f"{base} {detail}" if base.endswith(":") else f"{base}: {detail}"


def _resolve_fallback_effort(
    profile: Any,
    model: str | None,
    *,
    requested: str | None,
    hard: bool,
) -> tuple[str | None, bool]:
    """Resolve fallback effort; defer unsupported explicit strings until fallback actually triggers."""
    if not model:
        return None, False
    if hard or requested is None:
        return resolve_effort_strict(profile, model, requested=requested, hard=hard), False
    try:
        return resolve_effort_strict(profile, model, requested=requested, hard=False), False
    except RelayError as exc:
        if exc.code == "unsupported_effort":
            return None, True
        raise


def _raise_deferred_effort_error(profile: Any, model: str, *, requested: str | None, flag: str) -> None:
    spec = profile.models[model]
    raise RelayError(
        "unsupported_effort",
        f"Fallback model {model!r} does not support explicit reasoning effort {requested!r} on local qodercli "
        f"(supported: {', '.join(spec.supported_efforts)}). Pass {flag} to use each model's verified top tier "
        "without silent downgrade.",
        details={"model": model, "requested_effort": requested, "supported_efforts": list(spec.supported_efforts)},
    )


def _enrich_qoder_error(exc: RelayError, round_dir: Path) -> RelayError:
    """Surface qodercli JSON `errors` array from parsed details (relaypass >= 0.4.1) or stdout.jsonl."""
    if exc.code not in ("qoder_nonzero_exit", "qoder_result_invalid"):
        return exc
    parsed = (exc.details or {}).get("parsed")
    if isinstance(parsed, dict):
        p_errs = parsed.get("errors")
        if isinstance(p_errs, list) and p_errs:
            detail = "; ".join(str(x) for x in p_errs[:3])
            return RelayError(exc.code, _append_error_detail(exc.message, detail), details=exc.details)
    stdout_log = round_dir / "stdout.jsonl"
    if not stdout_log.is_file():
        return exc
    with contextlib.suppress(OSError):
        for ln in reversed(stdout_log.read_text(encoding="utf-8", errors="replace").splitlines()):
            with contextlib.suppress(ValueError):
                s = ln.strip()
                if not s:
                    continue
                ev = json.loads(s)
                if not isinstance(ev, dict):
                    continue
                errs = ev.get("errors")
                if isinstance(errs, list) and errs:
                    detail = "; ".join(str(x) for x in errs[:3])
                    return RelayError(exc.code, _append_error_detail(exc.message, detail), details=exc.details)
    return exc


def _progress(quiet: bool, msg: str) -> None:
    if not quiet:
        sys.stderr.write(f"[relaypass-qoder] {msg}\n")
        sys.stderr.flush()


def _load_prompt_template(name: str) -> str:
    p = package_root() / "prompts" / name
    return p.read_text(encoding="utf-8")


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


def _verify_effort_post_round(result: RoundResult, requested_effort: str) -> None:
    """Fail loudly if native Qoder transcript recorded a downgraded or null reasoning effort."""
    if result.verified_effort is None:
        raise RelayError(
            "effort_unverified",
            f"Model {result.model!r} did not record verifiable reasoning effort {requested_effort!r} "
            "in its native transcript; aborting.",
            details={
                "model": result.model,
                "requested_effort": requested_effort,
                "verified_effort": None,
            },
        )
    if result.verified_effort != requested_effort:
        raise RelayError(
            "effort_downgraded",
            f"Model {result.model!r} silently changed reasoning effort from {requested_effort!r} "
            f"to {result.verified_effort!r} in native transcript; aborting.",
            details={
                "model": result.model,
                "requested_effort": requested_effort,
                "verified_effort": result.verified_effort,
            },
        )
    for w in result.warnings:
        if "reasoningEffort=null" in w or "transcript recorded" in w:
            raise RelayError(
                "effort_downgraded",
                f"Model {result.model!r} failed native reasoning-effort verification for {requested_effort!r}: {w}",
                details={"model": result.model, "requested_effort": requested_effort, "warning": w},
            )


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


_capture_text_files = capture_text_files
_build_incremental_fix_diff = build_incremental_fix_diff


def _build_rereview_resume_prompt(
    prior_findings: list[str],
    *,
    fix_summary: str,
    fix_diff: str,
    verify_summary: str,
    deny_globs: list[str] | None = None,
) -> str:
    checklist = "\n".join(f"- [ ] {f}" for f in prior_findings) if prior_findings else "(none)"
    deny_line = f"\n- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.\n" if deny_globs else "\n"
    return (
        "## Prior Review & Fix Context (Warm Re-Review)\n"
        "This is a warm re-review of your own prior review in this same session. The executor has completed "
        "one fix round in the same workspace. Verify ONLY the prior blocking findings below and scan the "
        "incremental fix diff for NEW regressions; do not repeat a full cold audit."
        f"{deny_line}\n"
        "### Prior Blocking Findings Checklist (mark each resolved vs unresolved)\n"
        f"{checklist}\n\n"
        "### Executor Fix Summary\n"
        f"{fix_summary or '(none)'}\n\n"
        "### Incremental Fix Diff (changes made during this fix round only)\n"
        f"{_fence_block(_format_diff_excerpt((fix_diff or '(no textual diff available)').strip()), 'diff')}\n\n"
        "### Updated Local Verification Results\n"
        f"{_fence_block((verify_summary or '(no local verification commands configured)').strip()[:4000])}\n\n"
        "## Strict Anti-Goalpost-Shifting Rule\n"
        "Set `REVIEW_VERDICT: CHANGES_REQUESTED` ONLY for (a) unresolved prior blocking findings or "
        "(b) NEW P0/P1 regressions introduced by this fix. Pre-existing P2 issues missed in Round 1 MUST be "
        "downgraded to P3 with `REVIEW_VERDICT: PASS` for Coordinator triage; do NOT re-litigate the original "
        "diff or raise new unrelated defects.\n\n"
        "## Required Final Trailer (must appear at the very end, outside code fences)\n"
        "REVIEW_VERDICT: PASS | CHANGES_REQUESTED | BLOCKED\n"
        "REVIEW_SUMMARY: <one concise sentence>\n"
        "RELAY_REASON: <only if BLOCKED, else leave blank>\n"
    )


def _build_reply_prompt(
    message: str,
    *,
    route: RouteSpec,
    round_index: int,
    allow_globs: list[str],
    deny_globs: list[str],
    audit_logs: list[str],
    forbid_commit: bool,
    verify_cmds: list[str],
) -> str:
    lines: list[str] = []
    if route.permission_mode == "read_only":
        lines.append("- STRICTLY READ-ONLY: file edit/write/shell tools are disabled at the tool layer. Do NOT modify any file.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    else:
        if allow_globs:
            lines.append(f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT touch files outside this allowlist.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
        if audit_logs:
            lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_logs)}.")
        if forbid_commit:
            lines.append("- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits.")
    verify_section = ""
    if route.permission_mode == "edit" and verify_cmds:
        cmds = "\n".join(f"- `{c}`" for c in verify_cmds)
        verify_section = f"## Local Verification Commands (Run Before Finishing)\n{cmds}\n\n"
    guardrail_block = f"\n{route.guardrail}\n" if route.guardrail else ""
    scope_block = "\n".join(lines) if lines else "- (no additional scope restrictions)"
    return (
        f"[relaypass-qoder · Reply · route={route.name} · mode={route.permission_mode} · round={round_index}]\n\n"
        "Continue the existing session and act on the Coordinator reply below. Follow the original task brief "
        "and the restated scope rules strictly.\n"
        f"{scope_block}\n"
        f"{guardrail_block}\n"
        "## Coordinator Reply\n"
        f"{message.strip()}\n\n"
        f"{verify_section}"
        "## Required Final Trailer (must appear at the very end, outside code fences)\n"
        "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED\n"
        "RELAY_SUMMARY: <one concise sentence summarizing verified changes or findings>\n"
        "RELAY_QUESTION: <only if NEED_INPUT, else leave blank>\n"
        "RELAY_REASON: <only if BLOCKED, else leave blank>\n"
    )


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


def _build_executor_prompt(
    brief: str,
    *,
    route: RouteSpec,
    round_index: int,
    allow_globs: list[str],
    deny_globs: list[str],
    audit_logs: list[str],
    forbid_commit: bool,
    verify_cmds: list[str] | None = None,
) -> str:
    tpl = _load_prompt_template("executor.md")
    lines: list[str] = []
    if route.permission_mode == "read_only":
        lines.append("- STRICTLY READ-ONLY: file edit/write/shell tools are disabled at the tool layer. Do NOT modify any file.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    else:
        if allow_globs:
            lines.append(f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT touch files outside this allowlist.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
        if audit_logs:
            lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_logs)}.")
        if forbid_commit:
            lines.append("- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits.")
    guardrail_block = f"\n{route.guardrail}\n" if route.guardrail else ""
    verify_section = ""
    if route.permission_mode == "edit" and verify_cmds:
        cmds = "\n".join(f"- `{c}`" for c in verify_cmds)
        verify_section = f"## Local Verification Commands (Run Before Finishing)\n{cmds}\n\n"
    return tpl.format(
        route=route.name,
        permission_mode=route.permission_mode,
        round_index=round_index,
        scope_rules="\n".join(lines),
        guardrail=guardrail_block,
        brief=brief.strip(),
        verify_section=verify_section,
    )


def _build_reviewer_prompt(
    brief: str,
    *,
    route: RouteSpec,
    round_index: int,
    executor_report: str,
    touched_files: list[str],
    diff_excerpt: str,
    verify_summary: str,
    deny_globs: list[str] | None = None,
    prior_review_block: str = "",
) -> str:
    tpl = _load_prompt_template("reviewer.md")
    files_txt = "\n".join(f"- `{p}`" for p in touched_files) if touched_files else "(no workspace files modified — read-only audit)"
    guardrail_parts: list[str] = []
    if deny_globs:
        guardrail_parts.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    if route.guardrail:
        guardrail_parts.append(route.guardrail)
    guardrail_block = ("\n" + "\n".join(guardrail_parts) + "\n") if guardrail_parts else ""
    return tpl.format(
        route=route.name,
        round_index=round_index,
        guardrail=guardrail_block,
        brief=brief.strip(),
        executor_report=_fence_block((executor_report or "").strip()[:8000]),
        files_txt=files_txt,
        diff_block=_fence_block(_format_diff_excerpt((diff_excerpt or "(no diff)").strip()), "diff"),
        verify_summary=_fence_block((verify_summary or "(no local verification commands configured)").strip()[:4000]),
        prior_review_block=prior_review_block,
    )


def _build_prior_review_block(findings: list[str], review_summary: str, fix_summary: str) -> str:
    blocking = _blocking_findings(findings)
    findings_txt = "\n".join(blocking) if blocking else "(no prior blocking findings)"
    return (
        "## Prior Review & Fix Context (Re-review)\n"
        "Verify every prior blocking finding as resolved or unresolved before reviewing for new defects.\n\n"
        "### Prior Round Findings\n"
        f"{findings_txt}\n\n"
        "### Prior Review Summary\n"
        f"{review_summary or '(none)'}\n\n"
        "### Executor Fix Summary\n"
        f"{fix_summary or '(none)'}\n"
    )


def _build_fix_feedback(rev_result: RoundResult, rev_parsed: dict[str, Any], reviewer_model: str) -> str:
    blocking = _blocking_findings(list(rev_parsed.get("findings") or []))
    if blocking:
        details = "\n".join(blocking)
        scope_note = (
            "Fix ONLY the blocking P0/P1/P2 defects above; do NOT spend turns refactoring or addressing "
            "non-blocking P3 advisory suggestions.\n\n"
        )
    else:
        details = (rev_result.response_text or "").strip()[:6000]
        scope_note = ""
    return (
        f"Independent reviewer ({reviewer_model}) requested changes:\n\n"
        f"Review summary:\n{rev_parsed.get('summary') or '(none)'}\n\n"
        f"Findings:\n{details or '(see reviewer summary)'}\n\n"
        f"{scope_note}"
        "For each defect pattern, sweep all matching sibling sites, not only the cited line. "
        "Remove any dead imports, variables, or helpers before finishing."
    )


def _append_trial_metric(log_path: Path, report: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exec_info = report.get("executor") or {}
    rev_info = report.get("reviewer") or {}
    exec_credits = float(exec_info["credits"]) if _is_number(exec_info.get("credits")) else None
    rev_credits = float(rev_info["credits"]) if _is_number(rev_info.get("credits")) else None
    failed_credits = float(report["failed_credits"]) if _is_number(report.get("failed_credits")) else None
    total_credits = (
        round((exec_credits or 0.0) + (rev_credits or 0.0) + (failed_credits or 0.0), 6)
        if (exec_credits is not None or rev_credits is not None or failed_credits is not None)
        else None
    )
    record = {
        "timestamp": utc_now(),
        "version": __version__,
        "run_id": report["run_id"],
        "task_type": report["task_type"],
        "permission_mode": report["permission_mode"],
        "status": report["status"],
        "review_status": report["review_status"],
        "executor_model": exec_info.get("model"),
        "executor_effort": exec_info.get("effort"),
        "executor_duration_ms": exec_info.get("duration_ms"),
        "executor_credits": exec_credits,
        "reviewer_model": rev_info.get("model"),
        "reviewer_effort": rev_info.get("effort"),
        "reviewer_duration_ms": rev_info.get("duration_ms"),
        "reviewer_credits": rev_credits,
        "total_credits": total_credits,
        "failed_credits": failed_credits,
        "failed_duration_ms": int(report.get("failed_duration_ms") or 0),
        "attempts": list(report.get("attempts") or []),
        "permission_denials_count": int(report.get("permission_denials_count") or 0),
        "unaccounted_timeout_rounds": int(report.get("unaccounted_timeout_rounds") or 0),
        "first_pass_ok": bool(report["first_pass_ok"]),
        "primary_pass_ok": bool(report.get("primary_pass_ok", False)),
        "inferred_verdict": bool(report.get("inferred_verdict", False)),
        "audit_delivered": bool(report.get("audit_delivered", False)),
        "review_pass_first_try": bool(report.get("review_pass_first_try", False)),
        "fix_rounds": int(report["fix_rounds"]),
        "wall_clock_ms": int(report["wall_clock_ms"]),
        "fallback_events": list(report.get("fallback_events") or []),
        "error": report.get("error"),
    }
    lock_path = log_path.with_name(log_path.name + ".lock")
    with file_lock(lock_path), log_path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def load_trial_stats(log_path: Path | None = None) -> dict[str, Any]:
    """Summarize the 10-20 task trial telemetry log."""
    path = log_path or default_trial_log_path()
    records: list[dict[str, Any]] = []
    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if s:
                with contextlib.suppress(ValueError):
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        records.append(obj)

    def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(rows)
        first_pass = sum(1 for r in rows if r.get("first_pass_ok"))
        primary_pass = sum(
            1
            for r in rows
            if (
                bool(r["primary_pass_ok"])
                if "primary_pass_ok" in r
                else (bool(r.get("first_pass_ok")) and not (r.get("fallback_events") or []))
            )
        )
        strict_pass = sum(
            1
            for r in rows
            if r.get("review_status") == "PASS"
            and not int(r.get("fix_rounds") or 0)
            and not (r.get("fallback_events") or [])
        )
        credit_values = [float(r["total_credits"]) for r in rows if _is_number(r.get("total_credits"))]
        total_permission_denials = sum(
            int(r.get("permission_denials_count") or 0) for r in rows
        )
        runs_with_permission_denials = sum(
            1 for r in rows if int(r.get("permission_denials_count") or 0) > 0
        )
        status_counts: dict[str, int] = {}
        timeout_count = 0
        for r in rows:
            status = str(r.get("status") or "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1
            attempts = r.get("attempts") or []
            fallbacks = r.get("fallback_events") or []
            if any(a.get("error_code") == "qoder_timeout" for a in attempts if isinstance(a, dict)) or any(
                "qoder_timeout" in str(ev.get("reason") or "") for ev in fallbacks if isinstance(ev, dict)
            ):
                timeout_count += 1
        return {
            "runs": total,
            "ready_count": sum(1 for r in rows if r.get("status") == "READY_FOR_COORDINATOR"),
            "status_counts": status_counts,
            "first_pass_ok_count": first_pass,
            "first_pass_rate": round(first_pass / total, 4) if total else None,
            "primary_pass_ok_count": primary_pass,
            "primary_pass_rate": round(primary_pass / total, 4) if total else None,
            "strict_pass_primary_count": strict_pass,
            "strict_pass_primary_rate": round(strict_pass / total, 4) if total else None,
            "fix_rounds": sum(int(r.get("fix_rounds") or 0) for r in rows),
            "fallback_events": sum(len(r.get("fallback_events") or []) for r in rows),
            "timeout_count": timeout_count,
            "avg_wall_clock_ms": round(sum(int(r.get("wall_clock_ms") or 0) for r in rows) / total) if total else 0,
            "credits_coverage": len(credit_values),
            "total_credits": round(sum(credit_values), 6) if credit_values else None,
            "avg_credits": round(sum(credit_values) / len(credit_values), 6) if credit_values else None,
            "total_permission_denials": total_permission_denials,
            "runs_with_permission_denials": runs_with_permission_denials,
        }

    overall = summarize(records)
    by_version = {
        ver: summarize([r for r in records if str(r.get("version") or "legacy") == ver])
        for ver in sorted({str(r.get("version") or "legacy") for r in records})
    }
    by_route = {
        rt: summarize([r for r in records if str(r.get("task_type") or "unknown") == rt])
        for rt in sorted({str(r.get("task_type") or "unknown") for r in records})
    }
    fallbacks_by_reason: dict[str, int] = {}
    for r in records:
        for ev in r.get("fallback_events") or []:
            if isinstance(ev, dict):
                rsn = str(ev.get("reason") or "unknown")
                fallbacks_by_reason[rsn] = fallbacks_by_reason.get(rsn, 0) + 1

    return {
        "trial_log_path": str(path),
        "total_runs": overall["runs"],
        "ready_count": overall["ready_count"],
        "status_counts": overall["status_counts"],
        "first_pass_ok_count": overall["first_pass_ok_count"],
        "first_pass_rate": overall["first_pass_rate"],
        "primary_pass_ok_count": overall["primary_pass_ok_count"],
        "primary_pass_rate": overall["primary_pass_rate"],
        "strict_pass_primary_count": overall["strict_pass_primary_count"],
        "strict_pass_primary_rate": overall["strict_pass_primary_rate"],
        "total_fix_rounds": overall["fix_rounds"],
        "total_fallback_events": overall["fallback_events"],
        "fallbacks_by_reason": fallbacks_by_reason,
        "double_fallback_conflicts": sum(
            1 for r in records if r.get("review_status") == "ESCALATED_FALLBACK_CONFLICT"
        ),
        "timeout_count": overall["timeout_count"],
        "credits_coverage": overall["credits_coverage"],
        "total_credits": overall["total_credits"],
        "avg_credits": overall["avg_credits"],
        "total_permission_denials": overall["total_permission_denials"],
        "runs_with_permission_denials": overall["runs_with_permission_denials"],
        "avg_wall_clock_ms": overall["avg_wall_clock_ms"],
        "runs_by_route": {rt: bucket["runs"] for rt, bucket in by_route.items()},
        "runs_by_version": {ver: bucket["runs"] for ver, bucket in by_version.items()},
        "by_route": by_route,
        "by_version": by_version,
    }


def _build_credits_summary(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    total_credits = 0.0
    has_credits = False
    total_cost_usd = 0.0
    has_cost = False
    by_model: dict[str, dict[str, Any]] = {}
    for rec in rounds:
        key = f"{rec.get('backend')}/{rec.get('model')}"
        bucket = by_model.setdefault(key, {"rounds": 0, "credits": 0.0, "cost_usd": 0.0, "duration_ms": 0})
        bucket["rounds"] += 1
        bucket["duration_ms"] += int(rec.get("duration_ms") or 0)
        c = rec.get("credits")
        if _is_number(c):
            has_credits = True
            total_credits += float(c)
            bucket["credits"] = round(bucket["credits"] + float(c), 6)
        u = rec.get("cost_usd")
        if _is_number(u):
            has_cost = True
            total_cost_usd += float(u)
            bucket["cost_usd"] = round(bucket["cost_usd"] + float(u), 6)
    return {
        "total_credits": round(total_credits, 6) if has_credits else None,
        "total_cost_usd": round(total_cost_usd, 6) if has_cost else None,
        "by_model": by_model,
    }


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

        def _sync_post_verify_gate(peer_before_verify: list[str]) -> Any:
            nonlocal exec_gate_touched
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
            return vgate

        # Pre-review local verification loop (edit routes only)
        while route.permission_mode == "edit" and verify_list:
            _progress(quiet, f"Local verify running {len(verify_list)} command(s)...")
            peer_before_verify = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
            vr = _run_and_save_verify()
            vgate = _sync_post_verify_gate(peer_before_verify)
            if vr.passed:
                if not vgate.passed:
                    return _finalize(
                        status="GATE_FAILED",
                        review_status="NONE",
                        first_pass_ok=False,
                        executor_meta=executor_meta,
                        reviewer_meta=None,
                        touched_files=exec_gate_touched,
                        findings=list(vgate.violations),
                        executor_summary=exec_parsed_summary,
                        error_info=_gate_error_info(
                            list(vgate.violations),
                            list(vgate.touched_files),
                            allow_globs=allow_list,
                            deny_globs=deny_list,
                            role=slot_role,
                        ),
                    )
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

            # Advisory-only (P3/LOW/INFO) CHANGES_REQUESTED with explicit trailer:
            # preserve the reviewer's verdict & advisories for Coordinator triage without wasting a fix round.
            if (
                rev_parsed["findings"]
                and not rev_parsed["blocking_findings"]
                and not inferred_v
            ):
                advisory_note = "Advisory-only (P3) findings; skipped auto-fix round for Coordinator triage."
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
                peer_before_verify = store.peer_worker_allow_globs(rid, cwd=exec_cwd)
                vr = _run_and_save_verify()
                vgate = _sync_post_verify_gate(peer_before_verify)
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
                if not vgate.passed:
                    return _finalize(
                        status="GATE_FAILED",
                        review_status="CHANGES_REQUESTED",
                        first_pass_ok=False,
                        executor_meta=executor_meta,
                        reviewer_meta=reviewer_meta,
                        touched_files=exec_gate_touched,
                        findings=list(vgate.violations),
                        executor_summary=exec_parsed_summary,
                        review_summary=rev_parsed["summary"],
                        inferred_verdict=inferred_v,
                        error_info=_gate_error_info(
                            list(vgate.violations),
                            list(vgate.touched_files),
                            allow_globs=allow_list,
                            deny_globs=deny_list,
                            role=slot_role,
                        ),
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
