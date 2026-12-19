"use client";

import { FormEvent, Suspense, useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Database, Globe, Radar, RefreshCw, Sparkles, Upload } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { formatDiscoveryMode, formatJobTitle } from "@/lib/format";
import type { JobRecord } from "@/lib/types";
import { JobProgressDrawer } from "@/components/app/JobProgressDrawer";
import { StatusBadge } from "@/components/ui/badges";

function DiscoverContent() {
  const searchParams = useSearchParams();
  const initialJobId = searchParams.get("jobId");

  const [mode, setMode] = useState<"discover" | "urls" | "csv">("discover");
  const [category, setCategory] = useState("");
  const [location, setLocation] = useState("");
  const [country, setCountry] = useState("");
  const [provider, setProvider] = useState<"auto" | "osm" | "overture">("auto");
  const [goal, setGoal] = useState("new_website");
  const [limit, setLimit] = useState(25);
  const [urlsText, setUrlsText] = useState("");
  const [csvFile, setCsvFile] = useState<File | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [maintenanceAction, setMaintenanceAction] = useState<"enrich" | "reindex" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [jobs, setJobs] = useState<JobRecord[]>([]);
  const [activeJobId, setActiveJobId] = useState<string | null>(initialJobId);
  const [cancelingJobId, setCancelingJobId] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);

  const selectActiveJob = useCallback((jobId: string | null) => {
    setActiveJobId(jobId);
    if (typeof window !== "undefined") {
      const url = new URL(window.location.href);
      if (jobId) {
        url.searchParams.set("jobId", jobId);
      } else {
        url.searchParams.delete("jobId");
      }
      window.history.replaceState(null, "", `${url.pathname}${url.search}`);
    }
  }, []);

  const updateJob = useCallback((job: JobRecord) => {
    setJobs((rows) =>
      rows.some((row) => row.id === job.id)
        ? rows.map((row) => (row.id === job.id ? job : row))
        : [job, ...rows].slice(0, 25)
    );
  }, []);

  const loadJobs = useCallback(async () => {
    try {
      const list = await apiClient.listJobs(25);
      setJobs(list);
      setHistoryError(null);
    } catch (err) {
      setHistoryError(
        err instanceof ApiClientError && err.status === 429
          ? "Too many requests. Wait a minute before refreshing job history."
          : "Could not load job history. Try Refresh."
      );
    }
  }, []);

  useEffect(() => {
    void loadJobs();
  }, [loadJobs]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    setError(null);
    setSubmitting(true);
    try {
      let job: JobRecord;
      if (mode === "discover") {
        const cleanCategory = category.trim();
        const cleanLocation = location.trim();
        const cleanCountry = country.trim();
        if (!cleanCategory || !cleanLocation) {
          setError("Category and City / Location are required.");
          return;
        }
        if (cleanCountry && cleanCountry.length < 2) {
          setError("Country must be at least 2 characters, or leave it blank.");
          return;
        }
        const safeLimit = Math.min(1000, Math.max(1, Math.round(Number(limit) || 25)));
        setLimit(safeLimit);
        job = await apiClient.createDiscoverJob({
          category: cleanCategory,
          location: cleanLocation,
          country: cleanCountry || undefined,
          mode: goal,
          provider,
          limit: safeLimit,
        });
      } else if (mode === "urls") {
        const urls = urlsText
          .split(/[\n,]+/)
          .map((u) => u.trim())
          .filter(Boolean);
        if (urls.length === 0) {
          setError("Enter at least one public URL.");
          return;
        }
        job = await apiClient.createCrawlUrlsJob({ urls, max_pages_per_site: 5 });
      } else {
        if (!csvFile) {
          setError("Select a CSV file to upload.");
          return;
        }
        job = await apiClient.createCrawlCsvJob(csvFile);
      }
      updateJob(job);
      selectActiveJob(job.id);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to queue job.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleMaintenanceJob(kind: "enrich" | "reindex") {
    if (maintenanceAction !== null) return;
    setError(null);
    setMaintenanceAction(kind);
    try {
      const job =
        kind === "enrich"
          ? await apiClient.createEnrichJob(100)
          : await apiClient.createReindexJob();
      updateJob(job);
      selectActiveJob(job.id);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Action failed.");
    } finally {
      setMaintenanceAction(null);
    }
  }

  async function handleCancelRowJob(jobId: string) {
    setHistoryError(null);
    setCancelingJobId(jobId);
    try {
      const updated = await apiClient.cancelJob(jobId);
      updateJob(updated);
    } catch (err) {
      setHistoryError(err instanceof ApiClientError ? err.message : "Could not cancel job.");
    } finally {
      setCancelingJobId(null);
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">Discover</h1>
        <p className="mt-1 text-sm text-slate-600">
          Find verified local businesses by category and city, or audit specific URLs.
        </p>
      </div>

      <section className="rounded-2xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex flex-wrap gap-2 border-b border-slate-200 pb-4">
          {(
            [
              { id: "discover", label: "City Discovery", icon: Radar },
              { id: "urls", label: "Direct URLs", icon: Globe },
              { id: "csv", label: "CSV Upload", icon: Upload },
            ] as const
          ).map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => {
                  setMode(item.id);
                  setError(null);
                }}
                className={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2 text-xs font-semibold transition ${
                  mode === item.id
                    ? "bg-slate-900 text-white"
                    : "border border-slate-200 bg-white text-slate-600 hover:text-slate-900"
                }`}
              >
                <Icon className="h-3.5 w-3.5" />
                {item.label}
              </button>
            );
          })}
        </div>

        <form onSubmit={handleSubmit} className="mt-5 space-y-4">
          {mode === "discover" && (
            <>
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
                <div>
                  <label htmlFor="discover-category" className="block text-xs font-semibold text-slate-700">
                    Category
                  </label>
                  <input
                    id="discover-category"
                    type="text"
                    required
                    placeholder="e.g. dentist, plumber, barber"
                    value={category}
                    onChange={(e) => setCategory(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
                  />
                </div>
                <div>
                  <label htmlFor="discover-location" className="block text-xs font-semibold text-slate-700">
                    City / Location
                  </label>
                  <input
                    id="discover-location"
                    type="text"
                    required
                    placeholder="e.g. Bengaluru, Austin"
                    value={location}
                    onChange={(e) => setLocation(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
                  />
                </div>
                <div>
                  <label htmlFor="discover-country" className="block text-xs font-semibold text-slate-700">
                    Country (optional)
                  </label>
                  <input
                    id="discover-country"
                    value={country}
                    placeholder="e.g. India, United States"
                    minLength={2}
                    maxLength={80}
                    onChange={(e) => setCountry(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
                  />
                </div>
                <div>
                  <label htmlFor="discover-limit" className="block text-xs font-semibold text-slate-700">
                    Max Leads
                  </label>
                  <input
                    id="discover-limit"
                    type="number"
                    min={1}
                    max={1000}
                    value={limit}
                    onChange={(e) => {
                      const parsed = Number(e.target.value);
                      setLimit(
                        Number.isFinite(parsed)
                          ? Math.min(1000, Math.max(1, Math.round(parsed)))
                          : 25
                      );
                    }}
                    className="font-mono-num mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
                  />
                </div>
              </div>

              <details className="rounded-xl border border-slate-200 bg-slate-50/70 px-4 py-3 text-xs text-slate-700">
                <summary className="cursor-pointer font-semibold text-slate-800">
                  Options · {formatDiscoveryMode(goal) || "No website"} ({provider})
                </summary>
                <div className="mt-3 grid gap-4 sm:grid-cols-2">
                  <label className="block font-semibold text-slate-700">
                    Discovery mode
                    <select
                      aria-label="Discovery mode"
                      className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-normal"
                      value={goal}
                      onChange={(e) => setGoal(e.target.value)}
                    >
                      <option value="new_website">New Website (likely no active website)</option>
                      <option value="mixed">Mixed (likely no website + serious website issues)</option>
                      <option value="redesign">Redesign (serious website issues only)</option>
                      <option value="technical_fix">Technical Fix (critical site defects)</option>
                      <option value="general">General Discovery (unfiltered map listings)</option>
                    </select>
                  </label>
                  <label className="block font-semibold text-slate-700">
                    Map provider
                    <select
                      aria-label="Discovery provider"
                      value={provider}
                      onChange={(e) => setProvider(e.target.value as typeof provider)}
                      className="mt-1 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-normal"
                    >
                      <option value="auto">Automatic (Overture, fallback to OSM)</option>
                      <option value="overture">Overture Maps first</option>
                      <option value="osm">OpenStreetMap first</option>
                    </select>
                  </label>
                </div>
                <p className="mt-2 text-slate-500">
                  {goal === "general"
                    ? "General mode keeps all matching map listings without website verification."
                    : "Qualified modes independently verify identity, location, active status, contact info, and website status before accepting a lead."}
                </p>
              </details>
            </>
          )}

          {mode === "urls" && (
            <div>
              <label htmlFor="crawl-urls-input" className="block text-xs font-semibold text-slate-700">
                Business Website URLs (one per line or comma-separated)
              </label>
              <textarea
                id="crawl-urls-input"
                rows={4}
                value={urlsText}
                onChange={(e) => setUrlsText(e.target.value)}
                placeholder={"https://acme-plumbing.example.com\nhttps://bella-dental.example.com"}
                className="mt-1 w-full rounded-lg border border-slate-300 p-3 font-mono-num text-xs outline-none focus:border-blue-600"
              />
            </div>
          )}

          {mode === "csv" && (
            <div>
              <label className="block text-xs font-semibold text-slate-700">
                CSV File (columns: url, business_name, category, city, state, country)
              </label>
              <input
                type="file"
                accept=".csv,text/csv"
                onChange={(e) => setCsvFile(e.target.files?.[0] ?? null)}
                className="mt-2 block w-full text-xs text-slate-600 file:mr-4 file:rounded-lg file:border-0 file:bg-slate-900 file:px-4 file:py-2 file:text-xs file:font-semibold file:text-white"
              />
            </div>
          )}

          {error && (
            <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="rounded-xl bg-blue-600 px-5 py-2.5 text-sm font-semibold text-white hover:bg-blue-700 disabled:opacity-60"
          >
            {submitting ? "Starting…" : mode === "discover" ? "Start Discovery" : "Queue Audit Job"}
          </button>
        </form>
      </section>

      <section className="rounded-2xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-bold text-slate-900">Recent Runs</h2>
          <button
            type="button"
            onClick={() => void loadJobs()}
            className="inline-flex items-center gap-1 text-xs font-semibold text-slate-600 hover:text-slate-900"
          >
            <RefreshCw className="h-3.5 w-3.5" /> Refresh
          </button>
        </div>

        {historyError && <p role="alert" className="mt-3 text-sm text-rose-700">{historyError}</p>}
        <div className="mt-4 overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 text-slate-500">
              <tr>
                <th className="py-2 pr-4">Run</th>
                <th className="py-2 pr-4">Status</th>
                <th className="py-2 pr-4">Progress</th>
                <th className="py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {jobs.map((job) => {
                const modeLabel = formatDiscoveryMode(job.params?.mode);
                const qual = job.params?.qualification as { selected?: number } | undefined;
                return (
                  <tr key={job.id}>
                    <td className="py-3 pr-4">
                      <p className="font-semibold text-slate-900">{formatJobTitle(job)}</p>
                      {modeLabel && <p className="text-[11px] text-slate-500">{modeLabel}</p>}
                    </td>
                    <td className="py-3 pr-4">
                      <StatusBadge status={job.status} />
                    </td>
                    <td className="font-mono-num py-3 pr-4 text-slate-700">
                      {qual && job.status !== "failed" && job.status !== "canceled"
                        ? `${qual.selected ?? 0}/${String(job.params.limit ?? job.total_items)} qualified`
                        : job.status === "running" && job.job_type === "discover_and_crawl" && !job.total_items
                        ? "Discovering…"
                        : `${job.processed_items}/${job.total_items}`}
                      {job.failed_items > 0 && (
                        <span className="text-amber-800"> · {job.failed_items} failed</span>
                      )}
                    </td>
                    <td className="py-3 text-right">
                      <div className="inline-flex items-center gap-3">
                        {job.status === "completed" && job.job_type === "discover_and_crawl" && (
                          <Link
                            href={`/app/leads?job_id=${job.id}`}
                            className="font-semibold text-blue-600 hover:text-blue-700"
                          >
                            View leads
                          </Link>
                        )}
                        {(job.status === "queued" || job.status === "running") && (
                          <button
                            type="button"
                            disabled={cancelingJobId === job.id}
                            onClick={() => void handleCancelRowJob(job.id)}
                            className="font-semibold text-rose-600 hover:text-rose-700 disabled:opacity-50"
                          >
                            {cancelingJobId === job.id ? "Canceling..." : "Cancel"}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => selectActiveJob(job.id)}
                          className="font-semibold text-slate-700 hover:text-slate-900"
                        >
                          Progress
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
              {jobs.length === 0 && (
                <tr>
                  <td colSpan={4} className="py-8 text-center text-slate-500">
                    No runs yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4 text-xs">
        <summary className="cursor-pointer font-semibold text-slate-700">
          Workspace maintenance tools
        </summary>
        <div className="mt-3 flex flex-wrap gap-2">
          <button
            type="button"
            disabled={maintenanceAction !== null}
            onClick={() => void handleMaintenanceJob("enrich")}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-60"
          >
            <Sparkles className="h-3.5 w-3.5 text-blue-600" />
            {maintenanceAction === "enrich" ? "Queueing…" : "Enrich Missing Sites"}
          </button>
          <button
            type="button"
            disabled={maintenanceAction !== null}
            onClick={() => void handleMaintenanceJob("reindex")}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-60"
          >
            <Database className="h-3.5 w-3.5 text-emerald-600" />
            {maintenanceAction === "reindex" ? "Queueing…" : "Refresh Scores & Search"}
          </button>
        </div>
      </details>

      <JobProgressDrawer
        jobId={activeJobId}
        onClose={() => selectActiveJob(null)}
        onJobUpdated={updateJob}
      />
    </div>
  );
}

export default function DiscoverPage() {
  return (
    <Suspense fallback={<div className="p-8 text-sm text-slate-500">Loading…</div>}>
      <DiscoverContent />
    </Suspense>
  );
}
