"""Memory index, extracted-turn checkpoints, and user overrides."""
from __future__ import annotations

import hashlib
import re
import time
import unicodedata

from lens_agent.storage import Database, index_text, search_query

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_turns (
    id TEXT PRIMARY KEY, conversation TEXT NOT NULL, text TEXT NOT NULL,
    extracted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deleted_conversations (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS memories (
    key TEXT PRIMARY KEY, text TEXT NOT NULL, kind TEXT NOT NULL, source TEXT,
    manual INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
    revised REAL NOT NULL, reviewed REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS forgotten (digest TEXT PRIMARY KEY);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_index USING fts5(key UNINDEXED, tokens);
"""
KINDS = frozenset(("preference", "project", "fact"))
CONTINUE_PROJECT = re.compile(
    r"(继续|接着).{0,8}(上次|上回|先前|之前)|\b(?:continue|resume) .{0,24}(?:last time|previous project)\b",
    re.I,
)
CREDENTIAL = re.compile(
    r"-----BEGIN [^-]+PRIVATE KEY-----|\b(?:sk-|ghp_|gho_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{12,}"
    r"|\b(?:api[_ -]?key|password|secret|token)\s*[:=]\s*\S+|(?:密码|密钥)\s*[:：=]\s*\S+",
    re.I,
)


def extractable(text: str) -> str:
    text = text.strip()[:1200]
    return "" if CREDENTIAL.search(text) else text


def memory_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())[:100]


def fingerprint(text: str) -> str:
    normalized = index_text(text)
    return hashlib.sha256(normalized.encode()).hexdigest()


class MemoryStore(Database):
    def __init__(self, path, key) -> None:
        super().__init__(path, key, SCHEMA)

    def ingest(self, events: list[dict]) -> None:
        with self.conn:
            for event in events:
                if deleted := event.get("delete"):
                    self.conn.execute("INSERT OR IGNORE INTO deleted_conversations VALUES(?)", (deleted,))
                    rows = self.conn.execute(
                        """SELECT key FROM memories WHERE manual=0 AND source IN (
                           SELECT id FROM source_turns WHERE conversation=?)""", (deleted,)
                    ).fetchall()
                    for row in rows:
                        self._remove(row["key"], tombstone=False)
                    self.conn.execute("DELETE FROM source_turns WHERE conversation=?", (deleted,))
                else:
                    text = extractable(event["text"])
                    if text:
                        self.conn.execute(
                            """INSERT OR IGNORE INTO source_turns(id,conversation,text)
                               SELECT ?,?,? WHERE NOT EXISTS (
                                   SELECT 1 FROM deleted_conversations WHERE id=?)""",
                            (event["id"], event["conversation"], text, event["conversation"]),
                        )

    def _index(self, key: str, text: str) -> None:
        self.conn.execute("DELETE FROM memory_index WHERE key=?", (key,))
        if text:
            self.conn.execute("INSERT INTO memory_index VALUES(?,?)", (key, index_text(key + " " + text)))

    def _remove(self, key: str, *, tombstone: bool) -> None:
        self._index(key, "")
        if tombstone:
            text = self.conn.execute("SELECT text FROM memories WHERE key=?", (key,)).fetchone()["text"]
            self.conn.execute("INSERT OR IGNORE INTO forgotten VALUES(?)", (fingerprint(text),))
            self.conn.execute(
                "UPDATE memories SET deleted=1, manual=1, text='', source=NULL, revised=? WHERE key=?",
                (time.time(), key),
            )
        else:
            self.conn.execute("DELETE FROM memories WHERE key=?", (key,))

    def _save(self, key: str, text: str, kind: str, source: str | None, *, manual: bool) -> None:
        self.conn.execute(
            """INSERT INTO memories(key,text,kind,source,manual,deleted,revised)
               VALUES(?,?,?,?,?,0,?) ON CONFLICT(key) DO UPDATE SET
               text=excluded.text, kind=excluded.kind, source=excluded.source,
               deleted=0, manual=excluded.manual, revised=excluded.revised, reviewed=0""",
            (key, text, kind, source, manual, time.time()),
        )
        self._index(key, text)

    def mutate(self, action: str, key: str, text: str, kind: str) -> dict:
        key = memory_key(key)
        if not key or (action != "forget" and (not text.strip() or not extractable(text))):
            raise ValueError("A memory key and valid text are required")
        with self.conn:
            existing = self.conn.execute(
                "SELECT kind,text FROM memories WHERE key=? AND deleted=0", (key,)
            ).fetchone()
            if action in ("forget", "correct") and not existing:
                raise ValueError("Memory key not found")
            if action == "forget":
                rows = self.conn.execute(
                    "SELECT key,text FROM memories WHERE deleted=0"
                ).fetchall()
                digest = fingerprint(existing["text"])
                for row in rows:
                    if fingerprint(row["text"]) == digest:
                        self._remove(row["key"], tombstone=True)
            else:
                if action == "correct":
                    self.conn.execute("INSERT OR IGNORE INTO forgotten VALUES(?)",
                                      (fingerprint(existing["text"]),))
                self._save(key, text.strip()[:500], existing["kind"] if action == "correct" else kind,
                           None, manual=True)
        return {"key": key}

    def recall(self, query: str) -> list[dict]:
        match = search_query(query)
        if not match:
            return []
        rows = self.conn.execute(
            """SELECT m.key,m.text,m.kind,m.source FROM memory_index
               JOIN memories m ON m.key=memory_index.key
               WHERE memory_index MATCH ? AND m.deleted=0 ORDER BY rank, m.revised DESC LIMIT 3""",
            (match,),
        )
        if not rows and CONTINUE_PROJECT.search(query):
            rows = self.conn.execute(
                """SELECT key,text,kind,source FROM memories WHERE kind='project' AND deleted=0
                   ORDER BY revised DESC LIMIT 3"""
            ).fetchall()
        return [dict(row) for row in rows]

    def profile(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT key,text FROM memories WHERE manual=1 AND kind='preference' AND deleted=0
               ORDER BY revised DESC LIMIT 3"""
        )]

    def batch(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            "SELECT id,text FROM source_turns WHERE extracted=0 ORDER BY rowid LIMIT 24"
        )]

    def finish_batch(self, batch: list[dict], facts: list[dict]) -> None:
        with self.conn:
            live = set()
            for item in batch:
                updated = self.conn.execute(
                    "UPDATE source_turns SET extracted=1 WHERE id=? AND extracted=0", (item["id"],)
                )
                if updated.rowcount:
                    live.add(item["id"])
            for fact in facts:
                key, kind = memory_key(fact["key"]), fact["kind"]
                text, source = extractable(fact["text"])[:500], fact["source"]
                if not key or not text or kind not in KINDS or source not in live:
                    continue
                existing = self.conn.execute(
                    "SELECT manual,deleted FROM memories WHERE key=?", (key,)
                ).fetchone()
                forgotten = self.conn.execute(
                    "SELECT 1 FROM forgotten WHERE digest=?", (fingerprint(text),)
                ).fetchone()
                if not forgotten and (not existing or not (existing["manual"] or existing["deleted"])):
                    self._save(key, text, kind, source, manual=False)

    def review_batch(self) -> list[dict]:
        return [dict(row) for row in self.conn.execute(
            """SELECT key,text,kind,revised FROM memories WHERE manual=0 AND deleted=0 AND reviewed<?
               ORDER BY reviewed, revised LIMIT 32""", (time.time() - 86400,)
        )]

    def finish_review(self, batch: list[dict], changes: dict[str, str]) -> None:
        with self.conn:
            for row in batch:
                key = row["key"]
                text = extractable(changes.get(key, ""))[:500] or row["text"]
                if self.conn.execute("SELECT 1 FROM forgotten WHERE digest=?", (fingerprint(text),)).fetchone():
                    text = row["text"]
                updated = self.conn.execute(
                    """UPDATE memories SET text=?, reviewed=?, revised=?
                       WHERE key=? AND revised=? AND manual=0 AND deleted=0""",
                    (text, time.time(), time.time(), key, row["revised"]),
                )
                if updated.rowcount:
                    self._index(key, text)

            # Merge identical refined facts when they have the same provenance.
            duplicates = self.conn.execute(
                """SELECT key FROM memories m WHERE manual=0 AND deleted=0 AND EXISTS (
                     SELECT 1 FROM memories earlier WHERE earlier.manual=0 AND earlier.deleted=0
                     AND earlier.source=m.source AND earlier.kind=m.kind AND earlier.text=m.text
                     AND earlier.key < m.key)"""
            ).fetchall()
            for row in duplicates:
                self._remove(row["key"], tombstone=False)
