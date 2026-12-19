from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from src.opportunities.base import OpportunityReport
from src.scoring.base import LeadScore
from src.storage import chat as sqlite_chat
from src.storage import db as sqlite_db
from src.storage import leads as sqlite_leads
from src.storage import opportunities as sqlite_opportunities
from src.storage import runs as sqlite_runs
from src.storage import scores as sqlite_scores
from src.storage import search as sqlite_search
from src.storage import seo as sqlite_seo
from src.storage import technologies as sqlite_technologies
from src.storage import visual as sqlite_visual
from src.storage.repositories import ChatRepository, LeadRepository


class SqliteLeadRepository(LeadRepository):
    """SQLite implementation for local CLI/dev."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._publication = ContextVar("sqlite_publication", default=None)

    @contextmanager
    def publication(self):
        with self._connection() as cx, cx:
            cx.execute("BEGIN IMMEDIATE")
            token = self._publication.set(cx)
            try:
                yield
            finally:
                self._publication.reset(token)

    @staticmethod
    def _require_lead(cx, workspace_id, lead_id):
        if not cx.execute("SELECT 1 FROM leads WHERE workspace_id=? AND id=?",
                          (str(workspace_id), lead_id)).fetchone():
            raise ValueError("Lead not found in workspace")

    def record_observations(self, workspace_id: uuid.UUID | str, lead_id: int,
                            observations: list[dict[str, Any]]) -> None:
        from src.storage.evidence import record_sqlite
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            record_sqlite(cx, lead_id, observations)
            if self._publication.get() is None:
                cx.commit()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        active = self._publication.get()
        if active is not None:
            yield active
            return
        connection = sqlite_db.connect(self._db_path)
        sqlite_db.init_db(connection)
        try:
            yield connection
        finally:
            connection.close()

    def start_run(
        self,
        workspace_id: uuid.UUID | str,
        *,
        job_id: Optional[uuid.UUID | str] = None,
    ) -> int:
        del workspace_id, job_id
        with self._connection() as cx:
            return sqlite_runs.start_run(cx)

    def update_run_stats(
        self, workspace_id: uuid.UUID | str, run_id: int, stats: sqlite_runs.RunStats
    ) -> None:
        del workspace_id
        with self._connection() as cx:
            sqlite_runs.update_run_stats(cx, run_id, stats)

    def complete_run(self, workspace_id: uuid.UUID | str, run_id: int) -> None:
        del workspace_id
        with self._connection() as cx:
            sqlite_runs.complete_run(cx, run_id)

    def upsert_lead(
        self, workspace_id: uuid.UUID | str, lead: sqlite_leads.LeadUpsert
    ) -> str:
        with self._connection() as cx:
            return sqlite_leads.upsert_lead(cx, lead, workspace_id=str(workspace_id),
                                            commit=self._publication.get() is None)

    def get_lead_id_by_business_id(self, workspace_id, business_id: str) -> Optional[int]:
        with self._connection() as cx:
            row = cx.execute("SELECT id FROM leads WHERE workspace_id=? AND business_id=?",
                             (str(workspace_id), business_id)).fetchone()
            return int(row[0]) if row else None

    def find_business(self, workspace_id, lead):
        with self._connection() as cx:
            return sqlite_leads.find_business(cx, lead, workspace_id=str(workspace_id))

    def get_lead_id_by_url(self, workspace_id, normalized_url: str) -> Optional[int]:
        with self._connection() as cx:
            rows = cx.execute("SELECT id FROM leads WHERE workspace_id=? AND "
                              "(business_id=? OR website_url_normalized=?) LIMIT 2",
                              (str(workspace_id), normalized_url, normalized_url)).fetchall()
            return int(rows[0][0]) if len(rows) == 1 else None

    def get_lead(
        self, workspace_id: uuid.UUID | str, lead_id: int
    ) -> Optional[dict[str, Any]]:
        with self._connection() as cx:
            row = cx.execute(
                "SELECT * FROM leads WHERE id = ? AND workspace_id=?", (int(lead_id), str(workspace_id))
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            try:
                record["service_areas"] = json.loads(
                    record.get("service_areas_json") or "[]"
                )
            except (ValueError, TypeError):
                record["service_areas"] = []
            return record

    def list_leads(
        self,
        workspace_id: uuid.UUID | str,
        *,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._connection() as cx:
            rows = cx.execute(
                "SELECT * FROM leads WHERE workspace_id=? ORDER BY extracted_at DESC, id DESC LIMIT ? OFFSET ?",
                (str(workspace_id), int(limit), int(offset)),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                record = dict(row)
                try:
                    record["service_areas"] = json.loads(
                        record.get("service_areas_json") or "[]"
                    )
                except (ValueError, TypeError):
                    record["service_areas"] = []
                result.append(record)
            return result

    def query_lead_ids(
        self,
        workspace_id: uuid.UUID | str,
        *,
        page: int = 1,
        limit: int = 50,
        sort_by: str = "final_score",
        sort_dir: str = "desc",
        min_score: int = 0,
        priority: Optional[Sequence[str]] = None,
        category: Optional[Sequence[str]] = None,
        city: Optional[Sequence[str]] = None,
        country: Optional[Sequence[str]] = None,
        job_id: Optional[uuid.UUID | str] = None,
        qualified_only: bool = False,
        platform: Optional[str] = None,
        has_website: Optional[bool] = None,
        search: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
        assigned_to: Optional[Sequence[str]] = None,
        geo_bounds: Optional[tuple[Optional[float], Optional[float], Optional[float], Optional[float]]] = None,
    ) -> tuple[list[int], int]:
        effective_score = "COALESCE(lead_scores.final_score, leads.score, 0)"
        effective_priority = "COALESCE(NULLIF(lead_scores.priority_label, ''), leads.priority)"
        effective_status = "COALESCE(NULLIF(leads.status, ''), 'New')"

        clauses: list[str] = ["leads.workspace_id=?"]
        params: list[Any] = [str(workspace_id)]
        if int(min_score) > 0:
            clauses.append(f"{effective_score} >= ?")
            params.append(int(min_score))
        if priority:
            vals = [str(p) for p in priority if p]
            if vals:
                clauses.append(f"{effective_priority} IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if category:
            vals = [str(c).lower() for c in category if c]
            if vals:
                clauses.append(f"LOWER(COALESCE(leads.category, '')) IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if city:
            from src.storage.identity import city_filter_values
            vals = city_filter_values(city)
            if vals:
                clauses.append(f"LOWER(COALESCE(leads.city, '')) IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if country:
            from src.storage.identity import country_filter_values
            vals = country_filter_values(country)
            if vals:
                clauses.append(f"LOWER(COALESCE(leads.country, '')) IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if job_id is not None:
            return [], 0
        if qualified_only:
            from src.website_status import PROFILE, RETIRED
            retired = ",".join("?" for _ in RETIRED)
            clauses.append(
                "EXISTS (SELECT 1 FROM intelligence_observations obs WHERE obs.lead_id = leads.id "
                "AND obs.id = (SELECT MAX(id) FROM intelligence_observations WHERE lead_id=leads.id "
                "AND field='website_assessment' AND verification_status='observed') AND ("
                "(TRIM(COALESCE(leads.website_url,''))='' AND ((obs.method='independent_search' AND obs.value=?) "
                f"OR (obs.method='homepage_check' AND obs.value IN ({retired})))) OR "
                "(obs.method='homepage_check' AND obs.source_url=leads.website_url AND TRIM(leads.website_url)!='' "
                f"AND obs.value NOT IN ({retired},?) AND leads.enrichment_status IN ('technical_fix','redesign'))))"
            )
            params.extend((PROFILE, *RETIRED, *RETIRED, PROFILE))
        if platform:
            clauses.append("LOWER(COALESCE(leads.platform, '')) = ?")
            params.append(str(platform).lower())
        if has_website is True:
            clauses.append("leads.website_url IS NOT NULL AND TRIM(leads.website_url) != ''")
        elif has_website is False:
            clauses.append("(leads.website_url IS NULL OR TRIM(leads.website_url) = '')")
        if statuses:
            vals = [str(s).lower() for s in statuses if s]
            if vals:
                clauses.append(f"LOWER({effective_status}) IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if assigned_to:
            vals = [str(a).lower() for a in assigned_to if a]
            if vals:
                clauses.append(f"LOWER(COALESCE(leads.assigned_to, '')) IN ({','.join('?' * len(vals))})")
                params.extend(vals)
        if search:
            escaped = (
                str(search)
                .lower()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            clauses.append(
                "(LOWER(COALESCE(leads.business_name, '')) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(leads.website_url, '')) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(leads.category, '')) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(leads.city, '')) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(leads.country, '')) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(leads.address, '')) LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern, pattern, pattern, pattern])
        if geo_bounds is not None:
            min_lat, max_lat, min_lon, max_lon = geo_bounds
            clauses.append("leads.latitude IS NOT NULL AND leads.longitude IS NOT NULL")
            if min_lat is not None:
                clauses.append("leads.latitude >= ?")
                params.append(float(min_lat))
            if max_lat is not None:
                clauses.append("leads.latitude <= ?")
                params.append(float(max_lat))
            if min_lon is not None:
                clauses.append("leads.longitude >= ?")
                params.append(float(min_lon))
            if max_lon is not None:
                clauses.append("leads.longitude <= ?")
                params.append(float(max_lon))

        where_sql = " AND ".join(clauses)
        if sort_by == "extracted_at":
            sort_expr = "COALESCE(leads.extracted_at, '')"
        elif sort_by == "score":
            sort_expr = "COALESCE(leads.score, 0)"
        else:
            sort_expr = effective_score
        direction = "DESC" if sort_dir == "desc" else "ASC"
        offset = max(0, (max(1, int(page)) - 1) * max(1, int(limit)))

        join_sql = "FROM leads LEFT JOIN lead_scores ON lead_scores.lead_id = leads.id"
        with self._connection() as cx:
            total = int(
                cx.execute(
                    f"SELECT COUNT(*) {join_sql} WHERE {where_sql}", params
                ).fetchone()[0]
            )
            rows = cx.execute(
                f"SELECT leads.id {join_sql} WHERE {where_sql} "
                f"ORDER BY {sort_expr} {direction}, leads.id {direction} LIMIT ? OFFSET ?",
                [*params, max(1, int(limit)), offset],
            ).fetchall()
            return [int(r[0]) for r in rows], total

    def update_lead_actions(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        *,
        outreach_sent: bool,
        notes: str,
    ) -> bool:
        cleaned_notes = (notes or "").strip() or None
        with self._connection() as cx:
            cursor = cx.execute(
                """
                UPDATE leads
                SET
                  outreach_sent = ?,
                  outreach_sent_at = CASE
                    WHEN ? = 1 THEN COALESCE(outreach_sent_at, datetime('now'))
                    ELSE NULL
                  END,
                  notes = ?
                WHERE id = ? AND workspace_id=?
                """,
                (
                    1 if outreach_sent else 0,
                    1 if outreach_sent else 0,
                    cleaned_notes,
                    int(lead_id), str(workspace_id),
                ),
            )
            cx.commit()
            return cursor.rowcount > 0

    def update_crm_fields(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        *,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        last_contacted: Optional[str] = None,
        next_follow_up: Optional[str] = None,
        assigned_to: Optional[str] = None,
        best_contact_method: Optional[str] = None,
    ) -> bool:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            updated = sqlite_leads.update_crm_fields(
                cx,
                int(lead_id),
                status=status,
                notes=notes,
                last_contacted=last_contacted,
                next_follow_up=next_follow_up,
                assigned_to=assigned_to,
                best_contact_method=best_contact_method,
            )
            return updated > 0

    def replace_detections(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        detections: Sequence[Any],
    ) -> None:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            sqlite_technologies.replace_detections(cx, int(lead_id), list(detections), commit=self._publication.get() is None)

    def replace_seo_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            return sqlite_seo.replace_audit(cx, int(lead_id), site, pages, commit=self._publication.get() is None)

    def replace_visual_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            return sqlite_visual.replace_visual_audit(cx, int(lead_id), site, pages, commit=self._publication.get() is None)

    def replace_score(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        score: LeadScore,
    ) -> int:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            return sqlite_scores.replace_score(cx, int(lead_id), score, commit=self._publication.get() is None)

    def replace_opportunities(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        report: OpportunityReport,
    ) -> int:
        with self._connection() as cx:
            self._require_lead(cx, workspace_id, lead_id)
            return sqlite_opportunities.replace_opportunities(cx, int(lead_id), report, commit=self._publication.get() is None)

    def leads_intelligence(
        self,
        workspace_id: uuid.UUID | str,
        *,
        lead_ids: Optional[Sequence[int]] = None,
        run_id: Optional[int] = None,
    ) -> dict[int, dict[str, Any]]:
        with self._connection() as cx:
            return sqlite_search.leads_intelligence(
                cx,
                workspace_id=str(workspace_id),
                lead_ids=list(lead_ids) if lead_ids is not None else None,
                run_id=run_id,
            )

    def seo_page_audits(
        self, workspace_id: uuid.UUID | str, seo_audit_id: int
    ) -> list[dict[str, Any]]:
        with self._connection() as cx:
            if not cx.execute("SELECT 1 FROM seo_audits a JOIN leads l ON l.id=a.lead_id "
                              "WHERE a.id=? AND l.workspace_id=?", (seo_audit_id, str(workspace_id))).fetchone():
                return []
            return sqlite_seo.page_audits_for_audit(cx, int(seo_audit_id))

    def visual_page_audits(
        self, workspace_id: uuid.UUID | str, visual_audit_id: int
    ) -> list[dict[str, Any]]:
        with self._connection() as cx:
            if not cx.execute("SELECT 1 FROM visual_audits a JOIN leads l ON l.id=a.lead_id "
                              "WHERE a.id=? AND l.workspace_id=?", (visual_audit_id, str(workspace_id))).fetchone():
                return []
            return sqlite_visual.page_audits_for_audit(cx, int(visual_audit_id))


class SqliteChatRepository(ChatRepository):
    """Single-tenant SQLite implementation of ``ChatRepository``."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite_db.connect(self._db_path)
        sqlite_db.init_db(connection)
        try:
            yield connection
        finally:
            connection.close()

    def create_session(self, workspace_id: uuid.UUID | str, session_id: str) -> None:
        del workspace_id
        with self._connection() as cx:
            sqlite_chat.create_session(cx, session_id)

    def touch_session(self, workspace_id: uuid.UUID | str, session_id: str) -> None:
        del workspace_id
        with self._connection() as cx:
            sqlite_chat.touch_session(cx, session_id)

    def append_message(
        self,
        workspace_id: uuid.UUID | str,
        *,
        session_id: str,
        role: str,
        message: str,
        retrieved_lead_ids: Optional[list[int]] = None,
        intent: Optional[str] = None,
    ) -> int:
        del workspace_id
        with self._connection() as cx:
            return sqlite_chat.append_message(
                cx,
                session_id=session_id,
                role=role,
                message=message,
                retrieved_lead_ids=retrieved_lead_ids,
                intent=intent,
            )

    def messages_for_session(
        self,
        workspace_id: uuid.UUID | str,
        session_id: str,
        *,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        del workspace_id
        with self._connection() as cx:
            return sqlite_chat.messages_for_session(cx, session_id, limit=limit)

    def delete_session(self, workspace_id: uuid.UUID | str, session_id: str) -> int:
        del workspace_id
        with self._connection() as cx:
            return sqlite_chat.delete_session(cx, session_id)

    def last_session_id(self, workspace_id: uuid.UUID | str) -> Optional[str]:
        del workspace_id
        with self._connection() as cx:
            return sqlite_chat.last_session_id(cx)

    def count_monthly_assistant_messages(
        self, workspace_id: uuid.UUID | str, *, since: datetime
    ) -> int:
        del workspace_id
        with self._connection() as cx:
            return sqlite_chat.count_assistant_messages_since(cx, since=since)
