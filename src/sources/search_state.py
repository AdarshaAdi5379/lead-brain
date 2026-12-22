"""Worker-local search accounting. Public snapshots contain no queries, keys or URLs."""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from src import settings
from src.discovery._http import cache_key
from src.discovery.cache import DiskCache
from src.enrichment.search import SearchUnavailable

LIMITS = {"searxng": 500, "duckduckgo": 50, "exa": 25, "brave": 0, "tavily": 0}
_LOCKS = {name: threading.Lock() for name in LIMITS}


def limit(name):
    try:
        return max(0, int(os.getenv(f"SEARCH_{name.upper()}_DAILY_LIMIT", LIMITS[name])))
    except ValueError:
        return 0


def ttl():
    try:
        return min(168, max(0, int(os.getenv("SEARCH_CACHE_HOURS", "24"))))
    except ValueError:
        return 0


def root():
    return Path(settings.DISCOVERY_CACHE_DIR) / "search_state"


def save(path, value):
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def publish_config(providers):
    root().mkdir(parents=True, exist_ok=True)
    save(root() / "config.json", dict(enabled=providers, hours=ttl(),
                                     limits={name: limit(name) for name in LIMITS}))


def read(name):
    path = root() / (name + ".json")
    data = json.loads(path.read_text()) if path.exists() else {}
    day = int(time.time() // 86400)
    if data.get("day") != day:
        data.update(day=day, used=0, hits=0)
    return data


def snapshot():
    try:
        config = json.loads((root() / "config.json").read_text())
        rows = []
        for name, cap in config["limits"].items():
            state = read(name)
            remaining = max(0, cap - state["used"])
            until = state.get("until", 0)
            status = ("disabled" if name not in config["enabled"] else
                      "budget exhausted" if not remaining else
                      "cooldown" if until > time.time() else
                      state.get("outcome", "untested"))
            rows.append(dict(provider=name, status=status, remaining=remaining, limit=cap,
                             used=state["used"], hits=state["hits"], last=state.get("outcome"),
                             engines=state.get("engines", []), updated=state.get("updated"),
                             retry=until if until > time.time() else None))
        return dict(providers=rows, hours=config["hours"])
    except (OSError, ValueError, KeyError, TypeError):
        return dict(providers=[])


@contextmanager
def locked(name):
    # Serialize identical misses and daily reservations across ARQ processes.
    with _LOCKS[name]:
        root().mkdir(parents=True, exist_ok=True)
        with (root() / (name + ".lock")).open("a") as handle:
            if os.name == "posix":
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield


def evidence_key(name, query, config, workspace, scope, discovery):
    endpoint = {"searxng": config.searxng_url, "duckduckgo": config.search_url}.get(name, name)
    return cache_key("source_v1", str(workspace), scope, name, endpoint,
                     "discovery" if discovery else "verification", " ".join(query.casefold().split()))


def cache(config):
    return DiskCache(root() / "results", ttl_hours=min(ttl(), config.cache_ttl_days * 24))


def run(name, key, config, fetch, classify, trace, *, cache_only=False):
    path = root() / (name + ".json")
    with locked(name):
        data = read(name)
        if key:
            cached = cache(config).get(key)
            if cached:
                data["hits"] += 1
                save(path, data)
                trace["cached"] = True
                return [tuple(hit) for hit in cached]
        if cache_only:
            return None
        if data.get("until", 0) > time.time():
            raise SearchUnavailable(f"{name} cooldown active.")
        if data["used"] >= limit(name):
            raise SearchUnavailable(f"{name} daily budget exhausted.")
        data.update(used=data["used"] + 1, updated=time.time(), outcome="pending", engines=[])
        save(path, data)
        trace["requested"] = True
        try:
            results, engines = fetch()
        except Exception as exc:
            outcome = classify(exc)
            data["failures"] = data.get("failures", 0) + 1
            delay = 60 if data["failures"] >= 2 else 0
            if outcome in {"challenge", "access_denied", "rate_limited"}:
                delay = 900
            if outcome == "rate_limited" and "limit reached" in str(exc).lower():
                delay = 86400
            data.update(outcome=outcome, until=time.time() + max(delay, getattr(exc, "retry_after", 0)))
            save(path, data)
            raise
        data.update(outcome="degraded" if engines else "success" if results else "empty",
                    engines=engines, until=0, failures=0)
        save(path, data)
        if results and key and ttl() and config.cache_ttl_days > 0:
            cache(config).set(key, results)
        return results
