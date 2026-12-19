from __future__ import annotations

from typing import TYPE_CHECKING, Any

from workers.config import WorkerSettings
from workers.credits import InsufficientCreditsError, TransientWorkerError
from workers.dispatcher import ArqJobDispatcher, JOB_TASK_MAP

if TYPE_CHECKING:
    from workers.pipeline import WorkerRuntime


def __getattr__(name: str) -> Any:
    if name == "WorkerRuntime":
        from workers.pipeline import WorkerRuntime

        return WorkerRuntime
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ArqJobDispatcher",
    "InsufficientCreditsError",
    "JOB_TASK_MAP",
    "TransientWorkerError",
    "WorkerRuntime",
    "WorkerSettings",
]
