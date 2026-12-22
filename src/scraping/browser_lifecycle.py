"""Single event-loop admission and browser maintenance for the isolated RPC service."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import time

from src.scraping.sandbox_probe import verify_sandbox

LOG = logging.getLogger("lead.isolated_crawler")


def cgroup_usage(root=Path("/sys/fs/cgroup")):
    values = {}
    for resource in ("memory", "pids"):
        for metric in ("current", "max"):
            try:
                values[f"{resource}_{metric}"] = int((root / f"{resource}.{metric}").read_text())
            except (OSError, ValueError):
                continue  # cgroup v1, unlimited or unavailable
    return values


class BrowserUnavailable(RuntimeError):
    """A retryable admission failure before any browser work starts."""


class BrowserLifecycle:
    def __init__(self, engine, concurrency):
        self.engine = engine
        self.limit = concurrency
        self.slots = asyncio.Semaphore(concurrency)
        self.max_contexts = max(1, int(os.getenv("CRAWLER_BROWSER_MAX_CONTEXTS", "250")))
        self.ready = asyncio.Event()
        self.idle = asyncio.Event()
        self.idle.set()
        self.active = {}
        self.pending = 0
        self.recycles = 0
        self.last_reason = None
        self.started = time.monotonic()
        self.stopping = False
        self.pressure_samples = 0
        self.resources = {}
        self.engine.managed_lifecycle = True

    @property
    def browser(self):
        return getattr(self.engine._fetcher, "_browser", None)

    def connected(self):
        return self.browser is not None and self.browser.is_connected()

    def snapshot(self):
        return dict(ready=self.ready.is_set() and self.connected(), active=len(self.active),
                    waiting=self.pending, concurrency=self.limit, recycles=self.recycles,
                    last_reason=self.last_reason, age_s=int(time.monotonic() - self.started),
                    contexts_created=getattr(self.engine._fetcher, "contexts_created", 0),
                    max_contexts=self.max_contexts, **self.resources)

    @asynccontextmanager
    async def admission(self):
        if self.stopping or self.pending >= 2 * self.limit:
            raise BrowserUnavailable("Crawler busy or draining")
        self.pending += 1
        try:
            await self.slots.acquire()
        finally:
            self.pending -= 1
        try:
            await self.ready.wait()
            if self.stopping or not self.connected():
                raise BrowserUnavailable("Browser unavailable")
            task = asyncio.current_task()
            self.active[task] = time.monotonic()
            self.idle.clear()
            try:
                yield
            finally:
                del self.active[task]
                if not self.active:
                    self.idle.set()
        finally:
            self.slots.release()

    def reason(self):
        if not self.connected():
            return "disconnect"
        if self.engine._fetcher.contexts_created >= self.max_contexts:
            return "context_limit"
        if not self.active and self.browser.contexts:
            return "unreleased_context"
        self.resources = cgroup_usage()
        high = any(self.resources.get(f"{r}_max") and
                   self.resources.get(f"{r}_current", 0) >= .85 * self.resources[f"{r}_max"]
                   for r in ("memory", "pids"))
        self.pressure_samples = self.pressure_samples + 1 if high else 0
        if self.pressure_samples >= 3:
            return "resource_pressure"
        return None

    async def recycle(self, reason):
        self.ready.clear()
        self.last_reason = reason
        LOG.warning("Recycling Chromium (%s), draining %d requests", reason, len(self.active))
        await asyncio.wait_for(self.idle.wait(), 55)
        if self.stopping:
            return
        async with asyncio.timeout(35):
            await self.engine.close()
            await self.engine.start()
            await verify_sandbox(self.engine._fetcher)
        self.recycles += 1
        self.pressure_samples = 0
        self.started = time.monotonic()
        self.ready.set()
        LOG.info("Chromium recycle %d passed sandbox preflight", self.recycles)

    async def monitor(self):
        while not self.stopping:
            await asyncio.sleep(1)
            if self.stopping:
                return
            if any(time.monotonic() - start > 65 for start in self.active.values()):
                raise RuntimeError("Browser operation exceeded cleanup deadline")
            reason = self.reason()
            if reason:
                await self.recycle(reason)
