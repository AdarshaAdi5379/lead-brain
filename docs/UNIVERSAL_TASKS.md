# Universal tasks v1

Apply Alembic through revision `0012_workflows` before starting the updated API and workers. Revision 0008 adds a nullable JSONB column to jobs. Revision 0009 adds the URL frontier and documents tables. Revision 0010 adds workspace datasets, versions, records and document checkpoints. Downgrading 0010 discards these extraction results. Old rows remain ordinary jobs. Rolling back application code can leave the column in place. Downgrading 0009 drops frontier and document metadata. Downgrading 0008 drops task definitions. Preserve database and artifacts together before downgrading.

Use the existing authenticated workspace API. Check `GET /api/v1/tasks/capabilities` for configured execution support. This checks configuration only. It does not probe external services or the queue.

Send the following JSON to `POST /api/v1/tasks/validate` for an offline preview or to `POST /api/v1/tasks` to queue discovery.

```json
{
  "version": 1,
  "type": "lead_finder",
  "sources": [{"type": "business", "category": "barber", "location": "Austin", "country": "US"}],
  "outputs": ["leads"],
  "execution": {"batch_size": 10},
  "completion": {"target_records": 5, "on_shortfall": "ask_user"},
  "ai": {"mode": "disabled"}
}
```

Submission requires PostgreSQL and a dispatcher. A 202 response includes the existing job ID. Use `GET /api/v1/tasks` or `GET /api/v1/tasks/{id}` to read the original specification and current status. Existing job events, cancellation and decisions use the same ID under `/api/v1/jobs`. Decisions can change the working parameters while the submission snapshot remains fixed.

Lead Finder uses the fast profile with AI disabled. Business providers are auto, osm and overture. Qualified modes require independent search. The default is new_website. Mixed accepts new_percent. General discovery requires explicit finish_partial. The adapter uses existing geographic checks and crawl budgets. Custom extraction, scope overrides, other execution limits, optional AI and generic output formats are reserved and rejected. The separate crawl handler accepts the raw document contract below.

## Phase 2 document acquisition

Use the same validation and submission endpoints with the following manual specification. Update API, worker and crawler images together. The worker requires the existing authenticated isolated crawler socket, egress gateway, PostgreSQL and Valkey.

```json
{
  "version": 1,
  "type": "crawl",
  "sources": [{"type": "url", "url": "https://books.toscrape.com/"}],
  "scope": {"max_depth": 1, "allowed_domains": ["books.toscrape.com"]},
  "execution": {"max_pages": 3, "max_download_bytes": 4000000, "max_duration_seconds": 120},
  "completion": {"target_records": 3, "on_shortfall": "finish_partial"},
  "outputs": ["raw"]
}
```

| Source | Inputs | Behavior |
| --- | --- | --- |
| url, document | url | Start with an explicit public HTTP or HTTPS URL. PDFs are opaque bytes. |
| sitemap, rss | url | Fetch XML, follow sitemap, RSS and Atom links when depth permits. |
| search | query | Configured SearXNG or DuckDuckGo HTML, optional Exa MCP, Brave Search and Tavily. See [search reliability](#search-reliability). |
| maps | category, location, country, optional provider | Overture or OSM website URLs inside the verified city boundary. |

Seeds have depth zero. Default depth zero retrieves only seeds. Specify exact allowed hostnames to constrain search and map results. Cross-host traversal requires both follow_external_links and a hostname list. HTTP to HTTPS upgrades on the same host are permitted. All document requests go through isolated single-hop HTTP with scope and robots checks. Unavailable rules stop retrieval. Explicit delays above 15 seconds stop that URL. The frontier admits at most three times the page budget, with at most 100 links per document. HTML next links have priority.

A task supports up to 20 sources, 100 attempted pages, 100 target documents, 100 MB and one hour. Defaults are the smaller of 50 pages and the requested count, 32 MB and ten minutes. The byte budget charges the greater of transferred and decoded bytes per document or robots request. An interrupted request can consume its full reservation. Source discovery queries use their providers' own limits, outside this byte counter. An already running synchronous provider call can finish after the task deadline. Cooldowns are task scoped. A batch runs up to 10 items by default, capped at 20, yielding after approximately 45 seconds between items.

A crawl uses no inference. On a browser-enabled profile a detected JavaScript shell may be rendered from the already acquired response using an offline Playwright or Crawl4AI context. Subrequests are blocked. Unresolved shells are partial. Raw artifacts hold the decoded original response body. Browser Use retains its restricted candidate-only contract. Jina Reader remains an optional Lead Finder provider. Generic crawling shares their navigation and challenge safeguards but does not delegate arbitrary URL access to them.

Read `GET /api/v1/tasks/{id}/documents?after=0&limit=50` for metadata, status, source, hash, freshness headers and artifact references. Pass the last item_id as after. Refresh from zero after the job settles if reading during traversal. Use the authenticated `GET /api/v1/artifacts/download?key=...` endpoint with a URL-encoded artifact key. Failed attempts have no artifact. Identical content in one task shares a hash-based key. No lead, dataset or extracted business record is created.

The job summary reports checked and retrieved counts and the stopping reason. The default ask_user option pauses on a shortfall. Use `POST /api/v1/tasks/{id}/accept` to accept partial documents or the existing job cancellation route to cancel. A zero-result job cannot be accepted. With finish_partial it fails. There is no automatic scope expansion. PostgreSQL retains the source cursor, budget, frontier and completed items. Workers recover expired leases through the existing periodic ARQ scan. A worker can repeat an interrupted request. Committed items are skipped. A crash between artifact write and metadata commit can leave an unreferenced file.

## Phase 3 datasets and exports

Update API and worker images together. The worker uses the same acquisition queue and leases, with lxml and pypdf available in the self-hosted requirements. The Linux parser process runs with a minimal environment, time and memory limits. No AI provider is used. Only PostgreSQL tasks support dataset storage.

Submit an `extract` task through the same workspace endpoints. For example, replace the example URL with a permitted catalog page.

```json
{
  "version": 1,
  "type": "extract",
  "sources": [{"type": "url", "url": "https://example.org/catalog"}],
  "extraction": {
    "version": 1,
    "name": "Catalog",
    "rows": "jsonld",
    "row_path": "Product",
    "identity": ["sku"],
    "fields": [
      {"name": "sku", "type": "string", "required": true},
      {"name": "name", "type": "string"},
      {"name": "price", "type": "currency", "minimum": 0,
       "extractors": [{"type": "jsonld", "path": "offers.price"}]},
      {"name": "source", "type": "url", "extractors": [{"type": "source_url"}]}
    ]
  },
  "outputs": ["csv", "jsonl", "report"],
  "completion": {"target_records": 10, "on_shortfall": "finish_partial"}
}
```

Use `sources: [{"type":"stored","job_id":"<original acquisition UUID>"}]` on its own with default scope to read existing artifacts. Use the job that originally fetched the documents. Stored input is restricted to settled acquisition jobs in the same workspace. Size and SHA-256 must match. Reads consume the page and byte budgets and never trigger a new crawl. Only retrieved documents qualify. Phase 4 prefers a verified rendered snapshot when available. Older jobs retain original bytes only.

The first extraction job ID becomes the dataset ID. Set `extraction.dataset_id` on a later task to allocate a new snapshot, even when the field definitions change. Schema contract version 1 is independent of the dataset version. Job progress includes dataset_id, version, records, valid and parse_failures. Job item counters count documents. Each document's records and checkpoint commit together. Only valid unique records count towards completion. A nonempty shortfall follows the same decision rules as acquisition.

### Row and field selection

* HTML defaults to one metadata row. Use `metadata` paths like `title` or `og:description`. CSS and XPath extractors require `selector`. CSS supports an optional `attribute`. For repeated elements set `rows` to `css` or `xpath` and `row_path` to the row selector. Use relative XPath expressions inside rows.
* For `jsonld`, row_path selects an exact @type. JSON files use a dotted row_path to reach an array. JSON and JSON-LD field paths accept keys and array indexes separated by dots. XML uses XPath with DTDs disabled. Use `table` with an optional CSS row_path selecting tables. Table headers and CSV columns map by name or explicit `column` path. Use simple rectangular tables.
* Text and PDF page rows support `text` with an optional literal marker in path. Parsing reads at most 20 PDF pages and 64,000 characters per page. Scans require external OCR. Encrypted PDFs are unsupported.
* Fields support string, text, integer, number, currency, boolean, date, datetime, url, email, phone, enum, array and object. Use required, minimum, maximum, max_length and enum choices. Currency parses numeric amounts without conversion. Each field accepts up to five rules. Conflicting valid observations yield null. Missing required values, missing identity, invalid fields and conflicts produce incomplete records. Optional missing values alone are allowed when another field has data.
* Deduplication uses declared identity values when available, otherwise normalized content. Later evidence can fill missing fields. Conflicting values retain witnesses from both sides. Observations link to document IDs and row or page locators. The records endpoint maps document IDs to URLs, timestamps and hashes.

Limits include 100 fields, 4 MB per input, 500 rows per document, 1,000 records per version, 12 seconds wall time and 384 MiB address space per parser. Each rule samples up to eight matches. Parsing fails on oversized output (100 KB per row or 2 MB total). Failed or empty documents appear in the source metadata. Raw archives contain the original untrusted bytes and a manifest. Treat extracted files as untrusted.

### Workspace reads

* `GET /api/v1/datasets` lists datasets. `GET /api/v1/datasets/{id}` lists snapshot schemas and job statuses.
* `GET /api/v1/datasets/{id}/records?version=1&status=valid&field=sku&value=A1&sort=price&direction=desc&limit=25&offset=0` filters by exact text and sorts by JSONB value, with ID ties. Lists support limit up to 100 and offset.
* `GET /api/v1/datasets/{id}/export?version=1&format=jsonl` streams an attachment. Outputs declare requested formats. All formats remain available on demand. CSV protects text against spreadsheet formulas. Markdown escapes markup. JSON and JSONL include issues and evidence. Report provides field observations and source hashes. Raw provides a ZIP with fixed numeric filenames. Exports include incomplete rows. Omit version for the latest completed, failed or awaiting-decision snapshot.

## Phase 4 durable execution and recovery

Run API and worker from the same revision on migration 0010. Drain older workers before switching. Phase 4 uses the existing job JSON, lease columns, event log, URL frontier and dataset checkpoints. Each job leases one item at a time. The stage, item ID and token identify the work covered by the renewable 100-second job lease. A pause or cancellation invalidates that token. In-flight I/O may finish, but its results cannot commit. An interrupted request or stored input read can consume the full reservation again on retry.

Set execution.batch_size to 1–20 for document tasks. Larger accepted values are capped at 20. Each source, page or extraction takes one step. The worker checks the 45-second batch limit between steps. Finalization can require a further delivery. Transient retrieval failures get up to three attempts with backoff. Provider cooldowns and deferred deliveries survive worker restarts. A cooldown defers the entire task and counts against its deadline. Manual pauses and decision waits suspend the deadline. The recovery scan runs every minute. Duplicate deliveries cannot take an active lease.

Read progress from GET /api/v1/tasks/{id}. For crawl and extract use POST /api/v1/tasks/{id}/{action}?round=N with the latest progress.round. A stale round returns 409. Omit the query for a decision against the current state. Each action writes a durable event.

| State or reason | Actions |
| --- | --- |
| queued or running | pause, cancel |
| paused | resume, cancel |
| provider_unavailable | retry the source subject to cooldown, skip that source, or cancel |
| conflicting_evidence | keep_conflicts continues with disputed fields null and witnesses preserved, or cancel |
| budget, parse_unavailable or frontier_exhausted | cancel or accept available results |

Any decision can accept nonempty partial results. Accepting incomplete records preserves their issues. To change a budget or scope, submit a new task. Lead Finder retains its existing job decisions.

For progressive results use GET /api/v1/datasets/{dataset_id}/records?version=N from progress. These rows may change until settled. On completion progress.exports contains authenticated links to the requested versioned streaming downloads. For events reconnect GET /api/v1/jobs/{id}/events with Last-Event-ID set to the last numeric progress event ID. Reconnect after resume or a decision that continues work.

Original document hashes, sizes and keys stay at the top level. The optional rendered object identifies a separate offline HTML snapshot. Extraction checks the selected artifact's workspace path, byte length and SHA-256. Each new observation identifies the representation and hash used. Raw ZIPs retain the original responses. No new browser network access or AI is enabled.

Managed remote document tasks reserve one credit per planned page. The existing terminal reservation sweep refunds unused credits based on successfully retrieved documents. Stored replay uses no crawl credits. Paused and undecided tasks retain their reservations. Self-hosted operation keeps credit enforcement off.

## Phase 5 planning and research

Update API and worker together after upgrading PostgreSQL to 0011_content_search. This revision adds document text and two full-text indexes. Plan for index build time on populated databases. Existing document titles, URLs and dataset values are searchable without reprocessing. Body text is captured on new acquisitions only.

Use authenticated GET /api/v1/tasks/templates for examples. POST /api/v1/tasks/plan previews a validated task without creating a job or calling providers. POST /api/v1/tasks/instruct accepts the same request and submits through the existing task handler. The preview can also be sent unchanged to POST /api/v1/tasks.

```json
{
  "instruction": "Research solar panel efficiency using 3 sources",
  "execution": {"max_pages": 6, "max_duration_seconds": 180},
  "scope": {"allowed_domains": ["www.energy.gov", "www.nrel.gov"]}
}
```

| Optional template | Example instruction | Result |
| --- | --- | --- |
| website | Crawl https://example.org/ up to 5 pages | Raw documents, one level of traversal unless depth was supplied |
| products | Extract products from https://example.org/shop | Product JSON-LD names, SKUs, prices and sources |
| maps | Discover cafes in Austin, US on maps | Documents from scoped map listing URLs |
| document | Extract text from https://example.org/report.pdf | Text and source per document or PDF page |
| research | Research solar panel efficiency | Source passages, report and JSON |
| lead_finder | Find 10 dentists in Bengaluru, India without websites | Existing qualified Lead Finder job |

The English compiler recognizes a limited set of phrases. Use explicit template, target_records, scope and execution fields for precision. Check the preview for constraints outside this grammar. For other extraction formats submit a manual specification.

Ambiguous submissions return an awaiting_user_decision ID with clarification.question. Answer with a complete replacement instruction at POST /api/v1/tasks/{id}/clarify. The original explicit limits carry over. Resolving the request and linking its executable job happen under one row lock. GET /api/v1/tasks/{id} exposes resolved_task. Cancel an unanswered request through the existing jobs cancellation endpoint.

Manual research uses version 1, type research, a short objective, sources, outputs and the standard completion and execution limits. The server supplies the evidence schema. Only a search source authorizes follow-up queries. Explicit URLs alone cannot initiate web search. URL ranking favors topic matches, HTTPS, government or educational domains and host diversity. When the frontier runs out before the target, the worker tries up to two additional queries derived from the original objective. Queries, gap, conflicts and AI attempts are checkpointed. Existing page, byte, duration, retry and provider limits apply. A shortfall or disagreement with ask_user returns clarification.actions for the existing Phase 4 controls.

The report quotes up to four matching passages per document from the bounded parser output. JSON includes the leading passage and the retained witnesses with row, offset, representation and SHA-256. Distinct source URLs count toward the target. Differing numbers in otherwise identical passages trigger conflict review. Matching is lexical and cannot establish truth, source independence or arbitrary semantic contradictions. Retrieved text is untrusted. Only user objectives reach the optional model. The model may choose one of three server-defined query suffixes. It cannot supply claims, URLs, limits or executable instructions.

### Task privacy and assistance

Admins can use Settings or PATCH `/api/v1/task-settings`. PATCH preserves omitted fields, including privacy and budget limits. The `access` setting governs universal tasks and workflows. Offline accepts stored documents only. Direct also permits public URLs, documents, RSS and sitemaps. Providers additionally permits configured maps, search and approved cloud AI. Direct visits can contact linked sites and resources. A settings change cannot retract a request already sent. This control does not disconnect the host or govern separate chat or legacy tools.

AI defaults to disabled. Select `ai_mode` of `local` or `cloud` with `allow_ai` true, then opt in under Configure manually for each task. For example, use `"ai":{"mode":"optional","destination":"local"}`. Saved workflows can repeat that choice. A change of destination requires fresh review. Local mode uses worker loopback Ollama. For task-only operation use `OLLAMA=1`, `TASK_OLLAMA_MODEL=qwen2.5:0.5b` and leave `OLLAMA_MODEL` empty in private self-host configuration. Start the stack and provision that model with `./leadbrain ollama pull qwen2.5:0.5b` if absent. The default image is pinned. An installation using a custom `TASK_OLLAMA_IMAGE` needs that image available on the host. Cloud requires a managed OpenAI-compatible provider, approved HTTPS origin, separate workspace consent and shared quota. No credentials belong in task definitions.

The worker reserves up to two decisions per task against `ai_daily` (default 10, range 0–100, UTC). Settings shows reservations, including failures. The worker waits up to 12 seconds per decision within the task deadline. Research with search can select one approved follow-up strategy. After validation, review can rank two distinct excerpts from up to six short passages and flag a possible contradiction. The dashboard shows an extractive summary. This does not replace the deterministic report or resolve conflicting facts. CSV extraction can map one missing automatic field to an existing header and reuse that decision for identical headers. It shares header names and the requested field, not CSV rows. Model output cannot add URLs, selectors, records or permissions. Failed validation, unavailable capacity or missing consent leaves deterministic processing available. Topic and excerpt redaction is best effort. Keep confidential data out of external tasks.


GET /api/v1/search/content?q=solar&kind=all searches the current workspace. The kind filter accepts document or record as well. Results include job and item IDs or dataset/version references. PostgreSQL keyword search covers document titles, URLs, up to 32,000 characters of newly retrieved HTML or text, and dataset values. Binary files are searchable through their metadata and extracted records. Existing lead search remains available at POST /api/v1/search.

## Phase 6 dashboard and workflows

Back up the database and artifacts before updating. Apply Alembic through
`0012_workflows` with the distribution migration service and deploy matching
API, worker and web images. The new migration adds workspace settings, workflow
definitions and their run history. It does not rewrite lead or document tables.
Downgrading removes workflow configuration and history.

- Home at `/app` starts with instructions, templates or an editable manual plan.
  Advanced configuration exposes the same validated contract as the API.
- Tasks shows recent universal jobs, live snapshots, history, documents,
  decisions and partial datasets. The dashboard polls while a job runs.
  Existing job event streams remain available.
- Datasets supports content search, exact field and status filters, version
  selection, per-field evidence and downloads through the authenticated proxy.
- Lead Finder at `/app/lead-finder` keeps the former overview and links to
  discovery, leads, CRM, map, search and chat at their existing URLs.
  The optional jobs parameter `lead_jobs_only=true` excludes document acquisition
  and clarification jobs from the discovery UI.
- Settings controls the default maps provider, permission to request optional
  task AI, source access, inference and document limits and history retention. Credentials and provider
  endpoints remain server-side. Research requires per-task opt-in and the
  existing provider and consent checks. Settings apply at admission.

### Workflow API

Use the existing authenticated `/api/v1` base. Workspace members can read
`GET /task-settings` and `GET /workflows`. Owners and admins with user sessions
can update preferences with `PATCH /task-settings`. Send the complete config.
Save a validated task with `POST /workflows` using `name`, `spec` and optional
`minutes`. Change the interval with `PATCH /workflows/{id}`. Supported intervals
are 0 (manual), 60, 1440 and 10080 minutes. Maps and Lead Finder use manual
runs to avoid recurring geographic requests. For `POST /workflows/{id}/run`,
supply a fresh UUID in `request_id` and reuse it on transport retries.

The existing recovery scan checks due schedules in batches of 25. A locked
workflow row, unique slot and one transaction cover job creation, applicable
credit reservation and schedule advancement. A paused or undecided job holds
its slot without occupying a worker. Missed periods coalesce to one run.
The next deadline stays on the interval grid. A failed admission due to
permissions, credits or limits backs off for five minutes.

Completed runs compare sorted hashes of dataset content and issues, document
URL/status/content hash (preferring rendered content), or linked lead IDs.
Failed and canceled jobs preserve the previous baseline. Lead comparisons
measure membership only. Extraction reruns append versions, while research
reports have separate datasets. Positive history retention trims older links
only. It preserves jobs, datasets and the last comparison. The dashboard lists
the latest 100 tasks, workflows, datasets and versions, and ten runs per workflow.

## Search reliability

The authenticated Settings page reads the worker's provider snapshot every 30 seconds. It shows local daily search counts, cache hits, the last observed result and cooldowns. It cannot see account balances or predict future availability. A SearXNG query can reach both Yahoo and Bing. A fallback can disclose the same terms to other enabled providers. Business verification may include business names, locations, streets or telephone numbers. Leave search disabled for sensitive tasks. A direct-only task never adds a search source.

Set these optional values in the private self-host configuration and recreate the worker to apply changes. Keep keys out of source control.

| Variable | Default | Meaning |
| --- | --- | --- |
| SEARCH_CACHE_HOURS | 24 | Freshness ceiling for search evidence and qualification page excerpts, 0 to 168 hours. Zero disables persistent reuse. |
| SEARCH_SEARXNG_DAILY_LIMIT | 500 | Private metasearch queries |
| SEARCH_DUCKDUCKGO_DAILY_LIMIT | 50 | DuckDuckGo queries |
| SEARCH_EXA_DAILY_LIMIT | 25 | Exa queries when ENRICHMENT_EXA_MCP is enabled |
| SEARCH_BRAVE_DAILY_LIMIT | 0 | Requires BRAVE_API_KEY, a positive allowance and BRAVE_STORAGE_ALLOWED=1 after verifying [result storage rights](https://brave.com/search/api/). Task checkpoints can retain URLs even with caching disabled. |
| SEARCH_TAVILY_DAILY_LIMIT | 0 | Requires TAVILY_API_KEY and a positive allowance. Basic search only, with answer generation off. |

Limits apply across workers sharing the discovery volume and reset at midnight UTC. Failed attempts consume an allowance. Cache hits do not. A zero allowance prevents new queries. Paid providers can incur charges when explicitly configured. Never rely on these counters as billing records. Search history in job diagnostics distinguishes requested and cached lookups. Cache expiry prevents reuse and does not erase old files.

Mixed tasks process direct URLs, documents, RSS and sitemaps, then public map datasets before web search. Feed and sitemap links require sufficient scope depth. Stored document extraction stays separate. Discovery rechecks scope on cached URLs and revalidates documents under the crawl policy. Changing task scope cannot expand an existing task. Provider failures do not prove that a business lacks a website.
