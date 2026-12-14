"""Offline unit tests for scripts/release_notes.py and repository CHANGELOG.md parity."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "release_notes.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_notes", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rn = _load_module()


def test_validate_tag_accepts_semver_and_rejects_invalid():
    assert rn.validate_tag("v0.7.4") == "0.7.4"
    assert rn.validate_tag("v1.0.0-rc.1") == "1.0.0-rc.1"
    for bad in ("0.7.4", "v0.7", "v01.2.3", "release-1", ""):
        with pytest.raises(ValueError, match="Invalid SemVer"):
            rn.validate_tag(bad)


def test_previous_semver_tag_orders_prereleases_correctly():
    tags = ["v0.6.0", "v0.7.0", "v0.7.4-rc.1", "v0.7.4", "v0.7.10", "not-a-tag"]
    assert rn.previous_semver_tag("v0.7.4", tags) == "v0.7.4-rc.1"
    assert rn.previous_semver_tag("v0.7.10", tags) == "v0.7.4"
    assert rn.previous_semver_tag("v0.6.0", tags) is None


def test_extract_changelog_entry_promotes_subheadings_and_keeps_fenced_headings():
    sample = (
        "# Changelog\n\n"
        "## [0.8.0] - 2026-12-15 — Unified Release Pipeline\n\n"
        "### Highlights\n"
        "- **Feature A**: details.\n\n"
        "```markdown\n"
        "### Do Not Promote Inside Fence\n"
        "```\n\n"
        "## [0.7.4] - 2026-12-14 — Older Release\n\n"
        "### Highlights\n"
        "- Old item.\n"
    )
    theme, body = rn.extract_changelog_entry(sample, "0.8.0")
    assert theme == "Unified Release Pipeline"
    assert body.startswith("## Highlights\n- **Feature A**: details.")
    assert "### Do Not Promote Inside Fence" in body
    assert "Old item." not in body


def test_extract_changelog_entry_fails_loud_when_missing_or_empty():
    with pytest.raises(ValueError, match="no section"):
        rn.extract_changelog_entry("# Changelog\n\n## [0.7.4] - 2026-12-14\n- x\n", "0.9.0")
    with pytest.raises(ValueError, match="is empty"):
        rn.extract_changelog_entry("# Changelog\n\n## [0.9.0] - 2026-12-14 — Empty\n\n## [0.8.0]\n- y\n", "0.9.0")


def test_render_release_for_repo_changelog_matches_current_version_and_format(tmp_path: Path):
    import relaypass_qoder

    tag = f"v{relaypass_qoder.__version__}"
    out_title = tmp_path / "title.txt"
    out_body = tmp_path / "body.md"
    rc = rn.main(
        [
            "--tag",
            tag,
            "--repo",
            "YOIMIYA66/relaypass-qoder",
            "--changelog",
            str(REPO_ROOT / "CHANGELOG.md"),
            "--init-file",
            str(REPO_ROOT / "relaypass_qoder" / "__init__.py"),
            "--prev-tag",
            "v0.7.6",
            "--check-version",
            "--out-title",
            str(out_title),
            "--out-body",
            str(out_body),
            "--json",
        ]
    )
    assert rc == 0
    title = out_title.read_text(encoding="utf-8").strip()
    body = out_body.read_text(encoding="utf-8")
    assert title.startswith(f"{tag} — ")
    assert body.startswith("## Highlights\n")
    assert f"## Full Changelog\n- https://github.com/YOIMIYA66/relaypass-qoder/compare/v0.7.6...{tag}\n" in body
    # Ensure pure UTF-8 without BOM.
    assert not out_body.read_bytes().startswith(b"\xef\xbb\xbf")


def test_cli_fails_loud_on_version_mismatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    rc = rn.main(
        [
            "--tag",
            "v9.9.9",
            "--changelog",
            str(REPO_ROOT / "CHANGELOG.md"),
            "--init-file",
            str(REPO_ROOT / "relaypass_qoder" / "__init__.py"),
            "--check-version",
            "--no-git-tags",
        ]
    )
    assert rc == 1
    assert "does not match" in capsys.readouterr().err


def test_render_release_first_tag_uses_commits_link(tmp_path: Path):
    ch = tmp_path / "CHANGELOG.md"
    ch.write_text("## [0.6.0] - 2026-12-14 — First\n\n### Highlights\n- Hello.\n", encoding="utf-8")
    title, body = rn.render_release("v0.6.0", changelog_path=ch, repo="example/repo", prev_tag=None)
    assert title == "v0.6.0 — First"
    assert "## Full Changelog\n- https://github.com/example/repo/commits/v0.6.0\n" in body


def test_repo_changelog_covers_all_v06_v07_releases(capsys: pytest.CaptureFixture[str]):
    for ver in ("0.6.0", "0.7.0", "0.7.1", "0.7.2", "0.7.3", "0.7.4"):
        rc = rn.main(
            [
                "--tag",
                f"v{ver}",
                "--changelog",
                str(REPO_ROOT / "CHANGELOG.md"),
                "--no-git-tags",
                "--json",
            ]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["title"].startswith(f"v{ver} — ")
        assert data["body"].startswith("## Highlights\n")
