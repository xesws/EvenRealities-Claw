"""Regression coverage for the persistent Lens entry points."""
from __future__ import annotations

import asyncio
import json
import sqlite3

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlcipher3 import dbapi2

from lens_agent.audit import Audit
from lens_agent.llm.base import LLMReply
from lens_agent.loop import AgentLoop, ChatRequest
from lens_agent.memory_client import MemoryClient
from lens_agent.server import LensAgentServer
from lens_agent.sessions import Sessions
from lens_agent.skills import route
from lens_agent.workspace import resolve_path
from lens_memory.__main__ import build_app, maintain
from lens_memory.store import MemoryStore

KEY = "ab" * 32
AUTH = {"Authorization": "Bearer local-test"}


class FakeModel:
    name = model = "fixture"

    def __init__(self) -> None:
        self.calls = []

    async def close(self) -> None:
        pass

    async def complete(self, messages, tools, *, sink=None, timeout=30, reasoning_effort=None):
        self.calls.append((messages, tools))
        if messages[0]["content"].startswith("Extract durable"):
            turns = json.loads(messages[-1]["content"])
            return LLMReply(text=json.dumps([{
                "key": "food", "text": "我不喜欢香菜", "kind": "preference", "source": turns[0]["id"],
            }]))
        if messages[0]["content"].startswith("Rewrite concise"):
            return LLMReply(text='[{"key":"food","text":"不喜欢香菜"}]')
        if sink:
            await sink("好的")
        return LLMReply(text="好的")


async def rpc(ws, method, **params):
    await ws.send_json({"type": "req", "id": method, "method": method, "params": params})
    response = await ws.receive_json(timeout=2)
    assert response["ok"], response
    return response["payload"]


async def turn(ws, question):
    await rpc(ws, "chat.send", sessionKey="lens:device", message=question)
    while True:
        frame = await ws.receive_json(timeout=2)
        if frame["payload"]["state"] == "final":
            return frame["payload"]


async def test_authenticated_session_restarts_and_uses_new_active_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    db = tmp_path / "sessions.db"
    for question in ("我的项目叫测试屋", "hello again"):
        llm = FakeModel()
        server = LensAgentServer(llm, Audit(tmp_path / "audit"), token="local-test",
                                 sessions=Sessions(db, KEY))
        async with TestClient(TestServer(server.build_app())) as client:
            with pytest.raises(aiohttp.WSServerHandshakeError) as denied:
                await client.ws_connect("/")
            assert denied.value.status == 401
            async with client.ws_connect("/", headers=AUTH) as ws:
                assert (await rpc(ws, "connect"))["sessions"]
                assert (await turn(ws, question))["saved"]
                assert [s["function"]["name"] for s in llm.calls[-1][1]] == ["dispatch"]
                if question == "hello again":
                    assert any(m["content"] == "我的项目叫测试屋" for m in llm.calls[-1][0])
                    match = await rpc(ws, "session.search", text="测试")
                    cid = match["matches"][0]["id"]
                    assert len((await rpc(ws, "session.show", id=cid))["turns"]) == 2
                    await rpc(ws, "session.new", sessionKey="lens:device")
                    await turn(ws, "fresh context")
                    assert len(llm.calls[-1][0]) == 2
    assert "我的项目叫测试屋".encode() not in db.read_bytes()
    with sqlite3.connect(db) as conn, pytest.raises(sqlite3.DatabaseError):
        conn.execute("SELECT * FROM conversations").fetchall()
    with pytest.raises(dbapi2.DatabaseError):
        Sessions(db, "ba" * 32)


async def test_phone_sessions_are_device_scoped_and_restore_history(tmp_path):
    db = tmp_path / "sessions.db"
    legacy = Sessions(db, KEY)
    lens = "lens:device"
    first = await legacy.run(legacy.open, lens)
    foreign = await legacy.run(legacy.open, "lens:other")
    await legacy.run(legacy.record, first, "earlier", "第一段会话", "已有回复", "complete", False)
    await legacy.run(legacy.conn.execute, "DROP TABLE device_conversations")
    await legacy.close()

    server = LensAgentServer(FakeModel(), Audit(tmp_path / "audit"), token="local-test", sessions=Sessions(db, KEY))
    async with TestClient(TestServer(server.build_app())) as client:
        async with client.ws_connect("/", headers=AUTH) as ws:
            assert (await rpc(ws, "connect"))["deviceSessions"]
            async def phone(action, **fields):
                return await rpc(ws, "session.device", sessionKey=lens, action=action, **fields)

            listed = await phone("list")
            assert listed["active"]["id"] == first and listed["sessions"] == []
            new = await phone("new")
            second = new["active"]["id"]
            assert second != first and [x["id"] for x in new["sessions"]] == [first]
            assert await turn(ws, "在新的会话里继续。")

            for action, cid in (("resume", foreign), ("end", first)):
                await ws.send_json({"type": "req", "id": action, "method": "session.device",
                                    "params": {"sessionKey": lens, "action": action, "id": cid}})
                reply = await ws.receive_json(timeout=2)
                assert not reply["ok"] and reply["error"]["code"] == "session_unavailable"
            assert (await phone("list"))["active"]["id"] == second

            ended = await phone("end", id=second)
            assert ended["active"] is None and next(x for x in ended["sessions"] if x["id"] == second)["archived"] == 1
            resumed = await phone("resume", id=first)
            assert resumed["active"]["id"] == first and resumed["progress"]["turn"] == 1
            assert (await rpc(ws, "session.show", id=second))["turns"][0]["question"] == "在新的会话里继续。"


async def test_memory_outbox_replays_after_service_recovers(tmp_path):
    sessions = Sessions(tmp_path / "sessions.db", KEY)
    cid = await sessions.run(sessions.open, "cli")
    store = MemoryStore(tmp_path / "memory.db", KEY)
    client = MemoryClient("http://127.0.0.1:1", "local-test")
    sync = asyncio.create_task(client.sync(sessions))
    try:
        await sessions.run(sessions.record, cid, "one", "我不喜欢香菜", "ok", "complete", True)
        await asyncio.sleep(0.05)
        assert len(await sessions.run(sessions.pending)) == 1
        async with TestServer(build_app(store, FakeModel(), "local-test", interval=0.02)) as server:
            client.url = str(server.make_url("/")).rstrip("/")
            async with asyncio.timeout(4):
                while await sessions.run(sessions.pending) or not await client.recall("香菜"):
                    await asyncio.sleep(0.03)
            assert (await client.recall("香菜"))[0]["source"] == "one"
            await client.request("ingest", {"events": [{"id": "one", "conversation": cid, "text": "重复"}]})
            assert await store.run(store.batch) == []
            await client.request("forget", {"key": "food"})
            assert await client.recall("香菜") == []
    finally:
        sync.cancel()
        await asyncio.gather(sync, return_exceptions=True)
        await sessions.close()
        await client.close()


async def test_forget_and_conversation_delete_survive_inflight_extraction(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", KEY)
    try:
        fact = {"key": "food", "text": "不喜欢香菜", "kind": "preference", "source": "one"}
        await store.run(store.ingest, [{"id": "one", "conversation": "conv", "text": "不喜欢香菜"}])
        batch = await store.run(store.batch)
        await store.run(store.mutate, "remember", "food", fact["text"], fact["kind"])
        await store.run(store.mutate, "forget", "food", "", "fact")
        await store.run(store.finish_batch, batch, [fact, dict(fact, key="another-key")])
        assert await store.run(store.recall, "香菜") == []
        await store.run(store.ingest, [{"id": "two", "conversation": "conv", "text": "喜欢辣椒"}])
        batch = await store.run(store.batch)
        await store.run(store.ingest, [{"id": "delete", "delete": "conv"}])
        await store.run(store.finish_batch, batch, [dict(fact, key="chili", source="two", text="喜欢辣椒")])
        assert await store.run(store.recall, "辣椒") == []
    finally:
        await store.close()


async def test_recall_timeout_allows_answer_and_ordinary_turn_skips_rpc(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")

    class UnavailableMemory:
        attempts = 0
        profile = []

        async def recall(self, _query):
            self.attempts += 1
            raise TimeoutError

    async def emit(_state, _payload):
        pass

    memory = UnavailableMemory()
    llm = FakeModel()
    loop = AgentLoop(llm, Audit(tmp_path / "audit"), memory)
    assert await loop.run(ChatRequest("cli", "你好"), emit) == "好的"
    assert memory.attempts == 0
    assert await loop.run(ChatRequest("cli", "继续上次的方案"), emit) == "好的"
    assert memory.attempts == 1
    assert all([s["function"]["name"] for s in schemas] == ["dispatch"] for _, schemas in llm.calls)
    assert "list_add" in route("记一下买牛奶", mode="personal").tools
    assert route("看看 git status", mode="personal").tools == route("你好", mode="personal").tools


def test_readable_workspace_with_only_explicit_writable_project(tmp_path, monkeypatch):
    repo = tmp_path / "writable"
    repo.mkdir()
    (tmp_path / "outside.txt").write_text("readable")
    monkeypatch.setenv("LENS_WORKSPACE_ROOTS", str(tmp_path))
    monkeypatch.setenv("LENS_WORKSPACE_DEV_MOUNT", str(tmp_path))
    monkeypatch.setenv("LENS_WORKSPACE_WRITE_ROOTS", str(repo))
    assert resolve_path("~/dev/outside.txt").read_text() == "readable"
    assert resolve_path("~/dev/writable/allowed", for_write=True) == repo / "allowed"
    with pytest.raises(PermissionError):
        resolve_path("~/dev/outside.txt", for_write=True)
    with pytest.raises(PermissionError):
        resolve_path("~/dev/.lens-personal/gateway")


async def test_scheduled_refinement_excludes_credentials_and_keeps_provenance(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", KEY)
    llm = FakeModel()
    await store.run(store.ingest, [
        {"id": "food-turn", "conversation": "fixture", "text": "我不喜欢香菜"},
        {"id": "private-turn", "conversation": "fixture", "text": "password: fake-secret-fixture"},
    ])
    task = asyncio.create_task(maintain(store, llm, interval=0.01, review_interval=0.02))
    try:
        async with asyncio.timeout(2):
            while True:
                rows = await store.run(store.recall, "香菜")
                if rows and rows[0]["text"] == "不喜欢香菜":
                    break
                await asyncio.sleep(0.01)
        assert rows[0]["source"] == "food-turn"
        assert all("fake-secret-fixture" not in messages[-1]["content"] for messages, _ in llm.calls)
        assert await store.run(store.batch) == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await store.close()
