"""Encrypted local storage shared by the two Lens services."""
from __future__ import annotations

import asyncio
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CREDENTIAL = re.compile(
    r"-----BEGIN [^-]+PRIVATE KEY-----|\b(?:sk-|ghp_|gho_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}"
    r"|\b(?:api[_ -]?key|password|secret|token)\s*[:=]\s*\S+|(?:密码|密钥)\s*[:：=]\s*\S+",
    re.I,
)


def secret(name: str) -> str:
    path = os.environ.get(f"{name}_FILE")
    return (Path(path).read_text() if path else os.environ.get(name, "")).strip()


def index_text(value: str) -> str:
    """Index words plus adjacent Chinese characters for short-name searches."""
    value = unicodedata.normalize("NFKC", value).casefold()
    parts = re.findall(r"[\u3400-\u9fff]+|[^\W\u3400-\u9fff]+", value)
    tokens: list[str] = []
    for part in parts:
        if "\u3400" <= part[0] <= "\u9fff" and len(part) > 1:
            tokens.extend(part[i:i + 2] for i in range(len(part) - 1))
        else:
            tokens.append(part)
    return " ".join(tokens)


def search_query(value: str) -> str:
    tokens = dict.fromkeys(index_text(value[:500]).split())
    return " OR ".join(f'"{t}"' for t in list(tokens)[:32])


def open_database(path: Path, key: str):
    from sqlcipher3 import dbapi2

    if not re.fullmatch(r"[a-fA-F0-9]{64}", key):
        raise ValueError("Expected a 32-byte SQLCipher key encoded as hex")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = dbapi2.connect(str(path), check_same_thread=False)
    try:
        conn.execute(f"""PRAGMA key = "x'{key}'" """)
        if not conn.execute("PRAGMA cipher_version").fetchone():
            raise RuntimeError("SQLCipher is required")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA secure_delete=ON")
        path.chmod(0o600)
        conn.row_factory = dbapi2.Row
    except BaseException:
        conn.close()
        raise
    return conn


class Database:
    """A dedicated worker serializes transactions without blocking streaming."""

    def __init__(self, path: Path, key: str, schema: str) -> None:
        self.conn = open_database(path, key)
        try:
            self.conn.executescript(schema)
        except BaseException:
            self.conn.close()
            raise
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lens-db")

    async def run(self, operation, *args):
        return await asyncio.get_running_loop().run_in_executor(
            self.executor, operation, *args
        )

    async def close(self) -> None:
        await self.run(self.conn.close)
        self.executor.shutdown()
