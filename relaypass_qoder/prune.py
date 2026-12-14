"""Safe retention pruning for completed relaypass-Qoder job directories."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from relaypass.core import RelayError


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
    now: float | None = None,
) -> dict[str, Any]:
    """Prune job directories by count or age without deleting active work."""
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
                else:
                    unreadable = True
        except (OSError, UnicodeError, ValueError):
            unreadable = True
        if unreadable and now_ts - child.stat(follow_symlinks=False).st_mtime < 600:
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


def prune_qoder_orphan_transcripts(
    projects_dir: Path | None = None,
    *,
    state_dir: Path | None = None,
    dry_run: bool = False,
    min_age_seconds: float = 600.0,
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
