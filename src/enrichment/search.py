from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

from bs4 import BeautifulSoup

from src.enrichment.base import LeadContext
from src.enrichment.config import EnrichmentConfig
from src.enrichment.normalizer import clean_candidate_url

try:
    from ddgs import DDGS  # type: ignore
except Exception:  # pragma: no cover
    DDGS = None  # type: ignore

# Result link selectors for the anonymous HTML endpoint. The second is a
# fallback in case DuckDuckGo changes markup over time.
_RESULT_SELECTORS = ("a.result__a", "a.result-link")

_REDIRECT_MARKERS = ("//duckduckgo.com/l/", "/l/?uddg=")


def build_search_query(lead: LeadContext) -> str:
    """Compose the discovery query: business name + location + category."""
    parts = [lead.business_name, lead.city, lead.state, lead.category]
    return " ".join(str(part) for part in parts if part and str(part).strip())


def _decode_result_href(href: str) -> str:
    """Unwrap DuckDuckGo's /l/?uddg= redirect wrapper back to the real URL."""
    if any(marker in href for marker in _REDIRECT_MARKERS):
        query = urllib.parse.urlparse(href).query
        wrapped = urllib.parse.parse_qs(query).get("uddg")
        if wrapped:
            return wrapped[0]
    return href


def _parse_results(html: str) -> list[str]:
    """Extract clean, deduplicated organic result URLs from the search page."""
    soup = BeautifulSoup(html, "html.parser")
    urls: list[str] = []
    seen: set[str] = set()
    for selector in _RESULT_SELECTORS:
        for anchor in soup.select(selector):
            href = anchor.get("href") or ""
            decoded = _decode_result_href(href)
            url = clean_candidate_url(decoded)
            if not url or url in seen:
                continue
            seen.add(url)
            urls.append(url)
        if urls:
            break
    return urls


def _search_searxng(query: str, config: EnrichmentConfig) -> list[str]:
    base = (config.searxng_url or "").strip().rstrip("/")
    if not base:
        return []
    params = urllib.parse.urlencode({"q": re.sub(r"[!:@<>]", " ", query), "format": "json"})
    url = f"{base}/search?{params}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": config.user_agent, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=config.search_timeout_s) as response:
        payload = json.loads(response.read(1_000_000).decode("utf-8", errors="replace"))
    urls: list[str] = []
    seen: set[str] = set()
    if payload.get("unresponsive_engines") and not payload.get("results"):
        raise SearchUnavailable("Search engines returned incomplete results.")
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        cleaned = clean_candidate_url(item.get("url"))
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        urls.append(cleaned)
        if len(urls) >= config.max_search_results:
            break
    return urls


def _search_ddgs(query: str, config: EnrichmentConfig) -> list[str]:
    if DDGS is None:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    results = DDGS().text(query, max_results=max(config.max_search_results * 2, 5))
    for item in results or []:
        if not isinstance(item, dict):
            continue
        cleaned = clean_candidate_url(item.get("href") or item.get("url"))
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        urls.append(cleaned)
        if len(urls) >= config.max_search_results:
            break
    return urls


def _search_ddg_html(query: str, config: EnrichmentConfig) -> list[str]:
    params = urllib.parse.urlencode({"q": query})
    url = f"{config.search_url}?{params}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": config.user_agent,
            "Accept": "text/html,application/xhtml+xml",
        },
    )

    with urllib.request.urlopen(request, timeout=config.search_timeout_s) as response:
        html = response.read(1_000_000).decode("utf-8", errors="replace")
        if getattr(response, "status", 200) == 202 or re.search("challenge-form|anomaly-modal|captcha", html, re.I):
            raise SearchUnavailable("Search challenge.")
        return _parse_results(html)[: config.max_search_results]


def search_web(query: str, config: EnrichmentConfig) -> list[str]:
    """Apply the same provider reservations to legacy URL-only enrichment."""
    from src.sources import search_state
    from src.sources.acquisition import classify_failure
    if not config.search_enabled:
        return []
    backend = config.search_backend
    routes = []
    if backend == "searxng" or (backend == "auto" and config.searxng_url):
        routes.append(("searxng", _search_searxng))
    if backend not in ("searxng", "ddgs"):
        routes.append(("duckduckgo", _search_ddg_html))
    if backend in ("auto", "ddgs") and DDGS is not None:
        routes.append(("duckduckgo", _search_ddgs))
    error = None
    for name, adapter in routes:
        try:
            results = search_state.run(name, None, config, lambda: (adapter(query, config), []),
                                       classify_failure, {})
            if results:
                return results
        except Exception as exc:
            error = exc
    if error:
        raise error
    return []


SearchClient = Callable[[str], list[str]]


class Evidence(list):
    """Usable organic results can coexist with failed SearXNG engines."""
    def __init__(self, rows, failed):
        super().__init__(rows)
        self.failed = failed


class SearchUnavailable(Exception):
    """No trustworthy search response. Stop this round without inferring absence."""

    def __init__(self, message, headers=None):
        super().__init__(message)
        self.retry_after = 0
        if headers:
            from src.net.recovery import parse_retry_after
            self.retry_after = parse_retry_after(headers.get("Retry-After"), max_seconds=604800) or 0


class _NoSearchRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def search_evidence(query: str, config: EnrichmentConfig) -> list[tuple[str, str]]:
    """Keep snippets and profile URLs stripped by the website-only enricher.

    Only the configured search service receives a request. Never follow organic
    results here or switch providers on a challenge.
    """
    if not config.search_enabled:
        raise SearchUnavailable("Independent search is disabled.")
    use_json = config.search_backend == "searxng" or (
        config.search_backend == "auto" and bool(config.searxng_url))
    if use_json and not config.searxng_url:
        raise SearchUnavailable("Configure a permitted SearXNG instance.")
    base = config.searxng_url.rstrip("/") + "/search" if use_json else config.search_url
    # SearXNG query operators must not let a map listing select an engine.
    if use_json:
        query = re.sub(r"[!:@<>]", " ", query)
    params = {"q": query, **({"format": "json"} if use_json else {})}
    request = urllib.request.Request(base + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": config.user_agent})
    try:
        with urllib.request.build_opener(_NoSearchRedirect()).open(
            request, timeout=min(config.search_timeout_s, 10)
        ) as response:
            if response.status == 202:
                body = response.read(250_000).lower()
                if b"challenge-form" in body or b"anomaly-modal" in body:
                    raise SearchUnavailable("Search challenge (HTTP 202).")
                raise SearchUnavailable("Search accepted but incomplete (HTTP 202).")
            if response.status != 200:
                raise SearchUnavailable(f"Search returned HTTP {response.status}.")
            body = response.read(1_000_001).decode("utf-8", "replace")
        if len(body) > 1_000_000:
            raise SearchUnavailable("Search response exceeded the size limit.")
        if re.search(r"(?i)(?:id=[\"']challenge-form|anomaly-modal|cf-chl-|captcha-delivery\.com|verify you are human|unusual traffic from your)", body[:50000]):
            raise SearchUnavailable("Search challenge detected.")
        if use_json:
            payload = json.loads(body)
            if not isinstance(payload.get("results"), list) or payload.get("error") or payload.get("errors"):
                raise SearchUnavailable("Invalid SearXNG response.")
            if payload.get("unresponsive_engines") and not payload["results"]:
                raise SearchUnavailable("Search engines returned incomplete results.")
            hits = [(r["url"], f"{r.get('title', '')} {r.get('content', '')}") for r in payload["results"]]
        else:
            soup = BeautifulSoup(body, "html.parser")
            if soup.select_one("#challenge-form, .anomaly-modal"):
                raise SearchUnavailable("Search requires a challenge. No further requests made.")
            hits = []
            for row in soup.select(".result:not(.result--ad)"):
                link = row.select_one("a.result__a")
                if link and link.get("href"):
                    snippet = row.select_one(".result__snippet")
                    hits.append((_decode_result_href(str(link["href"])), link.get_text(" ", strip=True)
                                 + " " + (snippet.get_text(" ", strip=True) if snippet else "")))
            if not hits and not soup.select_one(".no-results, .result--no-result"):
                raise SearchUnavailable("Search returned no recognizable evidence.")
        if any(not isinstance(url, str) or not url for url, _ in hits):
            raise SearchUnavailable("Search returned malformed results.")
        failed = [entry[0] for entry in payload.get("unresponsive_engines", [])
                  if isinstance(entry, list) and entry and entry[0] in ("bing", "yahoo")] if use_json else []
        return Evidence([(url, text[:2400]) for url, text in hits[:30]], failed)
    except urllib.error.HTTPError as exc:
        raise SearchUnavailable(f"Search returned HTTP {exc.code}.", exc.headers) from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SearchUnavailable("Independent search unavailable.") from exc


def _exa_results(payload: dict) -> list[tuple[str, str]]:
    """Exa MCP returns one or more text blocks of titled search results."""
    result = payload.get("result") or {}
    if payload.get("error") or result.get("isError"):
        error = str(payload.get("error") or result.get("content", "")).lower()
        if any(marker in error for marker in ("rate limit", "quota", "429")):
            raise SearchUnavailable("Exa MCP search limit reached.")
        if "timeout" in error or "timed out" in error:
            raise SearchUnavailable("Exa MCP search timed out.")
        raise SearchUnavailable("Exa MCP returned a tool error.")
    if not result.get("content"):
        raise SearchUnavailable("Exa MCP did not complete the search.")
    hits = []
    for block in result["content"]:
        text = block["text"].strip()
        if text.lower().rstrip(".") in {"no results found", "no search results found"}:
            continue
        entries = re.split(r"(?m)^Title: *", text)
        if len(entries) < 2:
            raise SearchUnavailable("Unexpected Exa MCP search response.")
        for entry in entries[1:]:
            title, _, detail = entry.partition("\n")
            link = re.search(r"(?m)^URL: (https?://\S+)", detail)
            if not link:
                raise SearchUnavailable("Incomplete Exa MCP result.")
            content = detail.partition("Highlights:")[2] or detail[link.end():]
            hits.append((link[1], " ".join((title + " " + content).split())[:3000]))
    return hits[:12]


def search_exa(query: str, config: EnrichmentConfig, *, discovery=False) -> list[tuple[str, str]]:
    """Keyless, explicitly enabled remote MCP search. Never send secrets or page content."""
    if not config.search_enabled or not config.exa_mcp:
        raise SearchUnavailable("Exa MCP disabled.")
    import requests

    deadline = time.monotonic() + min(config.search_timeout_s + 6, 20)
    with requests.Session() as session:
        session.trust_env = False
        session.headers.update({"Accept": "application/json, text/event-stream",
                                "User-Agent": "Lead-Brain/1.0 (business verification)"})

        def rpc(method, params, request_id=None):
            data = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                data["id"] = request_id
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SearchUnavailable("Exa MCP timed out.")
            with session.post("https://mcp.exa.ai/mcp", json=data, timeout=remaining,
                              allow_redirects=False, stream=True) as response:
                if request_id is None and response.status_code in (200, 202, 204):
                    return
                if response.status_code != 200:
                    raise SearchUnavailable(f"Exa MCP returned HTTP {response.status_code}.", response.headers)
                if method == "initialize" and response.headers.get("Mcp-Session-Id"):
                    session.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
                body = bytearray()
                for chunk in response.iter_content(16384):
                    body.extend(chunk)
                    if len(body) > 1_000_000 or time.monotonic() > deadline:
                        raise SearchUnavailable("Exa MCP response exceeded budget.")
                text = body.decode("utf-8")
                frames = [line[5:] for line in text.splitlines() if line.startswith("data:")]
                for frame in frames or [text]:
                    message = json.loads(frame)
                    if message.get("id") == request_id:
                        return message
                raise SearchUnavailable("Missing Exa MCP response.")

        try:
            init = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "lead-brain", "version": "1.0"}}, 1)
            session.headers["MCP-Protocol-Version"] = init["result"]["protocolVersion"]
            rpc("notifications/initialized", {})
            return _exa_results(rpc("tools/call", {"name": "web_search_exa", "arguments": {
                "query": query, "numResults": 10,
                "objective": "Find relevant original public sources for this query." if discovery else
                             "Find the official business site, local listings and public social profiles. "
                             "Prioritize address and telephone evidence for this exact branch."
            }}, 2))
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise SearchUnavailable("Exa MCP unavailable or invalid response.") from exc


def read_public_page_jina(url: str, config: EnrichmentConfig) -> tuple[Optional[str], str]:
    """Read a public profile/business page via Jina Reader (agent-reach web channel).

    Validates the destination URL first, never sends private/loopback URLs,
    disables redirects, and strictly respects HTTP 429/403 rate limits and
    anti-bot blocks without ever attempting to bypass them.
    Returns ``(text_or_none, status)`` where status is ``ok``, ``rate_limited``,
    ``blocked``, ``disabled``, or ``unavailable``.
    """
    if not config.search_enabled or not config.jina_reader:
        return None, "disabled"
    from src.net.url_guard import UnsafeUrlError, validate_public_http_url

    try:
        validated = validate_public_http_url(url, resolve_dns=False)
    except (UnsafeUrlError, ValueError):
        return None, "blocked"

    reader_url = "https://r.jina.ai/" + validated
    request = urllib.request.Request(
        reader_url,
        headers={
            "User-Agent": "Lead-Brain/1.0 (business verification)",
            "Accept": "text/plain, text/markdown",
            "X-No-Cache": "false",
        },
    )
    try:
        with urllib.request.build_opener(_NoSearchRedirect()).open(
            request, timeout=min(config.search_timeout_s, 12)
        ) as response:
            if response.status == 429:
                return None, "rate_limited"
            if response.status in (401, 403, 451):
                return None, "blocked"
            if response.status != 200:
                return None, "unavailable"
            raw = response.read(80_001).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            return None, "rate_limited"
        if exc.code in (401, 403, 451):
            return None, "blocked"
        return None, "unavailable"
    except (OSError, ValueError):
        return None, "unavailable"

    from src.scraping.crawl_policy import READER_BLOCK_MARKERS
    cleaned = raw.strip()
    lowered = cleaned.lower()
    if len(cleaned) < 200 or any(marker in lowered for marker in READER_BLOCK_MARKERS):
        return None, "blocked"
    return cleaned[:16_000], "ok"
