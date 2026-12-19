from __future__ import annotations

import unittest
from unittest.mock import patch

from src.search.search_service import SearchService
from src.services.refresh import refresh_workspace
from src.storage.search import get_embedding_row, leads_intelligence
from tests.search_fixtures import SearchTestDb, test_config


class RefreshTests(unittest.TestCase):
    def test_rescore_and_index_are_atomic_and_scoped(self):
        fixture = SearchTestDb()
        self.addCleanup(fixture.close)
        db = fixture.connection
        lid = fixture.add_lead(name="Woodland", website="https://woodland.test", score=999)
        fixture.add_seo(lid)
        fixture.add_visual(lid)
        other = fixture.add_lead(name="Other", website="https://another.test", score=998)
        db.execute("UPDATE leads SET workspace_id='other' WHERE id=?", (other,))
        db.commit()
        service = SearchService(fixture.path, config=test_config(vector_store="sqlite"))
        with patch("src.storage.search.upsert_embedding", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                refresh_workspace(service)
        self.assertEqual(leads_intelligence(db)[lid]["lead"]["score"], 999)
        self.assertIsNone(get_embedding_row(db, lid))
        previous = None
        for _ in range(2):
            self.assertEqual(refresh_workspace(service).indexed, 1)
            item = leads_intelligence(db)[lid]
            record = get_embedding_row(db, lid)
            score = item["score"]["final_score"]
            self.assertLessEqual(score, 100)
            self.assertEqual(score, item["lead"]["score"])
            self.assertEqual(score, record["metadata"]["lead_score"])
            self.assertIn(f"SCORING: {score}/100", record["document_text"])
            if previous:
                self.assertEqual(previous, record["document_hash"])
            previous = record["document_hash"]
        self.assertEqual(leads_intelligence(db)[other]["lead"]["score"], 998)
        self.assertIsNone(get_embedding_row(db, other))
