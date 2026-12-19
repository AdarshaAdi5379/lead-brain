from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock

from src.scraping.browser_limits import BrowserResourceBudget


class BrowserResourceBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_failure_is_scoped_and_listeners_removed(self):
        from src.scraping.browser_fetch import _navigation_completion
        from unittest.mock import Mock
        handlers = {}
        class Page:
            __module__ = "patchright.async_api"
            def on(self, name, callback):
                handlers[name] = callback
            def remove_listener(self, name, callback):
                assert handlers.pop(name) is callback
        failed, recovered = Mock(), Mock()
        async with _navigation_completion(Page()) as done:
            handlers["requestfailed"](failed)
            self.assertFalse(await done(failed))
            waiting = asyncio.create_task(done(recovered))
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            handlers["requestfinished"](recovered)
            self.assertTrue(await asyncio.wait_for(waiting, 1))
        self.assertFalse(handlers)

    async def test_decoded_limit_closes_context_once(self):
        budget = BrowserResourceBudget(encoded=100, decoded=200, navigation=400)
        budget._close = AsyncMock()
        budget.received({"requestId": "a", "encodedDataLength": 10, "dataLength": 201})
        budget.received({"requestId": "a", "encodedDataLength": 1, "dataLength": 1})
        await budget.finish()
        self.assertEqual(budget.reason, "response_decoded_bytes")
        budget._close.assert_awaited_once()

    async def test_finished_wire_measurement_is_not_double_counted(self):
        budget = BrowserResourceBudget(encoded=100, decoded=200, navigation=400)
        budget.received({"requestId": "a", "encodedDataLength": 30, "dataLength": 60})
        budget.finished({"requestId": "a", "encodedDataLength": 40})
        self.assertEqual((budget.encoded, budget.decoded), (40, 60))
        self.assertIsNone(budget.reason)

    async def test_aggregate_subresources_exceed_navigation_limit(self):
        budget = BrowserResourceBudget(encoded=100, decoded=200, navigation=250)
        for request in ("a", "b", "c"):
            budget.received({"requestId": request, "encodedDataLength": 50, "dataLength": 90})
        self.assertEqual(budget.reason, "navigation_decoded_bytes")
