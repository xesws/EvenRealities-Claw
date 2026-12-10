"""Conversation progress flows from model usage to the existing one-line footer."""
from __future__ import annotations

import asyncio

from aiohttp.test_utils import TestClient, TestServer
import pytest

from lens_agent.audit import Audit
from lens_agent.llm.base import LLMReply, ToolCall
from lens_agent.llm.deepseek import DeepSeekProvider
from lens_agent.progress import HudProgress
from lens_agent.server import LensAgentServer
from lens_agent.sessions import SCHEMA, Sessions
from lens_agent.storage import open_database
from lens_gateway.config import AgentConfig
from lens_gateway.device.hud import HudDevice
from lens_gateway.formatting import missing_codepoints, text_width
from lens_gateway.providers.lens import LensAgentClient, _Run
from lens_gateway.voice.pipeline import VoicePipeline
from tests.test_device import make_config
from tests.test_session import FakeAsr, FakeClaw

KEY = "ab" * 32


class FixtureLLM:
    name = "fixture"
    model = "fixture-model"
    context_limit = 1_048_576

    def __init__(self) -> None:
        self.replies = [
            LLMReply(tool_calls=[ToolCall("clock", "now", "{}")], prompt_tokens=400, completion_tokens=24),
            LLMReply(text="现在十二点。", prompt_tokens=690, completion_tokens=20),
            LLMReply(text="无上报的回复。"),
        ]

    async def complete(self, messages, tools, *, sink=None, timeout=30, reasoning_effort=None):
        return self.replies.pop(0)

    async def close(self):
        pass


async def rpc(ws, method, **params):
    await ws.send_json({"type": "req", "id": method, "method": method, "params": params})
    response = await ws.receive_json(timeout=2)
    assert response["id"] == method and response["ok"], response
    return response["payload"]


async def request_turn(ws, message):
    await rpc(ws, "chat.send", sessionKey="lens:test", message=message)
    progress = []
    while True:
        event = (await ws.receive_json(timeout=2))["payload"]
        assert event["sessionKey"] == "lens:test"
        if event["state"] == "progress":
            progress.append((event["phase"], HudProgress.from_wire(event["progress"])))
        if event["state"] == "final":
            assert event["saved"]
            return progress


async def test_progress_migrates_history_and_retains_real_usage_per_conversation(tmp_path):
    db_path = tmp_path / "sessions.db"
    old = open_database(db_path, KEY)
    old.executescript(SCHEMA.replace(", last_hud TEXT", ""))
    with old:
        old.execute("INSERT INTO conversations VALUES('existing','old',1,0)")
        old.execute("INSERT INTO active VALUES('lens:test','existing')")
        old.execute("INSERT INTO turns VALUES('older','existing','question','answer','complete')")
    old.close()

    server = LensAgentServer(FixtureLLM(), Audit(tmp_path / "audit"), token="test",
                             sessions=Sessions(db_path, KEY))
    async with TestClient(TestServer(server.build_app())) as client:
        async with client.ws_connect("/", headers={"Authorization": "Bearer test"}) as ws:
            assert (await rpc(ws, "connect"))["hudProgress"]
            initial = (await rpc(ws, "session.hud", sessionKey="lens:test"))["progress"]
            assert HudProgress.from_wire(initial) == HudProgress(1, context_limit=1_048_576)
            events = await request_turn(ws, "现在几点了")
            assert events == [
                ("accepted", HudProgress(2, context_limit=1_048_576)),
                ("thinking", HudProgress(2, 1, None, 1_048_576)),
                ("usage", HudProgress(2, 1, 424, 1_048_576, True)),
                ("thinking", HudProgress(2, 2, 424, 1_048_576)),
                ("usage", HudProgress(2, 2, 710, 1_048_576, True)),
            ]
            events = await request_turn(ws, "再说一句")
            assert events == [
                ("accepted", HudProgress(3, 0, 710, 1_048_576)),
                ("thinking", HudProgress(3, 1, 710, 1_048_576)),
            ]
            fresh = (await rpc(ws, "session.new", sessionKey="lens:test"))["progress"]
            assert HudProgress.from_wire(fresh) == HudProgress(0, context_limit=1_048_576)
            await rpc(ws, "session.resume", sessionKey="lens:test", id="existing")

    restarted = LensAgentServer(FixtureLLM(), Audit(tmp_path / "audit"), token="test",
                                sessions=Sessions(db_path, KEY))
    async with TestClient(TestServer(restarted.build_app())) as client:
        async with client.ws_connect("/", headers={"Authorization": "Bearer test"}) as ws:
            await rpc(ws, "connect")
            result = await rpc(ws, "session.hud", sessionKey="lens:test")
            assert HudProgress.from_wire(result["progress"]) == HudProgress(3, 1, 710, 1_048_576)


async def test_progress_binds_keyed_early_events_and_drops_retired_runs():
    client = LensAgentClient(AgentConfig())
    received = []
    client.on_progress = lambda key, progress, phase: received.append((key, progress.turn))

    async def chat_callback(kind, text, extra):
        pass

    first = _Run("", "lens:first", chat_callback)
    second = _Run("", "lens:second", chat_callback)
    client._pending_runs = {first.session_key: first, second.session_key: second}

    async def progress(run_id: str, key: str, turn: int):
        await client._on_event({"event": "chat", "payload": {
            "runId": run_id, "sessionKey": key, "state": "progress", "phase": "thinking",
            "progress": HudProgress(turn).to_wire(),
        }})

    await progress("run-2", "lens:second", 12)
    await progress("run-1", "lens:first", 3)
    await progress("run-1", "lens:second", 99)
    assert received == [("lens:second", 12), ("lens:first", 3)]
    client._finish(second)
    pending = _Run("", "lens:second", chat_callback)
    client._pending_runs["lens:second"] = pending
    await progress("run-2", "lens:second", 98)
    assert client._pending_runs["lens:second"] is pending
    assert len(received) == 2


@pytest.mark.parametrize("profile", ["symbol", "ascii", "cjk"])
async def test_bottom_line_fits_with_pagination_and_battery(profile):
    cfg = make_config()
    cfg.composer.glyph_profile = profile
    hud = HudDevice("fixture", cfg)
    hud.progress = HudProgress(10230, 8, 1_047_500, 1_048_576)
    hud.note_battery(9, False)
    hud.emit("S5", "工具", "正文", "‹ 999/999 › ‖")
    foot = hud.current_frame["containers"]["foot"]
    assert "CTX*" in foot and "T9999+" in foot and "R8" in foot and "EXE" in foot
    assert "999/999" in foot and "‖" in foot and "9%" in foot
    assert text_width(foot) <= hud.layout.foot.inner_width and not missing_codepoints(foot)
    assert "\n" not in foot


async def test_progress_restarts_thinking_without_preempting_external_output():
    cfg = make_config()
    hud = HudDevice("fixture", cfg)
    voice = VoicePipeline(hud, cfg, FakeAsr(), FakeClaw(cfg), "lens:fixture")
    await voice.on_agent_event("tool", "查时间", "")
    voice.on_agent_progress(HudProgress(3, 2, 400, 1_048_576), "thinking")
    assert hud.state == "S4" and "THK" in hud.current_frame["containers"]["foot"]

    lease = hud.acquire_lease("fixture-external", ttl_ms=4000)
    hud.render_external(lease.id, "举例", title="提醒", hold_ms=3000)
    voice.on_agent_progress(HudProgress(3, 2, 600, 1_048_576, True), "usage")
    assert hud.lease_info()["lease_id"] == lease.id
    assert "举例" in hud.current_frame["containers"]["body"]
    assert "CTX*" not in hud.current_frame["containers"]["foot"]
    hud.cancel_timer()


def test_context_limit_is_known_for_official_models_or_explicit_configuration(monkeypatch):
    monkeypatch.delenv("LENS_LLM_CONTEXT_LIMIT", raising=False)
    official = DeepSeekProvider(model="deepseek-flash", base_url="https://api.deepseek.com", api_key="test")
    custom = DeepSeekProvider(model="deepseek-flash", base_url="https://fixture.invalid", api_key="test")
    assert official.context_limit == 1_048_576
    assert custom.context_limit is None
    monkeypatch.setenv("LENS_LLM_CONTEXT_LIMIT", "65536")
    custom = DeepSeekProvider(model="other", base_url="https://fixture.invalid", api_key="test")
    assert custom.context_limit == 65536


async def test_aborted_inference_keeps_its_turn_ordinal(tmp_path):
    class WaitingLLM(FixtureLLM):
        async def complete(self, messages, tools, *, sink=None, timeout=30, reasoning_effort=None):
            await asyncio.Event().wait()

    server = LensAgentServer(WaitingLLM(), Audit(tmp_path / "audit"), token="test",
                             sessions=Sessions(tmp_path / "sessions.db", KEY))
    async with TestClient(TestServer(server.build_app())) as client:
        async with client.ws_connect("/", headers={"Authorization": "Bearer test"}) as ws:
            await rpc(ws, "connect")
            params = {"sessionKey": "lens:test"}
            await rpc(ws, "chat.send", **params, message="你好")
            await ws.receive_json(timeout=2)  # accepted
            event = (await ws.receive_json(timeout=2))["payload"]
            assert event["phase"] == "thinking"
            await rpc(ws, "chat.abort", **params)
            result = await rpc(ws, "session.hud", **params)
            assert HudProgress.from_wire(result["progress"]) == HudProgress(1, 1, None, 1_048_576)
            cid = (await rpc(ws, "session.list", **params))["sessions"][0]["id"]
            saved = await rpc(ws, "session.show", id=cid)
            assert saved["turns"][0]["status"] == "aborted"
