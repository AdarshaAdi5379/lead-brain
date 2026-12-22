from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.tasks import assistance
from src.tasks.contracts import ExtractionSchema


class AssistanceTests(unittest.IsolatedAsyncioTestCase):
    def test_minimize_and_deduplicate(self):
        private = "user@example.org +1 123 456 7890 https://example.org/?token=abc password=qwerty"
        safe = assistance.minimize(private)
        for value in ("example.org", "123", "abc", "qwerty"):
            self.assertNotIn(value, safe)
        rows = [("https://a.example/?key=x", [{"value": "One"}]),
                ("https://b.example/", [{"value": "One"}, {"value": "Two"}])]
        self.assertEqual(assistance.passages(rows), [
            dict(quote="One", source="https://a.example/"), dict(quote="Two", source="https://b.example/")])

    def test_incomplete_and_truncated_output(self):
        backend = assistance.BoundedOllama(base_url="http://127.0.0.1", model="fixture")
        output = {"message": {"content": "valid-looking"}}
        self.assertIsNone(backend._extract_text(output))
        self.assertIsNone(backend._extract_text(dict(output, done=True, done_reason="length")))

    async def test_csv_header_only_and_reuse(self):
        state = {}

        @contextmanager
        def transaction():
            yield None, None, state

        store = SimpleNamespace(transaction=transaction)
        schema = ExtractionSchema(fields=[dict(name="city", type="text")])
        spec = SimpleNamespace(extraction=schema)
        with patch.object(assistance, "decide", return_value=assistance.Column(column=0)) as decide:
            for body in (b"Town,Country\nSeattle,US", b"Town,Country\nBoston,US"):
                mapped = await assistance.infer_column(store, spec, body)
                self.assertEqual(mapped.fields[0].extractors[0].path, "Town")
            decide.assert_awaited_once()
            self.assertNotIn("Seattle", decide.call_args.args[4])
            self.assertFalse(schema.fields[0].extractors)
