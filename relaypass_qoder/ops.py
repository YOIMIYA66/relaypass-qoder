"""Minimal, sandboxed, stdlib-only CLI ops toolkit for token- and turn-efficient workflows.

Three workspace-jailed subcommands exposed under ``relaypass-qoder ops``:

* ``read``    - numbered multi-file line ranges in one invocation (``path[:start-end]``).
* ``outline`` - Python AST + JS/TS/Go/Rust/PS1 regex symbol outline without dumping bodies.
* ``verify``  - run a verification command with automatic worktree ``PYTHONPATH=src``,
  ``PYTHONUTF8=1``, and bounded head+tail stdout/stderr truncation.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MAX_TOTAL_BYTES = 64_000
CAP_MAX_TOTAL_BYTES = 128_000
MAX_SINGLE_FILE_BYTES = 2_000_000
MAX_BATCH_FILES = 20
DEFAULT_MAX_SYMBOLS = 200
MAX_OUTLINE_FILES = 30
VERIFY_TIMEOUT_S = 300
MAX_VERIFY_CHARS = 12_000

_PY_SUFFIXES = {".py"}
_REGEX_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".ps1"}
_SPEC_RANGE_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)(?:-(?P<end>\d+))?$")


class PathViolation(Exception):
    """Raised when a requested path escapes the workspace root."""


class DeniedPath(Exception):
    """Raised when a requested path matches a deny glob."""


_REGEX_PATTERNS: dict[str, list[tuple[re.Pattern[str], str]]] = {
    ".ts": [
        (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), "class"),
        (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?interface\s+([A-Za-z_$][\w$]*)"), "interface"),
        (
            re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"),
            "function",
        ),
        (
            re.compile(
                r"^\s*(?:export\s+)?(?:default\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)"
                r"\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
            ),
            "const",
        ),
    ],
    ".go": [
        (re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\("), "func"),
        (re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+struct\b"), "struct"),
        (re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+interface\b"), "interface"),
    ],
    ".rs": [
        (
            re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"),
            "fn",
        ),
        (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+([A-Za-z_]\w*)"), "struct"),
        (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+([A-Za-z_]\w*)"), "enum"),
        (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+([A-Za-z_]\w*)"), "trait"),
        (re.compile(r"^\s*(?:pub\s+)?impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<> ]*)"), "impl"),
    ],
    ".ps1": [
        (re.compile(r"^\s*function\s+([A-Za-z_][\w-]*)"), "function"),
        (re.compile(r"^\s*class\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*(?:filter|workflow)\s+([A-Za-z_][\w-]*)"), "filter"),
    ],
}
_REGEX_PATTERNS[".tsx"] = _REGEX_PATTERNS[".ts"]
_REGEX_PATTERNS[".js"] = _REGEX_PATTERNS[".ts"]
_REGEX_PATTERNS[".jsx"] = _REGEX_PATTERNS[".ts"]


@dataclass(frozen=True)
class OpsResult:
    text: str
    exit_code: int = 0


def _normalize_glob(pattern: str) -> str:
    pat = pattern.replace("\\", "/").strip()
    return pat.removeprefix("./").lstrip("/")


def _is_denied(root: Path, resolved: Path, deny_globs: list[str]) -> bool:
    rel = resolved.relative_to(root).as_posix()
    basename = resolved.name
    for raw in deny_globs:
        pat = _normalize_glob(raw)
        if not pat:
            continue
        if fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(basename, pat):
            return True
        prefix = pat.rstrip("/")
        if prefix and (rel == prefix or rel.startswith(prefix + "/")):
            return True
    return False


def _int_arg(value: Any, *, default: int, minimum: int, maximum: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    result = value
    if maximum is not None:
        result = min(result, maximum)
    if result < minimum:
        return None
    return result


def _decode_bytes(data: bytes | None) -> str:
    if not data:
        return ""
    return data.decode("utf-8", errors="replace")


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def _bounded_head_tail(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    marker = f"\n... [truncated {len(text) - limit} chars] ...\n"
    budget = limit - len(marker)
    if budget <= 2:
        return text[:limit], True
    head = int(budget * 0.6)
    tail = budget - head
    return text[:head] + marker + text[-tail:], True


def parse_read_spec(spec: str) -> dict[str, Any]:
    """Parse ``path`` or ``path:start`` or ``path:start-end`` into a batch_read entry."""
    match = _SPEC_RANGE_RE.match(spec)
    if match:
        path = match.group("path")
        # Avoid splitting a Windows drive prefix like C:\foo when no line range follows.
        if len(path) == 1 and path.isalpha():
            return {"path": spec}
        start = int(match.group("start"))
        end_raw = match.group("end")
        entry: dict[str, Any] = {"path": path, "start_line": start}
        entry["end_line"] = int(end_raw) if end_raw is not None else start
        return entry
    return {"path": spec}


class WorkspaceOps:
    """Workspace-jailed read, outline, and verify operations."""

    def __init__(
        self,
        cwd: Path,
        *,
        deny_globs: list[str] | None = None,
        verify_cmds: list[str] | None = None,
    ) -> None:
        self._root = Path(cwd).resolve()
        self._deny_globs = list(deny_globs or [])
        self._verify_cmds = list(verify_cmds or [])

    def _resolve(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise PathViolation("empty path")
        candidate = Path(raw)
        resolved = candidate.resolve() if candidate.is_absolute() else (self._root / candidate).resolve()
        try:
            resolved.relative_to(self._root)
        except ValueError as exc:
            raise PathViolation(f"path escapes workspace root: {raw}") from exc
        if resolved == self._root:
            raise PathViolation(f"path is the workspace root, not a file: {raw}")
        if _is_denied(self._root, resolved, self._deny_globs):
            raise DeniedPath(f"path matches deny_globs: {raw}")
        return resolved

    def _rel(self, resolved: Path) -> str:
        return resolved.relative_to(self._root).as_posix()

    def batch_read(
        self,
        files: list[dict[str, Any]],
        *,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    ) -> OpsResult:
        if not isinstance(files, list) or not files:
            return OpsResult("ERROR[invalid_files] 'files' must be a non-empty list", exit_code=2)
        if len(files) > MAX_BATCH_FILES:
            return OpsResult(f"ERROR[too_many_files] at most {MAX_BATCH_FILES} files per call", exit_code=2)
        budget = _int_arg(
            max_total_bytes,
            default=DEFAULT_MAX_TOTAL_BYTES,
            minimum=1,
            maximum=CAP_MAX_TOTAL_BYTES,
        )
        if budget is None:
            return OpsResult("ERROR[invalid_max_total_bytes] must be a positive integer", exit_code=2)

        blocks: list[str] = []
        used = 0
        truncated = False
        skipped = 0
        for entry in files:
            if truncated:
                skipped += 1
                continue
            if not isinstance(entry, dict):
                block = "=== <invalid> ===\nERROR[invalid_entry]: expected object"
            else:
                block = self._read_one(entry)
            payload = block.encode("utf-8")
            remaining = budget - used
            if remaining <= 0:
                truncated = True
                skipped += 1
                continue
            if len(payload) + 1 <= remaining:
                blocks.append(block)
                used += len(payload) + 1
                continue
            marker = f"\n... [truncated at max_total_bytes={budget}] ...\n"
            allowance = max(0, remaining - len(marker.encode("utf-8")))
            head = payload[:allowance].decode("utf-8", errors="ignore")
            blocks.append(head + marker)
            used = budget
            truncated = True
            skipped += len(files) - len(blocks)
            break
        if skipped:
            blocks.append(f"[batch stopped: max_total_bytes={budget} reached; {skipped} file(s) skipped]")
        return OpsResult("\n".join(blocks), exit_code=0)

    def _read_one(self, entry: dict[str, Any]) -> str:
        raw_path = entry.get("path")
        try:
            resolved = self._resolve(raw_path)
        except (PathViolation, DeniedPath) as exc:
            return f"=== {raw_path} ===\nERROR[rejected]: {exc}"
        rel = self._rel(resolved)
        if resolved.is_dir():
            return f"=== {rel} ===\nERROR[is_directory]: path is a directory"
        if not resolved.is_file():
            return f"=== {rel} ===\nERROR[missing]: file not found"
        try:
            file_size = resolved.stat().st_size
            if file_size > MAX_SINGLE_FILE_BYTES:
                return (
                    f"=== {rel} ===\nERROR[too_large]: file size {file_size} bytes "
                    f"exceeds MAX_SINGLE_FILE_BYTES={MAX_SINGLE_FILE_BYTES}"
                )
            data = resolved.read_bytes()
        except OSError as exc:
            return f"=== {rel} ===\nERROR[io]: {exc}"
        if _looks_binary(data):
            return f"=== {rel} ===\nERROR[binary]: binary file not read"
        text = data.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        start = _int_arg(entry.get("start_line"), default=1, minimum=1)
        end = _int_arg(entry.get("end_line"), default=len(lines) or 1, minimum=1)
        if start is None or end is None:
            return f"=== {rel} ===\nERROR[invalid_range]: start_line/end_line must be positive integers"
        if end < start:
            return f"=== {rel} ===\nERROR[invalid_range]: end_line < start_line"
        if not lines:
            return f"=== {rel} ===\n(empty file)"
        if start > len(lines):
            return f"=== {rel} ===\n(start_line {start} beyond EOF; file has {len(lines)} lines)"
        end = min(end, len(lines))
        width = len(str(end))
        body = "\n".join(f"{n:>{width}} | {lines[n - 1]}" for n in range(start, end + 1))
        return f"=== {rel} (lines {start}-{end} of {len(lines)}) ===\n{body}"

    def repo_outline(
        self,
        paths: list[str],
        *,
        max_symbols: int = DEFAULT_MAX_SYMBOLS,
    ) -> OpsResult:
        if not isinstance(paths, list) or not paths:
            return OpsResult("ERROR[invalid_paths] 'paths' must be a non-empty list", exit_code=2)
        if len(paths) > MAX_OUTLINE_FILES:
            return OpsResult(f"ERROR[too_many_paths] at most {MAX_OUTLINE_FILES} paths per call", exit_code=2)
        limit = _int_arg(max_symbols, default=DEFAULT_MAX_SYMBOLS, minimum=1)
        if limit is None:
            return OpsResult("ERROR[invalid_max_symbols] must be a positive integer", exit_code=2)

        blocks: list[str] = []
        remaining = limit
        truncated = False
        not_scanned = 0
        for raw_path in paths:
            if remaining <= 0:
                truncated = True
                not_scanned += 1
                continue
            block, consumed, hits_limit = self._outline_one(raw_path, remaining)
            blocks.append(block)
            remaining -= consumed
            if hits_limit:
                truncated = True
        if truncated:
            blocks.append(f"[outline stopped after max_symbols={limit}; {not_scanned} path(s) not scanned]")
        return OpsResult("\n".join(blocks), exit_code=0)

    def _outline_one(self, raw_path: Any, max_symbols: int) -> tuple[str, int, bool]:
        try:
            resolved = self._resolve(raw_path)
        except (PathViolation, DeniedPath) as exc:
            return (f"=== {raw_path} ===\nERROR[rejected]: {exc}", 0, False)
        rel = self._rel(resolved)
        if resolved.is_dir():
            return (f"=== {rel} ===\nERROR[is_directory]: path is a directory", 0, False)
        if not resolved.is_file():
            return (f"=== {rel} ===\nERROR[missing]: file not found", 0, False)
        try:
            file_size = resolved.stat().st_size
            if file_size > MAX_SINGLE_FILE_BYTES:
                msg = (
                    f"=== {rel} ===\nERROR[too_large]: file size {file_size} bytes "
                    f"exceeds MAX_SINGLE_FILE_BYTES={MAX_SINGLE_FILE_BYTES}"
                )
                return (msg, 0, False)
            data = resolved.read_bytes()
        except OSError as exc:
            return (f"=== {rel} ===\nERROR[io]: {exc}", 0, False)
        if _looks_binary(data):
            return (f"=== {rel} ===\nERROR[binary]: binary file not outlined", 0, False)
        text = data.decode("utf-8-sig", errors="replace")
        suffix = resolved.suffix.lower()
        if suffix in _PY_SUFFIXES:
            try:
                entries, truncated = _python_outline(text, max_symbols)
            except SyntaxError as exc:
                return (f"=== {rel} ===\nERROR[syntax]: {exc.msg} (line {exc.lineno})", 0, False)
        elif suffix in _REGEX_SUFFIXES:
            entries, truncated = _regex_outline(text, suffix, max_symbols)
        else:
            return (f"=== {rel} ===\nERROR[unsupported]: no outline extractor for '{suffix}'", 0, False)
        body = _outline_block(rel, entries, truncated, max_symbols)
        return (body, len(entries), truncated)

    def run_verify(
        self,
        *,
        command_index: int = 0,
        command_argv: list[str] | None = None,
        extra_pytest_target: str | None = None,
        timeout: int = VERIFY_TIMEOUT_S,
        max_chars: int = MAX_VERIFY_CHARS,
    ) -> OpsResult:
        if command_argv is not None:
            argv = [str(part) for part in command_argv if str(part)]
            if not argv:
                return OpsResult("ERROR[invalid_command] command argv is empty", exit_code=2)
            command_label = " ".join(argv)
        else:
            if isinstance(command_index, bool) or not isinstance(command_index, int):
                return OpsResult("ERROR[invalid_command_index] command_index must be an integer", exit_code=2)
            if not self._verify_cmds:
                return OpsResult(
                    "ERROR[no_verify_commands] verify_cmds whitelist is empty; refusing to run anything",
                    exit_code=2,
                )
            if command_index < 0 or command_index >= len(self._verify_cmds):
                return OpsResult(
                    f"ERROR[command_index_out_of_range] command_index={command_index} "
                    f"not in 0..{len(self._verify_cmds) - 1}",
                    exit_code=2,
                )
            command_label = self._verify_cmds[command_index]
            try:
                argv = _split_command(command_label)
            except ValueError as exc:
                return OpsResult(f"ERROR[invalid_command] cannot parse whitelisted command: {exc}", exit_code=2)
            if not argv:
                return OpsResult("ERROR[invalid_command] whitelisted command is empty", exit_code=2)

        if extra_pytest_target is not None:
            if not isinstance(extra_pytest_target, str) or not extra_pytest_target.strip():
                return OpsResult("ERROR[invalid_target] extra_pytest_target must be a non-empty string", exit_code=2)
            target = extra_pytest_target.strip()
            if target.startswith("-"):
                return OpsResult("ERROR[invalid_target] extra_pytest_target must not start with '-'", exit_code=2)
            path_part = target.split("::", 1)[0]
            try:
                self._resolve(path_part)
            except (PathViolation, DeniedPath) as exc:
                return OpsResult(f"ERROR[invalid_target] {exc}", exit_code=2)
            argv.append(target)

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        src_dir = self._root / "src"
        py_entry: Path | None = None
        if src_dir.is_dir():
            py_entry = src_dir
        elif any((self._root / marker).is_file() for marker in ("pyproject.toml", "setup.py", "setup.cfg")):
            py_entry = self._root
        if py_entry is not None:
            existing = env.get("PYTHONPATH")
            env["PYTHONPATH"] = str(py_entry) + (os.pathsep + existing if existing else "")

        started = time.perf_counter()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(self._root),
                env=env,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            return OpsResult(f"ERROR[command_not_found] {exc}", exit_code=127)
        except subprocess.TimeoutExpired as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            body = _verify_body(_decode_bytes(exc.stdout), _decode_bytes(exc.stderr))
            header = f"ERROR[timeout] command exceeded {timeout}s (elapsed_ms={elapsed})\n"
            bounded, trunc = _bounded_head_tail(body, max(256, max_chars - len(header) - 64))
            return OpsResult(header + f"truncated: {str(trunc).lower()}\n" + bounded, exit_code=124)
        except OSError as exc:
            return OpsResult(f"ERROR[execution_failed] {exc}", exit_code=1)

        elapsed = int((time.perf_counter() - started) * 1000)
        body = _verify_body(_decode_bytes(proc.stdout), _decode_bytes(proc.stderr))
        header = f"command: {command_label}\nexit_code: {proc.returncode}\nelapsed_ms: {elapsed}\n"
        bounded, trunc = _bounded_head_tail(body, max(256, max_chars - len(header) - 64))
        return OpsResult(header + f"truncated: {str(trunc).lower()}\n" + bounded, exit_code=proc.returncode)


def _split_command(command: str) -> list[str]:
    """Split a command string while preserving Windows backslashes in unquoted paths."""
    raw_tokens = shlex.split(command, posix=(os.name != "nt"))
    if os.name == "nt":
        # Strip surrounding double/single quotes left by posix=False on Windows.
        cleaned: list[str] = []
        for tok in raw_tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return raw_tokens


def _verify_body(stdout: str, stderr: str) -> str:
    parts: list[str] = []
    if stdout:
        parts.append(f"\n--- stdout ---\n{stdout}")
    if stderr:
        parts.append(f"\n--- stderr ---\n{stderr}")
    if not parts:
        return "\n(no output)\n"
    return "".join(parts) + "\n"


def _outline_block(rel: str, entries: list[tuple[int, str]], truncated: bool, max_symbols: int) -> str:
    lines = [f"=== {rel} ==="]
    if not entries:
        lines.append("  (no symbols detected)")
    else:
        for depth, entry in entries:
            lines.append("  " * (depth + 1) + entry)
    if truncated:
        lines.append(f"  ... truncated at max_symbols={max_symbols}")
    return "\n".join(lines)


def _python_outline(text: str, max_symbols: int) -> tuple[list[tuple[int, str]], bool]:
    tree = ast.parse(text)
    entries: list[tuple[int, str]] = []
    truncated = False

    def format_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        args = ast.unparse(node.args)
        returns = ""
        if node.returns is not None:
            annotation = ast.unparse(node.returns)
            returns = " -> " + (annotation if len(annotation) <= 60 else "...")
        return f"{prefix} {node.name}({args}){returns}:"

    def emit(depth: int, label: str, node: ast.AST) -> bool:
        nonlocal truncated
        if len(entries) >= max_symbols:
            truncated = True
            return False
        start = getattr(node, "lineno", 0)
        end = getattr(node, "end_lineno", None) or start
        entries.append((depth, f"L{start}-{end} {label}"))
        return True

    def visit(body: list[ast.stmt], depth: int) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not emit(depth, format_function(node), node):
                    return
            elif isinstance(node, ast.ClassDef):
                bases = [ast.unparse(base) for base in node.bases]
                label = f"class {node.name}({', '.join(bases)}):" if bases else f"class {node.name}:"
                if not emit(depth, label, node):
                    return
                visit(node.body, depth + 1)

    visit(tree.body, 0)
    return entries, truncated


def _regex_outline(text: str, suffix: str, max_symbols: int) -> tuple[list[tuple[int, str]], bool]:
    patterns = _REGEX_PATTERNS.get(suffix, [])
    entries: list[tuple[int, str]] = []
    truncated = False
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("//", "/*", "*")) or (suffix == ".ps1" and stripped.startswith("#")):
            continue
        for pattern, kind in patterns:
            match = pattern.match(line)
            if match is None:
                continue
            if len(entries) >= max_symbols:
                truncated = True
                return entries, truncated
            entries.append((0, f"L{lineno} {kind} {match.group(1).strip()}"))
            break
    return entries, truncated
