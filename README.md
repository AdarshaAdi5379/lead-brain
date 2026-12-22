# Lead-Brain

Find prospective clients, audit their websites and search or export the results on your own computer. Lead-Brain-owned code is available under [AGPL-3.0-only](LICENSE). This release covers source only. See [third-party notices](NOTICE), [distribution terms](docs/LICENSING.md), [release evidence](PHASE11_RELEASE_READINESS.md) and [contribution instructions](CONTRIBUTING.md).

Start with Linux x86-64, Bash and Docker Compose. For light, plan for two CPU cores, 4 GB available to Docker and 10 GB free disk. These are planning estimates. Building the frontend can take more memory. Full and optional engines need additional space. Linux was tested on a 16 GB laptop. Other platforms remain unverified.

See [RELEASE_NOTES.md](RELEASE_NOTES.md) for v1.1.0 highlights, dependency updates and known limitations, and [STAGE4_RELEASE_GATE.md](STAGE4_RELEASE_GATE.md) for release verification evidence.

The separate [managed SaaS configuration](docs/MANAGED.md) uses test payments and requires a managed identity provider. See [Phase 12 results](PHASE12_MANAGED_SAAS.md) for the production decision. The self-hosted commands below require neither service.

## Run the dashboard on your computer

If you already have a Redis installation, read [the migration instructions](#upgrading-from-redis-7412) before installing.

1. Install Docker Desktop with Linux containers or Docker Engine with the Compose plugin. Start Docker. Use a current Compose version with `up --wait`. On Windows, open a WSL2 terminal with Docker integration enabled.
2. Download and unpack this project. Open a Bash terminal in the folder containing `compose.yaml`. The first build needs internet access for packages and images. You can leave Python, Node and database setup to Docker.
3. Run these commands one at a time and wait for the login link.

   ```bash
   ./leadbrain install
   ./leadbrain password
   ```

4. Open [the login page](http://127.0.0.1:3000/login) on the same computer. Keep the prefilled **owner@leadbrain.local** and paste the password printed by the second command. This is a local account. No email verification, subscription, API key or AI model is needed.
5. Submit a public website you have permission to crawl. Wait for the job to complete, then open Leads to inspect the result, search by business name or export a CSV.

If port 3000 is busy, use `LEADBRAIN_PORT=8080 ./leadbrain install` on the first run. After installation, change `WEB_PORT` in the hidden file `.selfhost/config` and run `./leadbrain start`. Use the printed address. Keep the generated secrets and project name private and unchanged. The development `.env` file is separate.

Only the dashboard listens on the host, at 127.0.0.1. Keep it local. Do not forward the port or expose Docker to the internet. See [installation verification](PHASE10_SELF_HOSTED_DISTRIBUTION.md).

### Upgrading from Redis 7.4.12

Existing users must migrate before running install, update or start. [Redis 7.4 snapshots are incompatible with Valkey](https://valkey.io/topics/migration/). Never point Valkey at the old volume. Keep the previous checkout, configuration, local Redis image and original volumes for rollback.

1. With the previous version, block new work, let active jobs finish, run `./leadbrain backup` and then `./leadbrain stop`. Backup briefly restarts the stack. Keep it idle throughout. Save the complete backup and a protected copy of `.selfhost/config`.
2. Use the new source with the matching config on the same machine. Run `./leadbrain restore /absolute/path/to/backup --from-redis`. This requires the original pinned Redis image locally. Conversion runs offline in memory on a copy, rewrites the append-only file as commands, then checks loading with Valkey before switching services. Allow memory for a temporary queue copy and disk for a new set of volumes. Only use trusted Lead-Brain archives.
3. Confirm service health, pending jobs and exports before accepting writes. For rollback, stop the new stack and use the previous version with the saved original config and volumes. Writes after cutover will be absent there. Future Valkey backups use ordinary restore without the conversion flag.

The service name `redis`, `REDIS_URL`, `redis://` protocol and archive name `redis_data.tgz` remain compatible. Developer Compose uses a new Valkey volume. Drain or separately export legacy development queues before switching. The self-host converter requires an AOF backup and cannot import a standalone RDB.

### Everyday commands

| Action | Command |
| --- | --- |
| Start or apply settings | `./leadbrain start` |
| Check health | `./leadbrain status` |
| View recent errors | `./leadbrain logs` |
| Shut down and keep data | `./leadbrain stop` |
| Make a backup and restart | `./leadbrain backup` |
| Restore and restart | `./leadbrain restore .selfhost/backups/YOUR-BACKUP-FOLDER` |
| Build updated source, back up and migrate | `./leadbrain update` |

Wait for running jobs to finish before maintenance. Run one command at a time. The migration container should exit with code 0. If startup fails, check status and logs, correct the problem, then repeat the command. Avoid deleting Docker volumes or using volume cleanup tools.

**Updates.** Back up first. Replace the project files with your chosen newer release in the same folder, keeping `.selfhost`. Run `./leadbrain update`. It uses the files on disk. It does not fetch application source. The dashboard pauses during the automatic backup and migration.

**Recovery.** Copy the entire printed backup folder and a separate protected copy of `.selfhost/config` somewhere safe outside the project. Backups contain private data in readable form. They include PostgreSQL, the Valkey queue and exported files and screenshots. Credentials, the discovery cache and Ollama models are excluded. Restore only trusted backups. Replace `YOUR-BACKUP-FOLDER` above with the actual folder name. For a Valkey backup on a replacement computer, put the saved config back before running `./leadbrain install`, then restore from the copied directory. Restore checks the files and writes to fresh volumes. Keep enough free space for both copies. Previous volumes remain on disk. Restoring an older queue may replay pending jobs.

### Choose a profile

- `./leadbrain install light` is the default. It runs one job at a time, fetches HTML without Chromium and skips screenshots. Start here on a laptop.
- `./leadbrain install full` adds sandboxed Chromium, JavaScript rendering and visual audits. If the host fails browser sandbox checks, switch to light. Keep sandbox protections enabled.
- `./leadbrain install crawl4ai` selects the optional Crawl4AI engine. `./leadbrain install agent` builds the restricted Browser Use image for explicit tasks. Ordinary crawls in that image still use Chromium. These larger images require more disk and memory.

Switching profiles keeps your data. For optional local extraction, set `OLLAMA=1` in `.selfhost/config`, leave `OLLAMA_MODEL=` blank and run `./leadbrain start`, then `./leadbrain ollama list`. If you choose to download a model, run `./leadbrain ollama pull MODEL_NAME` with its actual name. Set `OLLAMA_MODEL` to that name and run `./leadbrain start` again. Choose a model that fits the 4 GB container limit. Set `OLLAMA=0` and restart to disable inference. Chat keeps its deterministic backend.

## What runs locally

The Next.js dashboard forwards signed requests to the private FastAPI service. PostgreSQL with pgvector stores leads, evidence, scores and search documents. Valkey queues jobs for one ARQ worker. The worker talks to a networkless crawler over a private socket. A separate gateway makes guarded website requests. Discovery and optional local inference run on the worker side of this boundary. The dashboard map requests external tiles.

Lead identity is scoped to a workspace. Branches can share a website. The resolver selects contact evidence before scoring. Publication commits related records together. Search indexing follows publication and pending work is retried. CSV files and screenshots live in a Docker volume.

### Refresh historical leads

After an upgrade or a scoring change, back up and open **Discover & Jobs → Refresh Scores and Search**. Wait for the job to complete before comparing results. This recalculates scores, opportunities and search documents from stored evidence without fetching sites. Old page text and transient crawl clues may be unavailable, so results can differ from a fresh crawl. Each lead updates in one transaction. If interrupted, repeat the command. A failed lead retains its previous publication.

For the separate local SQLite workflow, use `SEARCH_VECTOR_STORE=sqlite python main.py --refresh-scores`. This operates on local, unscoped rows. Use `--rebuild-index` for an index-only rebuild. Optional vector mirrors require a separate rebuild.

### Discovery and privacy

Dashboard city searches default to **Mixed Leads**. See [qualified discovery](docs/QUALIFIED_DISCOVERY.md) for search configuration, evidence requirements, service modes and paused jobs. Choose **General Discovery** to keep all relevant map listings.

Start with a small URL list. For OpenStreetMap discovery, enter a city and category once. The worker sends a location to Nominatim and a geographic query to Overpass. Results vary by region. The map sends tile requests to OpenStreetMap. Avoid confidential queries. Enrich Missing Sites can send business details to an external search service and contact candidate websites. Use it only where permitted.

- Data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL. Retain attribution when sharing data and check database share-alike obligations. The software license does not grant rights over collected information.
- Follow the [Nominatim policy](https://operations.osmfoundation.org/policies/nominatim/). Use one worker, cache results, keep below the public limit of one request per second and avoid recurring batch geocoding. Public Nominatim is used for locations only. For frequent use, set `NOMINATIM_URL` to an authorized search endpoint in `.selfhost/config`. Set `OSM_USER_AGENT` to an identifying application name and contact. Restart with `./leadbrain start`.
- Follow [Overpass usage guidance](https://dev.overpass-api.de/overpass-doc/en/preface/commons.html) and the [tile policy](https://operations.osmfoundation.org/policies/tiles/). For occasional self-hosted searches, you can add `OVERPASS_FALLBACK_URLS=https://overpass.private.coffee/api/interpreter` to `.selfhost/config` and run `./leadbrain start`. If the primary fails, this sends the category and bounding box to [Private.coffee](https://overpass.private.coffee/index.html). Leave it unset to disable fallback. Use your own `OVERPASS_API_URL` for substantial workloads. Do not bulk download tiles. City Discovery defaults to Overture Maps Places. The worker geocodes the city and optional country with Nominatim, selects overlapping files from the [official catalog](https://docs.overturemaps.org/getting-data/cloud-sources/), and reads bounded GeoParquet ranges from AWS using DuckDB. A provider error triggers the other service. A valid empty result ends the search. Set `OVERTURE_RELEASE` in `.selfhost/config` to pin an available release. Check [Overture Maps Places contributors and licenses](https://docs.overturemaps.org/attribution/#places) before reusing data. Verify listing details before outreach. A missing website means none was listed.
- Respect site terms, access restrictions and applicable privacy and outreach rules. Verify extracted contacts manually. A public email address alone does not establish permission to send marketing.

### Troubleshooting

| Symptom | What to do |
| --- | --- |
| Web build fails with `npm ci` and missing `@emnapi` packages | Use the matching `web/package.json` and `web/package-lock.json` from this revision. Repeat `./leadbrain install`. |
| Login returns 403 | Open the exact loopback address printed at startup, including the configured port. Allow the browser to send the Origin header. |
| A job finishes but a lead is missing from search | Check the worker in `./leadbrain status`. Allow pending indexing to finish. If it stays missing, back up and use Refresh Scores and Search as described above. |
| Restore fails verification | Use a complete trusted backup directory containing `SHA256SUMS`, `leads.dump`, `redis_data.tgz` and `artifacts.tgz`. Recover the matching private config separately. Checksums detect corruption but cannot authenticate a backup. |
| Browser profile fails to start | Check free space and the crawler logs. Run `./leadbrain install light` to continue with HTML sites. Keep the Chromium sandbox enabled. |

If a build runs out of memory, close other applications and use light. If the dashboard fails to open, check the printed port and `./leadbrain status`. If a command was killed and the maintenance lock remains, make sure no command is running before using `rmdir .selfhost/maintenance.lock`. After an interrupted restore, check the selected config and run `./leadbrain start`. Docker can warn about retained volumes. Keep them until you have verified recovery. Never post configuration, private output or unredacted logs in an issue.

## Developer notes and the separate Python/SQLite workflow

The following developer commands use a different database and have no Docker crawler isolation. Keep them separate from the self-hosted installation. Remote inference is experimental and outside the supported distribution.

Optional controlled-development capability: [restricted Browser Use with local inference](PHASE5_AGENT_BROWSER_INTEGRATION.md). Agent tasks run explicitly in the isolated crawler and return evidence candidates; ordinary crawling remains unchanged.

Optional controlled-development engine: [actual Crawl4AI integration](PHASE4_CRAWL4AI_INTEGRATION.md). It installs pinned Crawl4AI only in the isolated optional image; the existing default engines remain unchanged. No Crawl4AI Cloud account or paid API is required.

This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai). See [NOTICE.crawl4ai](NOTICE.crawl4ai) and the retained upstream license for the optional component.

Container crawler operators: see [Phase 3.2 browser security](PHASE32_BROWSER_SECURITY.md) for the release gate and acceptance limits, and [sandbox compatibility](docs/PHASE31_SANDBOX.md) for preflight and explicit HTTP-only mode.

Manual CSV (or OSM discovery) → crawl (Playwright) → contact + SEO + visual audits → LLM extract → score → opportunities → SQLite → CSV exports → semantic search index → Streamlit dashboard (plus a grounded AI chat).

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chromium
```

AI inference is disabled by default and needs no API key. To opt into
an existing local Ollama server, configure the following in `.env`:

```bash
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434/v1
OLLAMA_MODEL=qwen2.5:1.5b
```

For **single-user local** extraction, an explicitly authorized HTTPS
OpenAI-compatible server can be selected with:

```bash
LLM_PROVIDER=openai-compatible
LLM_BASE_URL=https://inference.example.com/v1
LLM_MODEL=your-model
LLM_API_KEY=your-key
AI_REMOTE_DATA_CONSENT=1
AI_REMOTE_ALLOWED_ORIGINS=https://inference.example.com
AI_MAX_REQUESTS=100
AI_MAX_CONCURRENCY=2
AI_MAX_REQUEST_SECONDS=90
```

Consent authorizes sending crawl or chat data to the configured remote server;
remove it or set `AI_REMOTE_DATA_CONSENT=0` to prevent subsequent requests. The
origin must match exactly, including a non-default port. HTTPS certificates are
verified; redirects and ambient proxies are disabled. Every DNS answer must be
public unless its exact private IP is explicitly listed in
`AI_REMOTE_PRIVATE_IPS` (comma-separated); loopback, link-local, metadata and
reserved addresses are never allowed as remote destinations. The connection is
pinned to a validated IP. Use the normal loopback Ollama URL for local inference.
Remote Ollama uses `LLM_PROVIDER=ollama` and an HTTPS `OLLAMA_BASE_URL` ending
in `/v1`; remote chat uses the `CHAT_` settings below and the same consent and
origin settings. Keep keys in your private environment or `.env`.

The request count and concurrency limits are **per process** and reset on
restart; they are not spending caps or distributed quotas. They include health
probes and retries. DNS resolution and slow streaming do not have a strict total
wall-clock deadline. SaaS API and worker remote inference stays disabled;
multi-tenant consent and shared limits are deferred. Browser-agent inference
remains loopback-only and has separate task budgets. Do not configure a local
forwarding proxy if data must remain local: the application cannot establish
where a loopback service sends its own traffic.

Seed CSV format:
- `business_name,category,url,city,state`
- See `business_urls.sample.csv`.

## Multi-page website crawl

When auditing a site, the pipeline now crawls the homepage plus its top ranked
internal pages (about/services/contact/…), trims each page, and sends one merged,
labelled document to the LLM instead of homepage-only text. Page selection is
deterministic (rules-based, no API keys). Pages are cached by content hash on
disk in `data/crawl_cache/`, so unchanged pages are reused across runs.

```bash
# Default: crawl (homepage + up to 4 ranked internal pages, depth 1)
python main.py --input business_urls.csv --limit 200

# Restore v1 homepage-only behavior
python main.py --input business_urls.csv --no-crawl --limit 200

# Empty the crawl cache
python main.py --input business_urls.csv --clear-crawl-cache --limit 200
```

Crawler engine selection: `CRAWLER_ENGINE=legacy` (default) preserves browser homepages and the optional HTTP fast path for selected internal pages; `browser` forces Chromium, and `http` uses bounded standard-library HTTP without starting a browser. `CRAWLER_DISABLED_ENGINES` accepts a comma-separated list. The normalized contract and integration limits are documented in [docs/CRAWLER_ENGINES.md](docs/CRAWLER_ENGINES.md).
The HTTP adapter now uses bounded standard-library streaming and requires no optional HTTP package. Docker SaaS uses `CRAWLER_ENGINE=isolated`; see [Phase 3 security and deployment limits](docs/PHASE3_SECURITY.md). Local CLI mode does not provide container network isolation.

Tunables (env / via `src/settings.py`): `MAX_CRAWL_PAGES` (5),
`MAX_CRAWL_DEPTH` (1), `MAX_PAGE_CHARACTERS` (2000),
`CRAWL_CACHE_DIR`, `CRAWL_CACHE_FILE`.

For a smoke test, use a site that permits crawling.

```bash
python -m src.scraping.focused_crawler https://example.com --pages 5
```

## Local visual audit

After the multi-page crawl, the pipeline runs an offline, **local** visual quality
audit before LLM extraction: it takes bounded desktop + mobile screenshots
(Playwright, or reuses cached HTML) and runs deterministic, model-free quality
heuristics over them, then feeds the result to the LLM only as neutral context
text. No paid vision API is required. An optional multimodal summary is gated
behind `VISUAL_LLM_ENABLED` and degrades gracefully when an OpenAI key is absent.

Signals (additive, scored 0–100 with bands Excellent ≥85 / Good ≥70 / Fair ≥50 /
Poor ≥30): modern/outdated design, clutter, weak visual hierarchy, weak mobile
layout, weak/strong call-to-action, strong branding, responsive, low contrast.

```bash
# On by default whenever screenshots can be captured; disable with:
VISUAL_ENABLED=0 python main.py --input business_urls.csv --limit 200
```

Tunables (env / via `src/settings.py`): `VISUAL_ENABLED` (default true),
`VISUAL_VIEWPORT_DESKTOP` (`1365x900`), `VISUAL_VIEWPORT_MOBILE` (`390x844`),
`VISUAL_FULLPAGE_MAX_HEIGHT` (12000), `VISUAL_LLM_ENABLED` (default false),
`VISUAL_LLM_MODEL` / `OPENAI_VISION_MODEL` (`openrouter/free`), `VISUAL_SCREENSHOT_DIR`
(`data/screenshots`, gitignored). Per-lead capture caps: `max_screenshots=5`,
`max_internal_pages=3`.

Inspect screenshots in the Lead detail view, or filter leads by **Visual health**,
**min visual score**, and per-signal flags (weak mobile, clutter, weak CTA, strong
branding) in the dashboard sidebar.

## Contact intelligence

A deterministic, offline engine (`src/contact/`) extracts business contact facts
from the **raw HTML** of the homepage, crawled pages, and cached pages — it runs
*before* boilerplate removal so header/footer/form markup survives:

- Owner name, street address, **postal code**, opening hours
- Social URLs (Facebook, Instagram, X/Twitter, LinkedIn, YouTube), contact
  page/form URLs, Google Maps link
- Service areas (the area(s) a business serves)

Facts are stored as lead columns (`service_areas` as JSON) and flow through the
whole platform: per-lead chat context blocks, search documents (LOCATION /
SERVICES / CONTACT / SOCIAL / OPENING HOURS sections with `no phone`/`no email`
markers), business summaries (incl. a `social` block), a neutral contact banner
on the LLM opportunity context, the dashboard's grouped Contact detail section,
and the CSV export (`service_areas` joined with `"; "`).

Contact facts are deterministic-only — the only contact data shown to the LLM is
a neutral list of social URLs.

An **outreach context** digest (`src/outreach/`) assembles the full per-lead
picture (business, location, services, contact, social presence, technology,
SEO, visual, opportunity summary, reachability) in one markdown-shaped dict,
ready for a future outreach generator — it never writes email copy.

## Local semantic search (AI Search)

After each run, the pipeline **incrementally indexes** every lead's collected
intelligence (business info, technologies, SEO, visual, opportunities, scoring)
into `lead_embeddings` as one semantic document per lead — fully local and
offline, no API key required. Unchanged leads are skipped via content hashing;
`--no-index` skips indexing, `--rebuild-index` drops and rebuilds the whole
index.

```bash
# Search the index directly (acceptance check: "restaurants with poor SEO"):
python -c "
from pathlib import Path
from src.search.search_service import SearchService
from src.search.query import SearchQuery
svc = SearchService(Path('data/leads.sqlite'))
for r in svc.search(SearchQuery(text='restaurants with poor SEO', top_k=10)):
    print(r.business_name, r.lead_score, r.seo_score, r.priority)
"
```

Three search modes (`hybrid` default / `semantic` / `keyword`), combined with
whitelisted filters (category, city, state, country, platform, priority,
technologies, website present, SEO/lead/visual/opportunity score ranges), a
"Find similar businesses" (top-10, excludes self), and a neutral per-lead **AI
context** block — the shared intelligence used by the AI chat and outreach
digests. Use it from the dashboard's **AI Search** page.

Default engine: deterministic `hash-ngram-512` embedder + SQLite brute-force
cosine store (numpy-accelerated) — no dependencies. Optional upgrade to
sentence-transformers embeddings and a ChromaDB accelerator:

```bash
pip install -r requirements-search.txt
# .env: SEARCH_EMBEDDER=sentence  SEARCH_VECTOR_STORE=chroma   (or rely on "auto")
```

Sentence-transformer models must already be present in the local cache or at a
local path. Lead-Brain does not download model files when loading this backend,
and does not enable remote model code.

Tunables (env / `src/settings.py`): `SEARCH_ENABLED` (default true),
`SEARCH_EMBEDDER` (`auto|hash|sentence`), `SEARCH_EMBEDDING_MODEL`
(`all-MiniLM-L6-v2`, fallback `bge-small-en-v1.5`), `SEARCH_EMBEDDING_DEVICE`
(`cpu`), `SEARCH_HASH_DIMENSIONS` (512), `SEARCH_VECTOR_STORE`
(`auto|sqlite|chroma`), `SEARCH_CHROMA_DIR` (`data/chroma`, gitignored),
`SEARCH_BATCH_SIZE` (32), `SEARCH_TOP_K` (20), `SEARCH_HYBRID_WEIGHT` (0.7),
`SEARCH_RANK_WEIGHT_SIMILARITY/LEAD/OPPORTUNITY/RECENCY` (0.5/0.25/0.15/0.10),
`SEARCH_MAX_QUERY_CHARS` (500). Switching the embedder invalidates the cache and
re-indexes automatically.

## AI Chat (grounded conversation over your leads)

The dashboard's **AI Chat** page answers questions about your leads — "restaurants
with weak SEO", "which businesses should I pitch first?", "compare the top two" —
exclusively from data in the local database. Check synthesized answers against their sources. The chat flow has three steps.

1. **Route** — lightweight, deterministic rules classify the question (search /
   rank / summarize / compare / similar / outreach / explain / detail) and pull
   parameters (top-N, priority bands, score thresholds, platform, place).
2. **Retrieve** — the same local search engine as AI Search (or a deterministic
   SQL fallback when the index is empty) pulls the most relevant leads with their
   scores, audits, opportunities and contact details.
3. **Answer** — if a local LLM is available the answer is synthesized from a
   fenced, untrusted-data context block and checked for grounding (any quoted
   business name must exist in the retrieved set, otherwise it falls back);
   without an LLM it returns a retrieval summary or comparison table instead.

The default retrieval summary needs no inference service.

```bash
# Question the database from the terminal (retrieval summaries by default):
python -c "
from pathlib import Path
from src.chat.service import ChatService
svc = ChatService(Path('data/leads.sqlite'))
print(svc.ask('restaurants with weak SEO').answer)
"
```

Local LLM backends (chat only): **Ollama** (`CHAT_OLLAMA_BASE_URL`, default
`http://localhost:11434`, model `llama3.2`) or any **OpenAI-compatible** local
endpoint (`CHAT_OPENAI_COMPATIBLE_BASE_URL`, e.g. LM Studio at
`http://localhost:1234/v1`). Select `CHAT_LLM_BACKEND=ollama` or `openai`
explicitly. With `CHAT_LLM_BACKEND=none` (the default),
the assistant still answers from retrieval summaries — so it works fully offline,
with no API key.

Chat env tunables (`src/settings.py`): `CHAT_ENABLED` (default true),
`CHAT_LLM_BACKEND` (`ollama|openai|none`), `CHAT_OLLAMA_BASE_URL`,
`CHAT_OLLAMA_MODEL`, `CHAT_OPENAI_COMPATIBLE_BASE_URL`,
`CHAT_OPENAI_COMPATIBLE_MODEL`, `CHAT_OPENAI_COMPATIBLE_API_KEY` (empty = no auth
header), `CHAT_LLM_TIMEOUT_S` (60), `CHAT_MAX_CONTEXT_LEADS` (8),
`CHAT_MAX_CONTEXT_CHARS` (24000), `CHAT_MAX_HISTORY` (10),
`CHAT_PERSIST_SESSIONS` (1 — sessions/messages are stored in SQLite and the last
conversation is restored on page load), `CHAT_TOP_K` (15).

## Run pipeline

```bash
python -m src.storage.init_db
python main.py --input business_urls.csv --limit 200 --min-score-export 30
```

Re-run failed leads already in the DB:

```bash
python main.py --input business_urls.csv --only-failed --limit 200
```

Cost stop (optional):

```bash
export OPENAI_INPUT_COST_PER_1K=0.0
export OPENAI_OUTPUT_COST_PER_1K=0.0
python main.py --input business_urls.csv --max-cost-usd 5
```

## Dashboard

```bash
streamlit run dashboard.py
```

## Discovery mode (OpenStreetMap — free, no API key)

Discover leads automatically without a seed CSV. The default provider uses
OpenStreetMap (Nominatim for geocoding + Overpass API for POIs), which is free
and needs no key. Responses are cached on disk in `data/cache/`.

```bash
# Inline: single query (default provider = osm, free)
python main.py --discover --category plumber --location "Austin, TX" --limit 50

# Explicit provider + clear the discovery cache
python main.py --discover --provider osm --category salon --location "Dallas, TX"
python main.py --clear-cache
```

Supported categories include plumber, electrician, hvac, roofer, painter,
landscaper, handyman, locksmith, tree service, restaurant, cafe, bakery, pizza,
salon, barber, beauty, gym, car wash, auto repair, dry cleaner, laundry,
dentist, pharmacy, contractor, flooring, + more (mapped to OSM tags in
`CATEGORY_TAGS`); unmapped categories fall back to a name-keyword search.

`google` is still supported but deprecated and requires a paid
`GOOGLE_MAPS_API_KEY` in `.env`:
`python main.py --discover --provider google --category plumber --location "Austin, TX" --limit 50`

## Tests

```bash
python -m unittest tests.test_release_refresh tests.test_release_duplicates
```
