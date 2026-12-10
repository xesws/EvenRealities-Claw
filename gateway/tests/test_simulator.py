"""Local browser testing uses the device voice/HUD path with a separate handshake."""
from __future__ import annotations

import asyncio

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from lens_gateway import server as gateway
from lens_gateway.asr import FinalResult
from tests.test_device import make_config
from tests.test_session import FakeAsr, FakeClaw

BROWSER_ID = "ab" * 16


class FixtureSpeech(FakeAsr):
    async def final(self, pcm: bytes) -> FinalResult:
        assert len(pcm) >= 16000
        return FinalResult("语音问题", 0.0)


class FixtureAgent(FakeClaw):
    injects_style = False

    async def chat_send(self, key, message, on_event, **kwargs):
        self.sent.append((key, message))
        await on_event("final", message + "的回答", "")
        return "fixture-run"

    async def manage_device_sessions(self, key, action, cid, offset):
        assert key == "lens:sim_" + BROWSER_ID
        return {"active": {"id": "mine", "title": action}, "sessions": [], "nextOffset": None}


@pytest.fixture
async def simulator(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path)
    monkeypatch.setattr(gateway, "jwt_secret", lambda: b"0" * 32)
    monkeypatch.setattr(gateway, "control_secret", lambda: "fixture")
    cfg = make_config()
    cfg.composer.confirm_seconds = 0
    server = gateway.LensServer(cfg)
    server.asr = FixtureSpeech()
    server.agent = FixtureAgent(cfg)
    async with TestClient(TestServer(server.build_simulator_app(tmp_path))) as client:
        cfg.simulator_port = client.server.port
        yield client, server
    for session in server.sessions.values():
        session.hud.cancel_timer()


async def receive_until(ws, predicate):
    async with asyncio.timeout(3):
        while True:
            frame = await ws.receive_json()
            if predicate(frame):
                return frame


async def test_local_simulator_text_and_pcm_share_session(simulator):
    client, server = simulator
    origin = f"http://127.0.0.1:{client.server.port}"
    async with client.ws_connect(f"/ws?id={BROWSER_ID}", origin=origin) as ws:
        hello = await ws.receive_json()
        assert hello["type"] == "hello_ok"
        assert hello["deviceId"] == "sim_" + BROWSER_ID
        assert "accessToken" not in hello and "exp" not in hello
        assert not server.auth.list_devices()

        await ws.send_json({"type": "text", "text": "   "})
        assert (await receive_until(ws, lambda f: f.get("type") == "error"))["code"] == "bad_text"
        await ws.send_json({"type": "text", "text": "文字问题"})
        answer = await receive_until(ws, lambda f: f.get("state") == "S7")
        assert "文字问题" in answer["containers"]["body"]

        await ws.send_json({"type": "ptt", "action": "start"})
        await ws.send_json({"type": "text", "text": "录音时的文字"})
        assert (await receive_until(ws, lambda f: f.get("type") == "error"))["code"] == "busy"
        await ws.send_bytes(bytes(19200))
        await ws.send_json({"type": "ptt", "action": "stop"})
        answer = await receive_until(ws, lambda f: f.get("state") == "S7")
        assert "语音问题" in answer["containers"]["body"]

    key = "lens:sim_" + BROWSER_ID
    assert server.agent.sent == [(key, "文字问题"), (key, "语音问题")]


async def test_simulator_rejects_untrusted_browser_handshake(simulator):
    client, _ = simulator
    origin = f"http://127.0.0.1:{client.server.port}"
    for headers in (
        {},
        {"Origin": "https://foreign.invalid"},
        {"Origin": origin, "Host": "foreign.invalid"},
        {"Origin": origin, "X-Forwarded-For": "192.0.2.10"},
    ):
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
            await client.ws_connect(f"/ws?id={BROWSER_ID}", headers=headers)
        assert exc.value.status == 403
    with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
        await client.ws_connect("/ws?id=dev_123", origin=origin)
    assert exc.value.status == 400
    assert (await client.post("/admin/pair-code")).status == 404


async def test_session_control_uses_socket_device_and_declines_switch_when_recording(simulator):
    client, _ = simulator
    origin = f"http://127.0.0.1:{client.server.port}"
    async with client.ws_connect(f"/ws?id={BROWSER_ID}", origin=origin) as ws:
        assert (await ws.receive_json())["sessionControls"] is True

        async def send(action):
            await ws.send_json({"type": "session_request", "requestId": action, "action": action,
                                "sessionKey": "lens:other"})
            return await receive_until(ws, lambda f: f.get("type") == "session_result")

        assert (await send("list"))["state"]["active"]["id"] == "mine"
        await ws.send_json({"type": "ptt", "action": "start"})
        assert (await send("new"))["error"] == "busy"
        assert (await send("delete"))["error"] == "bad_params"
        await ws.send_json({"type": "ptt", "action": "cancel"})
        assert (await send("new"))["ok"]


async def test_remote_text_uses_tailnet_identity_without_pairing(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "STATE_DIR", tmp_path)
    monkeypatch.setattr(gateway, "jwt_secret", lambda: b"0" * 32)
    monkeypatch.setattr(gateway, "control_secret", lambda: "fixture")

    async def no_warmup(_server):
        pass

    monkeypatch.setattr(gateway.LensServer, "_warmup", no_warmup)
    cfg = make_config()
    cfg.simulator_port = 1
    cfg.simulator_origin = "https://studio.example.ts.net"
    cfg.simulator_user = "test@example.org"
    # No separate listener is needed to test the production app's remote routes.
    monkeypatch.setattr(type(cfg), "resolve_plugin_dist", lambda self: None)
    server = gateway.LensServer(cfg)
    server.agent = FixtureAgent(cfg)
    server.asr = FixtureSpeech()
    headers = {"Host": "studio.example.ts.net", "Tailscale-User-Login": cfg.simulator_user}
    async with TestClient(TestServer(server.build_app())) as client:
        assert (await client.get("/simulator/status")).status == 403
        status = await client.get("/simulator/status", headers=headers)
        assert await status.json() == {"direct": True, "socketPath": "/simulator/ws"}
        url = f"/simulator/ws?id={BROWSER_ID}"
        for bad_headers, origin in ((headers, "https://elsewhere.invalid"),
                                    ({**headers, "Tailscale-User-Login":"someone-else"}, cfg.simulator_origin)):
            with pytest.raises(aiohttp.WSServerHandshakeError) as err:
                await client.ws_connect(url, origin=origin, headers=bad_headers)
            assert err.value.status == 403
        async with client.ws_connect(url, headers=headers, origin=cfg.simulator_origin) as ws:
            hello = await ws.receive_json()
            assert hello["textInput"] and "accessToken" not in hello
            await ws.send_json({"type": "text", "text": "第一次直接发送"})
            answer = await receive_until(ws, lambda f: f.get("state") == "S7")
            assert "第一次直接发送" in answer["containers"]["body"]
        assert server.auth.list_devices() == []
    for session in server.sessions.values():
        session.hud.cancel_timer()
