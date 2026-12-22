from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.scraping.browser_lifecycle import BrowserLifecycle, BrowserUnavailable
from src.scraping.engine_adapters import PlaywrightCrawlerEngine
from src.scraping.engine_contract import FailureKind
from src.scraping.isolated_service import _dispatch


class BrowserLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.browser = SimpleNamespace(is_connected=Mock(return_value=True), contexts=[])
        self.engine = SimpleNamespace(_fetcher=SimpleNamespace(_browser=self.browser, contexts_created=0),
                                      close=AsyncMock(), start=AsyncMock())
        self.life = BrowserLifecycle(self.engine, 1)
        self.life.ready.set()

    async def test_drain_and_verify_before_readmission(self):
        entered = asyncio.Event()

        async def queued():
            async with self.life.admission():
                entered.set()

        with patch("src.scraping.browser_lifecycle.verify_sandbox", new_callable=AsyncMock) as verify:
            async with self.life.admission():
                recycle = asyncio.create_task(self.life.recycle("context_limit"))
                await asyncio.sleep(0)
                self.assertFalse(self.life.ready.is_set())
                waiting = asyncio.create_task(queued())
                await asyncio.sleep(0)
                self.engine.close.assert_not_called()
                self.assertFalse(entered.is_set())
            await asyncio.gather(recycle, waiting)
            verify.assert_awaited_once_with(self.engine._fetcher)
            self.assertTrue(entered.is_set())
            self.assertEqual(self.life.recycles, 1)
            self.assertEqual(self.life.snapshot()["active"], 0)

    async def test_failed_preflight_stays_closed(self):
        with patch("src.scraping.browser_lifecycle.verify_sandbox", side_effect=RuntimeError("sandbox")):
            with self.assertRaisesRegex(RuntimeError, "sandbox"):
                await self.life.recycle("disconnect")
        self.assertFalse(self.life.snapshot()["ready"])
        self.assertEqual(self.life.recycles, 0)

    async def test_bounded_waiters_and_cancellation(self):
        async def queued():
            async with self.life.admission():
                self.fail("Request was cancelled")
        async with self.life.admission():
            pending = [asyncio.create_task(queued()) for _ in range(2)]
            await asyncio.sleep(0)
            with self.assertRaises(BrowserUnavailable):
                async with self.life.admission():
                    self.fail("Too many waiters")
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self.assertEqual(self.life.pending, 0)
        async with self.life.admission():
            self.assertFalse(self.life.idle.is_set())
        self.assertTrue(self.life.idle.is_set())

    async def test_crash_cannot_skip_preflight(self):
        self.browser.is_connected.return_value = False
        self.assertEqual(self.life.reason(), "disconnect")
        self.assertFalse(self.life.snapshot()["ready"])
        engine = PlaywrightCrawlerEngine()
        engine._fetcher = self.engine._fetcher
        engine._started = engine.managed_lifecycle = True
        with self.assertRaisesRegex(RuntimeError, "preflight"):
            await engine.start()

    def test_pressure_needs_sustained_samples(self):
        for key in ("memory", "pids"):
            usage = {key+"_current": 86, key+"_max": 100}
            with patch("src.scraping.browser_lifecycle.cgroup_usage", side_effect=[usage, {}, usage, usage, usage]):
                self.life.pressure_samples = 0
                self.assertEqual([self.life.reason() for _ in range(5)], [None]*4 + ["resource_pressure"])
        self.engine._fetcher.contexts_created = self.life.max_contexts
        self.assertEqual(self.life.reason(), "context_limit")
        self.engine._fetcher.contexts_created = 0
        self.browser.contexts.append(object())
        self.assertEqual(self.life.reason(), "unreleased_context")

    async def test_render_timeout_is_retryable_and_never_published(self):
        shell = b'<div id="root"></div>'
        raw = SimpleNamespace(status=200, headers={"content-type":"text/html"},
                              failure=None, downloaded_bytes=len(shell), body=shell)
        page = SimpleNamespace(failure=FailureKind.TIMEOUT)
        fetcher = SimpleNamespace(mode="legacy", request=AsyncMock(return_value=page))
        with patch("src.net.limited_http.bounded_get", AsyncMock(return_value=raw)):
            result = await _dispatch(dict(op="document", url="https://example.org/", render=True,
                                          limit=100000), fetcher)
        self.assertEqual(result["failure"], "timeout")
        self.assertEqual(result["completion"], "incomplete")
        self.assertIsNone(result["rendered"])
        self.assertEqual(result["bytes"], len(shell))


class SocketRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tempfile import TemporaryDirectory
        self.path = self.enterContext(TemporaryDirectory()) + "/crawler.sock"
        self.enterContext(patch.dict("os.environ", {"CRAWLER_RPC_SOCKET": self.path,
                                                   "CRAWLER_INTERNAL_TOKEN": "test" * 10}))

    async def test_late_socket_starts_once(self):
        from src.scraping.remote_engine import crawler_rpc
        frames = []

        async def serve(reader, writer):
            frames.append(await reader.readline())
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        request = asyncio.create_task(crawler_rpc({"op":"health"}, timeout_s=1))
        await asyncio.sleep(.04)
        async with await asyncio.start_unix_server(serve, self.path):
            self.assertEqual(await request, {"ok": True})
        self.assertEqual(len(frames), 1)

    async def test_missing_socket_obeys_deadline(self):
        from src.scraping.remote_engine import crawler_rpc
        with self.assertRaises(TimeoutError):
            await crawler_rpc({"op":"health"}, timeout_s=.05)

    async def test_no_replay_after_write(self):
        from src.scraping.remote_engine import crawler_rpc
        frames = []

        async def drop(reader, writer):
            frames.append(await reader.readline())
            writer.close()
            await writer.wait_closed()

        async with await asyncio.start_unix_server(drop, self.path):
            with self.assertRaisesRegex(RuntimeError, "missing"):
                await crawler_rpc({"op":"document"}, timeout_s=1)
        self.assertEqual(len(frames), 1)
