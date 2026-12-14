"""Pure review-verdict parsing layer for relaypass-Qoder."""

from __future__ import annotations

import re
from typing import Any

from relaypass.core import extract_findings

from .reporting import _blocking_findings

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_VERDICT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*|`)?(REVIEW_VERDICT|REVIEW_SUMMARY|RELAY_REASON)(?:\*\*|`)?\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
_FINDINGS_HEADING_RE = re.compile(
    r"^\s{0,3}(#{1,6})\s+(?:(?:review|blocking|advisory|new|remaining|open)\s+)?findings\b",
    re.IGNORECASE,
)
_ANY_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+\S")
_SINGLE_VERDICT_RE = re.compile(r"^(PASS|CHANGES_REQUESTED|FAIL|BLOCKED)[.,;:!?]?$", re.IGNORECASE)


def _parse_qoder_review(text: str) -> dict[str, Any]:
    """Parse Stage 2 review verdict (PASS / CHANGES_REQUESTED / BLOCKED) ignoring fenced code blocks.

    When an explicit Findings heading (`## Findings`, `### Review Findings`, etc.) appears outside code
    fences, findings are extracted only from that section so verified-checklist bullets earlier in the
    summary never trigger false-positive contradictory-PASS overrides. Fails closed to
    CHANGES_REQUESTED when no explicit verdict trailer is emitted.
    """
    found: dict[str, str] = {}
    visible_lines: list[str] = []
    scoped_lines: list[str] = []
    has_findings_section = False
    section_level: int | None = None
    fence_char = ""
    fence_len = 0
    for line in (text or "").splitlines():
        fm = _FENCE_RE.match(line)
        if fm:
            run = fm.group(1)
            if not fence_char:
                fence_char, fence_len = run[0], len(run)
                continue
            if run[0] == fence_char and len(run) >= fence_len and not line.strip().strip(run[0]):
                fence_char, fence_len = "", 0
                continue
        if fence_char:
            continue
        visible_lines.append(line)
        m = _VERDICT_RE.match(line)
        if m:
            found[m.group(1).upper()] = m.group(2).strip().strip("`")
        hm = _ANY_HEADING_RE.match(line)
        if section_level is not None and hm and len(hm.group(1)) <= section_level:
            section_level = None
        if section_level is None:
            fh = _FINDINGS_HEADING_RE.match(line)
            if fh:
                has_findings_section = True
                section_level = len(fh.group(1))
                continue
        if section_level is not None and not hm:
            scoped_lines.append(line)

    findings = extract_findings("\n".join(scoped_lines if has_findings_section else visible_lines))

    summary = found.get("REVIEW_SUMMARY") or ""
    reason = found.get("RELAY_REASON") or ""
    raw_v = (found.get("REVIEW_VERDICT") or "").strip().strip("*`\"' ")
    m_tok = _SINGLE_VERDICT_RE.match(raw_v)
    tok = m_tok.group(1).upper() if m_tok else ""

    if tok == "PASS":
        verdict, inferred = "PASS", False
    elif tok in ("CHANGES_REQUESTED", "FAIL"):
        verdict, inferred = "CHANGES_REQUESTED", False
    elif tok == "BLOCKED":
        verdict, inferred = "BLOCKED", False
    else:
        verdict, inferred = "CHANGES_REQUESTED", True
        if raw_v:
            summary = summary or f"Reviewer emitted ambiguous/template REVIEW_VERDICT={raw_v!r} (fail-closed)."
        else:
            summary = summary or "Reviewer omitted an explicit REVIEW_VERDICT trailer (fail-closed)."

    blocking_findings = _blocking_findings(findings)
    contradictory_pass = tok == "PASS" and bool(blocking_findings)
    if contradictory_pass:
        verdict, inferred = "CHANGES_REQUESTED", True
        annotation = "Contradictory PASS with P0/P1/P2 findings; failed closed to CHANGES_REQUESTED."
        summary = f"{summary} {annotation}".strip() if summary else annotation

    return {
        "verdict": verdict,
        "inferred": inferred,
        "contradictory_pass": contradictory_pass,
        "summary": summary,
        "reason": reason,
        "findings": findings,
        "blocking_findings": blocking_findings,
    }
