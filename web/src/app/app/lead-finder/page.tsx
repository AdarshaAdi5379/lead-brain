"use client";

import { FormEvent, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { ArrowRight, Play, Radar } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { formatDiscoveryMode, formatJobTitle, formatLocation, formatWebsiteStatus } from "@/lib/format";
import type { JobRecord, LeadSummary, MePayload } from "@/lib/types";
import { PriorityBadge, StatusBadge } from "@/components/ui/badges";

const selfHosted = process.env.NEXT_PUBLIC_SELF_HOST === "1";

export default function AppOverviewPage() {
  const router = useRouter();
  const [me, setMe] = useState<MePayload | null>(null);
  const [leads, setLeads] = useState<LeadSummary[]>([]);
  const [totalLeads, setTotalLeads] = useState(0);
  const [jobs, setJobs] = useState<JobRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [category, setCategory] = useState("");
  const [location, setLocation] = useState("");
  const [country, setCountry] = useState("");
  const [launching, setLaunching] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    Promise.all([
      apiClient.getMe(),
      apiClient.listLeads({ limit: 8, sort_by: "extracted_at", sort_dir: "desc" }),
      apiClient.listJobs(6),
    ])
      .then(([meRes, leadsRes, jobsRes]) => {
        if (!active) return;
        setMe(meRes);
        setLeads(leadsRes.leads);
        setTotalLeads(leadsRes.total);
        setJobs(jobsRes);
        setLoadError(null);
      })
      .catch((err) => {
        if (!active) return;
        setLoadError(err instanceof ApiClientError ? err.message : "Could not load workspace overview.");
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  async function handleQuickLaunch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (launching) return;
    const cleanCategory = category.trim();
    const cleanLocation = location.trim();
    const cleanCountry = country.trim();
    if (!cleanCategory || !cleanLocation) {
      setLaunchError("Category and city are required.");
      return;
    }
    if (cleanCountry && cleanCountry.length < 2) {
      setLaunchError("Country must be at least 2 characters, or leave blank.");
      return;
    }
    setLaunchError(null);
    setLaunching(true);
    try {
      const job = await apiClient.createDiscoverJob({
        mode: "new_website",
        category: cleanCategory,
        location: cleanLocation,
        country: cleanCountry || undefined,
        provider: "auto",
        limit: 25,
      });
      router.push(`/app/discover?jobId=${job.id}`);
    } catch (err) {
      setLaunchError(err instanceof ApiClientError ? err.message : "Could not start discovery run.");
    } finally {
      setLaunching(false);
    }
  }

  return (
    <div className="space-y-6">
      {!selfHosted && !loading && me?.workspace && !jobs.length && !totalLeads && (
        <section className="rounded-xl border border-blue-200 bg-blue-50 p-4 text-sm text-slate-800">
          <p className="font-semibold">
            Ready to start — {me.workspace.credit_balance} credits available.
          </p>
          <p className="mt-1 text-xs text-slate-600">
            Search a category and city below to find businesses likely to lack a website.{" "}
            <Link href="/app/settings/billing" className="underline">
              Settings
            </Link>
          </p>
        </section>
      )}

      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">Overview</h1>
          <p className="mt-0.5 text-sm text-slate-600">
            {loading
              ? "Loading workspace…"
              : `${totalLeads.toLocaleString()} workspace leads · ${jobs.length} recent runs${
                  !selfHosted && me?.workspace ? ` · ${me.workspace.credit_balance} credits` : ""
                }`}
          </p>
        </div>
        <Link
          href="/app/discover"
          className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800"
        >
          <Radar className="h-4 w-4" /> New Discovery
        </Link>
      </div>

      {loadError && (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {loadError}
        </p>
      )}

      <section className="rounded-2xl border border-slate-200 bg-white p-5">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 className="text-sm font-bold text-slate-900">Quick Discovery</h2>
          <span className="text-xs text-slate-500">Default: businesses likely to lack a website (up to 25)</span>
        </div>
        <form onSubmit={handleQuickLaunch} className="mt-3 grid gap-3 sm:grid-cols-12">
          <input
            aria-label="Quick category"
            type="text"
            required
            value={category}
            onChange={(e) => setCategory(e.target.value)}
            placeholder="Category (e.g. dentist, plumber)"
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-4"
          />
          <input
            aria-label="Quick location"
            type="text"
            required
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            placeholder="City (e.g. Bengaluru, Austin)"
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-4"
          />
          <input
            aria-label="Quick country"
            type="text"
            value={country}
            onChange={(e) => setCountry(e.target.value)}
            placeholder="Country (optional)"
            className="rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600 sm:col-span-2"
          />
          <button
            type="submit"
            disabled={launching}
            className="inline-flex items-center justify-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white hover:bg-blue-700 disabled:opacity-60 sm:col-span-2"
          >
            <Play className="h-4 w-4" />
            {launching ? "Starting..." : "Search"}
          </button>
        </form>
        {launchError && (
          <p role="alert" className="mt-3 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {launchError}
          </p>
        )}
      </section>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="min-w-0 rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-bold text-slate-900">Recent Leads</h2>
            <Link
              href="/app/leads"
              className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-700"
            >
              View all <ArrowRight className="h-3.5 w-3.5" />
            </Link>
          </div>
          <div className="mt-3 divide-y divide-slate-100">
            {leads.slice(0, 6).map((lead) => {
              const site = formatWebsiteStatus(lead);
              const loc = formatLocation(lead);
              return (
                <Link
                  key={lead.id}
                  href={`/app/leads/${lead.id}`}
                  className="flex items-center justify-between gap-3 py-3 hover:bg-slate-50/70"
                >
                  <div className="min-w-0">
                    <p className="truncate text-sm font-semibold text-slate-900">
                      {lead.business_name || lead.website_url || `Lead #${lead.id}`}
                    </p>
                    <p className="truncate text-xs text-slate-500">
                      {[loc, site.label, lead.phone || lead.email].filter(Boolean).join(" · ")}
                    </p>
                  </div>
                  <div className="shrink-0">
                    <PriorityBadge priority={lead.priority_label || lead.priority} />
                  </div>
                </Link>
              );
            })}
            {!loading && leads.length === 0 && (
              <p className="py-6 text-center text-sm text-slate-500">
                No leads yet. Launch a search above to populate your workspace.
              </p>
            )}
          </div>
        </section>

        <section className="min-w-0 rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-bold text-slate-900">Recent Runs</h2>
            <Link
              href="/app/discover"
              className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-700"
            >
              All runs <ArrowRight className="h-3.5 w-3.5" />
            </Link>
          </div>
          <div className="mt-3 divide-y divide-slate-100">
            {jobs.map((job) => {
              const qual = job.params?.qualification as { selected?: number } | undefined;
              const modeLabel = formatDiscoveryMode(job.params?.mode);
              const progressLabel =
                qual && job.status !== "failed" && job.status !== "canceled"
                  ? `${qual.selected ?? 0}/${String(job.params?.limit ?? job.total_items)} qualified`
                  : `${job.processed_items}/${job.total_items}`;
              return (
                <div key={job.id} className="flex items-center justify-between gap-3 py-3">
                  <div className="min-w-0">
                    <Link
                      href={`/app/discover?jobId=${job.id}`}
                      className="block truncate text-sm font-semibold text-slate-900 hover:text-blue-600"
                    >
                      {formatJobTitle(job)}
                    </Link>
                    <p className="truncate text-xs text-slate-500">
                      {[modeLabel, progressLabel].filter(Boolean).join(" · ")}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <StatusBadge status={job.status} />
                    {job.status === "completed" && (
                      <Link
                        href={`/app/leads?job_id=${job.id}`}
                        className="text-xs font-semibold text-blue-600 hover:text-blue-700"
                      >
                        Leads
                      </Link>
                    )}
                  </div>
                </div>
              );
            })}
            {!loading && jobs.length === 0 && (
              <p className="py-6 text-center text-sm text-slate-500">No runs yet.</p>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
