"""Persistent conversations and the transactional memory-sync queue."""
from __future__ import annotations

import json
import time
import uuid

from .storage import Database, index_text, search_query

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS active (
    device TEXT PRIMARY KEY,
    id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY, conversation TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    question TEXT NOT NULL, answer TEXT NOT NULL, status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_conversation ON turns(conversation);
CREATE VIRTUAL TABLE IF NOT EXISTS history_index USING fts5(
    conversation UNINDEXED, tokens
);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL
);
"""


class Sessions(Database):
    def __init__(self, path, key) -> None:
        super().__init__(path, key, SCHEMA)

    def _new(self, device: str, title: str) -> str:
        cid = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO conversations(id, title, updated) VALUES(?,?,?)",
            (cid, title[:120], time.time()),
        )
        self.conn.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (device, cid))
        return cid

    def open(self, device: str) -> str:
        row = self.conn.execute("SELECT id FROM active WHERE device=?", (device,)).fetchone()
        if row:
            return row["id"]
        with self.conn:
            return self._new(device, "")

    def history(self, cid: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT question, answer FROM turns WHERE conversation=? AND status='complete'
               ORDER BY rowid DESC LIMIT 3""", (cid,)
        ).fetchall()
        history = []
        for row in reversed(rows):
            history.extend([
                {"role": "user", "content": row["question"][-600:]},
                {"role": "assistant", "content": row["answer"][-600:]},
            ])
        return history

    def record(self, cid: str, turn_id: str, question: str, answer: str, status: str,
               extract: bool) -> None:
        with self.conn:
            row = self.conn.execute(
                "INSERT OR IGNORE INTO turns VALUES(?,?,?,?,?)",
                (turn_id, cid, question, answer, status),
            )
            if not row.rowcount:
                return
            self.conn.execute(
                "INSERT INTO history_index(rowid, conversation, tokens) VALUES(?,?,?)",
                (row.lastrowid, cid, index_text(question + " " + answer)),
            )
            self.conn.execute(
                "UPDATE conversations SET updated=?, title=CASE WHEN title='' THEN ? ELSE title END WHERE id=?",
                (time.time(), question[:80], cid),
            )
            if extract and status == "complete":
                self._enqueue({"id": turn_id, "conversation": cid, "text": question[:1200]})

    def _enqueue(self, event: dict) -> None:
        self.conn.execute("INSERT INTO outbox(payload) VALUES(?)", (json.dumps(event),))

    def pending(self) -> list:
        return self.conn.execute("SELECT seq,payload FROM outbox ORDER BY seq LIMIT 32").fetchall()

    def acknowledge(self, seq: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM outbox WHERE seq<=?", (seq,))

    def manage(self, action: str, device: str, cid: str, text: str, offset: int = 0) -> dict:
        with self.conn:
            if action == "new":
                return {"id": self._new(device, text.strip())}
            if action == "list":
                rows = self.conn.execute(
                    """SELECT c.*, c.id=a.id AND a.id IS NOT NULL AS active
                       FROM conversations c LEFT JOIN active a ON a.device=?
                       ORDER BY c.archived, c.updated DESC, c.id LIMIT 51 OFFSET ?""", (device, offset)
                )
                return self._page("sessions", rows, offset)
            if action == "search":
                query = search_query(text)
                if not query:
                    return {"matches": []}
                rows = self.conn.execute(
                    """SELECT t.conversation AS id, c.title, t.question, t.answer, t.status
                       FROM history_index JOIN turns t ON t.rowid=history_index.rowid
                       JOIN conversations c ON c.id=t.conversation
                       WHERE history_index MATCH ? ORDER BY rank, t.rowid LIMIT 51 OFFSET ?""", (query, offset)
                )
                return self._page("matches", rows, offset)
            current = self.conn.execute(
                "SELECT archived FROM conversations WHERE id=?", (cid,)
            ).fetchone()
            if current is None:
                raise ValueError("Conversation not found")
            if action == "show":
                rows = self.conn.execute(
                    """SELECT id,question,answer,status FROM turns WHERE conversation=?
                       ORDER BY rowid LIMIT 51 OFFSET ?""", (cid, offset)
                )
                return self._page("turns", rows, offset)
            if action == "resume":
                self.conn.execute("UPDATE conversations SET archived=0 WHERE id=?", (cid,))
                self.conn.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (device, cid))
            elif action == "rename":
                if not text.strip():
                    raise ValueError("A nonempty title is required")
                self.conn.execute("UPDATE conversations SET title=? WHERE id=?", (text.strip()[:120], cid))
            elif action == "archive":
                self.conn.execute("UPDATE conversations SET archived=1 WHERE id=?", (cid,))
                self.conn.execute("DELETE FROM active WHERE id=?", (cid,))
            elif action == "delete":
                self.conn.execute("DELETE FROM history_index WHERE conversation=?", (cid,))
                self.conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
                self._enqueue({"id": uuid.uuid4().hex, "delete": cid})
            else:
                raise ValueError("Unknown conversation action")
            return {"id": cid}

    @staticmethod
    def _page(name: str, rows, offset: int) -> dict:
        page = rows.fetchall()
        return {
            name: [dict(row) for row in page[:50]],
            "nextOffset": offset + 50 if len(page) > 50 else None,
        }
