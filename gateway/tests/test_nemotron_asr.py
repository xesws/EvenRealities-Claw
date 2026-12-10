"""Nemotron 3.5 流式 ASR 后端 + 聆听计时器解耦回归测试。"""
from __future__ import annotations

import asyncio
import threading

import numpy as np
import pytest

from lens_gateway.asr import (
    AsrEngine,
    FinalResult,
    NemotronAsrEngine,
    NemotronStream,
    _clean_nemotron_text,
    build_asr_engine,
)
from lens_gateway.config import AsrConfig
from lens_gateway.session import DeviceSession
from tests.test_device import Sink, make_config
from tests.test_session import FakeClaw

#: 200ms 16kHz s16le PCM
CHUNK_200MS = b"\x01\x00" * 3200


class TestNemotronConfigAndFactory:
    def test_defaults_remain_whisper(self):
        cfg = AsrConfig()
        assert cfg.backend == "whisper"
        assert cfg.nemotron_delay_ms == 320
        assert isinstance(build_asr_engine(cfg), AsrEngine)

    @pytest.mark.parametrize("delay", [80, 320, 560, 1120])
    def test_nemotron_valid_delays_and_factory(self, delay):
        cfg = AsrConfig(backend="nemotron", nemotron_delay_ms=delay)
        engine = build_asr_engine(cfg)
        assert isinstance(engine, NemotronAsrEngine)

    def test_invalid_backend_rejected(self):
        with pytest.raises(ValueError, match="asr.backend"):
            AsrConfig(backend="unknown")

    @pytest.mark.parametrize("bad_delay", [0, 160, 240, 1000])
    def test_invalid_nemotron_delay_rejected(self, bad_delay):
        with pytest.raises(ValueError, match="nemotron_delay_ms"):
            AsrConfig(backend="nemotron", nemotron_delay_ms=bad_delay)

    def test_clean_nemotron_text(self):
        raw = "  <|en-US|>What's the weather?  Do I need a jacket?<|pnc|>  "
        assert _clean_nemotron_text(raw) == "What's the weather? Do I need a jacket?"


class _FakeNemotronSession:
    """模拟 mlx-audio NemotronStreamingSession 的最小状态机。"""

    def __init__(self, chunk_outputs: list[str], tail: str = ""):
        self._lock = threading.Lock()
        self._queued = 0
        self._encoded = []
        self._closed = False
        self.done = False
        self.cancelled = False
        self.fed_samples: list[np.ndarray] = []
        self._chunk_outputs = list(chunk_outputs)
        self._tail = tail

    def feed(self, samples: np.ndarray) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("streaming input is closed")
            self.fed_samples.append(samples)
            self._queued += samples.size

    def step(self, *, max_decode_tokens: int = 4) -> list[str]:
        if self.done:
            return []
        with self._lock:
            had_audio = self._queued > 0
            self._queued = 0
            closed = self._closed
        out: list[str] = []
        if had_audio and self._chunk_outputs:
            out.append(self._chunk_outputs.pop(0))
        if closed:
            if self._tail:
                out.append(self._tail)
                self._tail = ""
            self.done = True
        return out

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def cancel(self) -> None:
        with self._lock:
            self._closed = True
            self._queued = 0
        self.done = True
        self.cancelled = True


class TestNemotronStreamUnit:
    async def test_stream_feed_step_finish_and_cache_clear(self):
        engine = NemotronAsrEngine(AsrConfig(backend="nemotron"))
        cleared = []
        engine._clear_cache = lambda: cleared.append(True)
        fake_sess = _FakeNemotronSession(["What's ", "the weather"], tail="?  Today")
        stream = NemotronStream(engine, fake_sess)

        stream.feed(CHUNK_200MS)
        assert await stream.step() == "What's"
        stream.feed(CHUNK_200MS)
        assert await stream.step() == "What's the weather"

        res = await stream.finish()
        assert res == FinalResult(text="What's the weather? Today", avg_logprob=0.0)
        assert len(cleared) == 1
        assert len(fake_sess.fed_samples) == 2
        assert fake_sess.fed_samples[0].dtype == np.float32

    async def test_stream_cancel_is_idempotent(self):
        engine = NemotronAsrEngine(AsrConfig(backend="nemotron"))
        cleared = []
        engine._clear_cache = lambda: cleared.append(True)
        fake_sess = _FakeNemotronSession(["ignored"])
        stream = NemotronStream(engine, fake_sess)

        stream.feed(CHUNK_200MS)
        await stream.cancel()
        await stream.cancel()
        stream.feed(CHUNK_200MS)  # cancel 后喂帧必须静默忽略

        assert fake_sess.cancelled is True
        assert len(cleared) == 1


class _SlowBlockingAsr:
    """模拟 Whisper 在静音上阻塞 1.5s，验证聆听 1Hz 计时器不会被拖死。"""

    def __init__(self, delay: float = 1.5):
        self.delay = delay
        self.partial_calls = 0

    async def partial(self, pcm: bytes) -> str:
        self.partial_calls += 1
        await asyncio.sleep(self.delay)
        return "delayed text"

    async def final(self, pcm: bytes) -> FinalResult:
        return FinalResult(text="final", avg_logprob=-0.1)


class TestListeningTimerDecoupled:
    async def test_seconds_advance_even_when_partial_blocks(self):
        cfg = make_config(
            asr_over={"partial_interval_ms": 100, "mic_warmup_seconds": 3.0, "mic_gap_seconds": 1.0},
            throttle_ms=0,
        )
        asr = _SlowBlockingAsr(delay=1.8)
        session = DeviceSession("dev_timer", cfg, asr, FakeClaw(cfg.openclaw))
        sink = Sink()
        session.attach(sink)

        await session.voice.ptt_start()
        # 持续喂音频 1.25s，此时 partial() 仍然卡在 1.8s 睡眠里
        for _ in range(6):
            await session.voice.feed_pcm(CHUNK_200MS)
            await asyncio.sleep(0.21)

        s2_statuses = [f["containers"]["status"] for f in sink.frames if f["state"] == "S2"]
        assert any("0:00" in st for st in s2_statuses), f"缺少 0:00：{s2_statuses}"
        assert any("0:01" in st for st in s2_statuses), (
            f"ASR partial 阻塞期间 0:01 未刷新（回归卡跳秒 bug）：{s2_statuses}"
        )
        assert asr.partial_calls >= 1
        await session.voice.cancel_listening()


class _FakeStreamHandle:
    def __init__(self, text_by_bytes: list[tuple[int, str]], final_text: str):
        self._text_by_bytes = text_by_bytes
        self._final_text = final_text
        self.fed = bytearray()
        self.finished = False
        self.cancelled = False

    def feed(self, pcm: bytes) -> None:
        self.fed.extend(pcm)

    async def step(self) -> str:
        out = ""
        for threshold, txt in self._text_by_bytes:
            if len(self.fed) >= threshold:
                out = txt
        return out

    async def finish(self) -> FinalResult:
        self.finished = True
        return FinalResult(text=self._final_text, avg_logprob=0.0)

    async def cancel(self) -> None:
        self.cancelled = True


class _FakeStreamingAsr:
    def __init__(self, *, open_delay: float = 0.0, final_text: str = "What is the weather?"):
        self.open_delay = open_delay
        self.final_text = final_text
        self.streams: list[_FakeStreamHandle] = []
        self.batch_final_called = False

    async def open_stream(self) -> _FakeStreamHandle:
        if self.open_delay:
            await asyncio.sleep(self.open_delay)
        handle = _FakeStreamHandle(
            [(len(CHUNK_200MS), "What is"), (len(CHUNK_200MS) * 2, "What is the weather")],
            self.final_text,
        )
        self.streams.append(handle)
        return handle

    async def final(self, pcm: bytes) -> FinalResult:
        self.batch_final_called = True
        return FinalResult(text="batch-should-not-run", avg_logprob=0.0)


class TestVoicePipelineStreamingAsr:
    async def test_streaming_happy_path_uses_stream_finish(self):
        cfg = make_config(
            asr_over={"partial_interval_ms": 50},
            throttle_ms=0,
            confirm_seconds=0.05,
        )
        asr = _FakeStreamingAsr(final_text="What is the weather?")
        claw = FakeClaw(cfg.openclaw)
        session = DeviceSession("dev_stream", cfg, asr, claw)
        sink = Sink()
        session.attach(sink)

        await session.voice.ptt_start()
        for _ in range(3):  # 600ms >= 0.5s 最小阈值
            await session.voice.feed_pcm(CHUNK_200MS)
            await asyncio.sleep(0.08)

        assert any("What is the weather" in f["containers"]["body"]
                   for f in sink.frames if f["state"] == "S2")

        await session.voice.ptt_stop()
        await asyncio.sleep(0.12)

        assert len(asr.streams) == 1
        assert asr.streams[0].finished is True
        assert asr.batch_final_called is False
        assert any(f["state"] == "S3" and f["containers"]["body"] == "What is the weather?"
                   for f in sink.frames)
        assert claw.sent and "What is the weather?" in claw.sent[-1][1]

    async def test_early_pcm_during_open_stream_is_preserved(self):
        cfg = make_config(asr_over={"partial_interval_ms": 40})
        asr = _FakeStreamingAsr(open_delay=0.08)
        session = DeviceSession("dev_early", cfg, asr, FakeClaw(cfg.openclaw))
        sink = Sink()
        session.attach(sink)

        start_task = asyncio.ensure_future(session.voice.ptt_start())
        await asyncio.sleep(0.02)
        await session.voice.feed_pcm(CHUNK_200MS)  # open_stream 还没返回时 PCM 先到了
        await start_task

        assert len(asr.streams) == 1
        assert bytes(asr.streams[0].fed) == CHUNK_200MS
        await session.voice.cancel_listening()
        assert asr.streams[0].cancelled is True

    async def test_short_tap_cancels_stream_without_finish(self):
        cfg = make_config(asr_over={"partial_interval_ms": 40})
        asr = _FakeStreamingAsr()
        session = DeviceSession("dev_short", cfg, asr, FakeClaw(cfg.openclaw))
        sink = Sink()
        session.attach(sink)

        await session.voice.ptt_start()
        await session.voice.feed_pcm(CHUNK_200MS)  # 仅 200ms < 0.5s
        await session.voice.ptt_stop()
        await asyncio.sleep(0)

        assert len(asr.streams) == 1
        assert asr.streams[0].cancelled is True
        assert asr.streams[0].finished is False
        assert sink.frames[-1]["state"] == "S0"
