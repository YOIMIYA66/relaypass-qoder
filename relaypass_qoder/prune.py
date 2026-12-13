"""Safe retention pruning for completed relaypass-Qoder job directories."""

from __future__ import annotations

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
