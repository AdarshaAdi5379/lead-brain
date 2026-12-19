from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.net import url_guard
from src.scraping.browser_fetch import FetchResult, http_fast_fetch
from src.scraping.engine_router import UniversalFetcher
from src.scraping.focused_crawler import FocusedCrawler
from src.scraping.link_extractor import Link
from src.scraping.page_cache import PageCache
from tests.security.phase7_benchmark_corpus import CorpusServer


class CacheFreshnessTests(unittest.TestCase):
    def test_legacy_record_is_stale_under_ttl_and_preserved_for_get(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pages.json").write_text(
                json.dumps({"https://ex.test/about": {"hash": "abc", "text": "Old about text"}}),
                encoding="utf-8",
            )
            cache = PageCache(Path(tmp), default_ttl_s=3600.0)
            self.assertEqual(cache.get("https://ex.test/about"), "Old about text")
            lookup = cache.lookup("https://ex.test/about")
            self.assertEqual(lookup.status, "stale")
            self.assertEqual(lookup.text, "Old about text")

    def test_failed_partial_and_4xx_results_are_never_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = PageCache(Path(tmp))
            cache.put("https://ex.test/fail", "err", ok=False)
            cache.put("https://ex.test/partial", "part", partial=True)
            cache.put("https://ex.test/denied", "forbidden", http_status=403)
            self.assertEqual(cache.lookup("https://ex.test/fail").status, "miss")
            self.assertEqual(cache.lookup("https://ex.test/partial").status, "miss")
            self.assertEqual(cache.lookup("https://ex.test/denied").status, "miss")

    def test_workspace_isolation_and_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = PageCache(Path(tmp), extractor_version="2")
            cache.put("https://ex.test/p", "ws-a data", workspace_id="ws-a", etag='"v1"')
            self.assertEqual(cache.lookup("https://ex.test/p", workspace_id="ws-a").status, "hit_fresh")
            self.assertEqual(cache.lookup("https://ex.test/p", workspace_id="ws-b").status, "miss")
            self.assertEqual(
                cache.lookup("https://ex.test/p", workspace_id="ws-a", required_version="3").status,
                "version_mismatch",
            )

    def test_conditional_304_and_changed_contact_invalidation_against_real_loopback(self) -> None:
        async def _scenario() -> None:
            server = CorpusServer(host="127.0.0.1", port=0)
            port = await server.start()
            base = f"http://127.0.0.1:{port}"
            try:
                with tempfile.TemporaryDirectory() as tmp, \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.resolve_public_target", side_effect=lambda u, **kw: (u, "127.0.0.1", port)), \
                     patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=lambda u, **kw: u):
                    cache = PageCache(Path(tmp), default_ttl_s=86400.0)
                    # 1. Cold fetch populates cache with ETag
                    res1 = await http_fast_fetch(base + "/stale_florist/")
                    self.assertIsNotNone(res1)
                    assert res1 is not None and res1.success
                    cache.put(
                        base + "/stale_florist/",
                        res1.text or "",
                        html=res1.html or "",
                        etag=(res1.headers or {}).get("etag"),
                        last_modified=(res1.headers or {}).get("last-modified"),
                        final_url=res1.final_url,
                        http_status=res1.status,
                        now=1000.0,
                    )
                    # Expired after 90000s -> conditional GET gets 304 Not Modified!
                    expired = cache.lookup(base + "/stale_florist/", max_age_s=3600.0, now=100_000.0)
                    self.assertEqual(expired.status, "stale")
                    self.assertEqual(expired.etag, '"florist-v1"')
                    reval = await http_fast_fetch(
                        base + "/stale_florist/",
                        if_none_match=expired.etag,
                        if_modified_since=expired.last_modified,
                    )
                    self.assertIsNotNone(reval)
                    assert reval is not None
                    self.assertEqual(reval.status, 304)
                    self.assertEqual(reval.decompressed_bytes, 0)
                    cache.refresh_revalidated(base + "/stale_florist/", now=100_001.0)
                    fresh_again = cache.lookup(base + "/stale_florist/", max_age_s=3600.0, now=100_002.0)
                    self.assertEqual(fresh_again.status, "hit_fresh")
                    self.assertEqual(fresh_again.observed_at, expired.observed_at)

                    # 2. Changed contact page via FocusedCrawler: stale triggers fetch -> new email recovered!
                    crawler = FocusedCrawler(max_pages=3, cache=cache, cache_ttl_s=0.0)
                    server.set_changed_contact_email("old@vet-clinic.fixture.test")
                    class _Fetcher:
                        async def fetch(self, target_url: str) -> FetchResult:
                            return await http_fast_fetch(target_url)  # type: ignore[return-value]
                        fetch_fast = fetch

                    c1 = await crawler.crawl(_Fetcher(), base + "/changed_vet/")
                    self.assertEqual(c1.contact_signals.email, "old@vet-clinic.fixture.test")

                    # Mutate contact page on origin -> expired cache must fetch fresh content!
                    server.set_changed_contact_email("updated@vet-clinic.fixture.test")
                    c2 = await crawler.crawl(_Fetcher(), base + "/changed_vet/")
                    self.assertEqual(c2.contact_signals.email, "updated@vet-clinic.fixture.test")
            finally:
                await server.stop()

        asyncio.run(_scenario())

    def test_cached_url_cannot_bypass_security_policy(self) -> None:
        async def _scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                cache = PageCache(Path(tmp), default_ttl_s=86400.0)
                blocked_url = "https://acme.example/contact"
                cache.put(blocked_url, "Call +1 512 555 0100", html="<p>Call +1 512 555 0100</p>")
                home_html = "<html><body><h1>Acme</h1><p>Welcome</p><a href='/contact'>Contact</a></body></html>"

                class _HomeOnly:
                    async def fetch(self, u: str) -> FetchResult:
                        return FetchResult(u, u, True, 200, home_html, "Welcome", None)

                def _deny_contact(target: str) -> None:
                    if "/contact" in target:
                        raise url_guard.UnsafeUrlError("Destination denied now")

                crawler = FocusedCrawler(max_pages=3, cache=cache, cache_ttl_s=86400.0)
                res = await crawler.crawl(
                    _HomeOnly(),
                    "https://acme.example/",
                    security_validator=_deny_contact,
                )
                self.assertEqual(res.stop_reason, "policy_denied")
                self.assertIsNone(res.contact_signals.phone)
                self.assertEqual(cache.lookup(blocked_url).status, "miss")

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
