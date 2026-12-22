"""Only registered adapters can select a job handler."""
from __future__ import annotations

from dataclasses import dataclass
from typing import get_args

from .contracts import ManualTask, TaskType
from .lead_finder import discovery_params


@dataclass(frozen=True)
class CompiledTask:
    job_type: str
    params: dict
    total_items: int


def crawl_params(task: ManualTask, *, search_enabled: bool) -> dict:
    from src.scraping.crawl_policy import scoped
    extracting = task.type in {"extract", "research"}
    if extracting and (not task.extraction.fields or "leads" in task.outputs):
        raise ValueError("Extraction requires fields and dataset outputs.")
    if any(source.type == "stored" for source in task.sources):
        if not extracting or len(task.sources) != 1 or task.scope.model_dump(exclude_defaults=True):
            raise ValueError("Stored extraction requires one job and no scope overrides.")
    if not extracting and (task.outputs != ["raw"] or task.extraction.model_dump(exclude_defaults=True)):
        raise ValueError("Crawl tasks support raw documents only.")
    if task.scope.follow_external_links and not task.scope.allowed_domains:
        raise ValueError("External links require explicit allowed domains.")
    if len(task.sources) > 20 or (not extracting and task.completion.target_records > 100):
        raise ValueError("Crawls support 20 sources and 100 documents.")
    for source in task.sources:
        if source.type == "business":
            raise ValueError("Use maps for geographic acquisition.")
        if source.type == "search" and not search_enabled:
            raise ValueError("Search is disabled.")
        if hasattr(source, "url") and not scoped(task.scope, source.url):
            raise ValueError("Invalid or out-of-scope URL.")
    budget = task.execution
    if (budget.max_pages or 0) > 100 or (budget.max_download_bytes or 0) > 100_000_000 or (
            budget.max_duration_seconds or 0) > 3600:
        raise ValueError("Crawl exceeds server limits.")
    return {}


REGISTRY = dict.fromkeys(get_args(TaskType))
REGISTRY["research"] = ("acquire_documents", crawl_params)
REGISTRY["extract"] = ("acquire_documents", crawl_params)
REGISTRY["crawl"] = ("acquire_documents", crawl_params)
REGISTRY["lead_finder"] = ("discover_and_crawl", discovery_params)


def compile_manual(task: ManualTask, *, search_enabled: bool) -> CompiledTask:
    binding = REGISTRY[task.type]
    if binding is None:
        raise ValueError("This task type is unavailable.")
    if task.ai.mode != "disabled" and task.type not in {"research", "extract"}:
        raise ValueError("AI is unavailable for manual tasks.")
    job_type, adapter = binding
    params = adapter(task, search_enabled=search_enabled)
    total = task.completion.target_records
    if task.type == "research":
        total = task.execution.max_pages or min(10, task.completion.target_records * 2)
    elif task.type in {"crawl", "extract"}:
        total = task.execution.max_pages or min(total, 50)
    return CompiledTask(job_type, params, total)
