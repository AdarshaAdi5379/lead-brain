from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

from src.enrichment.base import LeadContext


@dataclass(frozen=True)
class CacheEntry:
    status: str
    website_url: Optional[str] = None
    source: Optional[str] = None
    confidence: Optional[float] = None
    error: Optional[str] = None
    checked_at: float = 0.0


def query_key(lead: LeadContext) -> str:
    """Stable lookup key: one entry per business (name + location + category)."""
    parts = [
        lead.business_name or "",
        lead.city or "",
        lead.state or "",
        lead.category or "",
    ]
    if lead.address or lead.postal_code or lead.country:
        parts.extend([lead.address or "", lead.postal_code or "", lead.country or ""])
    payload = "|".join(str(part).strip().lower() for part in parts)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _is_fresh(checked_at: float, ttl_seconds: int) -> bool:
    return ttl_seconds <= 0 or (time.time() - float(checked_at)) <= ttl_seconds


class EnrichmentCache:
    """Local SQLite-backed cache for enrichment lookups.

    Avoids re-searching the same business within the TTL window (and within
    the same run, via an in-memory overlay). Failed lookups are never cached:
    transient errors must be retried on the next run.
    """

    def __init__(self, connection: sqlite3.Connection, ttl_days: int = 30) -> None:
        self.connection = connection
        self.ttl_seconds = max(0, int(ttl_days)) * 86_400
        self._memory: dict[str, CacheEntry] = {}

    def get(self, key: str) -> Optional[CacheEntry]:
        if key in self._memory:
            entry = self._memory[key]
            if _is_fresh(entry.checked_at, self.ttl_seconds):
                return entry
        row = self.connection.execute(
            "SELECT status, website_url, source, confidence, error, checked_at "
            "FROM website_enrichment_cache WHERE query_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        entry = CacheEntry(
            status=row[0],
            website_url=row[1],
            source=row[2],
            confidence=row[3],
            error=row[4],
            checked_at=float(row[5] or 0),
        )
        if not _is_fresh(entry.checked_at, self.ttl_seconds):
            return None
        self._memory[key] = entry
        return entry

    def set(self, key: str, entry: CacheEntry) -> None:
        ts = float(entry.checked_at or time.time())
        stored = CacheEntry(
            status=entry.status,
            website_url=entry.website_url,
            source=entry.source,
            confidence=entry.confidence,
            error=entry.error,
            checked_at=ts,
        )
        self.connection.execute(
            "INSERT OR REPLACE INTO website_enrichment_cache "
            "(query_key, status, website_url, source, confidence, error, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                stored.status,
                stored.website_url,
                stored.source,
                stored.confidence,
                stored.error,
                stored.checked_at,
            ),
        )
        self.connection.commit()
        self._memory[key] = stored


class PostgresEnrichmentCache:
    """PostgreSQL-backed cache using the ``website_enrichment_cache`` ORM table."""

    def __init__(self, engine: Any, ttl_days: int = 30) -> None:
        self._engine = engine
        self.ttl_seconds = max(0, int(ttl_days)) * 86_400
        self._memory: dict[str, CacheEntry] = {}

    def get(self, key: str) -> Optional[CacheEntry]:
        if key in self._memory and _is_fresh(self._memory[key].checked_at, self.ttl_seconds):
            return self._memory[key]
        from sqlalchemy.orm import Session

        from src.storage.models import WebsiteEnrichmentCache

        with Session(self._engine) as session:
            row = session.get(WebsiteEnrichmentCache, key)
            if row is None:
                return None
            entry = CacheEntry(
                status=row.status,
                website_url=row.website_url,
                source=row.source,
                confidence=row.confidence,
                error=row.error,
                checked_at=float(row.checked_at or 0),
            )
            if not _is_fresh(entry.checked_at, self.ttl_seconds):
                return None
            self._memory[key] = entry
            return entry

    def set(self, key: str, entry: CacheEntry) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.orm import Session

        from src.storage.models import WebsiteEnrichmentCache

        ts = float(entry.checked_at or time.time())
        stored = CacheEntry(
            status=entry.status,
            website_url=entry.website_url,
            source=entry.source,
            confidence=entry.confidence,
            error=entry.error,
            checked_at=ts,
        )
        with Session(self._engine) as session:
            stmt = pg_insert(WebsiteEnrichmentCache).values(
                query_key=key,
                status=stored.status,
                website_url=stored.website_url,
                source=stored.source,
                confidence=stored.confidence,
                error=stored.error,
                checked_at=stored.checked_at,
            )
            excluded = stmt.excluded
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["query_key"],
                    set_={
                        "status": excluded.status,
                        "website_url": excluded.website_url,
                        "source": excluded.source,
                        "confidence": excluded.confidence,
                        "error": excluded.error,
                        "checked_at": excluded.checked_at,
                    },
                )
            )
            session.commit()
        self._memory[key] = stored
