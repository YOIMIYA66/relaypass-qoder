"""Safe retention pruning for completed relaypass-Qoder job directories."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from relaypass.core import RelayError

DEFAULT_PROTECTED_STATES: frozenset[str] = frozenset({"need_input", "blocked"})
_RECENT_GRACE_SECONDS = 600.0


def _directory_size(path: Path) -> int:
    total = 0
    for root, dir_names, file_names in os.walk(path, followlinks=False):
        for name in dir_names:
            candidate = os.path.join(root, name)
            if os.path.islink(candidate):
                try:
                    total += os.lstat(candidate).st_size
                except OSError:
                    pass
        for name in file_names:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _remove_readonly(func: Callable[..., Any], path: str, _exc_info: Any) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _job_timestamp(job_dir: Path) -> float:
    timestamps = [job_dir.stat(follow_symlinks=False).st_mtime]
    for name in ("relay_report.json", "job.json"):
        try:
            timestamps.append((job_dir / name).stat(follow_symlinks=False).st_mtime)
        except OSError:
            pass
    return max(timestamps)


def prune_jobs(
    state_dir: Path,
    *,
    keep_last: int | None = 20,
    max_age_days: float | None = 7,
    dry_run: bool = False,
    exclude_run_ids: Iterable[str] = (),
    protect_states: Iterable[str] | None = DEFAULT_PROTECTED_STATES,
    now: float | None = None,
) -> dict[str, Any]:
    """Prune job directories by count or age without deleting active or waiting work."""
    if keep_last is not None and (
        isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 0
    ):
        raise RelayError("invalid_prune_policy", "keep_last must be None or an integer >= 0")
    if max_age_days is not None and (
        isinstance(max_age_days, bool)
        or not isinstance(max_age_days, (int, float))
        or not max_age_days >= 0
    ):
        raise RelayError("invalid_prune_policy", "max_age_days must be None or a number >= 0")
    if keep_last is None and max_age_days is None:
        raise RelayError("invalid_prune_policy", "At least one of keep_last or max_age_days is required")

    state_dir = Path(state_dir)
    skipped: dict[str, list[str]] = {
        "active": [],
        "excluded": [],
        "live_worktree": [],
        "protected_state": [],
        "recent_unreadable": [],
        "symlink": [],
    }
    result: dict[str, Any] = {
        "state_dir": str(state_dir),
        "dry_run": bool(dry_run),
        "keep_last": keep_last,
        "max_age_days": max_age_days,
        "total_scanned": 0,
        "pruned_count": 0,
        "freed_bytes": 0,
        "pruned_run_ids": [],
        "kept_count": 0,
        "skipped": skipped,
        "errors": [],
    }
    jobs_dir = state_dir / "jobs"
    if not jobs_dir.is_dir() or jobs_dir.is_symlink():
        return result

    active_path = state_dir / "active.json"
    active_slots: set[str] = set()
    if active_path.exists():
        try:
            active_raw = json.loads(active_path.read_text(encoding="utf-8"))
            if not isinstance(active_raw, dict):
                raise TypeError("active slots must be a JSON object")
            active_slots = set(active_raw)
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise RelayError(
                "active_slots_unreadable",
                f"Cannot safely prune because active slots are unreadable: {active_path}: {exc}",
            ) from exc

    excluded = set(exclude_run_ids)
    protected_state_set = (
        {str(s).strip().lower() for s in protect_states if str(s).strip()}
        if protect_states is not None
        else set()
    )
    now_ts = time.time() if now is None else float(now)
    eligible: list[tuple[float, str, Path]] = []
    for child in sorted(jobs_dir.iterdir(), key=lambda path: path.name):
        if child.is_symlink():
            result["total_scanned"] += 1
            skipped["symlink"].append(child.name)
            continue
        if not child.is_dir():
            continue
        result["total_scanned"] += 1
        if child.name in active_slots:
            skipped["active"].append(child.name)
            continue
        if child.name in excluded:
            skipped["excluded"].append(child.name)
            continue

        job_path = child / "job.json"
        unreadable = False
        try:
            if job_path.is_file() and not job_path.is_symlink():
                job_data = json.loads(job_path.read_text(encoding="utf-8"))
                if isinstance(job_data, dict):
                    worktree_path = job_data.get("worktree_path")
                    if (
                        isinstance(worktree_path, str)
                        and worktree_path.strip()
                        and Path(worktree_path).expanduser().exists()
                    ):
                        skipped["live_worktree"].append(child.name)
                        continue
                    job_state = str(job_data.get("state") or "").strip().lower()
                    if job_state in protected_state_set:
                        skipped["protected_state"].append(child.name)
                        continue
                    if (
                        job_state == "running"
                        and protected_state_set
                        and now_ts - _job_timestamp(child) < _RECENT_GRACE_SECONDS
                    ):
                        skipped["protected_state"].append(child.name)
                        continue
                else:
                    unreadable = True
        except (OSError, UnicodeError, ValueError):
            unreadable = True
        if unreadable and now_ts - child.stat(follow_symlinks=False).st_mtime < _RECENT_GRACE_SECONDS:
            skipped["recent_unreadable"].append(child.name)
            continue
        eligible.append((_job_timestamp(child), child.name, child))

    eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    pruned_run_ids: list[str] = result["pruned_run_ids"]
    errors: list[dict[str, str]] = result["errors"]
    for rank, (job_mtime, run_id, job_dir) in enumerate(eligible):
        over_count = keep_last is not None and rank >= keep_last
        over_age = max_age_days is not None and now_ts - job_mtime >= max_age_days * 86400.0
        if not (over_count or over_age):
            continue
        size = _directory_size(job_dir)
        if dry_run:
            pruned_run_ids.append(run_id)
            result["freed_bytes"] += size
            continue
        try:
            shutil.rmtree(job_dir, onerror=_remove_readonly)
        except OSError as exc:
            errors.append({"run_id": run_id, "error": str(exc)})
            continue
        pruned_run_ids.append(run_id)
        result["freed_bytes"] += size

    result["pruned_count"] = len(pruned_run_ids)
    result["kept_count"] = result["total_scanned"] - result["pruned_count"]
    for values in skipped.values():
        values.sort()
    return result


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


def _active_cwd_paths(state_dir: Path) -> set[str]:
    active_path = state_dir / "active.json"
    if not active_path.exists():
        return set()
    try:
        raw = json.loads(active_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("active slots must be a JSON object")
        cwds: set[str] = set()
        for value in raw.values():
            if isinstance(value, dict):
                cwd = value.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    cwds.add(cwd.strip())
        return cwds
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise RelayError(
            "active_slots_unreadable",
            f"Cannot safely prune because active slots are unreadable: {active_path}: {exc}",
        ) from exc


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(path)))


def _scan_project_cwds(project_dir: Path) -> list[str]:
    cwds: list[str] = []
    jsonl_files = sorted(project_dir.glob("*.jsonl"))[:10]
    for jsonl_file in jsonl_files:
        if _is_link_or_junction(jsonl_file):
            continue
        try:
            with jsonl_file.open("r", encoding="utf-8", errors="replace") as fh:
                for line_idx, line in enumerate(fh):
                    if line_idx >= 30:
                        break
                    stripped = line.strip()
                    if not stripped:
                        continue
                    with contextlib.suppress(ValueError):
                        event = json.loads(stripped)
                        if isinstance(event, dict):
                            cwd = event.get("cwd")
                            if isinstance(cwd, str) and cwd.strip():
                                cwds.append(cwd.strip())
        except OSError:
            continue
    return cwds


def _project_latest_mtime(project_dir: Path) -> float | None:
    try:
        latest = project_dir.stat(follow_symlinks=False).st_mtime
    except OSError:
        return None
    for jsonl_file in project_dir.glob("*.jsonl"):
        if _is_link_or_junction(jsonl_file):
            continue
        with contextlib.suppress(OSError):
            latest = max(latest, jsonl_file.stat(follow_symlinks=False).st_mtime)
    return latest


def _path_latest_mtime(path: Path) -> float | None:
    """Latest mtime across a file or directory tree, never following links."""
    try:
        latest = path.stat(follow_symlinks=False).st_mtime
    except OSError:
        return None
    if not path.is_dir() or _is_link_or_junction(path):
        return latest
    for root, dir_names, file_names in os.walk(path, followlinks=False):
        for name in [*dir_names, *file_names]:
            candidate = Path(root) / name
            if _is_link_or_junction(candidate):
                continue
            with contextlib.suppress(OSError):
                latest = max(latest, candidate.stat(follow_symlinks=False).st_mtime)
    return latest


def _has_jsonl_files(project_dir: Path) -> bool:
    return any(not _is_link_or_junction(f) for f in project_dir.glob("*.jsonl"))


_WIN_PROJECT_SLUG_RE = re.compile(r"^[A-Za-z]--")


def _is_qoder_project_slug(path: Path) -> bool:
    if not path.is_dir() or _is_link_or_junction(path):
        return False
    if _WIN_PROJECT_SLUG_RE.match(path.name):
        return True
    return path.name.startswith("-") and (path / ".last-cleanup").exists()


def _resolve_qoder_dir(qoder_dir: Path | None) -> Path:
    if qoder_dir is not None:
        return Path(qoder_dir).expanduser()
    env = os.environ.get("QODER_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".qoder"


def prune_qoder_orphan_transcripts(
    projects_dir: Path | None = None,
    *,
    state_dir: Path | None = None,
    dry_run: bool = False,
    min_age_seconds: float = 600.0,
    empty_min_age_seconds: float = 86400.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Remove Qoder project transcript directories whose recorded cwd no longer exists."""
    if projects_dir is None:
        base = os.environ.get("QODER_CONFIG_DIR")
        projects_dir = (Path(base).expanduser() if base else Path.home() / ".qoder") / "projects"
    projects_dir = Path(projects_dir).expanduser()

    skipped: dict[str, list[str]] = {
        "active": [],
        "live_cwd": [],
        "recent": [],
        "symlink": [],
        "unknown_cwd": [],
    }
    result: dict[str, Any] = {
        "projects_dir": str(projects_dir),
        "dry_run": bool(dry_run),
        "min_age_seconds": float(min_age_seconds),
        "empty_min_age_seconds": float(empty_min_age_seconds),
        "total_scanned": 0,
        "pruned_count": 0,
        "pruned_dirs": [],
        "freed_bytes": 0,
        "kept_count": 0,
        "skipped": skipped,
        "errors": [],
    }
    if not projects_dir.is_dir() or _is_link_or_junction(projects_dir):
        if projects_dir.exists() and _is_link_or_junction(projects_dir):
            skipped["symlink"].append(str(projects_dir))
        return result

    active_cwds: set[str] = set()
    if state_dir is not None:
        active_cwds = {_normalize_path(c) for c in _active_cwd_paths(Path(state_dir))}

    now_ts = time.time() if now is None else float(now)
    empty_threshold = max(float(min_age_seconds), float(empty_min_age_seconds))
    pruned_dirs: list[str] = result["pruned_dirs"]
    errors: list[dict[str, str]] = result["errors"]
    for child in sorted(projects_dir.iterdir(), key=lambda path: path.name):
        if _is_link_or_junction(child):
            result["total_scanned"] += 1
            skipped["symlink"].append(child.name)
            continue
        if not child.is_dir():
            continue
        result["total_scanned"] += 1

        # Empty shell dirs (e.g. only state.json, zero .jsonl transcripts) carry no cwd to
        # verify; prune them only once they are decisively stale by the conservative threshold.
        if not _has_jsonl_files(child):
            empty_mtime = _path_latest_mtime(child)
            if empty_mtime is None or now_ts - empty_mtime < empty_threshold:
                skipped["recent"].append(child.name)
                continue
            size = _directory_size(child)
            if dry_run:
                pruned_dirs.append(child.name)
                result["freed_bytes"] += size
                continue
            try:
                shutil.rmtree(child, onerror=_remove_readonly)
            except OSError as exc:
                errors.append({"project": child.name, "error": str(exc)})
                continue
            pruned_dirs.append(child.name)
            result["freed_bytes"] += size
            continue

        cwds = _scan_project_cwds(child)
        if not cwds:
            skipped["unknown_cwd"].append(child.name)
            continue
        if any(Path(c).expanduser().exists() for c in cwds):
            skipped["live_cwd"].append(child.name)
            continue
        if any(_normalize_path(c) in active_cwds for c in cwds):
            skipped["active"].append(child.name)
            continue
        child_mtime = _project_latest_mtime(child)
        if child_mtime is None or now_ts - child_mtime < min_age_seconds:
            skipped["recent"].append(child.name)
            continue

        size = _directory_size(child)
        if dry_run:
            pruned_dirs.append(child.name)
            result["freed_bytes"] += size
            continue
        try:
            shutil.rmtree(child, onerror=_remove_readonly)
        except OSError as exc:
            errors.append({"project": child.name, "error": str(exc)})
            continue
        pruned_dirs.append(child.name)
        result["freed_bytes"] += size

    result["pruned_count"] = len(pruned_dirs)
    result["kept_count"] = result["total_scanned"] - result["pruned_count"]
    for values in skipped.values():
        values.sort()
    return result


def prune_qoder_orphan_logs(
    qoder_dir: Path | None = None,
    *,
    state_dir: Path | None = None,
    dry_run: bool = False,
    keep_last_runs: int = 50,
    max_age_days: float = 7.0,
    min_age_seconds: float = 600.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Prune stale Qoder session logs, run logs, file-history, and tmp directories.

    `state_dir` is accepted for API symmetry with transcript pruning; log cleanup never
    inspects active job slots because these trees are keyed by project/run, not workspace cwd.
    """
    resolved = _resolve_qoder_dir(qoder_dir)
    skipped: dict[str, list[str]] = {
        "active": [],
        "kept": [],
        "live": [],
        "recent": [],
        "symlink": [],
    }
    pruned_items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    result: dict[str, Any] = {
        "qoder_dir": str(resolved),
        "dry_run": bool(dry_run),
        "sessions_pruned_count": 0,
        "runs_pruned_count": 0,
        "file_history_pruned_count": 0,
        "tmp_pruned_count": 0,
        "total_pruned_count": 0,
        "freed_bytes": 0,
        "pruned_items": pruned_items,
        "skipped": skipped,
        "errors": errors,
    }
    if not resolved.is_dir() or _is_link_or_junction(resolved):
        if resolved.exists() and _is_link_or_junction(resolved):
            skipped["symlink"].append(str(resolved))
        return result

    now_ts = time.time() if now is None else float(now)
    projects_dir = resolved / "projects"
    sessions_dir = resolved / "logs" / "sessions"
    runs_dir = resolved / "logs" / "runs"

    def _prune_entry(candidate: Path, category: str) -> bool:
        is_dir_entry = candidate.is_dir() and not _is_link_or_junction(candidate)
        try:
            size = _directory_size(candidate) if is_dir_entry else candidate.stat(follow_symlinks=False).st_size
        except OSError as exc:
            errors.append({"path": str(candidate), "error": str(exc)})
            return False
        if not dry_run:
            try:
                if is_dir_entry:
                    shutil.rmtree(candidate, onerror=_remove_readonly)
                else:
                    candidate.unlink()
            except OSError as exc:
                errors.append({"path": str(candidate), "error": str(exc)})
                return False
        pruned_items.append({"category": category, "path": str(candidate), "bytes": size})
        result["freed_bytes"] += size
        return True

    # logs/sessions/<project_key>: orphaned when the project key no longer exists.
    if sessions_dir.is_dir() and not _is_link_or_junction(sessions_dir):
        for child in sorted(sessions_dir.iterdir(), key=lambda p: p.name):
            label = f"logs/sessions/{child.name}"
            if _is_link_or_junction(child):
                skipped["symlink"].append(label)
                continue
            if not child.is_dir():
                continue
            if (projects_dir / child.name).exists():
                skipped["live"].append(label)
                continue
            latest = _path_latest_mtime(child)
            if latest is None or now_ts - latest < min_age_seconds:
                skipped["recent"].append(label)
                continue
            if _prune_entry(child, "sessions"):
                result["sessions_pruned_count"] += 1

    # logs/runs/<run_dir>: prune by rank or age, always protecting recent runs.
    if runs_dir.is_dir() and not _is_link_or_junction(runs_dir):
        run_entries: list[tuple[float, Path]] = []
        for child in sorted(runs_dir.iterdir(), key=lambda p: p.name):
            label = f"logs/runs/{child.name}"
            if _is_link_or_junction(child):
                skipped["symlink"].append(label)
                continue
            if not child.is_dir():
                continue
            latest = _path_latest_mtime(child)
            run_entries.append((latest if latest is not None else 0.0, child))
        run_entries.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        for rank, (latest, child) in enumerate(run_entries):
            label = f"logs/runs/{child.name}"
            age = now_ts - latest
            if age < min_age_seconds:
                skipped["recent"].append(label)
                continue
            if rank >= keep_last_runs or age >= max_age_days * 86400.0:
                if _prune_entry(child, "runs"):
                    result["runs_pruned_count"] += 1
            else:
                skipped["kept"].append(label)

    # file-history / tmp: prune orphan tmp/<project_slug> dirs after min_age_seconds once projects/<slug>
    # is gone; keep conservative max_age_days threshold for non-project tmp entries and file-history.
    stale_threshold = max(float(min_age_seconds), float(max_age_days) * 86400.0)
    for dir_name, category, counter in (
        ("file-history", "file_history", "file_history_pruned_count"),
        ("tmp", "tmp", "tmp_pruned_count"),
    ):
        base = resolved / dir_name
        if not base.is_dir() or _is_link_or_junction(base):
            continue
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            label = f"{dir_name}/{child.name}"
            if _is_link_or_junction(child):
                skipped["symlink"].append(label)
                continue
            if dir_name == "tmp" and projects_dir.is_dir() and _is_qoder_project_slug(child):
                if (projects_dir / child.name).exists():
                    skipped["live"].append(label)
                    continue
                latest = _path_latest_mtime(child)
                if latest is None or now_ts - latest < min_age_seconds:
                    skipped["recent"].append(label)
                    continue
                if _prune_entry(child, category):
                    result[counter] += 1
                continue
            latest = _path_latest_mtime(child)
            if latest is None or now_ts - latest < stale_threshold:
                skipped["recent"].append(label)
                continue
            if _prune_entry(child, category):
                result[counter] += 1

    result["total_pruned_count"] = (
        result["sessions_pruned_count"]
        + result["runs_pruned_count"]
        + result["file_history_pruned_count"]
        + result["tmp_pruned_count"]
    )
    for values in skipped.values():
        values.sort()
    return result
