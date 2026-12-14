"""Error classification, fallback, and reasoning-effort recovery helpers for relaypass-Qoder."""

from __future__ import annotations

import contextlib
import inspect
import json
import threading
from pathlib import Path
from typing import Any

from relaypass.adapters.base import BackendAdapter
from relaypass.adapters.qoder import QoderAdapter
from relaypass.core import RelayError, RoundResult

from .config import resolve_effort_strict
from .telemetry import _read_transcript_context_window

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
