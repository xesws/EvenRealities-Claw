import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from lens_agent.audit import Audit
from lens_agent.llm.base import LLMReply, ToolCall
from lens_agent.personal_skills import SkillStore
from lens_agent.server import LensAgentServer
from lens_agent.sessions import Sessions
from tests.test_personal_agent import AUTH, KEY, FakeModel, rpc, turn


COFFEE = {"name": "coffee-walk", "description": "找附近的咖啡厅", "instructions": "Ask for three cafes."}


def test_snapshots_manual_edits_conflicts_and_restart(tmp_path):
    store = SkillStore(tmp_path)
    empty = store.snapshot()
    store.change(empty, "create", COFFEE)
    assert list(empty.entries) == ["create-skill"]
    with pytest.raises(ValueError, match="exists"):
        store.change(empty, "create", COFFEE)
    first = store.snapshot()
    path = tmp_path / "coffee-walk/SKILL.md"
    path.write_text(path.read_text().replace("three cafes", "two cafes"))
    second = store.snapshot()
    assert first.entries["coffee-walk"].instructions == "Ask for three cafes."
    assert second.entries["coffee-walk"].instructions == "Ask for two cafes."
    assert SkillStore(tmp_path).snapshot().entries == second.entries
    with pytest.raises(ValueError, match="changed"):
        store.change(first, "update", COFFEE)
    store.change(second, "update", dict(COFFEE, instructions="Find one."))
    current = store.snapshot()
    path.write_text("---\nnot: [yaml\n---\n")
    bad = store.snapshot()
    assert bad.entries == current.entries and "coffee-walk/SKILL.md" in bad.errors[0]
    assert "create-skill" in bad.entries
    path.unlink()
    assert "coffee-walk" not in store.snapshot().entries
    store.change(store.snapshot(), "create", COFFEE)
    store.change(store.snapshot(), "delete", COFFEE)
    assert list(store.snapshot().entries) == ["create-skill"]
    for name in ("create-skill", "../private"):
        with pytest.raises(ValueError):
            store.change(empty, "create", dict(COFFEE, name=name))


def call(tool, **args):
    return LLMReply(tool_calls=[ToolCall(tool, "dispatch", json.dumps({"name": tool, "arguments": args}))])


class Sequence(FakeModel):
    def __init__(self, *replies):
        super().__init__()
        self.replies = iter(replies)

    async def complete(self, messages, tools, **kwargs):
        self.calls.append((messages, tools))
        return next(self.replies)


async def test_same_websocket_can_offer_save_then_use(tmp_path, monkeypatch):
    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    monkeypatch.setenv("LENS_SKILLS_DIR", str(tmp_path / "skills"))
    model = Sequence(LLMReply(text="需要保存这个流程吗？"), LLMReply(text="好的"),
                     call("use_skill", name="create-skill"), call("create_skill", **COFFEE),
                     call("use_skill", name="coffee-walk"), LLMReply(text="三个"))
    server = LensAgentServer(model, Audit(tmp_path / "audit"), sessions=Sessions(tmp_path / "sessions.db", KEY),
                             token="local-test")
    async with TestClient(TestServer(server.build_app())) as client:
        async with client.ws_connect("/", headers=AUTH) as ws:
            await rpc(ws, "connect")
            await turn(ws, "帮我找咖啡厅")
            await turn(ws, "先别保存")
            assert not (tmp_path / "skills").exists()
            await turn(ws, "现在把它存为 skill")
            await turn(ws, "再找一次咖啡")
            assert len(model.calls) == 6
            assert "coffee-walk" not in model.calls[3][0][0]["content"]
            assert "coffee-walk" in model.calls[4][0][0]["content"]
            assert model.calls[5][0][-1]["content"] == COFFEE["instructions"]
