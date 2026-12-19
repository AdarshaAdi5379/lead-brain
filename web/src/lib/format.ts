import type { JobRecord, LeadSummary } from "./types";

const MODE_LABELS: Record<string, string> = {
  new_website: "Likely no website",
  mixed: "Mixed",
  redesign: "Redesign",
  technical_fix: "Technical fix",
  general: "General",
};

export function formatDiscoveryMode(mode: unknown): string {
  if (typeof mode !== "string" || !mode) return "";
  return MODE_LABELS[mode] || mode.replaceAll("_", " ");
}

export function formatJobTitle(job: JobRecord): string {
  const category = typeof job.params?.category === "string" ? job.params.category.trim() : "";
  const location = typeof job.params?.location === "string" ? job.params.location.trim() : "";
  const country = typeof job.params?.country === "string" ? job.params.country.trim() : "";
  if (job.job_type === "discover_and_crawl" && (category || location)) {
    const place = [location, country].filter(Boolean).join(", ");
    return [category, place].filter(Boolean).join(" · ");
  }
  const labels: Record<string, string> = {
    discover_and_crawl: "City discovery",
    crawl_urls: "Direct URL crawl",
    enrich_missing_websites: "Enrich missing sites",
    reindex_search: "Refresh scores & search",
  };
  return labels[job.job_type] || job.job_type.replaceAll("_", " ");
}

export function formatLocation(parts: {
  city?: string | null;
  state?: string | null;
  country?: string | null;
}): string {
  const cleanState =
    parts.state && /^[A-Z]{2}-[A-Z0-9]{2,3}$/i.test(parts.state.trim())
      ? parts.state.trim().split("-")[1]
      : parts.state?.trim() || "";
  return [parts.city?.trim(), cleanState, parts.country?.trim()].filter(Boolean).join(", ");
}

export function formatWebsiteHost(url?: string | null): string {
  if (!url) return "";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url.replace(/^https?:\/\//, "").replace(/^www\./, "").split("/")[0] || url;
  }
}

export function formatWebsiteStatus(lead: Partial<Pick<LeadSummary, "website_url" | "website_confidence">>): {
  label: string;
  tone: "strong" | "unlisted" | "has_site";
} {
  if (lead.website_url) {
    const status = lead.website_confidence === "confirmed_presence" ? "Confirmed" : "Inconclusive";
    return { label: status + " · " + formatWebsiteHost(lead.website_url), tone: "has_site" };
  }
  if (lead.website_confidence === "probable_absence") {
    return { label: "Probably no website", tone: "unlisted" };
  }
  if (lead.website_confidence === "strong_absence") {
    return { label: "Strong evidence of no active website", tone: "strong" };
  }
  return { label: "Website status inconclusive", tone: "unlisted" };
}
