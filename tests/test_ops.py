"""Behavioral tests for the sandboxed pure-CLI ops toolkit (relaypass_qoder.ops)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from relaypass_qoder.ops import MAX_SINGLE_FILE_BYTES, WorkspaceOps, parse_read_spec


def test_parse_read_spec_handles_ranges_and_windows_paths():
    assert parse_read_spec("foo/bar.py") == {"path": "foo/bar.py"}
    assert parse_read_spec("foo/bar.py:10") == {"path": "foo/bar.py", "start_line": 10, "end_line": 10}
    assert parse_read_spec("foo/bar.py:10-25") == {"path": "foo/bar.py", "start_line": 10, "end_line": 25}
    assert parse_read_spec(r"C:\repo\foo.py") == {"path": r"C:\repo\foo.py"}
    assert parse_read_spec(r"C:\repo\foo.py:5-12") == {
        "path": r"C:\repo\foo.py",
        "start_line": 5,
        "end_line": 12,
    }


def test_batch_read_slices_and_jail_and_deny_and_truncation(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret", encoding="utf-8")

    (ws / "a.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    (ws / "b.bin").write_bytes(b"\x00\x01\x02binary")
    (ws / "secrets.env").write_text("API_KEY=123", encoding="utf-8")

    ops = WorkspaceOps(ws, deny_globs=["*.env"])
    res = ops.batch_read(
        [
            {"path": "a.py", "start_line": 2, "end_line": 3},
            {"path": "../secret.txt"},
            {"path": str(outside)},
            {"path": "secrets.env"},
            {"path": "b.bin"},
            {"path": "missing.py"},
        ]
    )
    assert res.exit_code == 0
    assert "2 | line2" in res.text
    assert "3 | line3" in res.text
    assert "line1" not in res.text
    assert "top secret" not in res.text
    assert "API_KEY" not in res.text
    assert "ERROR[rejected]" in res.text
    assert "ERROR[binary]" in res.text
    assert "ERROR[missing]" in res.text

    # Byte budget truncation
    (ws / "big.txt").write_text("x" * 1000, encoding="utf-8")
    trunc = ops.batch_read([{"path": "big.txt"}, {"path": "a.py"}], max_total_bytes=120)
    assert trunc.exit_code == 0
    assert "truncated at max_total_bytes=120" in trunc.text
    assert "file(s) skipped" in trunc.text


def test_batch_read_rejects_oversized_file_and_symlink_escape(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    big = ws / "huge.txt"
    with big.open("wb") as fh:
        fh.truncate(MAX_SINGLE_FILE_BYTES + 1)

    ops = WorkspaceOps(ws)
    res = ops.batch_read([{"path": "huge.txt"}])
    assert "ERROR[too_large]" in res.text

    link = ws / "escape.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    res_link = ops.batch_read([{"path": "escape.txt"}])
    assert "ERROR[rejected]" in res_link.text
    assert "nope" not in res_link.text


def test_repo_outline_python_exact_limit_and_regex_languages(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mod.py").write_text(
        "class Foo:\n    def bar(self, x: int) -> str:\n        return str(x)\n\n"
        "async def baz() -> None:\n    pass\n\nX = 1\n",
        encoding="utf-8",
    )
    (ws / "app.ts").write_text(
        "export interface Config { id: string }\nexport const run = async (n: number) => n;\n",
        encoding="utf-8",
    )
    (ws / "helper.ps1").write_text("function Invoke-Thing { param($x) }\n", encoding="utf-8")

    ops = WorkspaceOps(ws, deny_globs=["app.ts"])
    # Exact symbol count == 3 followed by trailing assignment X = 1 must NOT falsely set truncated=True.
    exact = ops.repo_outline(["mod.py"], max_symbols=3)
    assert exact.exit_code == 0
    assert "class Foo:" in exact.text
    assert "def bar(self, x: int) -> str:" in exact.text
    assert "async def baz() -> None:" in exact.text
    assert "truncated" not in exact.text

    # Over limit truncates cleanly
    capped = ops.repo_outline(["mod.py"], max_symbols=2)
    assert "truncated at max_symbols=2" in capped.text

    # Regex outline + deny enforcement
    multi = ops.repo_outline(["app.ts", "helper.ps1", "../outside.py"])
    assert "ERROR[rejected]" in multi.text
    assert "L1 function Invoke-Thing" in multi.text
    assert "Config" not in multi.text


def test_run_verify_whitelist_src_pythonpath_and_truncation(tmp_path: Path):
    ws = tmp_path / "ws"
    pkg = ws / "src" / "demo_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")

    ops_empty = WorkspaceOps(ws)
    assert ops_empty.run_verify().exit_code == 2

    cmd = f'"{sys.executable}" -X utf8 -c "import demo_pkg; print(demo_pkg.VALUE)"'
    noisy_cmd = f'"{sys.executable}" -X utf8 -c "print(\'A\' * 20000)"'
    ops = WorkspaceOps(ws, verify_cmds=[cmd, noisy_cmd])

    ok = ops.run_verify(command_index=0)
    assert ok.exit_code == 0
    assert "42" in ok.text
    assert "truncated: false" in ok.text

    bad_idx = ops.run_verify(command_index=9)
    assert bad_idx.exit_code == 2
    assert "command_index_out_of_range" in bad_idx.text

    noisy = ops.run_verify(command_index=1, max_chars=600)
    assert noisy.exit_code == 0
    assert "truncated: true" in noisy.text
    assert "truncated " in noisy.text

    # Direct argv execution (used by `relaypass-qoder ops verify -- <cmd...>`)
    direct = ops.run_verify(command_argv=[sys.executable, "-X", "utf8", "-c", "import demo_pkg; print(demo_pkg.VALUE)"])
    assert direct.exit_code == 0
    assert "42" in direct.text

    # Reject escaping extra_pytest_target
    esc = ops.run_verify(command_index=0, extra_pytest_target="../escape.py")
    assert esc.exit_code == 2
    assert "ERROR[invalid_target]" in esc.text


def test_windows_backslash_splitting_preserves_paths():
    if os.name != "nt":
        pytest.skip("Windows-specific path preservation test")
    from relaypass_qoder.ops import _split_command

    tokens = _split_command(r"D:\venv\Scripts\python.exe -m pytest tests\test_a.py")
    assert tokens[0] == r"D:\venv\Scripts\python.exe"
    assert tokens[-1] == r"tests\test_a.py"


def test_cli_ops_read_outline_and_verify_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from relaypass_qoder.cli import main as cli_main

    ws = tmp_path / "ws"
    pkg = ws / "src" / "mini"
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    rc_read = cli_main(["ops", "read", "--cwd", str(ws), "src/mini/mod.py:1-2"])
    out_read = capsys.readouterr().out
    assert rc_read == 0
    assert "1 | def greet" in out_read

    rc_outline = cli_main(["ops", "outline", "--cwd", str(ws), "src/mini/mod.py"])
    out_outline = capsys.readouterr().out
    assert rc_outline == 0
    assert "def greet(name: str) -> str:" in out_outline

    rc_verify = cli_main(
        ["ops", "verify", "--cwd", str(ws), "--", sys.executable, "-X", "utf8", "-c", "import mini.mod; print(mini.mod.greet('ok'))"]
    )
    out_verify = capsys.readouterr().out
    assert rc_verify == 0
    assert "hi ok" in out_verify


def test_run_verify_injects_pythonpath_for_flat_layout_python_repo(tmp_path: Path):
    ws = tmp_path / "flat_repo"
    pkg = ws / "flatpkg"
    pkg.mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname = 'flatpkg'\n", encoding="utf-8")
    (pkg / "__init__.py").write_text("ANSWER = 77\n", encoding="utf-8")

    ops = WorkspaceOps(ws)
    res = ops.run_verify(command_argv=[sys.executable, "-X", "utf8", "-c", "import flatpkg; print(flatpkg.ANSWER)"])
    assert res.exit_code == 0
    assert "77" in res.text
    # Empty stderr must not append a trailing `--- stderr ---\n<empty>` footer that hides the real last line.
    assert "<empty>" not in res.text
    assert [ln.strip() for ln in res.text.splitlines() if ln.strip()][-1] == "77"
