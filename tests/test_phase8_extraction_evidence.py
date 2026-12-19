from __future__ import annotations

import unittest

from src.extraction_schema import validate_extracted_lead
from src.llm_extraction import ground_extraction_in_source


class ExtractionEvidenceTests(unittest.TestCase):
    def test_unsupported_identity_contact_and_url_are_not_published(self):
        value = validate_extracted_lead({"url": "https://invented.example", "business_name": "Invented Ltd",
            "phone": "+1 512 555 0100", "email": "ceo@example.com", "platform": "wordpress",
            "complexity": "complex", "load_speed": "fast", "extraction_success": True})
        result = ground_extraction_in_source(value, "https://actual.example", "A simple plumbing site.")
        self.assertEqual(result.url, "https://actual.example")
        self.assertIsNone(result.business_name)
        self.assertIsNone(result.phone)
        self.assertIsNone(result.email)
        self.assertEqual(result.platform, "unknown")
        self.assertEqual(result.complexity, "unknown")
        self.assertEqual(result.load_speed, "unknown")

    def test_literal_evidence_can_support_contact(self):
        value = validate_extracted_lead({"url": "https://actual.example", "business_name": "Acme Plumbing",
            "phone": "+1 512 555 0100", "email": "hello@acme.com", "extraction_success": True})
        result = ground_extraction_in_source(value, "https://actual.example",
            "Acme Plumbing — Call +1 (512) 555-0100 or email HELLO@ACME.COM")
        self.assertEqual(result.business_name, "Acme Plumbing")
        self.assertEqual(result.phone, "+1 512 555 0100")
        self.assertEqual(result.email, "hello@acme.com")
