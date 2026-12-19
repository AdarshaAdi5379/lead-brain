from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from src.scraping.engine_adapters import PlaywrightCrawlerEngine
from src.scraping.isolated_service import TransferBudget, _dispatch, _pipe
from src.scraping.engine_router import UniversalFetcher
from src.scraping.sandbox_probe import require_sandbox_status, verify_sandbox
from src.scraping.browser_fetch import PlaywrightFetcher


class SandboxStatusTests(unittest.TestCase):
    def test_sandbox_must_confirm_both_layers(self):
        require_sandbox_status("Layer 1 Sandbox Namespace\nPID namespaces Yes\nNetwork namespaces Yes\nSeccomp-BPF sandbox Yes")
        for value in ("", "Namespace sandbox Yes", "Namespace sandbox Yes\nSeccomp-BPF sandbox No"):
            with self.assertRaises(RuntimeError):
                require_sandbox_status(value)

    def test_failed_preflight_is_reported_by_registry(self):
        engine = PlaywrightCrawlerEngine()
        engine.unavailable_reason = "Sandbox probe failed"
        self.assertFalse(engine.health().available)
        self.assertEqual(engine.health().reason, "Sandbox probe failed")


class SandboxLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_browser_error_document_is_never_successful(self):
        fetcher = PlaywrightFetcher()
        fetcher._browser = object()
        page = MagicMock()
        page.url = "chrome-error://chromewebdata/"
        page.goto = AsyncMock(return_value=None)
        @asynccontextmanager
        async def guarded(**kwargs):
            yield MagicMock(), page
        with patch.object(fetcher, "_guarded_page", guarded), patch(
                "src.scraping.browser_fetch.validate_public_http_url", return_value="https://example.com"):
            result = await fetcher.fetch("https://example.com")
        self.assertFalse(result.success)
        self.assertEqual(result.failure_kind, "policy_denied")
        self.assertIsNone(result.html)

    async def test_probe_closes_context_after_failure(self):
        page = MagicMock()
        page.goto = AsyncMock(side_effect=RuntimeError("crashed"))
        context = MagicMock()
        context.new_page = AsyncMock(return_value=page)
        context.close = AsyncMock()
        fetcher = MagicMock()
        fetcher._browser.new_context = AsyncMock(return_value=context)
        with self.assertRaises(RuntimeError):
            await verify_sandbox(fetcher)
        context.close.assert_awaited_once()

    async def test_http_mode_does_not_silently_drop_render_requirement(self):
        async with UniversalFetcher(engine="http", resolver=lambda host: ["93.184.216.34"]) as fetcher:
            response = await _dispatch({"op": "fetch", "request": {
                "url": "https://example.com", "render_required": True}}, fetcher)
        self.assertEqual(response["result"]["failure"], "unsupported")

    async def test_shared_transfer_budget_stops_aggregate_streams(self):
        budget = TransferBudget(5)
        writer = MagicMock()
        writer.drain = AsyncMock()
        for body in (b"123", b"456"):
            reader = asyncio.StreamReader()
            reader.feed_data(body)
            reader.feed_eof()
            await _pipe(reader, writer, budget)
        self.assertTrue(budget.exhausted)
        self.assertEqual(writer.write.call_count, 1)
        self.assertEqual(writer.write.call_args.args, (b"123",))
