from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator, Optional, Sequence

from sqlalchemy import Engine, literal_column, and_, case, create_engine, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from src.contact.sources import better_contact
from src.opportunities.base import OpportunityReport
from src.scoring.base import LeadScore
from src.storage.identity import (
    candidate_keys,
    city_filter_values,
    country_filter_values,
    match_business,
    updated_identity,
)
from src.storage.leads import LeadUpsert, _business_dedupe_key, _normalize_blank_fields
from src.storage.models import IntelligenceObservation, JobSeed, Lead, LeadScoreRecord, Run
from src.storage.normalization import normalize_url_for_dedupe
from src.storage.postgres_intelligence import (
    decode_lead_record,
    load_intelligence_tx,
    load_seo_pages_tx,
    load_visual_pages_tx,
    replace_detections_tx,
    replace_opportunities_tx,
    replace_score_tx,
    replace_seo_audit_tx,
    replace_visual_audit_tx,
)
from src.storage.postgres_tenancy import coerce_uuid
from src.storage.artifact_lifecycle import lock_artifact_key
from src.storage.repositories import LeadRepository
from src.storage.runs import RunStats


def create_pg_engine(database_url: str, *, pool_size: int = 5, max_overflow: int = 10) -> Engine:
    """Create a pooled SQLAlchemy engine for PostgreSQL."""
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}


class PostgresLeadRepository(LeadRepository):
    """Multi-tenant PostgreSQL implementation of ``LeadRepository``."""

    def __init__(self, session_factory: sessionmaker[Session] | Engine) -> None:
        if isinstance(session_factory, Engine):
            self._session_factory = sessionmaker(bind=session_factory, expire_on_commit=False)
        else:
            self._session_factory = session_factory
        self._publication_session: ContextVar[Optional[Session]] = ContextVar(
            "lead_publication_session", default=None
        )

    def record_observations(self, workspace_id: uuid.UUID | str, lead_id: int,
                            observations: list[dict[str, Any]]) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            from src.storage.postgres_intelligence import require_lead_in_workspace
            require_lead_in_workspace(session, ws_uuid, int(lead_id))
            session.add_all([IntelligenceObservation(workspace_id=ws_uuid, lead_id=int(lead_id), **item)
                             for item in observations])
            self._materialize(session, ws_uuid, lead_id)

    @staticmethod
    def _materialize(session, ws, lead_id):
        from src.storage.evidence import project_evidence
        rows = session.execute(select(IntelligenceObservation).where(
            IntelligenceObservation.workspace_id == ws,
            IntelligenceObservation.lead_id == lead_id,
        ).order_by(IntelligenceObservation.id)).scalars().all()
        if rows:
            item = session.execute(select(Lead).where(
                Lead.workspace_id == ws, Lead.id == lead_id
            ).execution_options(populate_existing=True)).scalar_one()
            original = _row_to_dict(item)
            projected = project_evidence(original, [_row_to_dict(row) for row in rows])["lead"]
            for key, value in original.items():
                if projected[key] != value:
                    setattr(item, key, projected[key])
            session.flush()

    @contextmanager
    def publication_session(self, session: Session) -> Iterator[None]:
        """Join lead and derived writes to the caller's transaction."""
        token = self._publication_session.set(session)
        try:
            yield
        finally:
            self._publication_session.reset(token)

    @contextmanager
    def _session(self) -> Iterator[Session]:
        active = self._publication_session.get()
        if active is not None:
            yield active
            return
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # -- Runs ----------------------------------------------------------------

    def start_run(
        self,
        workspace_id: uuid.UUID | str,
        *,
        job_id: Optional[uuid.UUID | str] = None,
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        j_uuid = coerce_uuid(job_id) if job_id is not None else None
        with self._session() as session:
            if j_uuid is not None:
                existing = session.execute(
                    select(Run.id)
                    .where(
                        Run.workspace_id == ws_uuid,
                        Run.job_id == j_uuid,
                        Run.completed_at.is_(None),
                    )
                    .order_by(Run.id.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if existing is not None:
                    return int(existing)
            run = Run(workspace_id=ws_uuid, job_id=j_uuid, started_at=datetime.now(timezone.utc))
            session.add(run)
            session.flush()
            return int(run.id)

    def update_run_stats(
        self, workspace_id: uuid.UUID | str, run_id: int, stats: RunStats
    ) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            session.execute(
                update(Run)
                .where(Run.id == int(run_id), Run.workspace_id == ws_uuid)
                .values(
                    total_urls_processed=int(stats.total_urls_processed),
                    successful_extractions=int(stats.successful_extractions),
                    failed_extractions=int(stats.failed_extractions),
                    total_cost_usd=float(stats.total_cost_usd),
                )
            )

    def complete_run(self, workspace_id: uuid.UUID | str, run_id: int) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            session.execute(
                update(Run)
                .where(Run.id == int(run_id), Run.workspace_id == ws_uuid)
                .values(completed_at=datetime.now(timezone.utc))
            )

    # -- Leads ---------------------------------------------------------------

    def upsert_lead(
        self, workspace_id: uuid.UUID | str, lead: LeadUpsert
    ) -> str:
        ws_uuid = coerce_uuid(workspace_id)
        lead = _normalize_blank_fields(lead)
        normalized_url = (lead.dedupe_key or "").strip()
        if not normalized_url:
            normalized_url = normalize_url_for_dedupe(lead.website_url)
        if not normalized_url:
            normalized_url = _business_dedupe_key(
                business_name=lead.business_name,
                city=lead.city,
                state=lead.state,
                category=lead.category,
            )
        if not normalized_url:
            raise ValueError(
                "Cannot upsert lead without a website URL unless business_name is present "
                "(used to create a dedupe key)."
            )

        with self._session() as session:
            if lead.run_id is not None:
                run_row = session.execute(
                    select(Run.id).where(Run.id == int(lead.run_id), Run.workspace_id == ws_uuid)
                ).scalar_one_or_none()
                if run_row is None:
                    raise ValueError(
                        f"run_id {lead.run_id} does not exist in workspace {ws_uuid}; create the run first"
                    )

            business_id = self.find_business(ws_uuid, lead, session=session) or str(uuid.uuid4())

            existing = session.execute(
                select(
                    Lead.phone,
                    Lead.email,
                    Lead.phone_source,
                    Lead.email_source,
                    Lead.phone_confidence,
                    Lead.email_confidence,
                    Lead.id, Lead.branch_identity,
                ).where(
                    Lead.workspace_id == ws_uuid,
                    Lead.business_id == business_id,
                )
            ).first()
            if existing is not None:
                phone, phone_source, phone_confidence = better_contact(
                    existing[0], existing[2], existing[4],
                    lead.phone, lead.phone_source, lead.phone_confidence,
                )
                email, email_source, email_confidence = better_contact(
                    existing[1], existing[3], existing[5],
                    lead.email, lead.email_source, lead.email_confidence,
                )
            else:
                phone, phone_source, phone_confidence = lead.phone, lead.phone_source, lead.phone_confidence
                email, email_source, email_confidence = lead.email, lead.email_source, lead.email_confidence

            service_areas_json = (
                json.dumps([str(a) for a in lead.service_areas], ensure_ascii=False)
                if lead.service_areas
                else None
            )
            now = datetime.now(timezone.utc)
            values = {
                "workspace_id": ws_uuid,
                "run_id": lead.run_id,
                "business_name": lead.business_name,
                "phone": phone,
                "email": email,
                "phone_source": phone_source,
                "email_source": email_source,
                "phone_confidence": phone_confidence,
                "email_confidence": email_confidence,
                "website_url": lead.website_url,
                "normalized_url": normalized_url,
                "business_id": business_id,
                "branch_identity": updated_identity(lead, existing[7] if existing else None),
                "platform": lead.platform,
                "complexity": lead.complexity,
                "load_speed": lead.load_speed,
                "city": lead.city,
                "state": lead.state,
                "category": lead.category,
                "score": lead.score,
                "priority": lead.priority,
                "extraction_success": bool(lead.extraction_success),
                "extracted_at": now,
                "last_error": lead.last_error,
                "source": lead.source,
                "osm_id": lead.osm_id,
                "osm_type": lead.osm_type,
                "latitude": lead.latitude,
                "longitude": lead.longitude,
                "address": lead.address,
                "opening_hours": lead.opening_hours,
                "country": lead.country,
                "owner_name": lead.owner_name,
                "postal_code": lead.postal_code,
                "facebook_url": lead.facebook_url,
                "instagram_url": lead.instagram_url,
                "linkedin_url": lead.linkedin_url,
                "twitter_url": lead.twitter_url,
                "youtube_url": lead.youtube_url,
                "whatsapp_url": lead.whatsapp_url,
                "contact_page_url": lead.contact_page_url,
                "contact_form_url": lead.contact_form_url,
                "google_maps_url": lead.google_maps_url,
                "service_areas_json": service_areas_json,
                "enrichment_status": lead.enrichment_status,
                "enrichment_source": lead.enrichment_source,
                "enrichment_confidence": lead.enrichment_confidence,
                "enrichment_last_error": lead.enrichment_last_error,
                "enrichment_last_checked_at": lead.enrichment_last_checked_at,
            }
            insert_stmt = pg_insert(Lead).values(**values)
            excluded = insert_stmt.excluded

            def _preserve_text(col: Any, excluded_col: Any) -> Any:
                return func.coalesce(func.nullif(func.btrim(excluded_col), ""), col)

            update_cols = {
                "normalized_url": excluded.normalized_url if lead.website_url else Lead.normalized_url,
                "branch_identity": excluded.branch_identity,
                "run_id": excluded.run_id,
                "business_name": _preserve_text(Lead.business_name, excluded.business_name),
                "phone": excluded.phone,
                "email": excluded.email,
                "phone_source": excluded.phone_source,
                "email_source": excluded.email_source,
                "phone_confidence": excluded.phone_confidence,
                "email_confidence": excluded.email_confidence,
                "website_url": _preserve_text(Lead.website_url, excluded.website_url),
                "platform": excluded.platform,
                "complexity": excluded.complexity,
                "load_speed": excluded.load_speed,
                "city": _preserve_text(Lead.city, excluded.city),
                "state": _preserve_text(Lead.state, excluded.state),
                "category": _preserve_text(Lead.category, excluded.category),
                "score": excluded.score,
                "priority": excluded.priority,
                "extraction_success": excluded.extraction_success,
                "extracted_at": now,
                "last_error": excluded.last_error,
                "source": _preserve_text(Lead.source, excluded.source),
                "osm_id": _preserve_text(Lead.osm_id, excluded.osm_id),
                "osm_type": _preserve_text(Lead.osm_type, excluded.osm_type),
                "latitude": func.coalesce(excluded.latitude, Lead.latitude),
                "longitude": func.coalesce(excluded.longitude, Lead.longitude),
                "address": _preserve_text(Lead.address, excluded.address),
                "opening_hours": _preserve_text(Lead.opening_hours, excluded.opening_hours),
                "country": _preserve_text(Lead.country, excluded.country),
                "owner_name": _preserve_text(Lead.owner_name, excluded.owner_name),
                "postal_code": _preserve_text(Lead.postal_code, excluded.postal_code),
                "facebook_url": _preserve_text(Lead.facebook_url, excluded.facebook_url),
                "instagram_url": _preserve_text(Lead.instagram_url, excluded.instagram_url),
                "linkedin_url": _preserve_text(Lead.linkedin_url, excluded.linkedin_url),
                "twitter_url": _preserve_text(Lead.twitter_url, excluded.twitter_url),
                "youtube_url": _preserve_text(Lead.youtube_url, excluded.youtube_url),
                "whatsapp_url": _preserve_text(Lead.whatsapp_url, excluded.whatsapp_url),
                "contact_page_url": _preserve_text(Lead.contact_page_url, excluded.contact_page_url),
                "contact_form_url": _preserve_text(Lead.contact_form_url, excluded.contact_form_url),
                "google_maps_url": _preserve_text(Lead.google_maps_url, excluded.google_maps_url),
                "service_areas_json": case(
                    (
                        (excluded.service_areas_json.is_(None))
                        | (func.btrim(excluded.service_areas_json) == "")
                        | (excluded.service_areas_json == "[]"),
                        Lead.service_areas_json,
                    ),
                    else_=excluded.service_areas_json,
                ),
                "enrichment_status": func.coalesce(excluded.enrichment_status, Lead.enrichment_status),
                "enrichment_source": func.coalesce(excluded.enrichment_source, Lead.enrichment_source),
                "enrichment_confidence": func.coalesce(excluded.enrichment_confidence, Lead.enrichment_confidence),
                "enrichment_last_error": func.coalesce(excluded.enrichment_last_error, Lead.enrichment_last_error),
                "enrichment_last_checked_at": func.coalesce(
                    excluded.enrichment_last_checked_at, Lead.enrichment_last_checked_at
                ),
            }
            session.execute(
                insert_stmt.on_conflict_do_update(
                    constraint="ux_leads_workspace_business",
                    set_=update_cols,
                )
            )
            if existing is not None:
                self._materialize(session, ws_uuid, existing[6])
            return business_id

    def find_business(self, workspace_id, lead, *, session=None):
        if session is None:
            with self._session() as active:
                return self.find_business(workspace_id, lead, session=active)
        ws = coerce_uuid(workspace_id)
        # Serialize candidate selection even for new branches with no row to lock.
        session.execute(select(func.pg_advisory_xact_lock(func.hashtext(str(ws)))))
        if lead.business_id:
            condition = Lead.business_id == lead.business_id
        else:
            name, osm_id = candidate_keys(lead)
            condition = or_(Lead.branch_identity.is_(None),
                            literal_column("(branch_identity::jsonb ->> 'business_name')") == name)
            if osm_id:
                condition = or_(condition, literal_column("(branch_identity::jsonb ->> 'osm_id')") == osm_id)
        rows = session.execute(select(
            Lead.business_id, Lead.branch_identity, Lead.business_name, Lead.city, Lead.state,
            Lead.country, Lead.address, Lead.postal_code, Lead.osm_type, Lead.osm_id,
            Lead.category, Lead.website_url, Lead.normalized_url.label("website_url_normalized"),
        ).where(Lead.workspace_id == ws, condition)).mappings()
        return match_business(lead, rows)

    def get_lead_id_by_business_id(self, workspace_id, business_id: str) -> Optional[int]:
        with self._session() as session:
            return session.scalar(select(Lead.id).where(
                Lead.workspace_id == coerce_uuid(workspace_id), Lead.business_id == business_id))

    def get_lead_id_by_url(
        self, workspace_id: uuid.UUID | str, normalized_url: str
    ) -> Optional[int]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            row = session.execute(
                select(Lead.id).where(
                    Lead.workspace_id == ws_uuid,
                    or_(Lead.business_id == normalized_url, Lead.normalized_url == normalized_url),
                ).limit(2)
            ).scalars().all()
            return int(row[0]) if len(row) == 1 else None

    def get_lead(
        self, workspace_id: uuid.UUID | str, lead_id: int
    ) -> Optional[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            row = session.execute(
                select(Lead).where(Lead.workspace_id == ws_uuid, Lead.id == int(lead_id))
            ).scalar_one_or_none()
            if row is None:
                return None
            return self._decode_lead_record(row)

    def list_leads(
        self,
        workspace_id: uuid.UUID | str,
        *,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            rows = session.execute(
                select(Lead)
                .where(Lead.workspace_id == ws_uuid)
                .order_by(Lead.extracted_at.desc(), Lead.id.desc())
                .limit(int(limit))
                .offset(int(offset))
            ).scalars()
            return [self._decode_lead_record(row) for row in rows]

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
        ws_uuid = coerce_uuid(workspace_id)
        effective_score = func.coalesce(LeadScoreRecord.final_score, Lead.score, 0)
        effective_priority = func.coalesce(
            func.nullif(LeadScoreRecord.priority_label, ""), Lead.priority
        )
        effective_status = func.coalesce(func.nullif(Lead.status, ""), "New")

        filters: list[Any] = [Lead.workspace_id == ws_uuid]
        if int(min_score) > 0:
            filters.append(effective_score >= int(min_score))
        if priority:
            filters.append(effective_priority.in_([str(p) for p in priority]))
        if category:
            lowered = [str(c).lower() for c in category if c]
            if lowered:
                filters.append(func.lower(Lead.category).in_(lowered))
        if city:
            lowered = city_filter_values(city)
            if lowered:
                filters.append(func.lower(Lead.city).in_(lowered))
        if country:
            lowered_country = country_filter_values(country)
            if lowered_country:
                filters.append(func.lower(Lead.country).in_(lowered_country))
        if job_id is not None:
            job_uuid = coerce_uuid(job_id)
            job_lead_subq = select(JobSeed.lead_id).where(
                JobSeed.workspace_id == ws_uuid,
                JobSeed.job_id == job_uuid,
                JobSeed.lead_id.is_not(None),
            )
            filters.append(Lead.id.in_(job_lead_subq))
        if qualified_only:
            from src.website_status import PROFILE, RETIRED
            obs = IntelligenceObservation
            latest = select(func.max(obs.id)).where(
                obs.workspace_id == ws_uuid, obs.lead_id == Lead.id,
                obs.field == "website_assessment", obs.verification_status == "observed"
            ).correlate(Lead).scalar_subquery()
            missing = func.btrim(func.coalesce(Lead.website_url, "")) == ""
            filters.append(select(obs.id).where(
                obs.workspace_id == ws_uuid, obs.id == latest, obs.lead_id == Lead.id,
                or_(and_(missing, obs.method == "independent_search", obs.value == PROFILE),
                    and_(missing, obs.method == "homepage_check", obs.value.in_(RETIRED)),
                    and_(~missing, obs.method == "homepage_check", obs.value.not_in((*RETIRED, PROFILE)),
                         Lead.enrichment_status.in_(("technical_fix", "redesign")),
                         obs.source_url == Lead.website_url))
            ).exists())
        if platform:
            filters.append(func.lower(Lead.platform) == str(platform).lower())
        if has_website is True:
            filters.append(Lead.website_url.is_not(None))
            filters.append(func.btrim(Lead.website_url) != "")
        elif has_website is False:
            filters.append(
                or_(Lead.website_url.is_(None), func.btrim(Lead.website_url) == "")
            )
        if statuses:
            lowered_st = [str(s).lower() for s in statuses if s]
            if lowered_st:
                filters.append(func.lower(effective_status).in_(lowered_st))
        if assigned_to:
            lowered_as = [str(a).lower() for a in assigned_to if a]
            if lowered_as:
                filters.append(func.lower(Lead.assigned_to).in_(lowered_as))
        if search:
            escaped = (
                str(search)
                .lower()
                .replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            filters.append(
                or_(
                    func.lower(func.coalesce(Lead.business_name, "")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Lead.website_url, "")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Lead.category, "")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Lead.city, "")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Lead.country, "")).like(pattern, escape="\\"),
                    func.lower(func.coalesce(Lead.address, "")).like(pattern, escape="\\"),
                )
            )
        if geo_bounds is not None:
            min_lat, max_lat, min_lon, max_lon = geo_bounds
            filters.extend([Lead.latitude.is_not(None), Lead.longitude.is_not(None)])
            if min_lat is not None:
                filters.append(Lead.latitude >= float(min_lat))
            if max_lat is not None:
                filters.append(Lead.latitude <= float(max_lat))
            if min_lon is not None:
                filters.append(Lead.longitude >= float(min_lon))
            if max_lon is not None:
                filters.append(Lead.longitude <= float(max_lon))

        where_expr = and_(*filters)
        if sort_by == "extracted_at":
            sort_col: Any = Lead.extracted_at
        elif sort_by == "score":
            sort_col = func.coalesce(Lead.score, 0)
        else:
            sort_col = effective_score
        order_clauses = (
            (sort_col.desc(), Lead.id.desc())
            if sort_dir == "desc"
            else (sort_col.asc(), Lead.id.asc())
        )
        offset = max(0, (max(1, int(page)) - 1) * max(1, int(limit)))

        with self._session() as session:
            join_target = Lead.__table__.outerjoin(
                LeadScoreRecord.__table__,
                and_(
                    LeadScoreRecord.workspace_id == Lead.workspace_id,
                    LeadScoreRecord.lead_id == Lead.id,
                ),
            )
            total = int(
                session.execute(
                    select(func.count(Lead.id)).select_from(join_target).where(where_expr)
                ).scalar_one()
                or 0
            )
            ids = [
                int(row[0])
                for row in session.execute(
                    select(Lead.id)
                    .select_from(join_target)
                    .where(where_expr)
                    .order_by(*order_clauses)
                    .limit(max(1, int(limit)))
                    .offset(offset)
                ).all()
            ]
            return ids, total

    def update_lead_actions(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        *,
        outreach_sent: bool,
        notes: str,
    ) -> bool:
        ws_uuid = coerce_uuid(workspace_id)
        cleaned_notes = (notes or "").strip() or None
        with self._session() as session:
            lead = session.execute(
                select(Lead).where(Lead.workspace_id == ws_uuid, Lead.id == int(lead_id))
            ).scalar_one_or_none()
            if lead is None:
                return False
            lead.outreach_sent = bool(outreach_sent)
            if outreach_sent:
                if lead.outreach_sent_at is None:
                    lead.outreach_sent_at = datetime.now(timezone.utc)
            else:
                lead.outreach_sent_at = None
            lead.notes = cleaned_notes
            return True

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
        ws_uuid = coerce_uuid(workspace_id)
        values = {
            k: v
            for k, v in {
                "status": status,
                "notes": notes,
                "last_contacted": last_contacted,
                "next_follow_up": next_follow_up,
                "assigned_to": assigned_to,
                "best_contact_method": best_contact_method,
            }.items()
            if v is not None
        }
        with self._session() as session:
            lead = session.execute(
                select(Lead).where(Lead.workspace_id == ws_uuid, Lead.id == int(lead_id))
            ).scalar_one_or_none()
            if lead is None:
                return False
            for k, v in values.items():
                setattr(lead, k, v)
            return True

    # -- Derived intelligence ------------------------------------------------

    def replace_detections(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        detections: Sequence[Any],
    ) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            replace_detections_tx(session, ws_uuid, int(lead_id), detections)

    def replace_seo_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            return replace_seo_audit_tx(session, ws_uuid, int(lead_id), site, pages)

    def replace_visual_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            keys = {str(page.get(field)) for page in pages
                    for field in ("screenshot_path", "mobile_screenshot_path")
                    if page.get(field) and str(page.get(field)).startswith(f"workspaces/{ws_uuid}/screenshots/")}
            for key in sorted(keys):
                lock_artifact_key(session, key)
            return replace_visual_audit_tx(session, ws_uuid, int(lead_id), site, pages)

    def replace_score(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        score: LeadScore,
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            session.execute(update(Lead).where(Lead.workspace_id == ws_uuid, Lead.id == lead_id)
                            .values(score=score.final_score, priority=score.priority_label))
            return replace_score_tx(session, ws_uuid, int(lead_id), score)

    def replace_opportunities(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        report: OpportunityReport,
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            return replace_opportunities_tx(session, ws_uuid, int(lead_id), report)

    def leads_intelligence(
        self,
        workspace_id: uuid.UUID | str,
        *,
        lead_ids: Optional[Sequence[int]] = None,
        run_id: Optional[int] = None,
    ) -> dict[int, dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            return load_intelligence_tx(
                session, ws_uuid, lead_ids=lead_ids, run_id=run_id
            )

    def seo_page_audits(
        self, workspace_id: uuid.UUID | str, seo_audit_id: int
    ) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            return load_seo_pages_tx(session, ws_uuid, int(seo_audit_id))

    def visual_page_audits(
        self, workspace_id: uuid.UUID | str, visual_audit_id: int
    ) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            return load_visual_pages_tx(session, ws_uuid, int(visual_audit_id))

    @staticmethod
    def _decode_lead_record(row: Lead) -> dict[str, Any]:
        return decode_lead_record(row)
