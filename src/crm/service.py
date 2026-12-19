from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from src.crm.columns import COLUMNS, DEFAULT_STATUS, MANUAL_COLUMNS
from src.crm.sync import build_sqlite_rows, merge_rows, sync_manual_to_sqlite
from src.crm.workbook import (
    create_workbook,
    normalise_row,
    openpyxl_available,
    read_workbook,
    validate_row,
    write_workbook,
)
from src.settings import CRM_WORKBOOK_PATH, DB_PATH

logger = logging.getLogger("lead.crm.service")

# Public CRM facade. SQLite is the technical store; the .xlsx workbook is the
# editable CRM layer. Everything is best-effort: sync/load/save never raise and
# degrade to empty rows / clear issues so the dashboard stays usable.


class CrmService:
    """Local Excel CRM: sync, merge, save and reload a ``lead_crm.xlsx`` file."""

    def __init__(
        self,
        db_path: Path,
        workbook_path: Optional[Path] = None,
    ) -> None:
        self._db_path = Path(db_path)
        if workbook_path is not None:
            self._workbook_path = Path(workbook_path)
        elif self._db_path.resolve() == DB_PATH.resolve():
            self._workbook_path = Path(CRM_WORKBOOK_PATH)
        else:
            self._workbook_path = self._db_path.parent / f"{self._db_path.stem}_crm.xlsx"

    # -- public API ----------------------------------------------------------

    def columns(self) -> Sequence[str]:
        return COLUMNS

    def manual_columns(self) -> Sequence[str]:
        return MANUAL_COLUMNS

    def auto_columns(self) -> Sequence[str]:
        return [column for column in COLUMNS if column not in MANUAL_COLUMNS]

    def default_status(self) -> str:
        return DEFAULT_STATUS

    def workbook_path(self) -> Path:
        return self._workbook_path

    def openpyxl_available(self) -> bool:
        return openpyxl_available()

    def sync(self) -> list[dict[str, Any]]:
        """Refresh the workbook from SQLite (manual edits preserved) and reload."""
        connection = self._connect()
        try:
            auto_rows = build_sqlite_rows(connection)
            manual_rows = read_workbook(self._workbook_path) or []
            merged = merge_rows(auto_rows, manual_rows)
            if self._workbook_path.exists():
                write_workbook(self._workbook_path, merged)
            else:
                create_workbook(self._workbook_path, merged)
            return merged
        finally:
            connection.close()

    def load(self) -> list[dict[str, Any]]:
        """Load the latest workbook rows (creating + syncing it when missing)."""
        if not self._workbook_path.exists():
            return self.sync()
        rows = read_workbook(self._workbook_path)
        if rows is None:
            return self.sync()
        return rows

    def save(self, rows: Sequence[dict[str, Any]]) -> tuple[bool, list[str]]:
        """Validate + persist the edited rows: workbook first, then SQLite.

        Returns ``(ok, issues)``. Invalid cells are normalised away (issues
        explain what happened) but never crash the app.
        """
        if not rows:
            write_workbook(self._workbook_path, [])
            return True, []

        known = frozenset(self._known_lead_ids())
        issues: list[str] = []
        valid_rows: list[dict[str, Any]] = []
        for row in rows:
            try:
                lead_id = int(row.get("lead_id"))
            except (TypeError, ValueError):
                issues.append("A row was skipped: missing or invalid lead_id.")
                continue
            if lead_id not in known:
                issues.append(f"lead {lead_id}: unknown, row skipped.")
                continue
            ok, row_issues = validate_row(row, known_lead_ids=known)
            if not ok:
                issues.extend(row_issues)
            valid_rows.append(normalise_row(row))
        if not valid_rows:
            return False, issues or ["No valid rows to save."]

        write_workbook(self._workbook_path, valid_rows)
        connection = self._connect()
        try:
            sync_manual_to_sqlite(connection, valid_rows)
        finally:
            connection.close()
        return True, issues

    def reload(self) -> list[dict[str, Any]]:
        """Re-read the workbook from disk (reflects external edits)."""
        return self.load()

    def rebuild(self) -> list[dict[str, Any]]:
        """Explicit full rebuild: regenerate every row from SQLite.

        Discards manual workbook edits — callers must confirm first.
        """
        connection = self._connect()
        try:
            auto_rows = build_sqlite_rows(connection)
            if self._workbook_path.exists():
                write_workbook(self._workbook_path, auto_rows)
            else:
                create_workbook(self._workbook_path, auto_rows)
            return auto_rows
        finally:
            connection.close()

    def statistics(self, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Small summary counts for the dashboard header."""
        statuses: dict[str, int] = {}
        for row in rows:
            status = str(row.get("status") or "").strip() or DEFAULT_STATUS
            statuses[status] = statuses.get(status, 0) + 1
        return {"total": len(rows), "by_status": statuses}

    # -- internals -----------------------------------------------------------

    def _known_lead_ids(self) -> set[int]:
        connection = self._connect()
        try:
            rows = connection.execute("SELECT id FROM leads").fetchall()
            return {int(row["id"]) for row in rows}
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._db_path))
        connection.row_factory = sqlite3.Row
        return connection


@dataclass(frozen=True)
class CrmEditResult:
    """Outcome of applying editor changes back into the CRM store."""

    updated_count: int
    ok: bool
    issues: tuple[str, ...] = ()


def crm_filter_options(
    rows: Sequence[Mapping[str, Any]],
    *,
    default_status: str = DEFAULT_STATUS,
) -> dict[str, list[str]]:
    """Build sorted distinct dropdown options for the CRM filters."""
    return {
        "statuses": sorted({str(r.get("status") or default_status) for r in rows}),
        "priority_labels": sorted(
            {str(r["priority_label"]) for r in rows if r.get("priority_label")}
        ),
        "categories": sorted({str(r["category"]) for r in rows if r.get("category")}),
        "cities": sorted({str(r["city"]) for r in rows if r.get("city")}),
        "assignees": sorted({str(r["assigned_to"]) for r in rows if r.get("assigned_to")}),
    }


def filter_crm_rows(
    rows: Sequence[Mapping[str, Any]],
    statuses: Sequence[str],
    priorities: Sequence[str],
    categories: Sequence[str],
    cities: Sequence[str],
    assignees: Sequence[str],
) -> list[dict[str, Any]]:
    """Filter CRM rows across selected facet lists."""

    def _in(row: Mapping[str, Any], column: str, options: Sequence[str]) -> bool:
        return not options or str(row.get(column) or "") in options

    return [
        dict(row)
        for row in rows
        if _in(row, "status", statuses)
        and _in(row, "priority_label", priorities)
        and _in(row, "category", categories)
        and _in(row, "city", cities)
        and _in(row, "assigned_to", assignees)
    ]


def extract_crm_records(edited: Any) -> list[dict[str, Any]]:
    """Convert raw list or DataFrame-like editor payload into plain dict records."""
    if edited is None:
        return []
    if isinstance(edited, list):
        return [dict(item) for item in edited]
    if hasattr(edited, "to_dict"):
        try:
            import pandas as pd  # type: ignore

            return edited.astype(object).where(pd.notna(edited), None).to_dict("records")
        except Exception:
            return list(edited.to_dict("records"))
    return []


def apply_crm_edits(
    service: CrmService,
    edited: Any,
    base_rows: Sequence[Mapping[str, Any]],
) -> CrmEditResult:
    """Merge edited manual fields onto base rows and persist via ``CrmService``."""
    base_by_id = {int(r["lead_id"]): dict(r) for r in base_rows}
    manual_columns = list(service.manual_columns())
    updates: list[dict[str, Any]] = []
    for edit in extract_crm_records(edited):
        try:
            lead_id = int(edit.get("lead_id"))
        except (TypeError, ValueError):
            continue
        base = base_by_id.get(lead_id)
        if base is None:
            continue
        row = dict(base)
        for column in manual_columns:
            row[column] = (
                edit.get(column) if edit.get(column) is not None else base.get(column)
            )
        updates.append(row)
    if not updates:
        return CrmEditResult(updated_count=0, ok=False, issues=())
    ok, issues = service.save(updates)
    return CrmEditResult(
        updated_count=len(updates),
        ok=bool(ok),
        issues=tuple(str(issue) for issue in issues),
    )