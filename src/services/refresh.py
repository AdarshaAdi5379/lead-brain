from __future__ import annotations

from src.opportunities import detect_opportunities
from src.scoring import ScoringInputs, score_site_lead
from src.search.cache import embedding_hash
from src.search.index import build_lead_document
from src.search.search_service import IndexStats, SearchService


def _evaluate(item, seo_pages, visual_pages):
    """Recompute from durable evidence only. Do not invent historical page text."""
    lead = item["lead"]
    seo, visual = item["seo"], item["visual"]
    if seo:
        seo = dict(seo, pages=seo_pages(seo["id"]))
    if visual:
        visual = dict(visual, pages=visual_pages(visual["id"]))
    pages = [dict(p, label=p.get("page_type")) for p in (seo or {}).get("pages", [])]
    if lead.get("contact_page_url"):
        pages.append({"label": "contact", "url": lead["contact_page_url"]})
    social = [lead[k] for k in ("facebook_url", "instagram_url", "twitter_url", "linkedin_url",
                                "whatsapp_url", "youtube_url") if lead.get(k)]
    inputs = ScoringInputs(
        extracted={**lead, "url": lead.get("website_url")},
        **{k: lead.get(k) for k in ("business_name", "category", "city", "state", "address",
                                    "source", "osm_id", "website_url", "last_error")},
        fetch_ok=bool(seo or visual or lead.get("extraction_success")),
        detections=item["detections"], seo_audit=seo, visual_audit=visual,
        crawl={"pages": pages, "social_urls": social} if pages or social else None,
    )
    score = score_site_lead(inputs)
    return score, detect_opportunities(inputs, lead_score=score)


def _embedding(service, item):
    document = build_lead_document(item)
    vector = service.embedder.embed_one(document.text)
    return dict(lead_id=document.lead_id, metadata=document.metadata, document_text=document.text,
                document_hash=document.document_hash, embedding_hash=embedding_hash(vector),
                embedder_id=service.embedder_id), vector


def refresh_workspace(service: SearchService, *, refresh_scores: bool = True) -> IndexStats:
    """Commit a lead's score, opportunities and search document together, retryably."""
    workspace = service._workspace_id
    if service._is_postgres:
        from sqlalchemy import func, select, update
        from src.storage.models import JobSeed, Lead

        repo = service._get_pg_repo()
        scope = service.store.workspace_id
        with repo._session() as session:
            ids = session.scalars(select(Lead.id).where(Lead.workspace_id == scope).order_by(Lead.id)).all()
        for lid in ids:
            with repo._session() as session, repo.publication_session(session):
                session.execute(select(Lead.id).where(
                    Lead.workspace_id == scope, Lead.id == lid).with_for_update()).scalar_one()
                if refresh_scores:
                    score, report = _evaluate(
                        repo.leads_intelligence(workspace, lead_ids=[lid])[lid],
                        lambda aid: repo.seo_page_audits(workspace, aid),
                        lambda aid: repo.visual_page_audits(workspace, aid),
                    )
                    repo.replace_score(workspace, lid, score)
                    repo.replace_opportunities(workspace, lid, report)
                    session.flush()
                fields, vector = _embedding(service, repo.leads_intelligence(workspace, lead_ids=[lid])[lid])
                service.store.upsert(**fields, vector=vector, session=session)
                # The lead lock fences publication until the new document and
                # its visibility markers commit together.
                session.execute(update(JobSeed).where(
                    JobSeed.workspace_id == scope, JobSeed.lead_id == lid,
                    JobSeed.status == "completed", JobSeed.published_at.is_not(None),
                    JobSeed.indexed_at.is_(None),
                ).values(indexed_at=func.now()))
    else:
        if not refresh_scores:
            return service.rebuild_index()
        from src.search.vector_store import SqliteVectorStore
        from src.storage import opportunities, scores, search, seo, visual

        if not isinstance(service.store, SqliteVectorStore):
            raise ValueError("Use SEARCH_VECTOR_STORE=sqlite for atomic score refresh")
        with service._connect() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM leads WHERE workspace_id IS ? ORDER BY id",
                                            (workspace,))]
            for lid in ids:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    item = search.leads_intelligence(db, lead_ids=[lid], workspace_id=workspace)[lid]
                    if item["lead"]["workspace_id"] != workspace:
                        raise ValueError("Lead changed workspace during refresh")
                    score, report = _evaluate(item, lambda aid: seo.page_audits_for_audit(db, aid),
                                               lambda aid: visual.page_audits_for_audit(db, aid))
                    scores.replace_score(db, lid, score, commit=False)
                    opportunities.replace_opportunities(db, lid, report, commit=False)
                    fields, vector = _embedding(service, search.leads_intelligence(
                        db, lead_ids=[lid], workspace_id=workspace)[lid])
                    search.upsert_embedding(db, **fields, embedding=vector, commit=False)
    return IndexStats(total=len(ids), indexed=len(ids), skipped=0)
