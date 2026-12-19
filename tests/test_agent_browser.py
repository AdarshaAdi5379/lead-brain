from __future__ import annotations

import asyncio
import os
import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from src.scraping.agent_contract import AgentBudgets, AgentTask, AgentTaskType, validate_decision
from src.scraping.agent_browser import AgentBrowserCapability, RestrictedBrowserTask, agent_health, authorized_link
from src.scraping.agent_client import LocalAgentModel, validate_contact_candidates
from src.scraping.engine_contract import CrawlRequest, FailureKind


class AgentContractTests(unittest.TestCase):
    def test_structured_tasks_roundtrip_and_no_arbitrary_instructions(self):
        for kind in AgentTaskType:
            task = AgentTask("https://example.com", kind, "workspace-a")
            self.assertEqual(AgentTask.from_dict(task.to_dict()), task)
        with self.assertRaises(ValueError):
            AgentTask.from_dict({"url": "https://example.com", "task_type": "recover_contacts", "workspace_id": "a", "instructions": "run shell"})

    def test_budgets_are_bounded_and_no_retries(self):
        for key, value in (("actions", 100), ("seconds", 46), ("pages", 100), ("tokens", 1_000_000),
                           ("retries", 1), ("response_bytes", 2_000_000), ("actions", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                AgentBudgets(**{key: value})
        with self.assertRaises(ValueError):
            AgentBudgets(actions=1.5)

    def test_unsafe_task_urls(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "https://user:pass@example.com"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                AgentTask(url, "recover_contacts", "a")

    def test_model_actions_cannot_express_code_or_urls(self):
        for action in ("python", "shell", "evaluate", "cdp", "upload", "submit", "login", "purchase"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                validate_decision({"action": action, "target": 0})
        for value in ({"action": "navigate", "target": "http://127.0.0.1"},
                      {"action": "expand", "target": 0, "code": "alert(1)"},
                      {"action": "expand", "target": -1}, {"action": "read", "target": True}):
            with self.assertRaises(ValueError):
                validate_decision(value)

    def test_scope_and_mutating_links_denied(self):
        origin = ("https", "example.com", 443)
        self.assertTrue(authorized_link("https://example.com/contact", origin))
        for url in ("http://example.com/contact", "https://other.com", "https://example.com/submit",
                    "https://example.com/login", "https://example.com/contact?send=1", "file:///etc/passwd"):
            self.assertFalse(authorized_link(url, origin), url)

    def test_optional_health_and_no_publication_adapter(self):
        with patch.dict(os.environ, {"AGENT_BROWSER_ENABLED": "0"}):
            self.assertFalse(agent_health().available)
        with patch.dict(os.environ, {"AGENT_BROWSER_ENABLED": "1", "CRAWLER_EGRESS_MODE": "local"}):
            self.assertFalse(agent_health().available)
        with patch.dict(os.environ, {"AGENT_BROWSER_ENABLED": "1", "CRAWLER_DISABLED_ENGINES": "browser_use"}):
            self.assertIn("CRAWLER_DISABLED_ENGINES", agent_health().reason)
        response = asyncio.run(AgentBrowserCapability().execute(CrawlRequest("https://example.com")))
        self.assertEqual(response.failure, FailureKind.UNSUPPORTED)
        self.assertFalse(response.success)

    def test_failed_or_partial_results_have_no_contact_candidates(self):
        for status, partial in (("failed", False), ("completed", True)):
            self.assertEqual(validate_contact_candidates({"status": status, "partial": partial,
                "evidence": [{"html": "hello@example.com"}]}), [])

    def test_local_model_rejects_budget_before_dispatch(self):
        with self.assertRaises(ValueError):
            asyncio.run(LocalAgentModel()("small context", "recover_contacts", remaining_tokens=1))

    def test_model_endpoint_not_accepted_from_untrusted_task(self):
        with self.assertRaises(ValueError):
            LocalAgentModel(endpoint="file:///etc/passwd")
        for endpoint in ("http://169.254.169.254", "http://10.0.0.1:11434", "https://example.com"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                LocalAgentModel(endpoint=endpoint)
        with self.assertRaises(ValueError):
            AgentTask.from_dict({"url": "https://example.com", "workspace_id": "a", "task_type": "recover_contacts", "model": "cloud"})

    def test_stricter_deployment_network_limits_are_preserved(self):
        with patch.dict(os.environ, {"CRAWLER_MAX_RESPONSE_BYTES": "100", "CRAWLER_MAX_DECOMPRESSED_BYTES": "80",
                                     "CRAWLER_MAX_NAVIGATION_BYTES": "200"}):
            runner = RestrictedBrowserTask(AgentTask("https://example.com", "recover_contacts", "a"), None, None)
            self.assertEqual((runner.budget.encoded_limit, runner.budget.decoded_limit, runner.budget.navigation_limit),
                             (100, 80, 200))

    def test_missing_observation_is_enumerated(self):
        self.assertEqual(AgentTask("https://example.com", "collect_missing_observation", "a").observation_key, "email")
        with self.assertRaises(ValueError):
            AgentTask("https://example.com", "collect_missing_observation", "a", observation_key="run arbitrary task")

    def test_unicode_and_screenshot_combination_has_structured_rpc_limit(self):
        from src.scraping.isolated_service import _encode_result
        result = {"result": {"workspace_id": "a", "status": "completed", "partial": False,
                             "publication_eligible": False, "evidence": [{"html": "😀" * 80_000}],
                             "screenshot": "a" * 666_000}}
        frame = _encode_result("agent_task", result)
        self.assertLess(len(frame), 900_000)
        value = json.loads(frame)["result"]
        self.assertEqual(value["failure"], "limit_exceeded:rpc_output")
        self.assertTrue(value["partial"])
        self.assertEqual(value["evidence"], [])
        self.assertIsNone(value["screenshot"])


class GuardedContextCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_cancellation_does_not_interrupt_context_cleanup(self):
        from src.scraping.browser_fetch import PlaywrightFetcher
        entered = asyncio.Event()
        closing = asyncio.Event()
        release = asyncio.Event()
        async def close_page():
            closing.set()
            await release.wait()
        page = SimpleNamespace(close=close_page)
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
        fetcher = PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1))
        fetcher._browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
        fetcher._install_route_guard = AsyncMock()
        budget = SimpleNamespace(attach=AsyncMock(), finish=AsyncMock())
        async def operation():
            async with fetcher._guarded_page(resource_budget=budget):
                entered.set()
                await asyncio.sleep(60)
        running = asyncio.create_task(operation())
        await entered.wait()
        running.cancel()
        await closing.wait()
        running.cancel()  # Competing disconnect/shutdown while closing a page.
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await running
        context.close.assert_awaited_once()
        budget.finish.assert_awaited_once()
        self.assertEqual(fetcher._context_semaphore._value, 1)

    async def test_cancellation_during_new_context_closes_created_context(self):
        from src.scraping.browser_fetch import PlaywrightFetcher

        creating = asyncio.Event()
        release = asyncio.Event()
        context = SimpleNamespace(close=AsyncMock())

        async def new_context(**kwargs):
            creating.set()
            await release.wait()
            return context

        fetcher = PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1))
        fetcher._browser = SimpleNamespace(new_context=new_context)

        async def operation():
            async with fetcher._guarded_page():
                self.fail("body should not execute after cancel during new_context")

        running = asyncio.create_task(operation())
        await creating.wait()
        running.cancel()
        await asyncio.sleep(0.01)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await running
        context.close.assert_awaited_once()
        self.assertEqual(fetcher._context_semaphore._value, 1)
