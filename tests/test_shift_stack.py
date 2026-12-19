"""Offline unit tests covering Phases S1-S6 stack upgrades."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from src.contact.recovery import extract_phone_candidates
from src.discovery.base import get_provider
from src.discovery.cache import DiskCache
from src.discovery.models import DiscoveryQuery
from src.discovery.nominatim import GeocodeResult
from src.discovery.overture import OvertureProvider, query_duckdb_overture
from src.enrichment.config import EnrichmentConfig
from src.enrichment.search import search_web
from src.fingerprinting.detector import TechnologyDetector, build_site_evidence
from src.fingerprinting.webappanalyzer import convert_webappanalyzer_dict
from src.llm import openai_responses
from src.llm_extraction import _sanitize_phone
from src.scraping.browser_fetch import (
    _browser_candidates,
    _needs_browser_render,
    http_fast_fetch,
)
from src.scraping.content_extractor import parse_page
from src.search.config import SearchConfig
from src.search.embedding import FastEmbedder, get_embedder
from src.search.query import SearchQuery
from src.search.search_service import SearchService
from src.search.vector_store import SqliteVectorStore, get_vector_store
from src.storage import search as search_storage
from src.visual.config import VisualConfig
from src.visual.layout import LayoutMetrics
from src.visual.signals import (
    SIGNAL_BROKEN_IMAGES,
    SIGNAL_LOW_CONTRAST,
    SIGNAL_SMALL_FONT,
    detect_signals,
)
from tests.search_fixtures import SearchTestDb, test_config


class TestPhaseS1Parsing(unittest.TestCase):
    def test_phonenumbers_sanitization_and_recovery(self) -> None:
        self.assertEqual(_sanitize_phone("(512) 555-0194"), "(512) 555-0194")
        self.assertIsNone(_sanitize_phone("78701"))
        self.assertIsNone(_sanitize_phone("192.168.1.1"))

        html = (
            "<html><body><p>Call us at (512) 555-0142 or "
            "visit Austin TX 78701, copyright 2020-2026</p></body></html>"
        )
        phones = [c.value for c in extract_phone_candidates(html)]
        self.assertIn("(512) 555-0142", phones)
        self.assertNotIn("78701", phones)

    def test_lexbor_and_trafilatura_clean_text(self) -> None:
        html = (
            "<html><head><title>Acme Plumbing</title></head><body>"
            "<nav><a href='/'>Home</a> <a href='/contact'>Contact</a></nav>"
            "<main><h1>Licensed Plumbers in Austin</h1>"
            "<p>Fast 24/7 emergency pipe repair, leak detection, and water heater "
            "installation across Central Texas with transparent upfront pricing.</p>"
            "</main><footer>Copyright 2026</footer></body></html>"
        )
        page = parse_page(html, "https://acmeplumb.example")
        self.assertIn("Licensed Plumbers in Austin", page.text)
        self.assertIn("emergency pipe repair", page.text)


class TestPhaseS2BrowserAndFastPath(unittest.TestCase):
    def test_browser_candidates_order(self) -> None:
        self.assertEqual(
            [name for name, _ in _browser_candidates("auto")],
            ["patchright", "playwright"],
        )
        self.assertEqual(
            [name for name, _ in _browser_candidates("playwright")],
            ["playwright"],
        )
        self.assertEqual(
            [name for name, _ in _browser_candidates("patchright")],
            ["patchright"],
        )

    def test_needs_browser_render_heuristics(self) -> None:
        self.assertTrue(_needs_browser_render(403, "Forbidden", "Forbidden"))
        self.assertTrue(_needs_browser_render(200, "Checking your browser", "Just a moment"))
        self.assertTrue(
            _needs_browser_render(200, '<html><body><div id="root"></div></body></html>', "")
        )
        rich_text = "word " * 40
        self.assertFalse(
            _needs_browser_render(200, f"<html><body><p>{rich_text}</p></body></html>", rich_text)
        )

    def test_http_fast_fetch_blocks_private_host(self) -> None:
        res = asyncio.run(http_fast_fetch("http://127.0.0.1/secret"))
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.success)

    def test_http_fast_fetch_success_with_mock_curl(self) -> None:
        body = "<html><body><h1>Austin Bakery</h1><p>" + ("Fresh bread daily. " * 20) + "</p></body></html>"
        from src.net.limited_http import LimitedResponse

        with (
            patch("src.net.limited_http.bounded_get", return_value=LimitedResponse(
                200, {"content-type": "text/html; charset=utf-8"}, body.encode(),
                len(body.encode()), len(body.encode()))),
            patch(
                "src.scraping.browser_fetch.validate_public_http_url",
                side_effect=lambda u, **kwargs: u,
            ),
        ):
            res = asyncio.run(http_fast_fetch("https://example.com"))
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.success)
        self.assertIn("Austin Bakery", res.text or "")


class TestPhaseS3EnrichmentAndWebappanalyzer(unittest.TestCase):
    def test_webappanalyzer_converter_and_new_signatures(self) -> None:
        techs = convert_webappanalyzer_dict(
            {
                "CustomShop": {
                    "cats": [6],
                    "html": [r"custom-shop-widget\;confidence:80"],
                    "scripts": [r"cdn\.customshop\.test/v(\d+)\.js\;version:\1"],
                }
            }
        )
        self.assertEqual(len(techs), 1)
        self.assertEqual(techs[0].category, "shopping")
        self.assertGreaterEqual(len(techs[0].signals), 2)

        detector = TechnologyDetector()
        evidence = build_site_evidence(
            html=(
                '<html><body class="elementor-page">'
                '<script src="https://assets.calendly.com/assets/external/widget.js"></script>'
                "</body></html>"
            )
        )
        result = detector.detect(evidence, site_url="https://example.com")
        names = {d.name for d in result.detections}
        self.assertIn("Elementor", names)
        self.assertIn("Calendly", names)

    def test_searxng_and_ddgs_search_backends(self) -> None:
        query = "Acme Coffee Austin TX cafe"

        class _FakeUrlopenResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self, n: int = -1) -> bytes:
                del n
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        cfg_searx = EnrichmentConfig(
            search_backend="searxng",
            searxng_url="http://localhost:8080",
            max_search_results=5,
        )
        with patch(
            "urllib.request.urlopen",
            return_value=_FakeUrlopenResp(
                {"results": [{"url": "https://acmecoffee.example/menu"}]}
            ),
        ):
            urls = search_web(query, cfg_searx)
        self.assertEqual(urls, ["https://acmecoffee.example/menu"])

        class _FakeDDGS:
            def text(self, query: str, max_results: int = 5):
                del query, max_results
                return [{"href": "https://acmeroasters.example/"}]

        cfg_ddgs = EnrichmentConfig(search_backend="ddgs", max_search_results=5)
        with patch("src.enrichment.search.DDGS", _FakeDDGS):
            urls_ddgs = search_web(query, cfg_ddgs)
        self.assertEqual(urls_ddgs, ["https://acmeroasters.example/"])


class TestPhaseS4OvertureDiscovery(unittest.TestCase):
    def test_overture_provider_registered(self) -> None:
        provider = get_provider("overture")
        self.assertEqual(provider.name, "overture")

    def test_modern_taxonomy_geography_and_missing_sites(self):
        from src.discovery.discovery import discover_to_seeds

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "places.parquet")
            with duckdb.connect() as con:
                con.execute(f"""
                  COPY (SELECT i AS id, {{'primary': 'Ace Plumbing'}} AS names,
                    {{'primary': if(i=6, 'dentist', 'plumbing'), 'hierarchy': ['services'],
                     'alternates': ['repair']}} AS taxonomy, 'home_service' AS basic_category,
                    if(i=3, NULL, ['https://www.example.org']) AS websites,
                    ['123'] AS phones, ['a@example.org'] AS emails,
                    [{{'freeform': i::VARCHAR, 'locality': if(i=4,'Dallas','Austin'),
                      'country': if(i=5,'CA','US')}}] AS addresses,
                    0.95 AS confidence, 'open' AS operating_status,
                    {{'xmin': if(i=7, -80, -97), 'xmax': -97, 'ymin': 30, 'ymax': 30}} AS bbox
                    FROM range(1,8) r(i)) TO '{path}' (FORMAT PARQUET)
                """)
            provider = OvertureProvider(parquet_path=path, cache=DiskCache(Path(tmp), ttl_hours=1))
            place = GeocodeResult(30,-97,(29,-98,31,-96),"Austin","US","1",
                                  {"address": {"country_code":"us"}})
            with patch("src.discovery.overture.geocode", return_value=place), \
                    patch("src.discovery.discovery.get_provider", return_value=provider):
                query = [DiscoveryQuery("plumbers", "Austin, TX")]
                seeds = discover_to_seeds(query, provider="overture", limit=25, raise_on_error=True)
                self.assertEqual([s.address for s in seeds], ["1", "2", "3"])
                self.assertEqual(seeds[0].url, seeds[1].url)
                self.assertIsNone(seeds[2].url)
                self.assertEqual((seeds[2].email, seeds[2].phone, seeds[2].latitude, seeds[2].longitude),
                                 ("a@example.org", "123", 30, -97))
                self.assertEqual(len(provider.search(query[0], limit=1)), 1)
                with patch.object(provider, "_query_fn", side_effect=AssertionError("cache miss")):
                    self.assertEqual(len(provider.search(query[0], limit=25)), 3)

    def test_only_intersecting_official_partitions_are_read(self):
        from src.discovery.overture import _place_files
        from src.discovery.base import ProviderError

        release = "2026-11-18.0"
        root = f"https://stac.overturemaps.org/{release}/places/place/"
        asset = f"https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/{release}/theme=places/type=place/a.parquet"
        bounds = [-100, 28, -90, 34]
        collection = {"links": [{"rel":"item","href":root+key} for key in ("a","b")],
                      "extent":{"spatial":{"bbox":[[], bounds, [10,11,12,13]]}}}
        item = {"bbox":bounds, "assets":{"aws":{"href":asset}}}
        with tempfile.TemporaryDirectory() as tmp, patch("src.discovery.overture.DISCOVERY_CACHE_DIR",Path(tmp)), \
                patch("src.discovery._http.HttpBackoff.get_json", side_effect=[collection,item]) as get:
            self.assertEqual(_place_files(release,29,-98,31,-96),[asset])
            self.assertEqual(get.call_count,2)
            self.assertEqual(get.call_args.args[0],root+"a")
            with self.assertRaises(ProviderError):
                query_duckdb_overture(parquet_path="s3://unused",south=-90,west=-180,north=90,east=180,
                                      category="plumber",min_confidence=0.5,limit=25)

    def test_overture_duckdb_parquet_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pq_path = str(Path(tmpdir) / "places.parquet")
            con = duckdb.connect(":memory:")
            con.execute(
                f"""
                COPY (
                    SELECT
                        'ov-1' AS id,
                        {{'primary': 'Lone Star Plumbing'}} AS names,
                        {{'primary': 'plumber'}} AS categories,
                        ['https://lonestarplumb.example'] AS websites,
                        ['+15125550100'] AS phones,
                        ['hello@lonestarplumb.example'] AS emails,
                        [{{'freeform': '100 Congress Ave', 'locality': 'Austin', 'region': 'TX', 'postcode': '78701', 'country': 'US'}}] AS addresses,
                        0.92 AS confidence,
                        'open' AS operating_status,
                        {{'xmin': -97.75, 'xmax': -97.74, 'ymin': 30.26, 'ymax': 30.27}} AS bbox
                ) TO '{pq_path}' (FORMAT PARQUET)
                """
            )
            con.close()

            rows = query_duckdb_overture(
                parquet_path=pq_path,
                south=30.20,
                west=-97.80,
                north=30.35,
                east=-97.65,
                category="plumber",
                min_confidence=0.5,
                limit=10,
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["name"], "Lone Star Plumbing")

            provider = OvertureProvider(
                parquet_path=pq_path,
                cache=DiskCache(Path(tmpdir) / "cache", ttl_hours=1.0),
            )
            with patch(
                "src.discovery.overture.geocode",
                return_value=GeocodeResult(
                    display_name="Austin, TX",
                    lat=30.267,
                    lon=-97.743,
                    bbox=(30.20, -97.80, 30.35, -97.65),
                    country="US",
                    place_id="test-austin",
                    raw={},
                ),
            ):
                results = provider.search(
                    DiscoveryQuery(category="plumber", location="Austin, TX")
                )
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].business_name, "Lone Star Plumbing")
            self.assertEqual(results[0].city, "Austin")
            self.assertEqual(results[0].source, "overture")


class TestPhaseS5SearchUpgrades(unittest.TestCase):
    def test_fastembed_mocked_and_store_fallback(self) -> None:
        class _FakeTextEmbedding:
            def __init__(self, model_name: str, **kwargs):
                del kwargs
                self.model_name = model_name
                self.embedding_size = 4

            def embed(self, docs, batch_size: int = 32):
                del batch_size
                return [[3.0, 4.0, 0.0, 0.0] for _ in docs]

        fake_mod = types.SimpleNamespace(TextEmbedding=_FakeTextEmbedding)
        with patch.dict("sys.modules", {"fastembed": fake_mod}):
            embedder = get_embedder(
                SearchConfig(embedder="fastembed", embedding_model="bge-small-en-v1.5")
            )
            self.assertIsInstance(embedder, FastEmbedder)
            self.assertTrue(embedder.name.startswith("fastembed:BAAI/bge-small-en-v1.5"))
            vec = embedder.embed_one("plumber in austin")
            self.assertAlmostEqual(vec[0], 0.6, places=5)
            self.assertAlmostEqual(vec[1], 0.8, places=5)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = get_vector_store(SearchConfig(vector_store="sqlite"), Path(tmpdir) / "t.sqlite")
            self.assertIsInstance(store, SqliteVectorStore)

    def test_fts5_bm25_search_and_sync(self) -> None:
        db = SearchTestDb()
        try:
            db.add_lead(
                name="Summit Roofing LLC",
                website="https://summitroof.example",
                category="Roofer",
                city="Denver",
                state="CO",
            )
            db.add_lead(
                name="Valley Bakery",
                website="https://valleybakery.example",
                category="Bakery",
                city="Austin",
                state="TX",
            )
            service = SearchService(db.path, config=test_config())
            service.index_run(db.run_id)

            with service._connect() as conn:
                fts_hits = search_storage.search_fts(conn, ["roofing", "denver"])
            self.assertIsNotNone(fts_hits)
            assert fts_hits is not None
            self.assertEqual([h["lead_id"] for h in fts_hits], [1])

            results = service.search(SearchQuery(text="roofing", mode="keyword"))
            self.assertEqual([r.business_name for r in results], ["Summit Roofing LLC"])
        finally:
            db.close()


class TestPhaseS6VisualAndLLM(unittest.TestCase):
    def test_visual_dom_probes_broken_images_small_font_contrast(self) -> None:
        metrics = LayoutMetrics(
            width=1365,
            height=900,
            ink_ratio=0.18,
            whitespace_ratio=0.82,
            row_variance=0.05,
            region_count=3,
            hero_density=0.22,
            contrast_std=52.0,
            palette=((240, 240, 240), (30, 30, 30), (15, 90, 200)),
            dominant_color=(240, 240, 240),
            dominant_share=0.55,
        )
        probe = {
            "inner_width": 1365,
            "inner_height": 900,
            "scroll_width": 1365,
            "scroll_height": 1400,
            "horizontal_overflow": False,
            "cta_count": 2,
            "broken_images": 2,
            "body_font_px": 10.5,
            "low_contrast_text": 4,
        }
        sigs = detect_signals(metrics, probe, [], "desktop", VisualConfig())
        codes = {sig.name for sig in sigs}
        self.assertIn(SIGNAL_BROKEN_IMAGES, codes)
        self.assertIn(SIGNAL_SMALL_FONT, codes)
        self.assertIn(SIGNAL_LOW_CONTRAST, codes)

    def test_llm_provider_presets_and_ollama_fallback(self) -> None:
        with patch.dict(os.environ, {"LLM_PROVIDER": "groq"}, clear=True):
            self.assertEqual(openai_responses._base_url(), "https://api.groq.com/openai/v1")

        calls: list[str] = []

        def _fake_post(url: str, payload: dict, *, timeout_s: int, api_key=None):
            del payload, timeout_s, api_key
            calls.append(url)
            if "openrouter.ai" in url:
                raise openai_responses.OpenAIHTTPError(429, "rate limit")
            return {
                "choices": [{"message": {"content": '{"business_name":"Fallback Co"}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        with (
            patch.dict(
                os.environ,
                {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key", "LLM_OLLAMA_FALLBACK": "1"},
                clear=True,
            ),
            patch("src.llm.openai_responses._post_json", side_effect=_fake_post),
        ):
            with self.assertRaises(openai_responses.OpenAIHTTPError):
                openai_responses.create_response(
                    model="openrouter/free",
                    system_prompt="sys",
                    user_prompt="usr",
                )
        self.assertEqual(len(calls), 1)

        with (
            patch.dict(os.environ, {"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key"}, clear=True),
            patch("src.llm.openai_responses._post_json", side_effect=_fake_post),
        ):
            with self.assertRaises(openai_responses.OpenAIHTTPError):
                openai_responses.create_response(
                    model="openrouter/free",
                    system_prompt="sys",
                    user_prompt="usr",
                )


if __name__ == "__main__":
    unittest.main()
