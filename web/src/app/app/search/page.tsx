"use client";

import { FormEvent, useState } from "react";
import Link from "next/link";
import { ArrowRight, Search } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import type { SearchResult } from "@/lib/types";
import { PriorityBadge, ScorePill } from "@/components/ui/badges";

export default function SearchPage() {
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<"hybrid" | "semantic" | "keyword">("hybrid");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [searching, setSearching] = useState(false);
  const [hasSearched, setHasSearched] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!query.trim()) return;
    setError(null);
    setSearching(true);
    try {
      const hits = await apiClient.searchLeads({ query: query.trim(), mode, top_k: 20 });
      setResults(hits);
      setHasSearched(true);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Search failed.");
    } finally {
      setSearching(false);
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
          Hybrid Semantic Lead Search
        </h1>
        <p className="mt-1 text-sm text-slate-600">
          Search across business audits, detected tech stacks, SEO failures, and visual signals.
        </p>
      </div>

      <form
        onSubmit={handleSearch}
        className="flex flex-wrap items-center gap-3 rounded-2xl border border-slate-200 bg-white p-4"
      >
        <div className="relative min-w-[260px] flex-1">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
          <input
            aria-label="Semantic search query"
            type="text"
            required
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="e.g. WordPress plumber in Austin with poor SEO"
            className="w-full rounded-lg border border-slate-300 py-2 pl-9 pr-3 text-sm outline-none focus:border-blue-600"
          />
        </div>

        <select
          aria-label="Search mode"
          value={mode}
          onChange={(e) => setMode(e.target.value as "hybrid" | "semantic" | "keyword")}
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-600"
        >
          <option value="hybrid">Hybrid (Vector + FTS)</option>
          <option value="semantic">Semantic Only</option>
          <option value="keyword">Keyword Only</option>
        </select>

        <button
          type="submit"
          disabled={searching}
          className="rounded-xl bg-blue-600 px-5 py-2 text-sm font-semibold text-white hover:bg-blue-700 disabled:opacity-60"
        >
          {searching ? "Searching..." : "Search Leads"}
        </button>
      </form>

      {error && (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      )}

      <div className="space-y-3">
        {results.map((hit) => {
          const priority = hit.priority_label || hit.priority;
          const matchScore =
            typeof hit.combined_score === "number"
              ? hit.combined_score
              : typeof hit.final_rank_score === "number"
                ? hit.final_rank_score
                : typeof hit.keyword_score === "number"
                  ? hit.keyword_score
                  : null;
          return (
          <div
            key={hit.lead_id}
            className="rounded-2xl border border-slate-200 bg-white p-5 transition hover:border-slate-300"
          >
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <Link
                  href={`/app/leads/${hit.lead_id}`}
                  className="text-base font-bold text-slate-900 hover:text-blue-600"
                >
                  {hit.business_name || hit.website_url || `Lead #${hit.lead_id}`}
                </Link>
                <p className="mt-0.5 text-xs text-slate-500">
                  {[hit.category, hit.city, hit.state, hit.platform].filter(Boolean).join(" · ")}
                </p>
              </div>
              <div className="flex items-center gap-2">
                <PriorityBadge priority={priority} />
                <ScorePill score={hit.lead_score} />
              </div>
            </div>

            {hit.snippet ? (
              <p className="mt-3 text-xs leading-relaxed text-slate-600">{hit.snippet}</p>
            ) : (hit.top_reasons?.length ?? 0) > 0 ? (
              <p className="mt-3 text-xs leading-relaxed text-slate-600">
                {hit.top_reasons!.slice(0, 3).join(" · ")}
              </p>
            ) : null}

            <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap gap-2 text-[11px] font-medium text-slate-600">
                {typeof hit.similarity === "number" && Number.isFinite(hit.similarity) && (
                  <span className="font-mono-num rounded bg-slate-100 px-2 py-0.5">
                    Similarity: {Math.round(hit.similarity * 100)}%
                  </span>
                )}
                {matchScore !== null && Number.isFinite(matchScore) && (
                  <span className="font-mono-num rounded bg-slate-100 px-2 py-0.5">
                    Match: {Math.round(matchScore * 100)}%
                  </span>
                )}
                {hit.seo_score != null && (
                  <span className="font-mono-num rounded bg-slate-100 px-2 py-0.5">
                    SEO: {hit.seo_score}/100
                  </span>
                )}
                {hit.top_opportunity ? (
                  <span className="rounded bg-blue-50 px-2 py-0.5 text-blue-700">
                    {hit.top_opportunity}
                  </span>
                ) : hit.opportunity_score != null && hit.opportunity_score > 0 ? (
                  <span className="font-mono-num rounded bg-blue-50 px-2 py-0.5 text-blue-700">
                    Opportunity: {hit.opportunity_score}/100
                  </span>
                ) : null}
              </div>

              <Link
                href={`/app/leads/${hit.lead_id}`}
                className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-700"
              >
                Inspect Audit <ArrowRight className="h-3.5 w-3.5" />
              </Link>
            </div>
          </div>
          );
        })}

        {hasSearched && results.length === 0 && !searching && (
          <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-500">
            No matching leads found for that query.
          </div>
        )}
      </div>
    </div>
  );
}
