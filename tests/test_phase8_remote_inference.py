from __future__ import annotations

import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.llm import trusted_transport as transport
from src.llm.openai_responses import create_response


class RemoteInferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.cert = Path(cls.temp.name) / "cert.pem"
        key = Path(cls.temp.name) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(cls.cert), "-days", "1",
                        "-subj", "/CN=inference.test", "-addext", "subjectAltName=DNS:inference.test"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.hits = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                cls.hits.append((self.path, b"", self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                cls.hits.append((self.path, body, self.headers.get("Authorization")))
                if self.path == "/redirect":
                    self.send_response(307)
                    self.send_header("Location", "/stolen")
                    self.end_headers()
                    return
                if b'"chat-model"' in body:
                    answer = "Acme offers web design."
                elif b'"pipeline-model"' in body:
                    answer = json.dumps({"business_name": "Fixture Plumbing", "email": "hello@fixture.test", "extraction_success": True})
                else:
                    answer = "fixture response"
                result = {"message": {"content": answer}} if self.path == "/api/chat" else {"choices": [{"message": {"content": answer}}]}
                payload = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            def log_message(self, *args):
                pass
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def setUp(self):
        self.hits.clear()
        transport._requests = transport._active = 0
        self.origin = f"https://inference.test:{self.server.server_port}"
        self.env = {"AI_REMOTE_DATA_CONSENT": "1", "AI_REMOTE_ALLOWED_ORIGINS": self.origin,
                    "SSL_CERT_FILE": str(self.cert), "AI_MAX_REQUESTS": "10",
                    "LLM_PROVIDER": "openai-compatible", "LLM_BASE_URL": self.origin,
                    "LLM_API_KEY": "fixture-secret"}

    def remote(self, path="/v1", body=b"test"):
        request = urllib.request.Request(self.origin + path, data=body, method="POST")
        return transport.open_inference(request, timeout=3)

    def test_real_tls_pinned_transport_and_extraction_provider(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]) as dns, \
             patch.object(transport, "_is_public_ip", return_value=True):
            @transport.single_user_inference
            def execute():
                return create_response(model="fixture", system_prompt="system", user_prompt="business")
            text, _, _ = execute()
        self.assertEqual(text, "fixture response")
        self.assertEqual(len(self.hits), 1)
        self.assertEqual(self.hits[0][2], "Bearer fixture-secret")
        dns.assert_called_once_with("inference.test")

    def test_no_context_or_revoked_consent_sends_nothing(self):
        with patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(transport.InferenceBoundaryError):
                self.remote()
            with patch.dict(os.environ, {"AI_REMOTE_DATA_CONSENT": "0"}):
                with self.assertRaises(transport.InferenceBoundaryError):
                    transport.single_user_inference(self.remote)()
        self.assertEqual(self.hits, [])

    def test_mixed_dns_and_non_https_rejected_before_connect(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["8.8.8.8", "127.0.0.1"]):
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(self.remote)()
        self.assertEqual(self.hits, [])

    def test_private_server_requires_exact_ip_authorization(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["10.1.2.3"]):
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(transport._remote_target)(self.origin)
            with patch.dict(os.environ, {"AI_REMOTE_PRIVATE_IPS": "10.1.2.3"}):
                self.assertEqual(transport.single_user_inference(transport._remote_target)(self.origin)[2], "10.1.2.3")
        with patch.dict(os.environ, {**self.env, "AI_REMOTE_PRIVATE_IPS": "169.254.169.254"}, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["169.254.169.254"]):
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(transport._remote_target)(self.origin)

    def test_non_https_origin_is_rejected_even_if_allowlisted(self):
        url = "http://inference.test:8080/v1"
        with patch.dict(os.environ, {**self.env, "AI_REMOTE_ALLOWED_ORIGINS": "http://inference.test:8080"}, clear=True):
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(transport._remote_target)(url)

    def test_tls_verification_and_no_redirect(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
             patch.object(transport, "_is_public_ip", return_value=True):
            with patch.dict(os.environ, {"SSL_CERT_FILE": "/dev/null"}):
                with self.assertRaises(Exception):
                    transport.single_user_inference(self.remote)()
            with self.assertRaises(urllib.error.HTTPError) as error:
                transport.single_user_inference(self.remote)("/redirect")
            error.exception.close()
        self.assertEqual([hit[0] for hit in self.hits], ["/redirect"])

    def test_dns_change_is_revalidated_for_each_connection(self):
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", side_effect=[["127.0.0.1"], ["169.254.169.254"]]), \
             patch.object(transport, "_is_public_ip", side_effect=lambda ip: ip == "127.0.0.1"):
            with transport.single_user_inference(self.remote)() as response:
                self.assertEqual(response.status, 200)
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(self.remote)()
        self.assertEqual(len(self.hits), 1)

    def test_tls_hostname_mismatch_is_rejected(self):
        wrong = f"https://wrong.test:{self.server.server_port}"
        with patch.dict(os.environ, {**self.env, "AI_REMOTE_ALLOWED_ORIGINS": wrong}, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
             patch.object(transport, "_is_public_ip", return_value=True):
            request = urllib.request.Request(wrong + "/v1", data=b"test")
            with self.assertRaises(urllib.error.URLError):
                transport.single_user_inference(transport.open_inference)(request, timeout=3)
        self.assertEqual(self.hits, [])

    def test_request_and_concurrency_budgets(self):
        with patch.dict(os.environ, {**self.env, "AI_MAX_REQUESTS": "1", "AI_MAX_CONCURRENCY": "1"}, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
             patch.object(transport, "_is_public_ip", return_value=True):
            response = transport.single_user_inference(self.remote)()
            try:
                with self.assertRaises(transport.InferenceBoundaryError):
                    transport.single_user_inference(self.remote)()
            finally:
                response.close()
            with self.assertRaises(transport.InferenceBoundaryError):
                transport.single_user_inference(self.remote)()
        self.assertEqual(len(self.hits), 1)

    def test_real_sqlite_chat_and_revoked_consent_fallback(self):
        from src.chat.base import ChatMode
        from src.chat.service import ChatService
        from tests.chat_fixtures import SearchTestDb, chat_config

        db = SearchTestDb()
        self.addCleanup(db.close)
        db.add_lead(name="Acme", website="https://acme.example", category="Web design")
        config = chat_config(llm_backend="openai", openai_compatible_base_url=self.origin,
                             openai_compatible_model="chat-model", openai_compatible_api_key="fixture-secret")
        with patch.dict(os.environ, self.env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
             patch.object(transport, "_is_public_ip", return_value=True):
            result = ChatService(db.path, config=config).ask("show leads")
            self.assertEqual(result.mode, ChatMode.RAG)
            self.assertEqual(result.answer, "Acme offers web design.")
            self.assertEqual(len(self.hits), 2)
            with patch.dict(os.environ, {"AI_REMOTE_DATA_CONSENT": "0"}):
                result = ChatService(db.path, config=config).ask("show leads")
                self.assertEqual(result.mode, ChatMode.RETRIEVAL_SUMMARY)
            self.assertEqual(len(self.hits), 2)

    def test_real_sqlite_pipeline_with_authorized_remote_extraction(self):
        import logging
        from src.net.url_guard import resolve_public_target, validate_public_http_url
        from src.scraping.engine_router import UniversalFetcher
        from src.services.pipeline_service import run_pipeline
        from src.storage.db import connect, init_db
        from src.url_loader import SeedRow

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'<html><title>Fixture Plumbing</title><h1>Fixture Plumbing</h1><a href="mailto:hello@fixture.test">Email</a></html>'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(site.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(site.shutdown)
        base = f"http://127.0.0.1:{site.server_port}"
        def policy(url, **kwargs):
            return url if url.startswith(base + "/") else validate_public_http_url(url, **kwargs)
        def target(url):
            return (url, "127.0.0.1", site.server_port) if url.startswith(base + "/") else resolve_public_target(url)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "leads.sqlite"
            connection = connect(db_path)
            try:
                init_db(connection)
                seed = SeedRow("Fixture Plumbing", "plumber", base + "/", "Austin", "TX")
                env = {**self.env, "LLM_MODEL": "pipeline-model"}
                with patch.dict(os.environ, env, clear=True), \
                     patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "openai-compatible"), \
                     patch("src.scraping.engine_router.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.resolve_public_target", side_effect=target), \
                     patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
                     patch.object(transport, "_is_public_ip", return_value=True):
                    run_pipeline(connection, logging.getLogger("test.phase8.remote"), [seed], no_crawl=True,
                                 no_enrichment=True, min_score_export=0, export_dir=Path(tmp), db_path=db_path,
                                 fetcher_factory=lambda: UniversalFetcher(engine="http"))
                row = connection.execute("SELECT business_name, email, extraction_success FROM leads").fetchone()
                self.assertEqual(tuple(row), ("Fixture Plumbing", "hello@fixture.test", 1))
                self.assertEqual(len(self.hits), 1)
                self.assertEqual(self.hits[0][0], "/chat/completions")
            finally:
                connection.close()

    def test_remote_ollama_uses_same_authorized_tls_transport(self):
        env = {**self.env, "LLM_PROVIDER": "ollama", "OLLAMA_BASE_URL": self.origin + "/v1"}
        with patch.dict(os.environ, env, clear=True), \
             patch.object(transport, "_default_resolver", return_value=["127.0.0.1"]), \
             patch.object(transport, "_is_public_ip", return_value=True):
            @transport.single_user_inference
            def execute():
                return create_response(model="fixture", system_prompt="system", user_prompt="business")
            text, _, _ = execute()
        self.assertEqual(text, "fixture response")
        self.assertEqual(self.hits[0][0], "/v1/chat/completions")
