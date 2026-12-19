from __future__ import annotations

"""Workspace-aware page cache with freshness TTL, HTTP validator metadata, and version checks."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

CACHE_EXTRACTOR_VERSION = "2"


def content_hash(text: str) -> str:
    """Stable sha256 of cleaned text, used to detect page changes over time."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _parse_ts(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso_now(now: Optional[float] = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@dataclass(frozen=True)
class CacheLookupResult:
    """Structured result distinguishing fresh hits, stale hits, version mismatch, and misses."""

    status: str  # "hit_fresh" | "stale" | "miss" | "version_mismatch"
    text: Optional[str] = None
    html: Optional[str] = None
    content_hash: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    fetched_at: Optional[str] = None
    observed_at: Optional[str] = None
    age_s: Optional[float] = None
    final_url: Optional[str] = None
    content_type: Optional[str] = None
    extractor_version: Optional[str] = None

    @property
    def is_fresh(self) -> bool:
        return self.status == "hit_fresh" and self.text is not None

    @property
    def is_stale(self) -> bool:
        return self.status in {"stale", "version_mismatch"} and self.text is not None


class PageCache:
    """Bounded disk-backed page cache with freshness TTL, conditional validators, and workspace isolation."""

    def __init__(
        self,
        cache_dir: Path,
        cache_file: str = "pages.json",
        *,
        default_ttl_s: Optional[float] = None,
        extractor_version: str = CACHE_EXTRACTOR_VERSION,
    ) -> None:
        self._dir = Path(cache_dir)
        self._file = self._dir / cache_file
        self._default_ttl_s = default_ttl_s
        self._extractor_version = str(extractor_version)
        self._memory: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._lock = threading.Lock()

    @staticmethod
    def _cache_key(url: str, workspace_id: Optional[str] = None) -> str:
        if workspace_id:
            return f"{workspace_id}::{url}"
        return url

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._file.exists():
            return
        try:
            with self._file.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._memory = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self._memory = {}

    def _save(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump(self._memory, handle, ensure_ascii=False)
            tmp.replace(self._file)
        except OSError:
            pass

    def _record_for(self, url: str, workspace_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        key = self._cache_key(url, workspace_id)
        with self._lock:
            self._load()
            record = self._memory.get(key)
        return dict(record) if isinstance(record, dict) else None

    def get(self, url: str, *, workspace_id: Optional[str] = None) -> Optional[str]:
        """Return cached text regardless of age (backward-compatible accessor), or None on miss."""
        if not url:
            return None
        record = self._record_for(url, workspace_id)
        if not record:
            return None
        text = record.get("text")
        return text if isinstance(text, str) else None

    def get_html(self, url: str, *, workspace_id: Optional[str] = None) -> Optional[str]:
        """Return cached raw HTML fragment or None on miss."""
        if not url:
            return None
        record = self._record_for(url, workspace_id)
        if not record:
            return None
        html = record.get("html")
        return html if isinstance(html, str) and html else None

    def get_hash(self, url: str, *, workspace_id: Optional[str] = None) -> Optional[str]:
        if not url:
            return None
        record = self._record_for(url, workspace_id)
        if not record:
            return None
        value = record.get("hash")
        return value if isinstance(value, str) else None

    def lookup(
        self,
        url: str,
        *,
        max_age_s: Optional[float] = None,
        workspace_id: Optional[str] = None,
        required_version: Optional[str] = None,
        now: Optional[float] = None,
    ) -> CacheLookupResult:
        """Look up a URL with explicit freshness, version, and conditional-validator metadata."""
        if not url:
            return CacheLookupResult(status="miss")
        record = self._record_for(url, workspace_id)
        if not record or not isinstance(record.get("text"), str):
            return CacheLookupResult(status="miss")
        if record.get("ok") is False or record.get("partial") is True:
            return CacheLookupResult(status="miss")
        status_code = record.get("http_status")
        if isinstance(status_code, int) and status_code >= 400:
            return CacheLookupResult(status="miss")

        ttl = self._default_ttl_s if max_age_s is None else max_age_s
        version_wanted = str(required_version or self._extractor_version)
        entry_version = str(record.get("extractor_version") or "")
        current_ts = time.time() if now is None else float(now)
        fetched_ts = _parse_ts(record.get("fetched_at"))
        age_s = max(0.0, current_ts - fetched_ts) if fetched_ts is not None else None

        common = dict(
            text=record.get("text"),
            html=record.get("html") if isinstance(record.get("html"), str) and record.get("html") else None,
            content_hash=record.get("hash") if isinstance(record.get("hash"), str) else None,
            etag=record.get("etag") if isinstance(record.get("etag"), str) else None,
            last_modified=record.get("last_modified") if isinstance(record.get("last_modified"), str) else None,
            fetched_at=record.get("fetched_at") if isinstance(record.get("fetched_at"), str) else None,
            observed_at=record.get("observed_at") if isinstance(record.get("observed_at"), str) else None,
            age_s=age_s,
            final_url=record.get("final_url") if isinstance(record.get("final_url"), str) else None,
            content_type=record.get("content_type") if isinstance(record.get("content_type"), str) else None,
            extractor_version=entry_version or None,
        )

        if entry_version and entry_version != version_wanted:
            return CacheLookupResult(status="version_mismatch", **common)
        if ttl is not None:
            if fetched_ts is None:
                # Legacy cache records without fetch timestamp are always treated as stale under TTL.
                return CacheLookupResult(status="stale", **common)
            if ttl <= 0.0 or age_s is None or age_s > ttl:
                return CacheLookupResult(status="stale", **common)
        return CacheLookupResult(status="hit_fresh", **common)

    def put(
        self,
        url: str,
        text: str,
        html: Optional[str] = None,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        final_url: Optional[str] = None,
        http_status: Optional[int] = None,
        content_type: Optional[str] = None,
        workspace_id: Optional[str] = None,
        extractor_version: Optional[str] = None,
        fetched_at: Optional[str] = None,
        observed_at: Optional[str] = None,
        ok: bool = True,
        partial: bool = False,
        now: Optional[float] = None,
    ) -> None:
        """Persist a complete successful observation; never cache failures or partials."""
        if not url or not ok or partial:
            return
        if http_status is not None and http_status >= 400:
            return

        text = text or ""
        new_hash = content_hash(text)
        now_iso = fetched_at or _iso_now(now)
        key = self._cache_key(url, workspace_id)

        with self._lock:
            self._load()
            prev = self._memory.get(key)
            prev_hash = prev.get("hash") if isinstance(prev, dict) else None
            prev_observed = prev.get("observed_at") if isinstance(prev, dict) else None
            # Keep original observation timestamp when normalized content hash did not change.
            resolved_observed = observed_at or (
                prev_observed if isinstance(prev_observed, str) and prev_hash == new_hash else now_iso
            )
            record: dict[str, Any] = {
                "hash": new_hash,
                "text": text,
                "fetched_at": now_iso,
                "observed_at": resolved_observed,
                "extractor_version": str(extractor_version or self._extractor_version),
                "ok": True,
                "partial": False,
            }
            if html:
                record["html"] = html
            if etag:
                record["etag"] = etag
            if last_modified:
                record["last_modified"] = last_modified
            if final_url:
                record["final_url"] = final_url
            if http_status is not None:
                record["http_status"] = int(http_status)
            if content_type:
                record["content_type"] = content_type
            if workspace_id:
                record["workspace_id"] = workspace_id
            self._memory[key] = record
            self._save()

    def refresh_revalidated(
        self,
        url: str,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        workspace_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Update fetch timestamp on 304 Not Modified without altering content hash/observed_at."""
        if not url:
            return False
        key = self._cache_key(url, workspace_id)
        now_iso = _iso_now(now)
        with self._lock:
            self._load()
            existing = self._memory.get(key)
            if not isinstance(existing, dict) or not isinstance(existing.get("text"), str):
                return False
            updated = dict(existing)
            updated["fetched_at"] = now_iso
            if etag:
                updated["etag"] = etag
            if last_modified:
                updated["last_modified"] = last_modified
            updated.setdefault("extractor_version", self._extractor_version)
            self._memory[key] = updated
            self._save()
            return True

    def invalidate(self, url: str, *, workspace_id: Optional[str] = None) -> bool:
        """Remove a cached page entry cleanly (e.g. policy change or invalidation)."""
        if not url:
            return False
        key = self._cache_key(url, workspace_id)
        with self._lock:
            self._load()
            removed = self._memory.pop(key, None) is not None
            if removed:
                self._save()
            return removed

    def status(self) -> dict[str, int]:
        with self._lock:
            self._load()
            return {"entries": len(self._memory)}

    def clear(self) -> int:
        with self._lock:
            self._loaded = True
            count = len(self._memory)
            self._memory = {}
            try:
                self._file.unlink(missing_ok=True)
            except OSError:
                pass
            return count
