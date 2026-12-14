"""Real end-to-end CLI smoke tests and refactoring invariant tests for relaypass-Qoder."""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from relaypass.store import JobStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]
INSTALLED_SMOKE = os.environ.get("RELAYPASS_QODER_WHEEL_SMOKE") == "1"

_BUGGY_APP = "def add(a, b):\n    return a - b\n"
_FIXED_APP = "def add(a, b):\n    return a + b\n"

_FAKE_QODER_SHIM = r'''
import argparse
import json
import os
import sys
import uuid
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="")
    parser.add_argument("--reasoning-effort", default="")
    parser.add_argument("--tools", default="")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--resume", default=None)
    parser.add_argument("--context-window", type=int, default=None)
    args, _unknown = parser.parse_known_args()

    config_path = Path(__file__).resolve().parent / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    behavior = config.get("behavior", "fix")

    sys.stdin.read()

    tools = [tool.strip() for tool in (args.tools or "").split(",") if tool.strip()]
    is_worker = "Write" in tools or "Edit" in tools
    cwd = Path(args.cwd or os.getcwd())
    sid = args.resume or str(uuid.uuid4())
    model = args.model or "DeepSeek-Flash"
    effort = args.reasoning_effort

    qoder_home = Path(os.environ["QODER_CONFIG_DIR"])
    transcript = qoder_home / "projects" / "smoke" / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    runtime_config = {"type": "runtime-config", "model": model, "reasoningEffort": effort}
    if args.context_window is not None:
        runtime_config["contextWindow"] = args.context_window
    transcript.write_text(json.dumps(runtime_config, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")

    if is_worker:
        if behavior == "need_input_then_fix":
            if not args.resume:
                response_text = (
                    "Need clarification before editing.\n"
                    "RELAY_STATUS: NEED_INPUT\n"
                    "RELAY_QUESTION: Should add return a + b?\n"
                )
            else:
                expected = config.get("expected_resume")
                if expected and args.resume != expected:
                    sys.stderr.write(f"resume mismatch: {args.resume} != {expected}\n")
                    return 9
                (cwd / "src" / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n"
                )
                response_text = "Applied fix.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: returned a + b"
        elif behavior == "verify_fail_fix":
            if args.resume:
                (cwd / "src" / "app.py").write_text(
                    "def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n"
                )
                response_text = "Fixed verification failure.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: returned a + b"
            else:
                (cwd / "src" / "app.py").write_text(
                    "def add(a, b):\n    return a * b\n", encoding="utf-8", newline="\n"
                )
                response_text = "Implemented add.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: implemented add"
        else:
            (cwd / "src" / "app.py").write_text(
                "def add(a, b):\n    return a + b\n", encoding="utf-8", newline="\n"
            )
            response_text = "Fixed add.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed add"
    else:
        response_text = "## Findings\n- None\n\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: verified fix"

    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": model,
            "permissionMode": "dont_ask",
            "tools": tools,
            "cwd": str(cwd),
        },
        {
            "type": "assistant",
            "message": {"id": "msg_1", "content": [{"type": "text", "text": response_text}]},
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "num_turns": 1,
            "total_credits": 0.25,
            "duration_api_ms": 50,
            "result": response_text,
            "permission_denials": [],
        },
    ]
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError, OSError):
        pass
    for event in events:
        sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "smoke@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Smoke Test"], check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text(_BUGGY_APP, encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _write_fake_qoder_binary(
    tmp_path: Path,
    *,
    behavior: str = "fix",
    expected_resume: str | None = None,
) -> Path:
    bin_dir = tmp_path / "fake-qoder-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim_py = bin_dir / "qodercli_shim.py"
    shim_py.write_text(_FAKE_QODER_SHIM, encoding="utf-8", newline="\n")
    config_path = bin_dir / "config.json"
    config_path.write_text(
        json.dumps({"behavior": behavior, "expected_resume": expected_resume}),
        encoding="utf-8",
        newline="\n",
    )
    if os.name == "nt":
        wrapper = bin_dir / "qodercli.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{shim_py}" %*\n', encoding="utf-8")
        return wrapper
    wrapper = bin_dir / "qodercli"
    wrapper.write_text(f"#!{sys.executable}\n" + _FAKE_QODER_SHIM, encoding="utf-8", newline="\n")
    wrapper.chmod(0o755)
    return wrapper


def _update_shim_config(wrapper: Path, **updates: object) -> None:
    config_path = wrapper.parent / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.update(updates)
    config_path.write_text(json.dumps(config), encoding="utf-8", newline="\n")


def _child_env(qoder_config_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    if INSTALLED_SMOKE:
        env.pop("PYTHONPATH", None)
    else:
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(PROJECT_ROOT) + (os.pathsep + existing if existing else "")
    env["QODER_CONFIG_DIR"] = str(qoder_config_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_cli(
    args: list[object],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if INSTALLED_SMOKE:
        name = "relaypass-qoder.exe" if os.name == "nt" else "relaypass-qoder"
        entry = Path(sys.executable).with_name(name)
        assert entry.is_file(), f"Missing installed console script: {entry}"
        command = [str(entry)]
    else:
        command = [sys.executable, "-m", "relaypass_qoder.cli"]
    return subprocess.run(
        [*command, *map(str, args)],
        cwd=cwd or (Path.cwd() if INSTALLED_SMOKE else PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


def _parse_ndjson(text: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _fix_verify_cmd() -> str:
    return (
        f'"{sys.executable}" -c "import sys; sys.path.insert(0, \'src\'); '
        'import app; assert app.add(2, 3) == 5"'
    )


def test_cli_version_routes_and_packaged_prompts(tmp_path: Path):
    import relaypass_qoder
    from relaypass_qoder.router import _load_prompt_template

    if INSTALLED_SMOKE:
        assert not Path(relaypass_qoder.__file__).resolve().is_relative_to(PROJECT_ROOT)
    env = _child_env(tmp_path / "qoder-home")
    version = _run_cli(["--version"], env=env)
    assert version.returncode == 0, version.stderr
    assert f"relaypass-qoder {relaypass_qoder.__version__}" in version.stdout
    routes = _run_cli(["routes"], env=env)
    assert routes.returncode == 0, routes.stderr
    payload = json.loads(routes.stdout)
    assert payload["policy"]["max_concurrent"] == 6
    assert "DeepSeek-Flash" in payload["models"]
    assert "RELAY_STATUS" in _load_prompt_template("executor.md")
    assert "REVIEW_VERDICT" in _load_prompt_template("reviewer.md")


def test_cli_smoke_run_verify_review_stats_and_prune_end_to_end(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = state_dir / "trial_metrics.jsonl"
    env = _child_env(tmp_path / "qoder-home")
    binary = _write_fake_qoder_binary(tmp_path, behavior="fix")

    proc = _run_cli(
        [
            "run",
            "--cwd", repo,
            "--task-type", "backend_and_debug",
            "--brief", "Fix add() in src/app.py so it returns a + b",
            "--state-dir", state_dir,
            "--trial-log", trial_log,
            "--binary", binary,
            "--allow", "src/app.py",
            "--verify-cmd", _fix_verify_cmd(),
            "--stream-events",
            "--no-auto-prune",
        ],
        env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["first_pass_ok"] is True
    assert report["executor"]["verified_effort"] == "high"
    assert report["reviewer"]["verified_effort"] == "high"
    assert report["touched_files"] == ["src/app.py"]
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == _FIXED_APP

    events = _parse_ndjson(proc.stderr)
    event_names = [event["event"] for event in events]
    for required in ("worker_started", "verify_completed", "review_completed", "completed"):
        assert required in event_names
    assert events[-1]["event"] == "completed"
    assert events[-1]["status"] == "READY_FOR_COORDINATOR"

    run_id = str(report["run_id"])
    store = JobStore(state_dir)
    job_path = store.job_file(run_id)
    assert job_path.is_file()
    assert json.loads(job_path.read_text(encoding="utf-8"))["state"] == "ready_for_final_review"
    assert Path(report["cwd"]).resolve() == repo.resolve()
    run_dir = Path(report["artifacts"]["run_dir"])
    assert run_dir.resolve() == job_path.parent.resolve()
    assert Path(report["patch_path"]).resolve().is_file()
    assert (run_dir / "changes.patch").is_file()
    assert (run_dir / "relay_report.json").is_file()
    assert trial_log.is_file()
    trial_rows = [line for line in trial_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(trial_rows) == 1
    assert json.loads(trial_rows[0])["status"] == "READY_FOR_COORDINATOR"

    stats = _run_cli(["stats", "--trial-log", trial_log], env=env)
    assert stats.returncode == 0, stats.stderr + stats.stdout
    stats_payload = json.loads(stats.stdout)
    assert stats_payload["total_runs"] == 1
    assert stats_payload["ready_count"] == 1

    prune = _run_cli(["prune", "--state-dir", state_dir, "--keep-last", "20", "--dry-run"], env=env)
    assert prune.returncode == 0, prune.stderr + prune.stdout
    prune_payload = json.loads(prune.stdout)
    assert prune_payload["dry_run"] is True
    assert prune_payload["errors"] == []


def test_cli_smoke_need_input_and_reply_resume_end_to_end(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = state_dir / "trial_metrics.jsonl"
    env = _child_env(tmp_path / "qoder-home")
    binary = _write_fake_qoder_binary(tmp_path, behavior="need_input_then_fix")

    first = _run_cli(
        [
            "run",
            "--cwd", repo,
            "--task-type", "backend_and_debug",
            "--brief", "Fix add() in src/app.py",
            "--state-dir", state_dir,
            "--trial-log", trial_log,
            "--binary", binary,
            "--allow", "src/app.py",
            "--verify-cmd", _fix_verify_cmd(),
            "--stream-events",
            "--no-auto-prune",
        ],
        env=env,
    )
    assert first.returncode == 2, first.stderr + first.stdout
    first_report = json.loads(first.stdout)
    assert first_report["status"] == "NEED_INPUT"
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == _BUGGY_APP

    run_id = str(first_report["run_id"])
    job = JobStore(state_dir).load_job(run_id)
    session_id = str(job["native_session_id"])
    uuid.UUID(session_id)
    _update_shim_config(binary, expected_resume=session_id)

    second = _run_cli(
        [
            "reply", run_id,
            "--message", "Yes, return a + b",
            "--state-dir", state_dir,
            "--trial-log", trial_log,
            "--binary", binary,
            "--stream-events",
            "--no-auto-prune",
        ],
        env=env,
    )
    assert second.returncode == 0, second.stderr + second.stdout
    reply_report = json.loads(second.stdout)
    assert reply_report["status"] == "READY_FOR_COORDINATOR"
    assert reply_report["review_status"] == "PASS"
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == _FIXED_APP
    reply_events = _parse_ndjson(second.stderr)
    assert any(event["event"] == "worker_started" and event.get("resuming") is True for event in reply_events)


def test_cli_smoke_ops_subcommands_end_to_end(tmp_path: Path):
    repo = tmp_path / "ws"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text(_BUGGY_APP, encoding="utf-8", newline="\n")
    env = _child_env(tmp_path / "qoder-home")

    outline = _run_cli(["ops", "outline", "--cwd", repo, "src/app.py"], env=env)
    assert outline.returncode == 0, outline.stderr + outline.stdout
    assert "=== src/app.py ===" in outline.stdout
    assert "def add(a, b):" in outline.stdout

    read = _run_cli(["ops", "read", "--cwd", repo, "src/app.py:1-2"], env=env)
    assert read.returncode == 0, read.stderr + read.stdout
    assert "=== src/app.py (lines 1-2 of 2) ===" in read.stdout
    assert "1 | def add(a, b):" in read.stdout
    assert "2 |     return a - b" in read.stdout

    verify = _run_cli(
        ["ops", "verify", "--cwd", repo, "--", sys.executable, "-c", "print('smoke-ok')"],
        env=env,
    )
    assert verify.returncode == 0, verify.stderr + verify.stdout
    assert "smoke-ok" in verify.stdout
    assert "exit_code: 0" in verify.stdout
    assert "truncated: false" in verify.stdout


def test_verify_fail_with_clean_gate_triggers_fix_round_and_reverify(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    state_dir = tmp_path / "state"
    trial_log = state_dir / "trial_metrics.jsonl"
    env = _child_env(tmp_path / "qoder-home")
    binary = _write_fake_qoder_binary(tmp_path, behavior="verify_fail_fix")

    proc = _run_cli(
        [
            "run",
            "--cwd", repo,
            "--task-type", "backend_and_debug",
            "--brief", "Fix add() in src/app.py",
            "--state-dir", state_dir,
            "--trial-log", trial_log,
            "--binary", binary,
            "--allow", "src/app.py",
            "--verify-cmd", _fix_verify_cmd(),
            "--stream-events",
            "--no-auto-prune",
        ],
        env=env,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout)
    assert report["status"] == "READY_FOR_COORDINATOR"
    assert report["review_status"] == "PASS"
    assert report["fix_rounds"] == 1
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == _FIXED_APP

    events = _parse_ndjson(proc.stderr)
    fix_events = [event for event in events if event["event"] == "fix_round_started"]
    assert len(fix_events) == 1
    assert fix_events[0]["reason"] == "verify_failed"
    verify_events = [event for event in events if event["event"] == "verify_completed"]
    assert [event["passed"] for event in verify_events] == [False, True]


def test_refactored_architecture_invariants():
    router_path = PROJECT_ROOT / "relaypass_qoder" / "router.py"
    source = router_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert sum(isinstance(node, ast.Nonlocal) for node in ast.walk(tree)) == 0

    run_task_node = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_task"),
        None,
    )
    assert run_task_node is not None, "top-level run_task() definition missing from router.py"
    nested_defs = 0
    for statement in run_task_node.body:
        nested_defs += sum(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(statement)
        )
    assert nested_defs == 0
    assert len(source.splitlines()) <= 650

    for module_name in (
        "context",
        "executor",
        "prompt_builder",
        "recovery",
        "reporting",
        "reviewer",
        "router",
        "telemetry",
        "verification",
    ):
        module = importlib.import_module(f"relaypass_qoder.{module_name}")
        assert module.__name__ == f"relaypass_qoder.{module_name}"

    router = importlib.import_module("relaypass_qoder.router")
    for symbol in (
        "run_task",
        "reply_task",
        "load_trial_stats",
        "_load_prompt_template",
        "_parse_qoder_review",
        "QoderAdapter",
        "run_verify_commands",
        "prune_jobs",
        "_append_trial_metric",
    ):
        assert symbol in router.__all__
        assert hasattr(router, symbol)
