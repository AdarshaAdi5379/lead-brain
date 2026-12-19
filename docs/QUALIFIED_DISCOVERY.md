# Qualified city discovery

Use **Discover & Jobs** in the PostgreSQL dashboard. **Mixed Leads** is the default for new dashboard and API requests. Previously queued jobs without a mode retain General Discovery behavior. URL uploads, CSV jobs, the local Python workflow and the Actor retain their existing behavior.

| Mode | API value | Selection |
| --- | --- | --- |
| Mixed Leads | `mixed` | Aim for 90% New Website and 10% combined Redesign and Technical Fix. A target of 25 selects up to 23 and 2. |
| New Website | `new_website` | Corroborated social or directory presence only, or an independently linked domain showing explicit parking, expiry or disconnection evidence |
| Redesign | `redesign` | Fixed desktop body width of at least 900px with no viewport or inline media queries, or a Flash-dependent page with little alternative content |
| Technical Fix | `technical_fix` | A personal-data form with a plain HTTP submission destination |
| General Discovery | `general` | Original discovery and audit flow including listings with unverified website presence |

Mixed targets round to whole businesses. For a nonzero split and targets of five or more, each side gets at least one slot. A shortage on one side never automatically changes the ratio. The worker aims to fill every slot and pauses on any shortfall, including at 90% fulfillment.

## Evidence and privacy

The worker queries by business name, city and state. Matching uses the address, phone and email locally. Only use providers permitted for your deployment. The default HTML search uses DuckDuckGo. Set `ENRICHMENT_SEARCH_ENABLED=0` to pause qualified jobs without making independent requests. General Discovery remains available.

For self-hosting, set the following in `.selfhost/config` before starting an updated worker with `./leadbrain start`. Use the normal [update procedure](../README.md) to rebuild old images. These options are independently opt-in.

```dotenv
PRIVATE_SEARXNG=1
ENRICHMENT_EXA_MCP=1
```

- `PRIVATE_SEARXNG=1` adds the pinned [SearXNG](https://docs.searxng.org/dev/search_api.html) service on the worker network with no published port. The private configuration enables Yahoo only. Yahoo receives the search terms. In automatic mode, the bundled instance can fall back to DuckDuckGo and then to Exa if explicitly enabled. Custom SearXNG endpoints do not opt into DuckDuckGo fallback. Challenges, access denials and provider limits trigger a shared 15-minute cooldown in the worker discovery cache. The container generates its secret in temporary storage. The service overrides the worker's search URL.
- For your own approved instance, omit `PRIVATE_SEARXNG` and set `ENRICHMENT_SEARXNG_URL` to its base URL. Enable JSON searches there. The private overlay and its network apply to self-hosting only.
- `ENRICHMENT_EXA_MCP=1` permits sending the same query to the external [Exa MCP search tool](https://docs.exa.ai/reference/exa-mcp) when the primary service fails, returns no results, or has no branch match. It uses no key and may be rate limited. Omit the setting to keep this fallback off. No paid subscription or language model is required.

Open **Search responses** in the job drawer to see counts by provider. Each nonempty response counts once. Unmatched counts are a subset. An empty result supplies no evidence. A challenge, incomplete search (including HTTP 202), malformed response or unresponsive engine counts as a failure. On failure the worker stops querying that primary for the round. Without an enabled, successful fallback it pauses with the candidate pending. Resume after service recovery. An HTTP 202 acknowledgement of the MCP initialization notification is allowed because it carries no search results.

The worker checks city polygon containment. Each search result must independently match name, city and phone, street address or email to corroborate the branch. Directory and booking profiles, namesakes and unrelated articles do not count as competing business websites. Two distinct corroborating profile networks or a matched listed social profile can support a profile-only assessment. Plausible unresolved domains prevent a profile-only decision. A single third-party email does not establish a business contact. Candidate pages pass URL validation and the existing crawler transport. A timeout, ordinary 404, blocked request, missing listing URL or weak score cannot establish that a business lacks a site. Search coverage is incomplete. Review the dated assessment before outreach.

Mixed and New Website jobs screen listings without dedicated URLs first within each map window. The worker prioritizes direct contact and allows a corroborated Instagram or Facebook profile as fallback. The job drawer shows selection counts, rejection reasons, source samples and recent activity. Existing evidence storage retains the assessment sources, content hashes and timestamps. Existing scores are independent of the qualification decision.

## Budget and recovery

Each round permits up to two map provider draws and up to four independent candidate checks per requested lead, with a minimum of ten and maximum of 4,000 checks. Each map window is capped at 1,000 rows. The worker checkpoints after each candidate, releasing the job between verification batches of ten checks or about 90 seconds. A single provider request can run beyond the time threshold. The normal durable audit and indexing batches start after selection.

When the job reaches `awaiting_user_decision`, no worker stays attached. PostgreSQL retains the candidate cursor, matches, duplicate keys and evidence in job parameters. The public job response excludes the private candidate pool. Reopen **Review options** from history to continue, accept the selection, adjust the Mixed Leads percentage, or explicitly add a city. Expansion retains earlier matches and uses the original country constraint. No automatic radius increase occurs.

The API accepts `POST /api/v1/jobs/{job_id}/decision` with the current integer `round` (initially zero) and an `action` of `continue`, `accept`, `ratio` or `expand`. Include `new_percent` from 0 to 100 for ratio changes, or `location` for expansion. A stale decision returns 409. Job history, SSE and cancellation remain workspace-scoped. Recovery can repeat an interrupted external request before its checkpoint. Completed checks are skipped on resume.
