from __future__ import annotations

import json
import sys
import types
import unittest
from unittest.mock import patch

from src.chat.safety import contains_numeric_claim
from src.llm_extraction import _parse_and_validate, ground_extraction_in_source
from src.search.embedding import SentenceTransformersEmbedder


class StructuredGroundingTests(unittest.TestCase):
    def test_invalid_types_do_not_become_contact_strings(self):
        for field, value in (("email", {"value": "owner@example.com"}),
                             ("phone", ["1234567890"]),
                             ("business_name", 123),
                             ("extraction_success", "true")):
            with self.subTest(field=field):
                lead = _parse_and_validate(json.dumps({field: value}), "https://example.com")
                self.assertFalse(lead.extraction_success)
                self.assertIsNone(lead.email)
                self.assertIsNone(lead.phone)
                self.assertIsNone(lead.business_name)

    def test_unsupported_commercial_claim_fails_validation(self):
        lead = _parse_and_validate(json.dumps({"business_name": "Acme", "revenue": 1000,
                                               "extraction_success": True}), "https://example.com")
        self.assertFalse(lead.extraction_success)
        self.assertIsNone(lead.business_name)

    def test_identity_and_email_must_be_complete_matches(self):
        lead = _parse_and_validate(json.dumps({"business_name": "Acme", "email": "ann@example.com",
                                               "extraction_success": True}), "https://example.com")
        result = ground_extraction_in_source(lead, "https://example.com",
                                             "AcmeFake: joann@example.com")
        self.assertIsNone(result.business_name)
        self.assertIsNone(result.email)

    def test_common_spelled_quantities_and_fractions_trigger_fallback(self):
        for text in ("Acme has twenty employees", "Acme has a dozen staff",
                     "Acme has ½ of the market", "Acme has thirty-five customers"):
            with self.subTest(text=text):
                self.assertTrue(contains_numeric_claim(text))
        self.assertFalse(contains_numeric_claim("Acme offers web design."))

    def test_optional_embeddings_load_only_local_files_even_on_fallback(self):
        calls = []

        def load(model, **kwargs):
            calls.append((model, kwargs))
            if model == "missing":
                raise OSError("not cached")
            return object()

        module = types.ModuleType("sentence_transformers")
        module.SentenceTransformer = load
        with patch.dict(sys.modules, {"sentence_transformers": module}):
            SentenceTransformersEmbedder("missing", fallback_model="cached")
        self.assertEqual([name for name, _ in calls], ["missing", "cached"])
        for _, kwargs in calls:
            self.assertTrue(kwargs["local_files_only"])
            self.assertFalse(kwargs["trust_remote_code"])


if __name__ == "__main__":
    unittest.main()
