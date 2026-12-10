"""Persistent conversations and the transactional memory-sync queue."""
from __future__ import annotations

import json
import re
import time
import uuid

from .context import (EXCERPT_LIMIT, HISTORY_HINT, CompactionJob, ContextTurn, ConversationContext,
                      PromptBudget, valid_summary, wire_cost)
from . import jobs
from .storage import Database, index_text, search_query

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0, last_hud TEXT
);
CREATE TABLE IF NOT EXISTS active (
    device TEXT PRIMARY KEY,
    id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS device_conversations (
    device TEXT NOT NULL,
    id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    PRIMARY KEY(device, id)
);
CREATE INDEX IF NOT EXISTS device_conversations_id ON device_conversations(id);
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
CREATE TABLE IF NOT EXISTS conversation_context (
    conversation TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    covered INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '',
    due REAL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS context_due ON conversation_context(due) WHERE due IS NOT NULL;
"""


class Sessions(Database):
    def __init__(self, path, key) -> None:
        super().__init__(path, key, SCHEMA + jobs.SCHEMA)
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(conversations)")}
        if "last_hud" not in columns:
            with self.conn:
                self.conn.execute("ALTER TABLE conversations ADD COLUMN last_hud TEXT")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO device_conversations SELECT device,id FROM active")

    def _activate(self, device: str, cid: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO device_conversations VALUES(?,?)", (device, cid))
        self.conn.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (device, cid))

    def _new(self, device: str, title: str) -> str:
        cid = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO conversations(id, title, updated) VALUES(?,?,?)",
            (cid, title[:120], time.time()),
        )
        self._activate(device, cid)
        return cid

    def open(self, device: str) -> str:
        row = self.conn.execute("SELECT id FROM active WHERE device=?", (device,)).fetchone()
        if row:
            return row["id"]
        with self.conn:
            return self._new(device, "")

    def _recent(self, cid: str, covered: int, hard: int,
                retain: int | None = None) -> tuple[list[ContextTurn], int | None]:
        rows = self.conn.execute(
            """SELECT rowid, question, answer FROM turns
               WHERE conversation=? AND rowid>? AND status='complete' ORDER BY rowid DESC""",
            (cid, covered),
        )
        recent = []
        for row in rows:
            turn = ContextTurn(*row)
            if turn.cost > hard or (retain is not None and recent and turn.estimated > retain):
                return list(reversed(recent)), turn.rowid
            recent.append(turn)
            hard -= turn.cost
            if retain is not None:
                retain -= turn.estimated
        return list(reversed(recent)), None

    def _excerpts(self, cid: str, before: int, text: str) -> str:
        query = search_query(HISTORY_HINT.sub(" ", text))
        if not before or not query:
            return ""
        terms = sorted((token.strip('"') for token in query.split(" OR ")), key=len, reverse=True)
        rows = self.conn.execute(
            """SELECT t.question, t.answer FROM history_index JOIN turns t ON t.rowid=history_index.rowid
               WHERE history_index MATCH ? AND history_index.conversation=? AND t.rowid<=?
                 AND t.status='complete' ORDER BY rank, t.rowid DESC LIMIT 3""", (query, cid, before),
        )
        excerpts = []
        for row in rows:
            source = f"User: {row['question']}\nAssistant: {row['answer']}"
            matches = (re.search(re.escape(term), source, re.I) for term in terms)
            match = next((m for m in matches if m is not None), None)
            start = max(0, match.start() - 150) if match else 0
            end = start + 550
            excerpt = ("…" if start else "") + source[start:end] + ("…" if end < len(source) else "")
            if wire_cost("\n\n".join([*excerpts, excerpt])) <= EXCERPT_LIMIT:
                excerpts.append(excerpt)
            elif not excerpts:
                excerpts.append(excerpt[:350] + "…")
        return "\n\n".join(excerpts)

    def context(self, cid: str, query: str, budget: PromptBudget) -> ConversationContext:
        row = self.conn.execute(
            "SELECT covered, summary FROM conversation_context WHERE conversation=?", (cid,),
        ).fetchone()
        covered, summary = row if row else (0, "")
        turns, excluded = self._recent(cid, covered, budget.limit)
        excerpts = self._excerpts(cid, excluded or covered, query) if HISTORY_HINT.search(query) else ""
        return ConversationContext(turns, summary, excerpts, excluded is not None)

    def next_compaction(self, budget: PromptBudget, now: float) -> CompactionJob | None:
        row = self.conn.execute(
            "SELECT * FROM conversation_context WHERE due<=? ORDER BY due, conversation LIMIT 1", (now,),
        ).fetchone()
        if row is None:
            return None
        cid, covered = row["conversation"], row["covered"]
        _, boundary = self._recent(cid, covered, budget.limit, budget.retain)
        if boundary is None:
            with self.conn:
                self.conn.execute("UPDATE conversation_context SET due=NULL, attempts=0 WHERE conversation=?", (cid,))
            return None
        rows = self.conn.execute(
            """SELECT rowid, question, answer FROM turns WHERE conversation=?
               AND rowid>? AND rowid<=? AND status='complete' ORDER BY rowid""", (cid, covered, boundary),
        )
        batch = []
        spare = min(24_000, budget.limit // 2)
        for item in rows:
            turn = ContextTurn(*item)
            if batch and turn.cost > spare:
                break
            batch.append(turn)
            spare -= turn.cost
        return CompactionJob(cid, covered, row["summary"], row["attempts"], batch)

    def finish_compaction(self, job: CompactionJob, summary: str, now: float) -> bool:
        if not valid_summary(summary):
            raise ValueError("Invalid conversation summary")
        with self.conn:
            return bool(self.conn.execute(
                """UPDATE conversation_context SET summary=?, covered=?, due=?, attempts=0
                   WHERE conversation=? AND covered=?""",
                (summary, job.turns[-1].rowid, now, job.conversation, job.covered),
            ).rowcount)

    def retry_compaction(self, job: CompactionJob, now: float) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE conversation_context SET due=?, attempts=attempts+1
                   WHERE conversation=? AND covered=?""",
                (now + min(300, 5 * 2 ** min(job.attempts, 6)), job.conversation, job.covered),
            )

    def hud_summary(self, cid: str) -> tuple[int, dict | None]:
        count = self.conn.execute(
            "SELECT count(*) FROM turns WHERE conversation=?", (cid,)
        ).fetchone()[0]
        row = self.conn.execute("SELECT last_hud FROM conversations WHERE id=?", (cid,)).fetchone()
        return count, json.loads(row["last_hud"]) if row and row["last_hud"] else None

    def active_hud(self, device: str) -> tuple[int, dict | None]:
        row = self.conn.execute("SELECT id FROM active WHERE device=?", (device,)).fetchone()
        return self.hud_summary(row["id"]) if row else (0, None)

    def record(self, cid: str, turn_id: str, question: str, answer: str, status: str,
               extract: bool, hud: dict | None = None, compact: bool = False) -> None:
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
                """UPDATE conversations SET updated=?, title=CASE WHEN title='' THEN ? ELSE title END,
                   last_hud=COALESCE(?, last_hud) WHERE id=?""",
                (time.time(), question[:80], json.dumps(hud) if hud is not None else None, cid),
            )
            if extract and status == "complete":
                self._enqueue({"id": turn_id, "conversation": cid, "text": question[:1200]})
            if compact:
                self.conn.execute(
                    """INSERT INTO conversation_context(conversation,due) VALUES(?,?)
                       ON CONFLICT(conversation) DO UPDATE SET due=excluded.due WHERE due IS NULL""",
                    (cid, time.time()),
                )

    def _enqueue(self, event: dict) -> None:
        self.conn.execute("INSERT INTO outbox(payload) VALUES(?)", (json.dumps(event),))

    def pending(self) -> list:
        return self.conn.execute("SELECT seq,payload FROM outbox ORDER BY seq LIMIT 32").fetchall()

    def acknowledge(self, seq: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM outbox WHERE seq<=?", (seq,))

    def manage_device(self, action: str, device: str, cid: str, offset: int) -> dict:
        """Return only the requesting device's current conversation and history."""
        with self.conn:
            if action == "new":
                self._new(device, "")
            elif action == "resume":
                if not self.conn.execute(
                    "SELECT 1 FROM device_conversations WHERE device=? AND id=?", (device, cid),
                ).fetchone():
                    raise ValueError("Conversation not found for this device")
                self.conn.execute("UPDATE conversations SET archived=0 WHERE id=?", (cid,))
                self._activate(device, cid)
            elif action == "end":
                if not self.conn.execute("DELETE FROM active WHERE device=? AND id=?", (device, cid)).rowcount:
                    raise ValueError("Active conversation changed")
                self.conn.execute("""UPDATE conversations SET archived=1 WHERE id=?
                                     AND NOT EXISTS (SELECT 1 FROM active WHERE id=?)""", (cid, cid))
            elif action != "list":
                raise ValueError("Unknown device conversation action")

            current = self.conn.execute(
                """SELECT c.id,c.title,c.updated,c.archived FROM active a
                   JOIN conversations c ON c.id=a.id WHERE a.device=?""", (device,),
            ).fetchone()
            rows = self.conn.execute(
                """SELECT c.id,c.title,c.updated,c.archived FROM device_conversations d
                   JOIN conversations c ON c.id=d.id WHERE d.device=? AND c.id<>?
                   ORDER BY c.updated DESC,c.id LIMIT 51 OFFSET ?""",
                (device, current["id"] if current else "", offset),
            )
            return {"active": dict(current) if current else None, **self._page("sessions", rows, offset)}

    def manage(self, action: str, device: str, cid: str, text: str, offset: int = 0) -> dict:
        with self.conn:
            if action == "new":
                return {"id": self._new(device, text.strip())}
            if action == "list":
                rows = self.conn.execute(
                    """SELECT c.id,c.title,c.updated,c.archived, c.id=a.id AND a.id IS NOT NULL AS active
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
                self._activate(device, cid)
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
