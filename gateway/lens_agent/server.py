"""Lens Agent Protocol v1 with authenticated personal-agent deployment."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from . import skills, tools, workspace
from .audit import Audit
from .context import GAP_EN, GAP_ZH, estimate
from .llm import DeepSeekProvider, MissingApiKey
from .loop import AgentLoop, ChatRequest
from .memory_client import MemoryClient
from .service_logging import configure_logging
from .sessions import Sessions
from .storage import secret
from . import reminders
from .reminders import ReminderScheduler

log = logging.getLogger(__name__)

PROTOCOL = 1
VERSION = "0.1.0"
HANDSHAKE_TIMEOUT = 10.0


class LensAgentServer:
    def __init__(self, llm=None, audit: Audit | None = None, *, token: str = "",
                 sessions: Sessions | None = None, memory: MemoryClient | None = None) -> None:
        if sessions is not None and not token:
            raise ValueError("Persistent conversations require WebSocket authentication")
        self.llm = llm or DeepSeekProvider()
        self.token = token
        self.sessions = sessions
        self.memory = memory
        self.loop = AgentLoop(self.llm, audit, memory)
        self._chat_lock = asyncio.Lock()
        self._run_owners: dict[str, web.WebSocketResponse] = {}
        self._run_conversations: dict[str, str] = {}
        #: sessionKey → 正在跑的任务。眼镜一次只说一句话，同一会话不并发。
        self._runs: dict[str, asyncio.Task] = {}
        self._aborted: set[str] = set()
        #: 所有活着的连接，**按连上的先后**。提醒到点时要往其中一条发通知 ——
        #: 那一刻没有任何 run 在跑，所以通知不带 runId，走的是一条**主动**的事件。
        #:
        #: 为什么是一个列表而不是"当前那条连接"：连上来的不止网关一个。
        #: `demo/chat.py` 也说同一套协议，它一 connect 就会把那个单槽覆盖掉，
        #: 退出时再置空 —— 于是**跑一次调试 CLI，提醒就再也送不到眼镜上了**，
        #: 而且没有任何症状，直到某条提醒该响的时候没响。
        self._conns: list[web.WebSocketResponse] = []
        #: sessionKey → 它最后一次是从哪条连接来的。提醒记着自己的 sessionKey，
        #: 所以能精确送回**当初交代这件事的那一头**，而不是猜。
        self._session_ws: dict[str, web.WebSocketResponse] = {}
        self.reminders = ReminderScheduler(self._notify)

    # ---------------- HTTP/WS ----------------

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.handle_ws)
        app.router.add_get("/healthz", self.handle_health)
        app.on_cleanup.append(self._on_cleanup)
        if self.sessions is not None and self.memory is not None:
            app.cleanup_ctx.append(self._sync_memory)
        return app

    async def _sync_memory(self, _app):
        sync = asyncio.create_task(self.memory.sync(self.sessions))
        compact = asyncio.create_task(self.memory.compact_conversations(self.sessions, self.loop.context_budget))
        try:
            yield
        finally:
            sync.cancel()
            compact.cancel()
            await asyncio.gather(sync, compact, return_exceptions=True)

    async def _on_cleanup(self, _app: web.Application) -> None:
        self.reminders.cancel_all()
        tasks = list(self._runs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.memory is not None:
            await self.memory.close()
        if self.sessions is not None:
            await self.sessions.close()
        await tools.close_http()
        await self.llm.close()

    async def handle_health(self, _req: web.Request) -> web.Response:
        return web.json_response({
            "ok": True, "protocol": PROTOCOL, "version": VERSION,
            "model": self.llm.model, "provider": self.llm.name,
            "mode": skills.agent_mode(),
            "workspace_roots": list(workspace.workspace_resources()),
            "tools": tools.describe(),
            "reminders_pending": self.reminders.pending,
        })

    def hello(self) -> dict:
        # 这份自我介绍会原样出现在网关的 `/healthz` 里 —— 它就是 W6 溯源的证据本身，
        # 演示时当场 `curl` 就能自证「对面不是替身」。所以它也要跟着 locale 走，
        # 否则英文演示里蹦出一个中文名字，看的人只会觉得这里有东西没对齐。
        return {
            "protocol": PROTOCOL,
            "agent": tools._t("小龙虾", "Lens"),
            "version": VERSION,
            "sessions": self.sessions is not None,
            "model": self.llm.model,
            # 真模型答的就是 production。替身不会走到这个文件里 —— 它是另一个进程。
            "production": True,
            "note": tools._t(
                f"自研 lens agent，模型 {self.llm.model}（{self.llm.name}）",
                f"first-party lens agent, model {self.llm.model} ({self.llm.name})",
            ),
        }

    async def handle_ws(self, req: web.Request) -> web.WebSocketResponse:
        if req.headers.get("Origin") is not None:
            raise web.HTTPForbidden(reason="browser origins are not allowed")
        if self.token and not hmac.compare_digest(
            req.headers.get("Authorization", "").encode(), f"Bearer {self.token}".encode()
        ):
            raise web.HTTPUnauthorized()

        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        shook = False
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    frame = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict) or frame.get("type") != "req":
                    continue
                req_id = frame.get("id", "")
                method = frame.get("method", "")
                params = frame.get("params")
                if not isinstance(params, dict):
                    params = {}
                # 单条请求处理失败**不能**掀掉整条连接。否则一个畸形参数就让
                # `async for` 抛出、走到 finally 静默关闭 —— 网关那头看到的是
                # 「连接莫名其妙断了」，收不到任何错误帧，也无从排查。
                try:
                    if method == "connect":
                        shook = True
                        if ws not in self._conns and (
                            self.sessions is None or str(params.get("client", "")).startswith("lens-gateway/")
                        ):
                            self._conns.append(ws)
                        await self._res(ws, req_id, self.hello())
                        # 握手完成才恢复提醒：早于这一刻发通知，网关那头
                        # 还没准备好接收。sessionKey 由请求方在 chat.send 里给，
                        # 恢复时只能用磁盘上记着的那一个。
                        if ws in self._conns:
                            for row in tools._load_reminders(reminders.GRACE_SECONDS):
                                self.reminders.schedule(str(row.get("session") or "default"), row)
                    elif not shook:
                        await self._err(ws, req_id, "not_connected", "请先 connect")
                    elif method == "chat.send":
                        await self._on_send(ws, req_id, params)
                    elif method == "chat.abort":
                        await self._on_abort(ws, req_id, params)
                    elif isinstance(method, str) and method.startswith("session.") and self.sessions is not None:
                        await self._on_session(ws, req_id, method.split(".", 1)[1], params)
                    else:
                        await self._err(ws, req_id, "unknown_method", f"未知方法 {method}")
                except Exception as exc:
                    log.warning("RPC failure: %s", type(exc).__name__)
                    await self._err(ws, req_id, "internal", type(exc).__name__)
        finally:
            # 连接没了，还在跑的那一轮已经没人接收事件了。不取消的话它会继续
            # 烧 token，而且 `_runs[session_key]` 会一直是"未完成"状态 ——
            # 网关重连后的第一句话会被自己的 busy 判据拒掉。
            for key, task in list(self._runs.items()):
                if self._run_owners.get(key) is ws and not task.done():
                    task.cancel()
            # 只摘掉自己这一条。别的连接（尤其是网关那条）不受影响 ——
            # 这正是从前那个单槽做不到的事。
            if ws in self._conns:
                self._conns.remove(ws)
            for key in [k for k, w in self._session_ws.items() if w is ws]:
                del self._session_ws[key]
            # 待响的提醒**不取消**：连接会重连，而提醒是用户交代过的事。
            # 断连期间到点的那些由 `restore` 按宽限期补发。
            await ws.close()
        return ws

    async def _notify(self, session_key: str, text: str) -> None:
        """提醒到点。**这是唯一一条不属于任何 run 的事件。**

        网关据此写屏 —— 屏幕是它的，agent 只能请求。
        """
        # 先找**当初交代这件事的那一头**；它不在了，再退回最近连上的那条。
        # 退回是有意的：agent 进程重启后 `restore` 会把磁盘上的提醒重新排上，
        # 而那时还没有任何 chat.send 来建立 sessionKey → 连接的映射。
        ws = self._session_ws.get(session_key)
        if ws is None or ws.closed:
            ws = next((w for w in reversed(self._conns) if not w.closed), None)
        if ws is None:
            # 发不出去就留在磁盘上，等网关重连时 `restore` 在宽限期内补发。
            raise ConnectionError("网关不在线")
        await self._send(ws, {"type": "event", "event": "notify",
                              "payload": {"sessionKey": session_key, "text": text}})

    # ---------------- 方法 ----------------

    async def _on_session(self, ws, req_id: str, action: str, params: dict) -> None:
        device = str(params.get("sessionKey") or "default")[:200]
        cid = str(params.get("id") or "")
        value = str(params.get("text") or "")
        try:
            offset = max(0, int(params.get("offset", 0)))
        except (ValueError, TypeError, OverflowError):
            await self._err(ws, req_id, "bad_params", "Invalid page offset")
            return
        async with self._chat_lock:
            if action in ("new", "resume") and device in self._runs:
                await self._err(ws, req_id, "busy", "Device has an active turn")
                return
            if action in ("archive", "delete") and cid in self._run_conversations.values():
                await self._err(ws, req_id, "busy", "Conversation has an active turn")
                return
            try:
                result = await self.sessions.run(self.sessions.manage, action, device, cid, value, offset)
            except ValueError as exc:
                await self._err(ws, req_id, "bad_params", str(exc))
                return
        await self._res(ws, req_id, result)

    async def _on_send(self, ws: web.WebSocketResponse, req_id: str,
                       params: dict) -> None:
        session_key = str(params.get("sessionKey") or "default")[:200]
        message = str(params.get("message") or "").strip()
        if not message or len(message) > 12000:
            await self._err(ws, req_id, "bad_message", "Message must contain 1–12000 characters")
            return
        try:
            budget_ms = int(params.get("budgetMs") or 8000)
        except (TypeError, ValueError):
            await self._err(ws, req_id, "bad_params", "budgetMs 必须是整数毫秒")
            return
        device_state = params.get("deviceState")
        if not isinstance(device_state, dict):
            device_state = None
        chat = ChatRequest(session_key=session_key, message=message,
                           budget_ms=budget_ms, device_state=device_state)
        async with self._chat_lock:
            if session_key in self._runs:
                await self._err(ws, req_id, "busy", "该会话上一轮还在跑")
                return
            if self.sessions is not None:
                chat.conversation_id = await self.sessions.run(self.sessions.open, session_key)
                if chat.conversation_id in self._run_conversations.values():
                    await self._err(ws, req_id, "busy", "该会话上一轮还在跑")
                    return
                self._run_conversations[session_key] = chat.conversation_id
            if ws in self._conns:
                self._session_ws[session_key] = ws
            self._aborted.discard(session_key)
            try:
                await self._res(ws, req_id, {"runId": chat.run_id})
            except BaseException:
                self._run_conversations.pop(session_key, None)
                raise
            self._run_owners[session_key] = ws
            task = asyncio.create_task(self._drive(ws, chat))
            self._runs[session_key] = task
            task.add_done_callback(lambda done: self._release_run(session_key, done))

    async def _save_turn(self, chat: ChatRequest, answer: str, status: str) -> bool:
        if self.sessions is None:
            return True
        try:
            compact = chat.context_omitted or (chat.context_estimate > 0 and
                      chat.context_estimate + estimate(answer) >= self.loop.context_budget.trigger)
            await self.sessions.run(self.sessions.record, chat.conversation_id, chat.run_id,
                                    chat.message, answer, status, chat.extract, compact)
        except Exception as exc:
            log.warning("Turn %s save failed: %s", chat.run_id, type(exc).__name__)
            return False
        return True

    async def _on_abort(self, ws: web.WebSocketResponse, req_id: str,
                        params: dict) -> None:
        session_key = str(params.get("sessionKey") or "default")[:200]
        task = self._runs.get(session_key)
        if task is not None and not task.done():
            self._aborted.add(session_key)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._release_run(session_key, task)
        await self._res(ws, req_id, {"ok": True})

    def _release_run(self, key: str, task: asyncio.Task) -> None:
        if self._runs.get(key) is task:
            self._runs.pop(key, None)
            self._run_owners.pop(key, None)
            self._run_conversations.pop(key, None)
            self._aborted.discard(key)

    async def _drive(self, ws: web.WebSocketResponse, chat: ChatRequest) -> None:
        async def emit(state: str, payload: dict) -> None:
            if chat.session_key in self._aborted:
                # 打断之后一个字都不该再上屏（对齐 v3 的 runId 僵尸语义）
                raise asyncio.CancelledError
            await self._event(ws, {"runId": chat.run_id, "state": state, **payload})

        started = asyncio.get_running_loop().time()
        first_delta = False

        async def measured_emit(state: str, payload: dict) -> None:
            nonlocal first_delta
            if state == "delta" and not first_delta:
                first_delta = True
                log.info("run %s first_delta_ms=%.1f", chat.run_id,
                         (asyncio.get_running_loop().time() - started) * 1000)
            await emit(state, payload)

        try:
            if self.sessions is not None and chat.conversation_id is not None:
                chat.context = await self.sessions.run(self.sessions.context, chat.conversation_id,
                                                       chat.message, self.loop.context_budget)
                log.info("run %s context_load_ms=%.1f raw_turns=%d has_summary=%s", chat.run_id,
                         (asyncio.get_running_loop().time() - started) * 1000,
                         len(chat.context.turns), bool(chat.context.summary))
            text = await self.loop.run(chat, self._wrap(chat, measured_emit))
            saved = await self._save_turn(chat, text, chat.status)
            if chat.context_omitted:
                text += tools._t(GAP_ZH, GAP_EN)
            if not saved:
                text += tools._t("（会话未保存）", " (Turn not saved.)")
            if chat.session_key not in self._aborted:
                await self._event(ws, {
                    "runId": chat.run_id, "state": "final", "saved": saved,
                    "message": {"content": [{"type": "text", "text": text}]}})
        except asyncio.CancelledError:
            log.info("run %s 已被打断", chat.run_id)
            await self._save_turn(chat, "", "aborted")
        except MissingApiKey as exc:
            await self._event(ws, {"runId": chat.run_id, "state": "error",
                                   "errorMessage": str(exc)})
        except Exception as exc:
            log.warning("run %s failed: %s", chat.run_id, type(exc).__name__)
            await self._save_turn(chat, "", "incomplete")
            await self._event(ws, {"runId": chat.run_id, "state": "error",
                                   "errorMessage": type(exc).__name__})

    def _wrap(self, chat: ChatRequest, emit):
        """把 loop 的 (state, payload) 翻译成协议帧形状。"""
        async def inner(state: str, payload: dict) -> None:
            if state == "delta":
                await emit("delta", {"message": {"content": [
                    {"type": "text", "text": payload["text"]}]}})
            elif state == "schedule":
                # 排程请求**不出网**：它是 agent 内部的事，网关只在到点时
                # 收到一条 notify。往协议里多塞一种网关根本不需要处理的事件，
                # 只会让两头都要维护它。
                self.reminders.schedule(chat.session_key, payload.get("reminder") or {})
            else:
                await emit(state, payload)
        return inner

    # ---------------- 帧 ----------------

    @staticmethod
    async def _send(ws: web.WebSocketResponse, obj: dict[str, Any]) -> None:
        if not ws.closed:
            await ws.send_str(json.dumps(obj, ensure_ascii=False))

    async def _res(self, ws, req_id: str, payload: dict) -> None:
        await self._send(ws, {"type": "res", "id": req_id, "ok": True, "payload": payload})

    async def _err(self, ws, req_id: str, code: str, message: str) -> None:
        await self._send(ws, {"type": "res", "id": req_id, "ok": False,
                              "error": {"code": code, "message": message}})

    async def _event(self, ws, payload: dict) -> None:
        await self._send(ws, {"type": "event", "event": "chat", "payload": payload})


def main() -> None:
    os.umask(0o077)
    configure_logging("agent")
    host = os.environ.get("LENS_AGENT_HOST", "127.0.0.1")
    port = int(os.environ.get("LENS_AGENT_PORT", "18790"))
    token = secret("LENS_AGENT_TOKEN")
    if os.environ.get("LENS_SANDBOX") != "docker" or not Path("/.dockerenv").exists():
        raise SystemExit("Start Lens through scripts/lens-personal.py up (Docker required)")
    if not token:
        raise SystemExit("The Lens WebSocket requires an authentication token")
    sessions = Sessions(Path(os.environ["LENS_SESSIONS_DB"]), secret("LENS_SESSIONS_DB_KEY"))
    memory = MemoryClient(os.environ["LENS_MEMORY_URL"], secret("LENS_MEMORY_TOKEN"))
    llm = DeepSeekProvider(api_key=secret("LENS_LLM_API_KEY") or None)
    server = LensAgentServer(llm, token=token, sessions=sessions, memory=memory)
    log.info("lens agent 监听 %s:%s，模型 %s", host, port, server.llm.model)
    web.run_app(server.build_app(), host=host, port=port, print=None, access_log=None)


if __name__ == "__main__":
    main()
