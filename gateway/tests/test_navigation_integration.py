"""Live protocol boundaries without billing Google or using a physical device."""
from pathlib import Path
from time import time

import pytest
from aiohttp.test_utils import TestClient, TestServer
from lens_agent.llm.base import LLMReply
from lens_agent.server import LensAgentServer
from lens_gateway import server as gateway
from lens_gateway.config import AgentConfig
from tests.test_device import make_config
from tests.test_personal_skills import Sequence, call
from tests.test_session import FakeAsr
from tests.test_simulator import BROWSER_ID, receive_until

START = {"latitude": 37.7955, "longitude": -122.3937}
END = {"latitude": 37.7955, "longitude": -122.3927}


@pytest.mark.asyncio
async def test_voice_navigation_uses_displayed_place_and_survives_chat(tmp_path: Path, monkeypatch):
    from lens_agent import navigation_provider

    monkeypatch.setenv("LENS_AGENT_MODE", "personal")
    monkeypatch.setenv("LENS_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path)
    monkeypatch.setattr(gateway, "jwt_secret", lambda: b"0" * 32)
    monkeypatch.setattr(gateway, "control_secret", lambda: "control")
    calls = []

    async def compute(origin, destination, mode):
        calls.append((origin, destination, mode))
        return {"distance_m": 90, "duration_s": 45, "destination": END,
                "steps": [{"distance_m": 90, "duration_s": 45, "instruction": "向东走",
                           "maneuver": "STRAIGHT", "points": [START, END]}]}

    async def map_unavailable(*_args):
        raise RuntimeError("403")

    monkeypatch.setattr(navigation_provider, "compute_route", compute)
    monkeypatch.setattr(navigation_provider, "map_viewport", map_unavailable)
    model = Sequence(call("navigation_start", choice=2, mode="bicycle"), LLMReply(text="这是一次普通对话。"))
    agent = LensAgentServer(model, token="fixture-agent")
    token_file = tmp_path / "token"
    token_file.write_text("fixture-agent")
    async with TestServer(agent.build_app()) as backend:
        cfg = make_config(agent=AgentConfig(provider="lens",
                          url=str(backend.make_url("/")).replace("http:", "ws:"),
                          token_file=str(token_file)), final_short_linger_seconds=0.1)
        server = gateway.LensServer(cfg)
        server.asr = FakeAsr()
        await server.agent.ensure_connected()
        try:
            async with TestClient(TestServer(server.build_simulator_app(tmp_path))) as client:
                cfg.simulator_port = client.server.port
                origin = f"http://127.0.0.1:{client.server.port}"
                url = f"/ws?id={BROWSER_ID}&navigation=1"
                async with client.ws_connect(url, origin=origin) as ws:
                    hello = await ws.receive_json()
                    assert hello["navigation"] is True and "accessToken" not in hello
                    session = server.sessions[hello["deviceId"]]
                    await session.show_places([{"id": "first", "name": "First"},
                                               {"id": "second", "name": "Second"}])
                    await ws.send_json({"type": "text", "text": "骑行去第二家"})
                    track = await receive_until(ws, lambda f: f["type"] == "navigation_tracking")
                    nav_id = track["navigationId"]
                    await ws.send_json({"type": "navigation_tracking_result", "navigationId": nav_id, "ok": True})
                    await ws.send_json({"type": "navigation_location", "navigationId": nav_id,
                                        **START, "accuracy": 7, "timestamp": time() * 1000})
                    active = await receive_until(ws, lambda f: f.get("status") == "active")
                    assert active["mode"] == "bicycle" and active["label"] == "Second"
                    assert calls == [(START, {"place_id": "second"}, "bicycle")]
                    tile = await receive_until(ws, lambda f: f["type"] == "navigation_map")
                    assert tile["map"] is None
                    await receive_until(ws, lambda f: f.get("state") == "NAV")
                    await ws.send_json({"type": "text", "text": "说句话"})
                    chat = await receive_until(ws, lambda f: f.get("state") == "S7")
                    assert "普通对话" in chat["containers"]["body"]
                    await receive_until(ws, lambda f: f.get("state") == "NAV")
                    await ws.send_json({"type": "navigation_request", "action": "stop"})
                    stopped = await receive_until(ws, lambda f: f["type"] == "navigation_tracking")
                    assert stopped["active"] is False
                    assert (await receive_until(ws, lambda f: f.get("status") == "stopped"))["navigationId"] == nav_id
        finally:
            await server.agent.close()
