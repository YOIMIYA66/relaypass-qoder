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
from relaypass_qoder.prune import (
    prune_jobs,
    prune_qoder_orphan_logs,
    prune_qoder_orphan_transcripts,
)
from relaypass_qoder.router import run_task

NOW = 1_800_000_000.0
DAY = 86400.0


@pytest.fixture(autouse=True)
def _isolate_qoder_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Never let auto-prune hooks touch the real ~/.qoder during tests.
    monkeypatch.setenv("QODER_CONFIG_DIR", str(tmp_path / "qoder-home"))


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


def _make_project(
    projects_dir: Path,
    name: str,
    *,
    cwd: str | None = None,
    mtime: float = NOW,
    extra_lines: list[dict[str, Any]] | None = None,
) -> Path:
    project = projects_dir / name
    project.mkdir(parents=True)
    lines: list[dict[str, Any]] = []
    if cwd is not None:
        lines.append({"type": "user", "cwd": cwd})
    else:
        lines.append({"type": "assistant", "message": "no cwd here"})
    lines.extend(extra_lines or [])
    session_file = project / "session.jsonl"
    session_file.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8", newline="\n"
    )
    os.utime(session_file, (mtime, mtime))
    os.utime(project, (mtime, mtime))
    return project


def test_prune_qoder_orphans_only_confirmed_missing_cwd(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    projects = tmp_path / "projects"
    projects.mkdir()
    live_worktree = tmp_path / "live-worktree"
    live_worktree.mkdir()
    active_worktree = tmp_path / "active-worktree"  # intentionally missing on disk
    deleted_worktree = tmp_path / "deleted-worktree"
    (state / "active.json").write_text(
        json.dumps({"run-1": {"pid": 123, "cwd": str(active_worktree)}}),
        encoding="utf-8",
        newline="\n",
    )

    orphan = _make_project(projects, "orphan", cwd=str(deleted_worktree), mtime=NOW - 1000)
    live = _make_project(projects, "live", cwd=str(live_worktree), mtime=NOW - 1000)
    active = _make_project(projects, "active", cwd=str(active_worktree), mtime=NOW - 1000)
    unknown = _make_project(projects, "unknown", cwd=None, mtime=NOW - 1000)
    recent = _make_project(projects, "recent", cwd=str(deleted_worktree), mtime=NOW - 10)

    link: Path | None = None
    try:
        link = projects / "linked"
        link.symlink_to(live_worktree, target_is_directory=True)
    except OSError:
        link = None

    result = prune_qoder_orphan_transcripts(
        projects, state_dir=state, min_age_seconds=600.0, now=NOW
    )

    assert result["pruned_dirs"] == ["orphan"]
    assert result["pruned_count"] == 1
    assert not orphan.exists()
    assert live.is_dir()
    assert active.is_dir()
    assert unknown.is_dir()
    assert recent.is_dir()
    assert result["skipped"]["live_cwd"] == ["live"]
    assert result["skipped"]["active"] == ["active"]
    assert result["skipped"]["unknown_cwd"] == ["unknown"]
    assert result["skipped"]["recent"] == ["recent"]
    assert result["freed_bytes"] > 0
    if link is not None:
        assert link.is_symlink()
        assert result["skipped"]["symlink"] == ["linked"]


def test_prune_qoder_dry_run_reports_without_deleting(tmp_path: Path):
    projects = tmp_path / "projects"
    projects.mkdir()
    orphan = _make_project(projects, "orphan", cwd=str(tmp_path / "gone"), mtime=NOW - 1000)
    payload = orphan / "payload.bin"
    payload.write_bytes(b"0123456789")
    os.utime(orphan, (NOW - 1000, NOW - 1000))

    preview = prune_qoder_orphan_transcripts(projects, dry_run=True, now=NOW)

    assert preview["dry_run"] is True
    assert preview["pruned_dirs"] == ["orphan"]
    assert preview["freed_bytes"] >= 10
    assert orphan.is_dir()
    assert payload.is_file()


def test_prune_qoder_ignores_cwd_beyond_first_30_lines(tmp_path: Path):
    projects = tmp_path / "projects"
    projects.mkdir()
    project = projects / "deep-cwd"
    project.mkdir()
    lines = [json.dumps({"type": "assistant", "n": i}) for i in range(30)]
    lines.append(json.dumps({"type": "user", "cwd": str(tmp_path / "gone")}))
    (project / "session.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    os.utime(project, (NOW - 1000, NOW - 1000))

    result = prune_qoder_orphan_transcripts(projects, now=NOW)

    assert project.is_dir()
    assert result["skipped"]["unknown_cwd"] == ["deep-cwd"]
    assert result["pruned_count"] == 0


def test_prune_qoder_active_slots_unreadable_fails_closed(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "active.json").write_text("{broken", encoding="utf-8", newline="\n")
    projects = tmp_path / "projects"
    projects.mkdir()
    project = _make_project(projects, "orphan", cwd=str(tmp_path / "gone"), mtime=NOW - 1000)

    with pytest.raises(RelayError) as exc:
        prune_qoder_orphan_transcripts(projects, state_dir=state, now=NOW)

    assert exc.value.code == "active_slots_unreadable"
    assert project.is_dir()


def test_prune_qoder_refuses_symlinked_projects_dir(tmp_path: Path):
    real = tmp_path / "real-projects"
    real.mkdir()
    _make_project(real, "orphan", cwd=str(tmp_path / "gone"), mtime=NOW - 1000)
    link = tmp_path / "projects-link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available on this platform")

    result = prune_qoder_orphan_transcripts(link, now=NOW)

    assert result["total_scanned"] == 0
    assert result["pruned_count"] == 0
    assert result["skipped"]["symlink"] == [str(link)]
    assert (real / "orphan").is_dir()


def test_cli_prune_include_qoder_transcripts_dry_run_and_delete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    state.mkdir()
    projects = tmp_path / "projects"
    projects.mkdir()
    real_now = time.time()
    orphan = _make_project(
        projects, "orphan", cwd=str(tmp_path / "gone"), mtime=real_now - 1000
    )
    live_worktree = tmp_path / "live"
    live_worktree.mkdir()
    live = _make_project(projects, "live", cwd=str(live_worktree), mtime=real_now - 1000)

    rc, preview = _invoke_prune(
        [
            "--state-dir",
            str(state),
            "--keep-last",
            "0",
            "--include-qoder-transcripts",
            "--qoder-projects-dir",
            str(projects),
            "--dry-run",
            "--pretty",
        ],
        capsys,
    )

    assert rc == 0
    assert "qoder_logs" in preview
    transcripts = preview["qoder_transcripts"]
    assert transcripts["dry_run"] is True
    assert transcripts["pruned_dirs"] == ["orphan"]
    assert orphan.is_dir()
    assert live.is_dir()

    rc2, actual = _invoke_prune(
        [
            "--state-dir",
            str(state),
            "--keep-last",
            "0",
            "--include-qoder-transcripts",
            "--qoder-projects-dir",
            str(projects),
            "--pretty",
        ],
        capsys,
    )

    assert rc2 == 0
    assert "qoder_logs" in actual
    assert actual["qoder_transcripts"]["pruned_dirs"] == ["orphan"]
    assert not orphan.exists()
    assert live.is_dir()


def test_prune_qoder_orphans_skips_project_with_recent_jsonl_mtime(tmp_path: Path):
    projects = tmp_path / "projects"
    projects.mkdir()
    proj = _make_project(projects, "fresh-log", cwd=str(tmp_path / "gone"), mtime=NOW - 1000)
    os.utime(proj / "session.jsonl", (NOW - 10, NOW - 10))
    os.utime(proj, (NOW - 1000, NOW - 1000))

    result = prune_qoder_orphan_transcripts(projects, min_age_seconds=600.0, now=NOW)
    assert result["pruned_count"] == 0
    assert result["skipped"]["recent"] == ["fresh-log"]
    assert proj.is_dir()


def test_prune_qoder_empty_shell_dir_pruned_only_when_conservatively_stale(tmp_path: Path):
    projects = tmp_path / "projects"
    projects.mkdir()
    stale = projects / "empty-stale"
    stale.mkdir()
    (stale / "state.json").write_text("{}", encoding="utf-8")
    fresh = projects / "empty-fresh"
    fresh.mkdir()
    (fresh / "state.json").write_text("{}", encoding="utf-8")
    for project, age in ((stale, 2 * DAY), (fresh, 60.0)):
        os.utime(project / "state.json", (NOW - age, NOW - age))
        os.utime(project, (NOW - age, NOW - age))

    result = prune_qoder_orphan_transcripts(projects, min_age_seconds=600.0, now=NOW)

    assert result["pruned_dirs"] == ["empty-stale"]
    assert result["empty_min_age_seconds"] == DAY
    assert not stale.exists()
    assert fresh.is_dir()
    assert result["skipped"]["recent"] == ["empty-fresh"]


def _make_log_entry(base: Path, name: str, *, mtime: float, payload: bytes = b"log") -> Path:
    entry = base / name
    entry.mkdir(parents=True)
    log_file = entry / "entry.log"
    log_file.write_bytes(payload)
    os.utime(log_file, (mtime, mtime))
    os.utime(entry, (mtime, mtime))
    return entry


def test_prune_qoder_orphan_logs_protects_live_recent_and_symlinks(tmp_path: Path):
    qoder = tmp_path / "qoder"
    (qoder / "projects" / "live-key").mkdir(parents=True)
    sessions = qoder / "logs" / "sessions"
    orphan = _make_log_entry(sessions, "orphan-key", mtime=NOW - 1000)
    live = _make_log_entry(sessions, "live-key", mtime=NOW - 1000)
    recent = _make_log_entry(sessions, "recent-key", mtime=NOW - 10)

    runs = qoder / "logs" / "runs"
    run_dirs = [_make_log_entry(runs, f"run-{i:02d}", mtime=NOW - (i + 1) * 1000) for i in range(3)]

    history = qoder / "file-history" / "stale-hist"
    history.mkdir(parents=True)
    (history / "old.txt").write_text("old", encoding="utf-8")
    os.utime(history / "old.txt", (NOW - 8 * DAY, NOW - 8 * DAY))
    os.utime(history, (NOW - 8 * DAY, NOW - 8 * DAY))
    fresh_hist = qoder / "file-history" / "fresh-hist"
    fresh_hist.mkdir(parents=True)
    (fresh_hist / "new.txt").write_text("new", encoding="utf-8")
    os.utime(fresh_hist / "new.txt", (NOW - DAY, NOW - DAY))
    os.utime(fresh_hist, (NOW - DAY, NOW - DAY))

    stale_tmp = qoder / "tmp" / "stale.tmp"
    stale_tmp.parent.mkdir(parents=True)
    stale_tmp.write_bytes(b"tmp")
    os.utime(stale_tmp, (NOW - 8 * DAY, NOW - 8 * DAY))

    link_state: Path | None = None
    try:
        link_state = sessions / "linked"
        link_state.symlink_to(live, target_is_directory=True)
    except OSError:
        link_state = None

    preview = prune_qoder_orphan_logs(
        qoder, dry_run=True, keep_last_runs=1, max_age_days=7, min_age_seconds=600, now=NOW
    )
    assert preview["dry_run"] is True
    assert preview["sessions_pruned_count"] == 1
    assert preview["runs_pruned_count"] == 2
    assert orphan.is_dir()
    assert all(d.is_dir() for d in run_dirs)

    result = prune_qoder_orphan_logs(
        qoder, keep_last_runs=1, max_age_days=7, min_age_seconds=600, now=NOW
    )

    assert result["dry_run"] is False
    assert result["sessions_pruned_count"] == 1
    assert result["runs_pruned_count"] == 2
    assert result["file_history_pruned_count"] == 1
    assert result["tmp_pruned_count"] == 1
    assert result["total_pruned_count"] == 5
    assert result["freed_bytes"] > 0
    assert not orphan.exists()
    assert live.is_dir()
    assert recent.is_dir()
    assert run_dirs[0].is_dir()  # newest run is always protected
    assert not run_dirs[1].exists()
    assert not run_dirs[2].exists()
    assert not history.exists()
    assert fresh_hist.is_dir()
    assert not stale_tmp.exists()
    assert result["skipped"]["live"] == ["logs/sessions/live-key"]
    assert "logs/sessions/recent-key" in result["skipped"]["recent"]
    if link_state is not None:
        assert link_state.is_symlink()
        assert "logs/sessions/linked" in result["skipped"]["symlink"]


def test_prune_qoder_orphan_logs_prunes_orphan_tmp_project_slugs_without_waiting_7_days(tmp_path: Path):
    qoder = tmp_path / "qoder"
    (qoder / "projects" / "D--live-repo").mkdir(parents=True)
    tmp_dir = qoder / "tmp"
    # Live project slug in tmp/ must stay protected even when older than min_age_seconds.
    live_slug = _make_log_entry(tmp_dir, "D--live-repo", mtime=NOW - 2 * DAY)
    # Orphan Windows project slug (not in projects/) should prune after min_age_seconds (10 min).
    orphan_win = _make_log_entry(tmp_dir, "D--deleted-wt", mtime=NOW - 1000)
    # Orphan POSIX project slug (marked with .last-cleanup) should prune after min_age_seconds.
    orphan_posix = tmp_dir / "-Users-dev-deleted-wt"
    orphan_posix.mkdir(parents=True)
    marker = orphan_posix / ".last-cleanup"
    marker.write_text("", encoding="utf-8")
    os.utime(marker, (NOW - 1000, NOW - 1000))
    os.utime(orphan_posix, (NOW - 1000, NOW - 1000))
    # Recent orphan slug (< min_age_seconds) stays protected.
    recent_orphan = _make_log_entry(tmp_dir, "D--just-finished-wt", mtime=NOW - 30)
    # Non-project tmp dir (e.g. telemetry) obeys conservative max_age_days=7.
    telemetry = _make_log_entry(tmp_dir, "telemetry", mtime=NOW - 2 * DAY)

    result = prune_qoder_orphan_logs(qoder, keep_last_runs=50, max_age_days=7, min_age_seconds=600, now=NOW)

    assert result["tmp_pruned_count"] == 2
    assert not orphan_win.exists()
    assert not orphan_posix.exists()
    assert live_slug.is_dir()
    assert recent_orphan.is_dir()
    assert telemetry.is_dir()
    assert "tmp/D--live-repo" in result["skipped"]["live"]
    assert "tmp/D--just-finished-wt" in result["skipped"]["recent"]
    assert "tmp/telemetry" in result["skipped"]["recent"]


def test_protected_need_input_and_blocked_jobs_survive_age_and_count_pruning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    state = tmp_path / "state"
    waiting = _make_job(state, "waiting-need-input", NOW - 8 * DAY, job={"state": "need_input"})
    blocked = _make_job(state, "waiting-blocked", NOW - 8 * DAY, job={"state": "blocked"})
    fresh_running = _make_job(state, "fresh-running", NOW - 100, job={"state": "running"})
    stale_running = _make_job(state, "stale-running-orphan", NOW - 8 * DAY, job={"state": "running"})
    completed = _make_job(state, "completed-review", NOW - 8 * DAY, job={"state": "ready_for_final_review"})

    preview = prune_jobs(state, keep_last=0, max_age_days=7, dry_run=True, now=NOW)
    assert sorted(preview["pruned_run_ids"]) == ["completed-review", "stale-running-orphan"]
    assert preview["skipped"]["protected_state"] == [
        "fresh-running",
        "waiting-blocked",
        "waiting-need-input",
    ]

    actual = prune_jobs(state, keep_last=0, max_age_days=7, now=NOW)
    assert sorted(actual["pruned_run_ids"]) == ["completed-review", "stale-running-orphan"]
    assert waiting.is_dir()
    assert blocked.is_dir()
    assert fresh_running.is_dir()
    assert not stale_running.exists()
    assert not completed.exists()

    # Explicit CLI opt-in allows pruning protected states when requested.
    rc = cli_main([
        "prune",
        "--state-dir",
        str(state),
        "--keep-last",
        "0",
        "--include-protected-states",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert sorted(payload["pruned_run_ids"]) == [
        "fresh-running",
        "waiting-blocked",
        "waiting-need-input",
    ]
    assert not waiting.exists()
    assert not blocked.exists()
