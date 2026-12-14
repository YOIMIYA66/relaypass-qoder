"""Trial telemetry, credit accounting, and transcript telemetry helpers for relaypass-Qoder."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeGuard

from relaypass.adapters.qoder import parse_stream_json
from relaypass.core import RelayError, RoundResult, utc_now
from relaypass.process import file_lock

from . import __version__
from .config import default_trial_log_path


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


def _sum_known_credits(values: Iterable[Any]) -> float | None:
    known = [float(v) for v in values if _is_number(v)]
    return round(sum(known), 6) if known else None


def _error_credits(exc: RelayError) -> float | None:
    parsed = (exc.details or {}).get("parsed")
    if isinstance(parsed, dict) and _is_number(parsed.get("credits")):
        return float(parsed["credits"])
    return None


def _append_trial_metric(log_path: Path, report: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exec_info = report.get("executor") or {}
    rev_info = report.get("reviewer") or {}
    exec_credits = float(exec_info["credits"]) if _is_number(exec_info.get("credits")) else None
    rev_credits = float(rev_info["credits"]) if _is_number(rev_info.get("credits")) else None
    failed_credits = float(report["failed_credits"]) if _is_number(report.get("failed_credits")) else None
    attempts = list(report.get("attempts") or [])
    if attempts:
        total_credits = _sum_known_credits(
            a.get("delta_credits") for a in attempts if isinstance(a, dict)
        )
    else:
        total_credits = _sum_known_credits((exec_credits, rev_credits, failed_credits))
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
        "attempts": attempts,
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
