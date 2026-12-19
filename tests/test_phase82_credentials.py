from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from src.llm.openai_responses import OpenAIHTTPError, _api_key


class ProviderCredentialIsolationTests(unittest.TestCase):
    def test_groq_never_falls_back_to_openrouter_credentials(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "groq", "OPENROUTER_API_KEY": "unrelated-secret"}, clear=True):
            with self.assertRaises(RuntimeError):
                _api_key()

    def test_openai_compatible_uses_explicit_generic_key(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai-compatible", "LLM_API_KEY": "local-secret"}, clear=True):
            self.assertEqual(_api_key(), "local-secret")

    def test_server_error_message_does_not_expose_response_body(self):
        error = OpenAIHTTPError(401, "secret-token-and-private-data")
        self.assertNotIn("secret-token-and-private-data", str(error))
