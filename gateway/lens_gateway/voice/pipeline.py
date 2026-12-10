"""语音链路：PTT → PCM → ASR → 确认窗口 → agent → 流式上屏。

这一层不直接构造帧，只调用 `HudDevice` 的写屏方法 —— 屏幕归设备层管，
它自己只负责"什么时候该显示什么"。这样 MCP 表面能与语音链路共用同一块屏，
并由设备层的租约仲裁两者。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from lens_agent.progress import HudProgress

from ..asr import AsrEngine, StablePrefixTracker
from ..config import Config
from ..device import HudDevice, style_header
from ..formatting import tail_window
from ..providers.base import AgentProvider

log = logging.getLogger(__name__)


def fmt_secs(s: float) -> str:
    s = int(s)
    return f"{s // 60}:{s % 60:02d}"


class VoicePipeline:
    def __init__(self, hud: HudDevice, cfg: Config, asr: AsrEngine, claw: AgentProvider,
                 session_key: str, device_state: Callable[[], dict | None] | None = None):
        self.hud = hud
        self.cfg = cfg
        self.asr = asr
        self.claw = claw
        self.session_key = session_key
        #: 取这一刻的眼镜遥测快照（电量/佩戴/连接）。**注入而不是自己去拿**：
        #: 语音链路不该知道遥测存在哪儿，它只需要在发问时能问一句「现在什么状态」。
        #: 没注入就是 None —— 单测和 openclaw provider 都走这一路。
        self._device_state = device_state or (lambda: None)

        self._pcm = bytearray()
        self._listen_started = 0.0
        self._last_audio = 0.0
        #: 本轮聆听是否已经收到过音频。看门狗的判据取决于它：还没开始 ⇒ 是启麦慢，
        #: 已经在流 ⇒ 是链路断。两者的合理等待时间差好几倍，混在一起必然错判一边。
        self._audio_started = False
        self._tracker = StablePrefixTracker()
        self._stream = None
        self._listen_gen = 0
        self._partial_body = ""
        self._mic_warned = False
        self._listen_tick_task: asyncio.Task | None = None
        self._partial_task: asyncio.Task | None = None
        self._confirm_task: asyncio.Task | None = None

        self._style_sent = False
        self._last_question = ""

    # ---------------------------------------------------------------- 生命周期

    @property
    def listening(self) -> bool:
        return self.hud.listening

    @property
    def busy(self) -> bool:
        confirming = self._confirm_task is not None and not self._confirm_task.done()
        return self.listening or confirming or self.claw.session_busy(self.session_key)

    def on_detach(self) -> None:
        """WS 断开：正在录音就取消（PCM 已经不会再来了）。"""
        if self.listening:
            asyncio.ensure_future(self.cancel_listening())

    def reset(self) -> None:
        """`reset` 消息：回到干净状态。

        修 S5b：`_style_sent` 以前**从不复位** —— agent 会话被重置之后，
        小屏风格指令再也不会重新注入，模型会按默认习惯输出长文与 markdown。
        """
        self._style_sent = False
        self._last_question = ""

    def _stop_listen_tasks(self) -> None:
        for attr in ("_listen_tick_task", "_partial_task"):
            task = getattr(self, attr)
            if task and not task.done():
                task.cancel()
            setattr(self, attr, None)

    # ---------------------------------------------------------------- 音频入口

    async def feed_pcm(self, data: bytes) -> None:
        if not self.listening:
            return
        self._pcm.extend(data)
        self._last_audio = time.monotonic()
        self._audio_started = True
        if self._stream is not None:
            self._stream.feed(data)
        max_bytes = int(self.cfg.asr.max_utterance_seconds * 16000) * 2
        if len(self._pcm) >= max_bytes:  # 软上限：自动松手（R10）
            await self.ptt_stop()

    # ---------------------------------------------------------------- 聆听

    async def ptt_start(self) -> None:
        if self._confirm_task and not self._confirm_task.done():
            self._confirm_task.cancel()  # 确认期重按 = 重说
        self._stop_listen_tasks()
        stale, self._stream = self._stream, None
        if stale is not None:
            await stale.cancel()
        self.hud.cancel_timer()
        self._pcm.clear()
        self._tracker.reset()
        self._partial_body = ""
        self._mic_warned = False
        self._listen_gen += 1
        gen = self._listen_gen
        self.hud.listening = True
        self._listen_started = time.monotonic()
        self._last_audio = self._listen_started
        self._audio_started = False
        # 用户开口 ⇒ 屏幕无条件归语音链路（会抢占 MCP 的写屏租约）
        self.hud.emit("S2", self.hud.status_line("S2", "0:00"), "", urgent=True)
        # 计时器 + 看门狗与 ASR 解码彻底拆开：即使底层模型偶发耗时，秒数也按 1Hz 顺滑走，
        # 不会再出现「从 1 秒直接跳到 5 秒」的假死感。
        self._listen_tick_task = asyncio.ensure_future(self._listen_tick_loop())
        if hasattr(self.asr, "open_stream"):
            stream = await self.asr.open_stream()
            if not self.listening or gen != self._listen_gen:
                await stream.cancel()
                return
            if self._pcm:
                stream.feed(bytes(self._pcm))
            self._stream = stream
        self._partial_task = asyncio.ensure_future(self._partial_loop())

    async def _listen_tick_loop(self) -> None:
        """独立 1Hz 聆听计时器 + 麦克风看门狗，绝不 await ASR。"""
        hud = self.hud
        tick = min(0.5, self.cfg.asr.partial_interval_ms / 1000)
        last_sec = 0
        try:
            while self.listening:
                await asyncio.sleep(tick)
                if not self.listening:
                    break
                now = time.monotonic()
                elapsed = now - self._listen_started
                # mic 看门狗（R2/B2）。**两种沉默，两个判据**：
                #   还没收到过任何一帧 ⇒ 是启麦慢（BLE 下发 + 固件启麦 + 首帧回传），
                #     给 mic_warmup_seconds；旧代码这里硬编码 1.0s，真机几乎必然误报。
                #   已经在流又断了   ⇒ 是 mic 被抢或链路断，给 mic_gap_seconds（短得多）。
                silent_for = (now - self._last_audio) if self._audio_started else elapsed
                budget = (self.cfg.asr.mic_gap_seconds if self._audio_started
                          else self.cfg.asr.mic_warmup_seconds)
                if silent_for > budget:
                    self._mic_warned = True
                    hud.emit("S2", hud.status_line("S2", word=hud.msg("mic_silent_word"),
                                               glyph=hud.glyphs["warning"]),
                             hud.msg("mic_silent"), urgent=True)
                    continue
                was_warned = self._mic_warned
                self._mic_warned = False
                sec = int(elapsed)
                if sec != last_sec or was_warned:
                    last_sec = sec
                    hud.emit("S2", hud.status_line("S2", fmt_secs(elapsed)), self._partial_body)
        except asyncio.CancelledError:
            pass

    async def _partial_loop(self) -> None:
        hud = self.hud
        stream = self._stream
        interval = (min(0.16, self.cfg.asr.partial_interval_ms / 1000)
                    if stream is not None
                    else self.cfg.asr.partial_interval_ms / 1000)
        try:
            while self.listening:
                await asyncio.sleep(interval)
                if not self.listening:
                    break
                if stream is not None:
                    text = await stream.step()
                    if not self.listening:
                        break
                    shown = text.strip()
                else:
                    if len(self._pcm) < 3200:
                        continue
                    text = await self.asr.partial(bytes(self._pcm))
                    if not self.listening:
                        break
                    stable, tail = self._tracker.update(text)
                    shown = (stable + tail).strip()
                body = tail_window(shown + hud.glyphs["cursor"],
                                   hud.layout.body.inner_width,
                                   hud.layout.body.max_lines,
                                   ellipsis=hud.glyphs["ellipsis"]) if shown else ""
                changed = body != self._partial_body
                self._partial_body = body
                if changed and not self._mic_warned:
                    elapsed = time.monotonic() - self._listen_started
                    hud.emit("S2", hud.status_line("S2", fmt_secs(elapsed)), body)
        except asyncio.CancelledError:
            pass

    async def cancel_listening(self) -> None:
        self.hud.listening = False
        self._listen_gen += 1
        self._stop_listen_tasks()
        stream, self._stream = self._stream, None
        self._pcm.clear()
        self._partial_body = ""
        self._mic_warned = False
        if stream is not None:
            await stream.cancel()
        self.hud.emit_idle(urgent=True)

    async def ptt_stop(self) -> None:
        hud = self.hud
        if not self.listening:
            return
        hud.listening = False
        self._listen_gen += 1
        self._stop_listen_tasks()
        stream, self._stream = self._stream, None
        pcm = bytes(self._pcm)
        self._pcm.clear()
        self._partial_body = ""
        self._mic_warned = False
        if len(pcm) < 16000:  # <0.5s 视为误触
            if stream is not None:
                await stream.cancel()
            hud.emit_idle(urgent=True)
            return
        hud.emit("S3", hud.status_line("S3"), "", urgent=True)
        if stream is not None:
            result = await stream.finish()
        else:
            result = await self.asr.final(pcm)
        if not result.text:
            hud.emit("S8", hud.status_line("S8", word=hud.msg("not_heard_word")),
                     hud.msg("not_heard"), urgent=True)
            hud.start_timer(lambda: hud.idle_after(5))
            return
        if self.claw.session_busy(self.session_key):
            hud.emit("S8", hud.status_line("S8", word=hud.msg("busy_word"),
                                           glyph=hud.glyphs["warning"]),
                     hud.msg("busy"), urgent=True)
            hud.start_timer(lambda: hud.idle_after(8))
            return
        low_conf = result.avg_logprob < self.cfg.composer.low_conf_threshold
        wait = (self.cfg.composer.confirm_seconds_low_conf if low_conf
                else self.cfg.composer.confirm_seconds)
        hint = "请核对文字…" if low_conf else ""
        # 走 status_line 而不是自己拼串：状态条只有一个入口（修 S2 时立的规矩），
        # 自己拼会丢掉徽记 —— 而这恰恰是"即将发给哪个 agent"那一帧，最需要徽记。
        # 徽记本身由 `HudDevice` 的溯源探针每帧现算，这里不需要取样。
        hud.emit("S3", hud.status_line("S3", word=self.cfg.agent_name),
                 result.text, hint, urgent=True)
        self._confirm_task = asyncio.ensure_future(self._confirm_then_send(result.text, wait))

    async def _confirm_then_send(self, text: str, wait: float) -> None:
        try:
            await asyncio.sleep(wait)  # 确认窗口：期间重按 PTT = 重说（任务被取消）
        except asyncio.CancelledError:
            return
        await self.dispatch(text)

    # ---------------------------------------------------------------- 发给 agent

    async def submit_text(self, text: str) -> bool:
        """Dispatch test text using the same session and HUD as speech."""
        if self.busy:
            return False
        await self.dispatch(text)
        return True

    async def dispatch(self, text: str) -> None:
        hud = self.hud
        self._last_question = text
        # 小屏风格：**只有对面是不受控的第三方 agent 时才由网关注入**（AGENT-LAYER §4.1）。
        # 自研 lens agent 的 system prompt 自带这份契约，网关再塞一遍纯属越权 +
        # 白烧 token，还会破坏它的缓存前缀稳定性。排版层强制剥 markdown 的兜底两边都留着。
        needs_style = self.claw.injects_style and not self._style_sent
        message = style_header(hud.layout.body) + text if needs_style else text
        # W6：这一轮到底是谁在回答 —— 是替身就让状态条徽记带上「?」，屏幕自己告状。
        # 这里**不取样**：`HudDevice` 的溯源探针每帧现算，握手一旦完成，下一帧的
        # 徽记立刻跟上。曾经在这里先 `ensure_connected()` 再取样过一版，那样做会
        # 把冷启动的握手延迟压在 S3 上（屏幕停在确认帧不动），换来的只是 S4 首帧
        # 早一秒准确 —— 而 S4 的正文是用户自己刚说的话，还没有 agent 的任何输出。
        # 真正需要打标的 S6（回答）/S7（完成）必定在 chat_send 之后，现算必然是对的。
        hud.paginator.reset()
        started = time.monotonic()
        hud.emit("S4", hud.status_line("S4", "0s"), text, urgent=True)

        async def thinking_timer() -> None:
            try:
                while hud.state == "S4":
                    await asyncio.sleep(1)
                    if hud.state != "S4":
                        break
                    s = int(time.monotonic() - started)
                    extra = hud.msg("still_thinking") if s > 30 else ""
                    hud.emit("S4", hud.status_line("S4", f"{s}s"), self._last_question + extra)
            except asyncio.CancelledError:
                pass

        hud.start_timer(thinking_timer)

        try:
            await self.claw.chat_send(self.session_key, message, self.on_agent_event,
                                      device_state=self._device_state())
        except Exception as exc:
            # 异常细节只进日志，**不上屏**：`str(exc)` 可能是我们自己抛的中文串、
            # 也可能是 aiohttp 的英文串，两者都绕过 locale。而屏幕上真正有用的
            # 只有「连不上」这一件事 —— 用户对着 8 行的屏幕也做不了别的。
            log.exception("chat_send failed")
            hud.cancel_timer()
            hud.emit("S8", hud.status_line("S8"),
                     f'{hud.msg("agent_unreachable")}\n{hud.msg("agent_error_hint")}',
                     urgent=True)
            hud.start_timer(lambda: hud.idle_after(15))

    async def on_agent_event(self, kind: str, payload: str, extra: str) -> None:
        """agent 事件回调。`kind ∈ partial | final | error | tool`。

        修 S1：`tool` 分支以前是死代码 —— `_STATE_LABEL` 里定义了 S5 工具态，
        但没有任何地方会进入它。现在接活了。当前的 OpenClaw 适配器还不会发这个 kind
        （它的 chat 事件只有 delta/final/error），M6 换上带工具调用的真 agent 后即生效；
        本回调本身有单测直接驱动，不依赖具体 agent 实现。
        """
        hud = self.hud
        if kind == "partial":
            self._on_reply_text(payload, final=False)
        elif kind == "final":
            self._style_sent = True
            self._on_reply_text(payload, final=True)
        elif kind == "tool":
            hud.cancel_timer()
            hud.emit("S5", hud.status_line("S5", word=payload[:12] or None),
                     extra or self._last_question, urgent=True)
        elif kind == "error":
            hud.cancel_timer()
            hud.emit("S8", hud.status_line("S8"),
                 f'{payload[:30]}\n{hud.msg("agent_error_hint")}', urgent=True)
            hud.start_timer(lambda: hud.idle_after(15))

    def on_agent_progress(self, progress: HudProgress, phase: str) -> None:
        hud = self.hud
        hud.progress = progress
        if phase == "thinking" and hud.state in ("S5", "S6"):
            hud.emit("S4", hud.status_line("S4"), self._last_question, urgent=True)
        else:
            hud.refresh_progress()

    def _on_reply_text(self, full_text: str, final: bool) -> None:
        hud = self.hud
        hud.cancel_timer()
        p = hud.paginator
        p.set_text(full_text)   # 重排不移动读者，只夹紧 cur（修 F7）
        if not final:
            # 读者没跟在最新一页上 → 页脚带标记，提示「新内容还在来，但画面钉住了」
            suffix = "" if p.at_last else hud.glyphs["paused"]
            hud.emit("S6", hud.status_line("S6"), p.page_text(), p.footer(suffix))
        else:
            hud.emit("S7", hud.status_line("S7"), p.page_text(), p.footer(), urgent=True)
            linger = (self.cfg.composer.final_short_linger_seconds if p.total == 1
                      else self.cfg.composer.reading_idle_seconds)
            hud.start_timer(lambda: hud.idle_after(linger))

    # ---------------------------------------------------------------- 打断

    async def abort(self, silent: bool = False) -> None:
        hud = self.hud
        if self._confirm_task and not self._confirm_task.done():
            self._confirm_task.cancel()
        if self.listening:
            await self.cancel_listening()
            return
        hud.cancel_timer()
        try:
            await self.claw.abort(self.session_key)
        except Exception:
            pass
        if silent:
            return
        p = hud.paginator
        if p.total > 1 or p.page_text(0):
            hud.emit("S7", hud.status_line("S7", word=hud.msg("aborted_word"),
                                           glyph=hud.glyphs["stopped"]),
                     p.page_text(), p.footer(), urgent=True)
            hud.start_timer(lambda: hud.idle_after(self.cfg.composer.reading_idle_seconds))
        else:
            hud.emit_idle(urgent=True)
