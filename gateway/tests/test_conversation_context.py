"""Context budgeting, session continuity and the authenticated compaction path."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lens_agent.audit import Audit
from lens_agent.context import (GAP_EN, GAP_ZH, REQUEST_OVERHEAD, TOOL_OMISSION, CompactionJob,
                                ContextTurn, ConversationContext, PromptBudget, pack, wire_cost)
from lens_agent.llm.base import LLMReply, ToolCall
from lens_agent.llm.deepseek import DeepSeekProvider
from lens_agent.memory_client import MemoryClient
from lens_agent.server import LensAgentServer
from lens_agent.sessions import SCHEMA, Sessions
from lens_agent.storage import open_database
from lens_memory.__main__ import build_app
from lens_memory.store import MemoryStore
from tests.test_personal_agent import AUTH, KEY, FakeModel, rpc, turn


class SummaryModel(FakeModel):
    def __init__(self, *replies: str) -> None:
        super().__init__()
        self.replies = iter(replies)

    async def complete(self, messages, tools, *, sink=None, timeout=30, max_tokens=None):
        self.calls.append((messages, tools))
        return LLMReply(text=next(self.replies))


async def test_existing_conversation_keeps_eight_turns_and_both_ends(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    db = tmp_path / "sessions.db"
    original = "首句约束只用陶瓷 " + "门窗砖瓦🧱" * 200 + " 末尾代号 mauve314"
    legacy = open_database(db, KEY)
    legacy.executescript(SCHEMA.split("CREATE TABLE IF NOT EXISTS conversation_context")[0])
    with legacy:
        legacy.execute("INSERT INTO conversations(id,title,updated) VALUES('old','fixture',0)")
        legacy.execute("INSERT INTO active VALUES('lens:device','old')")
        legacy.execute("INSERT INTO turns VALUES('one','old',?,'好的','complete')", (original,))
    legacy.close()

    model = FakeModel()
    agent = LensAgentServer(model, Audit(tmp_path / "audit"), token="local-test", sessions=Sessions(db, KEY))
    async with TestClient(TestServer(agent.build_app())) as client:
        async with client.ws_connect("/", headers=AUTH) as ws:
            await rpc(ws, "connect")
            for number in range(2, 9):
                await turn(ws, f"第 {number} 轮继续聊建筑设计。")
            assert len(model.calls) == 7
            messages, tools = model.calls[-1]
            assert [s["function"]["name"] for s in tools] == ["dispatch"] and len(messages) == 16
            assert messages[1]["content"] == original
            assert (await rpc(ws, "session.show", id="old"))["turns"][0]["question"] == original


async def test_worker_recovers_after_restart_and_searches_compacted_raw_history(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    db = tmp_path / "sessions.db"

    def seed():
        sid = sessions.open("lens:device")
        sessions.record(sid, "first", "The ceramic constraint identifier is mauve314.", "Agreed.", "complete", False)
        for n in range(22):
            sessions.record(sid, f"old-{n}", "材料和工艺设计。" * 100, "我记下了。", "complete", False)
        return sid

    sessions = Sessions(db, KEY)
    cid = await sessions.run(seed)
    started = asyncio.Event()

    class StalledMemory(MemoryClient):
        async def compact(self, job, budget):
            started.set()
            await asyncio.Future()

    agent = LensAgentServer(FakeModel(), Audit(tmp_path / "audit"), token="local-test", sessions=sessions,
                             memory=StalledMemory("http://127.0.0.1:1", "local-test"))
    async with TestClient(TestServer(agent.build_app())) as client:
        async with client.ws_connect("/", headers=AUTH) as ws:
            await rpc(ws, "connect")
            assert (await turn(ws, "Keep discussing materials."))["saved"]
            await asyncio.wait_for(started.wait(), timeout=3)
            assert not (await sessions.run(sessions.context, cid, "", PromptBudget())).summary

    compact_llm = SummaryModel(*['{"summary":"Continue the ceramic materials design using mauve314."}'] * 3)
    store = MemoryStore(tmp_path / "memory.db", KEY)
    async with TestServer(build_app(store, compact_llm, "local-test")) as memory:
        model = FakeModel()
        sessions = Sessions(db, KEY)
        agent = LensAgentServer(model, Audit(tmp_path / "audit"), token="local-test", sessions=sessions,
                                 memory=MemoryClient(str(memory.make_url("/")), "local-test"))
        async with TestClient(TestServer(agent.build_app())) as client:
            async with asyncio.timeout(5):
                while not (await sessions.run(sessions.context, cid, "", PromptBudget())).summary:
                    await asyncio.sleep(0.01)
            async with client.ws_connect("/", headers=AUTH) as ws:
                await rpc(ws, "connect")
                await rpc(ws, "session.new", sessionKey="lens:device")
                await rpc(ws, "session.resume", sessionKey="lens:device", id=cid)
                await turn(ws, "What was the original wording for mauve314?")
                messages, _ = model.calls[-1]
                assert any("Earlier conversation summary" in m["content"] and "mauve314" in m["content"]
                           for m in messages)
                assert any("Relevant earlier conversation excerpts" in m["content"] and
                           "The ceramic constraint identifier is mauve314." in m["content"] for m in messages)
                assert len(model.calls) == 1
                assert (await rpc(ws, "session.search", text="mauve314"))["matches"]
                await rpc(ws, "session.delete", id=cid)
                assert not (await sessions.run(sessions.context, cid, "", PromptBudget())).summary
    assert compact_llm.calls and all(not tools for _, tools in compact_llm.calls)
    assert b"Continue the ceramic materials design" not in db.read_bytes()


async def test_worker_retries_invalid_output_and_chat_uses_recent_context(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    budget = PromptBudget()
    sessions = Sessions(tmp_path / "sessions.db", KEY)
    cid = await sessions.run(sessions.open, "lens:device")
    await sessions.run(sessions.record, cid, "old", "旧" * 20_000, "早期回答", "complete", False)
    await sessions.run(lambda: sessions.record(cid, "recent", "这是近期约定", "近期回答",
                                               "complete", False, compact=True))
    model = FakeModel()
    store = MemoryStore(tmp_path / "memory.db", KEY)
    invalid = SummaryModel('{"summary":""}')
    async with TestServer(build_app(store, invalid, "local-test")) as memory:
        agent = LensAgentServer(model, Audit(tmp_path / "audit"), token="local-test", sessions=sessions,
                                 memory=MemoryClient(str(memory.make_url("/")), "local-test"))
        async with TestClient(TestServer(agent.build_app())) as client:
            async with client.ws_connect("/", headers=AUTH) as ws:
                await rpc(ws, "connect")
                reply = await turn(ws, "请继续回答。" + "设" * 3000)
                shown = reply["message"]["content"][0]["text"]
                assert shown.endswith((GAP_ZH, GAP_EN))
                assert any(m["content"] == "这是近期约定" for m in model.calls[0][0])
                assert len(model.calls) == 1
                async with asyncio.timeout(3):
                    while not invalid.calls:
                        await asyncio.sleep(0.01)
                async with asyncio.timeout(3):
                    job = await sessions.run(sessions.next_compaction, budget, time.time() + 120)
                    while not job.attempts:
                        await asyncio.sleep(0.01)
                        job = await sessions.run(sessions.next_compaction, budget, time.time() + 120)
                assert job.covered == 0 and not job.summary
                assert await sessions.run(sessions.next_compaction, budget, time.time()) is None
                turns = (await rpc(ws, "session.show", id=cid))["turns"]
                assert turns[-1]["answer"] == "好的"


async def test_compaction_validation_race_and_durable_cursor(tmp_path):
    path = tmp_path / "sessions.db"
    sessions = Sessions(path, KEY)
    budget = PromptBudget(6200)
    cid = await sessions.run(sessions.open, "test")
    await sessions.run(sessions.record, cid, "old", "a" * 3100, "b", "complete", False)
    await sessions.run(lambda: sessions.record(cid, "new", "新" * 1500, "新答", "complete", False, compact=True))
    job = await sessions.run(sessions.next_compaction, budget, time.time())
    assert [t.answer for t in job.turns] == ["b"]
    with pytest.raises(ValueError):
        await sessions.run(sessions.finish_compaction, job, "", time.time())
    await sessions.run(sessions.retry_compaction, job, time.time())
    await sessions.close()

    sessions = Sessions(path, KEY)
    try:
        assert await sessions.run(sessions.next_compaction, budget, time.time()) is None
        retry = await sessions.run(sessions.next_compaction, budget, time.time() + 10)
        assert retry.turns == job.turns and retry.attempts == 1 and retry.covered == 0
        assert await sessions.run(sessions.finish_compaction, retry, "saved summary", time.time())
        assert not await sessions.run(sessions.finish_compaction, job, "stale summary", time.time())
        await sessions.run(sessions.record, cid, "last", "c" * 3100, "c", "complete", False)
        inflight = await sessions.run(sessions.next_compaction, budget, time.time())
        assert inflight.covered == job.turns[-1].rowid
        await sessions.run(sessions.manage, "delete", "test", cid, "")
        assert not await sessions.run(sessions.finish_compaction, inflight, "after deletion", time.time())
    finally:
        await sessions.close()


async def test_compaction_rpc_auth_timeout_and_large_turn_partition(tmp_path):
    model = SummaryModel(*['{"summary":"kept"}'] * 15)
    store = MemoryStore(tmp_path / "memory.db", KEY)
    async with TestClient(TestServer(build_app(store, model, "local-test"))) as endpoint:
        payload = {"summary": "", "turns": ["User: constraint"]}
        assert (await endpoint.post("/compact", json=payload)).status == 401
        assert (await endpoint.post("/compact", json={"turns": [1]}, headers=AUTH)).status == 400
        memory = MemoryClient(str(endpoint.make_url("/")), "local-test")
        raw = "第一段😀\n" + "literal \\ quote \" emoji 😀\n" * 220 + "最后一段"
        job = CompactionJob("test", 0, "", 0, [ContextTurn(1, raw, "password: redacted-fixture")])
        try:
            assert await memory.compact(job, PromptBudget(4200)) == "kept"
        finally:
            await memory.close()
        submitted = [json.loads(messages[-1]["content"])["transcript"] for messages, _ in model.calls]
        combined = "".join(part for batch in submitted for part in batch)
        assert len(submitted) > 1 and raw in combined
        assert "redacted-fixture" not in combined and "omitted" in combined

    class OfflineMemory(MemoryClient):
        async def request(self, action, data, *, timeout):
            assert timeout == 45
            raise TimeoutError

    with pytest.raises(TimeoutError):
        await OfflineMemory("http://localhost", "local-test").compact(job, PromptBudget())


def test_pack_keeps_latest_pairs_and_fits_tool_blocks_with_unicode():
    budget = PromptBudget.from_model(5600)
    system = {"role": "system", "content": "You are Lens."}
    question = {"role": "user", "content": "开头❄\n：print('测试')\n结尾"}
    schemas = [{"type": "function", "function": {"name": "read_file"}}]
    turns = [ContextTurn(1, "a" * 3100, "old"), ContextTurn(2, "Recent open " + "x" * 170, "Recent end")]
    snapshot = ConversationContext(turns, "Earlier goal", "Precise excerpt")
    messages, omitted = pack(budget, system, [question], schemas, snapshot)
    assert messages[-1] == question and not omitted
    assert any(m["content"] == turns[-1].question for m in messages)
    assert any(m["content"] == turns[0].question for m in messages)

    tool_calls = [ToolCall("one", "read_file"), ToolCall("two", "read_file")]
    active = [question, LLMReply(tool_calls=tool_calls).as_message(),
              {"role": "tool", "tool_call_id": "one", "content": "早" * 3000},
              {"role": "tool", "tool_call_id": "two", "content": "开" + "😀\n" * 900 + "尾"}]
    messages, omitted = pack(budget, system, active, schemas, snapshot)
    assert question in messages and omitted
    assert messages[-3]["tool_calls"] == active[1]["tool_calls"]
    assert [m["tool_call_id"] for m in messages[-2:]] == ["one", "two"]
    assert TOOL_OMISSION in messages[-1]["content"] and messages[-1]["content"].endswith("尾")
    assert REQUEST_OVERHEAD + wire_cost(schemas) + sum(map(wire_cost, messages)) <= budget.limit
    assert pack(PromptBudget(200), system, [question], schemas, snapshot)[0] is None

    active[-2]["content"] = "OK"
    minimal = [*active[:-1], dict(active[-1], content=TOOL_OMISSION.strip())]
    smallest = PromptBudget(REQUEST_OVERHEAD + wire_cost(schemas) + wire_cost(system) + sum(map(wire_cost, minimal)))
    messages, _ = pack(smallest, system, active, schemas, ConversationContext([]))
    assert messages[-2]["content"] == "OK" and messages[-1]["tool_call_id"] == "two"


async def test_provider_sets_explicit_output_reserve_only_when_requested():
    captured = []

    async def capture(request):
        captured.append(await request.json())
        return web.Response(text='data: [DONE]\n\n')

    app = web.Application()
    app.router.add_post("/chat/completions", capture)
    async with TestServer(app) as endpoint:
        llm = DeepSeekProvider(api_key="fixture", base_url=str(endpoint.make_url("/")))
        try:
            await llm.complete([], [])
            await llm.complete([], [], max_tokens=PromptBudget.from_model(4096).max_tokens)
        finally:
            await llm.close()
    assert "max_tokens" not in captured[0]
    assert captured[1]["max_tokens"] == 1024
