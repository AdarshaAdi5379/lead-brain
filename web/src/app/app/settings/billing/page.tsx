"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { CreditCard, KeyRound, Trash2, UserPlus } from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import type { ApiKeyRecord, BillingSummary, WorkspaceMember } from "@/lib/types";

export default function BillingSettingsPage() {
  const [summary, setSummary] = useState<BillingSummary | null>(null);
  const [keys, setKeys] = useState<ApiKeyRecord[]>([]);
  const [members, setMembers] = useState<WorkspaceMember[]>([]);
  const [keyName, setKeyName] = useState("");
  const [newToken, setNewToken] = useState<string | null>(null);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteName, setInviteName] = useState("");
  const [inviteRole, setInviteRole] = useState<"member" | "admin">("member");
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    const [b, k, m] = await Promise.all([
      apiClient.getBillingSummary(),
      apiClient.listApiKeys(),
      apiClient.listWorkspaceMembers(),
    ]);
    setSummary(b);
    setKeys(k);
    setMembers(m);
  }, []);

  useEffect(() => {
    void loadAll().catch(() => setError("Unable to load billing. Refresh to retry."));
    if (new URLSearchParams(window.location.search).get("checkout") === "complete") {
      setNotice("Checkout returned. Credits appear after payment verification. Refresh in a minute.");
    }
  }, [loadAll]);

  async function handlePlanSwitch(plan: "starter" | "pro" | "agency" | "credits") {
    setError(null);
    try {
      const res = plan === "credits" ? await apiClient.buyCredits() : await apiClient.createCheckout(plan);
      if (summary?.managed) return window.location.assign(res.checkout_url);
      setNotice(`Checkout session ready for ${plan}: ${res.checkout_url}`);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to start checkout.");
    }
  }

  async function handlePortal() {
    setError(null);
    try {
      const res = await apiClient.createBillingPortal();
      if (summary?.managed) return window.location.assign(res.portal_url);
      setNotice("Portal link: " + res.portal_url);
    } catch {
      setError("Unable to open billing portal.");
    }
  }

  async function handleCreateKey(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!keyName.trim()) return;
    setError(null);
    try {
      const created = await apiClient.createApiKey(keyName.trim());
      setKeyName("");
      setNewToken(created.token || null);
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to create API key.");
    }
  }

  async function handleRevokeKey(id: string) {
    setError(null);
    try {
      await apiClient.revokeApiKey(id);
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to revoke API key.");
    }
  }

  async function handleInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    try {
      await apiClient.inviteWorkspaceMember({
        email: inviteEmail,
        full_name: inviteName || undefined,
        role: inviteRole,
      });
      setInviteEmail("");
      setInviteName("");
      setNotice("Workspace member added.");
      await loadAll();
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to invite member.");
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-extrabold tracking-tight text-slate-900">
          Billing, Credits &amp; Workspace Team
        </h1>
        <p className="mt-1 text-sm text-slate-600">
          Manage your monthly credit balance, invoices, API keys, and team access.
        </p>
      </div>

      {notice && (
        <p className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-900">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-700">
          {error}
        </p>
      )}

      <section className="rounded-2xl border border-slate-200 bg-white p-6">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
              Current Subscription &amp; Credits
            </p>
            <div className="mt-1 flex items-baseline gap-3">
              <span className="text-2xl font-extrabold capitalize text-slate-900">
                {summary?.plan_tier || "free"} Plan
              </span>
              <span className="font-mono-num text-lg font-bold text-emerald-700">
                {summary?.credit_balance ?? 0} credits available
              </span>
            </div>
            {summary?.chat_usage && (
              <p className="mt-1.5 text-xs text-slate-600">
                Monthly AI Chat Quota:{" "}
                <strong className="font-mono-num">
                  {summary.chat_usage.used}/{summary.chat_usage.limit}
                </strong>{" "}
                ({summary.chat_usage.remaining} remaining)
                {summary.quotas && (
                  <span className="ml-3 text-slate-500">
                    · Max {summary.quotas.max_pages_per_site} pages/site · LLM cap $
                    {summary.quotas.max_job_llm_cost_usd.toFixed(2)}/job
                  </span>
                )}
              </p>
            )}
          </div>
          {summary && (!summary.managed || summary.managed.can_manage) && <div className="flex flex-wrap gap-2">
            {summary.managed && (
              <button type="button" onClick={() => void handlePlanSwitch("credits")}>
                Buy {summary.managed.pack} credits
              </button>
            )}
            {(!summary.managed || summary.plan_tier === "free") && (["starter", "pro", "agency"] as const).map((tier) => (
              <button
                key={tier}
                type="button"
                onClick={() => void handlePlanSwitch(tier)}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold capitalize text-slate-700 hover:bg-slate-50"
              >
                Upgrade to {tier} {summary.managed && " · " + summary.managed.plans[tier] + " credits/month"}
              </button>
            ))}
            <button
              type="button"
              disabled={summary.managed && !summary.managed.has_customer}
              onClick={() => void handlePortal()}
              className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800"
            >
              <CreditCard className="h-3.5 w-3.5" /> Invoices &amp; Portal
            </button>
          </div>}
        </div>
        {summary?.managed && (
          <div className="mt-4 space-y-2 text-sm">
            <p>Stripe test mode · {summary.subscription?.status ?? "Free plan"} ·
              {summary.managed.limits.active_jobs} active jobs · {summary.managed.limits.batch} items per job</p>
            <p>Monthly inference requests including attempts and probes · {summary.managed.requests}/{summary.managed.limits.requests}</p>
            {summary.managed.origin && summary.managed.can_manage && (
              <div>
                <p>Optional AI sends chat prompts, selected lead data and crawled text to {summary.managed.origin}. Revoking stops new requests.</p>
                <button className="mt-2 rounded border p-2" onClick={async () => {
                  const m = summary.managed!;
                  try {
                    await apiClient.setInferenceConsent(m.consent_origin === m.origin ? null : m.origin);
                    await loadAll();
                  } catch { setError("Consent update failed. Refresh to check the current setting."); }
                }}>{summary.managed.consent_origin === summary.managed.origin ? "Revoke AI consent" : "Allow workspace AI"}</button>
              </div>
            )}
          </div>
        )}

        <h2 className="mt-6 text-sm font-bold text-slate-900">Recent Credit Ledger</h2>
        <div className="mt-3 overflow-x-auto rounded-xl border border-slate-200">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
              <tr>
                <th className="px-4 py-2">Reason</th>
                <th className="px-4 py-2">Delta</th>
                <th className="px-4 py-2">Balance After</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {(summary?.recent_ledger || []).map((entry) => (
                <tr key={entry.id}>
                  <td className="px-4 py-2 font-medium text-slate-800">{entry.reason}</td>
                  <td
                    className={`font-mono-num px-4 py-2 font-bold ${
                      entry.delta >= 0 ? "text-emerald-700" : "text-rose-700"
                    }`}
                  >
                    {entry.delta >= 0 ? `+${entry.delta}` : entry.delta}
                  </td>
                  <td className="font-mono-num px-4 py-2">{entry.balance_after}</td>
                </tr>
              ))}
              {(!summary?.recent_ledger || summary.recent_ledger.length === 0) && (
                <tr>
                  <td colSpan={3} className="px-4 py-4 text-center text-slate-500">
                    No credit transactions recorded yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="rounded-2xl border border-slate-200 bg-white p-6">
          <h2 className="flex items-center gap-2 text-base font-bold text-slate-900">
            <UserPlus className="h-4 w-4 text-blue-600" /> Team Members ({members.length})
          </h2>
          {summary?.managed?.owner && <p className="mt-2 text-sm">Add access by verified email. Share the signup URL separately.</p>}
          {(!summary?.managed || summary.managed.owner) && <form onSubmit={handleInvite} className="mt-4 grid gap-2 sm:grid-cols-12">
            <input
              type="email"
              required
              value={inviteEmail}
              onChange={(e) => setInviteEmail(e.target.value)}
              placeholder="teammate@agency.com"
              className="rounded-lg border border-slate-300 px-3 py-1.5 text-xs outline-none focus:border-blue-600 sm:col-span-6"
            />
            <select
              value={inviteRole}
              onChange={(e) => setInviteRole(e.target.value as "member" | "admin")}
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs sm:col-span-3"
            >
              <option value="member">Member</option>
              <option value="admin">Admin</option>
            </select>
            <button
              type="submit"
              className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white sm:col-span-3"
            >
              Add member
            </button>
          </form>}

          <ul className="mt-4 divide-y divide-slate-100 text-xs">
            {members.map((m) => (
              <li key={m.user_id} className="flex items-center justify-between py-2.5">
                <span className="font-medium text-slate-800">{m.email}</span>
                <span className="rounded bg-slate-100 px-2 py-0.5 font-semibold capitalize text-slate-700">
                  {m.role}
                </span>
              </li>
            ))}
          </ul>
        </section>

        <section className="rounded-2xl border border-slate-200 bg-white p-6">
          <h2 className="flex items-center gap-2 text-base font-bold text-slate-900">
            <KeyRound className="h-4 w-4 text-slate-700" /> Workspace API Keys
          </h2>
          {(!summary?.managed || summary.managed.can_manage) && <form onSubmit={handleCreateKey} className="mt-4 flex gap-2">
            <input
              type="text"
              required
              value={keyName}
              onChange={(e) => setKeyName(e.target.value)}
              placeholder="Key name (e.g. n8n automation)"
              className="flex-1 rounded-lg border border-slate-300 px-3 py-1.5 text-xs outline-none focus:border-blue-600"
            />
            <button
              type="submit"
              className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white"
            >
              Create Key
            </button>
          </form>}

          {newToken && (
            <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
              <p className="font-bold">Copy your API key now (shown once):</p>
              <code className="font-mono-num mt-1 block break-all">{newToken}</code>
            </div>
          )}

          <ul className="mt-4 divide-y divide-slate-100 text-xs">
            {keys.map((k) => (
              <li key={k.id} className="flex items-center justify-between py-2.5">
                <div>
                  <p className="font-semibold text-slate-800">{k.name}</p>
                  <p className="font-mono-num text-[11px] text-slate-500">{k.key_prefix}...</p>
                </div>
                {!k.revoked_at && (!summary?.managed || summary.managed.can_manage) ? (
                  <button
                    type="button"
                    onClick={() => void handleRevokeKey(k.id)}
                    className="inline-flex items-center gap-1 rounded px-2 py-1 text-rose-600 hover:bg-rose-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" /> Revoke
                  </button>
                ) : (
                  <span className="text-slate-400">{k.revoked_at ? "Revoked" : "Active"}</span>
                )}
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}
