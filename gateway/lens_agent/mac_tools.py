"""只读 Git 探测与 macOS 剪贴板工具（固定参数 exec，不含 shell）。"""
from __future__ import annotations

import asyncio
import os
import shutil

from . import workspace
from .tools import Capability, Tool, _t

_MAX_GIT_CHARS = 8_000
_MAX_CLIP_READ_CHARS = 4_000
_MAX_CLIP_WRITE_BYTES = 50 * 1024


# ---------------------------------------------------------------- git_info


async def _git_info(args: dict) -> str:
    action = str(args.get("action") or "status").strip().casefold()
    limit = max(1, min(int(args.get("limit") or 10), 25))
    raw_path = str(args.get("path") or "").strip()
    repo = workspace.resolve_path(raw_path, for_write=False) if raw_path else workspace.default_cwd()
    if repo.is_file():
        repo = repo.parent
    if not repo.exists():
        return _t(f"目录不存在：{repo}", f"Directory not found: {repo}")

    git_bin = shutil.which("git")
    if not git_bin:
        return _t("本机未安装 git。", "git is not installed on this machine.")

    # 严格白名单子命令，绝不透传模型给的任意 flag
    cmd_map: dict[str, list[str]] = {
        "status": ["status", "-sb"],
        "log": ["log", f"-n{limit}", "--oneline", "--decorate"],
        "diff": ["diff", "--stat", "--patch", "--no-color", "--no-ext-diff", "--no-textconv"],
        "branch": ["branch", "-vv", "--no-color"],
    }
    subcmd = cmd_map.get(action)
    if subcmd is None:
        return _t(
            f"不支持的 git action：{action}（仅支持 status / log / diff / branch）。",
            f"Unsupported git action {action!r}; expected status, log, diff, or branch.",
        )

    proc = await asyncio.create_subprocess_exec(
        git_bin,
        "--no-optional-locks",
        "-c", "core.fsmonitor=false",
        "-C",
        str(repo),
        *subcmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()[:300]
        return _t(f"git {action} 失败：{err}", f"git {action} failed: {err}")

    out = stdout.decode("utf-8", errors="replace").strip()
    if not out:
        return _t(f"{repo.name}（git {action}）：无变更或输出为空。", f"{repo.name} (git {action}): clean / empty.")
    if len(out) > _MAX_GIT_CHARS:
        out = out[:_MAX_GIT_CHARS] + "\n... (truncated)"
    return f"git {action} ({repo}):\n{out}"


GIT_INFO = Tool(
    name="git_info",
    description=_t(
        "只读查看工作区 Git 仓库状态（status / log / diff / branch）。",
        "Inspect a workspace Git repository read-only (status, log, diff, or branch).",
    ),
    capability=Capability.READ,
    budget_ms=2500,
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "log", "diff", "branch"],
                "description": "Read-only git query to run (default status).",
            },
            "path": {
                "type": "string",
                "description": "Repository directory inside allowed workspace roots. Omit for default repo.",
            },
            "limit": {
                "type": "integer",
                "description": "Commit count when action='log' (default 10, max 25).",
            },
        },
    },
    handler=_git_info,
    label=_t("查Git", "Git"),
)


# ---------------------------------------------------------------- clipboard


async def _clipboard_read(_args: dict) -> str:
    if os.environ.get("LENS_SANDBOX") == "docker":
        raise PermissionError(_t("Docker 内已停用 Mac 剪贴板", "Mac clipboard is disabled in Docker"))
    pbpaste = shutil.which("pbpaste")
    if not pbpaste:
        return _t("当前环境不支持 pbpaste 剪贴板读取。", "pbpaste is unavailable on this host.")
    proc = await asyncio.create_subprocess_exec(
        pbpaste,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()[:200]
        return _t(f"读取剪贴板失败：{err}", f"Failed to read clipboard: {err}")
    text = stdout.decode("utf-8", errors="replace")
    if not text.strip():
        return _t("当前剪贴板为空。", "Clipboard is currently empty.")
    if len(text) > _MAX_CLIP_READ_CHARS:
        return text[:_MAX_CLIP_READ_CHARS] + "\n... (truncated)"
    return text


CLIPBOARD_READ = Tool(
    name="clipboard_read",
    description=_t(
        "读取当前 Mac 剪贴板里的文本内容。用户问「我刚才复制了什么」「帮我看下剪贴板」时用它。",
        "Read the current text from the macOS clipboard. Use when the user asks about "
        "what they just copied.",
    ),
    capability=Capability.READ,
    budget_ms=1000,
    parameters={"type": "object", "properties": {}},
    handler=_clipboard_read,
    label=_t("读剪贴", "Clip"),
)


async def _clipboard_write(args: dict) -> str:
    if os.environ.get("LENS_SANDBOX") == "docker":
        raise PermissionError(_t("Docker 内已停用 Mac 剪贴板", "Mac clipboard is disabled in Docker"))
    text = args.get("text")
    if not isinstance(text, str) or not text:
        return _t("text 必须是非空字符串。", "text must be a non-empty string.")
    data = text.encode("utf-8")
    if len(data) > _MAX_CLIP_WRITE_BYTES:
        return _t("写入剪贴板的文本超过 50KB 上限。", "Clipboard text exceeds the 50KB limit.")
    pbcopy = shutil.which("pbcopy")
    if not pbcopy:
        return _t("当前环境不支持 pbcopy 剪贴板写入。", "pbcopy is unavailable on this host.")
    proc = await asyncio.create_subprocess_exec(
        pbcopy,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate(input=data)
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()[:200]
        return _t(f"写入剪贴板失败：{err}", f"Failed to write clipboard: {err}")
    return _t(f"已复制 {len(text)} 个字符到剪贴板。", f"Copied {len(text)} characters to the clipboard.")


CLIPBOARD_WRITE = Tool(
    name="clipboard_write",
    description=_t(
        "把指定文本复制到 Mac 剪贴板。用户说「帮我复制到剪贴板」时用它。",
        "Copy text to the macOS clipboard when the user asks to copy or save a draft there.",
    ),
    capability=Capability.WRITE,
    budget_ms=1000,
    parameters={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "Plain text to place on the macOS clipboard."},
        },
        "required": ["text"],
    },
    handler=_clipboard_write,
    label=_t("写剪贴", "Copy"),
    resources=("macos://clipboard",),
)


MAC_TOOLS: tuple[Tool, ...] = (
    GIT_INFO,
    CLIPBOARD_READ,
    CLIPBOARD_WRITE,
)
