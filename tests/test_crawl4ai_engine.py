from __future__ import annotations

import asyncio
import importlib.metadata
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from src.scraping.crawl4ai_engine import Crawl4AIEngine, VERSION
from src.scraping.engine_contract import CrawlRequest, FailureKind
from src.scraping.engine_router import CrawlerRouter, EngineUnavailableError, default_registry


class Crawl4AIContractTests(unittest.IsolatedAsyncioTestCase):
    def engine(self):
        return Crawl4AIEngine(SimpleNamespace(unavailable_reason=None, start=AsyncMock()))

    async def test_missing_optional_dependency_is_actionable(self):
        with patch.dict(os.environ, {"CRAWLER_EGRESS_MODE": "isolated"}), patch(
                "src.scraping.crawl4ai_engine.importlib.metadata.version",
                side_effect=importlib.metadata.PackageNotFoundError):
            engine = self.engine()
            self.assertFalse(engine.health().available)
            self.assertIn("Dockerfile.crawl4ai", engine.health().reason)
            result = await engine.execute(CrawlRequest("https://example.com"))
        self.assertEqual(result.failure, FailureKind.UNAVAILABLE)

    async def test_direct_execution_requires_isolated_service(self):
        with patch.dict(os.environ, {"CRAWLER_EGRESS_MODE": "local"}), patch(
                "src.scraping.crawl4ai_engine.importlib.metadata.version", return_value=VERSION):
            result = await self.engine().execute(CrawlRequest("https://example.com"))
        self.assertEqual(result.failure, FailureKind.UNAVAILABLE)

    async def test_wrong_version_fails_closed(self):
        with patch.dict(os.environ, {"CRAWLER_EGRESS_MODE": "isolated"}), patch(
                "src.scraping.crawl4ai_engine.importlib.metadata.version", return_value="0.8.0"):
            self.assertIn(VERSION, self.engine().health().reason)

    async def test_disabled_engine_is_not_selected(self):
        registry = default_registry(disabled=frozenset({"crawl4ai"}))
        with self.assertRaisesRegex(EngineUnavailableError, "disabled"):
            registry.get("crawl4ai")

    async def test_policy_denial_never_invokes_engine_or_fallback(self):
        registry = default_registry()
        engine = registry._engines["crawl4ai"]
        engine.execute = AsyncMock()
        result = await CrawlerRouter(registry).execute(
            CrawlRequest("http://127.0.0.1/", engine="crawl4ai"), allow_fallback=True)
        self.assertEqual(result.failure, FailureKind.POLICY_DENIED)
        engine.execute.assert_not_awaited()

    async def test_cancellation_before_execution(self):
        cancellation = asyncio.Event()
        cancellation.set()
        result = await CrawlerRouter(default_registry()).execute(
            CrawlRequest("https://example.com", engine="crawl4ai", cancellation=cancellation))
        self.assertEqual(result.failure, FailureKind.CANCELLED)
