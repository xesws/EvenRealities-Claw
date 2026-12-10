"""Hermes Agent 网关适配器：HTTP + SSE（Hermes API Server `/v1/runs`）。

对接 NousResearch `hermes-agent` 内置的 `api_server`（默认 `http://127.0.0.1:8642`）：
- `GET /health` + `GET /v1/models`：探活、鉴权与 W6 模型溯源；
- `POST /v1/runs`：异步发起一轮对话，立即返回 `run_id`；
- `GET /v1/runs/{run_id}/events`：SSE 事件流（`message.delta` / `tool.started` /
  `approval.request` / `run.completed` / `run.failed` / `run.cancelled`）；
- `POST /v1/runs/{run_id}/stop`：真中断运行中的 Agent；
- `POST /v1/runs/{run_id}/approval`：眼镜端无交互审批弹窗，默认自动拒批防卡死。

与 `OpenClawClient` 一样，Hermes 是外部通用 Agent，网关负责首轮注入小屏输出风格
（`injects_style = True`），并显式丢弃 `reasoning.available` 防止思考过程上屏。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

import aiohttp

from ..config import HermesConfig
from .base import UNKNOWN_AGENT, AgentInfo, ChatCallback

log = logging.getLogger(__name__)

# 过滤流式/最终文本里可能混入的思考标签（Hermes 在工具边界或部分模型会把思考包在标签里透传）
_THINK_COMPLETE = re.compile(
    r"<(?:think|thought|reasoning_scratchpad)\b[^>]*>.*?</(?:think|thought|reasoning_scratchpad)>",
    re.IGNORECASE | re.DOTALL,
)
_THINK_OPEN = re.compile(
    r"<(?:think|thought|reasoning_scratchpad)\b[^>]*>.*\Z",
    re.IGNORECASE | re.DOTALL,
)
_THINK_PARTIAL_TAG = re.compile(
    r"<(?:/?(?:t(?:h(?:i(?:n(?:k)?)?|o(?:u(?:g(?:h(?:t)?)?)?)?)?)?|r(?:e(?:a(?:s(?:o(?:n(?:i(?:n(?:g(?:_(?:s(?:c(?:r(?:a(?:t(?:c(?:h(?:p(?:a(?:d)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?\Z",
    re.IGNORECASE,
)

_TOOL_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "web_search": "搜索中",
        "web_extract": "搜索中",
        "terminal": "查询中",
        "execute_code": "计算中",
        "memory": "查记忆",
        "session_search": "查记忆",
        "read_file": "查资料",
        "search_files": "查资料",
        "list_files": "查资料",
        "browser_navigate": "浏览中",
        "browser_snapshot": "浏览中",
        "default": "处理中",
    },
    "en": {
        "web_search": "Searching",
        "web_extract": "Searching",
        "terminal": "Checking",
        "execute_code": "Running",
        "memory": "Memory",
        "session_search": "Memory",
        "read_file": "Reading",
        "search_files": "Reading",
        "list_files": "Reading",
        "browser_navigate": "Browsing",
        "browser_snapshot": "Browsing",
        "default": "Working",
    },
}


def strip_thinking(text: str, *, streaming: bool = False) -> str:
    """剔除思考标签块；流式态同时遮住尚未闭合的思考段，避免思考过程闪上眼镜。"""
    cleaned = _THINK_COMPLETE.sub("", text)
    if streaming:
        cleaned = _THINK_OPEN.sub("", cleaned)
        cleaned = _THINK_PARTIAL_TAG.sub("", cleaned)
    else:
        cleaned = _THINK_OPEN.sub("", cleaned)
    return cleaned.lstrip("\r\n")


def _tool_label(tool_name: str, locale: str) -> str:
    table = _TOOL_LABELS.get(locale, _TOOL_LABELS["zh"])
    key = tool_name.strip().lower()
    if key in table:
        return table[key]
    if key.startswith("browser"):
        return table["browser_navigate"]
    return table["default"]


@dataclass
class _Run:
    run_id: str
    session_key: str
    user_message: str
    callback: ChatCallback
    accumulated: str = ""
    last_emitted: str = ""
    done: asyncio.Event = field(default_factory=asyncio.Event)
    zombie: bool = False
    task: asyncio.Task | None = None


class HermesClient:
    """对接 Hermes API Server (`/v1/runs` + SSE) 的 `AgentProvider` 实现。"""

    injects_style = True

    def __init__(self, cfg: HermesConfig, *, locale: str = "zh"):
        self.cfg = cfg
        self._locale = locale if locale in _TOOL_LABELS else "zh"
        self._base_url = cfg.url.rstrip("/")
        self._http: aiohttp.ClientSession | None = None
        self._connect_lock = asyncio.Lock()
        self.connected = asyncio.Event()
        self._info: AgentInfo = UNKNOWN_AGENT
        self._runs: dict[str, _Run] = {}
        self._session_runs: dict[str, str] = {}
        self._history: dict[str, list[dict[str, str]]] = {}

    def info(self) -> AgentInfo:
        return self._info

    def _session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    def _headers(self, session_key: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        key = self.cfg.read_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if session_key:
            headers["X-Hermes-Session-Key"] = session_key
        return headers

    # ---------------- 连接与溯源 ----------------

    async def ensure_connected(self) -> None:
        async with self._connect_lock:
            if self.connected.is_set() and self._http is not None and not self._http.closed:
                return
            await self._probe()

    async def _probe(self) -> None:
        http = self._session()
        timeout = aiohttp.ClientTimeout(total=self.cfg.connect_timeout)
        try:
            async with http.get(f"{self._base_url}/health", timeout=timeout) as resp:
                if resp.status != 200:
                    raise ConnectionError(f"Hermes /health 返回 {resp.status}")
                health = await resp.json()
                if not isinstance(health, dict) or health.get("status") != "ok":
                    raise ConnectionError(f"Hermes /health 状态异常：{health!r}")

            async with http.get(f"{self._base_url}/v1/models",
                                headers=self._headers(), timeout=timeout) as resp:
                if resp.status == 401:
                    raise PermissionError("Hermes API Server 鉴权失败（检查 HERMES_API_KEY / api_key_file）")
                if resp.status != 200:
                    raise ConnectionError(f"Hermes /v1/models 返回 {resp.status}")
                models_doc = await resp.json()
        except BaseException:
            self.connected.clear()
            self._info = UNKNOWN_AGENT
            raise

        model_id = self.cfg.model
        if not model_id and isinstance(models_doc, dict):
            data = models_doc.get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                model_id = str(data[0].get("id") or "")

        platform = str(health.get("platform") or "hermes-agent")
        production = not bool(health.get("fixture"))
        self._info = AgentInfo(
            backend="hermes",
            name=self.cfg.agent_name,
            version=str(health.get("version") or ""),
            model=model_id,
            endpoint=self._base_url,
            production=production,
            note=f"{platform} ({model_id})" if model_id else platform,
        )
        self.connected.set()
        log.info("hermes connected: url=%s model=%s production=%s",
                 self._base_url, model_id, production)

    async def close(self) -> None:
        self.connected.clear()
        self._info = UNKNOWN_AGENT
        runs = list(self._runs.values())
        self._runs.clear()
        self._session_runs.clear()
        for run in runs:
            run.zombie = True
            run.done.set()
            if run.task is not None and not run.task.done():
                run.task.cancel()
        for run in runs:
            if run.task is not None:
                try:
                    await run.task
                except BaseException:
                    pass
        if self._http is not None:
            await self._http.close()
            self._http = None

    # ---------------- 会话与发送 ----------------

    def session_busy(self, session_key: str) -> bool:
        return session_key in self._session_runs

    def reset_session(self, session_key: str) -> None:
        self._history.pop(session_key, None)

    def _finish(self, run: _Run) -> None:
        self._runs.pop(run.run_id, None)
        if self._session_runs.get(run.session_key) == run.run_id:
            del self._session_runs[run.session_key]
        run.done.set()

    def _record_turn(self, session_key: str, user_msg: str, assistant_msg: str) -> None:
        if self.cfg.max_history_turns <= 0:
            return
        hist = self._history.setdefault(session_key, [])
        hist.append({"role": "user", "content": user_msg})
        hist.append({"role": "assistant", "content": assistant_msg})
        limit = self.cfg.max_history_turns * 2
        if len(hist) > limit:
            del hist[:-limit]

    async def chat_send(self, session_key: str, message: str, callback: ChatCallback,
                        timeout_ms: int = 180_000, device_state: dict | None = None) -> str:
        await self.ensure_connected()
        http = self._session()

        payload: dict[str, object] = {
            "input": message,
            "session_id": session_key,
        }
        history = self._history.get(session_key)
        if history:
            payload["conversation_history"] = [dict(m) for m in history]
        if self.cfg.model:
            payload["model"] = self.cfg.model

        timeout = aiohttp.ClientTimeout(total=self.cfg.connect_timeout)
        try:
            async with http.post(
                f"{self._base_url}/v1/runs",
                json=payload,
                headers=self._headers(session_key),
                timeout=timeout,
            ) as resp:
                if resp.status == 401:
                    self.connected.clear()
                    self._info = UNKNOWN_AGENT
                    raise PermissionError("Hermes API Server 鉴权失败")
                if resp.status not in (200, 202):
                    body = await resp.text()
                    raise ConnectionError(f"Hermes POST /v1/runs 返回 {resp.status}: {body[:200]}")
                data = await resp.json()
        except aiohttp.ClientError:
            self.connected.clear()
            self._info = UNKNOWN_AGENT
            raise

        run_id = str(data.get("run_id") or "")
        if not run_id:
            raise ConnectionError(f"Hermes /v1/runs 未返回 run_id：{data!r}")

        run = _Run(
            run_id=run_id,
            session_key=session_key,
            user_message=message,
            callback=callback,
        )
        self._runs[run_id] = run
        self._session_runs[session_key] = run_id

        eff_timeout = max(timeout_ms / 1000.0, self.cfg.request_timeout) if timeout_ms > 0 else self.cfg.request_timeout
        run.task = asyncio.create_task(self._consume_events(run, eff_timeout))
        return run_id

    async def abort(self, session_key: str) -> None:
        run_id = self._session_runs.get(session_key)
        if not run_id:
            return
        run = self._runs.get(run_id)
        if run is not None:
            run.zombie = True
            self._finish(run)
            if run.task is not None and not run.task.done():
                run.task.cancel()
        try:
            http = self._session()
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with http.post(
                f"{self._base_url}/v1/runs/{run_id}/stop",
                headers=self._headers(session_key),
                timeout=timeout,
            ) as resp:
                await resp.read()
        except Exception:
            log.warning("hermes stop run %s failed (run may have already ended)", run_id)

    # ---------------- SSE 消费 ----------------

    async def _deny_approval(self, run: _Run) -> None:
        try:
            http = self._session()
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with http.post(
                f"{self._base_url}/v1/runs/{run.run_id}/approval",
                json={"choice": "deny"},
                headers=self._headers(run.session_key),
                timeout=timeout,
            ) as resp:
                await resp.read()
        except Exception:
            log.warning("hermes auto-deny approval failed for run %s", run.run_id)

    async def _poll_terminal_status(self, run: _Run) -> dict | None:
        try:
            http = self._session()
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with http.get(
                f"{self._base_url}/v1/runs/{run.run_id}",
                headers=self._headers(run.session_key),
                timeout=timeout,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict):
                        return data
        except Exception:
            pass
        return None

    async def _consume_events(self, run: _Run, timeout_s: float) -> None:
        http = self._session()
        timeout = aiohttp.ClientTimeout(total=timeout_s, sock_read=None)
        terminal = False
        try:
            async with http.get(
                f"{self._base_url}/v1/runs/{run.run_id}/events",
                headers=self._headers(run.session_key),
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    if not run.zombie:
                        await run.callback("error", f"Hermes 事件流异常（{resp.status}）", body[:80])
                    terminal = True
                    return

                buf = bytearray()
                async for chunk in resp.content.iter_any():
                    if run.zombie:
                        return
                    buf.extend(chunk)
                    while True:
                        nl = buf.find(b"\n")
                        if nl < 0:
                            break
                        raw_line = bytes(buf[:nl]).rstrip(b"\r")
                        del buf[:nl + 1]
                        if not raw_line or raw_line.startswith(b":"):
                            continue
                        if not raw_line.startswith(b"data:"):
                            continue
                        data_str = raw_line[5:].strip().decode("utf-8", errors="replace")
                        if not data_str:
                            continue
                        try:
                            event = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        terminal = await self._handle_event(run, event)
                        if terminal or run.zombie:
                            return

                if not terminal and not run.zombie:
                    status_doc = await self._poll_terminal_status(run)
                    st = status_doc.get("status") if status_doc else None
                    if st == "completed":
                        raw_final = str(status_doc.get("output") or run.accumulated)
                        final_text = strip_thinking(raw_final, streaming=False)
                        self._record_turn(run.session_key, run.user_message, final_text)
                        await run.callback("final", final_text, "")
                    elif st == "cancelled":
                        pass
                    elif st == "failed":
                        await run.callback("error", str(status_doc.get("error") or "Hermes 执行失败"), "")
                    else:
                        await run.callback("error", "Hermes 事件流意外中断", "")
        except asyncio.CancelledError:
            return
        except asyncio.TimeoutError:
            if not run.zombie:
                await run.callback("error", "Hermes 响应超时", "")
        except Exception as exc:
            if not run.zombie:
                log.exception("hermes SSE stream error for run %s", run.run_id)
                self.connected.clear()
                self._info = UNKNOWN_AGENT
                await run.callback("error", str(exc) or "Hermes 连接中断", "")
        finally:
            self._finish(run)

    async def _handle_event(self, run: _Run, event: dict) -> bool:
        """处理单条 SSE 事件。返回 True 表示该 run 已终结。"""
        if run.zombie:
            return True
        etype = event.get("event")
        if etype == "message.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                run.accumulated += delta
                visible = strip_thinking(run.accumulated, streaming=True)
                if visible and visible != run.last_emitted:
                    run.last_emitted = visible
                    await run.callback("partial", visible, "")
            return False
        if etype == "tool.started":
            tool_name = str(event.get("tool") or "tool")
            preview = str(event.get("preview") or "") if self.cfg.show_tool_preview else ""
            run.accumulated = ""
            run.last_emitted = ""
            await run.callback("tool", _tool_label(tool_name, self._locale), preview)
            return False
        if etype == "approval.request":
            if self.cfg.auto_deny_approvals:
                await self._deny_approval(run)
            return False
        if etype in ("tool.completed", "reasoning.available", "approval.responded"):
            return False
        if etype == "run.completed":
            output = event.get("output")
            raw_final = output if isinstance(output, str) and output else run.accumulated
            final_text = strip_thinking(raw_final, streaming=False)
            self._record_turn(run.session_key, run.user_message, final_text)
            await run.callback("final", final_text, "")
            return True
        if etype == "run.failed":
            err = str(event.get("error") or "Hermes 执行失败")
            await run.callback("error", err, "")
            return True
        if etype == "run.cancelled":
            return True
        return False
