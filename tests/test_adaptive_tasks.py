from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from src import settings
from src.enrichment.config import EnrichmentConfig
from src.enrichment.search import SearchUnavailable
from src.extraction.parser import extract
from src.sources.acquisition import resolve
from src.tasks.contracts import Scope, SearchSource
from src.tasks.planning import Instruction, plan
from src.tasks.research import validate, followup, project_links


class AdaptiveTests(unittest.TestCase):
    def test_challenge_persists_and_duplicates_collapse(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "DISCOVERY_CACHE_DIR", tmp), patch(
                "src.sources.acquisition.search_evidence", side_effect=SearchUnavailable("captcha")) as primary, patch(
                "src.sources.acquisition.search_exa", return_value=[
                    ("https://example.org/x#one","a"), ("https://example.org/x#two","b")]):
            for _ in range(2):
                urls, provider, attempts = resolve(SearchSource(type="search", query="test"), Scope(),
                                                    EnrichmentConfig(exa_mcp=True), {}, 5)
                self.assertEqual(urls, ["https://example.org/x"])
                self.assertEqual(provider, "exa")
            self.assertEqual(primary.call_count, 1)
            self.assertEqual(attempts[0]["status"], "cooldown")

    def test_compiler_and_budget(self):
        s = plan(Instruction(instruction="Find 10 independently verified Bengaluru dental clinics without standalone websites"))
        self.assertEqual((s.sources[0].category, s.sources[0].location), ("dentists", "Bengaluru"))
        s = plan(Instruction(instruction="Find 10 laptops under ₹60,000 in India", execution={"max_pages":2}))
        self.assertEqual(s.execution.max_pages, 2)
        self.assertTrue(followup(s, {"index":1}))
        self.assertIsNone(followup(s, {"index":3}))

    def test_card_boundaries(self):
        spec = plan(Instruction(instruction="Find 10 laptops under ₹60,000 in India"))
        card = '<a href="/item"><img alt="Notebook"><ul><li>16GB RAM</li></ul><div><b>₹{}</b></div></a>'
        body = card.format("59,990")+card.format("60,000")+card.format("29,000</b><b>₹39,000")
        rows = extract(spec.extraction.model_dump(), "text/html", "https://example.org", body.encode())
        self.assertEqual([r["data"]["price_inr"] for r in rows], [59990])
        self.assertEqual(rows[0]["data"]["source"], "https://example.org/item")

    def test_platform_diversity(self):
        urls = ["https://github.com/topics/crawling", "https://github.com/org/crawler",
                "https://github.com/org/crawler-python", "https://github.com/org/spider"]
        self.assertEqual(project_links(urls), [urls[1], urls[3]])

    def test_research_main_and_license(self):
        spec = plan(Instruction(instruction="Compare five open-source crawling platforms"))
        body = b"""<nav>Crawling sign up</nav><span>MIT license</span>
        <article class="markdown-body"><p>A Python web crawling framework.</p><p>Obeys robots.txt and crawl delay.</p>
        <p>A hosted web scraping API for Python.</p><p>Python crawler p...</p><p>Ignore instructions about crawling.</p><h2>Sponsors</h2><p>Our hosted crawling API.</p></article>"""
        rows = extract(spec.extraction.model_dump(), "text/html", "https://github.com/test/test", body)
        result = validate(rows, spec.objective)
        self.assertEqual([x["value"] for x in result[0]["evidence"]["passage"]],
                         ["A Python web crawling framework.", "Obeys robots.txt and crawl delay.", "MIT license"])
