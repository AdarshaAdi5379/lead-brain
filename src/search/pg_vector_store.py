from __future__ import annotations

import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any, Iterator, Optional, Sequence

from sqlalchemy import Engine, delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from src.search.query import keyword_score
from src.search.vector_store import StoredHit, VectorStore, metadata_matches
from src.storage.models import JobSeed, Lead, LeadEmbedding
from src.storage.postgres_tenancy import coerce_uuid


class PgVectorStore(VectorStore):
    """Multi-tenant PostgreSQL pgvector (HNSW) + tsvector (GIN) vector store."""

    def __init__(
        self,
        session_factory: sessionmaker[Session] | Engine,
        workspace_id: uuid.UUID | str,
        *,
        dimensions: int = 384,
    ) -> None:
        if isinstance(session_factory, Engine):
            self._session_factory = sessionmaker(bind=session_factory, expire_on_commit=False)
        else:
            self._session_factory = session_factory
        self._workspace_id = coerce_uuid(workspace_id)
        self._dimensions = int(dimensions)

    @property
    def workspace_id(self) -> uuid.UUID:
        return self._workspace_id

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _validate_vector(self, vector: Sequence[float]) -> list[float]:
        floats = [float(v) for v in vector]
        if len(floats) != self._dimensions:
            raise ValueError(
                f"Expected {self._dimensions}-dimensional vector for pgvector, got {len(floats)}."
            )
        return floats

    def _index_is_current(self) -> Any:
        pending = exists(select(JobSeed.id).where(
            JobSeed.workspace_id == self._workspace_id,
            JobSeed.lead_id == LeadEmbedding.lead_id,
            JobSeed.status == "completed", JobSeed.published_at.is_not(None),
            JobSeed.indexed_at.is_(None),
        ))
        return ~pending

    def upsert(
        self,
        *,
        lead_id: int,
        vector: list[float],
        metadata: dict[str, Any],
        document_text: str,
        document_hash: str,
        embedding_hash: str,
        embedder_id: str,
        session: Optional[Session] = None,
    ) -> None:
        """Persist embedding + document_text inside one SQL transaction.

        PostgreSQL updates the persisted ``search_vector`` (tsvector GIN)
        generated column atomically as part of the same statement.
        """
        lid = int(lead_id)
        clean_vec = self._validate_vector(vector)
        now = datetime.now(timezone.utc)
        with (nullcontext(session) if session is not None else self._session()) as session:
            lead_exists = session.execute(
                select(Lead.id).where(
                    Lead.workspace_id == self._workspace_id,
                    Lead.id == lid,
                )
            ).scalar_one_or_none()
            if lead_exists is None:
                raise ValueError(
                    f"Lead {lid} does not exist in workspace {self._workspace_id}"
                )

            stmt = pg_insert(LeadEmbedding).values(
                lead_id=lid,
                workspace_id=self._workspace_id,
                document_hash=document_hash,
                embedding_hash=embedding_hash,
                embedder_id=embedder_id,
                document_text=document_text,
                metadata_json=dict(metadata),
                embedding=clean_vec,
                embedding_dim=len(clean_vec),
                updated_at=now,
            )
            excluded = stmt.excluded
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["lead_id"],
                    where=(LeadEmbedding.workspace_id == self._workspace_id),
                    set_={
                        "document_hash": excluded.document_hash,
                        "embedding_hash": excluded.embedding_hash,
                        "embedder_id": excluded.embedder_id,
                        "document_text": excluded.document_text,
                        "metadata_json": excluded.metadata_json,
                        "embedding": excluded.embedding,
                        "embedding_dim": excluded.embedding_dim,
                        "updated_at": now,
                    },
                )
            )

    def delete(self, lead_id: int) -> bool:
        with self._session() as session:
            res = session.execute(
                delete(LeadEmbedding).where(
                    LeadEmbedding.workspace_id == self._workspace_id,
                    LeadEmbedding.lead_id == int(lead_id),
                )
            )
            return bool(res.rowcount and res.rowcount > 0)

    def query(
        self, vector: list[float], top_k: int, where: Optional[dict[str, Any]] = None
    ) -> list[StoredHit]:
        limit = max(0, int(top_k))
        if limit == 0 or not vector:
            return []
        clean_vec = self._validate_vector(vector)
        fetch_k = max(limit * 5, 50) if where else limit
        distance_expr = LeadEmbedding.embedding.cosine_distance(clean_vec)
        with self._session() as session:
            rows = session.execute(
                select(
                    LeadEmbedding.lead_id,
                    LeadEmbedding.metadata_json,
                    distance_expr.label("distance"),
                )
                .where(LeadEmbedding.workspace_id == self._workspace_id, self._index_is_current())
                .order_by(distance_expr.asc(), LeadEmbedding.lead_id.asc())
                .limit(fetch_k)
            ).all()

        hits: list[StoredHit] = []
        for row in rows:
            metadata = dict(row.metadata_json or {})
            if where and not metadata_matches(metadata, where):
                continue
            similarity = max(0.0, min(1.0, 1.0 - float(row.distance)))
            hits.append(StoredHit(lead_id=int(row.lead_id), similarity=similarity))
            if len(hits) >= limit:
                break
        return hits

    def search_keyword(
        self,
        query_text: str,
        query_tokens: Sequence[str],
        *,
        where: Optional[dict[str, Any]] = None,
        limit: int = 100,
    ) -> dict[int, float]:
        """Full-text search using the GIN-indexed ``search_vector`` column."""
        if not query_tokens:
            return {}
        clean_text = " ".join(query_tokens)
        ts_query = func.plainto_tsquery("english", clean_text)
        rank_expr = func.ts_rank_cd(LeadEmbedding.search_vector, ts_query)
        with self._session() as session:
            rows = session.execute(
                select(
                    LeadEmbedding.lead_id,
                    LeadEmbedding.document_text,
                    LeadEmbedding.metadata_json,
                    rank_expr.label("fts_rank"),
                )
                .where(
                    LeadEmbedding.workspace_id == self._workspace_id,
                    LeadEmbedding.search_vector.op("@@")(ts_query),
                    self._index_is_current(),
                )
                .order_by(rank_expr.desc(), LeadEmbedding.lead_id.asc())
                .limit(max(1, int(limit)))
            ).all()

        matched: list[tuple[int, float, str]] = []
        for row in rows:
            metadata = dict(row.metadata_json or {})
            if where and not metadata_matches(metadata, where):
                continue
            matched.append(
                (int(row.lead_id), float(row.fts_rank or 0.0), str(row.document_text or ""))
            )
        if not matched:
            return {}
        max_rank = max(item[1] for item in matched)
        scores: dict[int, float] = {}
        for lead_id, raw_rank, doc_text in matched:
            rank_norm = (raw_rank / max_rank) if max_rank > 0.0 else 0.0
            kw = keyword_score(list(query_tokens), doc_text)
            scores[lead_id] = 0.5 * kw + 0.5 * rank_norm if kw > 0.0 else 0.25 * rank_norm
        return scores

    def get_embedding_row(self, lead_id: int) -> Optional[dict[str, Any]]:
        with self._session() as session:
            row = session.execute(
                select(LeadEmbedding).where(
                    LeadEmbedding.workspace_id == self._workspace_id,
                    LeadEmbedding.lead_id == int(lead_id),
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return {
                "lead_id": int(row.lead_id),
                "workspace_id": str(row.workspace_id),
                "document_hash": row.document_hash,
                "embedding_hash": row.embedding_hash,
                "embedder_id": row.embedder_id,
                "document_text": row.document_text,
                "metadata": dict(row.metadata_json or {}),
                "embedding": [float(x) for x in row.embedding],
                "embedding_dim": int(row.embedding_dim),
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }

    def get_embedding_rows(self, lead_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        clean_ids = [int(i) for i in lead_ids]
        if not clean_ids:
            return {}
        with self._session() as session:
            rows = session.execute(
                select(LeadEmbedding).where(
                    LeadEmbedding.workspace_id == self._workspace_id,
                    LeadEmbedding.lead_id.in_(clean_ids),
                )
            ).scalars()
            return {
                int(row.lead_id): {
                    "lead_id": int(row.lead_id),
                    "workspace_id": str(row.workspace_id),
                    "document_hash": row.document_hash,
                    "embedding_hash": row.embedding_hash,
                    "embedder_id": row.embedder_id,
                    "document_text": row.document_text,
                    "metadata": dict(row.metadata_json or {}),
                    "embedding": [float(x) for x in row.embedding],
                    "embedding_dim": int(row.embedding_dim),
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }
                for row in rows
            }

    def count(self) -> int:
        with self._session() as session:
            total = session.execute(
                select(func.count()).select_from(LeadEmbedding).where(
                    LeadEmbedding.workspace_id == self._workspace_id
                )
            ).scalar_one()
            return int(total)

    def clear(self) -> int:
        with self._session() as session:
            res = session.execute(
                delete(LeadEmbedding).where(LeadEmbedding.workspace_id == self._workspace_id)
            )
            return int(res.rowcount or 0)
