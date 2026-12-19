"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ArrowUpDown, Download, Kanban, Table2 } from "lucide-react";
import { apiClient, ApiClientError, resolveArtifactDownloadUrl } from "@/lib/api-client";
import type { CrmRow, ExportResult } from "@/lib/types";
import { PriorityBadge, ScorePill } from "@/components/ui/badges";

const STAGES = ["New", "Qualified", "Contacted", "Proposal Sent", "Won", "Lost"] as const;
const PAGE_SIZE = 100;

export default function CrmPage() {
  const [rows, setRows] = useState<CrmRow[]>([]);
  const [totalRows, setTotalRows] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [view, setView] = useState<"kanban" | "table">("kanban");
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [priorityFilter, setPriorityFilter] = useState("");
  const [sortBy, setSortBy] = useState<"final_score" | "extracted_at">("final_score");
  const [sortDir, setSortDir] = useState<"desc" | "asc">("desc");
  const [savingId, setSavingId] = useState<number | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportInfo, setExportInfo] = useState<ExportResult | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [edits, setEdits] = useState<
    Record<number, { status?: string; assigned_to?: string; notes?: string }>
  >({});

  const loadRows = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiClient.getCrmRows({
        page,
        limit: PAGE_SIZE,
        sort_by: sortBy,
        sort_dir: sortDir,
        search: search.trim() || undefined,
        status: statusFilter ? [statusFilter] : undefined,
        priority: priorityFilter ? [priorityFilter] : undefined,
      });
      const maxPage = Math.max(1, Math.ceil(res.total / PAGE_SIZE));
      if (page > maxPage) {
        setPage(maxPage);
        return;
      }
      setRows(res.rows);
      setTotalRows(res.total);
      setError(null);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Could not load CRM pipeline.");
    } finally {
      setLoading(false);
    }
  }, [page, priorityFilter, search, sortBy, sortDir, statusFilter]);

  useEffect(() => {
    void loadRows();
  }, [loadRows]);

  async function handleStageMove(leadId: number, status: string) {
    setError(null);
    setNotice(null);
    setSavingId(leadId);
    try {
      await apiClient.bulkPatchCrm([{ lead_id: leadId, status }]);
      await loadRows();
      setNotice(`Updated stage to ${status}.`);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Could not update stage.");
    } finally {
      setSavingId(null);
    }
  }

  async function handleSaveInline(row: CrmRow) {
    const patch = edits[row.lead_id];
    if (!patch) return;
    setError(null);
    setNotice(null);
    setSavingId(row.lead_id);
    try {
      await apiClient.bulkPatchCrm([
        {
          lead_id: row.lead_id,
          status: patch.status ?? row.status,
          assigned_to: patch.assigned_to ?? (row.assigned_to || ""),
          notes: patch.notes ?? (row.notes || ""),
        },
      ]);
      setEdits((prev) => {
        const next = { ...prev };
        delete next[row.lead_id];
        return next;
      });
      await loadRows();
      setNotice(`Saved CRM changes for ${row.business_name || `Lead #${row.lead_id}`}.`);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Could not save CRM changes.");
    } finally {
      setSavingId(null);
    }
  }

  async function handleExport() {
    if (exporting) return;
    setError(null);
    setExporting(true);
    try {
      const res = await apiClient.exportCrm({
        statuses: statusFilter ? [statusFilter] : undefined,
        priorities: priorityFilter ? [priorityFilter] : undefined,
        search: search.trim() || undefined,
        sort_by: sortBy,
        sort_dir: sortDir,
      });
      setExportInfo(res);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "CRM CSV export failed.");
    } finally {
      setExporting(false);
    }
  }

  const totalPages = Math.max(1, Math.ceil(totalRows / PAGE_SIZE));
  const rangeStart = totalRows === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const rangeEnd = Math.min(totalRows, (page - 1) * PAGE_SIZE + rows.length);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
            CRM Pipeline ({loading ? "…" : totalRows})
          </h1>
          <p className="mt-1 text-sm text-slate-600">
            Track outreach stages, assignees, and follow-up notes synced to workspace leads.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex rounded-lg border border-slate-200 bg-white p-1">
            <button
              type="button"
              onClick={() => setView("kanban")}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-semibold ${
                view === "kanban" ? "bg-slate-900 text-white" : "text-slate-600"
              }`}
            >
              <Kanban className="h-3.5 w-3.5" /> Kanban
            </button>
            <button
              type="button"
              onClick={() => setView("table")}
              className={`inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-semibold ${
                view === "table" ? "bg-slate-900 text-white" : "text-slate-600"
              }`}
            >
              <Table2 className="h-3.5 w-3.5" /> Table
            </button>
          </div>
          <button
            type="button"
            disabled={exporting}
            onClick={() => void handleExport()}
            className="inline-flex items-center gap-1.5 rounded-xl bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
          >
            <Download className="h-3.5 w-3.5" /> {exporting ? "Exporting..." : "Export CRM CSV"}
          </button>
        </div>
      </div>

      <div className="grid gap-3 rounded-xl border border-slate-200 bg-white p-4 sm:grid-cols-12">
        <input
          type="search"
          aria-label="Search CRM leads"
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
            setPage(1);
            setEdits({});
          }}
          placeholder="Filter by business name, URL, city, category..."
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-5"
        />
        <select
          aria-label="Filter CRM by stage"
          value={statusFilter}
          onChange={(e) => {
            setStatusFilter(e.target.value);
            setPage(1);
            setEdits({});
          }}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-2"
        >
          <option value="">All Stages</option>
          {STAGES.map((st) => (
            <option key={st} value={st}>
              {st}
            </option>
          ))}
        </select>
        <select
          aria-label="Filter CRM by priority"
          value={priorityFilter}
          onChange={(e) => {
            setPriorityFilter(e.target.value);
            setPage(1);
            setEdits({});
          }}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-2"
        >
          <option value="">All Priorities</option>
          <option value="Hot">Hot</option>
          <option value="Warm">Warm</option>
          <option value="Cold">Cold</option>
          <option value="Low">Low</option>
        </select>
        <select
          aria-label="Sort CRM leads"
          value={`${sortBy}:${sortDir}`}
          onChange={(e) => {
            const [nextBy, nextDir] = e.target.value.split(":") as [
              "final_score" | "extracted_at",
              "desc" | "asc",
            ];
            setSortBy(nextBy);
            setSortDir(nextDir);
            setPage(1);
            setEdits({});
          }}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-3"
        >
          <option value="final_score:desc">Score: High to Low</option>
          <option value="final_score:asc">Score: Low to High</option>
          <option value="extracted_at:desc">Newest First</option>
          <option value="extracted_at:asc">Oldest First</option>
        </select>
      </div>

      {error && (
        <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-700">
          {error}
        </p>
      )}
      {notice && (
        <p className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-900">
          {notice}
        </p>
      )}

      {exportInfo && (
        <div className="flex items-center justify-between rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-900">
          <span>Exported {exportInfo.row_count} CRM row(s).</span>
          <a
            href={resolveArtifactDownloadUrl(exportInfo)}
            download
            className="rounded-lg bg-emerald-700 px-3 py-1 font-semibold text-white"
          >
            Download CSV
          </a>
        </div>
      )}

      {view === "kanban" ? (
        <div className="grid gap-4 overflow-x-auto md:grid-cols-3 xl:grid-cols-6">
          {STAGES.map((stage) => {
            const stageRows = rows.filter(
              (r) => (r.status || "New").toLowerCase() === stage.toLowerCase()
            );
            return (
              <div
                key={stage}
                className="flex min-h-[380px] flex-col rounded-xl border border-slate-200 bg-slate-50/70 p-3"
              >
                <div className="flex items-center justify-between pb-2.5 text-xs font-bold text-slate-700">
                  <span>{stage}</span>
                  <span className="font-mono-num rounded-full bg-white px-2 py-0.5 text-[11px] text-slate-600">
                    {stageRows.length}
                  </span>
                </div>
                <div className="space-y-2.5">
                  {stageRows.map((row) => (
                    <div
                      key={row.lead_id}
                      className="rounded-lg border border-slate-200 bg-white p-3 shadow-2xs"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <Link
                          href={`/app/leads/${row.lead_id}`}
                          className="text-xs font-bold text-slate-900 hover:text-blue-600"
                        >
                          {row.business_name || row.website_url || `Lead #${row.lead_id}`}
                        </Link>
                        <ScorePill score={row.lead_score} />
                      </div>
                      <p className="mt-1 truncate text-[11px] text-slate-500">
                        {row.best_contact_method || row.email || row.phone || "No contact"}
                      </p>
                      <div className="mt-2.5 flex items-center justify-between gap-2">
                        <PriorityBadge priority={row.priority_label} />
                        <select
                          aria-label={`Stage for ${row.business_name || row.lead_id}`}
                          disabled={savingId === row.lead_id}
                          value={row.status || "New"}
                          onChange={(e) => void handleStageMove(row.lead_id, e.target.value)}
                          className="rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[11px]"
                        >
                          {STAGES.map((opt) => (
                            <option key={opt} value={opt}>
                              {opt}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-2xl border border-slate-200 bg-white">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 font-semibold text-slate-600">
              <tr>
                <th className="px-4 py-3">Business</th>
                <th className="px-4 py-3">
                  <button
                    type="button"
                    onClick={() => {
                      setSortBy("final_score");
                      setSortDir((prev) => (sortBy === "final_score" && prev === "desc" ? "asc" : "desc"));
                      setPage(1);
                      setEdits({});
                    }}
                    className="inline-flex items-center gap-1 hover:text-slate-900"
                  >
                    Score <ArrowUpDown className="h-3 w-3" />
                  </button>
                </th>
                <th className="px-4 py-3">Stage</th>
                <th className="px-4 py-3">Assigned To</th>
                <th className="px-4 py-3">Notes</th>
                <th className="px-4 py-3 text-right">Save</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((row) => {
                const draft = edits[row.lead_id] || {};
                return (
                  <tr key={row.lead_id}>
                    <td className="px-4 py-3 font-semibold text-slate-900">
                      <Link href={`/app/leads/${row.lead_id}`} className="hover:text-blue-600">
                        {row.business_name || row.website_url || `Lead #${row.lead_id}`}
                      </Link>
                    </td>
                    <td className="px-4 py-3">
                      <ScorePill score={row.lead_score} />
                    </td>
                    <td className="px-4 py-3">
                      <select
                        value={draft.status ?? row.status ?? "New"}
                        onChange={(e) =>
                          setEdits((prev) => ({
                            ...prev,
                            [row.lead_id]: { ...prev[row.lead_id], status: e.target.value },
                          }))
                        }
                        className="rounded border border-slate-300 bg-white px-2 py-1"
                      >
                        {STAGES.map((st) => (
                          <option key={st} value={st}>
                            {st}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="px-4 py-3">
                      <input
                        type="text"
                        value={draft.assigned_to ?? (row.assigned_to || "")}
                        onChange={(e) =>
                          setEdits((prev) => ({
                            ...prev,
                            [row.lead_id]: { ...prev[row.lead_id], assigned_to: e.target.value },
                          }))
                        }
                        placeholder="Owner..."
                        className="rounded border border-slate-300 px-2 py-1"
                      />
                    </td>
                    <td className="px-4 py-3">
                      <input
                        type="text"
                        value={draft.notes ?? (row.notes || "")}
                        onChange={(e) =>
                          setEdits((prev) => ({
                            ...prev,
                            [row.lead_id]: { ...prev[row.lead_id], notes: e.target.value },
                          }))
                        }
                        placeholder="Notes..."
                        className="w-full rounded border border-slate-300 px-2 py-1"
                      />
                    </td>
                    <td className="px-4 py-3 text-right">
                      <button
                        type="button"
                        disabled={!edits[row.lead_id] || savingId === row.lead_id}
                        onClick={() => void handleSaveInline(row)}
                        className="rounded-lg bg-slate-900 px-3 py-1 font-semibold text-white disabled:opacity-40"
                      >
                        Save
                      </button>
                    </td>
                  </tr>
                );
              })}
              {!loading && rows.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-10 text-center text-sm text-slate-500">
                    No CRM leads match these filters.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      {totalRows > PAGE_SIZE && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white px-4 py-3 text-xs text-slate-600">
          <span className="font-mono-num">
            Showing {rangeStart}–{rangeEnd} of {totalRows} leads (Page {page} of {totalPages})
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={loading || page <= 1}
              onClick={() => {
                setPage((p) => Math.max(1, p - 1));
                setEdits({});
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-40"
            >
              Previous
            </button>
            <button
              type="button"
              disabled={loading || page >= totalPages}
              onClick={() => {
                setPage((p) => Math.min(totalPages, p + 1));
                setEdits({});
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-40"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
