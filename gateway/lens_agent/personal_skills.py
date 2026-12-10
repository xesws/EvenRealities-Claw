"""File-backed personal procedures. Each chat turn gets its own registry snapshot."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from contextvars import ContextVar
from dataclasses import dataclass

import yaml


SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
BUILTIN = Path(__file__).with_name("builtin_skills") / "create-skill" / "SKILL.md"
LIMIT = 16 * 1024


def valid_name(name: str) -> bool:
    return isinstance(name, str) and len(name) <= 64 and bool(SLUG.fullmatch(name))


@dataclass(frozen=True)
class Procedure:
    name: str
    description: str
    instructions: str
    revision: str

    @classmethod
    def parse(cls, name: str, raw: bytes) -> Procedure:
        if len(raw) > LIMIT:
            raise ValueError("SKILL.md exceeds 16 KiB")
        lines = raw.decode("utf-8-sig").splitlines()
        if not lines or lines[0] != "---" or "---" not in lines[1:]:
            raise ValueError("Expected YAML frontmatter between --- lines")
        end = lines.index("---", 1)
        header = yaml.safe_load("\n".join(lines[1:end]))
        if not valid_name(name) or not isinstance(header, dict) or header.get("name") != name:
            raise ValueError("name must be the lowercase directory slug")
        description = header.get("description")
        body = "\n".join(lines[end + 1:]).strip()
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 1024 or not body:
            raise ValueError("Expected description (1–1024 characters) and instructions")
        return cls(name, description.strip(), body, hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True)
class SkillView:
    store: SkillStore
    entries: dict[str, Procedure]
    errors: tuple[str, ...]

    def catalog(self) -> str:
        return json.dumps({k: v.description for k, v in sorted(self.entries.items())}, ensure_ascii=False)


class SkillStore:
    def __init__(self, root: Path | None = None):
        db = Path(os.getenv("LENS_SESSIONS_DB", "~/dev/.lens-personal/agent/sessions.db")).expanduser()
        self.root = root or Path(os.getenv("LENS_SKILLS_DIR", str(db.parent / "skills"))).expanduser()
        self.lock = threading.Lock()
        self.previous: dict[str, Procedure] = {}
        self.stamps: dict[str, tuple[int, int, int, int]] = {}
        self.creator = Procedure.parse("create-skill", BUILTIN.read_bytes())

    def snapshot(self) -> SkillView:
        with self.lock:
            entries = {self.creator.name: self.creator}
            errors = []
            stamps = {}
            try:
                if self.root.is_symlink():
                    raise ValueError("Skill directory is a symbolic link")
                folders = sorted(self.root.iterdir()) if self.root.exists() else []
            except (OSError, ValueError) as exc:
                return SkillView(self, {**self.previous, **entries}, (str(exc),))
            for folder in folders:
                if folder.name.startswith("."):
                    continue
                path = folder / "SKILL.md"
                try:
                    if not folder.is_dir() or (not path.exists() and not path.is_symlink()):
                        continue
                    if folder.name == self.creator.name or folder.is_symlink() or path.is_symlink() or not path.is_file():
                        raise ValueError("Reserved name or invalid skill path")
                    stat = path.stat()
                    stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                    if self.stamps.get(folder.name) == stamp:
                        entries[folder.name] = self.previous[folder.name]
                    else:
                        with path.open("rb") as source:
                            entries[folder.name] = Procedure.parse(folder.name, source.read(LIMIT + 1))
                    stamps[folder.name] = stamp
                except (OSError, ValueError, RecursionError, yaml.YAMLError):
                    errors.append(f"{folder.name}/SKILL.md: invalid frontmatter, content or path")
                    if folder.name in self.previous:
                        entries[folder.name] = self.previous[folder.name]
            self.previous = entries
            self.stamps = stamps
            return SkillView(self, entries, tuple(errors))

    def change(self, view: SkillView, action: str, args: dict) -> str:
        name = args["name"]
        if not valid_name(name) or name == self.creator.name:
            raise ValueError("Invalid or reserved skill name")
        folder = self.root / name
        path = folder / "SKILL.md"
        with self.lock:
            if self.root.is_symlink() or folder.is_symlink() or path.is_symlink():
                raise ValueError("Symbolic links cannot be modified")
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (self.root / ".registry.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError("Another skill change is in progress; retry") from exc
                if action == "create":
                    if path.exists() or name in view.entries:
                        raise ValueError("Skill already exists")
                else:
                    known = view.entries.get(name)
                    if (not known or not path.is_file() or path.stat().st_size > LIMIT or
                            hashlib.sha256(path.read_bytes()).hexdigest() != known.revision):
                        raise ValueError("Skill changed or missing; read the current version next turn")
                if action == "delete":
                    path.unlink()
                else:
                    header = yaml.safe_dump({"name": name, "description": args["description"]},
                                            allow_unicode=True, sort_keys=False)
                    raw = f"---\n{header}---\n{args['instructions'].strip()}\n".encode()
                    Procedure.parse(name, raw)
                    folder.mkdir(mode=0o700, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
                        try:
                            tmp.write(raw)
                            tmp.flush()
                            os.fsync(tmp.fileno())
                            if action == "create":
                                os.link(tmp.name, path)  # Publish without replacing a concurrent manual creation.
                            else:
                                os.replace(tmp.name, path)
                        finally:
                            Path(tmp.name).unlink(missing_ok=True)
                return name


VIEW: ContextVar[SkillView] = ContextVar("personal_skill_view")
