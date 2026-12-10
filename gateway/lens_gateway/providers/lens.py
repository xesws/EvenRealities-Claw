"""自研 Lens Agent 的网关侧客户端（Lens Agent Protocol v1）。

与 OpenClaw v3 同构（`req` / `res` / `event` 三种帧），但去掉了我们用不上的
`role` / `scopes` / `operator`，并**加了三样 v3 没有、眼镜真正需要的东西**：

1. `state: "tool"` 事件 —— HUD 的 S5 工具态在 v3 下是死的（适配器根本收不到
   工具事件），眼镜上只能干等在「思考 12s」。有了它就能显示「答 ◆ 查时间」。
2. `budgetMs` —— 单轮延迟预算。眼镜场景下"慢"等于"坏"，超预算要降级收尾
   而不是无限等下去。
3. 握手回 `agent` / `model` —— W6 溯源，让 `/healthz` 能自证接的是哪个模型。

Personal Agent 部署通过本地 WS bearer token 认证。
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import deque
from dataclasses import dataclass, field

from typing import Awaitable, Callable

import aiohttp

from lens_agent.progress import HudProgress

from ..config import AgentConfig
from .base import UNKNOWN_AGENT, AgentInfo, ChatCallback

log = logging.getLogger(__name__)

PROTOCOL = 1


@dataclass
class _Run:
    run_id: str
    session_key: str
    callback: ChatCallback
    accumulated: str = ""
    done: asyncio.Event = field(default_factory=asyncio.Event)
    zombie: bool = False
    location_task: asyncio.Task | None = None
    navigation_task: asyncio.Task | None = None


class LensAgentError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class LensAgentClient:
    """说 Lens Agent Protocol v1 的客户端。结构刻意与 `OpenClawClient` 保持一致。"""

    #: 自研 agent 的 system prompt 自带小屏契约，网关不再越权注入（AGENT-LAYER §4.1）
    injects_style = False

    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._http: aiohttp.ClientSession | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._runs: dict[str, _Run] = {}
        self._session_runs: dict[str, str] = {}
        self._retired_runs: deque[str] = deque(maxlen=128)
        self._connect_lock = asyncio.Lock()
        self._reader_task: asyncio.Task | None = None
        self.connected = asyncio.Event()
        self._info: AgentInfo = UNKNOWN_AGENT
        self._supports_sessions = False
        self._supports_device_sessions = False
        self.on_jobs_changed: Callable[[str], None] | None = None
        self.on_location: Callable[[str], Awaitable[dict | None]] | None = None
        self.on_places: Callable[[str, list], Awaitable[None]] | None = None
        self.on_navigation: Callable[[str, dict], Awaitable[dict]] | None = None
        self.supports_navigation = False
        self._supports_jobs = False
        self._supports_hud = False
        #: sessionKey → 已发出 chat.send 但还没拿到 runId 的 run（见 chat_send）
        self._pending_runs: dict[str, _Run] = {}
        #: (sessionKey, text) → 把一条到点的提醒送上屏。由 server 注入。
        #: 提醒到点时那一轮早就结束了，所以没有 runId 可以挂靠。
        self.on_notify: "Callable[[str, str], Awaitable[None]] | None" = None
        self.on_progress: Callable[[str, HudProgress, str], None] | None = None

    def info(self) -> AgentInfo:
        return self._info

    # ---------------- 连接管理 ----------------

    async def ensure_connected(self) -> None:
        async with self._connect_lock:
            if self._ws is not None and not self._ws.closed:
                return
            await self._connect()

    async def _connect(self) -> None:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        token = self.cfg.read_token()
        headers = {"Authorization": f"Bearer {token}"} if token else None
        self._ws = await self._http.ws_connect(self.cfg.url, heartbeat=20, headers=headers)
        self._reader_task = asyncio.create_task(self._reader())
        try:
            hello = await self._request("connect", {
                "protocol": PROTOCOL,
                "client": "lens-gateway/0.7.0",
            }, timeout=self.cfg.connect_timeout)
        except BaseException:
            # `BaseException` 而不是 `Exception`：外部取消（`asyncio.wait_for`、
            # 用户按打断）走的是 `CancelledError`，它不是 `Exception` 的子类，
            # 用 `except Exception` 会**正好漏掉最常见的那种失败**。
            # 握手失败必须把 socket 收干净。否则 `_ws` 留在"未关闭"状态，
            # `ensure_connected()` 的短路判据（ws 非空且未关闭）会认为已经连上了，
            # 于是**再也不会重连** —— 表现是 agent 起来了网关也永远连不上，
            # 而 W6 溯源永久停在 unknown（对端身份未知 ⇒ 不打「?」⇒ 替身也不告状）。
            await self._teardown()
            raise
        self._supports_sessions = hello.get("sessions") is True
        self._supports_device_sessions = hello.get("deviceSessions") is True
        self._supports_jobs = hello.get("backgroundJobs") is True
        self._supports_hud = hello.get("hudProgress") is True
        self.supports_navigation = hello.get("navigation") is True
        self._info = AgentInfo(
            backend="lens",
            name=str(hello.get("agent") or self.cfg.agent_name),
            version=str(hello.get("version") or ""),
            model=str(hello.get("model") or ""),
            endpoint=self.cfg.url,
            production=bool(hello.get("production", False)),
            note=str(hello.get("note") or ""),
        )
        log.info("lens agent connected: model=%s production=%s",
                 self._info.model, self._info.production)
        self.connected.set()

    async def _teardown(self) -> None:
        """收掉当前连接的 socket 与 reader，让 ensure_connected 下次真的重连。"""
        self.connected.clear()
        self._info = UNKNOWN_AGENT
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self._ws is not None:
            await self._ws.close()
        if self._http is not None:
            await self._http.close()

    async def _reader(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    frame = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                ftype = frame.get("type")
                if ftype == "res":
                    fut = self._pending.pop(frame.get("id", ""), None)
                    if fut and not fut.done():
                        if frame.get("ok", False):
                            fut.set_result(frame.get("payload") or {})
                        else:
                            err = frame.get("error") or {}
                            fut.set_exception(LensAgentError(err.get("code") or "internal",
                                                             err.get("message") or "lens agent error"))
                elif ftype == "event":
                    await self._on_event(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lens agent reader died")
        finally:
            self.connected.clear()
            self._info = UNKNOWN_AGENT
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("lens agent connection lost"))
            self._pending.clear()
            # ★ 必须连 `_runs` / `_session_runs` 一起清掉，不能只 set(done)。
            # 漏掉这一步的后果是**这台设备被永久锁死**：`session_busy()` 只看
            # `_session_runs` 里有没有这个 key，一次 agent 掉线之后，
            # 用户此后说的每一句话都会被「上一条还在跑，点打断后再说」挡回去，
            # 而"打断"走的 `abort()` 又依赖同一张表，救不回来 —— 只能重启网关。
            for run in list(self._runs.values()):
                if not run.done.is_set():
                    asyncio.ensure_future(run.callback("error", "与 agent 断开", ""))
                    run.done.set()
                self._finish(run)
            self._runs.clear()
            self._session_runs.clear()
            # 还没拿到 runId 的占位 run 同样要通知并清掉 —— 它们卡在 `chat_send`
            # 的 await 上，而那个 await 的 future 刚刚被置了异常。
            for run in list(self._pending_runs.values()):
                if not run.done.is_set():
                    asyncio.ensure_future(run.callback("error", "与 agent 断开", ""))
                    run.done.set()
            self._pending_runs.clear()

    async def _request(self, method: str, params: dict, timeout: float = 30) -> dict:
        assert self._ws is not None
        req_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._ws.send_str(json.dumps(
                {"type": "req", "id": req_id, "method": method, "params": params},
                ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout)
        finally:
            # 超时/取消/发送失败都要把坑填上。否则每一次超时都留下一个永不回收的
            # future，`_pending` 无界增长 —— 一个长时间运行的网关会慢慢漏内存，
            # 而且断线时的"把未决请求全部置异常"会越跑越久。
            self._pending.pop(req_id, None)

    # ---------------- 事件分发 ----------------

    @staticmethod
    def _extract_text(message: dict) -> str:
        parts = []
        for item in message.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "".join(parts)

    async def _on_event(self, frame: dict) -> None:
        if frame.get("event") == "jobs.changed":
            if self.on_jobs_changed:
                self.on_jobs_changed(str((frame.get("payload") or {}).get("sessionKey", "")))
            return
        if frame.get("event") == "notify":
            payload = frame.get("payload") or {}
            key, text = str(payload.get("sessionKey") or ""), str(payload.get("text") or "")
            if self.on_notify and key and text:
                await self.on_notify(key, text)
            return
        if frame.get("event") != "chat":
            return
        payload = frame.get("payload") or {}
        run_id = str(payload.get("runId", ""))
        if not run_id:
            return
        session_key = payload.get("sessionKey")
        run = self._runs.get(run_id)
        if run is None and self._pending_runs and run_id not in self._retired_runs:
            # The reader may see an event before chat_send resumes from its ACK.
            # Only an unambiguous legacy event can omit the device key.
            if isinstance(session_key, str):
                run = self._pending_runs.pop(session_key, None)
            elif session_key is None and len(self._pending_runs) == 1:
                _, run = self._pending_runs.popitem()
            if run is not None:
                run.run_id = run_id
                self._runs[run_id] = run
                self._session_runs[run.session_key] = run_id
        if run is None or run.zombie or (session_key is not None and session_key != run.session_key):
            return
        state = payload.get("state")
        if state == "location_request":
            rid = payload.get("requestId")
            if isinstance(rid, str) and self._ws is not None:
                if run.location_task is not None:
                    run.location_task.cancel()
                run.location_task = asyncio.create_task(self._reply_location(self._ws, run, rid))
        elif state == "navigation_request":
            rid = payload.get("requestId")
            request = payload.get("request")
            if isinstance(rid, str) and isinstance(request, dict) and self._ws is not None:
                if run.navigation_task is not None:
                    run.navigation_task.cancel()
                run.navigation_task = asyncio.create_task(self._reply_navigation(self._ws, run, rid, request))
        elif state == "places" and self.on_places:
            await self.on_places(run.session_key, payload.get("items") or [])
        elif state == "progress":
            progress = HudProgress.from_wire(payload.get("progress"))
            if self.on_progress and progress is not None:
                self.on_progress(run.session_key, progress, str(payload.get("phase") or ""))
        elif state == "delta":
            text = self._extract_text(payload.get("message") or {})
            if not text:
                return
            # ★ 这里**不能**照抄 openclaw.py 那套「增量块 / 累计全文」的启发式。
            #
            # Lens Agent Protocol v1 是我们自己定的：`delta.text` 恒为**当前应显示的
            # 完整正文**（见 lens_agent/loop.py 的 sink）。两端都归我们，不需要猜。
            #
            # 猜的代价实测过：模型在发 tool_calls 之前会先流一段散文（M6 实测事实 4），
            # 工具跑完后 agent 会把正文清零重新组织 —— 新文本自然不以旧文本开头，
            # 启发式就落到 `+=` 分支，于是每来一个 delta 就把当前全文再拼一遍：
            #   「让我查一下时间」+「现」+「现在」+「现在是」… → 二次方级重复的乱码。
            # 「现在几点」这种最普通的问题就会触发。
            run.accumulated = text
            await run.callback("partial", run.accumulated, "")
        elif state == "tool":
            tool = payload.get("tool") or {}
            if tool.get("phase") == "start":
                # HUD S5：工具名给屏幕，正文保持上一问不动（extra 由 pipeline 决定）
                if tool.get("name") == "places_nearby" and self.on_places:
                    await self.on_places(run.session_key, [])
                await run.callback("tool", str(tool.get("label") or tool.get("name") or "工具"), "")
        elif state == "final":
            text = self._extract_text(payload.get("message") or {}) or run.accumulated
            run.accumulated = text
            await run.callback("final", text, "")
            run.done.set()
            self._finish(run)
        elif state == "error":
            await run.callback("error", payload.get("errorMessage") or "agent 出错", "")
            run.done.set()
            self._finish(run)

    async def _reply_location(self, socket, run, rid):
        try:
            point = await self.on_location(run.session_key) if self.on_location else None
            if self._ws is socket and not socket.closed and not run.zombie:
                await socket.send_json({"type": "req", "id": rid, "method": "device.location_result",
                                        "params": {"requestId": rid, "location": point}})
        except (ConnectionError, TimeoutError, aiohttp.ClientError):
            log.debug("Phone location request expired")

    async def _reply_navigation(self, socket, run: _Run, rid: str, request: dict) -> None:
        try:
            if self.on_navigation is None:
                return
            result = await self.on_navigation(run.session_key, request)
            if self._ws is socket and not socket.closed and not run.zombie:
                await socket.send_json({"type": "req", "id": rid, "method": "device.navigation_result",
                                        "params": {"requestId": rid, **result}})
        except (ConnectionError, TimeoutError, aiohttp.ClientError):
            log.debug("Navigation request expired")

    def _finish(self, run: _Run) -> None:
        if run.navigation_task:
            run.navigation_task.cancel()
        if run.location_task:
            run.location_task.cancel()
        self._runs.pop(run.run_id, None)
        self._retired_runs.append(run.run_id)
        if self._session_runs.get(run.session_key) == run.run_id:
            del self._session_runs[run.session_key]

    # ---------------- 对外 API ----------------

    def session_busy(self, session_key: str) -> bool:
        return session_key in self._session_runs or session_key in self._pending_runs

    async def chat_send(self, session_key: str, message: str, callback: ChatCallback,
                        timeout_ms: int = 180_000, device_state: dict | None = None) -> str:
        """发起一轮。返回 runId。

        **登记必须先于 await。** agent 那头是「先回 res 再开跑」，而我们这头
        `_reader` 是一个连续的循环：它 resolve 掉 res 的 future 之后**不会停下来等**
        本协程恢复，而是接着读下一帧。于是首批 delta 完全可能在 `chat_send` 拿到
        runId 之前就到达 —— `_on_event` 查不到这个 run，把它们**静默丢弃**，
        屏幕就卡在「思考 0s」直到 final 才跳一下。
        所以先按 sessionKey 占位登记，拿到真 runId 后再改挂。
        """
        await self.ensure_connected()
        device_state = dict(device_state or {})
        navigation = device_state.pop("_navigation", False)
        run = _Run(run_id="", session_key=session_key, callback=callback)
        self._pending_runs[session_key] = run
        try:
            # `deviceState` 是协议 v1 之上的**可选**字段（未知字段两端都忽略，
            # 加法安全）。带它的理由：眼镜的电量/佩戴状态本来就在网关的遥测缓存里，
            # 而 agent 完全看不见 —— 实测问它「我眼镜还有多少电」，它编了个 82%。
            # 与其为此新开一条 agent→网关的反向 RPC，不如把这一轮真的需要的
            # 那点状态随请求一起送过去：没有新连接、没有新方向、没有轮询。
            res = await self._request("chat.send", {
                "sessionKey": session_key,
                "message": message,
                "budgetMs": self.cfg.budget_ms,
                "phoneLocation": self.on_location is not None,
                "navigation": navigation and self.supports_navigation,
                **({"deviceState": device_state} if device_state else {}),
            })
        except Exception:
            self._pending_runs.pop(session_key, None)
            raise
        run_id = res.get("runId") or uuid.uuid4().hex
        self._pending_runs.pop(session_key, None)
        # ★ 登记前的最后一道检查：`_request` 成功返回**不等于**连接还活着。
        # `_reader` 在 resolve 掉 res 的 future 之后不会停下来等本协程恢复，
        # 它接着读下一帧 —— 那一帧完全可能是 close。于是 finally 先跑完
        # （那时 run 还没进表，清了个空），本协程才恢复并把 run 登记到一条
        # **已经死掉的连接**上：回调永远等不到事件，`session_busy()` 永久为 True，
        # 眼镜锁死。这条竞态被 `_drops_after_run` 的用例稳定复现。
        if not self.connected.is_set():
            # 这句只进日志，不上屏 —— 展示端（voice/pipeline.py）只放用户能据此行动的
            # 那一行本地化文案，异常细节留给日志。否则任何一个我们自己抛的中文异常
            # 都会绕过 locale 直接出现在眼镜上。
            raise ConnectionError("与 agent 的连接在这一轮发送过程中断开")
        run.run_id = run_id
        if not run.done.is_set():
            self._runs[run_id] = run
            self._session_runs[session_key] = run_id
        elif run.zombie:
            self._retired_runs.append(run_id)
        return run_id

    async def navigation_compute(self, origin: dict, destination: dict, mode: str) -> dict:
        await self.ensure_connected()
        return await self._request("navigation.compute", {"origin": origin, "destination": destination,
                                                         "mode": mode}, timeout=8)

    async def navigation_map(self, origin: dict, zoom: int) -> dict:
        await self.ensure_connected()
        return await self._request("navigation.map", {"origin": origin, "zoom": zoom}, timeout=9)

    async def navigation_resolve(self, query: str, origin: dict | None = None) -> list[dict]:
        await self.ensure_connected()
        result = await self._request("navigation.resolve", {"query": query, "origin": origin}, timeout=4)
        return result["items"]

    async def session_progress(self, session_key: str) -> HudProgress | None:
        if not self._supports_hud or not self.connected.is_set():
            return None
        result = await self._request("session.hud", {"sessionKey": session_key}, timeout=2)
        return HudProgress.from_wire(result.get("progress"))

    async def device_jobs(self, device: str, action: str, jid: str = "", offset: int = 0) -> dict:
        await self.ensure_connected()
        if not self._supports_jobs:
            raise LensAgentError("unsupported", "Background jobs unavailable")
        return await self._request("job.device", {"sessionKey": device, "action": action,
                                                  "id": jid, "offset": offset}, timeout=4)

    async def manage_device_sessions(self, session_key: str, action: str, cid: str, offset: int) -> dict:
        await self.ensure_connected()
        if not self._supports_device_sessions:
            raise LensAgentError("unsupported", "Device conversation controls unavailable")
        return await self._request("session.device", {"sessionKey": session_key, "action": action,
                                                      "id": cid, "offset": offset}, timeout=4)

    async def reset_session(self, session_key: str) -> HudProgress | None:
        await self.ensure_connected()
        if self._supports_sessions:
            result = await self._request("session.new", {"sessionKey": session_key}, timeout=4)
            return HudProgress.from_wire(result.get("progress"))
        return None

    async def abort(self, session_key: str) -> None:
        pending = self._pending_runs.pop(session_key, None)
        if pending is not None:
            pending.zombie = True
            pending.done.set()
        run_id = self._session_runs.get(session_key)
        if run_id and run_id in self._runs:
            self._runs[run_id].zombie = True   # 僵尸标记：迟到事件全部丢弃
            self._finish(self._runs[run_id])
        try:
            await self._request("chat.abort", {"sessionKey": session_key}, timeout=5)
        except Exception:
            log.warning("chat.abort failed (run may have already ended)")
