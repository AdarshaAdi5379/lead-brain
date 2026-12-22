from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from api.schemas import DiscoverJobRequest
from src.discovery.qualification import (
    build_followup_query,
    build_identity_query,
    extract_profile_evidence,
    inside,
    is_pending_verification,
    key,
    partition_outcomes,
    qualify,
    revalidate_prospect,
    select,
    target_slots,
)
from src.enrichment.config import EnrichmentConfig
from src.enrichment.search import SearchUnavailable, read_public_page_jina, search_evidence
from src.scraping.browser_fetch import FetchResult
from src.url_loader import SeedRow
from workers.qualification import screen

URL = "https://plumbing.example.com/"
TEXT = "Blue Plumbing Austin 11 Maple Street +15125550123"
SEED = SeedRow("Blue Plumbing", "plumber", None, "Austin", "TX",
               address="11 Maple Street", phone="+15125550123", latitude=1, longitude=1)
PROFILES = [("https://yelp.com/biz/blue", TEXT), ("https://instagram.com/blueplumbing", TEXT)]
AREA = SimpleNamespace(alt_names=["Austin"], boundary_geojson={
    "type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]})
PAGE = FetchResult(URL, URL, True, 200, "<body>Plumbing</body>", TEXT, None)


class QualificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._cache_tmp = tempfile.TemporaryDirectory()
        self._cache_patch = patch("workers.qualification.settings.DISCOVERY_CACHE_DIR", Path(self._cache_tmp.name))
        self._cache_patch.start()

    def tearDown(self):
        self._cache_patch.stop()
        self._cache_tmp.cleanup()

    def test_confidence_projections(self):
        from src.website_status import PROFILE, RETIRED, website_status
        from src.services.export_service import export_intelligence_record
        from api.routes.leads import _summary_item
        from src.services.seed_processor import score_publication
        lead = dict(id=1, website_url=None, phone="5125550100", business_name="Test", category="Dental")
        observation = dict(field="website_assessment", verification_status="observed",
                           method="independent_search", value=PROFILE, source_url=URL)
        scores = []
        for confidence, observations in [
            ("inconclusive", []), ("probable_absence", [observation, observation]),
            ("strong_absence", [dict(observation, method="homepage_check", value=RETIRED[0])]),
        ]:
            intel = dict(lead=lead, observations=observations)
            self.assertEqual(_summary_item(intel)["website_confidence"], confidence)
            self.assertEqual(export_intelligence_record(intel)["website_confidence"], confidence)
            score, _ = score_publication(dict(lead, website_confidence=confidence))
            scores.append(score.dimension_scores["outreach_potential"])
        self.assertLess(scores[0], scores[1])
        self.assertLess(scores[1], scores[2])
        self.assertEqual(website_status(lead, [dict(observation, value=RETIRED[0])]), "inconclusive")
        self.assertEqual(website_status(dict(lead, website_url=URL, extraction_success=True), []), "confirmed_presence")

    def test_schema_and_ratio(self):
        self.assertEqual(DiscoverJobRequest(category="barber", location="Austin").mode, "new_website")
        matches = [dict(kind=kind, seed={"phone": "1", "email": None})
                   for kind in ("new_website", "technical_fix", "redesign") for _ in range(30)]
        # Default new_website mode returns 100% verified no-website prospects (no mandatory 10% existing-site quota).
        default_result = select({"matches": matches}, dict(mode="new_website", limit=25))
        self.assertEqual(len(default_result), 25)
        self.assertTrue(all(item["kind"] == "new_website" for item in default_result))
        for mode, ratio, expected in (("mixed", 90, 23), ("new_website", 90, 25),
                                      ("mixed", 40, 10), ("redesign", 90, 0), ("technical_fix", 90, 0)):
            result = select({"matches": matches}, dict(mode=mode, limit=25, new_percent=ratio))
            self.assertEqual(len(result), 25)
            self.assertEqual(sum(m["kind"] == "new_website" for m in result), expected)
            self.assertTrue(all(mode == "mixed" or item["kind"] == mode for item in result))

    def test_strict_boundary_and_branch_keys(self):
        self.assertTrue(inside(SEED, AREA, "Austin, TX"))
        self.assertFalse(inside(SEED, AREA, "Houston, TX"))
        self.assertFalse(inside(replace(SEED, city="Pflugerville"), AREA, "Austin, TX"))
        self.assertFalse(inside(replace(SEED, longitude=2.0001), AREA, "Austin"))
        self.assertFalse(inside(replace(SEED, longitude=None), AREA, "Austin"))
        self.assertFalse(inside(SEED, None, "Austin"))
        self.assertEqual(key(SEED), key(replace(SEED, url=URL, osm_id="other")))
        self.assertNotEqual(key(SEED), key(replace(SEED, address="12 Maple Street")))

    async def test_uncertainty_rejects(self):
        fetch = AsyncMock()
        for hits in ([], PROFILES[:1], PROFILES + [("https://blueplumbing.example.com", "Blue Plumbing")],
                     [(url, text.replace("Austin", "Miami")) for url, text in PROFILES],
                     [(url, text.replace("5125550123", "5125550124")) for url, text in PROFILES],
                     PROFILES + [("http://localhost", TEXT)]):
            self.assertIsNone((await qualify(SEED, hits, fetch))[0])
        self.assertIsNone((await qualify(replace(SEED, email="hello@blue.example.com"), PROFILES, fetch))[0])
        self.assertIsNone((await qualify(SEED, [(url, text + " Website: blueplumbing.com")
                                               for url, text in PROFILES], fetch))[0])
        fetch.assert_not_awaited()

    async def test_profile_evidence_contacts_and_social_fallback(self):
        for hits in (PROFILES, [PROFILES[0], ("https://bbb.org/blue", TEXT)]):
            match, _ = await qualify(SEED, hits, AsyncMock())
            self.assertEqual(match["kind"], "new_website")
            self.assertIsNone(match["seed"]["url"])
            self.assertGreaterEqual(len(match["seed"]["qualification_evidence"]), 2)
        no_phone = replace(SEED, phone=None)
        hits = [(url, text.split("+")[0]) for url, text in PROFILES]
        match, _ = await qualify(no_phone, hits, AsyncMock())
        self.assertEqual(match["seed"]["verified_social"], PROFILES[1][0])
        match, _ = await qualify(no_phone, [(u, t+" blue@gmail.com") for u, t in PROFILES], AsyncMock())
        self.assertTrue(match["seed"]["phone"])
        self.assertEqual(match["seed"]["email"], "blue@gmail.com")

    async def test_missing_url_discovered_site_blocks_new_website(self):
        for page in (PAGE, None, replace(PAGE, partial=True), replace(PAGE, success=False, status=404),
                     replace(PAGE, status=403, html="This domain is for sale"),
                     replace(PAGE, success=False, status=None, error="timeout"),
                     replace(PAGE, html="<body>Missing mobile viewport</body>")):
            fetch = AsyncMock(return_value=page)
            self.assertIsNone((await qualify(SEED, PROFILES + [(URL, TEXT)], fetch))[0])
            fetch.assert_awaited_once_with(URL)

    async def test_verified_problems(self):
        for html, kind in [
            ("This domain is for sale", "new_website"),
            ("This domain has expired", "new_website"),
            ("Wix.com isn't connected to a website", "new_website"),
            ('<body style="width:1024px">Desktop</body>', "redesign"),
            ('<form action="http://plumbing.example.com/contact"><input type="email"></form>', "technical_fix"),
        ]:
            with self.subTest(html=html):
                page = replace(PAGE, html=html)
                result, reason = await qualify(replace(SEED, url=URL), [(URL, TEXT)], AsyncMock(return_value=page))
                self.assertIsNotNone(result, reason)
                self.assertEqual(result["kind"], kind)
                self.assertEqual(result["seed"]["url"], None if kind == "new_website" else URL)

    def test_challenge_is_not_a_negative_search(self):
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            for status in (202, 200):
                response.status = status
                response.read.return_value = b'<form id="challenge-form"></form>'
                with self.assertRaises(SearchUnavailable):
                    search_evidence("test", EnrichmentConfig())

    async def test_round_resume_accept_and_explicit_expansion(self):
        params = {"mode": "mixed", "location": "Austin", "category": "plumber", "limit": 10, "provider": "auto"}
        execution = MagicMock()
        def save(ws, job, token, state, report, *, release):
            params.update(_screen=state, qualification=report)
            return True
        execution.checkpoint_screen.side_effect = save
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params, "status": "running"}
        runtime.repositories.leads.find_business.return_value = None
        runtime.discovery_fn.return_value = [SEED, SEED, replace(SEED, longitude=5)]
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.search_evidence", side_effect=[SearchUnavailable("restricted"), PROFILES]
        ) as search:
            args = runtime, execution, "ws", "job", "token"
            self.assertIsNone(await screen(*args))
            self.assertEqual(params["qualification"]["checked"], 0)
            params.update(round=1, decision="continue")
            self.assertIsNone(await screen(*args))
            self.assertEqual(params["qualification"]["selected"], 1)
            self.assertEqual(execution.checkpoint_screen.call_args.kwargs["release"], "pause")
            params.update(round=2, decision="expand", location="Houston")
            self.assertIsNone(await screen(*args))
            params.update(round=3, decision="accept")
            self.assertEqual(len(await screen(*args)), 1)
            self.assertEqual(search.call_count, 2)

    async def test_branch_anchors_and_unrelated_search_noise(self):
        hits = [(url, "Blue Plumbing LLC Austin 11 Maple St") for url, _ in PROFILES]
        hits += [("https://example.org", "Austin pro wrestling"),
                 ("https://another.example.org", "Blue Plumbing Austin 101 Elm Rd +15125559999"),
                 ("https://another.example.net/business/blue", TEXT),
                 ("https://bbb.org/blue", TEXT + " Contact support@bbb.org")]
        fetch = AsyncMock()
        match, reason = await qualify(SEED, hits, fetch)
        self.assertIsNotNone(match, reason)
        self.assertIsNone(match["seed"]["email"])
        self.assertEqual(sum(row["field"] == "website_assessment" for row in match["seed"]["qualification_evidence"]), 3)
        fetch.assert_not_awaited()
        # A result that mentions a different branch cannot supply the second profile.
        self.assertIsNone((await qualify(SEED, [hits[0], *hits[2:5]], fetch))[0])

    async def test_ownership_and_mail_require_corroboration(self):
        fetch = AsyncMock(return_value=replace(PAGE, html='<body style="width:1040px">Desktop</body>'))
        listed = replace(SEED, url=URL)
        match, reason = await qualify(listed, [(URL, TEXT), ("https://news.example.org", TEXT)], fetch)
        self.assertEqual(match["kind"], "redesign", reason)
        match, reason = await qualify(listed, [(URL, TEXT), ("https://blueplumbing.example.org", TEXT)], fetch)
        self.assertEqual(reason, "Multiple corroborated or listed sites")
        fetch.assert_awaited_once()
        directory = (PROFILES[0][0], TEXT + " support@advertiser.com")
        match, _ = await qualify(SEED, [directory, PROFILES[1]], fetch)
        self.assertIsNone(match["seed"]["email"])
        for hits in ([(PROFILES[0][0], TEXT + " info@blueplumbing.com"), PROFILES[1]],
                     [(url, text + " info@othercompany.com") for url, text in PROFILES]):
            _, reason = await qualify(SEED, hits, fetch)
            self.assertEqual(reason, "Unresolved business email domain")

    def test_json_engine_incomplete_vs_empty(self):
        config = EnrichmentConfig(searxng_url="http://searxng:8080")
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"results":[],"unresponsive_engines":[]}'
            self.assertEqual(search_evidence("!g plumber", config), [])
            self.assertNotIn("%21", opener.return_value.open.call_args.args[0].full_url)
            for body in (b'{"results":[],"unresponsive_engines":[["engine","timeout"]]}',
                         b'{"results":[],"error":"busy"}', b'{"results":[{}]}', b'[]', b'<html>sorry</html>'):
                response.read.return_value = body
                with self.assertRaises(SearchUnavailable):
                    search_evidence("test", config)
            response.status = 202
            response.read.return_value = b'{"results":[]}'
            with self.assertRaisesRegex(SearchUnavailable, "incomplete"):
                search_evidence("test", config)

    def test_optional_exa_search(self):
        from src.enrichment.search import _exa_results, search_exa
        with self.assertRaisesRegex(SearchUnavailable, "disabled"):
            search_exa("query", EnrichmentConfig())
        def payload(text):
            return {"result": {"content": [{"type": "text", "text": text}]}}
        hits = _exa_results(payload("Title: One\nURL: https://one.com\nHighlights: Address\nTitle: Two\nURL: https://two.com"))
        self.assertEqual(hits[0], ("https://one.com", "One Address"))
        self.assertEqual(len(hits), 2)
        self.assertEqual(_exa_results(payload("No results found.")), [])
        for invalid in ({"result": {"content": []}}, {"error": "rate limit"}, payload("unknown")):
            with self.assertRaises(SearchUnavailable):
                _exa_results(invalid)

    async def test_unmatched_fallback_and_failure_checkpoint(self):
        params = dict(mode="mixed", location="Austin", category="plumber", limit=4, provider="auto")
        execution = MagicMock()
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params}
        runtime.repositories.leads.find_business.return_value = None
        runtime.discovery_fn.return_value = [replace(SEED, url=URL, address="55 East St"), SEED,
                                             replace(SEED, address="12 Maple Street")]
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.from_settings", return_value=EnrichmentConfig(
                searxng_url="http://searxng:8080", exa_mcp=True)
        ), patch("workers.qualification.search_evidence", side_effect=[
            [(URL, "unrelated")], SearchUnavailable("challenge"), SearchUnavailable("HTTP 429")]) as primary, patch(
            "workers.qualification.search_exa", side_effect=[PROFILES, [], SearchUnavailable("limit")]
        ), patch("workers.qualification.asyncio.sleep", new_callable=AsyncMock):
            await screen(runtime, execution, "ws", "job", "token")
        state, report = execution.checkpoint_screen.call_args.args[-2:]
        self.assertEqual([c.args[1].search_backend for c in primary.call_args_list],
                         ["searxng", "searxng", "duckduckgo"])
        self.assertEqual(report["search"]["duckduckgo_failures"], 1)
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["selected"], 1)
        self.assertEqual(report["search"]["searxng_unmatched"], 1)
        self.assertEqual(report["search"]["exa_empty"], 1)
        self.assertEqual(report["search"]["exa_failures"], 1)
        self.assertEqual(state["pending"][0]["url"], URL)
        self.assertEqual(execution.checkpoint_screen.call_args.kwargs["release"], "pause")

    def test_identity_queries_and_outcome_partitioning(self):
        primary_q = build_identity_query(SEED)
        # "plumb" stem is already in "Blue Plumbing", so redundant "plumber" is omitted.
        self.assertNotIn("plumber", primary_q.lower())
        self.assertNotIn("11 maple", primary_q.lower())
        generic = SeedRow("Chase Llc", "plumber", None, "Austin", "TX", phone="+15125550123")
        self.assertIn("plumber", build_identity_query(generic).lower())
        self.assertIn("11 maple", build_followup_query(SEED, primary_q).lower())
        self.assertIn("512-555-0123", build_followup_query(generic, build_identity_query(generic)))
        self.assertTrue(is_pending_verification("Possible website ownership unverified"))
        self.assertTrue(is_pending_verification("Identity or location unverified"))
        self.assertFalse(is_pending_verification("No serious issue verified"))
        pending, confirmed = partition_outcomes({
            "Possible website ownership unverified": 12,
            "Identity or location unverified": 9,
            "No serious issue verified": 10,
            "Multiple corroborated or listed sites": 1,
        })
        self.assertEqual(pending, {
            "Possible website ownership unverified": 12,
            "Identity or location unverified": 9,
        })
        self.assertEqual(confirmed, {
            "No serious issue verified": 10,
            "Multiple corroborated or listed sites": 1,
        })
        self.assertEqual(target_slots({"mode": "mixed", "limit": 25, "new_percent": 90}), (23, 2))

    async def test_directory_recognition_and_non_profile_third_party_isolation(self):
        # Confirmed local directories (like enbizopedia.com / 2findlocal.com / getsquire.com)
        # do not trigger false website-ownership conflicts, while non-profile third-party
        # sites (like zillow.com / comptroller.texas.gov) neither block nor corroborate.
        hits = [
            ("https://enbizopedia.com/biz/blue-plumbing", TEXT),
            ("https://2findlocal.com/b/12345/blue-plumbing-austin", TEXT),
            ("https://zillow.com/homedetails/11-maple", TEXT),
            ("https://comptroller.texas.gov/taxes/blue-plumbing", TEXT),
        ]
        match, reason = await qualify(SEED, hits, AsyncMock())
        self.assertIsNotNone(match, reason)
        self.assertEqual(match["kind"], "new_website")
        # Non-profile third-party sites alone NEVER satisfy the 2-profile corroboration bar.
        only_non_profile = [
            ("https://zillow.com/homedetails/11-maple", TEXT),
            ("https://comptroller.texas.gov/taxes/blue-plumbing", TEXT),
        ]
        self.assertIsNone((await qualify(SEED, only_non_profile, AsyncMock()))[0])
        # Genuine brand domain remains unresolved (no weakened standards).
        with_brand = hits + [("https://blueplumbingaustin.com/", "Blue Plumbing Austin")]
        match2, reason2 = await qualify(SEED, with_brand, AsyncMock())
        self.assertIsNone(match2)
        self.assertEqual(reason2, "Possible website ownership unverified")

    async def test_evidence_cache_dedupe_and_selective_followup(self):
        params = dict(mode="new_website", location="Austin", category="plumber", limit=4, provider="auto")
        execution = MagicMock()
        def save(ws, job, token, state, report, *, release):
            params.update(_screen=state, qualification=report)
            return True
        execution.checkpoint_screen.side_effect = save
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params}
        runtime.repositories.leads.find_business.return_value = None
        # First seed triggers selective follow-up (initial hits unmatched, phone follow-up matches).
        # Second seed shares identical query (same business/street) and reuses cached evidence.
        seed_a = SEED
        seed_b = replace(SEED, business_name="Blue Plumbing", phone="+15125550123", osm_id="dup2")
        runtime.discovery_fn.return_value = [seed_a, seed_b]
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.from_settings", return_value=EnrichmentConfig(
                searxng_url="http://searxng:8080", exa_mcp=False, cache_ttl_days=1)
        ), patch("workers.qualification.search_evidence", side_effect=[
            [("https://unrelated.example.org", "Unrelated Austin")],
            PROFILES,
        ]) as primary, patch("workers.qualification.asyncio.sleep", new_callable=AsyncMock):
            await screen(runtime, execution, "ws", "job1", "token")
            self.assertEqual(primary.call_count, 2)
            self.assertEqual(params["qualification"]["selected"], 1)
            self.assertEqual(params["qualification"]["search"]["followup_queries"], 1)
            self.assertEqual(params["qualification"]["search"]["cache_misses"], 2)

            # A second job for the same candidate hits the persistent disk evidence cache (0 new calls).
            params2 = dict(mode="new_website", location="Austin", category="plumber", limit=4, provider="auto")
            runtime.repositories.jobs.get_job.return_value = {"params_json": params2}
            execution.checkpoint_screen.side_effect = lambda ws, job, token, state, report, *, release: (
                params2.update(_screen=state, qualification=report) or True
            )
            await screen(runtime, execution, "ws", "job2", "token")
            self.assertEqual(primary.call_count, 2)
            self.assertEqual(params2["qualification"]["selected"], 1)
            self.assertGreaterEqual(params2["qualification"]["search"]["cache_hits"], 2)

    def test_overture_and_osm_prefer_no_website_ordering(self):
        from src.discovery.osm import _build_overpass_query
        ql_general = _build_overpass_query(category="plumber", south=30.0, west=-98.0, north=30.5, east=-97.5, cap=50)
        ql_noweb = _build_overpass_query(
            category="plumber", south=30.0, west=-98.0, north=30.5, east=-97.5, cap=50, prefer_no_website=True
        )
        self.assertNotIn('[!"website"]', ql_general)
        self.assertIn('[!"website"][!"contact:website"][!"contact:web"]', ql_noweb)

        from src.discovery.overture import OvertureProvider
        rows = [
            {"id": "1", "name": "Has Site Plumbing", "primary_category": "plumbing", "category_rank": 0,
             "websites": ["https://hassite.example.com"], "phones": ["+15125550101"], "emails": [],
             "addresses": [{"freeform": "10 Main St", "locality": "Austin", "region": "TX", "country": "US"}],
             "confidence": 0.99, "lat": 1.0, "lon": 1.0},
            {"id": "2", "name": "No Site Plumbing", "primary_category": "plumbing", "category_rank": 0,
             "websites": [], "phones": ["+15125550102"], "emails": [],
             "addresses": [{"freeform": "20 Main St", "locality": "Austin", "region": "TX", "country": "US"}],
             "confidence": 0.55, "lat": 1.0, "lon": 1.0},
            {"id": "3", "name": "Social Only Plumbing", "primary_category": "plumbing", "category_rank": 0,
             "websites": ["https://facebook.com/socialonly"], "phones": ["+15125550103"], "emails": [],
             "addresses": [{"freeform": "30 Main St", "locality": "Austin", "region": "TX", "country": "US"}],
             "confidence": 0.60, "lat": 1.0, "lon": 1.0},
        ]
        captured_kwargs = {}
        def fake_query(**kwargs):
            captured_kwargs.update(kwargs)
            return rows
        from src.discovery.cache import DiskCache
        provider = OvertureProvider(
            parquet_path="local.parquet",
            query_fn=fake_query,
            cache=DiskCache(Path(self._cache_tmp.name) / "overture", ttl_hours=1),
        )
        fake_place = SimpleNamespace(
            lat=1.0, lon=1.0, bbox=(0.0, 0.0, 2.0, 2.0), alt_names=["Austin"],
            boundary_geojson=AREA.boundary_geojson, raw={"address": {"country_code": "us"}},
        )
        with patch("src.discovery.overture.geocode", return_value=fake_place):
            results = provider.search(
                SimpleNamespace(category="plumber", location="Austin, TX", full_location="Austin, TX", country="US"),
                limit=3,
                prefer_no_website=True,
            )
        self.assertTrue(captured_kwargs.get("prefer_no_website"))
        self.assertEqual([c.business_name for c in results[:2]], ["Social Only Plumbing", "No Site Plumbing"])
        self.assertEqual(results[2].business_name, "Has Site Plumbing")

    def test_profile_evidence_extraction_and_jina_guards(self):
        html = (
            '<html><head><title>Blue Plumbing in Austin</title>'
            '<script type="application/ld+json">'
            '{"@type":"Plumber","name":"Blue Plumbing","telephone":"+15125550123",'
            '"address":{"streetAddress":"11 Maple Street","addressLocality":"Austin","addressRegion":"TX"}}'
            '</script></head><body><h1>Blue Plumbing</h1>'
            '<p>11 Maple Street Austin TX</p>'
            '<h2>Nearby businesses</h2><p>Other Shop 512-555-9999</p></body></html>'
        )
        extracted = extract_profile_evidence(SEED, "https://yelp.com/biz/blue-plumbing", html=html)
        self.assertIn("5125550123", extracted)
        self.assertIn("11 Maple Street", extracted)
        self.assertNotIn("512-555-9999", extracted)

        # Directory page linking to an external official business website must surface it
        # so qualify() never produces a false new_website lead.
        md_with_site = (
            "# Blue Plumbing\n11 Maple Street, Austin TX\nPhone: +1 512-555-0123\n"
            "[Visit Website](https://blueplumbingaustin.com)\n"
            "![img](https://lh3.googleusercontent.com/abc.jpg)\n"
        )
        extracted_md = extract_profile_evidence(
            SEED, "https://hairsalonsaustin.com/salons/blue", text=md_with_site
        )
        self.assertIn("Website: blueplumbingaustin.com", extracted_md)
        self.assertNotIn("googleusercontent.com", extracted_md)

        # Jina Reader rejects private URLs, respects disabled flag, and stops on 429/challenge.
        self.assertEqual(read_public_page_jina("https://yelp.com/biz/blue", EnrichmentConfig())[1], "disabled")
        cfg = EnrichmentConfig(jina_reader=True)
        self.assertEqual(read_public_page_jina("http://127.0.0.1/admin", cfg)[1], "blocked")
        with patch("urllib.request.build_opener") as opener:
            resp = opener.return_value.open.return_value.__enter__.return_value
            resp.status = 429
            self.assertEqual(read_public_page_jina("https://yelp.com/biz/blue", cfg), (None, "rate_limited"))
            resp.status = 200
            resp.read.return_value = b"Just a moment... Verify you are human" * 10
            self.assertEqual(read_public_page_jina("https://yelp.com/biz/blue", cfg), (None, "blocked"))

    async def test_blocked_profile_never_sent_to_reader(self):
        await self._check_reader_after_profile(blocked=True)

    async def test_crawler_and_jina_verify_short_snippets_without_exa(self):
        await self._check_reader_after_profile(blocked=False)

    async def _check_reader_after_profile(self, blocked):
        params = dict(mode="new_website", location="Austin", category="plumber", limit=4, provider="auto")
        execution = MagicMock()
        def save(ws, job, token, state, report, *, release):
            params.update(_screen=state, qualification=report)
            return True
        execution.checkpoint_screen.side_effect = save
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params}
        runtime.repositories.leads.find_business.return_value = None
        runtime.discovery_fn.return_value = [SEED]
        # Short Yahoo-like snippets lacking phone/address.
        short_hits = [
            ("https://yelp.com/biz/blue-plumbing", "Blue Plumbing - Austin, TX - Reviews"),
            ("https://barbershops.net/barbers/1/blue-plumbing", "Blue Plumbing in Austin, TX"),
        ]
        crawler_page = FetchResult(
            short_hits[0][0], short_hits[0][0], True, 200,
            f"<html><title>Blue Plumbing</title><body>{TEXT}</body></html>", TEXT, None,
        )
        short_page = FetchResult(short_hits[1][0], short_hits[1][0], True, 200, "<p>Listing</p>", "Listing", None)
        if blocked:
            short_page = FetchResult(short_hits[1][0], short_hits[1][0], False, 403, "", "", "http_403")
        jina_md = f"# Blue Plumbing\nLocation: 11 Maple Street, Austin, TX\nPhone: +1 512-555-0123\n" + ("Verified local listing. " * 12)
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.from_settings", return_value=EnrichmentConfig(
                searxng_url="http://searxng:8080", exa_mcp=True, jina_reader=True, cache_ttl_days=1)
        ), patch("workers.qualification.search_evidence", return_value=short_hits), patch(
            "workers.qualification.search_exa", return_value=[]
        ) as exa_mock, patch(
            "workers.qualification.read_public_page_jina", return_value=(jina_md, "ok")
        ) as jina_mock, patch(
            "workers.pipeline.validate_worker_url", return_value=(True, "ok")
        ), patch("workers.pipeline._checked_fetcher") as fetcher_cm, patch(
            "workers.qualification.asyncio.sleep", new_callable=AsyncMock
        ):
            client = AsyncMock()
            client.fetch_fast.side_effect = [crawler_page, short_page]
            fetcher_cm.return_value.__aenter__.return_value = client
            await screen(runtime, execution, "ws", "job_verify", "token")
        if blocked:
            jina_mock.assert_not_called()
            self.assertEqual(params["qualification"]["selected"], 0)
            return
        exa_mock.assert_not_called()
        jina_mock.assert_called_once()
        self.assertEqual(params["qualification"]["selected"], 1)
        self.assertEqual(params["qualification"]["search"]["profiles_verified"], 2)
        self.assertEqual(params["qualification"]["search"]["crawler_fetches"], 2)
        self.assertEqual(params["qualification"]["search"]["jina_fetches"], 1)

    async def test_exa_quota_limit_continues_when_primary_is_healthy(self):
        params = dict(mode="new_website", location="Austin", category="plumber", limit=4, provider="auto")
        execution = MagicMock()
        def save(ws, job, token, state, report, *, release):
            params.update(_screen=state, qualification=report)
            return True
        execution.checkpoint_screen.side_effect = save
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params}
        runtime.repositories.leads.find_business.return_value = None
        seed2 = replace(SEED, business_name="Green Plumbing", address="22 Oak St", phone="+15125550999")
        text2 = "Green Plumbing Austin 22 Oak St +15125550999"
        profiles2 = [("https://yelp.com/biz/green", text2), ("https://bbb.org/green", text2)]
        runtime.discovery_fn.return_value = [SEED, seed2]
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.from_settings", return_value=EnrichmentConfig(
                searxng_url="http://searxng:8080", exa_mcp=True, jina_reader=False, cache_ttl_days=1)
        ), patch("workers.qualification.search_evidence", side_effect=[
            [("https://unrelated.example.org", "Unrelated")],
            [],  # follow-up for SEED
            profiles2,
        ]), patch(
            "workers.qualification.search_exa", side_effect=SearchUnavailable("Exa MCP search limit reached.")
        ) as exa_mock, patch("workers.qualification.asyncio.sleep", new_callable=AsyncMock):
            await screen(runtime, execution, "ws", "job_quota", "token")
        # Exa called once, hit limit, marked exhausted; SEED stayed pending_verification
        # (never falsely accepted), and healthy primary went on to qualify seed2!
        self.assertEqual(exa_mock.call_count, 1)
        self.assertEqual(params["qualification"]["selected"], 1)
        self.assertEqual(params["qualification"]["checked"], 2)
        self.assertEqual(params["qualification"]["search"]["exa_failures"], 1)
        self.assertIn("Identity or location unverified", params["qualification"]["pending_verification"])

    async def test_primary_broad_query_surfaces_official_domain_and_prevents_false_positive(self):
        params = dict(mode="new_website", location="Austin", category="plumber", limit=4, provider="auto")
        execution = MagicMock()
        def save(ws, job, token, state, report, *, release):
            params.update(_screen=state, qualification=report)
            return True
        execution.checkpoint_screen.side_effect = save
        runtime = MagicMock(continuation_enqueuer=None)
        runtime.publisher.emit = AsyncMock()
        runtime.repositories.jobs.get_job.return_value = {"params_json": params}
        runtime.repositories.leads.find_business.return_value = None
        runtime.discovery_fn.return_value = [SEED]
        # A real failed response has a string URL, never a nested AsyncMock.
        client = runtime.make_fetcher.return_value.__aenter__.return_value
        client.fetch_fast = AsyncMock(side_effect=lambda url: FetchResult(
            url, url, False, 403, "", "", "http_403"))
        # Primary query without street filter surfaces both directories and the real
        # official domain in a single search request, preventing a false new_website lead.
        with patch("workers.qualification.geocode", return_value=AREA), patch(
            "workers.qualification.from_settings", return_value=EnrichmentConfig(
                searxng_url="http://searxng:8080", exa_mcp=False, jina_reader=False, cache_ttl_days=1)
        ), patch("workers.qualification.search_evidence", return_value=[
            *PROFILES,
            ("https://blueplumbing.com/", "Blue Plumbing Austin"),
        ]) as primary, patch("workers.qualification.asyncio.sleep", new_callable=AsyncMock):
            await screen(runtime, execution, "ws", "job_broad", "token")
        self.assertEqual(primary.call_count, 1)
        self.assertNotIn("11 maple", primary.call_args.args[0].lower())
        self.assertEqual(params["qualification"]["selected"], 0)
        self.assertIn("Possible website ownership unverified", params["qualification"]["pending_verification"])

    async def test_fishers_barbershop_regression_alternate_trade_site_and_stale_listing(self):
        fisher = SeedRow(
            "Fisher's Barbershop", "barber", None, "Austin", "TX",
            address="4646 Mueller Blvd", phone="+15124766633", latitude=1, longitude=1,
        )
        # Case A: Real cached evidence including alternate trading-name site rtoddfisher.com
        # sharing exact street address (4646 Mueller Blvd) and exact phone (512.476.6633).
        hits_with_alt_site = [
            ("https://www.yelp.com/biz/fishers-barbershop-austin",
             "Fisher's Barbershop - Austin, TX 4646 Mueller Blvd, Ste 1049, Austin, TX 78723 (512) 476-6633 Mon - Closed"),
            ("https://www.findglocal.com/US/Austin/239390296143736/Fisher%27s-Barbershop",
             "Fisher's Barbershop, 4646 Mueller Blvd, Austin, TX (512) 476-6633"),
            ("https://rtoddfisher.com/connect/",
             "connect – r todd fisher – classic american hair phone/text: 512.GROOMED (512.476.6633) email: rtoddfisherbarbershop@gmail.com. hours: tue-fri 12-7 sat 11-5."),
        ]
        fetch = AsyncMock()
        match, reason = await qualify(fisher, hits_with_alt_site, fetch)
        self.assertIsNone(match)
        self.assertEqual(reason, "Possible website ownership unverified")
        self.assertTrue(is_pending_verification(reason))

        # Case B: Stale historical listings only (last dated reviews 2020-2023, no active booking profile).
        stale_hits = [
            ("https://www.mapquest.com/us/texas/fishers-barbershop-361690067",
             "Fisher's Barbershop, 4646 Mueller Blvd, Austin, TX (512) 476-6633 Review 9/23/2020 and 5/31/2023"),
            ("https://sitecity.org/b/fishers-barbershop-austin",
             "Fisher's Barbershop - 4646 Mueller Blvd, Austin, TX (512) 476-6633"),
        ]
        match2, reason2 = await qualify(fisher, stale_hits, fetch)
        self.assertIsNone(match2)
        self.assertEqual(reason2, "Operating status uncertain (stale listing)")
        self.assertTrue(is_pending_verification(reason2))

        # Case C: Active booking platform (Fresha/Booksy) or recent review date confirms active operation.
        active_hits = [
            stale_hits[0],
            ("https://www.fresha.com/lvp/fishers-barbershop-austin",
             "Fisher's Barbershop, 4646 Mueller Blvd, Austin, TX (512) 476-6633"),
        ]
        match3, reason3 = await qualify(fisher, active_hits, fetch)
        self.assertIsNotNone(match3, reason3)
        self.assertEqual(match3["kind"], "new_website")

    async def test_active_business_closure_relocation_and_schedule_safety(self):
        fetch = AsyncMock()
        # Permanent closure -> confirmed rejection.
        closed_hits = [(PROFILES[0][0], TEXT + " Permanently closed"), PROFILES[1]]
        match, reason = await qualify(SEED, closed_hits, fetch)
        self.assertIsNone(match)
        self.assertEqual(reason, "Business appears closed")
        self.assertFalse(is_pending_verification(reason))

        # Relocated / replaced -> confirmed rejection.
        moved_hits = [(PROFILES[0][0], TEXT + " This business has moved to 500 Congress Ave"), PROFILES[1]]
        match, reason = await qualify(SEED, moved_hits, fetch)
        self.assertIsNone(match)
        self.assertEqual(reason, "Business replaced or relocated")
        self.assertFalse(is_pending_verification(reason))

        # Temporarily closed -> pending verification (not qualified, not permanently rejected).
        temp_hits = [(PROFILES[0][0], TEXT + " Temporarily closed for remodel"), PROFILES[1]]
        match, reason = await qualify(SEED, temp_hits, fetch)
        self.assertIsNone(match)
        self.assertEqual(reason, "Operating status uncertain")
        self.assertTrue(is_pending_verification(reason))

        # Regular business hours ("Mon - Closed, Sun Closed, Closed now") must NOT reject an active shop.
        schedule_hits = [
            (PROFILES[0][0], TEXT + " Closed now - Mon - Closed, Sun Closed, Tue 10am-6pm"),
            PROFILES[1],
        ]
        match, reason = await qualify(SEED, schedule_hits, fetch)
        self.assertIsNotNone(match, reason)
        self.assertEqual(match["kind"], "new_website")

    async def test_serious_website_opportunities_and_minor_exclusions(self):
        from src.discovery.site_opportunities import evaluate_serious_opportunities

        listed = replace(SEED, url=URL)
        # 1. Plain HTTP site where HTTPS probe fails -> verified HTTPS technical_fix.
        http_url = "http://plumbing.example.com/"
        http_seed = replace(SEED, url=http_url)
        http_page = FetchResult(http_url, http_url, True, 200, "<html><body><p>Welcome</p></body></html>", TEXT, None)
        https_fail = FetchResult("https://plumbing.example.com/", None, False, None, None, None, "connection_reset")
        match, reason = await qualify(
            http_seed, [(http_url, TEXT)], AsyncMock(side_effect=[http_page, https_fail])
        )
        self.assertIsNotNone(match, reason)
        self.assertEqual(match["kind"], "technical_fix")
        self.assertIn("HTTPS", match["reason"])

        # 2. Plain HTTP URL where HTTPS works -> NOT an HTTPS failure.
        https_ok = FetchResult("https://plumbing.example.com/", "https://plumbing.example.com/", True, 200, "<html><body>ok</body></html>", TEXT, None)
        match, reason = await qualify(
            http_seed, [(http_url, TEXT)], AsyncMock(side_effect=[http_page, https_ok])
        )
        self.assertIsNone(match)
        self.assertEqual(reason, "No serious issue verified")

        # 3. Functional mixed content (<script> / <iframe>) qualifies; font-only CSS does NOT.
        mixed_html = '<html><head><meta name="viewport" content="width=device-width"></head><body><script src="http://cdn.example.com/app.js"></script></body></html>'
        kind, reason = await evaluate_serious_opportunities(mixed_html, URL)
        self.assertEqual(kind, "technical_fix")
        self.assertIn("script/iframe", reason.lower())

        font_css_html = (
            '<html><head><meta name="viewport" content="width=device-width">'
            '<link rel="stylesheet" href="http://tarrytownbarbershop.com/wp-content/uploads/elementor/google-fonts/css/roboto.css">'
            '<link rel="stylesheet" href="http://tarrytownbarbershop.com/wp-content/uploads/elementor/google-fonts/css/robotoslab.css">'
            '<link rel="stylesheet" href="http://tarrytownbarbershop.com/wp-content/uploads/elementor/google-fonts/css/robotocondensed.css">'
            '</head><body><p>Tarrytown Barbershop</p></body></html>'
        )
        kind, reason = await evaluate_serious_opportunities(font_css_html, "https://tarrytownbarbershop.com/")
        self.assertEqual(kind, "")
        self.assertEqual(reason, "No serious issue verified")

        # 4. Priority ordering: broken booking link (404) takes precedence over mixed content / bloat.
        booking_and_mixed = (
            '<html><head><meta name="viewport" content="width=device-width"></head>'
            '<body><header><nav><a href="/book">Book Now</a></nav></header>'
            '<script src="http://cdn.example.com/app.js"></script></body></html>'
        )
        not_found = FetchResult("https://plumbing.example.com/book", "https://plumbing.example.com/book", False, 404, "", "", "http_404")
        kind, reason = await evaluate_serious_opportunities(booking_and_mixed, URL, fetch=AsyncMock(return_value=not_found))
        self.assertEqual(kind, "technical_fix")
        self.assertIn("Broken booking or contact page", reason)
        self.assertIn("404", reason)

        booking_html = '<html><head><meta name="viewport" content="width=device-width"></head><body><header><nav><a href="/book">Book Now</a></nav></header></body></html>'
        blocked = FetchResult("https://plumbing.example.com/book", "https://plumbing.example.com/book", False, 403, "", "", "http_403")
        kind, reason = await evaluate_serious_opportunities(booking_html, URL, fetch=AsyncMock(return_value=blocked))
        self.assertEqual(kind, "")

        # 5. Severe mobile usability: fixed desktop table without viewport/media queries -> redesign.
        legacy_table = '<html><body><table width="980"><tr><td>Desktop only</td></tr></table></body></html>'
        kind, reason = await evaluate_serious_opportunities(legacy_table, URL)
        self.assertEqual(kind, "redesign")
        self.assertIn("mobile", reason.lower())

        # 6. Verified mobile horizontal overflow from visual probe -> redesign.
        kind, _ = await evaluate_serious_opportunities("<html><body><p>Site</p></body></html>", URL, visual_probe={"horizontal_overflow": True})
        self.assertEqual(kind, "redesign")

        # 7. Severe uncompressed HTML bloat (>= 2.5 MB) -> technical_fix.
        bloated_page = replace(PAGE, decompressed_bytes=3_100_000)
        kind, reason = await evaluate_serious_opportunities("<html><body>ok</body></html>", URL, page=bloated_page)
        self.assertEqual(kind, "technical_fix")
        self.assertIn("bloat", reason.lower())

        # 8. Minor SEO nits ONLY (no meta description, no H1, no canonical, missing alt) -> EXCLUDED.
        minor_html = '<html><body><img src="/a.jpg"><p>Clean responsive local business page.</p></body></html>'
        kind, reason = await evaluate_serious_opportunities(minor_html, URL)
        self.assertEqual(kind, "")
        self.assertEqual(reason, "No serious issue verified")

    async def test_revalidate_prospect_demotes_stale_and_font_mixed_content_records(self):
        fisher = SeedRow(
            "Fisher's Barbershop", "barber", None, "Austin", "TX",
            address="4646 Mueller Blvd", phone="+15124766633", latitude=1, longitude=1,
        )
        fisher_hits = [
            ("https://www.yelp.com/biz/fishers-barbershop-austin",
             "Fisher's Barbershop 4646 Mueller Blvd Austin TX (512) 476-6633"),
            ("https://rtoddfisher.com/connect/",
             "connect - r todd fisher phone/text: 512.476.6633"),
        ]
        status, reason, match = await revalidate_prospect(fisher, fisher_hits, AsyncMock())
        self.assertEqual(status, "pending_verification")
        self.assertEqual(reason, "Possible website ownership unverified")
        self.assertIsNone(match)

        # Replaced business -> confirmed_rejected.
        replaced_hits = [(PROFILES[0][0], TEXT + " Formerly known as Blue Plumbing"), PROFILES[1]]
        status2, reason2, match2 = await revalidate_prospect(SEED, replaced_hits, AsyncMock())
        self.assertEqual(status2, "confirmed_rejected")
        self.assertEqual(reason2, "Business replaced or relocated")
        self.assertIsNone(match2)

        # Genuine active business remains qualified.
        status3, _, match3 = await revalidate_prospect(SEED, PROFILES, AsyncMock())
        self.assertEqual(status3, "qualified")
        self.assertIsNotNone(match3)

    async def test_strict_geography_bengaluru_and_canada_isolation(self):
        from src.discovery.qualification import (
            build_identity_query,
            phone_matches_country,
            query_branch_scope,
        )
        from src.storage.identity import canonical_country_code, city_filter_values, country_filter_values, match_business
        from src.storage.leads import LeadUpsert

        bengaluru_area = SimpleNamespace(
            display_name="Bengaluru, Karnataka, India",
            country_code="in",
            alt_names=["Bengaluru", "Bangalore", "Bengaluru Urban"],
            boundary_geojson={
                "type": "Polygon",
                "coordinates": [[[77.45, 12.80], [77.78, 12.80], [77.78, 13.15], [77.45, 13.15], [77.45, 12.80]]],
            },
        )
        blr_seed = SeedRow(
            "Shanti Dental Clinic", "dentist", None, "Bengaluru", "IN-KA",
            country="IN", address="100 Feet Road Indiranagar", phone="+918041234567",
            latitude=12.978, longitude=77.640,
        )
        # Inside Bengaluru works for both Bengaluru and Bangalore aliases, rejects Canada and (0, 0).
        self.assertTrue(inside(blr_seed, bengaluru_area, "Bengaluru, India"))
        self.assertTrue(inside(replace(blr_seed, city="Bangalore"), bengaluru_area, "Bengaluru, India"))
        self.assertFalse(inside(replace(blr_seed, country="Canada"), bengaluru_area, "Bengaluru, India"))
        self.assertFalse(inside(replace(blr_seed, country="CA"), bengaluru_area, "Bengaluru, India"))
        self.assertFalse(inside(replace(blr_seed, latitude=0.0, longitude=0.0), bengaluru_area, "Bengaluru, India"))

        # Query strips ISO-3166-2 prefix IN-KA and includes India; cache scope includes country.
        q = build_identity_query(blr_seed)
        self.assertNotIn("IN-KA", q)
        self.assertIn("India", q)
        self.assertTrue(query_branch_scope(blr_seed).startswith("in|bengaluru|"))

        # Foreign phone prefix (+1 on IN) rejected; +91 accepted.
        self.assertFalse(phone_matches_country("+14165550199", "in"))
        self.assertTrue(phone_matches_country("+918041234567", "in"))

        # Indian directory profiles (Practo + Justdial) with Bangalore alias corroborate no-website clinic.
        in_profiles = [
            ("https://www.practo.com/bangalore/clinic/shanti-dental-clinic-indiranagar",
             "Shanti Dental Clinic, 100 Feet Road Indiranagar, Bangalore, India +91 80 4123 4567"),
            ("https://www.justdial.com/Bangalore/Shanti-Dental-Clinic-Indiranagar",
             "Shanti Dental Clinic 100 Feet Road Indiranagar Bangalore Karnataka 080 4123 4567"),
        ]
        match, reason = await qualify(
            blr_seed, in_profiles, AsyncMock(),
            city_aliases={"bengaluru", "bangalore"}, expected_country="in",
        )
        self.assertIsNotNone(match, msg=reason)
        self.assertEqual(match["kind"], "new_website")
        self.assertEqual(match["seed"]["country"], "IN")

        # Canadian search snippets must never corroborate an Indian business.
        canadian_hits = [
            ("https://www.yelp.ca/biz/shanti-dental-clinic-toronto",
             "Shanti Dental Clinic 100 Feet Road Indiranagar Bangalore Toronto Ontario Canada"),
            ("https://www.yellowpages.ca/bus/Ontario/Toronto/Shanti-Dental-Clinic",
             "Shanti Dental Clinic Indiranagar Toronto Canada"),
        ]
        bad_match, _ = await qualify(
            blr_seed, canadian_hits, AsyncMock(),
            city_aliases={"bengaluru", "bangalore"}, expected_country="in",
        )
        self.assertIsNone(bad_match)

        # Google Maps shortlink listed as seed.url is not treated as a dedicated website.
        gmaps_seed = replace(blr_seed, url="https://maps.app.goo.gl/abc123XYZ")
        gm_match, gm_reason = await qualify(
            gmaps_seed, in_profiles, AsyncMock(),
            city_aliases={"bengaluru", "bangalore"}, expected_country="in",
        )
        self.assertIsNotNone(gm_match, msg=gm_reason)
        self.assertEqual(gm_match["kind"], "new_website")
        self.assertIsNone(gm_match["seed"]["url"])

        # Cross-country identity matching never merges Canada and India leads.
        self.assertEqual(canonical_country_code("Canada"), "ca")
        self.assertEqual(canonical_country_code("India"), "in")
        self.assertIn("india", country_filter_values(["IN"]))
        self.assertIn("bangalore", city_filter_values(["Bengaluru"]))
        in_lead = LeadUpsert(website_url="", business_name="Smile Clinic", city="Bengaluru", country="India", category="dentist")
        ca_row = {
            "business_id": "biz-ca-1", "business_name": "Smile Clinic", "city": "", "state": "ON",
            "country": "CA", "address": "", "postal_code": "", "osm_type": "", "osm_id": "",
            "category": "dentist", "website_url": "", "website_url_normalized": "", "branch_identity": "",
        }
        self.assertIsNone(match_business(in_lead, [ca_row]))
