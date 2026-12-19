# Phase 9 — business intelligence

The two remaining architecture requirements are implemented. Phase 10 has
not started. Production remains NO-GO.

## Business identity

SQLite initialization replaces the unique URL index in place. PostgreSQL
Alembic revision `0006_business_identity` replaces the workspace URL
constraint with uniqueness on workspace and business ID. Both keep a
nonunique URL index. Existing numeric lead IDs and foreign keys stay intact.
The PostgreSQL downgrade refuses to discard branches if URLs now collide.

Upserts return a stable `business_id`. Publication resolves it to the numeric
lead ID within the workspace. Retry, discovery, enrichment and derived writes
keep branch identity separate from mutable page facts. SQLite CLI rows have
no workspace. SQLite repository writes and lookups use the supplied workspace.
Legacy SQLite data has no recorded workspace and remains local.

Explicit business IDs and typed OSM IDs take precedence. Otherwise matching
uses normalized seed name, location and branch details, with the website as
supporting information. Matching addresses can survive a domain change.
Conflicting locations and ambiguous matches stay separate. A URL lookup
returns no result if several leads share the site. Enrichment never deletes
a candidate to free a URL. The duplicate-review endpoint remains advisory.

## Publication and consumers

Successful crawls retain page observations, methods, timestamps, source URLs
and content hashes. The resolver ranks observed candidates using source
reliability, freshness and corroboration. Resolution uses the publication
time so reading a lead later cannot silently change the winning contact.
Both migrations apply existing observations without fabricating history.

SQLite and PostgreSQL materialize resolved scalar fields and contact sources
before scoring. Scoring and opportunity detection use the merged lead and
the current crawl and audits. Shared intelligence projects the same winners
for search, chat and API consumers. Dashboard and CSV readers use the
published fields and join derived records by lead ID.

Local writes share a transaction. PostgreSQL worker publication stays inside
the claimed seed transaction. Complete empty results clear old detections
and opportunities. Failed or partial reruns preserve prior publications.
Indexing and external artifacts retain their separate recovery behavior.

Unknown evidence leaves existing data available as fallback. Missing evidence
does not prove absence. Technology detections remain a set. Historical scores
and embeddings are preserved during migration and refresh on republication
and indexing. No migration can recover branches overwritten before this change.

## Verification

- 227 focused regression and integration tests passed. Populated SQLite and
  PostgreSQL upgrade tests retained lead ID 42, notes, a linked technology
  record and legacy email evidence. Repeated initialization, shared sites,
  website changes, website-less branches, ambiguous matches, workspace
  boundaries and durable discovery recovery were exercised.
- Conflicting contacts were checked against both repositories, score rows,
  search documents, chat context, API summaries and exported CSV. A controlled
  HTTP crawl also checked the resolved scoring input, SQLite dashboard and
  local CSV, followed by rollback and partial-rerun checks.
- Six real PostgreSQL, Redis and ARQ process tests passed, including duplicate
  delivery, worker termination and recovery, cancellation, HTTP publication,
  indexing and chat retrieval. Tests reset the dedicated
  `leadbrain_phase11_test` database and used disposable Redis on port 16379.
- Scoped compilation and whitespace checks passed. No production migration
  or full regression suite was run.
