"""Extract standardized GitHub Release titles and Markdown notes from CHANGELOG.md."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_CORE = r"(?:0|[1-9]\d*)"
_IDENT = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER_TAG_RE = re.compile(rf"^v{_CORE}\.{_CORE}\.{_CORE}(?:-{_IDENT}(?:\.{_IDENT})*)?$")
LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s+https?://")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def validate_tag(tag: str) -> str:
    """Validate a SemVer 2.0.0 `vX.Y.Z` tag and return the bare version string."""
    cleaned = tag.strip()
    if not SEMVER_TAG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid SemVer 2.0.0 tag {tag!r} (expected e.g. 'v0.7.4' or 'v0.8.0-rc.1').")
    return cleaned[1:]


def read_package_version(init_file: Path) -> str:
    """Read `__version__` from a Python package `__init__.py` file."""
    text = init_file.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if match is None:
        raise ValueError(f"Could not find __version__ assignment in {init_file}.")
    return match.group(1).strip()


def semver_key(tag: str) -> tuple[int, int, int, tuple[Any, ...]]:
    """Return a SemVer 2.0.0 precedence sort key for a validated `vX.Y.Z[-pre]` tag."""
    version = validate_tag(tag)
    core, _, pre = version.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    if not pre:
        pre_key: tuple[Any, ...] = (1,)
    else:
        pre_key = (0, tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in pre.split(".")))
    return (major, minor, patch, pre_key)


def previous_semver_tag(current_tag: str, tags: list[str]) -> str | None:
    """Return the highest valid SemVer tag strictly lower than `current_tag`."""
    cur_key = semver_key(current_tag)
    older = [t.strip() for t in tags if SEMVER_TAG_RE.fullmatch(t.strip()) and semver_key(t.strip()) < cur_key]
    return max(older, key=semver_key) if older else None


def _list_git_tags(cwd: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), "tag", "--list", "v*"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


def _promote_subheadings(lines: list[str]) -> list[str]:
    """Promote `###`..`######` Markdown headings by one level outside fenced code blocks."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        fm = FENCE_RE.match(line)
        if fm:
            run = fm.group(1)
            if not fence_char:
                fence_char, fence_len = run[0], len(run)
            elif run[0] == fence_char and len(run) >= fence_len and not line.strip().strip(run[0]):
                fence_char, fence_len = "", 0
            out.append(line)
            continue
        if not fence_char:
            hm = re.match(r"^(\s{0,3})(#{3,6})(\s+.*)$", line)
            if hm:
                out.append(f"{hm.group(1)}{hm.group(2)[1:]}{hm.group(3)}")
                continue
        out.append(line)
    return out


def extract_changelog_entry(changelog_text: str, version: str) -> tuple[str, str]:
    """Extract `(theme, body)` for `version` from Keep-a-Changelog text.

    Matches `## [X.Y.Z] - YYYY-MM-DD — <Theme>` (or without date/theme), promotes `### ` subsections
    to `## ` so `### Highlights` renders as `## Highlights`, and fails loud if missing or empty.
    """
    lines = changelog_text.splitlines()
    header_re = re.compile(
        rf"^##\s+\[?v?{re.escape(version)}\]?(?:\s*-\s*\d{{4}}-\d{{2}}-\d{{2}})?(?:\s*(?:—|--)\s*(\S.*?))?\s*$"
    )
    start: int | None = None
    theme = ""
    for idx, line in enumerate(lines):
        m = header_re.match(line)
        if m:
            start = idx + 1
            theme = (m.group(1) or "").strip()
            break
    if start is None:
        raise ValueError(f"CHANGELOG.md has no section for version {version!r}.")
    raw_body: list[str] = []
    for line in lines[start:]:
        if line.startswith("## ") or LINK_REF_RE.match(line):
            break
        raw_body.append(line)
    body = "\n".join(_promote_subheadings(raw_body)).strip()
    if not body:
        raise ValueError(f"CHANGELOG.md section for version {version!r} is empty.")
    return theme, body


def render_release(
    tag: str,
    *,
    changelog_path: Path,
    repo: str,
    prev_tag: str | None = None,
    title_override: str = "",
) -> tuple[str, str]:
    """Render standardized `(title, body)` for a GitHub Release from `CHANGELOG.md`."""
    version = validate_tag(tag)
    if not changelog_path.is_file():
        raise ValueError(f"Changelog file not found: {changelog_path}")
    theme, body = extract_changelog_entry(changelog_path.read_text(encoding="utf-8"), version)
    title = title_override.strip() or (f"{tag} — {theme}" if theme else tag)
    if "## Full Changelog" not in body and "**Full Changelog**:" not in body:
        if prev_tag:
            compare_url = f"https://github.com/{repo}/compare/{prev_tag}...{tag}"
        else:
            compare_url = f"https://github.com/{repo}/commits/{tag}"
        body = f"{body}\n\n## Full Changelog\n- {compare_url}"
    return title, body + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate release version and render GitHub Release notes.")
    parser.add_argument("--tag", required=True, help="SemVer release tag (e.g. v0.7.4)")
    parser.add_argument("--repo", default="YOIMIYA66/relaypass-qoder", help="GitHub owner/repo slug")
    parser.add_argument("--changelog", type=Path, default=Path("CHANGELOG.md"))
    parser.add_argument("--init-file", type=Path, default=Path("relaypass_qoder/__init__.py"))
    parser.add_argument("--prev-tag", default=None, help="Explicit previous SemVer tag (auto-detected if omitted)")
    parser.add_argument("--no-git-tags", action="store_true", help="Do not query git tags when --prev-tag is omitted")
    parser.add_argument("--title", default="", help="Optional explicit release title override")
    parser.add_argument("--check-version", action="store_true", help="Verify __version__ in --init-file matches --tag")
    parser.add_argument("--out-title", type=Path, default=None, help="Write release title to file (UTF-8, no BOM)")
    parser.add_argument("--out-body", type=Path, default=None, help="Write release Markdown body to file (UTF-8, no BOM)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    try:
        version = validate_tag(args.tag)
        if args.check_version:
            pkg_ver = read_package_version(args.init_file)
            if pkg_ver != version:
                raise ValueError(f"Tag {args.tag} does not match {args.init_file} __version__={pkg_ver!r}.")
        prev = args.prev_tag
        if prev is None and not args.no_git_tags:
            prev = previous_semver_tag(args.tag.strip(), _list_git_tags(args.changelog.resolve().parent))
        title, body = render_release(
            args.tag.strip(),
            changelog_path=args.changelog,
            repo=args.repo,
            prev_tag=prev,
            title_override=args.title,
        )
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"release_notes error: {exc}\n")
        return 1

    if args.out_title is not None:
        args.out_title.write_text(title + "\n", encoding="utf-8", newline="\n")
    if args.out_body is not None:
        args.out_body.write_text(body, encoding="utf-8", newline="\n")
    if args.as_json:
        payload = {"tag": args.tag.strip(), "version": version, "prev_tag": prev, "title": title, "body": body}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    elif args.out_title is None and args.out_body is None:
        sys.stdout.write(f"# {title}\n\n{body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
