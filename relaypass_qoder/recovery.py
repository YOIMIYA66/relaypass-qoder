"""Error classification, fallback, and reasoning-effort recovery helpers for relaypass-Qoder."""

from __future__ import annotations

import contextlib
import inspect
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import RelayError, RoundResult

from .config import resolve_effort_strict
from .reporting import record_failed_round
from .telemetry import _is_number, _read_transcript_context_window

if TYPE_CHECKING:
    from .context import RunContext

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
# Resume failures on a stale/mismatched native session are safe to degrade to a cold start.
SESSION_RESUME_CODES = frozenset({"qoder_session_mismatch", "qoder_session_invalid"})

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


def _run_round_accepts(adapter: BackendAdapter, parameter: str) -> bool:
    try:
        params = inspect.signature(adapter.run_round).parameters
    except (TypeError, ValueError):
        return False
    if parameter in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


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


def verify_round_effort(
    ctx: RunContext,
    *,
    result: RoundResult,
    requested_effort: str,
    round_dir: Path,
    round_index: int,
    prompt: str,
    resume_session_id: str | None = None,
) -> None:
    try:
        ctx.ledger.verify_accounted_effort(result, requested_effort)
    except RelayError as exc:
        raw_delta = ctx.ledger.attempts[-1].get("delta_credits") if ctx.ledger.attempts else None
        delta = float(raw_delta) if _is_number(raw_delta) else None
        record_failed_round(
            ctx,
            round_dir,
            round_index=round_index,
            model=result.model,
            effort=result.effort or requested_effort,
            role=result.role,
            prompt=prompt,
            exc=exc,
            delta_credits=delta,
            duration_ms=result.duration_ms,
            resume_session_id=result.native_session_id or resume_session_id,
            result=result,
        )
        raise


@dataclass(frozen=True, slots=True)
class ResilientRoundOutcome:
    result: RoundResult
    round_dir: Path
    round_index: int
    prompt: str


def run_round_resilient(
    ctx: RunContext,
    *,
    round_dir: Path,
    label: str,
    stage: str,
    round_index: int,
    **kwargs: Any,
) -> ResilientRoundOutcome:
    if ctx.calls.max_turns_supported and "max_turns" not in kwargs:
        effective_max_turns = ctx.calls.max_turns_for(str(kwargs.get("model") or ""))
        if effective_max_turns is not None:
            kwargs["max_turns"] = effective_max_turns
    if ctx.calls.context_window_supported and "context_window" not in kwargs:
        effective_cw = ctx.calls.context_window_for(str(kwargs.get("model") or ""))
        if effective_cw is not None:
            kwargs["context_window"] = effective_cw

    def _record_failure(
        exc: RelayError,
        delta: float | None,
        started_at: float,
        record_dir: Path,
        call_kwargs: dict[str, Any] | None = None,
        record_round_index: int | None = None,
    ) -> None:
        active_kwargs = call_kwargs if call_kwargs is not None else kwargs
        record_failed_round(
            ctx,
            record_dir,
            round_index=round_index if record_round_index is None else record_round_index,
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
        ctx.ledger.account_attempt(stage=stage, started=started, result=result, **kwargs)
        return ResilientRoundOutcome(
            result=result,
            round_dir=round_dir,
            round_index=round_index,
            prompt=str(kwargs.get("prompt") or ""),
        )
    except RelayError as exc:
        enriched = _enrich_qoder_error(exc, round_dir)
        delta = ctx.ledger.account_attempt(
            stage=stage,
            started=started,
            error=enriched,
            **kwargs,
        )
        resume_sid = _is_resumable_network_error(enriched)
        if resume_sid is not None:
            _record_failure(enriched, delta, started, round_dir, record_round_index=round_index)
            ctx.progress(
                f"{label}: transient network drop ({enriched.code}); warm-resuming session {resume_sid[:8]} once...",
            )
            if ctx.calls.transient_retry_delay > 0:
                time.sleep(ctx.calls.transient_retry_delay)
            ctx.round_seq += 1
            retry_round_index = ctx.round_seq
            retry_dir = ctx.store.round_dir(ctx.rid, retry_round_index)
            retry_dir.mkdir(parents=True, exist_ok=True)
            ctx.emit_phase(
                "transient_resume_retry",
                stage=stage,
                model=kwargs.get("model"),
                session_id=resume_sid,
                error_code=enriched.code,
                failed_round_index=round_index,
                round_index=retry_round_index,
            )
            retry_kwargs = dict(kwargs)
            retry_kwargs["resume_session_id"] = resume_sid
            retry_prompt = (
                "The previous turn was interrupted by a transient network error before completion. "
                "Continue from where you left off in this session, verify your work, and finish with the "
                "required final trailer."
            )
            retry_kwargs["prompt"] = retry_prompt
            retry_started = time.perf_counter()
            try:
                result = ctx.adapter.run_round(round_dir=retry_dir, **retry_kwargs)
                ctx.ledger.account_attempt(stage=stage, started=retry_started, result=result, **retry_kwargs)
                return ResilientRoundOutcome(
                    result=result,
                    round_dir=retry_dir,
                    round_index=retry_round_index,
                    prompt=retry_prompt,
                )
            except RelayError as retry_exc:
                retry_enriched = _enrich_qoder_error(retry_exc, retry_dir)
                retry_delta = ctx.ledger.account_attempt(
                    stage=stage,
                    started=retry_started,
                    error=retry_enriched,
                    **retry_kwargs,
                )
                _record_failure(
                    retry_enriched,
                    retry_delta,
                    retry_started,
                    retry_dir,
                    retry_kwargs,
                    record_round_index=retry_round_index,
                )
                raise retry_enriched from exc
        if not _is_zero_turn_transient_error(enriched):
            _record_failure(enriched, delta, started, round_dir)
            raise enriched from exc
        ctx.progress(f"{label}: zero-turn transient error ({exc.message}); retrying once...")
        if ctx.calls.transient_retry_delay > 0:
            time.sleep(ctx.calls.transient_retry_delay)
        started = time.perf_counter()
        try:
            result = ctx.adapter.run_round(round_dir=round_dir, **kwargs)
            ctx.ledger.account_attempt(stage=stage, started=started, result=result, **kwargs)
            return ResilientRoundOutcome(
                result=result,
                round_dir=round_dir,
                round_index=round_index,
                prompt=str(kwargs.get("prompt") or ""),
            )
        except RelayError as exc2:
            exc2 = _enrich_qoder_error(exc2, round_dir)
            delta2 = ctx.ledger.account_attempt(
                stage=stage,
                started=started,
                error=exc2,
                **kwargs,
            )
            _record_failure(exc2, delta2, started, round_dir)
            raise exc2 from exc
