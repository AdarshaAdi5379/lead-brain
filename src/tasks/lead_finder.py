"""Map a validated manual task to the original discovery handler."""
from __future__ import annotations

from .contracts import BusinessSource, Budget, ManualTask, Scope


def discovery_params(task: ManualTask, *, search_enabled: bool) -> dict:
    source = task.sources[0]
    if len(task.sources) != 1 or not isinstance(source, BusinessSource):
        raise ValueError("Lead Finder requires one business source.")
    if task.outputs != ["leads"] or task.extraction.model_dump(exclude_defaults=True):
        raise ValueError("Lead Finder supports the built-in leads output only.")
    if task.scope != Scope() or task.execution != Budget(batch_size=task.execution.batch_size):
        raise ValueError("Lead Finder uses its own geographic scope and crawl limits.")
    if source.mode != "general" and not search_enabled:
        raise ValueError("Qualified discovery requires independent search.")
    expected = "finish_partial" if source.mode == "general" else "ask_user"
    if task.completion.on_shortfall != expected:
        raise ValueError(f"This discovery mode requires on_shortfall={expected}.")
    params = source.model_dump(exclude={"type"}, exclude_none=True)
    params.update(limit=task.completion.target_records, adaptive=True, crawl_profile="fast")
    if task.execution.batch_size is not None:
        if task.execution.batch_size < 10:
            raise ValueError("Lead Finder requires a batch size of at least ten.")
        params["batch_size"] = task.execution.batch_size
    return params
