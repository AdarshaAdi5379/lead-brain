from __future__ import annotations

import unittest
import os
import io
import threading
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from src.llm.trusted_transport import InferenceBoundaryError, local_inference_url, open_inference, read_inference_response


class InferenceBoundaryTests(unittest.TestCase):
    def test_external_and_private_destinations_are_denied(self):
        for url in ("https://api.example.com/v1", "http://10.0.0.1:11434", "http://169.254.169.254/", "http://127.1/", "http://localhost.example.com/", "http://127.0.0.1@evil.example/", "http://localhost:0/", "http://local\nhost:11434/"):
            with self.subTest(url=url), self.assertRaises(InferenceBoundaryError):
                local_inference_url(url)

    def test_localhost_is_canonicalized_without_dns(self):
        self.assertEqual(local_inference_url("http://localhost:11434/api/chat"), "http://127.0.0.1:11434/api/chat")

    def test_response_size_is_bounded(self):
        with self.assertRaises(InferenceBoundaryError):
            read_inference_response(io.BytesIO(b"x" * 9), max_bytes=8)
        self.assertEqual(read_inference_response(io.BytesIO(b"x" * 8), max_bytes=8), b"x" * 8)

    def test_blocked_request_never_opens_a_connection(self):
        request = urllib.request.Request("https://api.example.com/v1", data=b"private")
        with patch("urllib.request.build_opener") as opener:
            with self.assertRaises(InferenceBoundaryError):
                open_inference(request, timeout=1)
            opener.assert_not_called()

    def test_cloud_provider_cannot_bypass_policy_using_loopback_proxy(self):
        request = urllib.request.Request("http://127.0.0.1:1234/v1", data=b"private")
        with patch("urllib.request.build_opener") as opener:
            with self.assertRaises(InferenceBoundaryError):
                open_inference(request, timeout=1, provider="openrouter")
            opener.assert_not_called()

    def test_extraction_does_not_send_external_data_without_enforcement(self):
        from src.llm_extraction import _call_llm
        env = {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-secret"}
        with patch.dict(os.environ, env, clear=True), patch("urllib.request.build_opener") as opener:
            with self.assertRaises(InferenceBoundaryError):
                _call_llm(model="test", system_prompt="instructions", user_prompt="business data", fallback="test", timeout_s=1)
            opener.assert_not_called()

    def test_local_redirect_does_not_forward_body_or_credentials(self):
        hits = []
        class Destination(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
            def log_message(self, *args):
                pass
        target = ThreadingHTTPServer(("127.0.0.1", 0), Destination)
        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
                self.end_headers()
            def log_message(self, *args):
                pass
        source = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (target, source)]
        for thread in threads:
            thread.start()
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{source.server_port}/", data=b"private", headers={"Authorization": "Bearer test-secret"})
            with self.assertRaises(urllib.error.HTTPError):
                open_inference(request, timeout=2)
            self.assertEqual(hits, [])
        finally:
            for server in (source, target):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(timeout=2)
