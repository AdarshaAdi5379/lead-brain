from __future__ import annotations

import os
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from src.llm.provider import Provider, provider_for_task
from src.scraping.browser_fetch import FetchResult
from src.services.seed_processor import build_deterministic_extraction, is_inference_failure
from src.url_loader import SeedRow


class ProviderFoundationTests(unittest.TestCase):
    def test_blocked_content_is_not_a_provider_failure(self):
        self.assertFalse(is_inference_failure({"extraction_success": False, "last_error": "page blocked"}))
        self.assertTrue(is_inference_failure({"extraction_success": False, "last_error": "LLM extraction failed: unavailable"}))
        self.assertTrue(is_inference_failure({"extraction_success": False, "last_error": "Invalid extraction JSON: empty"}))

    def test_credentials_do_not_enable_extraction(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "secret"}, clear=True):
            provider = provider_for_task("extraction")
            self.assertEqual(provider.health().status, "disabled")
            with patch("urllib.request.urlopen", side_effect=AssertionError("network request")):
                self.assertEqual(provider.generate("system", "prompt").failure, "disabled")

    def test_missing_credentials_and_invalid_provider(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "openrouter"}, clear=True):
            self.assertEqual(provider_for_task("extraction").health().status, "missing_credentials")
        with patch.dict(os.environ, {"LLM_PROVIDER": "bogus"}, clear=True):
            self.assertEqual(provider_for_task("extraction").health().status, "invalid_configuration")

    def test_independent_task_configuration(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "ollama"}, clear=True):
            self.assertEqual(provider_for_task("extraction").identifier, "ollama")
            self.assertEqual(provider_for_task("chat").identifier, "none")
            self.assertEqual(provider_for_task("agent").identifier, "none")

    def test_successful_fetch_can_produce_deterministic_extraction_offline(self):
        seed = SeedRow("Fixture Plumbing", "plumber", "https://fixture.example.com", "Town", "ST")
        for email, expected in (("hello@fixture.example.com", "hello@fixture.example.com"),
                                ("hello@example.com", None)):
            fetch = FetchResult(seed.url, seed.url, True, 200, f'<a href="mailto:{email}">Email</a>',
                                "Plumbing", None)
            with self.subTest(email=email), patch("urllib.request.urlopen", side_effect=AssertionError("network request")):
                result = build_deterministic_extraction(seed, fetch, None)
                self.assertTrue(result["extraction_success"])
                self.assertEqual(result["email"], expected)

    def test_unsupported_provider_does_not_fall_back(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "invalid", "OPENROUTER_API_KEY": "secret"}, clear=True):
            with patch("urllib.request.urlopen", side_effect=AssertionError("network request")):
                self.assertEqual(provider_for_task("extraction").generate("system", "prompt").failure, "invalid_configuration")

    def test_extraction_calls_shared_provider(self):
        from src.llm_extraction import _call_llm
        with patch.dict(os.environ, {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test"}, clear=True):
            with patch.object(Provider, "generate", autospec=True, wraps=None) as generate:
                from src.llm.provider import ProviderResult
                generate.return_value = ProviderResult(text="{}")
                self.assertEqual(_call_llm(model="example", system_prompt="s", user_prompt="u", fallback="example", timeout_s=2)[0], "{}")
                generate.assert_called_once()

    def test_openai_compatible_server_executes_extraction(self):
        from src.llm_extraction import extract_lead_from_fetch

        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"choices": [{"message": {"content": json.dumps({
                    "business_name": "Fixture Plumbing", "extraction_success": True
                })}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def do_GET(self):
                calls.append(self.path)
                self.send_response(200)
                self.end_headers()
            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        env = {"LLM_PROVIDER": "openai-compatible", "LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", "LLM_MODEL": "fixture"}
        fetch = FetchResult("https://example.com", "https://example.com", True, 200, "<p>Fixture Plumbing</p>", "Fixture Plumbing", None)
        with patch.dict(os.environ, env, clear=True):
            result = extract_lead_from_fetch(fetch)
        self.assertEqual(result.lead.business_name, "Fixture Plumbing")
        self.assertEqual(calls, ["/v1/chat/completions"])

    def test_chat_calls_shared_provider(self):
        from src.chat.response import ResponseGenerator
        from src.llm.provider import ProviderResult
        from tests.chat_fixtures import FakeLLMBackend, chat_config
        from tests.test_chat_response import context_for, route, INTEL

        generator = ResponseGenerator(FakeLLMBackend("Fixture"), chat_config(llm_backend="ollama"))
        with patch.object(Provider, "generate", autospec=True, return_value=ProviderResult(text="Joe's Pizzeria is a lead.")) as generate:
            generator.generate(route(), context_for((1, INTEL)))
        generate.assert_called_once()

    def test_chat_shared_provider_uses_configured_local_server(self):
        from src.chat.llm import get_backend
        from src.chat.response import ResponseGenerator
        from tests.chat_fixtures import chat_config
        from tests.test_chat_response import context_for, route, INTEL
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"choices": [{"message": {"content": "Joe's Pizzeria is a lead."}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        config = chat_config(llm_backend="openai", openai_compatible_base_url=f"http://127.0.0.1:{server.server_port}/v1")
        result = ResponseGenerator(get_backend(config), config).generate(route(), context_for((1, INTEL)))
        self.assertIn("Joe's Pizzeria is a lead.", result.answer)
        self.assertEqual(calls, ["/v1/models", "/v1/chat/completions"])

    def test_invalid_response_and_timeout_report_failure(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/slow/"):
                    time.sleep(1.5)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"not json")
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        for path in ("invalid", "slow"):
            with self.subTest(path=path):
                provider = Provider("openai-compatible", "fixture", f"http://127.0.0.1:{server.server_port}/{path}", timeout=1)
                self.assertEqual(provider.generate("system", "user").failure, "unavailable")


if __name__ == "__main__":
    unittest.main()
