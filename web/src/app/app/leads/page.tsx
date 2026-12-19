"use client";

import { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import {
  ColumnDef,
  SortingState,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
} from "@tanstack/react-table";
import { ArrowUpDown, Download, ExternalLink, X } from "lucide-react";
import { apiClient, ApiClientError, resolveArtifactDownloadUrl } from "@/lib/api-client";
import { formatLocation, formatWebsiteStatus } from "@/lib/format";
import type { ExportResult, LeadSummary } from "@/lib/types";
import { PriorityBadge } from "@/components/ui/badges";

const PAGE_SIZE = 100;
const PRIORITY_RANK: Record<string, number> = {
  hot: 4,
  warm: 3,
  cold: 2,
  low: 1,
};

function LeadsContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const initialJobId = searchParams.get("job_id") || "";
  const initialCity = searchParams.get("city") || "";
  const initialCountry = searchParams.get("country") || "";

  const [leads, setLeads] = useState<LeadSummary[]>([]);
  const [totalLeads, setTotalLeads] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [jobIdFilter, setJobIdFilter] = useState(initialJobId);
  const [search, setSearch] = useState("");
  const [cityFilter, setCityFilter] = useState(initialCity);
  const [countryFilter, setCountryFilter] = useState(initialCountry);
  const [websiteFilter, setWebsiteFilter] = useState<"all" | "none" | "has">("all");
  const [priorityFilter, setPriorityFilter] = useState("");
  const [minScore, setMinScore] = useState(0);
  const [qualifiedOnly, setQualifiedOnly] = useState(false);
  const [sorting, setSorting] = useState<SortingState>([]);
  const [selectedIds, setSelectedIds] = useState<Record<number, boolean>>({});
  const [bulkUpdating, setBulkUpdating] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportInfo, setExportInfo] = useState<ExportResult | null>(null);
  const [bulkStatusMsg, setBulkStatusMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setJobIdFilter(searchParams.get("job_id") || "");
    if (searchParams.get("city") !== null) {
      setCityFilter(searchParams.get("city") || "");
    }
    if (searchParams.get("country") !== null) {
      setCountryFilter(searchParams.get("country") || "");
    }
    setPage(1);
  }, [searchParams]);

  const fetchLeads = useCallback(async () => {
    setLoading(true);
    try {
      const { leads: data, total } = await apiClient.listLeads({
        page,
        limit: PAGE_SIZE,
        sort_by: "extracted_at",
        sort_dir: "desc",
        min_score: minScore,
        priority: priorityFilter || undefined,
        city: cityFilter.trim() || undefined,
        country: countryFilter.trim() || undefined,
        job_id: jobIdFilter.trim() || undefined,
        has_website: websiteFilter === "all" ? undefined : websiteFilter === "has",
        qualified_only: qualifiedOnly || undefined,
        search: search.trim() || undefined,
      });
      setLeads(data);
      setTotalLeads(total);
      setError(null);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Could not load leads.");
    } finally {
      setLoading(false);
    }
  }, [cityFilter, countryFilter, jobIdFilter, minScore, page, priorityFilter, qualifiedOnly, search, websiteFilter]);

  useEffect(() => {
    void fetchLeads();
  }, [fetchLeads]);

  const chosenLeadIds = useMemo(
    () =>
      Object.entries(selectedIds)
        .filter(([, checked]) => checked)
        .map(([id]) => Number(id)),
    [selectedIds]
  );

  function clearJobScope() {
    setJobIdFilter("");
    setPage(1);
    setSelectedIds({});
    router.replace("/app/leads");
  }

  async function handleBulkStatus(statusValue: string) {
    if (chosenLeadIds.length === 0 || bulkUpdating) return;
    setError(null);
    setBulkUpdating(true);
    try {
      const res = await apiClient.bulkPatchCrm(
        chosenLeadIds.map((lead_id) => ({ lead_id, status: statusValue }))
      );
      setBulkStatusMsg(`Updated ${res.updated} lead(s) to ${statusValue}.`);
      setSelectedIds({});
      await fetchLeads();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Bulk status update failed.");
    } finally {
      setBulkUpdating(false);
    }
  }

  async function handleExportCsv() {
    if (exporting) return;
    setError(null);
    setExporting(true);
    try {
      const scopedIds =
        chosenLeadIds.length > 0
          ? chosenLeadIds
          : jobIdFilter || cityFilter.trim() || countryFilter.trim() || websiteFilter !== "all" || qualifiedOnly
          ? leads.map((lead) => lead.id)
          : undefined;
      const res = await apiClient.exportLeads({
        min_score: minScore,
        priority: priorityFilter ? [priorityFilter] : undefined,
        search: search.trim() || undefined,
        lead_ids: scopedIds,
      });
      setExportInfo(res);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "CSV export failed.");
    } finally {
      setExporting(false);
    }
  }

  const columns = useMemo<ColumnDef<LeadSummary>[]>(
    () => [
      {
        id: "select",
        header: () => (
          <input
            aria-label="Select all leads"
            type="checkbox"
            checked={leads.length > 0 && leads.every((l) => Boolean(selectedIds[l.id]))}
            onChange={(e) => {
              const next: Record<number, boolean> = {};
              if (e.target.checked) {
                leads.forEach((l) => {
                  next[l.id] = true;
                });
              }
              setSelectedIds(next);
            }}
          />
        ),
        cell: ({ row }) => (
          <input
            aria-label={`Select lead ${row.original.id}`}
            type="checkbox"
            checked={Boolean(selectedIds[row.original.id])}
            onChange={(e) =>
              setSelectedIds((prev) => ({
                ...prev,
                [row.original.id]: e.target.checked,
              }))
            }
          />
        ),
      },
      {
        accessorKey: "business_name",
        header: "Business",
        cell: ({ row }) => {
          const site = formatWebsiteStatus(row.original);
          return (
            <div className="min-w-[180px] max-w-[260px]">
              <Link
                href={`/app/leads/${row.original.id}`}
                className="block truncate font-semibold text-slate-900 hover:text-blue-600"
              >
                {row.original.business_name || row.original.website_url || `Lead #${row.original.id}`}
              </Link>
              <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]">
                {row.original.category && (
                  <span className="capitalize text-slate-500">
                    {row.original.category.replaceAll("_", " ")}
                  </span>
                )}
                {row.original.category && <span className="text-slate-300">·</span>}
                {site.tone === "has_site" && row.original.website_url ? (
                  <a
                    href={row.original.website_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-0.5 text-blue-700 hover:underline"
                  >
                    {site.label}
                    <ExternalLink className="h-2.5 w-2.5" />
                  </a>
                ) : (
                  <span
                    className={
                      site.tone === "strong"
                        ? "font-medium text-emerald-700"
                        : "text-slate-500"
                    }
                  >
                    {site.label}
                  </span>
                )}
              </div>
            </div>
          );
        },
      },
      {
        id: "location",
        accessorFn: (row) => formatLocation(row),
        header: "Location",
        cell: ({ row }) => {
          const loc = formatLocation(row.original);
          return (
            <div className="min-w-[140px] max-w-[210px] text-xs">
              <p className="truncate font-medium text-slate-800">{loc || "—"}</p>
              {row.original.address && (
                <p className="truncate text-[11px] text-slate-500">{row.original.address}</p>
              )}
            </div>
          );
        },
      },
      {
        id: "contact",
        header: "Contacts",
        cell: ({ row }) => {
          const { phone, email, verified_social: social } = row.original;
          return (
            <div className="min-w-[140px] max-w-[200px] text-xs text-slate-700">
              {phone && <p className="font-mono-num truncate font-medium text-slate-900">{phone}</p>}
              {email && <p className="truncate text-[11px] text-slate-600">{email}</p>}
              {social && (
                <a
                  className="inline-block text-[11px] font-medium text-blue-700 hover:underline"
                  href={social}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {social.includes("instagram.com/") ? "Instagram" : "Facebook"}
                </a>
              )}
              {!phone && !email && !social && <span className="text-slate-400">No contact</span>}
            </div>
          );
        },
      },
      {
        accessorKey: "top_opportunity",
        header: "Opportunity",
        cell: ({ row }) => {
          const summary = row.original.website_assessment || row.original.top_opportunity;
          return (
            <div className="max-w-[240px] text-xs text-slate-700">
              <p className="line-clamp-2">{summary || "—"}</p>
              {row.original.assessed_at && (
                <p className="mt-0.5 text-[11px] text-slate-400">
                  Checked {row.original.assessed_at.slice(0, 10)}
                </p>
              )}
            </div>
          );
        },
      },
      {
        id: "priority_label",
        accessorFn: (row) =>
          PRIORITY_RANK[(row.priority_label || row.priority || "").toLowerCase()] ?? 0,
        header: "Status",
        cell: ({ row }) => (
          <div className="flex flex-col items-start gap-1">
            <PriorityBadge priority={row.original.priority_label || row.original.priority} />
            {row.original.status && row.original.status !== "New" && (
              <span className="text-[11px] text-slate-500">{row.original.status}</span>
            )}
          </div>
        ),
      },
    ],
    [leads, selectedIds]
  );

  const table = useReactTable({
    data: leads,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  const totalPages = Math.max(1, Math.ceil(totalLeads / PAGE_SIZE));
  const rangeStart = totalLeads === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const rangeEnd = Math.min(totalLeads, (page - 1) * PAGE_SIZE + leads.length);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
            Leads ({totalLeads.toLocaleString()})
          </h1>
          <p className="mt-0.5 text-sm text-slate-600">
            {jobIdFilter
              ? "Filtered to one discovery run."
              : "Review verified prospects, locations, and contact details."}
          </p>
        </div>

        <button
          type="button"
          disabled={exporting}
          onClick={() => void handleExportCsv()}
          className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
        >
          <Download className="h-4 w-4" /> {exporting ? "Exporting..." : "Export CSV"}
        </button>
      </div>

      {jobIdFilter && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-blue-200 bg-blue-50 px-4 py-2.5 text-xs text-blue-900">
          <span>
            Showing leads from discovery run <code className="font-mono-num">{jobIdFilter.slice(0, 8)}</code>
          </span>
          <button
            type="button"
            onClick={clearJobScope}
            className="inline-flex items-center gap-1 rounded-lg bg-white px-2.5 py-1 font-semibold text-blue-800 hover:bg-blue-100"
          >
            <X className="h-3.5 w-3.5" /> Show all workspace leads
          </button>
        </div>
      )}

      <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-4">
        <div className="grid gap-3 sm:grid-cols-12">
          <input
            type="search"
            aria-label="Search leads"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setPage(1);
              setSelectedIds({});
            }}
            placeholder="Search business, address, category..."
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-4"
          />
          <input
            type="text"
            aria-label="Filter by city"
            value={cityFilter}
            onChange={(e) => {
              setCityFilter(e.target.value);
              setPage(1);
              setSelectedIds({});
            }}
            placeholder="City (e.g. Bengaluru)"
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-3"
          />
          <input
            type="text"
            aria-label="Filter by country"
            value={countryFilter}
            onChange={(e) => {
              setCountryFilter(e.target.value);
              setPage(1);
              setSelectedIds({});
            }}
            placeholder="Country (e.g. India)"
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-2"
          />
          <select
            aria-label="Filter by website status"
            value={websiteFilter}
            onChange={(e) => {
              setWebsiteFilter(e.target.value as "all" | "none" | "has");
              setPage(1);
              setSelectedIds({});
            }}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-3"
          >
            <option value="all">All website statuses</option>
            <option value="none">No website URL listed</option>
            <option value="has">Website URL listed</option>
          </select>
        </div>

        <details className="text-xs text-slate-600">
          <summary className="cursor-pointer font-semibold text-slate-700">More filters</summary>
          <div className="mt-3 grid gap-3 sm:grid-cols-12">
            <select
              aria-label="Filter by priority"
              value={priorityFilter}
              onChange={(e) => {
                setPriorityFilter(e.target.value);
                setPage(1);
                setSelectedIds({});
              }}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs outline-none focus:border-blue-600 sm:col-span-4"
            >
              <option value="">All Priorities</option>
              <option value="Hot">Hot</option>
              <option value="Warm">Warm</option>
              <option value="Cold">Cold</option>
              <option value="Low">Low</option>
            </select>
            <input
              aria-label="Minimum score"
              type="number"
              min={0}
              max={100}
              value={minScore}
              onChange={(e) => {
                const parsed = Number(e.target.value);
                setMinScore(
                  Number.isFinite(parsed) ? Math.min(100, Math.max(0, Math.round(parsed))) : 0
                );
                setPage(1);
                setSelectedIds({});
              }}
              placeholder="Min score"
              className="font-mono-num rounded-lg border border-slate-300 px-3 py-1.5 text-xs outline-none focus:border-blue-600 sm:col-span-3"
            />
            <label className="flex items-center gap-2 text-xs font-medium text-slate-700 sm:col-span-5">
              <input
                type="checkbox"
                checked={qualifiedOnly}
                onChange={(e) => {
                  setQualifiedOnly(e.target.checked);
                  setPage(1);
                  setSelectedIds({});
                }}
              />
              Independently assessed leads only
            </label>
          </div>
        </details>
      </div>

      {chosenLeadIds.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-blue-200 bg-blue-50 px-4 py-2.5 text-xs">
          <span className="font-semibold text-blue-900">{chosenLeadIds.length} lead(s) selected</span>
          <div className="flex flex-wrap gap-2">
            {["Qualified", "Contacted", "Proposal Sent", "Won"].map((st) => (
              <button
                key={st}
                type="button"
                disabled={bulkUpdating}
                onClick={() => void handleBulkStatus(st)}
                className="rounded-lg bg-white px-3 py-1 font-semibold text-blue-800 shadow-2xs hover:bg-blue-100 disabled:opacity-50"
              >
                Set {st}
              </button>
            ))}
          </div>
        </div>
      )}

      {error && (
        <p role="alert" className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700">
          {error}
        </p>
      )}

      {bulkStatusMsg && (
        <p className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-800">
          {bulkStatusMsg}
        </p>
      )}

      {exportInfo && (
        <div
          data-testid="csv-export-banner"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs text-emerald-900"
        >
          <span>
            Exported <strong className="font-mono-num">{exportInfo.row_count}</strong> row(s)
          </span>
          <a
            href={resolveArtifactDownloadUrl(exportInfo)}
            download
            className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-700 px-3 py-1.5 font-semibold text-white hover:bg-emerald-800"
          >
            <Download className="h-3.5 w-3.5" /> Download CSV
          </a>
        </div>
      )}

      <div className="overflow-x-auto rounded-2xl border border-slate-200 bg-white shadow-2xs">
        <table className="w-full text-left text-sm">
          <thead className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wider text-slate-500">
            {table.getHeaderGroups().map((headerGroup) => (
              <tr key={headerGroup.id}>
                {headerGroup.headers.map((header) => (
                  <th key={header.id} className="px-4 py-3">
                    {header.isPlaceholder ? null : header.column.getCanSort() ? (
                      <button
                        type="button"
                        onClick={header.column.getToggleSortingHandler()}
                        className="inline-flex items-center gap-1 hover:text-slate-900"
                      >
                        {flexRender(header.column.columnDef.header, header.getContext())}
                        <ArrowUpDown className="h-3 w-3" />
                      </button>
                    ) : (
                      flexRender(header.column.columnDef.header, header.getContext())
                    )}
                  </th>
                ))}
              </tr>
            ))}
          </thead>
          <tbody className="divide-y divide-slate-100">
            {table.getRowModel().rows.map((row) => (
              <tr key={row.id} className="hover:bg-slate-50/70">
                {row.getVisibleCells().map((cell) => (
                  <td key={cell.id} className="px-4 py-3 align-middle">
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </td>
                ))}
              </tr>
            ))}
            {!loading && leads.length === 0 && (
              <tr>
                <td colSpan={6} className="px-4 py-10 text-center text-sm text-slate-500">
                  No leads match these filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {totalLeads > PAGE_SIZE && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white px-4 py-3 text-xs text-slate-600">
          <span className="font-mono-num">
            Showing {rangeStart}–{rangeEnd} of {totalLeads} leads (Page {page} of {totalPages})
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={loading || page <= 1}
              onClick={() => {
                setPage((p) => Math.max(1, p - 1));
                setSelectedIds({});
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
                setSelectedIds({});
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

export default function LeadsPage() {
  return (
    <Suspense fallback={<div className="p-8 text-sm text-slate-500">Loading leads…</div>}>
      <LeadsContent />
    </Suspense>
  );
}
