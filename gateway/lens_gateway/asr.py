"""ASR 管线：faster-whisper，PTT（按住说话）模式。

双模型策略（红队 R4/R5）：
- partial：小模型（base/int8），仅解码最近 N 秒尾部，聆听态 ~700ms 一跳，只供 HUD 显示；
- final：大一档模型（small/int8），松手后整段重解码，路由与发送只认 final。
local-agreement：连续两次 partial 的公共前缀视为“稳定”，HUD 稳定区不回改。
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
from dataclasses import dataclass

import numpy as np

from .config import AsrConfig

log = logging.getLogger(__name__)

_NEMOTRON_TAG = re.compile(r"<\|[^|]+\|>")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


def _clean_nemotron_text(text: str) -> str:
    cleaned = _NEMOTRON_TAG.sub("", text)
    cleaned = _MULTI_SPACE.sub(" ", cleaned)
    return cleaned.strip()


@dataclass
class FinalResult:
    text: str
    avg_logprob: float  # 置信代理：低于阈值 → 确认态延长倒计时


#: 归一化时抹掉的字符：标点与空白。只用于**判等**，不改上屏文本。
_PUNCT = str.maketrans("", "", " \t\n,.，。、？?！!：:；;「」『』\"'（）()")


def _strip_punct(text: str) -> str:
    return text.translate(_PUNCT)


def _hotword_entries(hotwords: str) -> list[str]:
    """把热词表拆成词条。分隔符就是写热词时用的那几个标点。"""
    out, cur = [], []
    for ch in hotwords:
        if ch in "、，,。.;；\n ":
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def prompt_echo(text: str, hotwords: str) -> bool:
    """这段转写是不是把热词表**原样吐了回来**？

    whisper 的热词是通过 `initial_prompt` 注入的，解码器被这段文字条件化了。
    音频过短或近似静音时，它没有内容可转，就顺着上下文把提示词继续写下去 ——
    实测：用户说「停」（0.6s），转写结果是 ``链路、网关。``，
    正是热词串 ``…眼镜、链路、网关。`` 的尾巴。

    这是最坏的一类错误：屏幕上会以**用户自己的话**的名义显示一段他没说过的文字，
    而且这段文字会被当成问题发给 agent。

    判据是「去标点后等于热词表里**连续两个或更多**词条的拼接」。

    这里的"两个"是关键，第一版判据错在这上面：它取的是"是热词表的子串"，
    于是**每一个热词单说都会被丢掉** —— 用户说「眼镜」「网关」「小龙虾」，
    屏幕上什么都不会出现。而单个词条恰恰是完全正常的说法（回答"哪一个？"、
    或者一句话的开头）。回声的特征不是"由热词构成"，而是"照着表的顺序连着念下去"，
    正常说话不会这样。

    误判的代价是「没听清，请再说一次」，漏判的代价是系统凭空编造用户的话。
    两者不对称，所以在"连续多词条"这个判据内部仍然从严（只要连上两条就拦）。

    已知局限：只拦**整句**回声。混在真实内容里的片段回声（``链路、网关。停``）
    拦不住 —— 那种情况下真实内容还在，危害小得多。
    """
    if not hotwords:
        return False
    stripped = _strip_punct(text)
    if not stripped:
        return False
    entries = [_strip_punct(e) for e in _hotword_entries(hotwords)]
    entries = [e for e in entries if e]
    # 连续 ≥2 个词条的拼接，逐个起点试过去
    for i in range(len(entries) - 1):
        joined = ""
        for j in range(i, len(entries)):
            joined += entries[j]
            if j > i and joined == stripped:
                return True
            if len(joined) > len(stripped):
                break
    return False


def _common_prefix(a: str, b: str) -> str:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return a[:i]


class AsrEngine:
    """惰性加载两个 whisper 模型；解码在线程池执行避免阻塞事件循环。"""

    def __init__(self, cfg: AsrConfig):
        self.cfg = cfg
        self._partial_model = None
        self._final_model = None
        self._lock = asyncio.Lock()  # 同一时刻只跑一个解码，防止 CPU 互踩
        self.ready = False  # warmup 完成标志（ARM 上首次解码有 20-35s 的进程级初始化）

    def _load(self):
        from faster_whisper import WhisperModel

        if self._partial_model is None:
            log.info("loading partial model %s", self.cfg.partial_model)
            self._partial_model = WhisperModel(
                self.cfg.partial_model, device="cpu",
                compute_type=self.cfg.compute_type, cpu_threads=self.cfg.cpu_threads)
        if self._final_model is None:
            if self.cfg.final_model == self.cfg.partial_model:
                self._final_model = self._partial_model
            else:
                log.info("loading final model %s", self.cfg.final_model)
                self._final_model = WhisperModel(
                    self.cfg.final_model, device="cpu",
                    compute_type=self.cfg.compute_type, cpu_threads=self.cfg.cpu_threads)

    async def warmup(self) -> None:
        """加载模型并跑一遍静音解码，吃掉首调延迟。**幂等**。

        幂等不是可有可无的：静音输入会让 whisper 退化成重复生成直到 max tokens，
        实测一次 warmup 要 ~12s，而且**全程持锁**。一旦被重复调用（比如 aiohttp 的
        `on_startup` 被注册了两次），第二遍就会把用户第一句话的 `final` 堵在锁上十几秒 ——
        表现是"说完话，字过了十秒才上屏"，看起来像 ASR 慢，其实一次解码只要 0.35s。
        """
        if self.ready:
            return
        # 必须与 partial/final 共用同一把锁：两个 ctranslate2 实例并发解码
        # （各自 cpu_threads 个 OMP 线程）在 4 核 ARM 上会互锁，全局严格串行。
        loop = asyncio.get_running_loop()
        async with self._lock:
            await loop.run_in_executor(None, self._load)
            # 用 0.5s 静音各跑一遍，吃掉首调延迟
            silent = np.zeros(8000, dtype=np.float32)
            await loop.run_in_executor(None, self._decode, self._partial_model, silent, 1)
            if self._final_model is not self._partial_model:
                await loop.run_in_executor(None, self._decode, self._final_model, silent, 1)
        self.ready = True
        log.info("asr warmup done")

    @staticmethod
    def pcm_to_float(pcm: bytes) -> np.ndarray:
        return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0

    def _decode(self, model, audio: np.ndarray, beam: int) -> tuple[str, float]:
        segments, _info = model.transcribe(
            audio,
            language=self.cfg.language,
            beam_size=beam,
            initial_prompt=self.cfg.hotwords,
            condition_on_previous_text=False,
            vad_filter=False,
        )
        texts, logprobs = [], []
        for seg in segments:
            texts.append(seg.text)
            logprobs.append(seg.avg_logprob)
        text = "".join(texts).strip()
        if prompt_echo(text, self.cfg.hotwords):
            log.warning("丢弃热词回声转写：%r（音频 %.1fs）", text, len(audio) / 16000)
            return "", -2.0
        avg = float(np.mean(logprobs)) if logprobs else -2.0
        return text, avg

    async def partial(self, pcm: bytes) -> str:
        """解码最近 partial_tail_seconds 的音频，返回 partial 文本。"""
        loop = asyncio.get_running_loop()
        async with self._lock:
            await loop.run_in_executor(None, self._load)
            tail = int(self.cfg.partial_tail_seconds * 16000) * 2
            audio = self.pcm_to_float(pcm[-tail:])
            if len(audio) < 1600:  # <0.1s 不解
                return ""
            text, _ = await loop.run_in_executor(None, self._decode, self._partial_model, audio, 1)
            return text

    async def final(self, pcm: bytes) -> FinalResult:
        loop = asyncio.get_running_loop()
        async with self._lock:
            await loop.run_in_executor(None, self._load)
            audio = self.pcm_to_float(pcm)
            if len(audio) < 1600:
                return FinalResult(text="", avg_logprob=-2.0)
            text, avg = await loop.run_in_executor(None, self._decode, self._final_model, audio, 2)
            return FinalResult(text=text, avg_logprob=avg)


class NemotronStream:
    """单轮 PTT 的 Nemotron 3.5 增量流式解码句柄。

    音频直接在内存中按 float32 喂入 Cache-Aware FastConformer-RNNT，不落盘。
    解码操作经由引擎的 `_ml_lock` 串行保护，即使协程中途被 cancel，也不会并发踩 MLX/Metal。
    """

    def __init__(self, engine: "NemotronAsrEngine", session):
        self._engine = engine
        self._session = session
        self._chunks: list[str] = []
        self._cancelled = False
        self._finished = False
        self._cleaned_up = False

    def feed(self, pcm: bytes) -> None:
        if self._cancelled or self._finished or not pcm:
            return
        samples = AsrEngine.pcm_to_float(pcm)
        if samples.size == 0:
            return
        try:
            self._session.feed(samples)
        except (RuntimeError, BufferError) as exc:
            log.warning("nemotron stream feed skipped: %s", exc)

    def _step_sync(self) -> str:
        with self._engine._ml_lock:
            if self._cancelled or self._finished:
                return _clean_nemotron_text("".join(self._chunks))
            for _ in range(64):
                if self._session.done:
                    break
                with self._session._lock:
                    q_before = self._session._queued
                e_before = len(self._session._encoded)
                deltas = self._session.step(max_decode_tokens=64)
                if deltas:
                    self._chunks.extend(deltas)
                with self._session._lock:
                    q_after = self._session._queued
                e_after = len(self._session._encoded)
                if q_after == q_before and e_after == e_before:
                    break
            return _clean_nemotron_text("".join(self._chunks))

    async def step(self) -> str:
        if self._cancelled or self._finished:
            return _clean_nemotron_text("".join(self._chunks))
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._step_sync)

    def _finish_sync(self) -> FinalResult:
        with self._engine._ml_lock:
            if self._cancelled or self._finished:
                text = _clean_nemotron_text("".join(self._chunks))
                return FinalResult(text=text, avg_logprob=0.0 if text else -2.0)
            self._finished = True
            self._session.close()
            for _ in range(512):
                if self._session.done:
                    break
                deltas = self._session.step(max_decode_tokens=64)
                if deltas:
                    self._chunks.extend(deltas)
            self._engine._clear_cache()
            text = _clean_nemotron_text("".join(self._chunks))
            return FinalResult(text=text, avg_logprob=0.0 if text else -2.0)

    async def finish(self) -> FinalResult:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._finish_sync)

    def _cancel_sync(self) -> None:
        with self._engine._ml_lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True
            self._session.cancel()
            self._engine._clear_cache()

    async def cancel(self) -> None:
        self._cancelled = True
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._cancel_sync)


class NemotronAsrEngine:
    """NVIDIA Nemotron 3.5 ASR Streaming (MLX) 后端。

    提供真增量流式接口 `open_stream()`（单步 ~16ms、松手收尾 ~45ms），
    同时保留 `partial()` / `final()` 兼容接口供单测或非流式路径调用。
    """

    def __init__(self, cfg: AsrConfig):
        self.cfg = cfg
        self._model = None
        self._session_cls = None
        self._mx = None
        self._ml_lock = threading.Lock()
        self.ready = False

    def _load(self) -> None:
        if self._model is not None:
            return
        import mlx.core as mx
        from mlx_audio.stt import load as load_stt
        from mlx_audio.stt.models.nemotron_asr.session import NemotronStreamingSession

        log.info("loading nemotron mlX model %s", self.cfg.nemotron_model)
        self._mx = mx
        self._session_cls = NemotronStreamingSession
        self._model = load_stt(self.cfg.nemotron_model)

    def _clear_cache(self) -> None:
        if self._mx is not None:
            self._mx.clear_cache()

    def _new_session_sync(self):
        with self._ml_lock:
            self._load()
            return self._session_cls(
                self._model,
                language=self.cfg.nemotron_language or "auto",
                transcription_delay_ms=self.cfg.nemotron_delay_ms,
            )

    def _warmup_sync(self) -> None:
        with self._ml_lock:
            self._load()
            sess = self._session_cls(
                self._model,
                language=self.cfg.nemotron_language or "auto",
                transcription_delay_ms=self.cfg.nemotron_delay_ms,
            )
            sess.feed(np.zeros(8000, dtype=np.float32))
            sess.close()
            for _ in range(64):
                if sess.done:
                    break
                sess.step(max_decode_tokens=64)
            self._clear_cache()

    async def warmup(self) -> None:
        """加载模型并用 0.5s 静音预编译 Metal kernel。幂等。"""
        if self.ready:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._warmup_sync)
        self.ready = True
        log.info(
            "nemotron asr warmup done (model=%s, lang=%s, delay=%dms)",
            self.cfg.nemotron_model,
            self.cfg.nemotron_language,
            self.cfg.nemotron_delay_ms,
        )

    async def open_stream(self) -> NemotronStream:
        loop = asyncio.get_running_loop()
        session = await loop.run_in_executor(None, self._new_session_sync)
        return NemotronStream(self, session)

    def _generate_sync(self, audio: np.ndarray) -> str:
        with self._ml_lock:
            self._load()
            out = self._model.generate(
                self._mx.array(audio),
                language=self.cfg.nemotron_language or "auto",
            )
            self._clear_cache()
            raw = getattr(out, "text", str(out))
            return _clean_nemotron_text(raw)

    async def partial(self, pcm: bytes) -> str:
        tail = int(self.cfg.partial_tail_seconds * 16000) * 2
        audio = AsrEngine.pcm_to_float(pcm[-tail:])
        if len(audio) < 1600:
            return ""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._generate_sync, audio)

    async def final(self, pcm: bytes) -> FinalResult:
        audio = AsrEngine.pcm_to_float(pcm)
        if len(audio) < 1600:
            return FinalResult(text="", avg_logprob=-2.0)
        loop = asyncio.get_running_loop()
        text = await loop.run_in_executor(None, self._generate_sync, audio)
        return FinalResult(text=text, avg_logprob=0.0 if text else -2.0)


def build_asr_engine(cfg: AsrConfig) -> AsrEngine | NemotronAsrEngine:
    """根据配置构造 ASR 引擎（whisper 或 nemotron）。"""
    if cfg.backend == "nemotron":
        return NemotronAsrEngine(cfg)
    return AsrEngine(cfg)


class StablePrefixTracker:
    """local-agreement：连续两次 partial 的公共前缀为稳定文本。"""

    def __init__(self):
        self._prev = ""
        self.stable = ""

    def update(self, partial_text: str) -> tuple[str, str]:
        """返回 (稳定前缀, 未稳定尾段)。稳定前缀只增不减。"""
        agreed = _common_prefix(self._prev, partial_text)
        if len(agreed) > len(self.stable):
            self.stable = agreed
        self._prev = partial_text
        tail = partial_text[len(self.stable):] if partial_text.startswith(self.stable) else partial_text
        return self.stable, tail

    def reset(self) -> None:
        self._prev = ""
        self.stable = ""
