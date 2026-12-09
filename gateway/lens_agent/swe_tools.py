"""Mini SWE-Agent 本地文件读写与检索工具（全部经由 workspace 沙盒约束）。"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shutil
from pathlib import Path

from . import workspace
from .tools import Capability, Tool, _t

_MAX_READ_BYTES = 2 * 1024 * 1024     # 拒绝 >2MB 单文件（防止大日志/二进制撑爆上下文）
_MAX_READ_CHARS = 12_000
_MAX_GREP_CHARS = 8_000
_MAX_WRITE_BYTES = 512 * 1024         # 单次写文件上限 512KB


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}KB"
    return f"{n / (1024 * 1024):.1f}MB"


def _is_binary(path: Path) -> bool:
    with path.open("rb") as f:
        head = f.read(4096)
    return b"\x00" in head


# ---------------------------------------------------------------- list_dir


async def _list_dir(args: dict) -> str:
    raw = str(args.get("path") or "").strip()
    if not raw:
        return workspace.workspace_summary()
    limit = max(1, min(int(args.get("max_entries") or 50), 100))
    target = workspace.resolve_path(raw, for_write=False)
    if not target.exists():
        return _t(f"目录不存在：{target}", f"Directory not found: {target}")
    if not target.is_dir():
        return _t(f"不是目录：{target}", f"Not a directory: {target}")

    roots = workspace.get_workspace_roots()
    rows: list[str] = []
    truncated = False
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold())):
        if child.name in workspace.SKIP_DIRS or workspace.is_secret_path(child):
            continue
        resolved = child.resolve(strict=False)
        if workspace.is_secret_path(resolved) or not any(
            resolved == r or resolved.is_relative_to(r) for r in roots
        ):
            continue
        if len(rows) >= limit:
            truncated = True
            break
        if child.is_dir():
            rows.append(f"{child.name}/")
        else:
            try:
                sz = _fmt_size(child.stat().st_size)
            except OSError:
                sz = "?"
            rows.append(f"{child.name} ({sz})")

    header = f"Directory: {target} ({len(rows)} entries" + (", truncated)" if truncated else ")")
    return header + ("\n" + "\n".join(rows) if rows else "\n(empty)")


LIST_DIR = Tool(
    name="list_dir",
    description=_t(
        "列出工作区目录里的文件与子目录。不传 path 时返回允许访问的根目录和项目清单。",
        "List files and subdirectories in a workspace directory. Omit path to see "
        "allowed workspace roots and top-level projects.",
    ),
    capability=Capability.READ,
    budget_ms=2000,
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Directory path (absolute, ~/..., or relative to workspace). Omit for overview.",
            },
            "max_entries": {
                "type": "integer",
                "description": "Max entries to return (default 50, max 100).",
            },
        },
    },
    handler=_list_dir,
    label=_t("看目录", "List"),
)


# ---------------------------------------------------------------- glob_files


def _glob_sync(base: Path, pattern: str, limit: int) -> tuple[list[Path], bool]:
    roots = workspace.get_workspace_roots()
    matches: list[tuple[float, Path]] = []
    # 兼容 "**/*.py" 与 "*.py"
    norm = pattern.strip()
    match_full = "/" in norm
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dp = Path(dirpath)
        # 原地剪枝噪声目录与敏感目录
        kept: list[str] = []
        for d in dirnames:
            if d in workspace.SKIP_DIRS:
                continue
            cand = dp / d
            if cand.is_symlink() or workspace.is_secret_path(cand):
                continue
            kept.append(d)
        dirnames[:] = kept

        for fn in filenames:
            fp = dp / fn
            if fp.is_symlink():
                res = fp.resolve(strict=False)
                if workspace.is_secret_path(res) or not any(
                    res == r or res.is_relative_to(r) for r in roots
                ):
                    continue
            if workspace.is_secret_path(fp):
                continue
            rel = fp.relative_to(base).as_posix()
            ok = (
                fnmatch.fnmatch(rel, norm)
                or (norm.startswith("**/") and fnmatch.fnmatch(rel, norm[3:]))
                or ("/**/" in norm and fnmatch.fnmatch(rel, norm.replace("/**/", "/")))
                if match_full
                else fnmatch.fnmatch(fn, norm)
            )
            if ok:
                try:
                    mtime = fp.stat().st_mtime
                except OSError:
                    mtime = 0.0
                matches.append((mtime, fp))
                if len(matches) >= limit * 4:
                    break
        if len(matches) >= limit * 4:
            break

    matches.sort(key=lambda item: item[0], reverse=True)
    truncated = len(matches) > limit
    return [p for _, p in matches[:limit]], truncated


async def _glob_files(args: dict) -> str:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return _t("请提供 pattern，例如 '*.py' 或 '**/*.md'。", "Provide a glob pattern such as '*.py' or '**/*.md'.")
    raw_base = str(args.get("path") or "").strip()
    base = workspace.resolve_path(raw_base, for_write=False) if raw_base else workspace.default_cwd()
    if not base.exists() or not base.is_dir():
        return _t(f"目录不存在：{base}", f"Directory not found: {base}")
    limit = max(1, min(int(args.get("limit") or 40), 100))

    found, truncated = await asyncio.get_running_loop().run_in_executor(
        None, _glob_sync, base, pattern, limit
    )
    if not found:
        return _t(f"在 {base} 下没有匹配 {pattern!r} 的文件。", f"No files matching {pattern!r} under {base}.")
    rels = [p.relative_to(base).as_posix() for p in found]
    header = f"Matches under {base} ({len(rels)}" + (", truncated):" if truncated else "):")
    return header + "\n" + "\n".join(rels)


GLOB_FILES = Tool(
    name="glob_files",
    description=_t(
        "按通配符查找工作区内的文件（按最近修改时间倒序），例如 '**/*.py' 或 '*config*'。",
        "Find files in the workspace by glob pattern, sorted by most recently modified "
        "(e.g. '**/*.py' or '*config*').",
    ),
    capability=Capability.READ,
    budget_ms=3000,
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern, e.g. '**/*.py' or '*.md'."},
            "path": {"type": "string", "description": "Base directory to search. Omit for default workspace."},
            "limit": {"type": "integer", "description": "Max files to return (default 40, max 100)."},
        },
        "required": ["pattern"],
    },
    handler=_glob_files,
    label=_t("找文件", "Find"),
)


# ---------------------------------------------------------------- read_file


async def _read_file(args: dict) -> str:
    raw = str(args.get("path") or "").strip()
    target = workspace.resolve_path(raw, for_write=False)
    if not target.exists():
        return _t(f"文件不存在：{target}", f"File not found: {target}")
    if target.is_dir():
        return _t(f"{target} 是目录，请改用 list_dir。", f"{target} is a directory; use list_dir instead.")

    size = target.stat().st_size
    if size > _MAX_READ_BYTES:
        return _t(
            f"文件过大（{_fmt_size(size)} > 2MB），请先用 grep_files 定位片段。",
            f"File is too large ({_fmt_size(size)} > 2MB); use grep_files to locate specific lines.",
        )
    if _is_binary(target):
        return _t(f"{target.name} 是二进制文件，无法作为文本读取。", f"{target.name} appears to be binary.")

    start = max(1, int(args.get("start_line") or 1))
    max_lines = max(1, min(int(args.get("max_lines") or 120), 300))

    text = target.read_text(encoding="utf-8", errors="replace")
    all_lines = text.splitlines()
    total = len(all_lines)
    if total == 0:
        return f"File: {target} (0 lines, empty)"
    if start > total:
        return f"File: {target} has only {total} lines (requested start_line={start})."

    end = min(total, start + max_lines - 1)
    out_lines: list[str] = []
    chars = 0
    clipped = False
    for idx in range(start, end + 1):
        row = f"{idx}: {all_lines[idx - 1]}"
        if chars + len(row) + 1 > _MAX_READ_CHARS:
            clipped = True
            end = idx - 1
            break
        out_lines.append(row)
        chars += len(row) + 1

    header = f"File: {target} (lines {start}-{end} of {total})"
    if clipped or end < total:
        header += f" [more lines follow; pass start_line={end + 1}]"
    return header + "\n" + "\n".join(out_lines)


READ_FILE = Tool(
    name="read_file",
    description=_t(
        "读取工作区内文本文件的内容（带行号）。支持 start_line 和 max_lines 分段阅读。",
        "Read a text file inside the workspace with line numbers. Supports start_line "
        "and max_lines for pagination.",
    ),
    capability=Capability.READ,
    budget_ms=2000,
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path to the file inside allowed workspace roots."},
            "start_line": {"type": "integer", "description": "1-based starting line number (default 1)."},
            "max_lines": {"type": "integer", "description": "Max lines to read (default 120, max 300)."},
        },
        "required": ["path"],
    },
    handler=_read_file,
    label=_t("读文件", "Read"),
)


# ---------------------------------------------------------------- grep_files


def _grep_python_sync(base: Path, pattern: str, glob_pat: str, ignore_case: bool, limit: int) -> list[str]:
    flags = re.IGNORECASE if ignore_case else 0
    try:
        rx = re.compile(pattern, flags)
    except re.error:
        rx = re.compile(re.escape(pattern), flags)

    hits: list[str] = []
    files: list[Path]
    if base.is_file():
        files = [base]
    else:
        files = []
        for dp_str, dirnames, filenames in os.walk(base, followlinks=False):
            dp = Path(dp_str)
            dirnames[:] = [
                d for d in dirnames
                if d not in workspace.SKIP_DIRS and not (dp / d).is_symlink() and not workspace.is_secret_path(dp / d)
            ]
            for fn in filenames:
                fp = dp / fn
                if fp.is_symlink() or workspace.is_secret_path(fp):
                    continue
                if glob_pat and not fnmatch.fnmatch(fn, glob_pat):
                    continue
                files.append(fp)

    for fp in files:
        try:
            if fp.stat().st_size > 1024 * 1024 or _is_binary(fp):
                continue
            rel = fp.name if base.is_file() else fp.relative_to(base).as_posix()
            per_file = 0
            with fp.open("r", encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{lineno}: {line.rstrip()[:200]}")
                        per_file += 1
                        if len(hits) >= limit or per_file >= 5:
                            break
        except OSError:
            continue
        if len(hits) >= limit:
            break
    return hits


async def _grep_files(args: dict) -> str:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return _t("请提供搜索关键词或正则 pattern。", "Provide a search pattern.")
    raw_base = str(args.get("path") or "").strip()
    base = workspace.resolve_path(raw_base, for_write=False) if raw_base else workspace.default_cwd()
    if not base.exists():
        return _t(f"路径不存在：{base}", f"Path not found: {base}")
    glob_pat = str(args.get("glob") or "").strip()
    ignore_case = bool(args.get("ignore_case", True))
    limit = max(1, min(int(args.get("max_matches") or 30), 60))

    rg_bin = shutil.which("rg")
    hits: list[str] = []
    if rg_bin and base.is_dir():
        argv = [
            rg_bin,
            "--no-messages",
            "--line-number",
            "--no-heading",
            "--color", "never",
            "--max-count", "5",
            "--max-filesize", "1M",
            "--glob", "!.git/*",
            "--glob", "!node_modules/*",
            "--glob", "!.venv/*",
            "--glob", "!.env",
            "--glob", "!.env.*",
            "--glob", "!*.pem",
            "--glob", "!*.key",
            "--glob", "!auth.json",
        ]
        if ignore_case:
            argv.append("-i")
        if glob_pat:
            argv.extend(["--glob", glob_pat])
        argv.extend(["--", pattern, str(base)])
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        for line in stdout.decode("utf-8", errors="replace").splitlines():
            # 格式: /abs/path:lineno:text
            parts = line.split(":", 2)
            if len(parts) < 3:
                continue
            fp = Path(parts[0])
            if workspace.is_secret_path(fp):
                continue
            try:
                rel = fp.relative_to(base).as_posix()
            except ValueError:
                rel = fp.name
            hits.append(f"{rel}:{parts[1]}: {parts[2].strip()[:200]}")
            if len(hits) >= limit:
                break
    else:
        hits = await asyncio.get_running_loop().run_in_executor(
            None, _grep_python_sync, base, pattern, glob_pat, ignore_case, limit
        )

    if not hits:
        return _t(f"在 {base} 中未搜到 {pattern!r}。", f"No matches for {pattern!r} in {base}.")
    body = "\n".join(hits)
    if len(body) > _MAX_GREP_CHARS:
        body = body[:_MAX_GREP_CHARS] + "\n... (truncated)"
    return f"Matches in {base} ({len(hits)}):\n{body}"


GREP_FILES = Tool(
    name="grep_files",
    description=_t(
        "在工作区文件或目录中按关键词/正则搜索文本内容，返回文件路径、行号与命中行。",
        "Search text or regex across workspace files, returning file path, line number "
        "and matching line.",
    ),
    capability=Capability.READ,
    budget_ms=3000,
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Text or regex pattern to search for."},
            "path": {"type": "string", "description": "Directory or file to search. Omit for default workspace."},
            "glob": {"type": "string", "description": "Optional file filter such as '*.py' or '*.ts'."},
            "ignore_case": {"type": "boolean", "description": "Case-insensitive search (default true)."},
            "max_matches": {"type": "integer", "description": "Max matching lines (default 30, max 60)."},
        },
        "required": ["pattern"],
    },
    handler=_grep_files,
    label=_t("搜代码", "Grep"),
)


# ---------------------------------------------------------------- write_file


async def _write_file(args: dict) -> str:
    raw = str(args.get("path") or "").strip()
    content = args.get("content")
    if not isinstance(content, str):
        return _t("content 必须是字符串。", "content must be a string.")
    if len(content.encode("utf-8")) > _MAX_WRITE_BYTES:
        return _t("写入内容超过 512KB 上限。", "Content exceeds the 512KB write limit.")

    mode = str(args.get("mode") or "create").strip().casefold()
    if mode not in ("create", "overwrite", "append"):
        return _t(
            f"不支持的写入模式：{mode}（仅支持 create / overwrite / append）。",
            f"Unsupported mode {mode!r}; expected create, overwrite, or append.",
        )

    target = workspace.resolve_path(raw, for_write=True)
    if target.exists() and target.is_dir():
        return _t(f"目标是目录，无法写入：{target}", f"Target is a directory: {target}")

    if mode == "create" and target.exists():
        return _t(
            f"文件已存在：{target}。如需覆盖请传 mode='overwrite'，局部修改请用 edit_file。",
            f"File already exists: {target}. Pass mode='overwrite' to replace it, or use edit_file.",
        )

    if mode == "append" and target.exists():
        existing = target.read_text(encoding="utf-8", errors="replace")
        final_text = existing + content
    else:
        final_text = content

    workspace.atomic_write_text(target, final_text)
    line_count = len(final_text.splitlines())
    byte_count = len(final_text.encode("utf-8"))
    return _t(
        f"已写入 {target}（{mode}，共 {line_count} 行 / {_fmt_size(byte_count)}）。",
        f"Wrote {target} ({mode}, {line_count} lines / {_fmt_size(byte_count)}).",
    )


WRITE_FILE = Tool(
    name="write_file",
    description=_t(
        "在允许的工作区目录内创建、覆盖或追加文本文件（默认 create，避免误覆盖已有文件）。",
        "Create, overwrite, or append a text file inside allowed workspace roots "
        "(defaults to mode='create' to avoid accidental overwrite).",
    ),
    capability=Capability.WRITE,
    budget_ms=2000,
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path inside allowed workspace roots."},
            "content": {"type": "string", "description": "UTF-8 text content to write."},
            "mode": {
                "type": "string",
                "enum": ["create", "overwrite", "append"],
                "description": "Write mode: create (fail if exists, default), overwrite, or append.",
            },
        },
        "required": ["path", "content"],
    },
    handler=_write_file,
    label=_t("写文件", "Write"),
    resources=workspace.workspace_resources(),
)


# ---------------------------------------------------------------- edit_file


async def _edit_file(args: dict) -> str:
    raw = str(args.get("path") or "").strip()
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    if not isinstance(old_text, str) or not old_text:
        return _t("old_text 必须是非空字符串。", "old_text must be a non-empty string.")
    if not isinstance(new_text, str):
        return _t("new_text 必须是字符串。", "new_text must be a string.")
    replace_all = bool(args.get("replace_all", False))

    target = workspace.resolve_path(raw, for_write=True)
    if not target.exists():
        return _t(f"文件不存在：{target}", f"File not found: {target}")
    if target.is_dir():
        return _t(f"目标是目录：{target}", f"Target is a directory: {target}")
    if target.stat().st_size > _MAX_READ_BYTES or _is_binary(target):
        return _t(f"不支持编辑大文件或二进制文件：{target.name}", f"Cannot edit binary or >2MB file: {target.name}")

    original = target.read_text(encoding="utf-8")
    count = original.count(old_text)
    if count == 0:
        return _t(
            f"在 {target.name} 中未找到要替换的 old_text，请先 read_file 核对原文。",
            f"old_text was not found in {target.name}; call read_file to inspect exact lines.",
        )
    if count > 1 and not replace_all:
        return _t(
            f"old_text 在 {target.name} 中出现了 {count} 次。请补充上下文使其唯一，或传 replace_all=true。",
            f"old_text matched {count} times in {target.name}; add surrounding context or set replace_all=true.",
        )

    first_pos = original.find(old_text)
    first_line = original[:first_pos].count("\n") + 1
    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    if len(updated.encode("utf-8")) > _MAX_WRITE_BYTES:
        return _t("修改后文件超过 512KB 上限。", "Edited file exceeds 512KB limit.")

    workspace.atomic_write_text(target, updated)
    replaced = count if replace_all else 1
    return _t(
        f"已更新 {target}（替换 {replaced} 处，起始约第 {first_line} 行）。",
        f"Updated {target} ({replaced} replacement(s), starting near line {first_line}).",
    )


EDIT_FILE = Tool(
    name="edit_file",
    description=_t(
        "精确替换已有文件里的某段文本（先用 read_file 确认原文再调用）。默认要求 old_text 唯一匹配。",
        "Surgically replace an exact substring in an existing workspace file "
        "(read the file first). Requires a unique match unless replace_all=true.",
    ),
    capability=Capability.WRITE,
    budget_ms=2000,
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Existing file path inside allowed workspace roots."},
            "old_text": {"type": "string", "description": "Exact text block to find and replace."},
            "new_text": {"type": "string", "description": "Replacement text (empty string deletes old_text)."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)."},
        },
        "required": ["path", "old_text", "new_text"],
    },
    handler=_edit_file,
    label=_t("改文件", "Edit"),
    resources=workspace.workspace_resources(),
)


SWE_TOOLS: tuple[Tool, ...] = (
    LIST_DIR,
    GLOB_FILES,
    READ_FILE,
    GREP_FILES,
    WRITE_FILE,
    EDIT_FILE,
)
