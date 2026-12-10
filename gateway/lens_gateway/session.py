"""设备会话 = 一块屏（`device.HudDevice`）+ 一条语音链路（`voice.VoicePipeline`）。

每台配对设备一个常驻会话对象（跨 WS 重连存活，服务器持有全部状态，
重连后重放 current_frame 即恢复现场——红队 R1/R6）。

本文件只做**装配与路由**，没有业务逻辑。这样切开是为了让 MCP 表面能拿到
一个不带麦克风与 agent 包袱的写屏对象（`session.hud`），并由帧租约仲裁
"用户在说话" 与 "外部工具想写屏" 的冲突。分层与租约的理由见 `device/hud.py`。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Awaitable, Callable

from lens_agent.progress import HudProgress

from .asr import AsrEngine
from .config import Config
from .device import HudDevice, TelemetryStore, style_header
from .navigation import Navigation
from .providers import AgentProvider, agent_is_trusted
from .providers.lens import LensAgentError
from .voice import VoicePipeline

log = logging.getLogger(__name__)

SendFunc = Callable[[dict], Awaitable[None]]

__all__ = ["DeviceSession", "style_header"]


class DeviceSession:
    def __init__(self, device_id: str, cfg: Config, asr: AsrEngine, claw: AgentProvider):
        self.device_id = device_id
        self.cfg = cfg
        self.session_key = f"lens:{device_id}"
        self.hud = HudDevice(device_id, cfg)
        self.claw = claw
        # W6：溯源徽记**每帧现算**。绑一个探针比在若干时机点上各取样一次可靠得多 ——
        # 取样式写法必然留下时序窗口（冷启动、断线重连），而窗口里的那几帧
        # 正好是替身在答话却不打标的时候。理由写在 `HudDevice.agent_production`。
        self.hud.bind_agent_probe(lambda: agent_is_trusted(self.claw))
        self.telemetry = TelemetryStore(stale_seconds=cfg.composer.telemetry_stale_seconds)
        self.voice = VoicePipeline(self.hud, cfg, asr, claw, self.session_key,
                                   device_state=self._agent_device_state)

        # 连接归会话所有：HUD 只管画面，遥测命令这类非帧消息走这里
        self._send: SendFunc | None = None
        self._location_waiters: dict[str, asyncio.Future] = {}
        self._cmd_seq = 0
        #: 已下发但未回执的命令 id → 命令名。没有它就分不清一条 cmd_result
        #: 到底是谁的回执，未来加第二种命令时会把结果串到遥测里去。
        self._pending_cmds: dict[str, str] = {}
        self.jobs_changed = asyncio.Event()
        self._conversation_lock = asyncio.Lock()
        self.navigation_enabled = False
        self.navigation: Navigation | None = None
        self._navigation_resolve: asyncio.Task | None = None
        self._destinations: list[dict] = []
        self._destinations_at = 0.0
        self._destination_mode = "walk"
        if callable(getattr(claw, "navigation_compute", None)):
            self.navigation = Navigation(send=self._send_navigation, compute=claw.navigation_compute,
                                         tiles=claw.navigation_map)

    # ---------- 只读视图（服务器与控制面用） ----------

    @property
    def state(self) -> str:
        return self.hud.state

    @property
    def seq(self) -> int:
        return self.hud.seq

    @property
    def current_frame(self) -> dict:
        return self.hud.current_frame

    @property
    def last_active(self) -> float:
        return self.hud.last_active

    @property
    def supports_session_controls(self) -> bool:
        return callable(getattr(self.claw, "manage_device_sessions", None))

    def _agent_device_state(self) -> dict | None:
        state = self.telemetry.snapshot()
        if self.navigation_enabled:
            return {**(state or {}), "_navigation": True}
        return state

    def snapshot(self) -> dict:
        """只读快照。遥测**从未上报过就是 None**，调用方必须如实说"没有数据"。"""
        return {**self.hud.snapshot(),
                "telemetry": self.telemetry.snapshot(),
                "telemetry_diagnostics": self.telemetry.diagnostics()}

    # ---------- 连接绑定 ----------

    def attach(self, send: SendFunc) -> dict:
        """新 WS 绑定；返回 resume 帧。"""
        self._cancel_locations()
        self._send = send
        self._pending_cmds.clear()   # 旧连接的未回执命令永远不会回来了
        # W6 徽记不用在这里取样：探针已在 __init__ 绑好，每帧现算。
        return self.hud.attach(send)

    def detach(self) -> None:
        self._cancel_locations()
        self._send = None
        if self._navigation_resolve is not None:
            self._navigation_resolve.cancel()
            self._navigation_resolve = None
        self.hud.detach()
        self.voice.on_detach()
        if self.navigation_enabled and self.navigation and self.navigation.active:
            self.hud.show_navigation((self._nav_text("等待定位", "Waiting for location"), "", "Google Maps"))
            self.hud.emit_idle()

    # ---------- 下行命令（协议 v1.1） ----------

    async def request_telemetry(self) -> str | None:
        """向插件下发一次遥测拉取。返回命令 id；设备离线返回 None。

        注意拉取回来的值**不保证新鲜**：官方没说明 `getDeviceInfo()` 是否真的触发
        一次 BLE 读取，手机端很可能直接返回缓存。所以回执会以 `source="poll"` 入库，
        与设备主动上报的 `push` 区分开（理由见 `device/telemetry.py`）。
        """
        return await self._send_cmd("telemetry")

    def _cancel_locations(self):
        for waiter in self._location_waiters.values():
            if not waiter.done():
                waiter.set_result(None)
        self._location_waiters.clear()

    async def request_location(self):
        if self._send is None:
            return None
        self._cmd_seq += 1
        cid = f"c{self._cmd_seq}"
        future = asyncio.get_running_loop().create_future()
        self._location_waiters[cid] = future
        try:
            await self._send({"type": "cmd", "id": cid, "cmd": "location"})
            return await asyncio.wait_for(future, 3)
        except (TimeoutError, ConnectionError):
            return None
        finally:
            self._location_waiters.pop(cid, None)

    async def show_places(self, items):
        self._destinations = [
            {"place_id": item["id"], "label": item["name"], "address": item.get("address", "")}
            for item in items if item.get("id") and item.get("name")
        ]
        self._destinations_at = time.monotonic()
        self._destination_mode = "walk"
        if self._send:
            await self._send({"type": "places", "items": items})

    def _nav_text(self, zh: str, en: str) -> str:
        return en if self.cfg.composer.locale == "en" else zh

    async def _send_navigation(self, frame: dict) -> None:
        if self._send and self.navigation_enabled:
            await self._send(frame)
        if frame["type"] != "navigation_state":
            return
        status = frame["status"]
        if status == "stopped":
            self.hud.show_navigation(None)
            return
        labels = {
            "locating": self._nav_text("等待定位", "Waiting for location"),
            "routing": self._nav_text("正在计算路线", "Calculating route"),
            "rerouting": self._nav_text("正在重新规划", "Rerouting"),
            "waiting": self._nav_text("定位中断", "Location paused"),
            "arrived": self._nav_text("已到达", "Arrived"),
            "error": self._nav_text("暂无法导航", "Navigation unavailable"),
        }
        title = labels.get(status, self._nav_text("导航", "Navigation"))
        if status == "waiting" and frame.get("reason") in ("off_route", "reroute_failed"):
            title = self._nav_text("已偏离路线", "Off route")
        body = str(frame.get("label", ""))[:65]
        if status == "active":
            instruction = frame.get("instruction") or self._nav_text("继续前往目的地", "Continue to destination")
            body = f'{frame.get("distance_m", 0)} m\n{instruction}'
        foot = "Google Maps"
        if status == "active":
            foot = f'{frame.get("remaining_m", 0)} m · Google Maps'
        self.hud.show_navigation((title, body[:110], foot))
        if status in ("arrived", "error"):
            async def clear_terminal() -> None:
                await asyncio.sleep(5)
                if self.navigation and not self.navigation.active:
                    self.hud.show_navigation(None)

            if self.hud.state == "NAV":
                self.hud.start_timer(clear_terminal)
            else:
                self.hud.navigation_hint = None

    async def request_navigation(self, request: dict) -> dict:
        navigation = self.navigation
        if navigation is None or not self.navigation_enabled or self._send is None:
            return {"ok": False, "message": self._nav_text("当前设备不支持导航。", "Navigation is unavailable on this device.")}
        action = request.get("action")
        if action == "stop":
            if self._navigation_resolve is not None:
                self._navigation_resolve.cancel()
                self._navigation_resolve = None
            await navigation.stop()
            self.hud.show_navigation(None)
            return {"ok": True, "message": self._nav_text("导航已停止。", "Navigation stopped.")}
        query, choice, mode = request.get("destination"), request.get("choice"), request.get("mode")
        if mode is None:
            mode = self._destination_mode if choice is not None else "walk"
        if action != "start" or mode not in ("walk", "bicycle") or (query is None) == (choice is None):
            return {"ok": False, "message": self._nav_text("请指定一个目的地和出行方式。", "Choose a destination and travel mode.")}
        if choice is not None:
            if (type(choice) is not int or not 1 <= choice <= len(self._destinations)
                    or time.monotonic() - self._destinations_at > 600):
                return {"ok": False, "message": self._nav_text("请重新选择目的地。", "Choose a destination again.")}
            if self._navigation_resolve is not None:
                self._navigation_resolve.cancel()
                self._navigation_resolve = None
            item = self._destinations[choice - 1]
            await navigation.start({"place_id": item["place_id"]}, item["label"], mode)
        else:
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 250:
                return {"ok": False, "message": self._nav_text("请提供目的地名称。", "Provide a destination name.")}
            if self._navigation_resolve is not None:
                self._navigation_resolve.cancel()
            self._navigation_resolve = asyncio.create_task(self._resolve_destination(query.strip(), mode, self._send))
            return {"ok": True, "message": self._nav_text("正在查找目的地。", "Searching for the destination.")}
        return {"ok": True, "message": self._nav_text("正在准备路线，取得定位后开始。", "Preparing your route from the device location.")}

    async def _resolve_destination(self, query: str, mode: str, send: SendFunc) -> None:
        try:
            # Bias named destinations by this device's position when available.
            point = await self.request_location()
            items = await self.claw.navigation_resolve(query, point)
            if self._send is not send or not self.navigation_enabled or self.navigation is None:
                return
            self._destinations = items
            self._destinations_at = time.monotonic()
            self._destination_mode = mode
            if len(items) == 1:
                item = items[0]
                await self.navigation.start({"place_id": item["place_id"]}, item["label"], mode)
            elif items:
                await send({"type": "navigation_choices", "mode": mode,
                            "items": [{"label": item["label"], "address": item["address"]} for item in items]})
                lines = "\n".join(f'{i + 1}. {item["label"]}' for i, item in enumerate(items[:4]))
                if not self.navigation.active:
                    self.hud.show_navigation((self._nav_text("请选择目的地", "Choose destination"), lines, "Google Maps"))
            else:
                await send({"type": "navigation_notice",
                            "message": self._nav_text("找不到目的地。", "Destination not found.")})
        except (ConnectionError, TimeoutError, LensAgentError, ValueError):
            if self._send is send:
                await send({"type": "navigation_notice",
                            "message": self._nav_text("暂时无法查找目的地。", "Destination search is temporarily unavailable.")})
        finally:
            if self._navigation_resolve is asyncio.current_task():
                self._navigation_resolve = None

    async def _send_cmd(self, cmd: str) -> str | None:
        if self._send is None:
            return None
        self._cmd_seq += 1
        cid = f"c{self._cmd_seq}"
        self._pending_cmds[cid] = cmd
        try:
            await self._send({"type": "cmd", "cmd": cmd, "id": cid})
        except Exception:
            self._pending_cmds.pop(cid, None)
            log.debug("下发命令失败（客户端已断开）")
            return None
        return cid

    # ---------- 客户端消息入口 ----------

    async def restore_progress(self) -> None:
        fetch = getattr(self.claw, "session_progress", None)
        if fetch is None or self.hud.state != "S0" or self.claw.session_busy(self.session_key):
            return
        seq = self.hud.seq
        try:
            progress = await fetch(self.session_key)
        except Exception as exc:
            log.debug("HUD progress restore failed: %s", type(exc).__name__)
            return
        if progress is not None and seq == self.hud.seq and not self.claw.session_busy(self.session_key):
            self.hud.progress = progress
            self.hud.refresh_progress()

    async def watch_jobs(self, send: SendFunc) -> None:
        fetch = getattr(self.claw, "device_jobs", None)
        if fetch is None:
            return
        previous = None
        while self._send is send:
            self.jobs_changed.clear()
            try:
                result = await fetch(self.session_key, "summary")
                if self._send is not send:
                    return
                groups = result["groups"]
                if previous != groups:
                    self.hud.job_groups = groups
                    self.hud.refresh_progress()
                    await send({"type": "job_update", "groups": groups})
                    previous = groups
            except Exception:
                if self._send is send and (self.hud.job_groups or previous is not None):
                    self.hud.job_groups = {}
                    self.hud.refresh_progress()
                    await send({"type": "job_update", "groups": None})
                    previous = None
            try:
                await asyncio.wait_for(self.jobs_changed.wait(), 30 if previous is not None else 6)
            except TimeoutError:
                pass

    async def _job_request(self, msg: dict) -> None:
        send = self._send
        request_id = msg.get("requestId")
        if send is None or not isinstance(request_id, str) or not 0 < len(request_id) <= 40:
            return
        reply = {"type": "job_result", "requestId": request_id}
        action, jid, offset = msg.get("action"), msg.get("id", ""), msg.get("offset", 0)
        try:
            if (action not in ("list", "open", "artifact") or not isinstance(jid, str)
                    or len(jid) > 64 or type(offset) is not int or not 0 <= offset <= 32 * 1024**2):
                raise ValueError("Invalid job request")
            result = await self.claw.device_jobs(self.session_key, action, jid, offset)
            reply.update(ok=True, data=result)
        except (AttributeError, ValueError, LensAgentError, ConnectionError, TimeoutError):
            reply.update(ok=False)
        await send(reply)

    async def handle_text(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "ptt":
            action = msg.get("action")
            if action == "start":
                await self.voice.ptt_start()
            elif action == "stop":
                await self.voice.ptt_stop()
            elif action == "cancel":
                await self.voice.cancel_listening()
        elif mtype == "page":
            self.hud.page(1 if msg.get("dir") != "prev" else -1, source="glasses")
        elif mtype == "abort":
            await self.voice.abort()
        elif mtype == "reset":
            async with self._conversation_lock:
                await self.voice.abort(silent=True)
                self.voice.reset()
                if hasattr(self.claw, "reset_session"):
                    try:
                        result = self.claw.reset_session(self.session_key)
                        if inspect.isawaitable(result):
                            result = await result
                        if isinstance(result, HudProgress):
                            self.hud.progress = result
                    except Exception as exc:
                        log.warning("Session reset failed: %s", type(exc).__name__)
                self.hud.emit_idle(urgent=True)
        elif mtype == "navigation_request":
            result = await self.request_navigation(msg)
            if self._send and self.navigation_enabled:
                await self._send({"type": "navigation_notice", **result})
        elif self.navigation_enabled and self.navigation and mtype == "navigation_location":
            await self.navigation.location(msg.get("navigationId"), msg)
        elif self.navigation_enabled and self.navigation and mtype == "navigation_tracking_result":
            await self.navigation.tracking_result(msg.get("navigationId"), msg.get("ok") is True)
        elif mtype == "job_request":
            await self._job_request(msg)
        elif mtype == "session_request":
            await self._manage_conversations(msg)
        elif mtype == "telemetry":
            # 插件在 onDeviceStatusChanged 时主动上报 —— 这是唯一"新鲜"的来源
            if self.telemetry.update(msg.get("data"), "push"):
                self._note_battery(msg.get("data"))
        elif mtype == "cmd_result":
            self._on_cmd_result(msg)

    async def _manage_conversations(self, msg: dict) -> None:
        send, request_id = self._send, msg.get("requestId")
        if send is None or not isinstance(request_id, str) or not 0 < len(request_id) <= 40:
            return
        reply = {"type": "session_result", "requestId": request_id}
        action, cid, offset = msg.get("action"), msg.get("id", ""), msg.get("offset", 0)
        manage = getattr(self.claw, "manage_device_sessions", None)
        try:
            if (action not in ("list", "new", "resume", "end") or not isinstance(cid, str)
                    or len(cid) > 64 or type(offset) is not int or not 0 <= offset <= 1_000_000):
                raise LensAgentError("bad_params", "Invalid session request")
            if manage is None:
                raise LensAgentError("unsupported", "Session controls unavailable")
            async with self._conversation_lock:
                if action != "list" and self.voice.busy:
                    raise LensAgentError("busy", "Device has an active turn")
                result = await asyncio.wait_for(manage(self.session_key, action, cid, offset), timeout=7)
                if action != "list":
                    self.voice.reset()
                    self.hud.cancel_timer()
                    self.hud.paginator.reset()
                    self.hud.progress = HudProgress.from_wire(result.pop("progress", None))
                    self.hud.emit_idle(urgent=True)
                reply.update(ok=True, state=result)
        except LensAgentError as exc:
            reply.update(ok=False, error=exc.code)
        except Exception as exc:
            log.debug("Device session request failed: %s", type(exc).__name__)
            reply.update(ok=False, error="unavailable")
        await send(reply)

    def _note_battery(self, data: object) -> None:
        """把电量转告设备层。只有被遥测缓存**接受**的记录才会走到这里 ——
        戒指的 41% 不会变成眼镜的低电量告警。"""
        if not isinstance(data, dict):
            return
        level = data.get("batteryLevel")
        self.hud.note_battery(level if isinstance(level, int) else None,
                              data.get("isCharging") is True)

    def _on_cmd_result(self, msg: dict) -> None:
        cid = str(msg.get("id"))
        waiter = self._location_waiters.get(cid)
        if waiter is not None:
            if not waiter.done():
                waiter.set_result(msg.get("data") if msg.get("ok") is True else None)
            return
        cmd = self._pending_cmds.pop(cid, None)
        if cmd is None:
            log.debug("收到无主的 cmd_result，已忽略：%s", msg.get("id"))
            return
        if not msg.get("ok"):
            log.info("命令 %s 在插件侧失败：%s", cmd, msg.get("error"))
            return
        if cmd == "telemetry" and self.telemetry.update(msg.get("data"), "poll"):
            self._note_battery(msg.get("data"))

    async def handle_binary(self, data: bytes) -> None:
        await self.voice.feed_pcm(data)
