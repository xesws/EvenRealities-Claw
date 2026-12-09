"""Bounded RPCs to the independent local memory service."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging

import aiohttp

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
