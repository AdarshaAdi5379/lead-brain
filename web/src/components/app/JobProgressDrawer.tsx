"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { AlertCircle, CheckCircle2, Loader2, OctagonX, X } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { formatDiscoveryMode, formatJobTitle } from "@/lib/format";
import type { JobEvent, JobRecord } from "@/lib/types";
import { StatusBadge } from "@/components/ui/badges";

export function JobProgressDrawer({
  jobId,
  onClose,
  onJobUpdated,
}: {
  jobId: string | null;
  onClose: () => void;
  onJobUpdated: (job: JobRecord) => void;
}) {
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [area, setArea] = useState("");
  const [ratio, setRatio] = useState(90);
  const [job, setJob] = useState<JobRecord | null>(null);
  const [events, setEvents] = useState<JobEvent[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [canceling, setCanceling] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);
  const latestJobRef = useRef<JobRecord | null>(null);

  useEffect(() => {
    if (!jobId) return;
    const activeJobId = jobId;
    const controller = new AbortController();
    let mounted = true;
    setArea("");
    latestJobRef.current = null;
    setJob(null);
    setStreamError(null);
    setCancelError(null);
    setCanceling(false);
    setEvents([]);
    setStreaming(true);

    async function loadAndStream() {
      let terminal = false;
      try {
        let cursor = 0;
        do {
          await apiClient.streamJobEvents(
            activeJobId,
            (eventName, payload) => {
              if (!mounted) return;
              if (eventName === "status") {
                const snapshot = payload as JobRecord;
                terminal = ["completed", "failed", "canceled", "awaiting_user_decision"].includes(
                  snapshot.status
                );
                setRatio(Number(snapshot.params.new_percent ?? 90));
                latestJobRef.current = snapshot;
                setJob(snapshot);
                onJobUpdated(snapshot);
              } else {
                const evt = payload as JobEvent;
                cursor = evt.event_id ?? cursor;
                if (evt.status && ["completed", "failed", "canceled"].includes(evt.status)) {
                  terminal = true;
                }
                setEvents((prev) => [...prev.slice(-99), evt]);
                const prev = latestJobRef.current;
                if (prev) {
                  const updated: JobRecord = {
                    ...prev,
                    params: evt.extra?.qualification
                      ? { ...prev.params, qualification: evt.extra.qualification }
                      : prev.params,
                    status: evt.status || prev.status,
                    processed_items: evt.processed ?? prev.processed_items,
                    failed_items: evt.failed ?? prev.failed_items,
                    total_items: evt.total ?? prev.total_items,
                    error: evt.error ?? prev.error,
                  };
                  latestJobRef.current = updated;
                  setJob(updated);
                  onJobUpdated(updated);
                }
              }
            },
            controller.signal,
            cursor
          );
          if (mounted && !terminal && cursor) {
            await new Promise((resolve) => setTimeout(resolve, 1200));
          }
        } while (mounted && !terminal && cursor);
        if (mounted && !terminal) {
          setStreamError("Live updates ended. Reopen the drawer to reconnect.");
        }
      } catch (err) {
        if (mounted) {
          if (err instanceof ApiClientError && err.status === 404) {
            setStreamError("Job not found in this workspace.");
          } else if (err instanceof ApiClientError && err.status === 429) {
            setStreamError("Too many requests. Wait a minute before reopening this job.");
          } else {
            setStreamError("Live updates unavailable. Reopen the drawer to reconnect.");
          }
        }
      } finally {
        if (mounted) setStreaming(false);
      }
    }

    void loadAndStream();
    return () => {
      mounted = false;
      controller.abort();
    };
  }, [jobId, onJobUpdated, revision]);

  async function decide(action: string) {
    if (!jobId || busy || !job) return;
    setBusy(true);
    setCancelError(null);
    try {
      const updated = await apiClient.decideDiscovery(jobId, {
        action,
        round: job.params.round ?? 0,
        location: action === "expand" ? area.trim() : undefined,
        new_percent: action === "ratio" ? ratio : undefined,
      });
      onJobUpdated(updated);
      setRevision((v) => v + 1);
    } catch (err) {
      setCancelError(err instanceof ApiClientError ? err.message : "Could not resume search.");
    } finally {
      setBusy(false);
    }
  }

  async function handleCancelJob() {
    if (!jobId || canceling) return;
    setCancelError(null);
    setCanceling(true);
    try {
      const updated = await apiClient.cancelJob(jobId);
      latestJobRef.current = updated;
      setJob(updated);
      onJobUpdated(updated);
    } catch (err) {
      setCancelError(err instanceof ApiClientError ? err.message : "Could not cancel job.");
    } finally {
      setCanceling(false);
    }
  }

  if (!jobId) return null;

  const latest = events.at(-1);
  const waiting = job?.status === "awaiting_user_decision";
  const report = job?.params.qualification as
    | {
        checked: number;
        selected: number;
        new: number;
        issues: number;
        rejected: Record<string, number>;
        pending_verification?: Record<string, number>;
        confirmed_rejected?: Record<string, number>;
        area: string;
        reason: string;
        search?: Record<string, number | string>;
        examples: { name: string; reason: string; source: string }[];
      }
    | undefined;
  const canCancel = Boolean(job && (waiting || job.status === "queued" || job.status === "running"));
  const discovery = events.filter((event) => event.stage === "discovery" && event.total).at(-1);
  const done = job?.job_type === "discover_and_crawl" && job.status === "completed";
  const discovering = job?.status === "running" && latest?.stage === "discovery";
  const qualifying = job?.status === "running" && latest?.stage === "qualification";
  const empty = job?.status === "completed" && job.job_type === "discover_and_crawl" && job.total_items === 0;
  const total = Math.max(1, job?.total_items || 0);
  const processed = qualifying ? report?.selected ?? 0 : job?.processed_items || 0;
  const pct = Math.min(100, Math.round((processed / total) * 100));
  const pendingCount = Object.values(report?.pending_verification ?? {}).reduce((a, b) => a + b, 0);
  const rejectedCount = Object.values(report?.confirmed_rejected ?? report?.rejected ?? {}).reduce((a, b) => a + b, 0);

  return (
    <div
      data-testid="job-progress-drawer"
      className="fixed inset-y-0 right-0 z-50 flex w-full max-w-md flex-col border-l border-slate-200 bg-white shadow-2xl"
    >
      <div className="flex items-center justify-between gap-3 border-b border-slate-200 px-5 py-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            {streaming ? (
              <Loader2 className="h-4 w-4 shrink-0 animate-spin text-blue-600" />
            ) : streamError || job?.status === "failed" ? (
              <AlertCircle className="h-4 w-4 shrink-0 text-amber-600" />
            ) : (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
            )}
            <p className="truncate text-sm font-bold text-slate-900">
              {job ? formatJobTitle(job) : "Job Progress"}
            </p>
          </div>
          <p className="mt-0.5 text-xs text-slate-500">
            {[formatDiscoveryMode(job?.params?.mode), job?.status ? job.status.replaceAll("_", " ") : ""]
              .filter(Boolean)
              .join(" · ")}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {job && <StatusBadge status={job.status} />}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close progress drawer"
            className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-900"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      <div className="flex-1 space-y-4 overflow-y-auto p-5">
        {!waiting && (
          <div>
            <div className="flex justify-between text-xs text-slate-600">
              <span>
                {qualifying
                  ? "Qualified leads"
                  : discovering
                  ? "Searching maps"
                  : empty
                  ? "No matching businesses"
                  : "Processed"}
              </span>
              <span className="font-mono-num">
                {!discovering && !empty && `${processed}/${job?.total_items ?? 0} (${pct}%)`}
              </span>
            </div>
            <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-slate-100">
              <div
                className="h-full rounded-full bg-blue-600 transition-all"
                style={{ width: `${pct}%` }}
              />
            </div>
            {job?.status === "running" && latest?.message && (
              <p role="status" className="mt-2 text-xs text-slate-700">
                {latest.message}
              </p>
            )}
            {done && !report && discovery && (
              <p className="mt-2 text-xs text-slate-700">{discovery.message}</p>
            )}
            {!!job?.failed_items && (
              <p className="mt-2 text-xs text-amber-800">
                {job.failed_items} {job.job_type === "discover_and_crawl" ? "audits unsuccessful" : "failed"}
              </p>
            )}
          </div>
        )}

        {report && (
          <section className="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-4 text-sm">
            <div>
              <h3 className="font-bold text-slate-900">
                {report.selected} of {String(job?.params.limit ?? total)} qualified
              </h3>
              <p className="mt-0.5 text-xs text-slate-600">
                {report.new} likely without a website
                {report.issues > 0 ? ` · ${report.issues} serious website issues` : ""} · {report.checked} checked ·{" "}
                {report.area}
              </p>
            </div>

            {waiting && (
              <div className="space-y-3 border-t border-slate-200 pt-3">
                <p role="status" className="text-xs font-medium text-amber-900">
                  {report.reason?.replace(/[.]+$/, "")}. Matches are saved until you decide.
                </p>
                <div className="flex flex-wrap gap-2">
                  <button
                    disabled={busy}
                    className="rounded-lg bg-blue-600 px-3 py-2 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50"
                    onClick={() => decide("continue")}
                  >
                    Continue searching
                  </button>
                  <button
                    disabled={busy}
                    className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-50 disabled:opacity-50"
                    onClick={() => decide("accept")}
                  >
                    Accept {report.selected} qualified
                  </button>
                </div>

                <details className="rounded-lg border border-slate-200 bg-white p-3 text-xs">
                  <summary className="cursor-pointer font-semibold text-slate-700">
                    Expand area{job?.params.mode === "mixed" ? " or adjust mix" : ""}
                  </summary>
                  <div className="mt-3 space-y-2.5">
                    {job?.params.mode === "mixed" && (
                      <div className="flex items-center gap-2">
                        <label className="text-slate-700">
                          No-website %
                          <input
                            type="number"
                            min={0}
                            max={100}
                            value={ratio}
                            className="ml-2 w-16 rounded border border-slate-300 px-2 py-1"
                            onChange={(e) => setRatio(Number(e.target.value))}
                          />
                        </label>
                        <button
                          disabled={busy || ratio < 0 || ratio > 100 || !Number.isInteger(ratio)}
                          className="rounded-lg border border-slate-300 bg-white px-2.5 py-1 font-semibold hover:bg-slate-50 disabled:opacity-50"
                          onClick={() => decide("ratio")}
                        >
                          Update mix
                        </button>
                      </div>
                    )}
                    <div className="flex gap-2">
                      <input
                        aria-label="Additional city"
                        className="min-w-0 flex-1 rounded border border-slate-300 px-2.5 py-1.5"
                        placeholder="Nearby city"
                        maxLength={160}
                        value={area}
                        onChange={(e) => setArea(e.target.value)}
                      />
                      <button
                        disabled={busy || !area.trim()}
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-semibold hover:bg-slate-50 disabled:opacity-50"
                        onClick={() => decide("expand")}
                      >
                        Expand
                      </button>
                    </div>
                  </div>
                </details>
              </div>
            )}

            {(pendingCount > 0 || rejectedCount > 0) && (
              <details className="border-t border-slate-200 pt-2 text-xs">
                <summary className="cursor-pointer font-semibold text-slate-700">
                  Screening breakdown ({pendingCount} pending · {rejectedCount} rejected)
                </summary>
                <div className="mt-2 space-y-2">
                  {report.pending_verification && Object.keys(report.pending_verification).length > 0 && (
                    <div className="space-y-0.5">
                      <p className="font-semibold text-amber-800">Pending verification</p>
                      {Object.entries(report.pending_verification).map(([reason, count]) => (
                        <p className="text-slate-600" key={`pending-${reason}`}>
                          {reason} · {count}
                        </p>
                      ))}
                    </div>
                  )}
                  {report.confirmed_rejected && Object.keys(report.confirmed_rejected).length > 0 && (
                    <div className="space-y-0.5">
                      <p className="font-semibold text-slate-700">Confirmed rejections</p>
                      {Object.entries(report.confirmed_rejected).map(([reason, count]) => (
                        <p className="text-slate-600" key={`rejected-${reason}`}>
                          {reason} · {count}
                        </p>
                      ))}
                    </div>
                  )}
                  {!report.pending_verification &&
                    !report.confirmed_rejected &&
                    Object.entries(report.rejected).map(([reason, count]) => (
                      <p className="text-slate-600" key={reason}>
                        {reason} · {count}
                      </p>
                    ))}
                </div>
              </details>
            )}

            {report.search && Object.keys(report.search).length > 0 && (
              <details className="border-t border-slate-200 pt-2 text-xs">
                <summary className="cursor-pointer font-semibold text-slate-700">
                  Verification &amp; search stats
                </summary>
                <div className="mt-2 space-y-1 text-slate-600">
                  {Object.entries(report.search).map(([key, value]) => (
                    <p key={key}>
                      {key
                        .replace(/^searxng/, "SearXNG")
                        .replace(/^duckduckgo/, "DuckDuckGo")
                        .replace(/^exa/, "Exa")
                        .replace(/^last_failure$/, "Last failure")
                        .replace(/^cache_hits$/, "Cache hits")
                        .replace(/^cache_misses$/, "Live search requests")
                        .replace(/^deduped_queries$/, "Deduplicated queries")
                        .replace(/^followup_queries$/, "Follow-up queries")
                        .replace(/^crawler_fetches$/, "Crawler checks")
                        .replace(/^jina_fetches$/, "Jina Reader checks")
                        .replace(/^profiles_verified$/, "Profiles verified")
                        .replace(/^page_cache_hits$/, "Page cache hits")
                        .replaceAll("_", " ")}{" "}
                      · {value}
                    </p>
                  ))}
                </div>
              </details>
            )}

            {!!report.examples.length && (
              <details className="border-t border-slate-200 pt-2 text-xs">
                <summary className="cursor-pointer font-semibold text-slate-700">
                  Accepted samples ({report.examples.length})
                </summary>
                <div className="mt-2 space-y-1.5">
                  {report.examples.map((item, i) => (
                    <p className="break-words text-slate-600" key={i}>
                      <strong className="text-slate-900">{item.name}</strong> · {item.reason}
                    </p>
                  ))}
                </div>
              </details>
            )}
          </section>
        )}

        {streamError && <p role="alert" className="text-xs text-amber-800">{streamError}</p>}
        {cancelError && <p role="alert" className="text-xs text-rose-700">{cancelError}</p>}
        {job?.status === "failed" && job.error && (
          <p role="alert" className="text-xs text-rose-700">{job.error}</p>
        )}

        <details className="rounded-xl border border-slate-200 bg-slate-50 p-3 text-xs">
          <summary className="cursor-pointer font-semibold text-slate-700">
            Activity log ({events.length})
          </summary>
          <div className="mt-2 space-y-2">
            {events.map((evt, idx) => (
              <div
                key={`${evt.stage || "evt"}-${idx}`}
                className="rounded-lg border border-slate-200 bg-white p-2"
              >
                <div className="flex items-center justify-between font-semibold text-slate-800">
                  <span>{evt.stage || "progress"}</span>
                  <span className="font-mono-num text-slate-500">
                    {evt.processed ?? 0}/{evt.total ?? 0}
                  </span>
                </div>
                {evt.message && <p className="mt-0.5 text-slate-600">{evt.message}</p>}
              </div>
            ))}
            {streaming && events.length === 0 && (
              <p className="text-slate-500">Connected to live stream…</p>
            )}
          </div>
        </details>
      </div>

      <div className="flex flex-col gap-2 border-t border-slate-200 p-4">
        {canCancel && (
          <button
            type="button"
            disabled={canceling}
            onClick={() => void handleCancelJob()}
            className="inline-flex w-full items-center justify-center gap-1.5 rounded-xl border border-rose-200 bg-rose-50 px-4 py-2 text-sm font-semibold text-rose-700 hover:bg-rose-100 disabled:opacity-60"
          >
            <OctagonX className="h-4 w-4" />
            {canceling ? "Canceling…" : "Cancel Run"}
          </button>
        )}
        <Link
          href={`/app/leads?job_id=${jobId}`}
          className="block w-full rounded-xl bg-slate-900 px-4 py-2.5 text-center text-sm font-semibold text-white hover:bg-slate-800"
        >
          View leads from this run
        </Link>
      </div>
    </div>
  );
}
