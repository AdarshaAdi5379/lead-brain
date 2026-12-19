import { buildApiEndpoint, getDirectApiBaseUrl } from "./runtime-config";
import type {
  ApiEnvelope,
  ApiKeyRecord,
  BillingSummary,
  CrmRow,
  ExportResult,
  JobEvent,
  JobRecord,
  LeadDetail,
  LeadSummary,
  MapFeatureCollection,
  MePayload,
  SearchResult,
  WorkspaceMember,
  WorkspaceSummary,
} from "./types";

export class ApiClientError extends Error {
  status: number;
  meta: Record<string, unknown> | null;

  constructor(status: number, message: string, meta: Record<string, unknown> | null = null) {
    super(message);
    this.name = "ApiClientError";
    this.status = status;
    this.meta = meta;
  }
}

function extractErrorMessage(payload: unknown, status: number): string {
  if (payload && typeof payload === "object") {
    const record = payload as Record<string, unknown>;
    if (typeof record.error === "string" && record.error.trim()) {
      return record.error;
    }
    if (record.error && typeof record.error === "object") {
      const nested = record.error as Record<string, unknown>;
      if (typeof nested.message === "string" && nested.message.trim()) {
        return nested.message;
      }
    }
    if (typeof record.detail === "string" && record.detail.trim()) {
      return record.detail;
    }
    if (Array.isArray(record.detail) && record.detail.length > 0) {
      const first = record.detail[0] as Record<string, unknown> | undefined;
      if (first && typeof first.msg === "string" && first.msg.trim()) {
        return first.msg;
      }
    }
    if (typeof record.message === "string" && record.message.trim()) {
      return record.message;
    }
  }
  return `Request failed (${status})`;
}

export async function apiFetch<T>(path: string, init?: RequestInit): Promise<{
  data: T;
  meta: Record<string, unknown> | null;
}> {
  const endpoint = buildApiEndpoint(path);
  const baseUrl = getDirectApiBaseUrl();
  const response = await fetch(endpoint, {
    ...init,
    headers: init?.headers,
    credentials: baseUrl ? "omit" : "include",
    cache: "no-store",
  });
  const payload = (await response.json().catch(() => null)) as ApiEnvelope<T> | null;
  if (!response.ok || !payload || !payload.success || payload.data === null) {
    throw new ApiClientError(
      response.status,
      extractErrorMessage(payload, response.status),
      payload?.meta ?? null
    );
  }
  return { data: payload.data, meta: payload.meta };
}

export function resolveArtifactDownloadUrl(result: ExportResult): string {
  const baseUrl = getDirectApiBaseUrl();
  if (baseUrl && result.download_url.startsWith("http")) {
    return result.download_url;
  }
  if (result.api_download_path) {
    if (baseUrl) {
      return `${baseUrl}/api/v1${result.api_download_path}`;
    }
    return `/api/backend${result.api_download_path}`;
  }
  if (result.download_url.startsWith("http://") || result.download_url.startsWith("https://")) {
    return result.download_url;
  }
  return buildApiEndpoint(`/artifacts/download?key=${encodeURIComponent(result.artifact_key)}`);
}

export function resolveMediaSrc(rawUrl?: string | null): string | null {
  if (!rawUrl) return null;
  const baseUrl = getDirectApiBaseUrl();
  if (rawUrl.startsWith("/api/v1/")) {
    if (baseUrl) {
      return `${baseUrl}${rawUrl}`;
    }
    return `/api/backend${rawUrl.slice("/api/v1".length)}`;
  }
  return rawUrl;
}

export const apiClient = {
  async getMe(): Promise<MePayload> {
    const { data } = await apiFetch<MePayload>("/me");
    return data;
  },

  async selectWorkspace(workspaceId: string): Promise<{ workspace: WorkspaceSummary }> {
    const res = await apiFetch<{ workspace: WorkspaceSummary }>("/workspaces/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace_id: workspaceId }),
    });
    if (!getDirectApiBaseUrl()) {
      const saved = await fetch("/api/auth/workspace", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workspaceId }),
      });
      if (!saved.ok) throw new Error("Workspace selection failed");
    }
    return res.data;
  },

  async listJobs(limit = 20): Promise<JobRecord[]> {
    const { data } = await apiFetch<JobRecord[]>(`/jobs?limit=${limit}&lead_jobs_only=true`);
    return data;
  },

  async getJob(jobId: string): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>(`/jobs/${jobId}`);
    return data;
  },

  async cancelJob(jobId: string): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>(`/jobs/${jobId}/cancel`, {
      method: "POST",
    });
    return data;
  },

  async decideDiscovery(jobId: string, decision: object): Promise<JobRecord> {
    return (await apiFetch<JobRecord>(`/jobs/${jobId}/decision`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(decision),
    })).data;
  },

  async createDiscoverJob(input: {
    mode?: string;
    new_percent?: number;
    category: string;
    location: string;
    country?: string;
    provider: "auto" | "osm" | "overture";
    limit: number;
  }): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>("/jobs/discover", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return data;
  },

  async createCrawlUrlsJob(input: {
    urls: string[];
    max_pages_per_site?: number;
  }): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>("/jobs/crawl", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return data;
  },

  async createCrawlCsvJob(file: File): Promise<JobRecord> {
    const form = new FormData();
    form.append("file", file);
    const { data } = await apiFetch<JobRecord>("/jobs/crawl", {
      method: "POST",
      body: form,
    });
    return data;
  },

  async createEnrichJob(limit = 100): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>("/jobs/enrich", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit }),
    });
    return data;
  },

  async createReindexJob(): Promise<JobRecord> {
    const { data } = await apiFetch<JobRecord>("/jobs/reindex", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rebuild: true, refresh_scores: true }),
    });
    return data;
  },

  async streamJobEvents(
    jobId: string,
    onEvent: (event: string, data: JobEvent | JobRecord) => void,
    signal?: AbortSignal,
    cursor = 0
  ): Promise<void> {
    await consumeSseStream(
      buildApiEndpoint(`/jobs/${jobId}/events`),
      { method: "GET", signal, headers: cursor ? { "Last-Event-ID": String(cursor) } : {} },
      (evt, raw) => {
      try {
        onEvent(evt, JSON.parse(raw) as JobEvent | JobRecord);
      } catch {
        // Ignore malformed SSE heartbeats cleanly.
      }
    });
  },

  async listLeads(params?: {
    page?: number;
    limit?: number;
    sort_by?: "final_score" | "score" | "extracted_at";
    sort_dir?: "asc" | "desc";
    min_score?: number;
    priority?: string;
    category?: string;
    city?: string;
    country?: string;
    job_id?: string;
    has_website?: boolean;
    qualified_only?: boolean;
    platform?: string;
    search?: string;
  }): Promise<{ leads: LeadSummary[]; total: number }> {
    const qs = new URLSearchParams();
    if (params?.page) qs.set("page", String(params.page));
    if (params?.limit) qs.set("limit", String(params.limit));
    if (params?.sort_by) qs.set("sort_by", params.sort_by);
    if (params?.sort_dir) qs.set("sort_dir", params.sort_dir);
    if (params?.min_score) qs.set("min_score", String(params.min_score));
    if (params?.priority) qs.set("priority", params.priority);
    if (params?.category) qs.set("category", params.category);
    if (params?.city) qs.set("city", params.city);
    if (params?.country) qs.set("country", params.country);
    if (params?.job_id) qs.set("job_id", params.job_id);
    if (typeof params?.has_website === "boolean") qs.set("has_website", String(params.has_website));
    if (params?.qualified_only) qs.set("qualified_only", "true");
    if (params?.platform) qs.set("platform", params.platform);
    if (params?.search) qs.set("search", params.search);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    const { data, meta } = await apiFetch<LeadSummary[]>(`/leads${suffix}`);
    return { leads: data, total: Number(meta?.total ?? data.length) };
  },

  async getLeadDetail(leadId: number | string): Promise<LeadDetail> {
    const { data } = await apiFetch<LeadDetail>(`/leads/${leadId}`);
    return data;
  },

  async patchLead(
    leadId: number,
    patch: { outreach_sent?: boolean; notes?: string }
  ): Promise<Record<string, unknown>> {
    const { data } = await apiFetch<Record<string, unknown>>(`/leads/${leadId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    return data;
  },

  async exportLeads(input: {
    min_score?: number;
    priority?: string[];
    category?: string[];
    search?: string;
    lead_ids?: number[];
  }): Promise<ExportResult> {
    const { data } = await apiFetch<ExportResult>("/leads/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return data;
  },

  async getCrmRows(filters?: {
    page?: number;
    limit?: number;
    sort_by?: "final_score" | "score" | "extracted_at";
    sort_dir?: "asc" | "desc";
    search?: string;
    status?: string[];
    priority?: string[];
    category?: string[];
    city?: string[];
    assigned_to?: string[];
  }): Promise<{
    rows: CrmRow[];
    total: number;
    page: number;
    limit: number;
    options: Record<string, string[]>;
  }> {
    const qs = new URLSearchParams();
    if (filters?.page) qs.set("page", String(filters.page));
    if (filters?.limit) qs.set("limit", String(filters.limit));
    if (filters?.sort_by) qs.set("sort_by", filters.sort_by);
    if (filters?.sort_dir) qs.set("sort_dir", filters.sort_dir);
    if (filters?.search?.trim()) qs.set("search", filters.search.trim());
    filters?.status?.forEach((s) => qs.append("status", s));
    filters?.priority?.forEach((p) => qs.append("priority", p));
    filters?.category?.forEach((c) => qs.append("category", c));
    filters?.city?.forEach((c) => qs.append("city", c));
    filters?.assigned_to?.forEach((a) => qs.append("assigned_to", a));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    const { data, meta } = await apiFetch<CrmRow[]>(`/crm${suffix}`);
    return {
      rows: data,
      total: Number(meta?.total ?? data.length),
      page: Number(meta?.page ?? filters?.page ?? 1),
      limit: Number(meta?.limit ?? filters?.limit ?? 100),
      options: (meta?.options as Record<string, string[]> | undefined) ?? {},
    };
  },

  async bulkPatchCrm(
    updates: Array<{
      lead_id: number;
      status?: string;
      notes?: string;
      last_contacted?: string;
      next_follow_up?: string;
      assigned_to?: string;
      best_contact_method?: string;
    }>
  ): Promise<{ updated: number; missing_lead_ids: number[] }> {
    const { data } = await apiFetch<{ updated: number; missing_lead_ids: number[] }>(
      "/crm/bulk",
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ updates }),
      }
    );
    return data;
  },

  async exportCrm(filters?: {
    statuses?: string[];
    priorities?: string[];
    categories?: string[];
    cities?: string[];
    assignees?: string[];
    search?: string;
    sort_by?: "final_score" | "score" | "extracted_at";
    sort_dir?: "asc" | "desc";
  }): Promise<ExportResult> {
    const { data } = await apiFetch<ExportResult>("/crm/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(filters ?? {}),
    });
    return data;
  },

  async getMapPins(filters?: {
    min_score?: number;
    priority?: string[];
    category?: string;
    city?: string;
  }): Promise<MapFeatureCollection> {
    const qs = new URLSearchParams();
    if (filters?.min_score) qs.set("min_score", String(filters.min_score));
    filters?.priority?.forEach((p) => qs.append("priority", p));
    if (filters?.category) qs.set("category", filters.category);
    if (filters?.city) qs.set("city", filters.city);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    const { data } = await apiFetch<MapFeatureCollection>(`/map/pins${suffix}`);
    return data;
  },

  async searchLeads(input: {
    query: string;
    mode: "hybrid" | "semantic" | "keyword";
    top_k?: number;
    filters?: Record<string, unknown>;
  }): Promise<SearchResult[]> {
    const { data } = await apiFetch<SearchResult[]>("/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return data;
  },

  async createChatSession(): Promise<{ session_id: string; workspace_id: string }> {
    const { data } = await apiFetch<{ session_id: string; workspace_id: string }>(
      "/chat/sessions",
      { method: "POST" }
    );
    return data;
  },

  async streamChatMessage(
    sessionId: string,
    message: string,
    handlers: {
      onToken: (chunk: string) => void;
      onCitations: (citations: {
        lead_ids: number[];
        sources: Array<Record<string, unknown>>;
        mode: string;
        grounded: boolean;
      }) => void;
      onDone?: () => void;
    }
  ): Promise<void> {
    await consumeSseStream(
      buildApiEndpoint(`/chat/sessions/${sessionId}/messages`),
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message }),
      },
      (eventName, rawData) => {
        if (!rawData) return;
        const parsed = JSON.parse(rawData) as Record<string, unknown>;
        if (eventName === "token" && typeof parsed.text === "string") {
          handlers.onToken(parsed.text);
        } else if (eventName === "citations") {
          handlers.onCitations(
            parsed as {
              lead_ids: number[];
              sources: Array<Record<string, unknown>>;
              mode: string;
              grounded: boolean;
            }
          );
        } else if (eventName === "done") {
          handlers.onDone?.();
        }
      }
    );
  },

  async getBillingSummary(): Promise<BillingSummary> {
    const { data } = await apiFetch<BillingSummary>("/billing/summary");
    return data;
  },

  async createCheckout(plan_tier: "starter" | "pro" | "agency"): Promise<{ checkout_url: string }> {
    const { data } = await apiFetch<{ checkout_url: string }>("/billing/checkout", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_tier }),
    });
    return data;
  },

  async buyCredits() {
    const { data } = await apiFetch<{ checkout_url: string }>("/billing/credits", { method: "POST" });
    return data;
  },

  async setInferenceConsent(origin: string | null) {
    await apiFetch("/billing/consent", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ origin }) });
  },

  async createBillingPortal(): Promise<{ portal_url: string }> {
    const { data } = await apiFetch<{ portal_url: string }>("/billing/portal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    return data;
  },

  async listApiKeys(): Promise<ApiKeyRecord[]> {
    const { data } = await apiFetch<ApiKeyRecord[]>("/api-keys");
    return data;
  },

  async createApiKey(name: string): Promise<ApiKeyRecord> {
    const { data } = await apiFetch<ApiKeyRecord>("/api-keys", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    return data;
  },

  async revokeApiKey(keyId: string): Promise<void> {
    await apiFetch(`/api-keys/${keyId}`, { method: "DELETE" });
  },

  async listWorkspaceMembers(): Promise<WorkspaceMember[]> {
    const { data } = await apiFetch<WorkspaceMember[]>("/workspaces/members");
    return data;
  },

  async inviteWorkspaceMember(input: {
    email: string;
    full_name?: string;
    role: "admin" | "member";
  }): Promise<WorkspaceMember> {
    const { data } = await apiFetch<WorkspaceMember>("/workspaces/invites", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
    return data;
  },
};

async function consumeSseStream(
  url: string,
  init: RequestInit,
  onEvent: (eventName: string, data: string) => void
): Promise<void> {
  const baseUrl = getDirectApiBaseUrl();
  const response = await fetch(url, {
    ...init,
    credentials: baseUrl ? "omit" : "include",
    cache: "no-store",
  });
  if (!response.ok || !response.body) {
    throw new ApiClientError(response.status, `Stream request failed (${response.status})`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let separatorIdx = buffer.indexOf("\n\n");
    while (separatorIdx !== -1) {
      const frame = buffer.slice(0, separatorIdx);
      buffer = buffer.slice(separatorIdx + 2);
      separatorIdx = buffer.indexOf("\n\n");

      let eventName = "message";
      const dataLines: string[] = [];
      for (const line of frame.split(/\r?\n/)) {
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim());
        }
      }
      if (dataLines.length > 0) {
        onEvent(eventName, dataLines.join("\n"));
      }
    }
  }
}
