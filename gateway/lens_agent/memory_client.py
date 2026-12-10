"""Bounded RPCs to the independent local memory service."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from collections import deque

import aiohttp

from .context import CompactionJob, PromptBudget, summary_fits, valid_summary
from .storage import CREDENTIAL

log = logging.getLogger(__name__)
MEMORY = contextvars.ContextVar("lens_memory_client", default=None)
RECALL_BUDGET = 0.05


class MemoryClient:
    def __init__(self, url: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.http = None
        self.profile: list[dict] = []
        self._profile_generation = 0

    async def request(self, action: str, data: dict, *, timeout: float = 2) -> dict:
        if self.http is None:
            self.http = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"})
        async with self.http.post(f"{self.url}/{action}", json=data,
                                  timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            response.raise_for_status()
            return await response.json()

    async def recall(self, query: str, *, timeout: float = RECALL_BUDGET) -> list[dict]:
        result = await self.request("recall", {"query": query}, timeout=timeout)
        return result["matches"]

    async def compact(self, job: CompactionJob, budget: PromptBudget) -> str:
        def quoted(text: str) -> str:
            return "[Content containing a credential was omitted.]" if CREDENTIAL.search(text) else text

        summary = job.summary
        pending = deque([[f"User: {quoted(turn.question)}\nAssistant: {quoted(turn.answer)}" for turn in job.turns]])
        while pending:
            transcript = pending.popleft()
            if summary_fits(budget, summary, transcript):
                response = await self.request("compact", {"summary": summary, "turns": transcript}, timeout=45)
                summary = response.get("summary")
                if not valid_summary(summary):
                    raise ValueError("Invalid conversation summary")
                continue
            if len(transcript) > 1:
                middle = len(transcript) // 2
                first, second = transcript[:middle], transcript[middle:]
            else:
                text = transcript[0]
                if len(text) < 2 or not summary_fits(budget, summary, [""]):
                    raise ValueError("Model context is too small for conversation compaction")
                middle = len(text) // 2
                first, second = [text[:middle]], [text[middle:]]
            pending.appendleft(second)
            pending.appendleft(first)
        return summary

    async def compact_conversations(self, sessions, budget: PromptBudget) -> None:
        while True:
            job = None
            try:
                job = await sessions.run(sessions.next_compaction, budget, time.time())
                if job is not None:
                    summary = await self.compact(job, budget)
                    if await sessions.run(sessions.finish_compaction, job, summary, time.time()):
                        log.info("Conversation compacted: turns=%d summary_bytes=%d",
                                 len(job.turns), len(summary.encode()))
                    continue
            except Exception as exc:
                log.warning("Conversation compaction will retry (%s)", type(exc).__name__)
                if job is not None:
                    try:
                        await sessions.run(sessions.retry_compaction, job, time.time())
                    except Exception as save_error:
                        log.warning("Compaction retry state unavailable (%s)", type(save_error).__name__)
            await asyncio.sleep(1)

    def invalidate_profile(self) -> None:
        self.profile = []
        self._profile_generation += 1

    async def _refresh_profile(self) -> None:
        generation = self._profile_generation
        try:
            result = await self.request("profile", {}, timeout=0.5)
        except (aiohttp.ClientError, TimeoutError):
            if generation == self._profile_generation:
                self.profile = []
        else:
            if generation == self._profile_generation:
                self.profile = result["matches"]

    async def sync(self, sessions) -> None:
        loop = asyncio.get_running_loop()
        refresh_at = 0.0
        generation = -1
        while True:
            try:
                if loop.time() >= refresh_at or self._profile_generation != generation:
                    generation = self._profile_generation
                    await self._refresh_profile()
                    refresh_at = loop.time() + 30
                rows = await sessions.run(sessions.pending)
                if rows:
                    await self.request("ingest", {"events": [json.loads(row["payload"]) for row in rows]})
                    await sessions.run(sessions.acknowledge, rows[-1]["seq"])
                    continue
            except Exception as exc:
                log.debug("Memory sync retry: %s", type(exc).__name__)
            await asyncio.sleep(1)

    async def close(self) -> None:
        if self.http is not None:
            await self.http.close()
