"""Prompt construction and diff-excerpt helpers for relaypass-Qoder."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from relaypass.core import RoundResult
from relaypass.core import extract_blocking_findings as _blocking_findings

from .config import RouteSpec, package_root

_DIFF_MAX_CHARS = 32000
_EXTERNAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|,;)]*"  # Windows drive-absolute path
    r"|(?<![\w:/])/(?:tmp|Users|home|var|etc|opt)/[^\s\"'<>|,;)]*"  # POSIX well-known roots
)
_EXTERNAL_PATH_TRAILING = ".,;:)]}\"'"
_TRUNCATION_MARKER_PREFIX = "\n... [diff truncated: showing "


def _fence_block(text: str, lang: str = "") -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def _load_prompt_template(name: str) -> str:
    p = package_root() / "prompts" / name
    return p.read_text(encoding="utf-8")


def _format_diff_excerpt(diff_text: str, *, max_chars: int = _DIFF_MAX_CHARS) -> str:
    """Cap a diff excerpt and append an explicit, countable truncation marker."""
    if _TRUNCATION_MARKER_PREFIX in diff_text or len(diff_text) <= max_chars:
        return diff_text
    return (
        diff_text[:max_chars]
        + f"{_TRUNCATION_MARKER_PREFIX}{max_chars:,} / {len(diff_text):,} chars — "
        "inspect remaining touched files directly via Read]"
    )


def _path_inside(path: Path, root: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def _detect_external_brief_paths(brief: str, cwd: Path) -> list[str]:
    """Find absolute paths referenced by a brief that live outside the workspace.

    URLs and paths resolving inside ``cwd`` are ignored; results are deduplicated and capped.
    """
    found: list[str] = []
    seen: set[str] = set()
    text = brief or ""
    for match in _EXTERNAL_PATH_RE.finditer(text):
        raw = match.group(0).rstrip(_EXTERNAL_PATH_TRAILING)
        if not raw or raw in seen:
            continue
        window = text[max(0, match.start() - 8) : match.start() + len(raw)]
        if "://" in window or raw.startswith("//"):
            continue
        if _path_inside(Path(raw), cwd):
            continue
        seen.add(raw)
        found.append(raw)
        if len(found) >= 10:
            break
    return found


def _build_rereview_resume_prompt(
    prior_findings: list[str],
    *,
    fix_summary: str,
    fix_diff: str,
    verify_summary: str,
    deny_globs: list[str] | None = None,
) -> str:
    checklist = "\n".join(f"- [ ] {f}" for f in prior_findings) if prior_findings else "(none)"
    deny_line = f"\n- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.\n" if deny_globs else "\n"
    return (
        "## Prior Review & Fix Context (Warm Re-Review)\n"
        "This is a warm re-review of your own prior review in this same session. The executor has completed "
        "one fix round in the same workspace. Verify ONLY the prior blocking findings below and scan the "
        "incremental fix diff for NEW regressions; do not repeat a full cold audit."
        f"{deny_line}\n"
        "### Prior Blocking Findings Checklist (mark each resolved vs unresolved)\n"
        f"{checklist}\n\n"
        "### Executor Fix Summary\n"
        f"{fix_summary or '(none)'}\n\n"
        "### Incremental Fix Diff (changes made during this fix round only)\n"
        f"{_fence_block(_format_diff_excerpt((fix_diff or '(no textual diff available)').strip()), 'diff')}\n\n"
        "### Updated Local Verification Results\n"
        f"{_fence_block((verify_summary or '(no local verification commands configured)').strip()[:4000])}\n\n"
        "## Strict Anti-Goalpost-Shifting Rule\n"
        "Set `REVIEW_VERDICT: CHANGES_REQUESTED` ONLY for (a) unresolved prior blocking findings or "
        "(b) NEW P0/P1 regressions introduced by this fix. Pre-existing P2 issues missed in Round 1 MUST be "
        "downgraded to P3 with `REVIEW_VERDICT: PASS` for Coordinator triage; do NOT re-litigate the original "
        "diff or raise new unrelated defects.\n\n"
        "## Required Final Trailer (must appear at the very end, outside code fences)\n"
        "REVIEW_VERDICT: PASS | CHANGES_REQUESTED | BLOCKED\n"
        "REVIEW_SUMMARY: <one concise sentence>\n"
        "RELAY_REASON: <only if BLOCKED, else leave blank>\n"
    )


def _build_reply_prompt(
    message: str,
    *,
    route: RouteSpec,
    round_index: int,
    allow_globs: list[str],
    deny_globs: list[str],
    audit_logs: list[str],
    forbid_commit: bool,
    verify_cmds: list[str],
) -> str:
    lines: list[str] = []
    if route.permission_mode == "read_only":
        lines.append("- STRICTLY READ-ONLY: file edit/write/shell tools are disabled at the tool layer. Do NOT modify any file.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    else:
        if allow_globs:
            lines.append(f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT touch files outside this allowlist.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
        if audit_logs:
            lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_logs)}.")
        if forbid_commit:
            lines.append("- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits.")
    verify_section = ""
    if route.permission_mode == "edit" and verify_cmds:
        cmds = "\n".join(f"- `{c}`" for c in verify_cmds)
        verify_section = f"## Local Verification Commands (Run Before Finishing)\n{cmds}\n\n"
    guardrail_block = f"\n{route.guardrail}\n" if route.guardrail else ""
    scope_block = "\n".join(lines) if lines else "- (no additional scope restrictions)"
    return (
        f"[relaypass-qoder · Reply · route={route.name} · mode={route.permission_mode} · round={round_index}]\n\n"
        "Continue the existing session and act on the Coordinator reply below. Follow the original task brief "
        "and the restated scope rules strictly.\n"
        f"{scope_block}\n"
        f"{guardrail_block}\n"
        "## Coordinator Reply\n"
        f"{message.strip()}\n\n"
        f"{verify_section}"
        "## Required Final Trailer (must appear at the very end, outside code fences)\n"
        "RELAY_STATUS: DONE | NEED_INPUT | BLOCKED\n"
        "RELAY_SUMMARY: <one concise sentence summarizing verified changes or findings>\n"
        "RELAY_QUESTION: <only if NEED_INPUT, else leave blank>\n"
        "RELAY_REASON: <only if BLOCKED, else leave blank>\n"
    )


def _build_executor_prompt(
    brief: str,
    *,
    route: RouteSpec,
    round_index: int,
    allow_globs: list[str],
    deny_globs: list[str],
    audit_logs: list[str],
    forbid_commit: bool,
    verify_cmds: list[str] | None = None,
) -> str:
    tpl = _load_prompt_template("executor.md")
    lines: list[str] = []
    if route.permission_mode == "read_only":
        lines.append("- STRICTLY READ-ONLY: file edit/write/shell tools are disabled at the tool layer. Do NOT modify any file.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    else:
        if allow_globs:
            lines.append(f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT touch files outside this allowlist.")
        if deny_globs:
            lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
        if audit_logs:
            lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_logs)}.")
        if forbid_commit:
            lines.append("- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits.")
    guardrail_block = f"\n{route.guardrail}\n" if route.guardrail else ""
    verify_section = ""
    if route.permission_mode == "edit" and verify_cmds:
        cmds = "\n".join(f"- `{c}`" for c in verify_cmds)
        verify_section = f"## Local Verification Commands (Run Before Finishing)\n{cmds}\n\n"
    return tpl.format(
        route=route.name,
        permission_mode=route.permission_mode,
        round_index=round_index,
        scope_rules="\n".join(lines),
        guardrail=guardrail_block,
        brief=brief.strip(),
        verify_section=verify_section,
    )


def _build_reviewer_prompt(
    brief: str,
    *,
    route: RouteSpec,
    round_index: int,
    executor_report: str,
    touched_files: list[str],
    diff_excerpt: str,
    verify_summary: str,
    deny_globs: list[str] | None = None,
    prior_review_block: str = "",
) -> str:
    tpl = _load_prompt_template("reviewer.md")
    files_txt = "\n".join(f"- `{p}`" for p in touched_files) if touched_files else "(no workspace files modified — read-only audit)"
    guardrail_parts: list[str] = []
    if deny_globs:
        guardrail_parts.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
    if route.guardrail:
        guardrail_parts.append(route.guardrail)
    guardrail_block = ("\n" + "\n".join(guardrail_parts) + "\n") if guardrail_parts else ""
    return tpl.format(
        route=route.name,
        round_index=round_index,
        guardrail=guardrail_block,
        brief=brief.strip(),
        executor_report=_fence_block((executor_report or "").strip()[:8000]),
        files_txt=files_txt,
        diff_block=_fence_block(_format_diff_excerpt((diff_excerpt or "(no diff)").strip()), "diff"),
        verify_summary=_fence_block((verify_summary or "(no local verification commands configured)").strip()[:4000]),
        prior_review_block=prior_review_block,
    )


def _build_prior_review_block(findings: list[str], review_summary: str, fix_summary: str) -> str:
    blocking = _blocking_findings(findings)
    findings_txt = "\n".join(blocking) if blocking else "(no prior blocking findings)"
    return (
        "## Prior Review & Fix Context (Re-review)\n"
        "Verify every prior blocking finding as resolved or unresolved before reviewing for new defects.\n\n"
        "### Prior Round Findings\n"
        f"{findings_txt}\n\n"
        "### Prior Review Summary\n"
        f"{review_summary or '(none)'}\n\n"
        "### Executor Fix Summary\n"
        f"{fix_summary or '(none)'}\n"
    )


def _build_fallback_handoff_brief(
    brief: str,
    *,
    previous_model: str,
    error_code: str,
    partial_files: list[str],
    diff_stat: str,
) -> str:
    files_bullet = "\n".join(f"- `{p}`" for p in partial_files[:30])
    stat_block = f"\n{_fence_block(diff_stat[:3000])}\n" if diff_stat else "\n"
    return (
        f"{brief.strip()}\n\n"
        "[Fallback Handoff Note]\n"
        f"The previous primary executor ({previous_model}) did not complete "
        f"({error_code}), leaving partial edits already in the workspace:\n"
        f"{files_bullet}\n"
        f"{stat_block}"
        "Inspect the existing working-tree changes first and complete/fix only what remains."
    )


def _build_fix_round_prompt(
    feedback: str,
    *,
    route: RouteSpec,
    fix_round: int,
    max_fix_rounds: int,
    allow_globs: list[str],
    deny_globs: list[str],
    audit_logs: list[str],
    forbid_commit: bool,
    verify_cmds: list[str],
) -> str:
    scope_lines: list[str] = []
    if route.permission_mode == "read_only":
        scope_lines.append("- STRICTLY READ-ONLY: do NOT modify any file.")
    else:
        if allow_globs:
            scope_lines.append(
                f"- Allowed file modifications (globs): {', '.join(allow_globs)}. Do NOT touch files outside this allowlist."
            )
        if deny_globs:
            scope_lines.append(f"- Forbidden paths (NEVER read/modify): {', '.join(deny_globs)}.")
        if audit_logs:
            scope_lines.append(f"- Protected audit logs (must remain unchanged): {', '.join(audit_logs)}.")
        if forbid_commit:
            scope_lines.append(
                "- Do NOT run `git commit`, `git push`, `git reset`, or `git checkout` — only the Coordinator commits."
            )
        if verify_cmds:
            scope_lines.append(
                "- Local verification commands (must pass before finishing): "
                + ", ".join(f"`{c}`" for c in verify_cmds)
            )
    restated = "\n".join(scope_lines) if scope_lines else "- (no additional scope restrictions)"
    return (
        f"[relaypass-qoder · Fix Round {fix_round}/{max_fix_rounds}]\n\n"
        "Restated scope rules (unchanged from Stage 1):\n"
        f"{restated}\n\n"
        f"{feedback.strip()}\n\n"
        "Fix ONLY the concrete issues above while keeping changes minimal, then finish with the required RELAY_STATUS trailer."
    )


def _build_clarification_prompt() -> str:
    return (
        "Your previous review omitted a valid final trailer. Do NOT re-read the codebase or add "
        "new findings; output ONLY the final trailer lines:\n"
        "REVIEW_VERDICT: PASS | CHANGES_REQUESTED | BLOCKED\n"
        "REVIEW_SUMMARY: <one concise sentence>\n"
        "RELAY_REASON: <only if BLOCKED, else blank>"
    )


def _build_fix_feedback(rev_result: RoundResult, rev_parsed: dict[str, Any], reviewer_model: str) -> str:
    blocking = _blocking_findings(list(rev_parsed.get("findings") or []))
    if blocking:
        details = "\n".join(blocking)
        scope_note = (
            "Fix ONLY the blocking P0/P1/P2 defects above; do NOT spend turns refactoring or addressing "
            "non-blocking P3 advisory suggestions.\n\n"
        )
    else:
        details = (rev_result.response_text or "").strip()[:6000]
        scope_note = ""
    return (
        f"Independent reviewer ({reviewer_model}) requested changes:\n\n"
        f"Review summary:\n{rev_parsed.get('summary') or '(none)'}\n\n"
        f"Findings:\n{details or '(see reviewer summary)'}\n\n"
        f"{scope_note}"
        "For each defect pattern, sweep all matching sibling sites, not only the cited line. "
        "Remove any dead imports, variables, or helpers before finishing."
    )
