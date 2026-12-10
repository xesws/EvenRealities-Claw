"""Device-owned background jobs stored in the encrypted sessions database."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS codex_jobs (
 id TEXT PRIMARY KEY, device TEXT NOT NULL, conversation TEXT NOT NULL, turn INTEGER NOT NULL,
 dedup TEXT UNIQUE NOT NULL, prompt TEXT NOT NULL, project TEXT NOT NULL,
 status TEXT NOT NULL, created REAL NOT NULL, started REAL, finished REAL, result TEXT NOT NULL DEFAULT '',
 delivered INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0, notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS codex_jobs_owner ON codex_jobs(device,created);
CREATE INDEX IF NOT EXISTS codex_jobs_state ON codex_jobs(status,created);
"""
ACTIVE = ("starting", "running")
TERMINAL = ("complete", "failed")


@dataclass(frozen=True)
class JobContext:
    store: object
    device: str
    conversation: str
    turn: int
    run: str
    changed: Callable[[str], Awaitable[None]] | None = None


CONTEXT = ContextVar("lens_job_context", default=None)


def submit(db, ctx: JobContext, prompt: str, project: str) -> dict:
    if not 0 < len(prompt.strip()) <= 12000:
        raise ValueError("Job prompt must contain 1–12000 characters")
    if project and (not re.fullmatch(r"[\w-][\w. -]{0,95}", project) or project == "jobs"):
        raise ValueError("Use an allowed project name")
    key = hashlib.sha256(json.dumps([ctx.device,ctx.run,project,prompt]).encode()).hexdigest()
    with db.conn:
        db.conn.execute("""INSERT INTO codex_jobs(id,device,conversation,turn,dedup,prompt,project,status,created)
            VALUES(?,?,?,?,?,?,?,'queued',?) ON CONFLICT(dedup) DO NOTHING""",
            (uuid.uuid4().hex, ctx.device, ctx.conversation, ctx.turn, key, prompt, project, time.time()))
        row = db.conn.execute("SELECT id,status FROM codex_jobs WHERE dedup=?", (key,)).fetchone()
    return dict(row)


def summary(db, device: str) -> dict:
    # In SQLite the bare turn is from the row with max(created) in each group.
    rows = db.conn.execute("""SELECT CASE status WHEN 'starting' THEN 'queued' ELSE status END AS phase,
        count(*) AS count, turn, max(created) FROM codex_jobs
        WHERE device=? AND (seen=0 OR status IN ('queued','starting','running')) GROUP BY phase""", (device,))
    return {"groups": {row["phase"]: {"count": row["count"], "turn": row["turn"]} for row in rows}}


def snapshot(db, device: str, offset: int = 0) -> dict:
    items = db.conn.execute("""SELECT id,conversation,turn,substr(prompt,1,90) title,project,status,
        created,seen FROM codex_jobs WHERE device=? ORDER BY created DESC,id LIMIT 31 OFFSET ?""",
        (device,offset)).fetchall()
    groups = summary(db, device)["groups"]
    counts = {status: groups.get(status, {}).get("count", 0)
              for status in ("queued", "running", "complete", "failed")}
    notice = db.conn.execute("""SELECT id,status,substr(result,1,100) summary FROM codex_jobs WHERE device=?
        AND status IN ('complete','failed') AND notified=0 AND seen=0 ORDER BY finished LIMIT 1""",(device,)).fetchone()
    return {"counts":counts,"items":[dict(row) for row in items[:30]],
            "nextOffset": offset+30 if len(items)>30 else None, "notice":dict(notice) if notice else None}


def detail(db, device: str, jid: str, read: bool = False) -> dict:
    with db.conn:
        row=db.conn.execute("""SELECT id,conversation,turn,prompt,project,status,created,started,finished,result,delivered
                               FROM codex_jobs WHERE device=? AND id=?""",(device,jid)).fetchone()
        if not row:
            raise ValueError("Unknown job")
        if read and row["status"] in TERMINAL:
            db.conn.execute("UPDATE codex_jobs SET seen=1,notified=1 WHERE id=?",(jid,))
    return dict(row)


def notified(db, device: str, jid: str) -> dict:
    with db.conn:
        db.conn.execute("UPDATE codex_jobs SET notified=1 WHERE device=? AND id=? AND finished IS NOT NULL",(device,jid))
    return {}


def worker(db, data: dict) -> dict:
    op=data.get("action")
    with db.conn:
        if op == "claim":
            busy=db.conn.execute("SELECT count(*) FROM codex_jobs WHERE status IN ('starting','running')").fetchone()[0]
            db.conn.execute("""UPDATE codex_jobs SET status='starting',started=? WHERE id IN
                (SELECT id FROM codex_jobs WHERE status='queued' ORDER BY created,id LIMIT ?)""",(time.time(), max(0,3-busy)))
            return {"jobs":[dict(r) for r in db.conn.execute("""SELECT id,prompt,project,status,started FROM codex_jobs
                    WHERE status IN ('starting','running') ORDER BY created""")]}
        jid=data.get("id")
        if op == "started":
            db.conn.execute("UPDATE codex_jobs SET status='running' WHERE id=? AND status='starting'",(jid,))
        elif op == "finish" and data.get("status") in TERMINAL and isinstance(data.get("result"),str):
            db.conn.execute("""UPDATE codex_jobs SET status=?, result=?,delivered=?,finished=?
              WHERE id=? AND status IN ('starting','running')""",(data['status'],data['result'][:24000],
                int(data['status']=='complete' and bool(data.get('delivered'))),time.time(),jid))
        else:
            raise ValueError("Invalid worker operation")
        owner = db.conn.execute("SELECT device FROM codex_jobs WHERE id=?", (jid,)).fetchone()
        return {"device": owner["device"]} if owner else {}
