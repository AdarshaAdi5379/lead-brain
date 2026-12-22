"""Bounded document acquisition. Only identifiers are trusted from the queue."""
from __future__ import annotations

import asyncio
import hashlib
import math
import subprocess
import time

from src.datasets import repository as datasets
from src.extraction.parser import parse_document

from src import settings
from src.enrichment.config import from_settings
from src.scraping.document_acquisition import DocumentSession
from src.sources.acquisition import resolve
from src.storage.acquisition import Acquisition, LostLease, checkpoint, publish_exports, release
from src.tasks.compiler import compile_manual
from src.tasks.contracts import ManualTask, SearchSource
from src.tasks import research, assistance
from src.tasks.workflows import permits, preferences


async def execute_acquire_documents(runtime, *, workspace_id, job_id, params):
    store = Acquisition(runtime.repositories.engine, workspace_id, job_id)
    try:
        return await acquire(runtime, store, workspace_id, job_id)
    except LostLease:
        return {"status": "unclaimed"}


async def acquire(runtime, store, ws, job):
    config = from_settings(settings)
    with store.transaction(claim=True) as (db, row, state):
        spec = ManualTask.model_validate(row.task_spec)
        if spec.type not in {"crawl", "extract", "research"}:
            raise ValueError("Invalid task binding")
        if compile_manual(spec, search_enabled=True).job_type != row.job_type:
            raise ValueError("Invalid task binding")
        researching = spec.type == "research"
        comparing = researching and research.repository_comparison(spec.objective)
        extracting = researching or spec.type == "extract"
        stored = spec.sources[0].type == "stored"
        # Resume older checkpoints in their original order.
        if not state.get("index") and not state.get("source_tries"):
            state["priority_sources"] = True
        sources = list(enumerate(spec.sources))
        if state.get("priority_sources"):
            sources.sort(key=lambda pair: {"maps": 1, "search": 2}.get(pair[1].type, 0))
        origin = spec.sources[0].job_id if stored else job
        if researching:
            state.setdefault("gap", spec.completion.target_records)
        if extracting:
            datasets.initialize(db, store.ids, state, spec.extraction)
        budget = spec.execution
        state.setdefault("pages", row.total_items)
        advise = (researching and spec.ai.mode == "optional" and not state.get("ai_attempts")
                  and any(s.type == "search" for s in spec.sources))
        state.setdefault("remaining", budget.max_download_bytes or 32_000_000)
        state.setdefault("deadline", row.started_at.timestamp() + (budget.max_duration_seconds or 600))
        checked, failed = row.processed_items, row.failed_items
        state["batch"] = state.get("batch", 0) + 1
        batch = state["batch"]
    if advise and state["deadline"] - time.time() > 1:
        choice = await assistance.strategy(store, spec)
        with store.transaction() as (db, row, state):
            state["strategy"] = choice
            checkpoint(db, row, state, "planning")
    session = None if stored else DocumentSession(store, spec.scope)
    if session:
        session.blocked.update(state.get("blocked_origins", {}))
    start = time.monotonic()
    reason = "batch"
    delay = 2
    for _ in range(min(budget.batch_size or 10, 20)):
        with store.transaction() as (db, row, state):
            if not permits(spec, preferences(db, ws)):
                reason = "privacy"
                break
            doc = datasets.pending(db, store.ids, origin) if extracting else None
            index = state.get("index", 0)
            cooldowns = dict(state.get("cooldowns", {}))
            left = state["deadline"] - time.time()
        if (state.get("conflicts") and not state.get("keep_conflicts")
                and spec.completion.on_shortfall == "ask_user"):
            reason = "conflicting_evidence"
            break
        if state.get("valid", checked - failed) >= spec.completion.target_records:
            reason = "target"
            break
        if left <= 0 or state.get("records", 0) >= 1000 or (
                (stored or not doc) and (checked >= state["pages"] or not state["remaining"])):
            reason = "budget"
            break
        if time.monotonic() - start > 45:
            break
        if doc:
            selected = datasets.extraction_input(doc)
            if stored and selected["size_bytes"] > state["remaining"]:
                reason = "budget"
                break
            with store.transaction() as (_, row, state):
                if state.get("parse_tries", 0) >= 3:
                    reason = "parse_unavailable"
                    break
                store.lease(state, "extract", doc["item_id"])
                state["parse_tries"] = state.get("parse_tries", 0) + 1
                if stored:
                    state["remaining"] -= selected["size_bytes"]
            try:
                body = await asyncio.wait_for(
                    asyncio.to_thread(datasets.original, runtime.artifact_store, ws, selected), min(left, 30))
                schema = spec.extraction
                if (spec.type == "extract" and spec.ai.mode == "optional"
                        and doc["media_type"] == "text/csv"):
                    schema = await assistance.infer_column(store, spec, body)
                records = await asyncio.to_thread(
                    parse_document, schema, doc, body, state["deadline"] - time.time())
            except OSError:
                if state["parse_tries"] < 3:
                    delay = 5 * state["parse_tries"]
                    reason = "cooldown" if time.time()+delay < state["deadline"] else "budget"
                    break
                records = None
            except (ValueError, subprocess.SubprocessError):
                records = None
            with store.transaction() as (db, row, state):
                store.finish_item(state, "extract", doc["item_id"])
                if researching and records:
                    records = research.validate(records, spec.objective)
                    if comparing and records:
                        key = research.platform_key(doc["final_url"])
                        projects = state.setdefault("projects", [])
                        if key in projects:
                            records = []
                        else:
                            projects.append(key)
                    research.conflicts(state, records)
                datasets.save(db, store.ids, state, spec, doc, records)
                if researching:
                    state["gap"] = max(0, spec.completion.target_records-state["valid"])
                state["parse_tries"] = 0
                if stored:
                    row.processed_items += 1
                    checked = row.processed_items
                checkpoint(db, row, state, "validation")
            await runtime.publisher.emit(ws, job, stage="extraction", processed=checked, failed=failed,
                                         extra={"_lease": str(store.token)},
                                         message=f"{state['valid']} valid records")
            continue
        if stored:
            reason = "frontier_exhausted"
            break
        source_index, source = sources[index] if index < len(sources) else (index, None)
        item = None
        if source is None or source.type in {"maps", "search"}:
            item = store.next_item()
            if item:
                source = None
            elif source is None and (researching or extracting):
                query = research.followup(spec, state)
                if query:
                    source = SearchSource(type="search", query=query)
        if source is not None:
            if state.get("source_tries", 0) >= 3:
                reason = "provider_unavailable"
                break
            with store.transaction() as (_, row, state):
                store.lease(state, "discovery", index)
                state["source_tries"] = state.get("source_tries", 0) + 1
            if source.type == "search":
                source = source.model_copy(update={"query": assistance.minimize(source.query)})
            try:
                urls, provider, attempts = await asyncio.wait_for(
                    asyncio.to_thread(resolve, source, spec.scope, config, cooldowns,
                                      max(10, state["pages"]) if researching and source.type == "search"
                                      else state["pages"], ws, state.get("discovered", [])),
                    timeout=min(left, 75))
            except TimeoutError:
                urls, provider, attempts = [], source.type, [{"provider": source.type, "status": "timeout"}]
            with store.transaction() as (db, row, state):
                store.finish_item(state, "discovery", index)
                state["cooldowns"] = cooldowns
                state["sources"] = (state.get("sources", []) + attempts)[-120:]
                unavailable = attempts and not urls and all(
                    a["status"] not in ("empty", "out_of_scope", "success") for a in attempts)
                if unavailable and index + 1 < len(sources):
                    state.update(index=index+1, source_tries=0)
                    unavailable = False
                elif unavailable:
                    due = min((cooldowns[a["provider"]] for a in attempts
                               if a["provider"] in cooldowns), default=time.time()+60)
                    delay = max(2, math.ceil(due-time.time()))
                    if (state["source_tries"] >= 3 or time.time()+delay >= state["deadline"]
                            or any(a["status"] in ("disabled", "access_denied", "challenge", "budget_exhausted") for a in attempts)):
                        reason = "provider_unavailable"
                    else:
                        reason = "cooldown"
                else:
                    if extracting and source.type == "search":
                        seen = set(state.get("discovered", []))
                        ranked = research.rank([u for u in urls if u not in seen], spec.objective or source.query)
                        if comparing:
                            ranked = [u for u in ranked if research.repository_url(u) or
                                      u.startswith("https://github.com/topics/")]
                            ranked = ranked[:1] if ranked and "/topics/" in ranked[0] else ranked
                        urls = ranked[:max(1, state["pages"]-checked)]
                        state["discovered"] = (state.get("discovered", []) + urls)[-300:]
                        state.setdefault("queries", []).append(source.query)
                    store.enqueue(db, state, urls, 0, dict(type=source.type, index=source_index, provider=provider))
                    state.update(index=index+1, source_tries=0)
                checkpoint(db, row, state, "source")
            if unavailable:
                break
            continue
        if not item:
            reason = "frontier_exhausted"
            break
        try:
            doc, body, links = await asyncio.wait_for(session.fetch(item), min(left, 70))
        except (TimeoutError, OSError, RuntimeError, ValueError):
            doc = dict(final_url=item["url"], status="unavailable", http_status=None, media_type=None,
                       content_hash=None, size_bytes=0, artifact_key=None, freshness={}, title=None, engine="http")
            body, links = b"", []
        retry_after = math.ceil(doc.pop("retry_after", None) or 0)
        transient = doc["status"] in {"unavailable", "timeout", "transient", "robots_unavailable", "rate_limited"} or (
            doc["http_status"] in {408, 500, 502, 503, 504})
        # Keep rate-limited origins blocked across batches while trying alternatives.
        if doc["status"] == "rate_limited" and any(s.type == "search" for s in spec.sources):
            with store.transaction() as (_, row, state):
                state["blocked_origins"] = {k: v for k, v in session.blocked.items() if v == "rate_limited"}
        if doc["status"] in {"robots_unavailable", "rate_limited"} and any(s.type == "search" for s in spec.sources):
            transient = False
        if transient and item["attempts"] < 3:
            delay = max(retry_after, 900 if doc["status"] == "rate_limited" else 5 * 2**(item["attempts"]-1))
            reason = "cooldown" if time.time()+delay < state["deadline"] else "budget"
            break
        rendered = doc.pop("_rendered", None)
        if rendered:
            digest = hashlib.sha256(rendered).hexdigest()
            key = f"workspaces/{ws}/documents/{job}/{digest}.bin"
            await asyncio.to_thread(runtime.artifact_store.save_bytes, key, rendered)
            doc["freshness"]["rendered"] = dict(content_hash=digest, size_bytes=len(rendered), artifact_key=key)
        if body:
            key = f"workspaces/{ws}/documents/{job}/{doc['content_hash']}.bin"
            await asyncio.to_thread(runtime.artifact_store.save_bytes, key, body)
            doc["artifact_key"] = key
        if comparing:
            links = (research.project_links(links)
                     if doc["final_url"].startswith("https://github.com/topics/") else [])
        checked, failed = store.publish(item, doc, links)

    continuing = reason in ("batch", "cooldown")
    if (not continuing and researching and spec.ai.mode == "optional"
            and state.get("valid", 0) >= 2 and reason != "privacy"):
        await assistance.review(store, spec)
    with store.transaction() as (db, row, state):
        state["reason"] = reason
        if continuing:
            status = "running"
        else:
            success = state.get("records", checked-failed) > 0
            status = "completed" if success else "failed"
            if reason != "target" and spec.completion.on_shortfall == "ask_user":
                status = "awaiting_user_decision"
            if extracting and success and status == "completed":
                # Publish stable, version-pinned downloads using the existing streaming exporters.
                publish_exports(db, row, state)
        release(db, row, state, status, reason if continuing else status, delay if continuing else 0)
    if continuing and runtime.continuation_enqueuer:
        await runtime.continuation_enqueuer(ws, job, "acquire_documents", {},
                                           continuation_id=f"documents:{job}:{batch}", defer_s=delay)
    return {"status": status}
