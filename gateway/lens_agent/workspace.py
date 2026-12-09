"""本地工作区路径沙盒（闸 3 的运行期强制实现）。

所有文件读写与仓库检索工具共享这一个入口解析路径，确保：
1. 路径经 `expanduser()` 与符号链接解析后，严格落在允许的根目录（`WORKSPACE_ROOTS`）内；
2. 任何敏感凭据目录或密钥文件（`.env`、`.ssh`、`.aws`、`.git/config`、`*.pem`/`*.key`、
   `auth.json`、`~/.lens-gateway*` 等）一律禁止读取、枚举与写入；
3. 写文件统一走同目录临时文件 + `os.replace` 原子落盘，避免中途失败损坏原文件。
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

#: 默认开放的开发与常用用户目录（可通过 LENS_WORKSPACE_ROOTS 冒号分隔覆盖）
DEFAULT_ROOT_SPECS: tuple[str, ...] = (
    "~/dev",
    "~/Desktop",
    "~/Documents",
    "~/Downloads",
)

#: 任何深度下都不允许访问的目录/文件名（全小写比对）
_SECRET_NAMES: frozenset[str] = frozenset({
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    "keychains",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ed25519.pub",
    "id_ecdsa",
    "id_dsa",
    "auth.json",
    "credentials",
    "credentials.json",
    ".credentials",
    "secrets.json",
    "token.json",
})

#: 放行的环境变量模板文件名
_SAFE_ENV_TEMPLATES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
})

#: 禁止访问的密钥/证书扩展名
_SECRET_SUFFIXES: frozenset[str] = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
    ".jks",
    ".kdbx",
})

#: 目录枚举/遍历时默认跳过的噪声目录
SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    "dist",
    "build",
    ".DS_Store",
})


def get_workspace_roots() -> tuple[Path, ...]:
    """返回当前允许访问的根目录列表（已展开 `~` 并解析符号链接）。"""
    raw = os.environ.get("LENS_WORKSPACE_ROOTS", "").strip()
    specs = [s.strip() for s in raw.split(os.pathsep) if s.strip()] if raw else list(DEFAULT_ROOT_SPECS)
    roots: list[Path] = []
    seen: set[Path] = set()
    for spec in specs:
        p = Path(spec).expanduser().resolve(strict=False)
        if p not in seen:
            seen.add(p)
            roots.append(p)
    if not roots:
        roots.append(Path("~/dev").expanduser().resolve(strict=False))
    return tuple(roots)


def workspace_resources() -> tuple[str, ...]:
    """供闸 3（Tool.resources）声明的写权限边界字符串。"""
    return tuple(str(r) for r in get_workspace_roots())


def _within_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    for root in roots:
        if path == root or path.is_relative_to(root):
            return True
    return False


def default_cwd() -> Path:
    """相对路径的默认基准目录（优先 LENS_WORKSPACE_CWD，其次本仓库或首个存在的根目录）。"""
    roots = get_workspace_roots()
    env_cwd = os.environ.get("LENS_WORKSPACE_CWD", "").strip()
    if env_cwd:
        cand = Path(env_cwd).expanduser().resolve(strict=False)
        if _within_roots(cand, roots):
            return cand
    repo = Path(__file__).resolve().parents[2]
    if repo.exists() and _within_roots(repo, roots):
        return repo
    for root in roots:
        if root.exists():
            return root
    return roots[0]


def is_secret_path(path: Path) -> bool:
    """判断路径是否命中敏感凭据/密钥黑名单。"""
    parts = [p.casefold() for p in path.parts]
    for i, part in enumerate(parts):
        if part in _SECRET_NAMES:
            return True
        if part.startswith((".lens-gateway", ".lens-agent", ".lens-personal")):
            return True
        if part == ".git" and i + 1 < len(parts) and parts[i + 1] == "config":
            return True
    name = path.name.casefold()
    if name == ".env" or (name.startswith(".env.") and name not in _SAFE_ENV_TEMPLATES):
        return True
    if path.suffix.casefold() in _SECRET_SUFFIXES:
        return True
    return False


def resolve_path(raw: str, *, for_write: bool = False) -> Path:
    """将模型提供的路径解析为沙盒内的安全绝对路径；越界或命中敏感路径一律抛 PermissionError。"""
    text = (raw or "").strip()
    if not text or "\x00" in text:
        raise ValueError("path must be a non-empty string")
    roots = get_workspace_roots()
    if (mounted_dev := os.environ.get("LENS_WORKSPACE_DEV_MOUNT")) and (
        text == "~/dev" or text.startswith("~/dev/")
    ):
        text = mounted_dev + text[len("~/dev"):]
    p = Path(text).expanduser()

    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        first = p.parts[0] if p.parts else ""
        matched_root = next((r for r in roots if r.name.casefold() == first.casefold()), None)
        cwd = default_cwd()
        if matched_root is not None:
            rest = Path(*p.parts[1:]) if len(p.parts) > 1 else Path(".")
            candidates.append(matched_root / rest)
        elif first and first == cwd.name and _within_roots(cwd.parent, roots):
            candidates.append(cwd.parent / p)
        candidates.append(cwd / p)
        if not for_write:
            for r in roots:
                cand = r / p
                if cand not in candidates:
                    candidates.append(cand)

    # 先按原始候选路径做一次敏感检查，避免经由 symlink 名字掩盖
    chosen = candidates[0]
    if not for_write:
        for cand in candidates:
            if cand.exists():
                chosen = cand
                break

    if is_secret_path(chosen):
        raise PermissionError(f"Access denied to sensitive path: {raw}")

    resolved = chosen.resolve(strict=False)
    if is_secret_path(resolved):
        raise PermissionError(f"Access denied to sensitive path: {raw}")

    if not _within_roots(resolved, roots):
        allowed = ", ".join(str(r) for r in roots)
        raise PermissionError(f"Path {raw!r} is outside allowed workspace roots ({allowed})")

    write_roots = os.environ.get("LENS_WORKSPACE_WRITE_ROOTS")
    if for_write and write_roots is not None:
        allowed = tuple(Path(item).resolve() for item in write_roots.split(os.pathsep) if item)
        if not _within_roots(resolved, allowed):
            raise PermissionError(f"Workspace path is read-only: {raw}")
    return resolved


def atomic_write_text(path: Path, content: str) -> None:
    """同目录临时文件 + `os.replace` 原子写入文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{secrets.token_hex(4)}"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def workspace_summary() -> str:
    """列出允许的根目录及 ~/dev 下的顶层项目，供缺省 list_dir 与提示词使用。"""
    roots = get_workspace_roots()
    cwd = default_cwd()
    lines = [f"Default working directory: {cwd}", "Allowed workspace roots:"]
    for root in roots:
        if not root.exists():
            lines.append(f"  - {root} (not created yet)")
            continue
        entries = []
        try:
            for child in sorted(root.iterdir(), key=lambda x: x.name.casefold()):
                if child.name in SKIP_DIRS or is_secret_path(child):
                    continue
                if child.name.startswith("."):
                    continue
                entries.append(child.name + ("/" if child.is_dir() else ""))
                if len(entries) >= 12:
                    entries.append("...")
                    break
        except OSError:
            pass
        preview = ", ".join(entries) if entries else "(empty)"
        lines.append(f"  - {root}: {preview}")
    return "\n".join(lines)
