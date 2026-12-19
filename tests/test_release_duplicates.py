from __future__ import annotations

import sqlite3
import unittest
from dataclasses import replace

from src.storage.db import init_db
from src.storage.leads import LeadUpsert, upsert_lead


class DuplicateBenchmark(unittest.TestCase):
    def test_labeled_pairs(self):
        seed = LeadUpsert("https://acme.test", business_name="Acme Plumbing", city="Austin",
                          state="TX", address="1 Main", category="plumber")
        no_site = replace(seed, website_url=None)
        osm = replace(seed, osm_type="node", osm_id="101")
        pairs = [
            (True, seed, seed),
            (True, seed, replace(seed, website_url="http://www.acme.test/?ref=abc")),
            (True, seed, replace(seed, business_name="  ACME  plumbing ")),
            (True, seed, replace(seed, website_url="https://new.test")),
            (True, no_site, seed),
            (True, no_site, no_site),
            (True, osm, replace(osm, business_name="New Name", website_url=None)),
            (True, seed, replace(seed, business_name="Acme Plumbing LLC")),
            (True, seed, replace(seed, website_url="https://acme.test/contact")),
            (False, seed, replace(seed, address="2 Main")),
            (False, seed, replace(seed, city="Dallas")),
            (False, seed, replace(seed, state="MN")),
            (False, seed, replace(seed, business_name="Neighbor")),
            (False, no_site, replace(no_site, address="2 Main")),
            (False, osm, replace(osm, osm_type="way")),
            (False, osm, replace(osm, osm_id="102")),
            (False, replace(seed, postal_code="78701"), replace(seed, postal_code="78702")),
        ]
        tp = fp = fn = 0
        for same, first, second in pairs:
            db = sqlite3.connect(":memory:")
            try:
                db.row_factory = sqlite3.Row
                init_db(db)
                matched = upsert_lead(db, first) == upsert_lead(db, second)
            finally:
                db.close()
            tp += same and matched
            fp += not same and matched
            fn += same and not matched
        # Two likely aliases lack sufficient evidence for an automatic merge.
        self.assertEqual(fp, 0)
        self.assertGreaterEqual(tp, 7)
        self.assertLessEqual(fn, 2)
