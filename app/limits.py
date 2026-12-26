"""Politeness: cap simultaneous requests per host (and overall)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager


class HostLimiter:
    def __init__(self, per_host: int = 5, global_limit: int = 20):
        self.per_host = max(1, per_host)
        self._global = asyncio.Semaphore(max(1, global_limit))
        self._hosts: dict[str, asyncio.Semaphore] = {}

    def _sem(self, host: str) -> asyncio.Semaphore:
        sem = self._hosts.get(host)
        if sem is None:
            sem = self._hosts[host] = asyncio.Semaphore(self.per_host)
        return sem

    @asynccontextmanager
    async def slot(self, host: str):
        # Per-host first, then global: a flooded host must not hog global slots while it waits.
        async with self._sem((host or "").lower()):
            async with self._global:
                yield
