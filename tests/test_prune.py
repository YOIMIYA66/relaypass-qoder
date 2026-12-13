"""Behavioral tests for safe manual and automatic job retention pruning."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from relaypass.adapters.base import BackendAdapter
from relaypass.core import RelayError, RoundResult

from relaypass_qoder.cli import main as cli_main
from relaypass_qoder.config import load_profile, package_root
from relaypass_qoder.prune import prune_jobs
from relaypass_qoder.router import run_task

NOW = 1_800_000_000.0
DAY = 86400.0


def _make_job(
    state_dir: Path,
    run_id: str,
    mtime: float,
    *,
    payload: bytes = b"payload",
    job: dict[str, Any] | None = None,
    malformed_job: bool = False,
) -> Path:
    job_dir = state_dir / "jobs" / run_id
    job_dir.mkdir(parents=True)
    (job_dir / "payload.bin").write_bytes(payload)
    if job is not None:
        (job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8", newline="\n")
        os.utime(job_dir / "job.json", (mtime, mtime))
    elif malformed_job:
        (job_dir / "job.json").write_text("{not-json", encoding="utf-8", newline="\n")
        os.utime(job_dir / "job.json", (mtime, mtime))
    os.utime(job_dir, (mtime, mtime))
    return job_dir


def test_prune_validates_policy_and_missing_jobs_is_a_noop(tmp_path: Path):
    for kwargs in (
        {"keep_last": None, "max_age_days": None},
        {"keep_last": True, "max_age_days": None},
        {"keep_last": -1, "max_age_days": None},
        {"keep_last": None, "max_age_days": False},
        {"keep_last": None, "max_age_days": -0.1},
        {"keep_last": None, "max_age_days": float("nan")},
    ):
        with pytest.raises(RelayError) as exc:
            prune_jobs(tmp_path / "state", **kwargs)
        assert exc.value.code == "invalid_prune_policy"

    state_dir = tmp_path / "missing-state"
    result = prune_jobs(state_dir)
    assert result["total_scanned"] == 0
    assert result["pruned_count"] == 0
    assert result["kept_count"] == 0
    assert result["pruned_run_ids"] == []
    assert not state_dir.exists()


def test_count_only_pruning_keeps_newest_jobs(tmp_path: Path):
    state = tmp_path / "state"
    _make_job(state, "newest", NOW - 100)
    _make_job(state, "middle", NOW - 200)
    _make_job(state, "oldest", NOW - 300)

    result = prune_jobs(state, keep_last=2, max_age_days=None, now=NOW)

    assert result["pruned_run_ids"] == ["oldest"]
    assert result["pruned_count"] == 1
    assert result["kept_count"] == 2
    assert not (state / "jobs" / "oldest").exists()
    assert (state / "jobs" / "newest").is_dir()
    assert (state / "jobs" / "middle").is_dir()


def test_age_only_pruning_includes_exact_age_boundary(tmp_path: Path):
    state = tmp_path / "state"
    _make_job(state, "recent", NOW - 6 * DAY)
    _make_job(state, "boundary", NOW - 7 * DAY)
    _make_job(state, "old", NOW - 8 * DAY)

    result = prune_jobs(state, keep_last=None, max_age_days=7, now=NOW)

    assert result["pruned_run_ids"] == ["boundary", "old"]
    assert (state / "jobs" / "recent").is_dir()
    assert not (state / "jobs" / "boundary").exists()
    assert not (state / "jobs" / "old").exists()


def test_combined_policy_prunes_by_age_before_count_limit(tmp_path: Path):
    state = tmp_path / "state"
    _make_job(state, "fresh", NOW - DAY)
    _make_job(state, "expired", NOW - 8 * DAY)

    result = prune_jobs(state, keep_last=20, max_age_days=7, now=NOW)

    assert result["pruned_run_ids"] == ["expired"]
    assert result["kept_count"] == 1


def test_dry_run_predicts_ids_and_bytes_without_deleting(tmp_path: Path):
    state = tmp_path / "state"
    _make_job(state, "new", NOW - 100, payload=b"1234")
    _make_job(state, "old", NOW - 200, payload=b"123456")

    preview = prune_jobs(state, keep_last=0, max_age_days=None, dry_run=True, now=NOW)

    assert preview["pruned_run_ids"] == ["new", "old"]
    assert preview["freed_bytes"] == 10
    assert preview["pruned_count"] == 2
    assert (state / "jobs" / "new" / "payload.bin").read_bytes() == b"1234"
    assert (state / "jobs" / "old" / "payload.bin").read_bytes() == b"123456"

    actual = prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)
    assert actual["pruned_run_ids"] == preview["pruned_run_ids"]
    assert actual["freed_bytes"] == preview["freed_bytes"]


def test_active_and_excluded_jobs_are_never_deleted(tmp_path: Path):
    state = tmp_path / "state"
    active = _make_job(state, "active-run", NOW - 100)
    excluded = _make_job(state, "excluded-run", NOW - 200)
    disposable = _make_job(state, "disposable-run", NOW - 300)
    (state / "active.json").write_text(
        json.dumps({"active-run": {"pid": 123}}), encoding="utf-8", newline="\n"
    )

    result = prune_jobs(
        state,
        keep_last=0,
        max_age_days=None,
        exclude_run_ids=("excluded-run",),
        now=NOW,
    )

    assert active.is_dir()
    assert excluded.is_dir()
    assert not disposable.exists()
    assert result["skipped"]["active"] == ["active-run"]
    assert result["skipped"]["excluded"] == ["excluded-run"]


def test_corrupt_active_slots_fail_closed_without_deleting(tmp_path: Path):
    state = tmp_path / "state"
    job = _make_job(state, "completed", NOW - 100)
    active_path = state / "active.json"
    active_path.write_text("{broken", encoding="utf-8", newline="\n")

    with pytest.raises(RelayError) as exc:
        prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)

    assert exc.value.code == "active_slots_unreadable"
    assert job.is_dir()
    assert active_path.read_text(encoding="utf-8") == "{broken"


def test_live_worktree_is_protected_but_stale_worktree_can_be_pruned(tmp_path: Path):
    state = tmp_path / "state"
    worktree = tmp_path / "live-worktree"
    worktree.mkdir()
    live = _make_job(state, "live", NOW - 100, job={"worktree_path": str(worktree)})
    stale = _make_job(
        state,
        "stale",
        NOW - 200,
        job={"worktree_path": str(tmp_path / "removed-worktree")},
    )

    result = prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)

    assert live.is_dir()
    assert not stale.exists()
    assert result["skipped"]["live_worktree"] == ["live"]


def test_recent_malformed_job_is_skipped_but_old_one_is_pruned(tmp_path: Path):
    state = tmp_path / "state"
    recent = _make_job(state, "recent-bad", NOW - 100, malformed_job=True)
    old = _make_job(state, "old-bad", NOW - 1000, malformed_job=True)

    result = prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)

    assert recent.is_dir()
    assert not old.exists()
    assert result["skipped"]["recent_unreadable"] == ["recent-bad"]


def test_protected_state_files_worktrees_and_symlinks_are_untouched(tmp_path: Path):
    state = tmp_path / "state"
    job = _make_job(state, "disposable", NOW - 100)
    active_path = state / "active.json"
    active_path.write_text("{}", encoding="utf-8", newline="\n")
    metrics_path = state / "trial_metrics.jsonl"
    metrics_path.write_text("keep-me\n", encoding="utf-8", newline="\n")
    guard_path = state / "active.lock.guard"
    guard_path.write_text("guard", encoding="utf-8")
    worktree_file = state / "worktrees" / "live" / "file.txt"
    worktree_file.parent.mkdir(parents=True)
    worktree_file.write_text("keep", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    symlink = state / "jobs" / "linked"
    try:
        symlink.symlink_to(outside, target_is_directory=True)
    except OSError:
        symlink = None

    result = prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)

    assert not job.exists()
    assert active_path.read_text(encoding="utf-8") == "{}"
    assert metrics_path.read_text(encoding="utf-8") == "keep-me\n"
    assert guard_path.read_text(encoding="utf-8") == "guard"
    assert worktree_file.read_text(encoding="utf-8") == "keep"
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    if symlink is not None:
        assert symlink.is_symlink()
        assert result["skipped"]["symlink"] == ["linked"]


def test_rmtree_failure_is_reported_and_other_candidates_continue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import relaypass_qoder.prune as prune_module

    state = tmp_path / "state"
    failed = _make_job(state, "a-new", NOW - 100)
    removed = _make_job(state, "b-old", NOW - 200)
    real_rmtree = prune_module.shutil.rmtree

    def flaky_rmtree(path: Path, **kwargs: Any) -> None:
        if Path(path).name == "a-new":
            raise OSError("simulated deletion failure")
        real_rmtree(path, **kwargs)

    monkeypatch.setattr(prune_module.shutil, "rmtree", flaky_rmtree)
    result = prune_jobs(state, keep_last=0, max_age_days=None, now=NOW)

    assert failed.is_dir()
    assert not removed.exists()
    assert result["pruned_run_ids"] == ["b-old"]
    assert result["kept_count"] == 1
    assert result["errors"] == [{"run_id": "a-new", "error": "simulated deletion failure"}]


def _invoke_prune(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = cli_main(["prune", *args])
    return rc, json.loads(capsys.readouterr().out)


def test_cli_prune_uses_profile_defaults_when_both_limits_are_omitted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    now = time.time()
    for index in range(21):
        _make_job(state, f"job-{index:02d}", now - index * 10)
    profile_path = package_root() / "profiles" / "qoder-cn-flagships.toml"

    rc, result = _invoke_prune(
        ["--state-dir", str(state), "--profile-file", str(profile_path), "--pretty"],
        capsys,
    )

    assert rc == 0
    assert result["keep_last"] == 20
    assert result["max_age_days"] == 7
    assert result["pruned_run_ids"] == ["job-20"]
    assert not (state / "jobs" / "job-20").exists()


def test_cli_prune_explicit_keep_last_disables_age_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    now = time.time()
    for index in range(3):
        _make_job(state, f"job-{index}", now - (8 + index) * DAY)

    rc, result = _invoke_prune(["--state-dir", str(state), "--keep-last", "2"], capsys)

    assert rc == 0
    assert result["keep_last"] == 2
    assert result["max_age_days"] is None
    assert result["pruned_run_ids"] == ["job-2"]
    assert (state / "jobs" / "job-0").is_dir()
    assert (state / "jobs" / "job-1").is_dir()


@pytest.mark.parametrize("age_flag", ["--older-than-days", "--max-age-days"])
def test_cli_prune_explicit_age_disables_count_limit(
    age_flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    now = time.time()
    _make_job(state, "fresh", now - DAY)
    _make_job(state, "expired", now - 8 * DAY)

    rc, result = _invoke_prune(["--state-dir", str(state), age_flag, "7"], capsys)

    assert rc == 0
    assert result["keep_last"] is None
    assert result["max_age_days"] == 7
    assert result["pruned_run_ids"] == ["expired"]
    assert (state / "jobs" / "fresh").is_dir()


def test_cli_prune_dry_run_preserves_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    state = tmp_path / "state"
    _make_job(state, "one", NOW - 100)
    _make_job(state, "two", NOW - 200)

    rc, result = _invoke_prune(
        ["--state-dir", str(state), "--keep-last", "0", "--dry-run", "--pretty"],
        capsys,
    )

    assert rc == 0
    assert result["dry_run"] is True
    assert result["pruned_count"] == 2
    assert (state / "jobs" / "one").is_dir()
    assert (state / "jobs" / "two").is_dir()


def test_legacy_profile_defaults_and_routes_prune_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    source = package_root() / "profiles" / "qoder-cn-flagships.toml"
    legacy_text = source.read_text(encoding="utf-8").replace(
        "auto_prune = true\nprune_keep_last = 20\nprune_max_age_days = 7\n",
        "",
    )
    legacy_path = tmp_path / "legacy.toml"
    legacy_path.write_text(legacy_text, encoding="utf-8", newline="\n")

    profile = load_profile(legacy_path)
    assert profile.policy.auto_prune is True
    assert profile.policy.prune_keep_last == 20
    assert profile.policy.prune_max_age_days == 7

    rc = cli_main(["routes", "--profile-file", str(legacy_path)])
    output = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert output["policy"]["auto_prune"] is True
    assert output["policy"]["prune_keep_last"] == 20
    assert output["policy"]["prune_max_age_days"] == 7


class SuccessfulQoderAdapter(BackendAdapter):
    name = "qoder"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        return {"available": True, "models": []}

    def resolve_model(self, model, effort, *, role, allow_opaque=False, binary=None):
        return model, effort

    def run_round(
        self,
        *,
        round_dir: Path,
        model: str,
        effort: str | None,
        role: str,
        **kwargs: Any,
    ) -> RoundResult:
        return RoundResult(
            backend="qoder",
            model=model,
            effort=effort,
            role=role,
            native_session_id="prune-test-session",
            response_text="Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: ok",
            exit_code=0,
            duration_ms=1,
            credits=0.0,
            verified_effort=effort,
            warnings=[],
        )


def _run_explore(
    tmp_path: Path,
    state: Path,
    run_id: str,
    *,
    auto_prune: bool | None = None,
    quiet: bool = True,
) -> dict[str, Any]:
    repo = tmp_path / f"repo-{run_id}"
    repo.mkdir()
    return run_task(
        cwd=repo,
        brief="Inspect repository",
        task_type="explore_and_spec",
        allow_non_git=True,
        state_dir=state,
        trial_log_path=tmp_path / f"{run_id}-trial.jsonl",
        run_id=run_id,
        auto_prune=auto_prune,
        quiet=quiet,
        adapter_factory=SuccessfulQoderAdapter,
    )


def test_run_task_auto_prunes_after_slot_release_and_excludes_current_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import relaypass_qoder.router as router_module

    state = tmp_path / "state"
    old = _make_job(state, "old-run", time.time() - 8 * DAY)
    real_prune = router_module.prune_jobs
    calls: list[dict[str, Any]] = []

    def recording_prune(state_dir: Path, **kwargs: Any) -> dict[str, Any]:
        active = json.loads((state_dir / "active.json").read_text(encoding="utf-8"))
        assert "current-run" not in active
        calls.append(kwargs)
        return real_prune(state_dir, **kwargs)

    monkeypatch.setattr(router_module, "prune_jobs", recording_prune)
    report = _run_explore(tmp_path, state, "current-run", quiet=False)

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert not old.exists()
    assert (state / "jobs" / "current-run").is_dir()
    assert calls == [{"keep_last": 20, "max_age_days": 7, "exclude_run_ids": ("current-run",)}]
    assert "auto-pruned 1 job(s)" in capsys.readouterr().err


def test_run_task_auto_prune_false_disables_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import relaypass_qoder.router as router_module

    state = tmp_path / "state"
    old = _make_job(state, "old-run", time.time() - 8 * DAY)

    def unexpected_prune(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("auto-prune must be disabled")

    monkeypatch.setattr(router_module, "prune_jobs", unexpected_prune)
    report = _run_explore(tmp_path, state, "current-run", auto_prune=False)

    assert report["status"] == "READY_FOR_COORDINATOR"
    assert old.is_dir()


def test_run_task_ignores_auto_prune_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import relaypass_qoder.router as router_module

    def failing_prune(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("simulated prune crash")

    monkeypatch.setattr(router_module, "prune_jobs", failing_prune)
    report = _run_explore(tmp_path, tmp_path / "state", "current-run")

    assert report["status"] == "READY_FOR_COORDINATOR"


def test_cli_no_auto_prune_threads_explicit_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import relaypass_qoder.cli as cli_module

    captured: dict[str, Any] = {}

    def fake_run_task(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"status": "READY_FOR_COORDINATOR"}

    monkeypatch.setattr(cli_module, "run_task", fake_run_task)
    rc = cli_main([
        "run",
        "--cwd",
        str(tmp_path),
        "--brief",
        "test",
        "--no-auto-prune",
    ])

    assert rc == 0
    assert captured["auto_prune"] is False
