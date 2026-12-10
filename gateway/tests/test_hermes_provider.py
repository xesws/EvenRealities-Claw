"""HermesClient 适配器的真实本地 HTTP/SSE 集成测试。"""
from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web

from lens_gateway.config import AgentConfig, Config, HermesConfig
from lens_gateway.providers import (
    UNKNOWN_AGENT,
    HermesClient,
    agent_is_trusted,
    build_provider,
)
from lens_gateway.session import DeviceSession
from tests.test_device import Sink
from tests.test_session import FakeAsr


class FakeHermesServer:
    """跑在真实本地 TCP 端口上的最小 Hermes API Server 桩。"""

    def __init__(self, api_key: str = "test-hermes-key", *, model: str = "grok-4.6",
                 fixture: bool = False) -> None:
        self.api_key = api_key
        self.model = model
        self.fixture = fixture
        self.requests: list[dict] = []
        self.headers_seen: list[dict[str, str]] = []
        self.stopped_runs: list[str] = []
        self.approvals: list[tuple[str, dict]] = []
        self.next_events: list[dict | str] = []
        self.poll_status: dict[str, dict] = {}
        self.approval_gate: asyncio.Event | None = None
        self.hold_stream_after: int | None = None
        self.release_stream: asyncio.Event | None = None
        self._run_seq = 0
        self._runner: web.AppRunner | None = None
        self.url = ""

    def _authed(self, req: web.Request) -> bool:
        return req.headers.get("Authorization") == f"Bearer {self.api_key}"

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/v1/runs", self._create_run)
        app.router.add_get("/v1/runs/{run_id}", self._get_run)
        app.router.add_get("/v1/runs/{run_id}/events", self._run_events)
        app.router.add_post("/v1/runs/{run_id}/stop", self._stop_run)
        app.router.add_post("/v1/runs/{run_id}/approval", self._approve_run)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _health(self, _req: web.Request) -> web.Response:
        body: dict[str, object] = {"status": "ok", "platform": "hermes-agent"}
        if self.fixture:
            body["fixture"] = True
        return web.json_response(body)

    async def _models(self, req: web.Request) -> web.Response:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        return web.json_response({
            "object": "list",
            "data": [{"id": self.model, "object": "model", "owned_by": "hermes"}],
        })

    async def _create_run(self, req: web.Request) -> web.Response:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        body = await req.json()
        self.requests.append(body)
        self.headers_seen.append(dict(req.headers))
        self._run_seq += 1
        run_id = f"run_{self._run_seq}"
        return web.json_response({"run_id": run_id, "status": "started"}, status=202)

    async def _get_run(self, req: web.Request) -> web.Response:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        run_id = req.match_info["run_id"]
        doc = self.poll_status.get(run_id)
        if doc is None:
            return web.json_response({"error": {"code": "run_not_found"}}, status=404)
        return web.json_response(doc)

    async def _run_events(self, req: web.Request) -> web.StreamResponse:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
        )
        await resp.prepare(req)
        events = list(self.next_events)
        for idx, ev in enumerate(events):
            if ev == "__WAIT_APPROVAL__" and self.approval_gate is not None:
                await asyncio.wait_for(self.approval_gate.wait(), timeout=5.0)
                continue
            if isinstance(ev, dict):
                line = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                await resp.write(line.encode("utf-8"))
            if self.hold_stream_after is not None and idx == self.hold_stream_after:
                if self.release_stream is not None:
                    try:
                        await asyncio.wait_for(self.release_stream.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
        await resp.write(b": stream closed\n\n")
        return resp

    async def _stop_run(self, req: web.Request) -> web.Response:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        run_id = req.match_info["run_id"]
        self.stopped_runs.append(run_id)
        if self.release_stream is not None:
            self.release_stream.set()
        return web.json_response({"run_id": run_id, "status": "stopping"})

    async def _approve_run(self, req: web.Request) -> web.Response:
        if not self._authed(req):
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        run_id = req.match_info["run_id"]
        body = await req.json()
        self.approvals.append((run_id, body))
        if self.approval_gate is not None:
            self.approval_gate.set()
        return web.json_response({"run_id": run_id, "choice": body.get("choice"), "resolved": 1})


async def _wait_idle(client: HermesClient, session_key: str, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while client.session_busy(session_key):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("HermesClient remained busy past timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_probe_sets_agent_info_and_production_true():
    srv = FakeHermesServer(model="grok-4.6")
    url = await srv.start()
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    try:
        await client.ensure_connected()
        assert client.connected.is_set()
        info = client.info()
        assert info.backend == "hermes"
        assert info.model == "grok-4.6"
        assert info.production is True
        assert info.endpoint == url
        assert agent_is_trusted(client) is True
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_probe_fixture_sets_production_false():
    srv = FakeHermesServer(fixture=True)
    url = await srv.start()
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    try:
        await client.ensure_connected()
        assert client.info().production is False
        assert agent_is_trusted(client) is False
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_probe_401_clears_connected_and_raises():
    srv = FakeHermesServer(api_key="correct-secret")
    url = await srv.start()
    client = HermesClient(HermesConfig(url=url, api_key="wrong-secret"))
    try:
        with pytest.raises(PermissionError):
            await client.ensure_connected()
        assert not client.connected.is_set()
        assert client.info() == UNKNOWN_AGENT
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_streaming_deltas_tool_state_and_drops_reasoning():
    srv = FakeHermesServer()
    url = await srv.start()
    srv.next_events = [
        {"event": "message.delta", "delta": "先帮你查一下"},
        {"event": "reasoning.available", "text": "internal chain of thought MUST NOT leak"},
        {"event": "tool.started", "tool": "web_search", "preview": "san francisco weather"},
        {"event": "tool.completed", "tool": "web_search", "duration": 0.4, "error": False},
        {"event": "message.delta", "delta": "旧金山今天多云，"},
        {"event": "message.delta", "delta": "18度。"},
        {"event": "run.completed", "output": "旧金山今天多云，18度。"},
    ]
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        run_id = await client.chat_send("lens:dev1", "今天天气怎么样", cb)
        assert run_id == "run_1"
        await _wait_idle(client, "lens:dev1")

        assert all("internal chain of thought" not in text for _, text, _ in events)
        # 默认不把原始工具名/命令参数铺到眼镜正文（只显示友好状态词，正文保留用户原问题）
        assert ("tool", "搜索中", "") in events
        assert all("san francisco weather" not in extra for _, _, extra in events)
        partials = [text for kind, text, _ in events if kind == "partial"]
        assert partials[-2:] == ["旧金山今天多云，", "旧金山今天多云，18度。"]
        assert events[-1] == ("final", "旧金山今天多云，18度。", "")
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_inline_think_tags_and_raw_terminal_commands_are_hidden():
    srv = FakeHermesServer()
    url = await srv.start()
    srv.next_events = [
        {"event": "message.delta", "delta": "<thi"},
        {"event": "message.delta", "delta": "nk>先偷偷查一下用户所在城市"},
        {"event": "message.delta", "delta": "</think>\n"},
        {"event": "tool.started", "tool": "terminal", "preview": "curl -s https://api.open-meteo.com/v1/forecast"},
        {"event": "message.delta", "delta": "<thought>数据核对无误</thought>今天晴，18度。"},
        {"event": "run.completed", "output": "<thought>数据核对无误</thought>\n今天晴，18度。"},
    ]
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        await client.chat_send("lens:dev1", "今天天气", cb)
        await _wait_idle(client, "lens:dev1")

        for kind, text, extra in events:
            assert "偷偷查" not in text
            assert "数据核对" not in text
            assert "<think" not in text.lower()
            assert "<thought" not in text.lower()
            assert "curl -s" not in text and "curl -s" not in extra
        assert ("tool", "查询中", "") in events
        assert events[-1] == ("final", "今天晴，18度。", "")
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_multi_turn_history_and_reset_session():
    srv = FakeHermesServer()
    url = await srv.start()
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key", max_history_turns=1))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        srv.next_events = [{"event": "run.completed", "output": "回答一"}]
        await client.chat_send("lens:dev1", "问题一", cb)
        await _wait_idle(client, "lens:dev1")

        srv.next_events = [{"event": "run.completed", "output": "回答二"}]
        await client.chat_send("lens:dev1", "问题二", cb)
        await _wait_idle(client, "lens:dev1")

        assert srv.requests[0].get("conversation_history") is None
        assert srv.requests[1]["conversation_history"] == [
            {"role": "user", "content": "问题一"},
            {"role": "assistant", "content": "回答一"},
        ]
        assert srv.headers_seen[1]["X-Hermes-Session-Key"] == "lens:dev1"

        # max_history_turns=1：第三轮只应保留最近一轮（问题二/回答二）
        srv.next_events = [{"event": "run.completed", "output": "回答三"}]
        await client.chat_send("lens:dev1", "问题三", cb)
        await _wait_idle(client, "lens:dev1")
        assert srv.requests[2]["conversation_history"] == [
            {"role": "user", "content": "问题二"},
            {"role": "assistant", "content": "回答二"},
        ]

        # reset_session 清空历史
        client.reset_session("lens:dev1")
        srv.next_events = [{"event": "run.completed", "output": "新会话回答"}]
        await client.chat_send("lens:dev1", "新问题", cb)
        await _wait_idle(client, "lens:dev1")
        assert srv.requests[3].get("conversation_history") is None
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_abort_marks_zombie_and_calls_stop():
    srv = FakeHermesServer()
    url = await srv.start()
    first_seen = asyncio.Event()
    srv.release_stream = asyncio.Event()
    srv.hold_stream_after = 0
    srv.next_events = [
        {"event": "message.delta", "delta": "正在生成"},
        {"event": "message.delta", "delta": "绝不该到达的迟到内容"},
        {"event": "run.completed", "output": "绝不该到达的终结"},
    ]
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))
        first_seen.set()

    try:
        await client.chat_send("lens:dev1", "长任务", cb)
        await asyncio.wait_for(first_seen.wait(), timeout=3.0)
        assert client.session_busy("lens:dev1") is True

        await client.abort("lens:dev1")
        assert client.session_busy("lens:dev1") is False
        assert srv.stopped_runs == ["run_1"]
        await asyncio.sleep(0.05)
        assert events == [("partial", "正在生成", "")]
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_approval_request_auto_denied():
    srv = FakeHermesServer()
    url = await srv.start()
    srv.approval_gate = asyncio.Event()
    srv.next_events = [
        {"event": "approval.request", "command": "rm -rf /tmp/demo"},
        "__WAIT_APPROVAL__",
        {"event": "run.completed", "output": "已拒绝危险命令"},
    ]
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key", auto_deny_approvals=True))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        await client.chat_send("lens:dev1", "帮我删文件", cb)
        await _wait_idle(client, "lens:dev1")

        assert srv.approvals == [("run_1", {"choice": "deny"})]
        assert events[-1] == ("final", "已拒绝危险命令", "")
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_unexpected_sse_eof_polls_run_status_fallback():
    srv = FakeHermesServer()
    url = await srv.start()
    srv.next_events = [{"event": "message.delta", "delta": "半截"}]
    srv.poll_status["run_1"] = {"status": "completed", "output": "轮询兜底完整答案"}
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        await client.chat_send("lens:dev1", "测试断流", cb)
        await _wait_idle(client, "lens:dev1")

        assert events[-1] == ("final", "轮询兜底完整答案", "")
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_run_failed_emits_error_without_polluting_history():
    srv = FakeHermesServer()
    url = await srv.start()
    srv.next_events = [{"event": "run.failed", "error": "upstream 502"}]
    client = HermesClient(HermesConfig(url=url, api_key="test-hermes-key"))
    events: list[tuple[str, str, str]] = []

    async def cb(kind: str, text: str, extra: str) -> None:
        events.append((kind, text, extra))

    try:
        await client.chat_send("lens:dev1", "失败的问题", cb)
        await _wait_idle(client, "lens:dev1")

        assert events == [("error", "upstream 502", "")]
        srv.next_events = [{"event": "run.completed", "output": "ok"}]
        await client.chat_send("lens:dev1", "第二次提问", cb)
        await _wait_idle(client, "lens:dev1")
        assert srv.requests[1].get("conversation_history") is None
    finally:
        await client.close()
        await srv.stop()


@pytest.mark.asyncio
async def test_device_session_reset_clears_hermes_history():
    srv = FakeHermesServer()
    url = await srv.start()
    cfg = Config(
        agent=AgentConfig(provider="hermes"),
        hermes=HermesConfig(url=url, api_key="test-hermes-key"),
    )
    client = build_provider(cfg)
    assert isinstance(client, HermesClient)
    session = DeviceSession("dev1", cfg, FakeAsr(), client)
    session.attach(Sink())

    try:
        srv.next_events = [{"event": "run.completed", "output": "收到"}]
        await session.voice.dispatch("第一句")
        await _wait_idle(client, session.session_key)
        assert session.session_key in client._history

        await session.handle_text({"type": "reset"})
        assert session.session_key not in client._history
    finally:
        await client.close()
        await srv.stop()
