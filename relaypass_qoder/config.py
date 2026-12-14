"""Strict profile loader and fail-loud model/effort validator for relaypass-Qoder."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relaypass.core import RelayError

ALLOWED_MODELS = frozenset({"DeepSeek-Flash", "GLM-5.4", "Qwen4-Max"})
FORBIDDEN_OPAQUE_ALIASES = frozenset(
    {"Auto", "Ultimate", "Fast", "Efficient", "Sonus", "Cantus", "极致", "快速", "经济"}
)
VALID_PERMISSION_MODES = frozenset({"read_only", "edit"})
VALID_WORKTREE_MODES = frozenset({"never", "auto", "always"})


@dataclass(frozen=True)
class ModelSpec:
    name: str
    role: str
    default_effort: str
    hard_effort: str
    supported_efforts: tuple[str, ...]
    timeout: int
    hard_timeout: int | None = None
    max_turns: int | None = None
    context_window: int | None = None
    recommended_context: str = "200K"
    notes: str = ""


@dataclass(frozen=True)
class RouteSpec:
    name: str
    permission_mode: str  # "read_only" | "edit"
    executor: str
    executor_fallback: str | None
    reviewer: str | None
    reviewer_fallback: str | None
    allow_skip_review: bool
    guardrail: str = ""


@dataclass(frozen=True)
class PolicySpec:
    default_route: str = "backend_and_debug"
    default_effort: str = "high"
    max_concurrent: int = 6
    max_fix_rounds: int = 1
    max_executor_fallbacks: int = 1
    max_reviewer_fallbacks: int = 1
    clarification_max_turns: int = 1
    clarification_timeout: int = 90
    forbid_self_review: bool = True
    forbid_commit: bool = True
    trial_window_min: int = 10
    trial_window_max: int = 20
    auto_prune: bool = True
    prune_keep_last: int = 20
    prune_max_age_days: int = 7
    auto_prune_qoder_orphans: bool = False
    worktree_mode: str = "never"
    protect_default_branch: bool = False


@dataclass(frozen=True)
class QoderProfile:
    source_path: Path
    policy: PolicySpec
    models: dict[str, ModelSpec] = field(default_factory=dict)
    routes: dict[str, RouteSpec] = field(default_factory=dict)


def package_root() -> Path:
    return Path(__file__).resolve().parent


def default_profile_path() -> Path:
    env = os.environ.get("RELAYPASS_QODER_PROFILE")
    if env:
        return Path(env).expanduser().resolve()
    local_override = Path.home() / ".config" / "relaypass-qoder" / "qoder-cn-flagships.toml"
    if local_override.is_file():
        return local_override
    return package_root() / "profiles" / "qoder-cn-flagships.toml"


def default_state_dir() -> Path:
    env = os.environ.get("RELAYPASS_QODER_STATE_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".config" / "relaypass-qoder" / "state"


def default_trial_log_path(state_dir: Path | None = None) -> Path:
    env = os.environ.get("RELAYPASS_QODER_TRIAL_LOG")
    if env:
        return Path(env).expanduser().resolve()
    base = (state_dir or default_state_dir()).parent
    return base / "trial_metrics.jsonl"


def validate_model_allowed(model: str) -> str:
    if model in FORBIDDEN_OPAQUE_ALIASES or model not in ALLOWED_MODELS:
        raise RelayError(
            "model_not_allowed",
            f"Model {model!r} is forbidden in relaypass-Qoder; only the three allowed Qoder models are permitted: "
            f"{', '.join(sorted(ALLOWED_MODELS))}.",
        )
    return model


def _require_bool(val: Any, name: str, source: Path) -> bool:
    if not isinstance(val, bool):
        raise RelayError("profile_invalid_type", f"{name} in {source} must be a boolean")
    return val


def _require_int(val: Any, name: str, source: Path, *, minimum: int = 0) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise RelayError("profile_invalid_type", f"{name} in {source} must be an integer >= {minimum}")
    return val


def _require_str(val: Any, name: str, source: Path) -> str:
    if not isinstance(val, str) or not val.strip():
        raise RelayError("profile_invalid_type", f"{name} in {source} must be a non-empty string")
    return val.strip()


def _require_choice(val: Any, name: str, source: Path, choices: frozenset[str]) -> str:
    chosen = _require_str(val, name, source)
    if chosen not in choices:
        raise RelayError(
            "profile_invalid_mode",
            f"{name}={chosen!r} in {source} must be one of {sorted(choices)}",
        )
    return chosen


def load_profile(profile_path: Path | None = None) -> QoderProfile:
    path = (profile_path.expanduser().resolve() if profile_path else default_profile_path())
    if not path.is_file():
        raise RelayError("profile_not_found", f"relaypass-Qoder profile not found: {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RelayError("profile_parse_error", f"Failed to parse profile {path}: {exc}") from exc

    unknown_top = sorted(set(raw) - {"policy", "models", "routes"})
    if unknown_top:
        raise RelayError(
            "profile_unknown_section",
            f"Unknown top-level section(s) in {path}: {', '.join(unknown_top)}",
        )

    pol_raw = raw.get("policy") or {}
    if not isinstance(pol_raw, dict):
        raise RelayError("profile_invalid_type", f"[policy] in {path} must be a table")
    policy = PolicySpec(
        default_route=_require_str(pol_raw.get("default_route", "backend_and_debug"), "policy.default_route", path),
        default_effort=_require_str(pol_raw.get("default_effort", "high"), "policy.default_effort", path),
        max_concurrent=_require_int(pol_raw.get("max_concurrent", 6), "policy.max_concurrent", path, minimum=1),
        max_fix_rounds=_require_int(pol_raw.get("max_fix_rounds", 1), "policy.max_fix_rounds", path, minimum=0),
        max_executor_fallbacks=_require_int(
            pol_raw.get("max_executor_fallbacks", 1), "policy.max_executor_fallbacks", path, minimum=0
        ),
        max_reviewer_fallbacks=_require_int(
            pol_raw.get("max_reviewer_fallbacks", 1), "policy.max_reviewer_fallbacks", path, minimum=0
        ),
        clarification_max_turns=_require_int(
            pol_raw.get("clarification_max_turns", 1), "policy.clarification_max_turns", path, minimum=1
        ),
        clarification_timeout=_require_int(
            pol_raw.get("clarification_timeout", 90), "policy.clarification_timeout", path, minimum=10
        ),
        forbid_self_review=_require_bool(pol_raw.get("forbid_self_review", True), "policy.forbid_self_review", path),
        forbid_commit=_require_bool(pol_raw.get("forbid_commit", True), "policy.forbid_commit", path),
        trial_window_min=_require_int(pol_raw.get("trial_window_min", 10), "policy.trial_window_min", path, minimum=1),
        trial_window_max=_require_int(pol_raw.get("trial_window_max", 20), "policy.trial_window_max", path, minimum=1),
        auto_prune=_require_bool(pol_raw.get("auto_prune", True), "policy.auto_prune", path),
        prune_keep_last=_require_int(
            pol_raw.get("prune_keep_last", 20), "policy.prune_keep_last", path, minimum=0
        ),
        prune_max_age_days=_require_int(
            pol_raw.get("prune_max_age_days", 7), "policy.prune_max_age_days", path, minimum=0
        ),
        auto_prune_qoder_orphans=_require_bool(
            pol_raw.get("auto_prune_qoder_orphans", False), "policy.auto_prune_qoder_orphans", path
        ),
        worktree_mode=_require_choice(
            pol_raw.get("worktree_mode", "never"), "policy.worktree_mode", path, VALID_WORKTREE_MODES
        ),
        protect_default_branch=_require_bool(
            pol_raw.get("protect_default_branch", False), "policy.protect_default_branch", path
        ),
    )

    models_raw = raw.get("models")
    if not isinstance(models_raw, dict) or not models_raw:
        raise RelayError("profile_invalid_type", f"[models] in {path} must declare the allowed Qoder models")
    models: dict[str, ModelSpec] = {}
    for mname, mdata in models_raw.items():
        validate_model_allowed(mname)
        if not isinstance(mdata, dict):
            raise RelayError("profile_invalid_type", f"[models.{mname}] in {path} must be a table")
        efforts_raw = mdata.get("supported_efforts")
        if not isinstance(efforts_raw, list) or not efforts_raw or not all(isinstance(x, str) and x.strip() for x in efforts_raw):
            raise RelayError("profile_invalid_type", f"models.{mname}.supported_efforts must be a non-empty list of strings")
        efforts = tuple(x.strip() for x in efforts_raw)
        def_eff = _require_str(mdata.get("default_effort", policy.default_effort), f"models.{mname}.default_effort", path)
        hard_eff = _require_str(mdata.get("hard_effort", def_eff), f"models.{mname}.hard_effort", path)
        if def_eff not in efforts or hard_eff not in efforts:
            raise RelayError(
                "profile_invalid_effort",
                f"models.{mname} default_effort/hard_effort must be in supported_efforts={list(efforts)}",
            )
        raw_hard_timeout = mdata.get("hard_timeout")
        hard_timeout = (
            _require_int(raw_hard_timeout, f"models.{mname}.hard_timeout", path, minimum=10)
            if raw_hard_timeout is not None
            else None
        )
        raw_max_turns = mdata.get("max_turns")
        max_turns = (
            _require_int(raw_max_turns, f"models.{mname}.max_turns", path, minimum=1)
            if raw_max_turns is not None
            else None
        )
        raw_context_window = mdata.get("context_window")
        context_window = (
            _require_int(raw_context_window, f"models.{mname}.context_window", path, minimum=1000)
            if raw_context_window is not None
            else None
        )
        models[mname] = ModelSpec(
            name=mname,
            role=_require_str(mdata.get("role", "general"), f"models.{mname}.role", path),
            default_effort=def_eff,
            hard_effort=hard_eff,
            supported_efforts=efforts,
            timeout=_require_int(mdata.get("timeout", 360), f"models.{mname}.timeout", path, minimum=10),
            hard_timeout=hard_timeout,
            max_turns=max_turns,
            context_window=context_window,
            recommended_context=str(mdata.get("recommended_context", "200K")),
            notes=str(mdata.get("notes", "")),
        )

    routes_raw = raw.get("routes")
    if not isinstance(routes_raw, dict) or not routes_raw:
        raise RelayError("profile_invalid_type", f"[routes] in {path} must declare routing rules")
    routes: dict[str, RouteSpec] = {}
    for rname, rdata in routes_raw.items():
        if not isinstance(rdata, dict):
            raise RelayError("profile_invalid_type", f"[routes.{rname}] in {path} must be a table")
        pmode = _require_str(rdata.get("permission_mode"), f"routes.{rname}.permission_mode", path)
        if pmode not in VALID_PERMISSION_MODES:
            raise RelayError(
                "profile_invalid_mode",
                f"routes.{rname}.permission_mode={pmode!r} must be one of {sorted(VALID_PERMISSION_MODES)}",
            )
        executor = validate_model_allowed(_require_str(rdata.get("executor"), f"routes.{rname}.executor", path))
        if executor not in models:
            raise RelayError("profile_unknown_model", f"routes.{rname}.executor={executor!r} not declared in [models]")

        def _opt_model(
            field_name: str,
            *,
            route_name: str = rname,
            route_data: dict[str, Any] = rdata,
        ) -> str | None:
            val = route_data.get(field_name)
            if val is None or val == "":
                return None
            m = validate_model_allowed(_require_str(val, f"routes.{route_name}.{field_name}", path))
            if m not in models:
                raise RelayError(
                    "profile_unknown_model",
                    f"routes.{route_name}.{field_name}={m!r} not declared in [models]",
                )
            return m

        routes[rname] = RouteSpec(
            name=rname,
            permission_mode=pmode,
            executor=executor,
            executor_fallback=_opt_model("executor_fallback"),
            reviewer=_opt_model("reviewer"),
            reviewer_fallback=_opt_model("reviewer_fallback"),
            allow_skip_review=_require_bool(rdata.get("allow_skip_review", False), f"routes.{rname}.allow_skip_review", path),
            guardrail=str(rdata.get("guardrail", "")).strip(),
        )

    if policy.default_route not in routes:
        raise RelayError("profile_unknown_route", f"policy.default_route={policy.default_route!r} not declared in [routes]")

    return QoderProfile(source_path=path, policy=policy, models=models, routes=routes)


def resolve_route(profile: QoderProfile, task_type: str | None) -> RouteSpec:
    key = (task_type or profile.policy.default_route).strip()
    if key not in profile.routes:
        raise RelayError(
            "unknown_route",
            f"Unknown task_type/route {key!r}; valid routes: {', '.join(sorted(profile.routes))}",
        )
    return profile.routes[key]


def resolve_effort_strict(
    profile: QoderProfile,
    model: str,
    *,
    requested: str | None = None,
    hard: bool = False,
) -> str:
    """Resolve and strictly validate reasoning effort; fail loudly on unsupported levels (zero silent downgrade)."""
    validate_model_allowed(model)
    spec = profile.models.get(model)
    if spec is None:
        raise RelayError("model_not_allowed", f"Model {model!r} is not configured in profile {profile.source_path}")
    if requested is not None and hard:
        raise RelayError("conflicting_args", "Specify either --effort or --hard, not both")
    if hard:
        chosen = spec.hard_effort
    elif requested is not None:
        chosen = requested.strip()
    else:
        chosen = spec.default_effort
    if chosen not in spec.supported_efforts:
        raise RelayError(
            "unsupported_effort",
            f"Model {model!r} does not support explicit reasoning effort {chosen!r} on local qodercli "
            f"(supported: {', '.join(spec.supported_efforts)}). Refusing to silently downgrade or omit.",
            details={"model": model, "requested_effort": chosen, "supported_efforts": list(spec.supported_efforts)},
        )
    return chosen


def resolve_max_concurrent(profile: QoderProfile) -> int:
    """Resolve effective concurrency slot limit from env override or profile policy."""
    env = os.environ.get("RELAYPASS_QODER_MAX_CONCURRENT")
    if env is not None and env.strip():
        try:
            value = int(env.strip())
        except ValueError as exc:
            raise RelayError(
                "invalid_args",
                f"RELAYPASS_QODER_MAX_CONCURRENT must be an integer >= 1, got {env!r}",
            ) from exc
        if value < 1:
            raise RelayError(
                "invalid_args",
                f"RELAYPASS_QODER_MAX_CONCURRENT must be >= 1, got {value}",
            )
        return value
    return profile.policy.max_concurrent
