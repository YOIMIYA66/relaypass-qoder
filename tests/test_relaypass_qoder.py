"""Comprehensive tests for relaypass-Qoder frozen invariants, routing, fallback breaker, and trial telemetry."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from relaypass.adapters.base import BackendAdapter
from relaypass.core import RelayError, RoundResult

from relaypass_qoder.cli import main as cli_main
from relaypass_qoder.config import (
    ALLOWED_MODELS,
    load_profile,
    resolve_effort_strict,
    resolve_max_concurrent,
    validate_model_allowed,
)
from relaypass_qoder.router import (
    _blocking_findings,
    _build_executor_prompt,
    _build_fix_feedback,
    _build_reviewer_prompt,
    _cap_display_findings,
    _ContextWindowQoderAdapter,
    _detect_external_brief_paths,
    _format_diff_excerpt,
    _format_verify_compact,
    _format_verify_finding,
    _incremental_credits,
    _parse_qoder_review,
    load_trial_stats,
    reply_task,
    run_task,
)


@pytest.fixture(autouse=True)
def _isolate_qoder_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Never let auto-prune hooks touch the real ~/.qoder during tests.
    monkeypatch.setenv("QODER_CONFIG_DIR", str(tmp_path / "qoder-home"))


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


class ScriptedQoderAdapter(BackendAdapter):
    """Deterministic test double recording every model/effort/role/prompt invocation."""

    name = "qoder"
    supports_resume = True

    def __init__(self, steps: list[dict[str, Any]]):
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        return {"backend": "qoder", "available": True, "models": sorted(ALLOWED_MODELS)}

    def resolve_model(self, model, effort, *, role, allow_opaque=False, binary=None):
        return model or "DeepSeek-Flash", effort or "high"

    def run_round(
        self,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        binary: str | None = None,
        extra_tools: list[str] | None = None,
        max_output_tokens: int | None = None,
        max_model_request_retries: int | None = None,
        max_turns: int | None = None,
    ) -> RoundResult:
        self.calls.append({
            "role": role,
            "model": model,
            "effort": effort,
            "resume_session_id": resume_session_id,
            "timeout": timeout,
            "prompt": prompt,
            "max_turns": max_turns,
        })
        assert self.steps, f"Unexpected extra call: model={model}, role={role}"
        step = self.steps.pop(0)
        if "expect_model" in step:
            assert model == step["expect_model"]
        if "expect_role" in step:
            assert role == step["expect_role"]
        if "expect_effort" in step:
            assert effort == step["expect_effort"]
        if "expect_resume" in step:
            assert resume_session_id == step["expect_resume"]
        for rel, content in (step.get("writes") or {}).items():
            fp = cwd / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        if step.get("stdout_jsonl"):
            round_dir.mkdir(parents=True, exist_ok=True)
            (round_dir / "stdout.jsonl").write_text(step["stdout_jsonl"], encoding="utf-8")
        if step.get("raise_code"):
            raise RelayError(
                step["raise_code"],
                step.get("raise_msg", "simulated error"),
                details=step.get("raise_details"),
            )
        return RoundResult(
            backend="qoder",
            model=model,
            effort=effort,
            role=role,
            native_session_id=(
                None
                if step.get("no_session_id")
                else (resume_session_id or step.get("session_id") or f"sess-{len(self.calls)}")
            ),
            response_text=step.get("response", "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok"),
            exit_code=0,
            duration_ms=100,
            credits=step.get("credits", 1.0),
            verified_effort=step.get("verified_effort", effort),
            warnings=list(step.get("warnings") or []),
            raw_meta=dict(step.get("raw_meta") or {}),
        )


def test_incremental_credits_deduplicates_cumulative_resume_totals():
    seen: dict[str, float] = {}
    assert _incremental_credits("session-a", 10.0, seen) == 10.0
    assert _incremental_credits("session-a", 13.25, seen) == 3.25
    assert _incremental_credits("session-a", 13.25, seen) == 0.0
    assert _incremental_credits("session-a", 2.0, seen) == 2.0
    assert _incremental_credits("session-b", 4.0, seen) == 4.0
    assert _incremental_credits(None, 1.25, seen) == 1.25
    assert _incremental_credits("session-a", None, seen) is None
    assert _incremental_credits("session-a", True, seen) is None


def test_contradictory_pass_fails_closed_but_p3_advisory_passes():
    from relaypass_qoder.router import _parse_qoder_review

    blocking = _parse_qoder_review(
        "- **P1 — Missing authorization**: src/app.py:1\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: looks good"
    )
    assert blocking["verdict"] == "CHANGES_REQUESTED"
    assert blocking["contradictory_pass"] is True
    assert blocking["inferred"] is True
    assert "Contradictory PASS" in blocking["summary"]

    advisory = _parse_qoder_review(
        "- **P3 — Optional naming tweak**: src/app.py:1\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean"
    )
    assert advisory["verdict"] == "PASS"
    assert advisory["contradictory_pass"] is False


def test_parse_qoder_review_scopes_findings_to_explicit_findings_section():
    from relaypass_qoder.router import _parse_qoder_review

    verified_summary_with_p3 = (
        "All six files independently inspected. Verification summary:\n\n"
        "- **P0 commit ordering**: `Invoke-Finalize` matches the specified contract exactly.\n"
        "- **P1 user-DNS preservation**: avoids false positives on unreadable DNS.\n"
        "- **P1 pending-record retention**: retains offline GUIDs.\n\n"
        "## Findings\n"
        "- **P3 — RollbackCancelled reflects intent when hook is null**: lib.ps1:2377 advisory only.\n\n"
        "REVIEW_VERDICT: PASS\n"
        "REVIEW_SUMMARY: All fixes and regressions verified.\n"
        "RELAY_REASON:\n"
    )
    parsed = _parse_qoder_review(verified_summary_with_p3)
    assert parsed["verdict"] == "PASS"
    assert parsed["contradictory_pass"] is False
    assert parsed["inferred"] is False
    assert parsed["blocking_findings"] == []
    assert parsed["findings"] == [
        "- **P3 — RollbackCancelled reflects intent when hook is null**: lib.ps1:2377 advisory only."
    ]

    empty_findings = _parse_qoder_review(
        "## Verification\n"
        "- **P0 fix**: confirmed.\n"
        "## Findings\n"
        "- None\n"
        "REVIEW_VERDICT: PASS\n"
        "REVIEW_SUMMARY: Clean.\n"
    )
    assert empty_findings["verdict"] == "PASS"
    assert empty_findings["contradictory_pass"] is False
    assert empty_findings["findings"] == []

    real_blocking_in_section = _parse_qoder_review(
        "## Verification\n- All tests pass.\n"
        "## Findings\n"
        "### Blocking Findings\n"
        "- **P1 — Missing guard**: src/app.py:12\n"
        "### Advisory Notes\n"
        "- **P3 — Minor rename**: src/app.py:30\n"
        "## Next Steps\n- **P0 checklist item**: unrelated.\n"
        "REVIEW_VERDICT: PASS\n"
        "REVIEW_SUMMARY: Looks fine.\n"
    )
    assert real_blocking_in_section["verdict"] == "CHANGES_REQUESTED"
    assert real_blocking_in_section["contradictory_pass"] is True
    assert real_blocking_in_section["blocking_findings"] == ["- **P1 — Missing guard**: src/app.py:12"]
    assert real_blocking_in_section["findings"] == [
        "- **P1 — Missing guard**: src/app.py:12",
        "- **P3 — Minor rename**: src/app.py:30",
    ]

    fenced_heading = _parse_qoder_review(
        "```markdown\n## Findings\n- None\n```\n"
        "- **P1 — Unfenced defect**: src/app.py:9\n"
        "REVIEW_VERDICT: PASS\n"
        "REVIEW_SUMMARY: ok\n"
    )
    assert fenced_heading["verdict"] == "CHANGES_REQUESTED"
    assert fenced_heading["contradictory_pass"] is True
    assert fenced_heading["blocking_findings"] == ["- **P1 — Unfenced defect**: src/app.py:9"]


def test_null_verified_effort_fails_even_without_warnings():
    from relaypass_qoder.router import _verify_effort_post_round

    result = RoundResult(
        backend="qoder",
        model="DeepSeek-Flash",
        effort="high",
        role="worker",
        native_session_id="session-a",
        response_text="done",
        exit_code=0,
        duration_ms=1,
        verified_effort=None,
        warnings=[],
    )
    with pytest.raises(RelayError) as exc:
        _verify_effort_post_round(result, "high")
    assert exc.value.code == "effort_unverified"


def test_profile_loads_three_models_and_six_routes():
    profile = load_profile()
    assert set(profile.models) == ALLOWED_MODELS
    assert ALLOWED_MODELS == frozenset({"DeepSeek-Flash", "GLM-5.4", "Qwen4-Max"})
    assert set(profile.routes) == {
        "security_and_review",
        "explore_and_spec",
        "scientific_core",
        "frontend_and_scripts",
        "perf_and_greenfield",
        "backend_and_debug",
    }
    assert profile.policy.default_route == "backend_and_debug"
    assert profile.policy.max_fix_rounds == 1
    assert profile.models["DeepSeek-Flash"].timeout == 900
    assert profile.models["DeepSeek-Flash"].hard_timeout == 1200
    assert profile.models["GLM-5.4"].timeout == 1200
    assert profile.models["Qwen4-Max"].timeout == 480
    assert profile.models["DeepSeek-Flash"].supported_efforts == ("high", "max")
    assert profile.models["DeepSeek-Flash"].hard_effort == "max"
    assert profile.models["GLM-5.4"].supported_efforts == ("high",)
    assert profile.models["GLM-5.4"].hard_effort == "high"
    assert profile.models["Qwen4-Max"].hard_effort == "xhigh"
    assert profile.models["DeepSeek-Flash"].default_effort == "high"


def test_forbidden_models_and_unsupported_efforts_fail_loudly():
    for bad in (
        "Kimi-K3.1-Pro",
        "MiniMax-M4",
        "DeepSeek-V4-Pro",
        "Step-5",
        "MiMo-V2.6-Pro",
        "GLM-5.3",
        "Auto",
        "Ultimate",
        "极致",
        "Sonus",
    ):
        with pytest.raises(RelayError) as exc:
            validate_model_allowed(bad)
        assert exc.value.code == "model_not_allowed"

    profile = load_profile()
    # Qwen4-Max rejects `max` loudly (empirically degrades to null on qodercli), accepts high/xhigh.
    assert resolve_effort_strict(profile, "Qwen4-Max") == "high"
    assert resolve_effort_strict(profile, "Qwen4-Max", hard=True) == "xhigh"
    with pytest.raises(RelayError) as exc_q:
        resolve_effort_strict(profile, "Qwen4-Max", requested="max")
    assert exc_q.value.code == "unsupported_effort"

    # DeepSeek-Flash defaults to high and accepts max via --hard, rejecting low/medium/xhigh loudly.
    assert resolve_effort_strict(profile, "DeepSeek-Flash") == "high"
    assert resolve_effort_strict(profile, "DeepSeek-Flash", hard=True) == "max"
    for bad_eff in ("low", "medium", "xhigh"):
        with pytest.raises(RelayError) as exc_ds:
            resolve_effort_strict(profile, "DeepSeek-Flash", requested=bad_eff)
        assert exc_ds.value.code == "unsupported_effort"

    # GLM-5.4 locks strictly to `high` (rejects low/medium/max/xhigh loudly).
    assert resolve_effort_strict(profile, "GLM-5.4") == "high"
    assert resolve_effort_strict(profile, "GLM-5.4", hard=True) == "high"
    for bad_eff in ("low", "medium", "max", "xhigh"):
        with pytest.raises(RelayError) as exc_eff:
            resolve_effort_strict(profile, "GLM-5.4", requested=bad_eff)
        assert exc_eff.value.code == "unsupported_effort"


def test_effort_downgrade_in_transcript_fails_loudly_without_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_effort": "high",
            "verified_effort": "max",  # simulates silent drift in transcript
            "response": "Done.\nRELAY_STATUS: DONE",
        }
    ])
    with pytest.raises(RelayError) as exc:
        run_task(
            cwd=repo,
            brief="Build small button component",
            task_type="frontend_and_scripts",
            state_dir=tmp_path / "state",
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: adapter,
        )
    assert exc.value.code == "effort_downgraded"
    assert len(adapter.calls) == 1  # never silently fell back


def test_skip_review_forbidden_on_scientific_core_and_security(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    for route in ("scientific_core", "security_and_review"):
        with pytest.raises(RelayError) as exc:
            run_task(
                cwd=repo,
                brief="Check metric",
                task_type=route,
                skip_review=True,
                state_dir=tmp_path / "state",
                quiet=True,
                adapter_factory=lambda: ScriptedQoderAdapter([]),
            )
        assert exc.value.code == "skip_review_forbidden"


def test_readonly_routes_enforce_tool_role_and_zero_diff_gate(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "expect_effort": "high",
            "writes": {"src/app.py": "rogue edit\n"},
            "response": "Explored.\nRELAY_STATUS: DONE",
        }
    ])
    report = run_task(
        cwd=repo,
        brief="Inspect repo",
        task_type="explore_and_spec",
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "GATE_FAILED"
    assert report["touched_files"] == ["src/app.py"]
    assert report["first_pass_ok"] is False


def test_double_fallback_conflict_circuit_breaker(tmp_path: Path):
    """In backend_and_debug: DeepSeek-Flash fails -> GLM succeeds -> Qwen fails -> fallback GLM conflicts -> ESCALATED_FALLBACK_CONFLICT."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "expect_role": "worker", "raise_code": "qoder_timeout"},
        {
            "expect_model": "GLM-5.4",
            "expect_role": "worker",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed add()",
        },
        {"expect_model": "Qwen4-Max", "expect_role": "readonly", "raise_code": "qoder_nonzero_exit"},
        # Must NOT have a 4th call to GLM-5.4!
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add() bug",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "ESCALATED_FALLBACK_CONFLICT"
    assert report["review_status"] == "ESCALATED_FALLBACK_CONFLICT"
    assert report["executor"]["model"] == "GLM-5.4"
    assert report["executor"]["fallback_used"] is True
    assert report["reviewer"] is None
    assert len(adapter.calls) == 3  # GLM-5.4 was NEVER invoked as reviewer
    assert report["touched_files"] == ["src/app.py"]
    assert report["patch_path"] and Path(report["patch_path"]).is_file()
    assert "app.py" in report["diff_stat"]
    assert len(report["fallback_events"]) == 2
    assert "double_fallback_conflict" in report["fallback_events"][1]["reason"]

    stats = load_trial_stats(tmp_path / "trial.jsonl")
    assert stats["total_runs"] == 1
    assert stats["double_fallback_conflicts"] == 1
    assert stats["total_fallback_events"] == 2


def test_frontend_and_scripts_anti_self_review_auto_switches_to_glm(tmp_path: Path):
    """In frontend_and_scripts: DeepSeek-Flash fails -> Qwen4-Max executes -> primary reviewer Qwen4-Max conflicts -> auto-switch to GLM-5.4."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "expect_role": "worker", "raise_code": "qoder_output_truncated"},
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "worker",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Optimized.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: optimized add",
        },
        {
            "expect_model": "GLM-5.4",
            "expect_role": "readonly",
            "response": "Verified.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean optimization",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Optimize add()",
        task_type="frontend_and_scripts",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["executor"]["model"] == "Qwen4-Max"
    assert report["reviewer"]["model"] == "GLM-5.4"
    assert report["reviewer"]["fallback_used"] is True
    assert report["first_pass_ok"] is True
    assert report["fix_rounds"] == 0


def test_guardrail_injection_and_max_one_fix_round_cap(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "expect_role": "worker",
            "session_id": "glm-sess-1",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Implemented.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "response": "## Findings\n- **P1 — Missing seed check**: src/app.py:1\n\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: add seed check",
        },
        {
            "expect_model": "GLM-5.4",
            "expect_role": "worker",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b  # seed ok\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed seed check",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "response": "## Findings\n- **P2 — Still needs test**: src/app.py:1\n\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: still needs test",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Update metric computation",
        task_type="scientific_core",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    # Guardrail injected into both Stage 1 executor and Stage 2 reviewer prompts
    assert "Gold labels" in adapter.calls[0]["prompt"]
    assert "Gold labels" in adapter.calls[1]["prompt"]
    # Fix round resumed the exact same GLM-5.4 session
    assert adapter.calls[2]["resume_session_id"] == "glm-sess-1"
    # Stopped strictly after 1 fix round
    assert report["status"] == "ESCALATED_MAX_FIX_ROUNDS"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["fix_rounds"] == 1
    assert report["first_pass_ok"] is False
    assert any("Still needs test" in f for f in report["findings"])


def test_cli_routes_stats_and_invalid_args_json_contract(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    rc = cli_main(["routes"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["policy"]["default_route"] == "backend_and_debug"
    assert "DeepSeek-Flash" in out["models"]
    assert "Kimi-K3.1-Pro" not in out["models"]
    assert "MiniMax-M4" not in out["models"]

    rc_bad = cli_main(["run", "--bogus-flag"])
    assert rc_bad == 1
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "invalid_args"

    rc_stats = cli_main(["stats", "--trial-log", str(tmp_path / "empty.jsonl")])
    assert rc_stats == 0
    st = json.loads(capsys.readouterr().out)
    assert st["total_runs"] == 0

    state_trial = tmp_path / "trial_metrics.jsonl"
    state_trial.write_text(json.dumps({"run_id": "state-1", "status": "READY_FOR_COORDINATOR"}) + "\n", encoding="utf-8")
    rc_state_stats = cli_main(["stats", "--state-dir", str(tmp_path / "state")])
    assert rc_state_stats == 0
    assert json.loads(capsys.readouterr().out)["total_runs"] == 1


def test_executor_fallback_preserves_cumulative_delta_and_gates_partial_edits(tmp_path: Path):
    """If Stage 1 primary writes files then times out, fallback must gate & export cumulative delta."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "src" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "add extra"], check=True, capture_output=True)

    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_role": "worker",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "raise_code": "qoder_timeout",
        },
        {
            "expect_model": "GLM-5.4",
            "expect_role": "worker",
            "writes": {"src/extra.py": "VALUE = 2\n"},
            "response": "Finished.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: completed fallback edits",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "response": "Verified both files.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: both files look good",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Update app.py and extra.py",
        task_type="backend_and_debug",
        allow_globs=["src/app.py", "src/extra.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert sorted(report["touched_files"]) == ["src/app.py", "src/extra.py"]
    assert "src/app.py" in adapter.calls[2]["prompt"]
    assert "src/extra.py" in adapter.calls[2]["prompt"]
    assert report["patch_path"]
    patch_txt = Path(report["patch_path"]).read_text(encoding="utf-8")
    assert "src/app.py" in patch_txt and "src/extra.py" in patch_txt

    # Partial out-of-allowlist edit from timed-out primary must STILL fail the mechanical gate after fallback.
    repo2 = tmp_path / "repo2"
    _init_repo(repo2)
    adapter2 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_role": "worker",
            "writes": {"src/forbidden.py": "oops = 1\n"},
            "raise_code": "qoder_timeout",
        },
        {
            "expect_model": "GLM-5.4",
            "expect_role": "worker",
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    report2 = run_task(
        cwd=repo2,
        brief="Touch only app.py",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state2",
        trial_log_path=tmp_path / "trial2.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter2,
    )
    assert report2["status"] == "GATE_FAILED"
    assert "src/forbidden.py" in report2["touched_files"]


def test_readonly_dual_audit_returns_changes_requested_without_fix_round(tmp_path: Path):
    """Read-only routes (security_and_review) must never launch a code-edit fix round on CHANGES_REQUESTED."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "expect_role": "readonly",
            "response": "Primary audit found bug in add().\nRELAY_STATUS: DONE\nRELAY_SUMMARY: primary audit done",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "response": "## Findings\n- **P1 — Wrong operator in add()**: src/app.py:2\n\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: fix operator in add()",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Audit src/app.py for bugs",
        task_type="security_and_review",
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 2
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["fix_rounds"] == 0
    assert report["first_pass_ok"] is True
    assert report["audit_delivered"] is True
    assert report["review_pass_first_try"] is False
    assert any("Wrong operator" in f for f in report["findings"])


def test_template_echo_review_verdict_fails_closed():
    from relaypass_qoder.router import _parse_qoder_review

    res = _parse_qoder_review("Format:\nREVIEW_VERDICT: PASS | CHANGES_REQUESTED | BLOCKED\n")
    assert res["verdict"] == "CHANGES_REQUESTED"
    assert res["inferred"] is True
    assert "template" in res["summary"].lower()

    res_ok = _parse_qoder_review("All good.\nREVIEW_VERDICT: **PASS**\nREVIEW_SUMMARY: clean")
    assert res_ok["verdict"] == "PASS"
    assert res_ok["inferred"] is False


def test_zero_turn_transient_502_retries_once_and_enriches_error(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    transient_details = {
        "exit_code": 1,
        "parsed": {"init_count": 0, "num_turns": 0, "credits": 0.0, "subtype": "error_during_execution"},
    }
    err_jsonl = json.dumps({"type": "result", "errors": ["API Error: models.list failed: HTTP 502"]}) + "\n"

    # Case 1: Reviewer recovers on retry without burning fallback.
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_role": "worker",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "stdout_jsonl": err_jsonl,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli exited 1: ",
            "raise_details": transient_details,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_role": "readonly",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: recovered",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state1",
        trial_log_path=tmp_path / "trial1.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["reviewer"]["model"] == "Qwen4-Max"
    assert report["reviewer"]["fallback_used"] is False
    assert report["fallback_events"] == []

    # Case 2: Persistent 502 surfaces JSON errors detail in RelayReport.error.message.
    adapter2 = ScriptedQoderAdapter([
        {"expect_model": "Qwen4-Max", "stdout_jsonl": err_jsonl, "raise_code": "qoder_nonzero_exit", "raise_msg": "qodercli exited 1: ", "raise_details": transient_details},
        {"expect_model": "Qwen4-Max", "stdout_jsonl": err_jsonl, "raise_code": "qoder_nonzero_exit", "raise_msg": "qodercli exited 1: ", "raise_details": transient_details},
        {"expect_model": "DeepSeek-Flash", "stdout_jsonl": err_jsonl, "raise_code": "qoder_nonzero_exit", "raise_msg": "qodercli exited 1: ", "raise_details": transient_details},
        {"expect_model": "DeepSeek-Flash", "stdout_jsonl": err_jsonl, "raise_code": "qoder_nonzero_exit", "raise_msg": "qodercli exited 1: ", "raise_details": transient_details},
    ])
    report2 = run_task(
        cwd=repo,
        brief="Inspect repo",
        task_type="explore_and_spec",
        state_dir=tmp_path / "state2",
        trial_log_path=tmp_path / "trial2.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter2,
    )
    assert report2["status"] == "ESCALATED_EXECUTOR_EXHAUSTED"
    assert "HTTP 502" in report2["error"]["message"]


def test_cli_numeric_bounds_bom_brief_and_no_review_alias(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    _init_repo(repo)
    for bad_args in (
        ["run", "--cwd", str(repo), "--brief", "x", "--timeout", "0"],
        ["run", "--cwd", str(repo), "--brief", "x", "--max-output-tokens", "0"],
        ["run", "--cwd", str(repo), "--brief", "x", "--max-model-request-retries", "-1"],
    ):
        rc = cli_main(bad_args)
        assert rc == 1
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_args"

    # --no-review alias hits the same skip_review_forbidden guard on scientific_core.
    bf = tmp_path / "bom.md"
    bf.write_bytes(b"\xef\xbb\xbfCheck metric\n")
    rc2 = cli_main(["run", "--cwd", str(repo), "--task-type", "scientific_core", "--no-review", "--brief-file", str(bf)])
    assert rc2 == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "skip_review_forbidden"


def test_reviewer_timeout_preserves_executor_budget_and_verify_json_saved(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
            "credits": 12.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": 3.25,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="perf_and_greenfield",
        allow_globs=["src/app.py"],
        verify_cmds=['python -c "print(\'verify ok\')"'],
        reviewer_timeout_override=600,
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["primary_pass_ok"] is True
    assert adapter.calls[0]["timeout"] == 1200
    assert adapter.calls[1]["timeout"] == 600
    assert report["artifacts"]["verify_log"] and Path(report["artifacts"]["verify_log"]).is_file()
    vdata = json.loads(Path(report["artifacts"]["verify_log"]).read_text(encoding="utf-8"))
    assert vdata["passed"] is True


def test_fix_round_stops_on_need_input_blocked_and_recoverable_error(tmp_path: Path):
    for status_tok in ("NEED_INPUT", "BLOCKED"):
        repo = tmp_path / f"repo_{status_tok}"
        _init_repo(repo)
        extra = "RELAY_QUESTION: which spec?" if status_tok == "NEED_INPUT" else "RELAY_REASON: hard gate"
        adapter = ScriptedQoderAdapter([
            {
                "expect_model": "DeepSeek-Flash",
                "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
                "response": "Done.\nRELAY_STATUS: DONE",
            },
            {
                "expect_model": "Qwen4-Max",
                "response": "Need fix.\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: adjust",
            },
            {
                "expect_model": "DeepSeek-Flash",
                "response": f"Paused.\nRELAY_STATUS: {status_tok}\n{extra}",
            },
        ])
        report = run_task(
            cwd=repo,
            brief="Fix add()",
            task_type="backend_and_debug",
            allow_globs=["src/app.py"],
            state_dir=tmp_path / f"state_{status_tok}",
            trial_log_path=tmp_path / f"trial_{status_tok}.jsonl",
            quiet=True,
            adapter_factory=lambda adapter=adapter: adapter,
        )
        assert report["status"] == status_tok
        assert len(adapter.calls) == 3  # no extra reviewer call after NEED_INPUT/BLOCKED

    # Recoverable RelayError during fix round finalizes cleanly instead of crashing uncaught.
    repo_err = tmp_path / "repo_err"
    _init_repo(repo_err)
    tlog = tmp_path / "trial_err.jsonl"
    adapter_err = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "- **P1 — Wrong result**: src/app.py:2\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: bug",
            "credits": 2.5,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "raise_code": "qoder_timeout",
            "raise_msg": "timed out in fix round",
        },
    ])
    report_err = run_task(
        cwd=repo_err,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_err",
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: adapter_err,
    )
    assert report_err["status"] == "ESCALATED_EXECUTOR_EXHAUSTED"
    assert report_err["error"]["code"] == "qoder_timeout"
    assert report_err["review_status"] == "CHANGES_REQUESTED"
    assert report_err["reviewer"]["credits"] == 2.5
    assert report_err["review_summary"] == "bug"
    assert any("Wrong result" in finding for finding in report_err["findings"])
    assert report_err["attempts"][-1]["stage"] == "fix"
    assert Path(report_err["artifacts"]["report_path"]).is_file()
    assert load_trial_stats(tlog)["total_runs"] == 1


def test_explicit_top_tier_effort_deferred_on_incompatible_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    # explore_and_spec primary is Qwen4-Max (supports xhigh), fallback is DeepSeek-Flash (high only).
    ok_adapter = ScriptedQoderAdapter([
        {"expect_model": "Qwen4-Max", "expect_effort": "xhigh", "response": "Explored.\nRELAY_STATUS: DONE"},
    ])
    report = run_task(
        cwd=repo,
        brief="Explore",
        task_type="explore_and_spec",
        effort="xhigh",
        state_dir=tmp_path / "state_ok",
        trial_log_path=tmp_path / "trial_ok.jsonl",
        quiet=True,
        adapter_factory=lambda: ok_adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"

    fb_adapter = ScriptedQoderAdapter([
        {"expect_model": "Qwen4-Max", "expect_effort": "xhigh", "raise_code": "qoder_timeout"},
    ])
    with pytest.raises(RelayError) as exc:
        run_task(
            cwd=repo,
            brief="Explore",
            task_type="explore_and_spec",
            effort="xhigh",
            state_dir=tmp_path / "state_fb",
            trial_log_path=tmp_path / "trial_fb.jsonl",
            quiet=True,
            adapter_factory=lambda: fb_adapter,
        )
    assert exc.value.code == "unsupported_effort"
    assert "--hard" in exc.value.message


def test_duplicate_run_id_rejected_worktree_cleaned_and_job_json_revertable(tmp_path: Path):
    from relaypass.runner import revert_job
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    rep = run_task(
        cwd=repo,
        brief="Fix add()",
        run_id="fixed-run-1",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert rep["status"] == "READY_FOR_COORDINATOR"
    with pytest.raises(RelayError) as exc_dup:
        run_task(
            cwd=repo,
            brief="Duplicate",
            run_id="fixed-run-1",
            state_dir=state,
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert exc_dup.value.code == "job_exists"

    # job.json lets neutral relaypass revert_job roll back touched files cleanly.
    reverted = revert_job(JobStore(state), job_id="fixed-run-1", reason="test rollback")
    assert reverted["state"] == "reverted"
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"

    # Unfinalized worktree is removed on non-recoverable exception (effort_downgraded).
    wt_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "verified_effort": "low",
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    with pytest.raises(RelayError) as exc_wt:
        run_task(
            cwd=repo,
            brief="Worktree fail",
            run_id="wt-fail-1",
            use_worktree=True,
            state_dir=state,
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: wt_adapter,
        )
    assert exc_wt.value.code == "effort_downgraded"
    assert not (state / "worktrees" / "wt-fail-1").exists()
    wt_job = JobStore(state).load_job("wt-fail-1")
    assert wt_job["state"] == "error"
    assert wt_job["touched_files"] == ["src/app.py"]
    assert wt_job["patch_path"] and Path(wt_job["patch_path"]).is_file()
    assert "return a * b" in Path(wt_job["patch_path"]).read_text(encoding="utf-8")
    wt_metric = json.loads((tmp_path / "trial.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert wt_metric["status"] == "ERROR"
    assert wt_metric["error"]["code"] == "effort_downgraded"
    assert wt_metric["attempts"][-1]["error_code"] == "effort_downgraded"
    assert wt_metric["total_credits"] == 1.0


def test_fallback_handoff_stage2_baseline_deny_prompts_and_telemetry(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    tlog = tmp_path / "trial.jsonl"
    # Seed one legacy v0.1.0 record without primary_pass_ok/total_credits/version.
    tlog.write_text(
        json.dumps({
            "timestamp": "2026-12-06T00:00:00+00:00",
            "run_id": "legacy-1",
            "task_type": "backend_and_debug",
            "status": "READY_FOR_COORDINATOR",
            "review_status": "PASS",
            "first_pass_ok": True,
            "fix_rounds": 0,
            "wall_clock_ms": 1000,
            "fallback_events": [{"stage": "executor", "reason": "qoder_timeout"}],
        }) + "\n",
        encoding="utf-8",
    )

    # Stage 1 primary writes partial edit and times out -> fallback prompt includes handoff note.
    # Stage 2 primary writes rogue file and times out -> Stage 2 fallback catches it via hoisted before_stage2.
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "raise_code": "qoder_timeout",
        },
        {
            "expect_model": "GLM-5.4",
            "response": "Finished.\nRELAY_STATUS: DONE",
            "credits": 10.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "writes": {"rogue_rev.txt": "bad\n"},
            "raise_code": "qoder_timeout",
        },
    ])
    # For backend_and_debug, DeepSeek-Flash->GLM then Qwen fails -> double_fallback_conflict before 4th call;
    # test hoisted Stage 2 baseline directly on perf_and_greenfield (GLM -> Qwen reviewer writes & times out -> DeepSeek-Flash catches it).
    rep1 = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        deny_globs=["secrets/**"],
        state_dir=tmp_path / "s1",
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert "[Fallback Handoff Note]" in adapter.calls[1]["prompt"]
    assert "src/app.py" in adapter.calls[1]["prompt"]
    assert "secrets/**" in adapter.calls[2]["prompt"]
    assert rep1["primary_pass_ok"] is False
    assert rep1["status"] == "GATE_FAILED"
    assert "rogue_rev.txt" in rep1["touched_files"]
    assert any("rogue_rev.txt" in finding for finding in rep1["findings"])

    repo2 = tmp_path / "repo2"
    _init_repo(repo2)
    adapter2 = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 8.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "writes": {"rogue_rev.txt": "bad\n"},
            "raise_code": "qoder_timeout",
        },
        {
            "expect_model": "DeepSeek-Flash",
            "response": "Clean.\nREVIEW_VERDICT: PASS",
            "credits": 2.0,
        },
    ])
    rep2 = run_task(
        cwd=repo2,
        brief="Optimize add()",
        task_type="perf_and_greenfield",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "s2",
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: adapter2,
    )
    assert rep2["status"] == "GATE_FAILED"
    assert "rogue_rev.txt" in rep2["touched_files"]

    # Read-only route includes deny_globs and sets first_pass_ok=False when verdict is inferred.
    repo3 = tmp_path / "repo3"
    _init_repo(repo3)
    adapter3 = ScriptedQoderAdapter([
        {"expect_model": "GLM-5.4", "response": "Audit done.\nRELAY_STATUS: DONE", "credits": 5.0},
        {"expect_model": "Qwen4-Max", "response": "No verdict trailer here.", "credits": 1.5},
        # One-turn clarification also omits a valid trailer; the fail-closed inferred verdict must persist.
        {"expect_model": "Qwen4-Max", "response": "Still no verdict trailer.", "credits": 0.5},
    ])
    rep3 = run_task(
        cwd=repo3,
        brief="Security audit",
        task_type="security_and_review",
        deny_globs=["secrets/**"],
        state_dir=tmp_path / "s3",
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: adapter3,
    )
    assert "secrets/**" in adapter3.calls[0]["prompt"]
    assert "secrets/**" in adapter3.calls[1]["prompt"]
    assert rep3["status"] == "READY_FOR_COORDINATOR"
    assert rep3["inferred_verdict"] is True
    assert rep3["first_pass_ok"] is False
    assert rep3["primary_pass_ok"] is False

    stats = load_trial_stats(tlog)
    assert stats["total_runs"] == 4
    assert stats["first_pass_ok_count"] == 1  # legacy-1 only
    assert stats["primary_pass_ok_count"] == 0  # legacy-1 had a fallback
    assert stats["total_credits"] == 27.0
    assert stats["fallbacks_by_reason"]["qoder_timeout"] == 3
    assert stats["runs_by_version"]["legacy"] == 1


def test_enrich_qoder_error_ignores_non_dict_jsonl_and_uses_parsed_errors(tmp_path: Path):
    from relaypass_qoder.router import _enrich_qoder_error

    rdir = tmp_path / "r1"
    rdir.mkdir()
    (rdir / "stdout.jsonl").write_text(
        json.dumps({"type": "result", "errors": ["upstream HTTP 502"]}) + "\n[1, 2, 3]\n\"str\"\n42\n{malformed-json\n",
        encoding="utf-8",
    )
    exc = RelayError("qoder_nonzero_exit", "qodercli exited 1:")
    out = _enrich_qoder_error(exc, rdir)
    assert "upstream HTTP 502" in out.message

    exc_parsed = RelayError(
        "qoder_result_invalid",
        "bad result",
        details={"parsed": {"errors": ["from parsed"]}},
    )
    assert "from parsed" in _enrich_qoder_error(exc_parsed, tmp_path / "missing").message


def test_unfinalized_error_records_partial_edits_and_telemetry_failure_preserves_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass.runner import revert_job
    from relaypass.store import JobStore

    import relaypass_qoder.router as rq_router

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "verified_effort": "low",  # triggers non-recoverable effort_downgraded after writing
            "response": "Done.\nRELAY_STATUS: DONE",
        }
    ])
    with pytest.raises(RelayError) as exc:
        run_task(
            cwd=repo,
            brief="Modify app.py",
            run_id="err-partial-1",
            state_dir=state,
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: adapter,
        )
    assert exc.value.code == "effort_downgraded"
    saved = JobStore(state).load_job("err-partial-1")
    assert saved["state"] == "error"
    assert saved["touched_files"] == ["src/app.py"]
    assert saved["patch_path"] and Path(saved["patch_path"]).is_file()
    reverted = revert_job(JobStore(state), job_id="err-partial-1", reason="undo partial")
    assert reverted["state"] == "reverted"
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"

    # Telemetry append failure after job.json + relay_report.json write must NOT mark job error or drop worktree.
    monkeypatch.setattr(rq_router, "_append_trial_metric", lambda *a, **kw: (_ for _ in ()).throw(OSError("lock denied")))
    ok_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    rep = run_task(
        cwd=repo,
        brief="Fix in worktree",
        run_id="wt-metric-fail",
        use_worktree=True,
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: ok_adapter,
    )
    assert rep["status"] == "READY_FOR_COORDINATOR"
    assert JobStore(state).load_job("wt-metric-fail")["state"] == "ready_for_final_review"
    assert (state / "worktrees" / "wt-metric-fail").is_dir()
    revert_job(JobStore(state), job_id="wt-metric-fail", reason="cleanup")


def test_reviewer_accumulation_and_failed_candidate_credits(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    tlog = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "raise_code": "qoder_nonzero_exit",
            "raise_details": {"parsed": {"credits": 4.5}},
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 6.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Needs fix.\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: tweak",
            "credits": 2.0,
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b  # ok\n"},
            "response": "Tweaked.\nRELAY_STATUS: DONE",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 1.5,
        },
    ])
    rep = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert rep["status"] == "READY_FOR_COORDINATOR"
    assert rep["executor"]["credits"] == 9.0
    assert rep["reviewer"]["credits"] == 3.5
    assert rep["reviewer"]["duration_ms"] == 200
    assert rep["failed_credits"] == 4.5
    assert load_trial_stats(tlog)["total_credits"] == 17.0
    assert len(rep["attempts"]) == 5
    assert rep["attempts"][0]["outcome"] == "error"
    assert rep["attempts"][0]["reported_credits"] == 4.5
    assert rep["attempts"][0]["delta_credits"] == 4.5
    assert rep["failed_duration_ms"] >= 0


def test_exhausted_executor_and_reviewer_paths_convert_dirty_gates(tmp_path: Path):
    repo_exec = tmp_path / "repo_exec"
    _init_repo(repo_exec)
    exec_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/rogue.py": "bad = True\n"},
            "raise_code": "qoder_timeout",
        },
        {"expect_model": "GLM-5.4", "raise_code": "qoder_timeout"},
    ])
    exec_report = run_task(
        cwd=repo_exec,
        brief="Fix only app.py",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_exec",
        trial_log_path=tmp_path / "trial_exec.jsonl",
        quiet=True,
        adapter_factory=lambda: exec_adapter,
    )
    assert exec_report["status"] == "GATE_FAILED"
    assert exec_report["error"]["code"] == "gate_failed"
    assert "src/rogue.py" in exec_report["touched_files"]
    assert any("outside --allow" in finding for finding in exec_report["findings"])

    repo_rev = tmp_path / "repo_rev"
    _init_repo(repo_rev)
    rev_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "writes": {"rogue_rev.txt": "bad\n"},
            "raise_code": "qoder_timeout",
        },
        {"expect_model": "GLM-5.4", "raise_code": "qoder_timeout"},
    ])
    rev_report = run_task(
        cwd=repo_rev,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_rev",
        trial_log_path=tmp_path / "trial_rev.jsonl",
        quiet=True,
        adapter_factory=lambda: rev_adapter,
    )
    assert rev_report["status"] == "GATE_FAILED"
    assert rev_report["error"]["code"] == "gate_failed"
    assert "rogue_rev.txt" in rev_report["touched_files"]
    assert any("Read-only" in finding for finding in rev_report["findings"])


def test_resume_credit_delta_and_stateful_rereview_with_full_findings(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    long_defect = "missing sibling guard " + ("x" * 6200) + " END_MARKER"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-cumulative",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 10.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": (
                f"- **P1 — {long_defect}**: src/app.py:2\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: sweep every guard"
            ),
            "credits": 2.0,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "response": "Fixed all sites.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: sibling guards fixed",
            "credits": 12.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "- **P3 — Optional comment**: src/app.py:1\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: resolved",
            "credits": 1.5,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["executor"]["credits"] == 12.5
    assert report["reviewer"]["credits"] == 3.5
    assert [a["delta_credits"] for a in report["attempts"]] == [10.0, 2.0, 2.5, 1.5]
    assert report["attempts"][2]["reported_credits"] == 12.5
    assert long_defect in adapter.calls[2]["prompt"]
    assert "sweep all matching sibling sites" in adapter.calls[2]["prompt"]
    assert "Prior Review & Fix Context" not in adapter.calls[1]["prompt"]
    assert "Prior Review & Fix Context" in adapter.calls[3]["prompt"]
    assert long_defect in adapter.calls[3]["prompt"]
    assert "sibling guards fixed" in adapter.calls[3]["prompt"]


def test_trial_stats_breakdowns_exclude_legacy_null_credits(tmp_path: Path):
    path = tmp_path / "trial.jsonl"
    rows = [
        {
            "run_id": "legacy",
            "task_type": "backend_and_debug",
            "status": "READY_FOR_COORDINATOR",
            "review_status": "PASS",
            "first_pass_ok": True,
            "fix_rounds": 0,
            "fallback_events": [],
            "wall_clock_ms": 100,
            "total_credits": None,
        },
        {
            "version": "0.3.0",
            "run_id": "write",
            "task_type": "backend_and_debug",
            "status": "READY_FOR_COORDINATOR",
            "review_status": "PASS",
            "first_pass_ok": True,
            "primary_pass_ok": True,
            "fix_rounds": 0,
            "fallback_events": [],
            "wall_clock_ms": 300,
            "total_credits": 10.0,
        },
        {
            "version": "0.3.0",
            "run_id": "audit",
            "task_type": "security_and_review",
            "status": "READY_FOR_COORDINATOR",
            "review_status": "CHANGES_REQUESTED",
            "first_pass_ok": True,
            "primary_pass_ok": True,
            "fix_rounds": 0,
            "fallback_events": [],
            "wall_clock_ms": 500,
            "total_credits": 20.0,
        },
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    stats = load_trial_stats(path)
    assert stats["total_runs"] == 3
    assert stats["credits_coverage"] == 2
    assert stats["total_credits"] == 30.0
    assert stats["avg_credits"] == 15.0
    assert stats["strict_pass_primary_count"] == 2
    assert stats["strict_pass_primary_rate"] == round(2 / 3, 4)
    assert stats["by_version"]["0.3.0"]["runs"] == 2
    assert stats["by_version"]["0.3.0"]["credits_coverage"] == 2
    assert stats["by_version"]["0.3.0"]["avg_credits"] == 15.0
    assert stats["by_version"]["legacy"]["avg_credits"] is None
    assert stats["by_route"]["backend_and_debug"]["strict_pass_primary_count"] == 2
    assert stats["by_route"]["security_and_review"]["strict_pass_primary_count"] == 0
    assert stats["by_route"]["security_and_review"]["ready_count"] == 1
    assert stats["by_route"]["backend_and_debug"]["status_counts"] == {"READY_FOR_COORDINATOR": 2}


def test_model_timeout_does_not_shrink_verify_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import relaypass_qoder.router as rq_router

    repo = tmp_path / "repo"
    _init_repo(repo)
    seen_timeouts: list[int] = []
    real_verify = rq_router.run_verify_commands

    def recording_verify(cwd: Path, commands: list[str], *, timeout: int):
        seen_timeouts.append(timeout)
        return real_verify(cwd, commands, timeout=timeout)

    monkeypatch.setattr(rq_router, "run_verify_commands", recording_verify)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS"},
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        verify_cmds=['python -c "print(\'ok\')"'],
        timeout_override=30,
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert seen_timeouts == [300]
    assert adapter.calls[0]["timeout"] == 30


def test_verify_cmd_rejected_on_readonly_route_before_any_model_call(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([])
    with pytest.raises(RelayError) as exc:
        run_task(
            cwd=repo,
            brief="Audit src/app.py",
            task_type="security_and_review",
            verify_cmds=["python -m pytest"],
            state_dir=tmp_path / "state",
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: adapter,
        )
    assert exc.value.code == "conflicting_args"
    assert "security_and_review" in exc.value.message
    assert adapter.calls == []


def test_missing_executor_session_id_reports_fix_unavailable(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "no_session_id": True},
        {
            "expect_model": "Qwen4-Max",
            "response": "- **P1 — Wrong operator**: src/app.py:2\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: fix add()",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 2
    assert report["status"] == "ESCALATED_MAX_FIX_ROUNDS"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["fix_rounds"] == 0
    assert report["error"]["code"] == "fix_unavailable"
    assert "native_session_id is unavailable" in report["error"]["message"]
    assert any("Wrong operator" in f for f in report["findings"])
    assert report["reviewer"]["model"] == "Qwen4-Max"


def test_v150_job_schema_stats_report_and_phase_events(tmp_path: Path):
    from relaypass.report import generate_job_report
    from relaypass.schemas import get_schema, validate_against_schema
    from relaypass.stats import collect_stats
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    events: list[dict] = []
    adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "edit": ("src/app.py", "def add(a, b):\n    return a - b\n"), "credits": 10.0},
        {
            "expect_model": "Qwen4-Max",
            "response": "- **P1 — Still subtracts**: src/app.py:2\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: fix operator",
            "credits": 4.0,
        },
        {"expect_model": "DeepSeek-Flash", "edit": ("src/app.py", "def add(a, b):\n    return a + b\n"), "credits": 15.0},
        {"expect_model": "Qwen4-Max", "response": "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: verified", "credits": 3.0},
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        verify_cmds=['python -c "print(\'ok\')"'],
        state_dir=state_dir,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["fix_rounds"] == 1

    # 1. Phase events streamed and persisted to events.jsonl
    names = [e["event"] for e in events]
    assert names == [
        "worker_started",
        "gate_checked",
        "verify_started",
        "verify_completed",
        "gate_checked",
        "review_started",
        "gate_checked",
        "review_completed",
        "fix_round_started",
        "worker_started",
        "gate_checked",
        "verify_started",
        "verify_completed",
        "gate_checked",
        "review_started",
        "gate_checked",
        "review_completed",
        "completed",
    ]
    verify_gates = [e for e in events if e["event"] == "gate_checked" and e.get("stage") == "verify"]
    assert len(verify_gates) == 2 and all(e["passed"] is True for e in verify_gates)
    events_log = Path(report["artifacts"]["events_log"])
    assert events_log.is_file()
    persisted_events = [json.loads(ln) for ln in events_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [e["event"] for e in persisted_events] == names

    # 2. Persisted job.json validates against relaypass v1.5.0 job schema & powers stats/report
    store = JobStore(state_dir)
    job = store.load_job(report["run_id"])
    assert validate_against_schema(job, get_schema("job")) == []
    assert len(job["rounds"]) == 4
    assert [r["kind"] for r in job["rounds"]] == ["start", "review", "reply", "review"]
    assert job["last_verify"]["passed"] is True
    assert job["last_review"]["verdict"] == "PASS"
    # Credits must be deduplicated across resumed session (10 + 4 + (15-10) + 3 = 22)
    assert job["credits_summary"]["total_credits"] == pytest.approx(22.0)

    stats = collect_stats(store, backend="qoder")
    assert stats["summary"]["total_jobs"] == 1
    assert stats["summary"]["total_rounds"] == 4
    assert stats["summary"]["total_credits"] == pytest.approx(22.0)

    rendered = generate_job_report(store, report["run_id"], fmt="markdown")
    assert "DeepSeek-Flash" in rendered["content"]
    assert "Qwen4-Max" in rendered["content"]


def test_cli_stream_events_and_store_stats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "edit": ("src/app.py", "def add(a, b):\n    return a + b\n"), "credits": 8.0},
        {"expect_model": "Qwen4-Max", "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean", "credits": 2.5},
    ])
    monkeypatch.setattr("relaypass_qoder.router.QoderAdapter", lambda: adapter)

    rc = cli_main([
        "run",
        "--cwd", str(repo),
        "--task-type", "backend_and_debug",
        "--allow", "src/app.py",
        "--brief", "Fix add()",
        "--state-dir", str(state_dir),
        "--trial-log", str(trial_log),
        "--stream-events",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    out_obj = json.loads(captured.out)
    assert out_obj["status"] == "READY_FOR_COORDINATOR"
    stderr_lines = [ln for ln in captured.err.splitlines() if ln.strip()]
    assert stderr_lines, "expected NDJSON events on stderr"
    parsed_events = [json.loads(ln) for ln in stderr_lines]
    assert all(not ln.startswith("[relaypass-qoder]") for ln in stderr_lines)
    assert parsed_events[0]["event"] == "worker_started"
    assert parsed_events[-1]["event"] == "completed"

    # stats --include-store --days 7 keeps default trial keys and adds store_telemetry
    rc_stats = cli_main([
        "stats",
        "--state-dir", str(state_dir),
        "--trial-log", str(trial_log),
        "--include-store",
        "--days", "7",
    ])
    assert rc_stats == 0
    stats_out = json.loads(capsys.readouterr().out)
    assert stats_out["total_runs"] == 1
    assert stats_out["store_telemetry"]["summary"]["total_jobs"] == 1
    assert stats_out["store_telemetry"]["summary"]["total_credits"] == pytest.approx(10.5)

    # stats --store-format markdown --raw emits pure markdown without JSON wrapper
    rc_md = cli_main([
        "stats",
        "--state-dir", str(state_dir),
        "--store-format", "markdown",
        "--raw",
    ])
    assert rc_md == 0
    md_out = capsys.readouterr().out
    assert "Relaypass" in md_out or "Jobs" in md_out
    assert "qoder" in md_out


# ---------------------------------------------------------------------------
# v0.6.0 Rework & Non-Delivery Efficiency Pack
# ---------------------------------------------------------------------------


def test_blocking_findings_and_fix_feedback_strip_p3_advisories():
    findings = [
        "- **P0 — Data loss on retry**: src/app.py:10",
        "- P1 — Missing authorization: src/app.py:22",
        "* **P2 — Race window**: src/app.py:31",
        "- **P3 — Naming nit**: src/app.py:3",
        "- BLOCKER — Build broken",
        "- HIGH — Unsafe handler",
        "- MEDIUM — Inconsistent errors",
        "- plain advisory without severity",
    ]
    expected = [findings[0], findings[1], findings[2], findings[4], findings[5], findings[6]]
    assert _blocking_findings(findings) == expected

    parsed = _parse_qoder_review(
        "\n".join([*findings, "REVIEW_VERDICT: CHANGES_REQUESTED", "REVIEW_SUMMARY: mixed severities"])
    )
    assert parsed["verdict"] == "CHANGES_REQUESTED"
    assert parsed["contradictory_pass"] is False
    assert parsed["blocking_findings"] == expected
    assert parsed["findings"][3] == findings[3]

    p3_only = _parse_qoder_review(
        "- **P3 — Naming nit**: src/app.py:3\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean"
    )
    assert p3_only["verdict"] == "PASS"
    assert p3_only["contradictory_pass"] is False
    assert p3_only["blocking_findings"] == []
    assert p3_only["findings"] == ["- **P3 — Naming nit**: src/app.py:3"]

    rev = RoundResult(
        backend="qoder",
        model="Qwen4-Max",
        effort="high",
        role="readonly",
        native_session_id="rev-fix",
        response_text="\n".join(findings) + "\nREVIEW_VERDICT: CHANGES_REQUESTED",
        exit_code=0,
        duration_ms=100,
        credits=1.0,
        verified_effort="high",
        warnings=[],
    )
    feedback = _build_fix_feedback(rev, parsed, "Qwen4-Max")
    assert "Data loss on retry" in feedback
    assert "Missing authorization" in feedback
    assert "Race window" in feedback
    assert "Naming nit" not in feedback
    assert "plain advisory" not in feedback
    assert (
        "Fix ONLY the blocking P0/P1/P2 defects above; do NOT spend turns refactoring or addressing "
        "non-blocking P3 advisory suggestions." in feedback
    )


def _warm_rereview_steps(review_step: dict[str, Any], final_step: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-warm",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented add",
            "credits": 10.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-warm",
            "response": (
                "- **P1 — Multiplies instead of adds**: src/app.py:2\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: use +"
            ),
            "credits": 2.0,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: switched operator to addition",
            "credits": 12.5,
        },
        review_step,
        final_step,
    ]


def test_stage2_warm_rereview_resumes_and_sends_incremental_fix_diff(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    events: list[dict] = []
    adapter = ScriptedQoderAdapter(
        _warm_rereview_steps(
            {
                "expect_model": "Qwen4-Max",
                "response": "Resolved.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: prior finding resolved",
                "credits": 3.5,
            },
            {},
        )[:-1]
    )
    report = run_task(
        cwd=repo,
        brief="Implement add() correctly",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert len(adapter.calls) == 4
    assert adapter.calls[1]["resume_session_id"] is None
    assert adapter.calls[3]["resume_session_id"] == "rev-warm"
    assert adapter.calls[3]["role"] == "readonly"
    warm_prompt = adapter.calls[3]["prompt"]
    assert "## Prior Review & Fix Context (Warm Re-Review)" in warm_prompt
    assert "Prior Blocking Findings Checklist" in warm_prompt
    assert "Multiplies instead of adds" in warm_prompt
    assert "switched operator to addition" in warm_prompt
    assert "### Incremental Fix Diff (changes made during this fix round only)" in warm_prompt
    assert "-    return a * b" in warm_prompt
    assert "+    return a + b" in warm_prompt
    assert "## Strict Anti-Goalpost-Shifting Rule" in warm_prompt
    assert report["reviewer"]["credits"] == pytest.approx(3.5)
    review_events = [e for e in events if e["event"] == "review_started"]
    assert [e["resuming"] for e in review_events] == [False, True]


def test_stage2_warm_rereview_degrades_to_cold_on_session_mismatch(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    events: list[dict] = []
    adapter = ScriptedQoderAdapter(
        _warm_rereview_steps(
            {"expect_model": "Qwen4-Max", "raise_code": "qoder_session_mismatch"},
            {
                "expect_model": "Qwen4-Max",
                "response": "Resolved.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: cold retry resolved",
                "credits": 1.5,
            },
        )
    )
    report = run_task(
        cwd=repo,
        brief="Implement add() correctly",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert len(adapter.calls) == 5
    assert adapter.calls[3]["resume_session_id"] == "rev-warm"
    assert adapter.calls[4]["resume_session_id"] is None
    assert report["fallback_events"] == []
    assert report["reviewer"]["fallback_used"] is False
    review_events = [e for e in events if e["event"] == "review_started"]
    assert [e["resuming"] for e in review_events] == [False, True, False]


def test_stage1_prompt_injects_verify_cmds_and_fix_restates_scope(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    verify_cmd = "python -c \"print('ok')\""
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-verify",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": (
                "- **P1 — Multiplies instead of adds**: src/app.py:2\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: use +"
            ),
            "credits": 1.0,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
            "credits": 4.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Resolved.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: resolved",
            "credits": 1.5,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Implement add() correctly",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        deny_globs=["secrets/**"],
        verify_cmds=[verify_cmd],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    stage1_prompt = adapter.calls[0]["prompt"]
    assert "## Local Verification Commands (Run Before Finishing)" in stage1_prompt
    assert verify_cmd in stage1_prompt
    fix_prompt = adapter.calls[2]["prompt"]
    assert "Restated scope rules (unchanged from Stage 1):" in fix_prompt
    assert "Allowed file modifications (globs): src/app.py" in fix_prompt
    assert "Forbidden paths (NEVER read/modify): secrets/**" in fix_prompt
    assert "Local verification commands (must pass before finishing)" in fix_prompt
    assert verify_cmd in fix_prompt


def test_gate_failure_exposes_in_scope_and_out_of_scope_files(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {
                "src/app.py": "def add(a, b):\n    return a + b\n",
                "src/rogue.py": "ROGUE = True\n",
            },
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        deny_globs=["secrets/**"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "GATE_FAILED"
    error = report["error"]
    assert error["code"] == "gate_failed"
    assert error["gate_details"]["in_scope_files"] == ["src/app.py"]
    assert error["gate_details"]["out_of_scope_files"] == ["src/rogue.py"]


def test_inferred_verdict_clarification_resolves_pass(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    events: list[dict] = []
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-clar",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented addition",
            "credits": 5.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-clar",
            "response": "Review complete, no trailer emitted.",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clarification resolved",
            "credits": 3.5,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["inferred_verdict"] is False
    assert adapter.calls[2]["resume_session_id"] == "rev-clar"
    assert adapter.calls[2]["role"] == "readonly"
    assert "omitted a valid final trailer" in adapter.calls[2]["prompt"]
    assert report["reviewer"]["credits"] == pytest.approx(3.5)
    completed = [e for e in events if e["event"] == "review_completed"]
    assert completed[-1]["clarification"] is True
    assert completed[-1]["verdict"] == "PASS"
    job = JobStore(state_dir).load_job(report["run_id"])
    assert [r["kind"] for r in job["rounds"]] == ["start", "review", "review_clarify"]
    assert job["last_review"]["verdict"] == "PASS"


def test_inferred_verdict_clarification_cannot_override_blocking_findings(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    events: list[dict] = []
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "session_id": "glm-audit",
            "response": "Audit complete.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: audited auth",
            "credits": 4.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-sec",
            "response": "- **P1 — Hardcoded credential**: src/app.py:1\nAudit narrative without trailer.",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: everything fine",
            "credits": 3.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Security audit",
        task_type="security_and_review",
        state_dir=state_dir,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["inferred_verdict"] is True
    assert any("Hardcoded credential" in f for f in report["findings"])
    assert adapter.calls[2]["resume_session_id"] == "rev-sec"
    completed = [e for e in events if e["event"] == "review_completed"]
    assert completed[-1]["clarification"] is True
    assert completed[-1]["verdict"] == "CHANGES_REQUESTED"
    job = JobStore(state_dir).load_job(report["run_id"])
    assert [r["kind"] for r in job["rounds"]] == ["start", "review", "review_clarify"]
    assert job["last_review"]["verdict"] == "CHANGES_REQUESTED"
    assert "Contradictory PASS" in job["last_review"]["summary"]


def test_inferred_verdict_clarification_recoverable_failure_keeps_fail_closed(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "session_id": "glm-audit-2",
            "response": "Audit complete.\nRELAY_STATUS: DONE",
            "credits": 4.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-sec-2",
            "response": "- **P1 — Hardcoded credential**: src/app.py:1\nAudit narrative without trailer.",
            "credits": 2.0,
        },
        {"expect_model": "Qwen4-Max", "raise_code": "qoder_timeout"},
    ])
    report = run_task(
        cwd=repo,
        brief="Security audit",
        task_type="security_and_review",
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["inferred_verdict"] is True
    assert report["error"] is None
    assert report["fallback_events"] == []
    assert report["reviewer"]["fallback_used"] is False
    assert len(adapter.calls) == 3
    assert any("Hardcoded credential" in f for f in report["findings"])


def test_reply_task_resumes_need_input_and_dedups_session_credits(tmp_path: Path):
    from relaypass.schemas import get_schema, validate_against_schema
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-reply-1",
            "response": "Need clarification.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: plus or minus?",
            "credits": 10.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"
    job_before = JobStore(state_dir).load_job(initial["run_id"])
    assert job_before["task_type"] == "backend_and_debug"
    assert job_before["route_skip_review"] is False

    events: list[dict] = []
    second = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented addition",
            "credits": 13.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Looks good.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: verified",
            "credits": 2.0,
        },
    ])
    report = reply_task(
        run_id=initial["run_id"],
        message="Use addition, not subtraction.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: second,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert second.calls[0]["resume_session_id"] == "ds-reply-1"
    assert "## Coordinator Reply" in second.calls[0]["prompt"]
    assert "Use addition, not subtraction." in second.calls[0]["prompt"]
    assert report["executor"]["credits"] == pytest.approx(3.0)
    assert report["attempts"][0]["reported_credits"] == pytest.approx(13.0)
    assert report["attempts"][0]["delta_credits"] == pytest.approx(3.0)

    job = JobStore(state_dir).load_job(initial["run_id"])
    assert validate_against_schema(job, get_schema("job")) == []
    assert job["state"] == "ready_for_final_review"
    assert job["native_session_id"] == "ds-reply-1"
    assert [r["kind"] for r in job["rounds"]] == ["start", "reply", "review"]
    assert [r["round_index"] for r in job["rounds"]] == [1, 2, 3]
    assert (state_dir / "jobs" / initial["run_id"] / "rounds" / "round_01" / "response.md").is_file()
    assert (state_dir / "jobs" / initial["run_id"] / "rounds" / "round_02" / "response.md").is_file()
    assert (state_dir / "jobs" / initial["run_id"] / "rounds" / "round_03" / "response.md").is_file()
    assert job["task_type"] == "backend_and_debug"
    assert job["route_skip_review"] is False
    started = [e for e in events if e["event"] == "worker_started"]
    assert [e["resuming"] for e in started] == [True]
    assert events[-1]["event"] == "completed"
    assert events[-1]["operation"] == "reply"


def test_reply_task_rejects_gate_failed_terminal_and_session_gaps(tmp_path: Path):
    from relaypass.runner import revert_job
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"

    gate_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/rogue.py": "bad\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
    ])
    gate_report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: gate_adapter,
    )
    assert gate_report["status"] == "GATE_FAILED"
    with pytest.raises(RelayError) as gate_exc:
        reply_task(
            run_id=gate_report["run_id"],
            message="fix it",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert gate_exc.value.code == "job_gate_failed"

    no_sid_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "no_session_id": True,
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 2.0,
        },
    ])
    no_sid_report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: no_sid_adapter,
    )
    assert no_sid_report["status"] == "NEED_INPUT"
    with pytest.raises(RelayError) as sid_exc:
        reply_task(
            run_id=no_sid_report["run_id"],
            message="answer",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert sid_exc.value.code == "session_unavailable"

    with pytest.raises(RelayError) as empty_exc:
        reply_task(
            run_id=no_sid_report["run_id"],
            message="   ",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert empty_exc.value.code == "empty_message"

    with pytest.raises(RelayError) as missing_exc:
        reply_task(
            run_id="qoder-does-not-exist",
            message="hello",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert missing_exc.value.code == "job_not_found"

    term_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-term",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 2.0,
        },
    ])
    term_report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: term_adapter,
    )
    assert term_report["status"] == "NEED_INPUT"
    revert_job(JobStore(state_dir), job_id=term_report["run_id"], reason="test")
    with pytest.raises(RelayError) as term_exc:
        reply_task(
            run_id=term_report["run_id"],
            message="continue",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert term_exc.value.code == "job_terminal"


def test_cli_reply_resumes_need_input_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-cli-reply",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 1.0,
        },
    ])
    monkeypatch.setattr("relaypass_qoder.router.QoderAdapter", lambda: first)
    rc_run = cli_main([
        "run",
        "--cwd", str(repo),
        "--task-type", "backend_and_debug",
        "--allow", "src/app.py",
        "--brief", "Implement add()",
        "--state-dir", str(state_dir),
        "--trial-log", str(trial_log),
        "--no-auto-prune",
    ])
    assert rc_run == 2
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["status"] == "NEED_INPUT"

    second = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 4.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 1.0,
        },
    ])
    monkeypatch.setattr("relaypass_qoder.router.QoderAdapter", lambda: second)
    rc_reply = cli_main([
        "reply", run_out["run_id"],
        "--message", "Use addition.",
        "--state-dir", str(state_dir),
        "--trial-log", str(trial_log),
        "--no-auto-prune",
        "--stream-events",
    ])
    assert rc_reply == 0
    captured = capsys.readouterr()
    reply_out = json.loads(captured.out)
    assert reply_out["status"] == "READY_FOR_COORDINATOR"
    reply_events = [json.loads(ln) for ln in captured.err.splitlines() if ln.strip()]
    assert reply_events[-1]["event"] == "completed"
    assert reply_events[-1]["operation"] == "reply"
    assert second.calls[0]["resume_session_id"] == "ds-cli-reply"


def test_reply_keeps_worktree_and_reports_worktree_paths(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-wt-reply",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 1.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        use_worktree=True,
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"
    assert initial["worktree_path"]
    worktree_path = Path(initial["worktree_path"])

    second = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 1.0,
        },
    ])
    report = reply_task(
        run_id=initial["run_id"],
        message="Use addition.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: second,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["cwd"] == str(worktree_path)
    assert report["worktree_path"] == str(worktree_path)
    assert report["source_cwd"] == str(repo.resolve())
    assert worktree_path.is_dir()


def test_max_concurrent_policy_and_env_override(monkeypatch: pytest.MonkeyPatch):
    profile = load_profile()
    assert profile.policy.max_concurrent == 6
    monkeypatch.delenv("RELAYPASS_QODER_MAX_CONCURRENT", raising=False)
    assert resolve_max_concurrent(profile) == 6

    monkeypatch.setenv("RELAYPASS_QODER_MAX_CONCURRENT", "8")
    assert resolve_max_concurrent(profile) == 8

    monkeypatch.setenv("RELAYPASS_QODER_MAX_CONCURRENT", "0")
    with pytest.raises(RelayError) as exc:
        resolve_max_concurrent(profile)
    assert exc.value.code == "invalid_args"

    monkeypatch.setenv("RELAYPASS_QODER_MAX_CONCURRENT", "abc")
    with pytest.raises(RelayError) as exc2:
        resolve_max_concurrent(profile)
    assert exc2.value.code == "invalid_args"


def test_deepseek_flash_hard_timeout_auto_widens_to_1200s(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)

    high_adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "expect_effort": "high", "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"}},
        {"expect_model": "Qwen4-Max", "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    run_task(
        cwd=repo,
        brief="Fix add",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_high",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: high_adapter,
    )
    assert high_adapter.calls[0]["timeout"] == 900

    hard_adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "expect_effort": "max", "writes": {"src/app.py": "def add(a, b):\n    return a + b + 0\n"}},
        {"expect_model": "Qwen4-Max", "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    run_task(
        cwd=repo,
        brief="Fix add hard",
        task_type="backend_and_debug",
        hard=True,
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_hard",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: hard_adapter,
    )
    assert hard_adapter.calls[0]["timeout"] == 1200

    override_adapter = ScriptedQoderAdapter([
        {"expect_model": "DeepSeek-Flash", "expect_effort": "max", "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"}},
        {"expect_model": "Qwen4-Max", "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    run_task(
        cwd=repo,
        brief="Fix add override",
        task_type="backend_and_debug",
        hard=True,
        timeout_override=1050,
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_ovr",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: override_adapter,
    )
    assert override_adapter.calls[0]["timeout"] == 1050


def test_content_gates_block_secrets_max_files_and_readonly_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"

    # Read-only route rejects content gates pre-flight.
    with pytest.raises(RelayError) as ro_exc:
        run_task(
            cwd=repo,
            brief="Read-only audit",
            task_type="security_and_review",
            block_secrets=True,
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )
    assert ro_exc.value.code == "conflicting_args"

    # --block-secrets catches newly added synthetic AWS-style key pattern via CLI.
    fake_aws = "AKIA" + "0123456789ABCDEF"
    sec_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": f"KEY = '{fake_aws}'\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
    ])
    monkeypatch.setattr("relaypass_qoder.router.QoderAdapter", lambda: sec_adapter)
    rc = cli_main([
        "run",
        "--cwd", str(repo),
        "--task-type", "backend_and_debug",
        "--allow", "src/app.py",
        "--block-secrets",
        "--max-files-changed", "2",
        "--max-diff-lines", "50",
        "--brief", "Write config",
        "--state-dir", str(state_dir),
        "--trial-log", str(trial_log),
        "--no-auto-prune",
    ])
    assert rc == 5
    sec_out = json.loads(capsys.readouterr().out)
    assert sec_out["status"] == "GATE_FAILED"
    assert any("aws_access_key" in v for v in sec_out["findings"])
    assert fake_aws not in json.dumps(sec_out)

    # Restore clean file, then verify max_files_changed persists across reply_task.
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    need_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-cg-reply",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: how many files?",
            "credits": 1.0,
        },
    ])
    need_rep = run_task(
        cwd=repo,
        brief="Update code",
        task_type="backend_and_debug",
        allow_globs=["src/*.py"],
        max_files_changed=1,
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: need_adapter,
    )
    assert need_rep["status"] == "NEED_INPUT"

    reply_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {
                "src/app.py": "def add(a, b):\n    return a + b\n",
                "src/extra.py": "EXTRA = 1\n",
            },
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
    ])
    rep2 = reply_task(
        run_id=need_rep["run_id"],
        message="Edit both files.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: reply_adapter,
    )
    assert rep2["status"] == "GATE_FAILED"
    assert any("max_files_changed" in v or "2" in v for v in rep2["findings"])


class NoMaxTurnsAdapter(BackendAdapter):
    """Adapter whose run_round signature predates / omits max_turns and has no **kwargs."""

    name = "qoder"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        return {"backend": "qoder", "available": True, "models": sorted(ALLOWED_MODELS)}

    def resolve_model(self, model, effort, *, role, allow_opaque=False, binary=None):
        return model or "Qwen4-Max", effort or "high"

    def run_round(
        self,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        binary: str | None = None,
        extra_tools: list[str] | None = None,
        max_output_tokens: int | None = None,
        max_model_request_retries: int | None = None,
    ) -> RoundResult:
        return RoundResult(
            backend="qoder",
            model=model,
            effort=effort,
            role=role,
            native_session_id="no-max-turns-session",
            response_text="Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok",
            exit_code=0,
            duration_ms=1,
            credits=1.0,
            verified_effort=effort,
        )


def test_executor_prompt_dont_ask_bash_hygiene_guidance():
    from relaypass_qoder.config import package_root

    text = (package_root() / "prompts" / "executor.md").read_text(encoding="utf-8")
    assert "dont_ask" in text
    assert "<<EOF" in text
    assert "shell redirection" in text.lower()
    assert "`Read`/`Edit`/`Write`" in text


def test_permission_denials_propagate_to_attempts_meta_report_and_stats(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "raw_meta": {"permission_denials": [{"tool": "Bash"}, {"tool": "Bash"}]},
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "raw_meta": {"permission_denials": 1},
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert [a["permission_denials_count"] for a in report["attempts"]] == [2, 1]
    assert report["executor"]["permission_denials_count"] == 2
    assert report["reviewer"]["permission_denials_count"] == 1
    assert report["permission_denials_count"] == 3

    metric = json.loads(trial_log.read_text(encoding="utf-8").splitlines()[-1])
    assert metric["permission_denials_count"] == 3

    stats = load_trial_stats(trial_log)
    assert stats["total_permission_denials"] == 3
    assert stats["runs_with_permission_denials"] == 1
    bucket = stats["by_route"]["backend_and_debug"]
    assert bucket["total_permission_denials"] == 3
    assert bucket["runs_with_permission_denials"] == 1


def test_model_max_turns_caps_load_and_are_exposed_by_probe_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import relaypass_qoder.cli as cli_module

    profile = load_profile()
    assert profile.models["DeepSeek-Flash"].max_turns == 95
    assert profile.models["GLM-5.4"].max_turns == 95
    assert profile.models["Qwen4-Max"].max_turns == 45

    rc_routes = cli_main(["routes"])
    routes_out = json.loads(capsys.readouterr().out)
    assert rc_routes == 0
    assert routes_out["models"]["DeepSeek-Flash"]["max_turns"] == 95
    assert routes_out["models"]["GLM-5.4"]["max_turns"] == 95
    assert routes_out["models"]["Qwen4-Max"]["max_turns"] == 45

    class FakeProbeAdapter:
        def probe(self, *, binary: str | None = None) -> dict[str, Any]:
            return {"backend": "qoder", "available": True, "models": sorted(ALLOWED_MODELS), "binary": "fake"}

    monkeypatch.setattr(cli_module, "QoderAdapter", FakeProbeAdapter)
    rc_probe = cli_main(["probe"])
    probe_out = json.loads(capsys.readouterr().out)
    assert rc_probe == 0
    assert probe_out["flagship_models"]["DeepSeek-Flash"]["max_turns"] == 95
    assert probe_out["flagship_models"]["GLM-5.4"]["max_turns"] == 95
    assert probe_out["flagship_models"]["Qwen4-Max"]["max_turns"] == 45


def test_cli_max_turns_override_forwarded_to_run_and_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import relaypass_qoder.cli as cli_module

    run_kwargs: dict[str, Any] = {}
    reply_kwargs: dict[str, Any] = {}

    def fake_run_task(**kwargs: Any) -> dict[str, Any]:
        run_kwargs.update(kwargs)
        return {"status": "READY_FOR_COORDINATOR"}

    def fake_reply_task(**kwargs: Any) -> dict[str, Any]:
        reply_kwargs.update(kwargs)
        return {"status": "READY_FOR_COORDINATOR"}

    monkeypatch.setattr(cli_module, "run_task", fake_run_task)
    monkeypatch.setattr(cli_module, "reply_task", fake_reply_task)

    rc_run = cli_main(["run", "--cwd", str(tmp_path), "--brief", "x", "--max-turns", "7"])
    assert rc_run == 0
    assert run_kwargs["max_turns_override"] == 7
    capsys.readouterr()

    rc_reply = cli_main(["reply", "run-1", "--message", "x", "--max-turns", "9"])
    assert rc_reply == 0
    assert reply_kwargs["max_turns_override"] == 9
    capsys.readouterr()

    rc_bad = cli_main(["run", "--cwd", str(tmp_path), "--brief", "x", "--max-turns", "0"])
    assert rc_bad == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_args"


def test_max_turns_forwarded_only_to_compatible_run_round(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)

    compatible = ScriptedQoderAdapter([{"expect_model": "Qwen4-Max", "response": "Explored.\nRELAY_STATUS: DONE"}])
    report = run_task(
        cwd=repo,
        brief="Inspect repo",
        task_type="explore_and_spec",
        state_dir=tmp_path / "state1",
        trial_log_path=tmp_path / "trial1.jsonl",
        quiet=True,
        adapter_factory=lambda: compatible,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert compatible.calls[0]["max_turns"] == 45

    override = ScriptedQoderAdapter([{"expect_model": "Qwen4-Max", "response": "Explored.\nRELAY_STATUS: DONE"}])
    run_task(
        cwd=repo,
        brief="Inspect repo again",
        task_type="explore_and_spec",
        max_turns_override=7,
        state_dir=tmp_path / "state2",
        trial_log_path=tmp_path / "trial2.jsonl",
        quiet=True,
        adapter_factory=lambda: override,
    )
    assert override.calls[0]["max_turns"] == 7

    # Older incompatible signatures without max_turns or **kwargs must never raise TypeError.
    incompatible = NoMaxTurnsAdapter()
    legacy_report = run_task(
        cwd=repo,
        brief="Inspect repo legacy",
        task_type="explore_and_spec",
        state_dir=tmp_path / "state3",
        trial_log_path=tmp_path / "trial3.jsonl",
        quiet=True,
        adapter_factory=lambda: incompatible,
    )
    assert legacy_report["status"] == "READY_FOR_COORDINATOR"


def test_qoder_max_turns_exceeded_triggers_fallback_and_persists_max_turns_round(tmp_path: Path):
    from relaypass.schemas import get_schema, validate_against_schema
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "raise_code": "qoder_max_turns_exceeded",
            "raise_msg": "turn budget exhausted",
            "raise_details": {"exit_code": 1, "assistant_turns": 80},
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b + 0\n"},
            "response": "Finished.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: completed",
            "credits": 5.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=trial_log,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["executor"]["model"] == "GLM-5.4"
    assert report["executor"]["fallback_used"] is True
    assert report["fallback_events"][0]["reason"] == "qoder_max_turns_exceeded"
    assert "[Fallback Handoff Note]" in adapter.calls[1]["prompt"]
    assert report["unaccounted_timeout_rounds"] == 1

    job = JobStore(state).load_job(report["run_id"])
    assert validate_against_schema(job, get_schema("job")) == []
    failed = [r for r in job["rounds"] if r["kind"] == "max_turns"]
    assert len(failed) == 1
    record = failed[0]
    assert record["gate"] == {}
    assert record["parsed"]["status"] == "ERROR"
    assert record["parsed"]["reason"] == "qoder_max_turns_exceeded"
    assert record["credits"] is None
    assert record["credits_unknown"] is True
    assert record["num_turns"] == 80
    meta = json.loads((Path(record["artifacts_dir"]) / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "max_turns"
    assert (Path(record["artifacts_dir"]) / "prompt.md").is_file()


def test_failed_timeout_round_persists_partial_telemetry_from_stdout_and_schema(tmp_path: Path):
    from relaypass.schemas import get_schema, validate_against_schema
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    stdout_log = "\n".join([
        json.dumps({"type": "assistant", "message": "working"}),
        json.dumps({"type": "tool_use", "tool_name": "Bash"}),
        json.dumps({"type": "tool_use", "tool_name": "Read"}),
        json.dumps({"type": "result", "permission_denials": [{"tool": "Bash"}]}),
    ]) + "\n"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "partial\n"},
            "stdout_jsonl": stdout_log,
            "raise_code": "qoder_timeout",
            "raise_msg": "timed out after 600s",
            "raise_details": {"exit_code": 137, "native_session_id": "sess-timeout"},
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Finished.\nRELAY_STATUS: DONE",
            "credits": 5.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=trial_log,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["unaccounted_timeout_rounds"] == 1

    job = JobStore(state).load_job(report["run_id"])
    assert validate_against_schema(job, get_schema("job")) == []
    failed = [r for r in job["rounds"] if r["kind"] == "timeout"]
    assert len(failed) == 1
    record = failed[0]
    assert record["gate"] == {}
    assert record["exit_code"] == 137
    assert record["native_session_id"] == "sess-timeout"
    assert record["assistant_turns"] == 1
    assert record["tool_calls"] == 2
    assert record["last_tool"] == "Read"
    assert record["stdout_bytes"] > 0
    assert record["permission_denials_count"] == 1
    assert record["credits"] is None
    assert record["credits_unknown"] is True
    round_dir = Path(record["artifacts_dir"])
    assert (round_dir / "prompt.md").is_file()
    meta = json.loads((round_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "timeout"
    assert meta["assistant_turns"] == 1
    assert meta["tool_calls"] == 2
    assert meta["last_tool"] == "Read"
    assert meta["permission_denials_count"] == 1

    metric = json.loads(trial_log.read_text(encoding="utf-8").splitlines()[-1])
    assert metric["unaccounted_timeout_rounds"] == 1


def test_extract_partial_stream_telemetry_prefers_error_details(tmp_path: Path):
    from relaypass_qoder.router import _extract_partial_stream_telemetry

    exc = RelayError(
        "qoder_timeout",
        "boom",
        details={
            "assistant_turns": 3,
            "tool_calls": 4,
            "last_tool": "Edit",
            "stdout_bytes": 99,
            "permission_denials": 2,
        },
    )
    telemetry = _extract_partial_stream_telemetry(exc, tmp_path / "missing-round")
    assert telemetry == {
        "assistant_turns": 3,
        "tool_calls": 4,
        "last_tool": "Edit",
        "stdout_bytes": 99,
        "permission_denials_count": 2,
    }


def test_transient_network_drop_warm_resumes_once_and_preserves_first_stdout(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    first_stdout = json.dumps({"type": "assistant", "message": "before drop"}) + "\n"
    details = {
        "resumable": True,
        "native_session_id": "sess-net",
        "parsed": {"errors": ["connect EACCES 127.0.0.1:443"]},
    }
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "stdout_jsonl": first_stdout,
            "raise_code": "qoder_result_invalid",
            "raise_msg": "qodercli failed",
            "raise_details": details,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "sess-net",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Finished.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: resumed",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    events: list[dict[str, Any]] = []
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
        on_event=events.append,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["fallback_events"] == []
    assert [c["model"] for c in adapter.calls] == ["DeepSeek-Flash", "DeepSeek-Flash", "Qwen4-Max"]
    assert adapter.calls[1]["resume_session_id"] == "sess-net"
    assert adapter.calls[1]["effort"] == adapter.calls[0]["effort"]
    assert "Continue from where you left off" in adapter.calls[1]["prompt"]
    assert any(e["event"] == "transient_resume_retry" for e in events)

    run_dir = Path(report["artifacts"]["run_dir"])
    job = JobStore(state).load_job(report["run_id"])
    assert [r["round_index"] for r in job["rounds"]] == [1, 2, 3]
    assert [r["kind"] for r in job["rounds"]] == ["error", "start", "review"]

    first_round = run_dir / "rounds" / "round_01"
    assert (first_round / "stdout.jsonl").read_text(encoding="utf-8") == first_stdout
    assert json.loads((first_round / "meta.json").read_text(encoding="utf-8"))["status"] == "error"
    first_prompt = (first_round / "prompt.md").read_text(encoding="utf-8")
    assert "Fix add()" in first_prompt
    assert "Continue from where you left off" not in first_prompt
    assert not (first_round / "retry_resume").exists()

    retry_round = run_dir / "rounds" / "round_02"
    assert "Continue from where you left off" in (retry_round / "prompt.md").read_text(encoding="utf-8")
    assert (retry_round / "response.md").is_file()
    review_round = run_dir / "rounds" / "round_03"
    assert (review_round / "response.md").is_file()

    assert Path(report["artifacts"]["executor_log"]).resolve() == (retry_round / "response.md").resolve()
    assert Path(report["artifacts"]["reviewer_log"]).resolve() == (review_round / "response.md").resolve()
    assert job["rounds"][1]["artifacts_dir"] == str(retry_round)
    assert job["rounds"][2]["artifacts_dir"] == str(review_round)
    assert job["last_review"]["round_index"] == 3

    retry_events = [e for e in events if e["event"] == "transient_resume_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["failed_round_index"] == 1
    assert retry_events[0]["round_index"] == 2
    assert [e["round_index"] for e in events if e["event"] == "gate_checked"] == [2, 3]
    review_events = [e for e in events if e["event"] in ("review_started", "review_completed")]
    assert review_events and all(e["round_index"] == 3 for e in review_events)


def test_reply_warm_resume_allocates_sequential_round_and_preserves_failed_artifacts(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first_stdout = json.dumps({"type": "assistant", "message": "reply before drop"}) + "\n"

    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-gpt-reply",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which target?",
            "credits": 1.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"

    events: list[dict[str, Any]] = []
    reply_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-gpt-reply",
            "stdout_jsonl": first_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "ds-gpt-reply",
                "resumable": True,
                "parsed": {"credits": 1.5, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-gpt-reply",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented",
            "credits": 2.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-gpt-reply",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 3.0,
        },
    ])
    report = reply_task(
        run_id=initial["run_id"],
        message="Use addition.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: reply_adapter,
        on_event=events.append,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"

    job = JobStore(state_dir).load_job(initial["run_id"])
    assert [r["round_index"] for r in job["rounds"]] == [1, 2, 3, 4]
    assert [r["kind"] for r in job["rounds"]] == ["start", "error", "reply", "review"]
    assert job["credits_summary"]["total_credits"] == pytest.approx(5.5)

    run_dir = Path(report["artifacts"]["run_dir"])
    failed_round = run_dir / "rounds" / "round_02"
    recovered_round = run_dir / "rounds" / "round_03"
    review_round = run_dir / "rounds" / "round_04"

    failed_meta = json.loads((failed_round / "meta.json").read_text(encoding="utf-8"))
    assert failed_meta["status"] == "error"
    assert failed_meta["credits"] == pytest.approx(0.5)
    assert (failed_round / "stdout.jsonl").read_text(encoding="utf-8") == first_stdout
    failed_prompt = (failed_round / "prompt.md").read_text(encoding="utf-8")
    assert "Use addition." in failed_prompt
    assert "Continue from where you left off" not in failed_prompt

    recovered_prompt = (recovered_round / "prompt.md").read_text(encoding="utf-8")
    assert "Continue from where you left off" in recovered_prompt
    assert (recovered_round / "response.md").is_file()
    recovered_summary = json.loads((recovered_round / "summary.json").read_text(encoding="utf-8"))
    assert recovered_summary["round_index"] == 3
    assert (review_round / "response.md").is_file()

    assert Path(report["artifacts"]["executor_log"]).resolve() == (recovered_round / "response.md").resolve()
    assert Path(report["artifacts"]["reviewer_log"]).resolve() == (review_round / "response.md").resolve()
    assert job["last_review"]["round_index"] == 4

    retry_events = [e for e in events if e["event"] == "transient_resume_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["failed_round_index"] == 2
    assert retry_events[0]["round_index"] == 3
    assert [e["round_index"] for e in events if e["event"] == "gate_checked"] == [3, 4]
    assert [e["round_index"] for e in events if e["event"] == "review_started"] == [4]
    assert [e["round_index"] for e in events if e["event"] == "review_completed"] == [4]


def test_warm_resume_retry_failure_falls_back_with_sequential_rounds(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first_stdout = json.dumps({"type": "assistant", "message": "stage1 before drop"}) + "\n"
    retry_stdout = json.dumps({"type": "assistant", "message": "warm retry before drop"}) + "\n"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "stdout_jsonl": first_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "ds-case-a",
                "resumable": True,
                "parsed": {"credits": 0.5, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-case-a",
            "stdout_jsonl": retry_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "ds-case-a",
                "resumable": True,
                "parsed": {"credits": 1.0, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-case-a",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 3.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"

    job = JobStore(state_dir).load_job(report["run_id"])
    assert [r["round_index"] for r in job["rounds"]] == [1, 2, 3, 4]
    assert [r["kind"] for r in job["rounds"]] == ["error", "error", "start", "review"]
    run_dir = Path(report["artifacts"]["run_dir"])
    first_round = run_dir / "rounds" / "round_01"
    retry_round = run_dir / "rounds" / "round_02"
    assert (first_round / "stdout.jsonl").read_text(encoding="utf-8") == first_stdout
    assert (retry_round / "stdout.jsonl").read_text(encoding="utf-8") == retry_stdout
    first_meta = json.loads((first_round / "meta.json").read_text(encoding="utf-8"))
    retry_meta = json.loads((retry_round / "meta.json").read_text(encoding="utf-8"))
    assert first_meta["status"] == "error"
    assert retry_meta["status"] == "error"
    assert first_meta["credits"] == pytest.approx(0.5)
    assert retry_meta["credits"] == pytest.approx(0.5)
    first_prompt = (first_round / "prompt.md").read_text(encoding="utf-8")
    retry_prompt = (retry_round / "prompt.md").read_text(encoding="utf-8")
    assert "Continue from where you left off" not in first_prompt
    assert "Continue from where you left off" in retry_prompt

    assert sum(a["delta_credits"] for a in report["attempts"]) == pytest.approx(6.0)
    assert job["credits_summary"]["total_credits"] == pytest.approx(6.0)
    assert _last_trial_row(trial_log)["total_credits"] == pytest.approx(6.0)


def test_reviewer_clarification_and_fix_warm_resume_preserve_failed_rounds(tmp_path: Path):
    from relaypass.store import JobStore

    # Case B1: Reviewer main-round transient drop recovers in a sequential round.
    repo_rev = tmp_path / "repo_rev"
    _init_repo(repo_rev)
    rev_stdout = json.dumps({"type": "assistant", "message": "reviewer before drop"}) + "\n"
    rev_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-b1",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "stdout_jsonl": rev_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "rev-b1",
                "resumable": True,
                "parsed": {"credits": 1.0, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-b1",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: recovered",
            "credits": 2.0,
        },
    ])
    rev_events: list[dict[str, Any]] = []
    rev_report = run_task(
        cwd=repo_rev,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_rev",
        trial_log_path=tmp_path / "trial_rev.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: rev_adapter,
        on_event=rev_events.append,
    )
    assert rev_report["status"] == "READY_FOR_COORDINATOR"
    assert rev_report["review_status"] == "PASS"
    rev_job = JobStore(tmp_path / "state_rev").load_job(rev_report["run_id"])
    assert [r["round_index"] for r in rev_job["rounds"]] == [1, 2, 3]
    rev_run_dir = Path(rev_report["artifacts"]["run_dir"])
    rev_failed_dir = rev_run_dir / "rounds" / "round_02"
    rev_recovered_dir = rev_run_dir / "rounds" / "round_03"
    assert json.loads((rev_failed_dir / "meta.json").read_text(encoding="utf-8"))["status"] == "error"
    assert (rev_failed_dir / "stdout.jsonl").read_text(encoding="utf-8") == rev_stdout
    assert "Continue from where you left off" not in (rev_failed_dir / "prompt.md").read_text(encoding="utf-8")
    assert "Continue from where you left off" in (rev_recovered_dir / "prompt.md").read_text(encoding="utf-8")
    assert (rev_recovered_dir / "response.md").is_file()
    assert rev_job["last_review"]["round_index"] == 3
    assert Path(rev_report["artifacts"]["reviewer_log"]).resolve() == (rev_recovered_dir / "response.md").resolve()
    rev_retry_events = [e for e in rev_events if e["event"] == "transient_resume_retry"]
    assert len(rev_retry_events) == 1
    assert rev_retry_events[0]["failed_round_index"] == 2
    assert rev_retry_events[0]["round_index"] == 3
    assert [e["round_index"] for e in rev_events if e["event"] == "gate_checked"] == [1, 3]
    assert [e["round_index"] for e in rev_events if e["event"] == "review_completed"] == [3]

    # Case B2: Clarification transient drop recovers in a sequential round.
    repo_clar = tmp_path / "repo_clar"
    _init_repo(repo_clar)
    clar_stdout = json.dumps({"type": "assistant", "message": "clarification before drop"}) + "\n"
    clar_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-b2",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-b2",
            "response": "Review narrative without trailer.",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-b2",
            "stdout_jsonl": clar_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "rev-b2",
                "resumable": True,
                "parsed": {"credits": 3.0, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-b2",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: recovered after retry",
            "credits": 4.0,
        },
    ])
    clar_events: list[dict[str, Any]] = []
    clar_report = run_task(
        cwd=repo_clar,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_clar",
        trial_log_path=tmp_path / "trial_clar.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: clar_adapter,
        on_event=clar_events.append,
    )
    assert clar_report["status"] == "READY_FOR_COORDINATOR"
    assert clar_report["review_status"] == "PASS"
    clar_job = JobStore(tmp_path / "state_clar").load_job(clar_report["run_id"])
    assert [r["round_index"] for r in clar_job["rounds"]] == [1, 2, 3, 4]
    clar_run_dir = Path(clar_report["artifacts"]["run_dir"])
    clar_failed_dir = clar_run_dir / "rounds" / "round_03"
    clar_recovered_dir = clar_run_dir / "rounds" / "round_04"
    assert json.loads((clar_failed_dir / "meta.json").read_text(encoding="utf-8"))["status"] == "error"
    assert (clar_failed_dir / "stdout.jsonl").read_text(encoding="utf-8") == clar_stdout
    assert "Continue from where you left off" not in (clar_failed_dir / "prompt.md").read_text(encoding="utf-8")
    assert "Continue from where you left off" in (clar_recovered_dir / "prompt.md").read_text(encoding="utf-8")
    assert (clar_recovered_dir / "response.md").is_file()
    assert json.loads((clar_recovered_dir / "summary.json").read_text(encoding="utf-8"))["round_index"] == 4
    assert clar_job["last_review"]["round_index"] == 4
    clar_retry_events = [e for e in clar_events if e["event"] == "transient_resume_retry"]
    assert len(clar_retry_events) == 1
    assert clar_retry_events[0]["failed_round_index"] == 3
    assert clar_retry_events[0]["round_index"] == 4
    clar_completed = [e for e in clar_events if e["event"] == "review_completed"]
    assert clar_completed[-1]["round_index"] == 4
    assert clar_completed[-1].get("clarification") is True

    # Case B3: Fix-round transient drop recovers in a sequential round.
    repo_fix = tmp_path / "repo_fix"
    _init_repo(repo_fix)
    fix_stdout = json.dumps({"type": "assistant", "message": "fix before drop"}) + "\n"
    fix_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-b3",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-b3",
            "response": "- **P1 — Multiplies instead of adds**: src/app.py:2\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: use +",
            "credits": 1.0,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-b3",
            "stdout_jsonl": fix_stdout,
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "ds-b3",
                "resumable": True,
                "parsed": {"credits": 2.0, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-b3",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-b3",
            "response": "Resolved.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 4.0,
        },
    ])
    fix_events: list[dict[str, Any]] = []
    fix_report = run_task(
        cwd=repo_fix,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_fix",
        trial_log_path=tmp_path / "trial_fix.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: fix_adapter,
        on_event=fix_events.append,
    )
    assert fix_report["status"] == "READY_FOR_COORDINATOR"
    assert fix_report["review_status"] == "PASS"
    assert fix_report["fix_rounds"] == 1
    fix_job = JobStore(tmp_path / "state_fix").load_job(fix_report["run_id"])
    assert [r["round_index"] for r in fix_job["rounds"]] == [1, 2, 3, 4, 5]
    assert [r["kind"] for r in fix_job["rounds"]] == ["start", "review", "error", "reply", "review"]
    fix_run_dir = Path(fix_report["artifacts"]["run_dir"])
    fix_failed_dir = fix_run_dir / "rounds" / "round_03"
    fix_recovered_dir = fix_run_dir / "rounds" / "round_04"
    fix_review_dir = fix_run_dir / "rounds" / "round_05"
    assert json.loads((fix_failed_dir / "meta.json").read_text(encoding="utf-8"))["status"] == "error"
    assert (fix_failed_dir / "stdout.jsonl").read_text(encoding="utf-8") == fix_stdout
    assert "Continue from where you left off" not in (fix_failed_dir / "prompt.md").read_text(encoding="utf-8")
    assert "Continue from where you left off" in (fix_recovered_dir / "prompt.md").read_text(encoding="utf-8")
    assert (fix_recovered_dir / "response.md").is_file()
    assert json.loads((fix_recovered_dir / "summary.json").read_text(encoding="utf-8"))["round_index"] == 4
    assert fix_job["last_review"]["round_index"] == 5
    assert Path(fix_report["artifacts"]["executor_log"]).resolve() == (fix_recovered_dir / "response.md").resolve()
    assert Path(fix_report["artifacts"]["reviewer_log"]).resolve() == (fix_review_dir / "response.md").resolve()
    fix_retry_events = [e for e in fix_events if e["event"] == "transient_resume_retry"]
    assert len(fix_retry_events) == 1
    assert fix_retry_events[0]["failed_round_index"] == 3
    assert fix_retry_events[0]["round_index"] == 4
    assert [e["round_index"] for e in fix_events if e["event"] == "gate_checked"] == [1, 2, 4, 5]
    assert [e["round_index"] for e in fix_events if e["event"] == "review_completed"] == [2, 5]


def test_non_network_stop_does_not_warm_resume(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    details = {
        "resumable": True,
        "native_session_id": "sess-loop",
        "parsed": {"errors": ["Repeated tool execution was stopped"]},
    }
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "raise_code": "qoder_result_invalid",
            "raise_msg": "Repeated tool execution was stopped",
            "raise_details": details,
        },
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Finished.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
        },
    ])
    events: list[dict[str, Any]] = []
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
        on_event=events.append,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert [c["model"] for c in adapter.calls] == ["DeepSeek-Flash", "GLM-5.4", "Qwen4-Max"]
    assert adapter.calls[1]["resume_session_id"] is None
    assert not any(e["event"] == "transient_resume_retry" for e in events)


def test_partial_stream_telemetry_parses_nested_qoder_tool_use_blocks(tmp_path: Path):
    from relaypass_qoder.router import _extract_partial_stream_telemetry, _is_resumable_network_error

    round_dir = tmp_path / "round_01"
    round_dir.mkdir()
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "11111111-1111-1111-1111-111111111111"}),
        json.dumps({
            "type": "assistant",
            "message": {"id": "msg-1", "content": [{"type": "thinking", "thinking": "..."}]},
        }),
        json.dumps({
            "type": "assistant",
            "message": {"id": "msg-1", "content": [{"type": "tool_use", "name": "Read", "input": {"path": "a.py"}}]},
        }),
        json.dumps({
            "type": "assistant",
            "message": {
                "id": "msg-2",
                "content": [
                    {"type": "text", "text": "Checking tests"},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest"}},
                ],
            },
        }),
    ]
    (round_dir / "stdout.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    exc = RelayError("qoder_timeout", "qodercli timed out after 600s", details={})
    telemetry = _extract_partial_stream_telemetry(exc, round_dir)
    assert telemetry["assistant_turns"] == 2
    assert telemetry["tool_calls"] == 2
    assert telemetry["last_tool"] == "Bash"
    assert telemetry["stdout_bytes"] > 0

    false_positive_exc = RelayError(
        "qoder_nonzero_exit",
        "SyntaxError at line 502 in utils/tls.py",
        details={"resumable": True, "native_session_id": "11111111-1111-1111-1111-111111111111"},
    )
    assert _is_resumable_network_error(false_positive_exc) is None


def test_v070_reuses_upstream_relaypass_171_primitives():
    from relaypass.core import extract_blocking_findings
    from relaypass.runner_rereview import build_incremental_fix_diff, capture_text_files

    import relaypass_qoder
    from relaypass_qoder import router

    assert relaypass_qoder.__version__ == "0.7.7"
    assert router._blocking_findings is extract_blocking_findings
    assert router._capture_text_files is capture_text_files
    assert router._build_incremental_fix_diff is build_incremental_fix_diff


def test_format_diff_excerpt_caps_and_marks_truncation():
    small = "a" * 100
    assert _format_diff_excerpt(small, max_chars=100) == small
    assert _format_diff_excerpt(small, max_chars=32000) == small

    big = "b" * 40000
    out = _format_diff_excerpt(big, max_chars=32000)
    assert out.startswith(big[:32000])
    assert "... [diff truncated: showing 32,000 / 40,000 chars" in out
    assert out.endswith("inspect remaining touched files directly via Read]")
    # Idempotent: formatting an already-annotated excerpt never double-truncates.
    assert _format_diff_excerpt(out, max_chars=32000) == out


def test_reviewer_prompt_uses_32k_diff_cap_with_marker():
    profile = load_profile()
    route = profile.routes["backend_and_debug"]
    diff = "+".join(["x"] * 40000)
    prompt = _build_reviewer_prompt(
        "Fix add()",
        route=route,
        round_index=1,
        executor_report="done",
        touched_files=["src/app.py"],
        diff_excerpt=diff,
        verify_summary="",
    )
    assert "diff truncated: showing 32,000 / 79,999 chars" in prompt


def test_detect_external_brief_paths_flags_external_and_ignores_urls_and_workspace(tmp_path: Path):
    inside = tmp_path / "src" / "app.py"
    inside.parent.mkdir()
    inside.write_text("print('x')\n", encoding="utf-8")
    win_path = r"C:\Users\me\.gemini\scratch\notes.md"
    brief = (
        f"Edit {inside} and {win_path} and Q:/external-scratch/file.py "
        "plus /home/user/repo and /tmp/scratch/out.txt. "
        "Docs: https://example.com/tmp/page and http://host/home/doc."
    )

    paths = _detect_external_brief_paths(brief, tmp_path)

    assert str(inside) not in paths
    assert win_path in paths
    assert "Q:/external-scratch/file.py" in paths
    assert "/home/user/repo" in paths
    assert "/tmp/scratch/out.txt" in paths
    assert not any("example.com" in p or "host/home" in p for p in paths)
    assert len(paths) == len(set(paths))


def test_run_task_reports_preflight_warnings_for_external_brief_paths(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    adapter = ScriptedQoderAdapter([
        {"expect_model": "Qwen4-Max", "response": "Explored.\nRELAY_STATUS: DONE"},
    ])
    report = run_task(
        cwd=repo,
        brief="Inspect Q:/external-scratch/dump.txt and /home/other/repo",
        task_type="explore_and_spec",
        allow_non_git=True,
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    joined = " ".join(report["preflight_warnings"])
    assert "Q:/external-scratch/dump.txt" in joined
    assert "/home/other/repo" in joined
    events = (tmp_path / "state" / "jobs" / report["run_id"] / "events.jsonl").read_text(
        encoding="utf-8"
    )
    assert "external_brief_paths_warning" in events


def test_run_task_preflight_warnings_empty_for_local_brief(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    adapter = ScriptedQoderAdapter([
        {"expect_model": "Qwen4-Max", "response": "Explored.\nRELAY_STATUS: DONE"},
    ])
    report = run_task(
        cwd=repo,
        brief="Inspect the repository and summarize it.",
        task_type="explore_and_spec",
        allow_non_git=True,
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["preflight_warnings"] == []


def _force_default_branch(repo: Path, branch: str = "main") -> None:
    subprocess.run(
        ["git", "-C", str(repo), "branch", "-M", branch], check=True, capture_output=True
    )


def test_worktree_mode_auto_isolates_on_default_branch(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _force_default_branch(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])

    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        worktree_mode="auto",
        protect_default_branch=True,
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["worktree_path"]
    assert Path(report["worktree_path"]).is_dir()
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_worktree_mode_auto_stays_in_place_on_task_branch(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-b", "feature/task"],
        check=True,
        capture_output=True,
    )
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])

    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        worktree_mode="auto",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["worktree_path"] is None
    assert report["cwd"] == str(repo.resolve())


def test_worktree_mode_auto_isolates_with_unrestricted_peer_worker(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    subprocess.run(
        ["git", "-C", str(repo), "checkout", "-b", "feature/task"],
        check=True,
        capture_output=True,
    )
    from relaypass.store import JobStore

    state = tmp_path / "state"
    JobStore(state, max_concurrent=6).acquire_slot(
        "peer-qoder-run", cwd=repo, role="worker", allow_globs=[]
    )
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])

    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        worktree_mode="auto",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["worktree_path"]
    assert Path(report["worktree_path"]).is_dir()
    assert report["cwd"] == report["worktree_path"]
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_protect_default_branch_rejects_in_place_default_edits(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _force_default_branch(repo)

    with pytest.raises(RelayError) as exc:
        run_task(
            cwd=repo,
            brief="Fix add()",
            task_type="backend_and_debug",
            worktree_mode="never",
            protect_default_branch=True,
            allow_globs=["src/app.py"],
            state_dir=tmp_path / "state",
            trial_log_path=tmp_path / "trial.jsonl",
            quiet=True,
            adapter_factory=lambda: ScriptedQoderAdapter([]),
        )

    assert exc.value.code == "default_branch_protected"


def test_cli_routes_exposes_policy_worktree_orphan_prune_and_context_window(
    capsys: pytest.CaptureFixture[str],
):
    rc = cli_main(["routes"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["policy"]["auto_prune_qoder_orphans"] is True
    assert out["policy"]["worktree_mode"] == "never"
    assert out["policy"]["protect_default_branch"] is False
    assert out["models"]["DeepSeek-Flash"]["context_window"] == 400000
    assert out["models"]["Qwen4-Max"]["context_window"] == 400000
    assert out["models"]["GLM-5.4"]["context_window"] is None


def test_reviewer_and_executor_prompts_forbid_external_cwd_reads():
    profile = load_profile()
    route = profile.routes["backend_and_debug"]
    reviewer_prompt = _build_reviewer_prompt(
        "Fix add()",
        route=route,
        round_index=1,
        executor_report="done",
        touched_files=["src/app.py"],
        diff_excerpt="",
        verify_summary="",
    )
    executor_prompt = _build_executor_prompt(
        "Fix add()",
        route=route,
        round_index=1,
        allow_globs=["src/app.py"],
        deny_globs=[],
        audit_logs=[],
        forbid_commit=True,
    )
    assert "NEVER call `Read`, `Glob`, or `Grep` on external paths outside `cwd`" in reviewer_prompt
    assert "site-packages" in reviewer_prompt
    assert "targeting external paths outside `cwd`" in executor_prompt
    assert "site-packages" in executor_prompt


def test_context_window_qoder_adapter_injects_flag_validates_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass.adapters.qoder import QoderAdapter

    adapter = _ContextWindowQoderAdapter()
    captured_argvs: list[list[str]] = []

    def fake_super_run_round(self: QoderAdapter, **kwargs: Any) -> RoundResult:
        argv = self.build_argv(
            binary="qodercli",
            cwd=kwargs["cwd"],
            role=kwargs["role"],
            model=kwargs["model"],
            effort=kwargs["effort"],
            resume_session_id=kwargs["resume_session_id"],
        )
        captured_argvs.append(argv)
        if kwargs["prompt"] == "BOOM":
            raise RelayError("boom", "forced error")
        return RoundResult(
            backend="qoder",
            model=kwargs["model"],
            effort=kwargs["effort"],
            role=kwargs["role"],
            native_session_id="11111111-1111-1111-1111-111111111111",
            response_text="OK",
            exit_code=0,
            duration_ms=10,
            credits=0.01,
            num_turns=1,
        )

    monkeypatch.setattr(QoderAdapter, "run_round", fake_super_run_round)

    adapter.run_round(
        prompt="ok",
        cwd=tmp_path,
        role="worker",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
        context_window=400000,
    )
    assert captured_argvs[-1][-2:] == ["--context-window", "400000"]

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="BOOM",
            cwd=tmp_path,
            role="worker",
            model="DeepSeek-Flash",
            effort="high",
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=60,
            context_window=1000000,
        )
    assert exc.value.code == "boom"
    assert captured_argvs[-1][-2:] == ["--context-window", "1000000"]

    # Thread-local must be restored to None after exception.
    adapter.run_round(
        prompt="ok",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
        context_window=None,
    )
    assert "--context-window" not in captured_argvs[-1]

    with pytest.raises(RelayError) as exc_bad:
        adapter.run_round(
            prompt="ok",
            cwd=tmp_path,
            role="worker",
            model="DeepSeek-Flash",
            effort="high",
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=60,
            context_window=0,
        )
    assert exc_bad.value.code == "invalid_args"


def test_run_task_passes_profile_context_window_and_supports_override_and_disable(tmp_path: Path):
    class ContextAwareAdapter(ScriptedQoderAdapter):
        def __init__(self, steps: list[dict[str, Any]]):
            super().__init__(steps)
            self.seen_context_windows: list[tuple[str, int | None]] = []

        def run_round(self, *args: Any, context_window: int | None = None, **kwargs: Any) -> RoundResult:
            self.seen_context_windows.append((str(kwargs.get("model") or ""), context_window))
            return super().run_round(*args, **kwargs)

    # 1. Default profile: DeepSeek-Flash=400000, Qwen4-Max=400000
    repo1 = tmp_path / "repo1"
    _init_repo(repo1)
    ad1 = ContextAwareAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    rep1 = run_task(
        cwd=repo1,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state1",
        trial_log_path=tmp_path / "trial1.jsonl",
        quiet=True,
        adapter_factory=lambda: ad1,
    )
    assert rep1["status"] == "READY_FOR_COORDINATOR"
    assert ad1.seen_context_windows == [("DeepSeek-Flash", 400000), ("Qwen4-Max", 400000)]

    # 2. GLM-5.4 defaults to None (200K) while reviewer Qwen4-Max stays 400000
    repo2 = tmp_path / "repo2"
    _init_repo(repo2)
    ad2 = ContextAwareAdapter([
        {
            "expect_model": "GLM-5.4",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    rep2 = run_task(
        cwd=repo2,
        brief="Optimize add()",
        task_type="perf_and_greenfield",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state2",
        trial_log_path=tmp_path / "trial2.jsonl",
        quiet=True,
        adapter_factory=lambda: ad2,
    )
    assert rep2["status"] == "READY_FOR_COORDINATOR"
    assert ad2.seen_context_windows == [("GLM-5.4", None), ("Qwen4-Max", 400000)]

    # 3. Override=1000000 and disable=0 via context_window_override
    repo3 = tmp_path / "repo3"
    _init_repo(repo3)
    ad3 = ContextAwareAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    rep3 = run_task(
        cwd=repo3,
        brief="Fix add()",
        task_type="backend_and_debug",
        skip_review=True,
        context_window_override=1000000,
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state3",
        trial_log_path=tmp_path / "trial3.jsonl",
        quiet=True,
        adapter_factory=lambda: ad3,
    )
    assert rep3["status"] == "READY_FOR_COORDINATOR"
    assert ad3.seen_context_windows == [("DeepSeek-Flash", 1000000)]

    repo4 = tmp_path / "repo4"
    _init_repo(repo4)
    ad4 = ContextAwareAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    rep4 = run_task(
        cwd=repo4,
        brief="Fix add()",
        task_type="backend_and_debug",
        skip_review=True,
        context_window_override=0,
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state4",
        trial_log_path=tmp_path / "trial4.jsonl",
        quiet=True,
        adapter_factory=lambda: ad4,
    )
    assert rep4["status"] == "READY_FOR_COORDINATOR"
    assert ad4.seen_context_windows == [("DeepSeek-Flash", None)]


def test_context_window_qoder_adapter_verifies_transcript_runtime_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from relaypass.adapters.qoder import QoderAdapter

    adapter = _ContextWindowQoderAdapter()
    t_match = tmp_path / "match.jsonl"
    t_match.write_text(
        json.dumps({"type": "runtime-config", "model": "dfmodel", "contextWindow": 400000}) + "\n",
        encoding="utf-8",
    )
    t_drop = tmp_path / "drop.jsonl"
    t_drop.write_text(
        json.dumps({"type": "runtime-config", "model": "dfmodel", "contextWindow": None}) + "\n",
        encoding="utf-8",
    )
    transcripts = iter([str(t_match), str(t_drop)])

    def fake_super_run_round(self: QoderAdapter, **kwargs: Any) -> RoundResult:
        return RoundResult(
            backend="qoder",
            model=kwargs["model"],
            effort=kwargs["effort"],
            role=kwargs["role"],
            native_session_id="11111111-1111-1111-1111-111111111111",
            response_text="OK",
            exit_code=0,
            duration_ms=10,
            credits=0.01,
            num_turns=1,
            transcript_path=next(transcripts),
            warnings=[],
            raw_meta={},
        )

    monkeypatch.setattr(QoderAdapter, "run_round", fake_super_run_round)

    r_ok = adapter.run_round(
        prompt="ok",
        cwd=tmp_path,
        role="worker",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
        context_window=400000,
    )
    assert r_ok.raw_meta["requested_context_window"] == 400000
    assert r_ok.raw_meta["verified_context_window"] == 400000
    assert r_ok.warnings == []

    r_warn = adapter.run_round(
        prompt="ok",
        cwd=tmp_path,
        role="worker",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
        context_window=400000,
    )
    assert r_warn.raw_meta["verified_context_window"] is None
    assert any("contextWindow=None" in w for w in r_warn.warnings)


def test_reply_task_inherits_context_window_and_reviewer_hard_from_job(tmp_path: Path):
    class TrackingAdapter(ScriptedQoderAdapter):
        def __init__(self, steps: list[dict[str, Any]]):
            super().__init__(steps)
            self.seen: list[tuple[str, str | None, int | None]] = []

        def run_round(self, *args: Any, context_window: int | None = None, **kwargs: Any) -> RoundResult:
            self.seen.append((str(kwargs.get("model") or ""), kwargs.get("effort"), context_window))
            return super().run_round(*args, **kwargs)

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    tlog = tmp_path / "trial.jsonl"
    ad1 = TrackingAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "response": "Need clarification.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: Add or sub?",
        },
    ])
    rep1 = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        reviewer_hard=True,
        context_window_override=1000000,
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: ad1,
    )
    assert rep1["status"] == "NEED_INPUT"
    assert ad1.seen == [("DeepSeek-Flash", "high", 1000000)]

    ad2 = TrackingAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
        },
        {"expect_model": "Qwen4-Max", "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok"},
    ])
    rep2 = reply_task(
        run_id=rep1["run_id"],
        message="Use addition.",
        state_dir=state,
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: ad2,
    )
    assert rep2["status"] == "READY_FOR_COORDINATOR"
    assert ad2.seen == [("DeepSeek-Flash", "high", 1000000), ("Qwen4-Max", "xhigh", 1000000)]


def test_format_verify_finding_and_compact_preserve_failure_tail():
    long_fail = (
        "Local verification commands failed:\n\n"
        "Command: `pytest tests/a.py tests/b.py` (exit_code=1)\n"
        + ("x" * 3500)
        + "\nFAILED tests/test_core.py::test_important_case - AssertionError: boom"
    )
    excerpt = _format_verify_finding(long_fail, max_chars=2400)
    assert len(excerpt) <= 2450
    assert "Command: `pytest tests/a.py tests/b.py`" in excerpt
    assert "... [truncated " in excerpt
    assert "FAILED tests/test_core.py::test_important_case - AssertionError: boom" in excerpt

    compact, _ = _format_verify_compact({
        "results": [{
            "command": "pytest",
            "passed": False,
            "exit_code": 1,
            "timed_out": False,
            "duration_ms": 100,
            "stdout_tail": "line 1\nFAILED tests/test_core.py::test_x\n\n   \n",
            "stderr_tail": "",
        }]
    })
    assert compact[0]["summary"] == "FAILED tests/test_core.py::test_x"


def test_findings_truncation_never_drops_blocking_items_or_allows_false_pass_on_clarification(tmp_path: Path):
    # 20 P3 advisories + 1 P1 blocking defect at position 21 (and 49 P3 + 1 P1 = 50 total)
    p3_20 = [f"- **P3 — Advisory {i}**: src/app.py:{i}" for i in range(1, 21)]
    p1_tail = "- **P1 — Critical null dereference**: src/app.py:99"
    parsed_21 = _parse_qoder_review(
        "## Findings\n" + "\n".join([*p3_20, p1_tail]) + "\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: fine"
    )
    assert len(parsed_21["findings"]) == 21
    assert parsed_21["blocking_findings"] == [p1_tail]
    assert parsed_21["contradictory_pass"] is True
    assert parsed_21["verdict"] == "CHANGES_REQUESTED"

    p3_49 = [f"- **P3 — Advisory {i}**: src/app.py:{i}" for i in range(1, 50)]
    parsed_50 = _parse_qoder_review(
        "## Findings\n" + "\n".join([*p3_49, p1_tail]) + "\n\nREVIEW_VERDICT: CHANGES_REQUESTED"
    )
    assert len(parsed_50["findings"]) == 50
    assert parsed_50["blocking_findings"] == [p1_tail]

    # Display cap prioritizes blocking items first and never drops blocking items even if >20
    capped_21 = _cap_display_findings([*p3_20, p1_tail])
    assert len(capped_21) == 20
    assert capped_21[0] == p1_tail
    p1_25 = [f"- **P1 — Defect {i}**: src/app.py:{i}" for i in range(1, 26)]
    capped_25 = _cap_display_findings([*p3_20, *p1_25])
    assert capped_25 == p1_25

    # End-to-end clarification: 20 P3 + 1 P1 without trailer, followed by clarification emitting PASS + 1 P3
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "GLM-5.4",
            "session_id": "glm-trunc",
            "response": "Audit done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: audited",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-trunc",
            "response": "## Findings\n" + "\n".join([*p3_20, p1_tail]) + "\nNo trailer emitted.",
            "credits": 1.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "- **P3 — Clar note**: src/app.py:1\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: all good",
            "credits": 2.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Security audit",
        task_type="security_and_review",
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["inferred_verdict"] is True
    assert len(report["findings"]) == 20
    assert report["findings"][0] == p1_tail
    assert "Contradictory PASS" in report["review_summary"]


def test_verify_generated_and_modified_files_synced_in_review_skip_review_and_gate(tmp_path: Path):
    # Case 1: Normal edit + review where verify creates src/generated.py and modifies src/app.py
    repo1 = tmp_path / "repo1"
    _init_repo(repo1)
    adapter1 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-v1",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "## Findings\n- None\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: verified all files",
        },
    ])
    verify_script = (
        "python -c \"from pathlib import Path; "
        "Path('src/generated.py').write_text('GEN = 1\\n', encoding='utf-8'); "
        "p = Path('src/app.py'); p.write_text(p.read_text(encoding='utf-8') + '# formatted\\n', encoding='utf-8')\""
    )
    rep1 = run_task(
        cwd=repo1,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=[verify_script],
        state_dir=tmp_path / "state1",
        trial_log_path=tmp_path / "trial1.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter1,
    )
    assert rep1["status"] == "READY_FOR_COORDINATOR"
    assert rep1["touched_files"] == ["src/app.py", "src/generated.py"]
    assert "src/generated.py" in adapter1.calls[1]["prompt"]
    patch1 = Path(rep1["patch_path"]).read_text(encoding="utf-8")
    assert "src/generated.py" in patch1
    assert "# formatted" in patch1

    # Case 2: --skip-review still syncs verify-created files into report & patch
    repo2 = tmp_path / "repo2"
    _init_repo(repo2)
    adapter2 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    rep2 = run_task(
        cwd=repo2,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=["python -c \"from pathlib import Path; Path('src/generated.py').write_text('GEN = 2\\n', encoding='utf-8')\""],
        skip_review=True,
        state_dir=tmp_path / "state2",
        trial_log_path=tmp_path / "trial2.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter2,
    )
    assert rep2["status"] == "READY_FOR_COORDINATOR"
    assert rep2["review_status"] == "SKIPPED"
    assert rep2["touched_files"] == ["src/app.py", "src/generated.py"]
    assert "src/generated.py" in Path(rep2["patch_path"]).read_text(encoding="utf-8")

    # Case 3: Verify creates file outside --allow -> mechanical GATE_FAILED
    repo3 = tmp_path / "repo3"
    _init_repo(repo3)
    adapter3 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    rep3 = run_task(
        cwd=repo3,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=["python -c \"from pathlib import Path; Path('outside.txt').write_text('oops\\n', encoding='utf-8')\""],
        state_dir=tmp_path / "state3",
        trial_log_path=tmp_path / "trial3.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter3,
    )
    assert rep3["status"] == "GATE_FAILED"
    assert rep3["touched_files"] == ["outside.txt", "src/app.py"]
    assert rep3["error"]["gate_details"]["out_of_scope_files"] == ["outside.txt"]


def test_post_fix_verify_file_changes_synced_into_rereview_and_report(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker = repo / "src" / "post_fix.py"
    # Verify command creates src/post_fix.py only once src/app.py contains "a + b" (after fix round)
    verify_cmd = (
        "python -c \"from pathlib import Path; "
        "txt = Path('src/app.py').read_text(encoding='utf-8'); "
        "('a + b' in txt) and Path('src/post_fix.py').write_text('POST = True\\n', encoding='utf-8')\""
    )
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-pfv",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-pfv",
            "response": "## Findings\n- **P1 — Multiplies instead of adds**: src/app.py:2\n\nREVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: fix operator",
        },
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-pfv",
            "response": "## Findings\n- None\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=[verify_cmd],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert marker.is_file()
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["touched_files"] == ["src/app.py", "src/post_fix.py"]
    assert "src/post_fix.py" in adapter.calls[3]["prompt"]
    assert "POST = True" in Path(report["patch_path"]).read_text(encoding="utf-8")


def test_clarification_enforces_single_turn_and_short_timeout(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-c1",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-c1",
            "response": "Looks clean, forgot trailer.",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-c1",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert adapter.calls[0]["max_turns"] == 95
    assert adapter.calls[1]["max_turns"] == 45
    assert adapter.calls[1]["timeout"] == 480
    assert adapter.calls[2]["max_turns"] == 1
    assert adapter.calls[2]["timeout"] == 90

    rc = cli_main(["routes"])
    assert rc == 0
    routes_payload = json.loads(capsys.readouterr().out)
    assert routes_payload["policy"]["clarification_max_turns"] == 1
    assert routes_payload["policy"]["clarification_timeout"] == 90


def test_p3_only_changes_requested_skips_fix_round_for_coordinator_triage(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-p3",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented add",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-p3",
            "response": (
                "## Findings\n"
                "- **P3 — Consider renaming parameter `a` to `left`**: src/app.py:1\n"
                "- **P3 — Add docstring**: src/app.py:1\n\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\n"
                "REVIEW_SUMMARY: minor style nits only"
            ),
            "credits": 1.5,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 2
    assert report["fix_rounds"] == 0
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["first_pass_ok"] is False
    assert report["inferred_verdict"] is False
    assert len(report["findings"]) == 2
    assert "Advisory-only (P3/LOW) findings" in report["review_summary"]


def test_multiple_replies_keep_cumulative_credits_and_round_indices_consistent(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state = tmp_path / "state"
    tlog = tmp_path / "trial.jsonl"

    ad1 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-multi",
            "response": "Need op.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: add or sub?",
            "credits": 2.0,
        },
    ])
    r1 = run_task(
        cwd=repo,
        brief="Update add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state,
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: ad1,
    )
    assert r1["status"] == "NEED_INPUT"

    ad2 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-multi",
            "session_id": "ds-multi",
            "response": "Need return type.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: int or float?",
            "credits": 3.5,
        },
    ])
    r2 = reply_task(
        run_id=r1["run_id"],
        message="Use addition.",
        state_dir=state,
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: ad2,
    )
    assert r2["status"] == "NEED_INPUT"
    assert r2["executor"]["credits"] == pytest.approx(1.5)

    ad3 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-multi",
            "session_id": "ds-multi",
            "writes": {"src/app.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 5.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "## Findings\n- None\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 2.5,
        },
    ])
    r3 = reply_task(
        run_id=r1["run_id"],
        message="Use int.",
        state_dir=state,
        trial_log_path=tlog,
        quiet=True,
        adapter_factory=lambda: ad3,
    )
    assert r3["status"] == "READY_FOR_COORDINATOR"
    assert r3["executor"]["credits"] == pytest.approx(1.5)
    assert r3["reviewer"]["credits"] == pytest.approx(2.5)
    job = JobStore(state).load_job(r1["run_id"])
    assert [rd["round_index"] for rd in job["rounds"]] == [1, 2, 3, 4]
    assert [rd["kind"] for rd in job["rounds"]] == ["start", "reply", "reply", "review"]
    assert job["credits_summary"]["total_credits"] == pytest.approx(7.5)


def test_initial_verify_and_gate_dual_failure_with_session_returns_gate_failed_without_fix(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    events: list[dict[str, Any]] = []
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-dual-sess",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    verify_cmd = (
        "python -c \"import sys; from pathlib import Path; "
        "Path('outside.txt').write_text('rogue\\n', encoding='utf-8'); "
        "print('VERIFY_BOOM'); sys.exit(1)\""
    )
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=[verify_cmd],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 1
    assert report["fix_rounds"] == 0
    assert report["status"] == "GATE_FAILED"
    assert report["review_status"] == "NONE"
    assert report["error"]["code"] == "gate_failed"
    assert report["error"]["gate_details"]["out_of_scope_files"] == ["outside.txt"]
    assert report["touched_files"] == ["outside.txt", "src/app.py"]
    assert report["patch_path"] and Path(report["patch_path"]).is_file()
    assert report["verify"][0]["passed"] is False
    assert any("VERIFY_BOOM" in f for f in report["findings"])
    verify_gates = [e for e in events if e["event"] == "gate_checked" and e.get("stage") == "verify"]
    assert len(verify_gates) == 1 and verify_gates[0]["passed"] is False
    assert events[-1]["event"] == "completed" and events[-1]["status"] == "GATE_FAILED"


def test_initial_verify_and_gate_dual_failure_without_session_returns_gate_failed(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    events: list[dict[str, Any]] = []
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": None,
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
    ])
    verify_cmd = (
        "python -c \"import sys; from pathlib import Path; "
        "Path('src/extra.py').write_text('X = 1\\n', encoding='utf-8'); "
        "print('VERIFY_NOSESS_FAIL'); sys.exit(1)\""
    )
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        max_files_changed=1,
        verify_cmds=[verify_cmd],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 1
    assert report["fix_rounds"] == 0
    assert report["status"] == "GATE_FAILED"
    assert report["error"]["code"] == "gate_failed"
    assert report["touched_files"] == ["src/app.py", "src/extra.py"]
    assert report["patch_path"] and "src/extra.py" in Path(report["patch_path"]).read_text(encoding="utf-8")
    assert report["verify"][0]["passed"] is False
    assert any("VERIFY_NOSESS_FAIL" in f for f in report["findings"])
    verify_gates = [e for e in events if e["event"] == "gate_checked" and e.get("stage") == "verify"]
    assert len(verify_gates) == 1 and verify_gates[0]["passed"] is False
    assert events[-1]["event"] == "completed" and events[-1]["status"] == "GATE_FAILED"


def test_post_fix_verify_and_gate_dual_failure_returns_gate_failed_preserving_reviewer(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    events: list[dict[str, Any]] = []
    # First verify passes; after fix writes "a + b", verify creates an out-of-scope file and exits 1.
    verify_cmd = (
        "python -c \"import sys; from pathlib import Path; "
        "txt = Path('src/app.py').read_text(encoding='utf-8'); "
        "('a + b' in txt) and (Path('outside.txt').write_text('bad\\n', encoding='utf-8'), print('POST_FIX_BOOM'), sys.exit(1))\""
    )
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-pf-dual",
            "writes": {"src/app.py": "def add(a, b):\n    return a * b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-pf-dual",
            "response": (
                "## Findings\n- **P1 — Multiplies instead of adds**: src/app.py:2\n\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: fix operator"
            ),
            "credits": 2.0,
        },
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/*"],
        verify_cmds=[verify_cmd],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        on_event=events.append,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 3
    assert report["fix_rounds"] == 1
    assert report["status"] == "GATE_FAILED"
    assert report["review_status"] == "CHANGES_REQUESTED"
    assert report["reviewer"]["model"] == "Qwen4-Max"
    assert report["review_summary"] == "fix operator"
    assert report["error"]["code"] == "gate_failed"
    assert report["error"]["gate_details"]["out_of_scope_files"] == ["outside.txt"]
    assert report["touched_files"] == ["outside.txt", "src/app.py"]
    assert report["patch_path"] and Path(report["patch_path"]).is_file()
    assert report["verify"][0]["passed"] is False
    assert any("POST_FIX_BOOM" in f for f in report["findings"])
    verify_gates = [e for e in events if e["event"] == "gate_checked" and e.get("stage") == "verify"]
    assert [e["passed"] for e in verify_gates] == [True, False]
    assert events[-1]["event"] == "completed" and events[-1]["status"] == "GATE_FAILED"


def test_advisory_only_low_skips_fix_while_unparsed_info_keeps_conservative_fix(tmp_path: Path):
    # Case 1: LOW-only CHANGES_REQUESTED skips auto-fix and preserves verdict for Coordinator triage.
    repo_low = tmp_path / "repo_low"
    _init_repo(repo_low)
    adapter_low = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-low",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-low",
            "response": (
                "## Findings\n"
                "- **LOW — Minor naming nit**: src/app.py:1\n\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: low-priority nit only"
            ),
        },
    ])
    rep_low = run_task(
        cwd=repo_low,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_low",
        trial_log_path=tmp_path / "trial_low.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter_low,
    )
    assert len(adapter_low.calls) == 2
    assert rep_low["fix_rounds"] == 0
    assert rep_low["status"] == "READY_FOR_COORDINATOR"
    assert rep_low["review_status"] == "CHANGES_REQUESTED"
    assert rep_low["findings"] == ["- **LOW — Minor naming nit**: src/app.py:1"]

    # Case 2: INFO is not parsed as a structured finding by relaypass==1.7.1, so conservative fix still runs.
    repo_info = tmp_path / "repo_info"
    _init_repo(repo_info)
    adapter_info = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-info",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-info",
            "response": (
                "## Findings\n"
                "- **INFO — Optional note**: src/app.py:1\n\n"
                "REVIEW_VERDICT: CHANGES_REQUESTED\nREVIEW_SUMMARY: check note"
            ),
        },
        {
            "expect_model": "DeepSeek-Flash",
            "writes": {"src/app.py": "def add(a, b):\n    # noted\n    return a + b\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "response": "## Findings\n- None\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
        },
    ])
    rep_info = run_task(
        cwd=repo_info,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state_info",
        trial_log_path=tmp_path / "trial_info.jsonl",
        quiet=True,
        adapter_factory=lambda: adapter_info,
    )
    assert len(adapter_info.calls) == 4
    assert rep_info["fix_rounds"] == 1
    assert rep_info["status"] == "READY_FOR_COORDINATOR"
    assert rep_info["review_status"] == "PASS"


def test_clarification_transient_network_retry_enforces_per_attempt_budget(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-cr",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-cr",
            "response": "Review narrative without trailer.",
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-cr",
            "raise_code": "qoder_result_invalid",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "rev-cr",
                "resumable": True,
                "parsed": {"errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-cr",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: recovered after retry",
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Fix add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=tmp_path / "state",
        trial_log_path=tmp_path / "trial.jsonl",
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )
    assert len(adapter.calls) == 4
    assert adapter.calls[2]["max_turns"] == 1
    assert adapter.calls[2]["timeout"] == 90
    assert adapter.calls[3]["max_turns"] == 1
    assert adapter.calls[3]["timeout"] == 90
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["inferred_verdict"] is False


def _last_trial_row(trial_log: Path) -> dict[str, Any]:
    rows = [json.loads(ln) for ln in trial_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return rows[-1]


def test_abnormal_clarification_preserves_reviewer_credits_and_failed_round(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-clar-fail",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-clar-fail",
            "response": "Review narrative without trailer.",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-clar-fail",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": 4.0,
            "verified_effort": None,
        },
    ])
    with pytest.raises(RelayError) as exc_info:
        run_task(
            cwd=repo,
            brief="Implement add()",
            task_type="backend_and_debug",
            allow_globs=["src/app.py"],
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: adapter,
        )
    assert exc_info.value.code == "effort_unverified"
    row = _last_trial_row(trial_log)
    attempts = row["attempts"]
    assert sum(a["delta_credits"] for a in attempts) == pytest.approx(6.0)
    assert row["executor_credits"] == pytest.approx(2.0)
    assert row["reviewer_credits"] == pytest.approx(3.0)
    assert row["failed_credits"] == pytest.approx(1.0)
    assert row["total_credits"] == pytest.approx(6.0)
    job = JobStore(state_dir).load_job(row["run_id"])
    assert job["credits_summary"]["total_credits"] == pytest.approx(6.0)
    failed_rounds = [r for r in job["rounds"] if r.get("error_code") == "effort_unverified"]
    assert len(failed_rounds) == 1
    assert failed_rounds[0]["credits"] == pytest.approx(1.0)


def test_effort_verification_failure_credits_and_unknown_semantics(tmp_path: Path):
    from relaypass.store import JobStore

    def run_err(adapter: ScriptedQoderAdapter, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        repo = tmp_path / f"repo_{name}"
        _init_repo(repo)
        state_dir = tmp_path / f"state_{name}"
        trial_log = tmp_path / f"trial_{name}.jsonl"
        with pytest.raises(RelayError):
            run_task(
                cwd=repo,
                brief="Implement add()",
                task_type="backend_and_debug",
                allow_globs=["src/app.py"],
                state_dir=state_dir,
                trial_log_path=trial_log,
                quiet=True,
                adapter_factory=lambda: adapter,
            )
        row = _last_trial_row(trial_log)
        return row, JobStore(state_dir).load_job(row["run_id"])

    stage1_known = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-eff-stage1",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
            "verified_effort": "low",
        },
    ])
    row1, job1 = run_err(stage1_known, "stage1_known")
    assert row1["failed_credits"] == pytest.approx(2.0)
    assert row1["total_credits"] == pytest.approx(2.0)
    assert sum(a["delta_credits"] for a in row1["attempts"]) == pytest.approx(2.0)
    assert job1["credits_summary"]["total_credits"] == pytest.approx(2.0)

    reviewer_known = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-eff-rev",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-eff-rev",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": 3.0,
            "verified_effort": "low",
        },
    ])
    row2, job2 = run_err(reviewer_known, "reviewer_known")
    assert row2["failed_credits"] == pytest.approx(3.0)
    assert row2["total_credits"] == pytest.approx(5.0)
    assert sum(a["delta_credits"] for a in row2["attempts"]) == pytest.approx(5.0)
    assert job2["credits_summary"]["total_credits"] == pytest.approx(5.0)

    stage1_unknown = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-eff-unk",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": None,
            "verified_effort": None,
        },
    ])
    row3, job3 = run_err(stage1_unknown, "stage1_unknown")
    assert all(a["delta_credits"] is None for a in row3["attempts"])
    assert row3["failed_credits"] is None
    assert row3["total_credits"] is None
    assert job3["credits_summary"]["total_credits"] is None

    reviewer_unknown = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-eff-unk2",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": None,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-eff-unk2",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": None,
            "verified_effort": None,
        },
    ])
    row4, job4 = run_err(reviewer_unknown, "reviewer_unknown")
    assert all(a["delta_credits"] is None for a in row4["attempts"])
    assert row4["failed_credits"] is None
    assert row4["total_credits"] is None
    assert job4["credits_summary"]["total_credits"] is None


def test_normal_and_recoverable_clarification_credit_consistency(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-norm",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-norm",
            "response": "Review narrative without trailer.",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-norm",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": 4.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["reviewer"]["credits"] == pytest.approx(4.0)
    attempts_sum = sum(a["delta_credits"] for a in report["attempts"])
    assert attempts_sum == pytest.approx(6.0)
    row = _last_trial_row(trial_log)
    assert row["total_credits"] == pytest.approx(6.0)
    job = JobStore(state_dir).load_job(report["run_id"])
    assert job["credits_summary"]["total_credits"] == pytest.approx(6.0)

    repo_rec = tmp_path / "repo_rec"
    _init_repo(repo_rec)
    state_rec = tmp_path / "state_rec"
    trial_rec = tmp_path / "trial_rec.jsonl"
    recovery_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-rec",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-rec",
            "response": "Review narrative without trailer.",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-rec",
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "clarification failed",
            "raise_details": {
                "native_session_id": "rev-rec",
                "parsed": {"credits": 4.0},
            },
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-rec",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n    # fixed\n"},
            "response": "Fixed.\nRELAY_STATUS: DONE",
            "credits": 3.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-rec",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: fixed",
            "credits": 5.5,
        },
    ])
    report_rec = run_task(
        cwd=repo_rec,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_rec,
        trial_log_path=trial_rec,
        quiet=True,
        adapter_factory=lambda: recovery_adapter,
    )
    assert report_rec["status"] == "READY_FOR_COORDINATOR"
    assert report_rec["review_status"] == "PASS"
    rec_attempts_sum = sum(a["delta_credits"] for a in report_rec["attempts"])
    assert rec_attempts_sum == pytest.approx(9.0)
    assert report_rec["failed_credits"] == pytest.approx(1.0)
    rec_row = _last_trial_row(trial_rec)
    assert rec_row["failed_credits"] == pytest.approx(1.0)
    assert rec_row["total_credits"] == pytest.approx(9.0)
    rec_job = JobStore(state_rec).load_job(report_rec["run_id"])
    assert rec_job["credits_summary"]["total_credits"] == pytest.approx(9.0)


def test_transient_network_retry_records_partial_credits(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "ds-net",
                "resumable": True,
                "parsed": {"credits": 1.5, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-net",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.5,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-net",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 3.0,
        },
    ])
    report = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: adapter,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert sum(a["delta_credits"] for a in report["attempts"]) == pytest.approx(5.5)
    assert report["failed_credits"] == pytest.approx(1.5)
    assert report["executor"]["credits"] == pytest.approx(1.0)
    assert report["reviewer"]["credits"] == pytest.approx(3.0)
    row = _last_trial_row(trial_log)
    assert row["total_credits"] == pytest.approx(5.5)
    job = JobStore(state_dir).load_job(report["run_id"])
    assert job["credits_summary"]["total_credits"] == pytest.approx(5.5)

    repo_clar = tmp_path / "repo_clar"
    _init_repo(repo_clar)
    state_clar = tmp_path / "state_clar"
    trial_clar = tmp_path / "trial_clar.jsonl"
    clar_adapter = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-cnet",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 2.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-cnet",
            "response": "Review narrative without trailer.",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-cnet",
            "raise_code": "qoder_nonzero_exit",
            "raise_msg": "qodercli failed",
            "raise_details": {
                "native_session_id": "rev-cnet",
                "resumable": True,
                "parsed": {"credits": 3.4, "errors": ["connect EACCES 127.0.0.1:443"]},
            },
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-cnet",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: recovered",
            "credits": 4.0,
        },
    ])
    clar_report = run_task(
        cwd=repo_clar,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_clar,
        trial_log_path=trial_clar,
        quiet=True,
        transient_retry_delay=0.0,
        adapter_factory=lambda: clar_adapter,
    )
    assert clar_report["status"] == "READY_FOR_COORDINATOR"
    assert clar_report["review_status"] == "PASS"
    assert sum(a["delta_credits"] for a in clar_report["attempts"]) == pytest.approx(6.0)
    assert clar_report["failed_credits"] == pytest.approx(0.4)
    clar_row = _last_trial_row(trial_clar)
    assert clar_row["total_credits"] == pytest.approx(6.0)
    clar_job = JobStore(state_clar).load_job(clar_report["run_id"])
    assert clar_job["credits_summary"]["total_credits"] == pytest.approx(6.0)


def test_multi_reply_trial_metrics_record_incremental_credits(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-multi",
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 2.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"

    reply1 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-multi",
            "response": "Still need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: still which?",
            "credits": 3.5,
        },
    ])
    second = reply_task(
        run_id=initial["run_id"],
        message="Still deciding.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: reply1,
    )
    assert second["status"] == "NEED_INPUT"

    reply2 = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-multi",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Done.\nRELAY_STATUS: DONE",
            "credits": 5.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-multi",
            "response": "Review narrative without trailer.",
            "credits": 3.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "expect_resume": "rev-multi",
            "response": "REVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "credits": 4.0,
        },
    ])
    third = reply_task(
        run_id=initial["run_id"],
        message="Use addition.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: reply2,
    )
    assert third["status"] == "READY_FOR_COORDINATOR"
    assert third["review_status"] == "PASS"

    rows = [json.loads(ln) for ln in trial_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [r["total_credits"] for r in rows] == [pytest.approx(2.0), pytest.approx(1.5), pytest.approx(5.5)]
    assert load_trial_stats(trial_log)["total_credits"] == pytest.approx(9.0)
    job = JobStore(state_dir).load_job(initial["run_id"])
    assert job["credits_summary"]["total_credits"] == pytest.approx(9.0)


def test_reply_restore_clears_stale_patch_without_touching_siblings(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    original = (repo / "src" / "app.py").read_bytes().decode("utf-8")
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    sibling_dir = state_dir / "jobs" / "qoder-sibling"
    sibling_dir.mkdir(parents=True)
    sibling_patch = sibling_dir / "changes.patch"
    sibling_patch.write_text("sibling-patch-content\n", encoding="utf-8")

    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-patch",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 1.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"
    run_dir = state_dir / "jobs" / initial["run_id"]
    patch_file = run_dir / "changes.patch"
    assert patch_file.is_file()
    assert initial["patch_path"] is not None
    assert Path(initial["patch_path"]).resolve() == patch_file.resolve()
    job_before = JobStore(state_dir).load_job(initial["run_id"])
    assert job_before["patch_path"] is not None
    assert Path(job_before["patch_path"]).resolve() == patch_file.resolve()
    round1_response = run_dir / "rounds" / "round_01" / "response.md"
    assert round1_response.is_file()

    second = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-patch",
            "writes": {"src/app.py": original},
            "response": "Restored.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-patch",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 1.0,
        },
    ])
    report = reply_task(
        run_id=initial["run_id"],
        message="Restore original file.",
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: second,
    )
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["touched_files"] == []
    assert report["patch_path"] is None
    job_after = JobStore(state_dir).load_job(initial["run_id"])
    assert job_after["touched_files"] == []
    assert job_after["patch_path"] is None
    assert not patch_file.exists()
    assert round1_response.is_file()
    assert sibling_patch.is_file()
    assert sibling_patch.read_text(encoding="utf-8") == "sibling-patch-content\n"


def test_unhandled_error_after_reply_restore_clears_stale_patch(tmp_path: Path):
    from relaypass.store import JobStore

    repo = tmp_path / "repo"
    _init_repo(repo)
    original = (repo / "src" / "app.py").read_bytes().decode("utf-8")
    state_dir = tmp_path / "state"
    trial_log = tmp_path / "trial.jsonl"
    first = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "session_id": "ds-err",
            "writes": {"src/app.py": "def add(a, b):\n    return a + b\n"},
            "response": "Need input.\nRELAY_STATUS: NEED_INPUT\nRELAY_QUESTION: which?",
            "credits": 1.0,
        },
    ])
    initial = run_task(
        cwd=repo,
        brief="Implement add()",
        task_type="backend_and_debug",
        allow_globs=["src/app.py"],
        state_dir=state_dir,
        trial_log_path=trial_log,
        quiet=True,
        adapter_factory=lambda: first,
    )
    assert initial["status"] == "NEED_INPUT"
    run_dir = state_dir / "jobs" / initial["run_id"]
    patch_file = run_dir / "changes.patch"
    assert patch_file.is_file()

    second = ScriptedQoderAdapter([
        {
            "expect_model": "DeepSeek-Flash",
            "expect_resume": "ds-err",
            "writes": {"src/app.py": original},
            "response": "Restored.\nRELAY_STATUS: DONE",
            "credits": 1.0,
        },
        {
            "expect_model": "Qwen4-Max",
            "session_id": "rev-err",
            "response": "LGTM.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: clean",
            "credits": 1.0,
            "verified_effort": None,
        },
    ])
    with pytest.raises(RelayError) as exc_info:
        reply_task(
            run_id=initial["run_id"],
            message="Restore original file.",
            state_dir=state_dir,
            trial_log_path=trial_log,
            quiet=True,
            adapter_factory=lambda: second,
        )
    assert exc_info.value.code == "effort_unverified"
    job = JobStore(state_dir).load_job(initial["run_id"])
    assert job["touched_files"] == []
    assert job["patch_path"] is None
    assert not patch_file.exists()
