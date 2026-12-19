"""Policy-controlled single-hop requests, robots rules and document completion."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from src.scraping.crawl_policy import robots_decision, scoped
from src.scraping.remote_engine import crawler_rpc


def inspect_document(data, mime, url, scope, follow, metadata=None):
    title, links = None, []
    if mime in {"text/html", "application/xhtml+xml"}:
        soup = BeautifulSoup(data, "html.parser")
        title = soup.title.get_text(" ", strip=True)[:512] if soup.title else None
        if soup.select_one('#challenge-form, .cf-challenge, #challenge-running, .anomaly-modal') or (
                title and re.search(r"^(access denied|just a moment|captcha|verify you are human)", title, re.I)):
            return "challenge", None, []
        if metadata is not None:
            metadata["search_text"] = soup.get_text(" ", strip=True)[:32000].replace("\x00", "")
        if follow:
            links = [tag["href"] for tag in soup.select('link[rel~="next"][href],a[rel~="next"][href]')]
            if url.startswith("https://github.com/topics/"):
                links.extend(tag["href"] for tag in soup.select("article h3 a[href]", limit=50))
            links.extend(tag["href"] for tag in soup.find_all("a", href=True, limit=300))
    elif mime.endswith("xml") and follow:
        if b"<!ENTITY" in data.upper() or b"<!DOCTYPE" in data.upper() or b"\x00" in data:
            return "invalid_response", None, []
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError:
            return "invalid_response", None, []
        for tag in root.iter():
            if tag.tag.split("}")[-1] in {"loc", "link"}:
                links.append(tag.get("href") or tag.text or "")
                if len(links) >= 300:
                    break
    clean = (scoped(scope, link.strip(), url) for link in links if link.strip())
    return "retrieved", title, list(dict.fromkeys(u for u in clean if u))[:100]


class DocumentSession:
    def __init__(self, store, scope):
        self.store, self.scope = store, scope
        self.rules, self.next_request = {}, {}
        self.blocked = {}

    async def hop(self, url, limit, *, render=False):
        reserved = self.store.reserve(limit)
        if not reserved:
            return {"failure": "limit_exceeded"}
        response = await crawler_rpc(dict(op="document", url=url, limit=reserved, render=render), timeout_s=30)
        if "data" not in response:
            return {"failure": response.get("failure", "unavailable")}
        response["body"] = base64.b64decode(response.pop("data"), validate=True)
        used = max(response["bytes"], len(response["body"]))
        if response.get("failure") != "limit_exceeded":
            self.store.refund(max(0, reserved - used))
        return response

    async def denial(self, url):
        origin = urlsplit(url)._replace(path="", query="", fragment="").geturl()
        if origin in self.blocked:
            return self.blocked[origin]
        if origin not in self.rules:
            self.blocked[origin] = "robots_unavailable"
            robots = origin + "/robots.txt"
            for _ in range(5):
                response = await self.hop(robots, 524288)
                code = response.get("status")
                if response.get("failure"):
                    return self.blocked[origin]
                if code in (404, 410):
                    break
                if code == 200:
                    if b"<html" in response["body"][:1000].lower():
                        return self.blocked[origin]
                    break
                location = response["headers"].get("location")
                if code not in (301, 302, 303, 307, 308) or not location:
                    return self.blocked[origin]
                robots = scoped(self.scope, location, robots)
                if not robots or urlsplit(robots).hostname != urlsplit(origin).hostname or (
                        robots.startswith("http:") and origin.startswith("https:")):
                    return self.blocked[origin]
            else:
                return self.blocked[origin]
            self.blocked.pop(origin)
            self.rules[origin] = (response["body"].decode("utf8", "replace") if code == 200 else "",
                                  response["agent"])
            self.next_request[origin] = time.monotonic()
        text, agent = self.rules[origin]
        allowed, delay = robots_decision(text, url, agent)
        if not allowed or delay > 15:
            return "robots_denied" if not allowed else "crawl_delay_exceeds_budget"
        await asyncio.sleep(max(0, self.next_request[origin] + delay - time.monotonic()))
        self.next_request[origin] = time.monotonic()
        return None

    async def fetch(self, item):
        url = item["url"]
        doc = dict(final_url=url, status="unavailable", http_status=None, media_type=None,
                   content_hash=None, size_bytes=0, artifact_key=None, freshness={}, title=None, engine="http")
        if item["attempts"] > 3:
            doc["status"] = "interrupted"
            return doc, b"", []
        visited = set()
        for _ in range(6):
            doc["final_url"] = url
            if url in visited:
                doc["status"] = "redirect_loop"
                break
            visited.add(url)
            denial = "scope_denied" if not scoped(self.scope, url) else await self.denial(url)
            if denial:
                doc["status"] = denial
                break
            response = await self.hop(url, 4_000_000, render=True)
            code = doc["http_status"] = response.get("status")
            if response.get("failure"):
                doc["status"] = response["failure"]
                break
            if response.get("partial") or response.get("completion", "complete") not in {
                    "complete", "challenge", "render_required"}:
                doc["status"] = "partial"
                break
            headers = response["headers"]
            if code in (301, 302, 303, 307, 308):
                location = headers.get("location")
                url = scoped(self.scope, location, url) if location else None
                if not url:
                    doc["status"] = "redirect_denied"
                    break
                continue
            if code != 200:
                from src.net.recovery import parse_retry_after
                doc["retry_after"] = parse_retry_after(headers.get("retry-after"), max_seconds=3600)
                if code == 429:
                    self.blocked[urlsplit(url)._replace(path="", query="", fragment="").geturl()] = "rate_limited"
                doc["status"] = ("access_denied" if code in (401, 403, 451, 465) else
                                 "rate_limited" if code == 429 else "http_error")
                break
            mime = headers.get("content-type", "").partition(";")[0].lower().strip()
            doc["media_type"] = mime[:150].replace("\x00", "")
            if mime not in {"text/html", "application/xhtml+xml", "text/plain", "application/json",
                            "application/pdf", "application/ld+json", "text/csv", "application/atom+xml", "application/rss+xml",
                            "text/xml", "application/xml", "text/markdown"}:
                doc["status"] = "unsupported"
                break
            body = response["body"]
            if not body:
                doc["status"] = "empty"
                break
            if mime == "application/pdf" and b"%PDF-" not in body[:1024]:
                doc["status"] = "invalid_response"
                break
            if response.get("completion") == "challenge":
                doc["status"] = "challenge"
                break
            doc["engine"] = response.get("engine", "http")
            rendered = response.get("rendered")
            view = base64.b64decode(rendered, validate=True) if rendered else body
            if mime.startswith("text/"):
                doc["search_text"] = view[:32000].decode("utf8", "replace").replace("\x00", "")
            status, title, links = inspect_document(view, mime, url, self.scope,
                                                     item["depth"] < self.scope.max_depth, doc)
            doc["status"] = status
            if status != "retrieved":
                break
            doc.update(title=title.replace("\x00", "") if title else None, content_hash=hashlib.sha256(body).hexdigest(), size_bytes=len(body),
                       freshness={k: headers[k][:512].replace("\x00", "") for k in ("etag", "last-modified", "cache-control")
                                  if k in headers})
            if response.get("completion") == "render_required":
                doc["status"] = "partial"
                return doc, body, []
            if rendered and status == "retrieved":
                doc["_rendered"] = view
            return doc, body, links
        else:
            doc["status"] = "redirect_limit"
        return doc, b"", []
