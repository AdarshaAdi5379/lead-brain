"""Opt-in fixed-origin search adapters, with no answer generation or redirects."""
from __future__ import annotations

import json
import os
import time
import requests

from src.enrichment.search import SearchUnavailable


def configured(name):
    # URLs can enter persistent task checkpoints even with the query cache off.
    if name == "brave" and os.getenv("BRAVE_STORAGE_ALLOWED") != "1":
        return False
    return bool(os.getenv(name.upper() + "_API_KEY", "").strip())


def search(name, query, config):
    if not configured(name):
        raise SearchUnavailable("Provider disabled.")
    key = os.environ[name.upper() + "_API_KEY"].strip()
    if name == "brave":
        method, url = "GET", "https://api.search.brave.com/res/v1/web/search"
        options = dict(headers={"X-Subscription-Token": key, "Accept": "application/json"},
                       params={"q": query, "count": 10})
    else:
        method, url = "POST", "https://api.tavily.com/search"
        options = dict(headers={"Authorization": "Bearer " + key},
                       json=dict(query=query, search_depth="basic", max_results=10,
                                 include_answer=False, include_raw_content=False))
    timeout = min(10, config.search_timeout_s)
    deadline = time.monotonic() + timeout
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.request(method, url, **options, timeout=timeout, stream=True,
                                allow_redirects=False) as response:
                if response.status_code != 200:
                    raise SearchUnavailable(f"{name} HTTP {response.status_code}", response.headers)
                body = bytearray()
                for chunk in response.iter_content(16384):
                    body.extend(chunk)
                    if len(body) > 1_000_000 or time.monotonic() > deadline:
                        raise SearchUnavailable(f"{name} response exceeded budget")
        data = json.loads(body)
        rows = data["web"]["results"] if name == "brave" else data["results"]
        if not isinstance(rows, list) or data.get("error"):
            raise ValueError()
        return [(row["url"], f"{row.get('title', '')} {row.get('description') or row.get('content', '')}"[:2400])
                for row in rows[:10] if isinstance(row["url"], str)]
    except (ValueError, KeyError, TypeError, AttributeError, requests.RequestException):
        raise SearchUnavailable(f"{name} unavailable or invalid response") from None
