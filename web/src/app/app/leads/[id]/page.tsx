"use client";

import { use, useEffect, useState } from "react";
import Link from "next/link";
import { ArrowLeft, CheckCircle2, Copy, ExternalLink, Mail, MapPin, Phone } from "lucide-react";
import { apiClient, ApiClientError, resolveMediaSrc } from "@/lib/api-client";
import { formatLocation, formatWebsiteStatus } from "@/lib/format";
import type { LeadDetail, ScoreDetail } from "@/lib/types";
import { HealthBadge, PriorityBadge, ScorePill } from "@/components/ui/badges";

const SCORE_DIMENSION_FIELDS: Array<[string, keyof ScoreDetail]> = [
  ["discovery_quality", "discovery_quality_score"],
  ["contactability", "contactability_score"],
  ["technical_health", "technical_health_score"],
  ["seo_health", "seo_health_score"],
  ["content_strength", "content_strength_score"],
  ["trust_professionalism", "trust_professionalism_score"],
  ["outreach_potential", "outreach_potential_score"],
  ["visual_presentation", "visual_presentation_score"],
];

function extractDimensionScores(score: ScoreDetail | null): Array<[string, number]> {
  if (!score) return [];
  if (score.dimension_scores && Object.keys(score.dimension_scores).length > 0) {
    return Object.entries(score.dimension_scores).map(([k, v]) => [k, Number(v ?? 0)]);
  }
  return SCORE_DIMENSION_FIELDS.filter(([, field]) => typeof score[field] === "number").map(
    ([label, field]) => [label, Number(score[field])]
  );
}

export default function LeadDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const [detail, setDetail] = useState<LeadDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notes, setNotes] = useState("");
  const [outreachSent, setOutreachSent] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let active = true;
    setDetail(null);
    setLoadError(null);
    if (!/^\d+$/.test(id) || Number(id) < 1) {
      setLoadError("Invalid lead ID.");
      return () => {
        active = false;
      };
    }
    apiClient
      .getLeadDetail(id)
      .then((data) => {
        if (!active) return;
        setDetail(data);
        setNotes(String(data.lead.notes || ""));
        setOutreachSent(Boolean(data.lead.outreach_sent));
      })
      .catch((err) => {
        if (!active) return;
        setLoadError(
          err instanceof ApiClientError && err.status === 404
            ? "Lead not found in this workspace."
            : err instanceof ApiClientError
            ? err.message
            : "Could not load lead details."
        );
      });
    return () => {
      active = false;
    };
  }, [id]);

  async function handleSaveOutreach() {
    if (!detail) return;
    setSaving(true);
    setSavedNotice(null);
    setSaveError(null);
    try {
      await apiClient.patchLead(detail.lead.id, {
        outreach_sent: outreachSent,
        notes,
      });
      setSavedNotice("Saved.");
    } catch (err) {
      setSaveError(err instanceof ApiClientError ? err.message : "Could not save outreach notes.");
    } finally {
      setSaving(false);
    }
  }

  async function handleCopyOutreach() {
    if (!detail?.outreach_context) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(detail.outreach_context, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setSaveError("Could not copy outreach brief to clipboard.");
    }
  }

  if (loadError) {
    return (
      <div className="space-y-4">
        <Link
          href="/app/leads"
          className="inline-flex items-center gap-1.5 text-sm font-medium text-slate-600 hover:text-slate-900"
        >
          <ArrowLeft className="h-4 w-4" /> Back to Leads
        </Link>
        <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 p-6 text-sm text-rose-800">
          {loadError}
        </div>
      </div>
    );
  }

  if (!detail) {
    return <div className="p-8 text-sm text-slate-500">Loading lead…</div>;
  }

  const lead = detail.lead;
  const finalScore = detail.score?.final_score ?? Number(lead.score ?? 0);
  const priority = detail.score?.priority_label || String(lead.priority || "Low");
  const locationText = formatLocation({
    city: lead.city as string | null,
    state: lead.state as string | null,
    country: lead.country as string | null,
  });
  const assessment = [...(detail.observations || [])]
    .reverse()
    .find((row) => row.field === "website_assessment");
  const dimensionEntries = extractDimensionScores(detail.score);
  const socialLinks = (
    [
      ["Instagram", lead.instagram_url],
      ["Facebook", lead.facebook_url],
      ["LinkedIn", lead.linkedin_url],
      ["Contact Form", lead.contact_form_url],
      ["Google Maps", lead.google_maps_url],
    ] as const
  ).filter(([, url]) => Boolean(url));

  const primaryOpportunity =
    assessment?.value ||
    detail.opportunities[0]?.label ||
    detail.score?.recommended_outreach_angle ||
    (lead.website_url ? "Website review available below" : formatWebsiteStatus(lead).label);

  return (
    <div className="space-y-5">
      <Link
        href="/app/leads"
        className="inline-flex items-center gap-1.5 text-sm font-medium text-slate-600 hover:text-slate-900"
      >
        <ArrowLeft className="h-4 w-4" /> Back to Leads
      </Link>

      <section className="rounded-2xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 space-y-1">
            {lead.category && (
              <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
                {String(lead.category).replaceAll("_", " ")}
              </p>
            )}
            <h1 className="text-2xl font-extrabold text-slate-900">
              {String(lead.business_name || lead.website_url || `Lead #${lead.id}`)}
            </h1>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 pt-1 text-sm text-slate-600">
              {(lead.address || locationText) && (
                <span className="inline-flex items-center gap-1">
                  <MapPin className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                  {[lead.address, locationText].filter(Boolean).join(", ")}
                </span>
              )}
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            <PriorityBadge priority={priority} />
            {lead.status && (
              <span className="rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 text-xs font-semibold text-slate-700">
                {String(lead.status)}
              </span>
            )}
          </div>
        </div>

        <div className="mt-5 grid gap-4 md:grid-cols-3">
          <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 text-xs">
            <p className="font-semibold uppercase tracking-wider text-slate-500">Website Status</p>
            {lead.website_url ? (
              <a
                href={String(lead.website_url)}
                target="_blank"
                rel="noreferrer"
                className="mt-1.5 inline-flex items-center gap-1 text-sm font-bold text-blue-700 hover:underline"
              >
                {formatWebsiteStatus(lead).label} <ExternalLink className="h-3.5 w-3.5" />
              </a>
            ) : (
              <p className="mt-1.5 text-sm font-bold text-emerald-700">
                {formatWebsiteStatus(lead).label}
              </p>
            )}
            {assessment?.observed_at && (
              <p className="mt-1 text-slate-500">Checked {assessment.observed_at.slice(0, 10)}</p>
            )}
          </div>

          <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 text-xs">
            <p className="font-semibold uppercase tracking-wider text-slate-500">Contacts</p>
            <div className="mt-1.5 space-y-1.5 text-sm">
              {lead.phone && (
                <a
                  href={`tel:${String(lead.phone)}`}
                  className="flex items-center gap-1.5 font-mono-num font-semibold text-slate-900 hover:text-blue-700"
                >
                  <Phone className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                  {String(lead.phone)}
                </a>
              )}
              {lead.email && (
                <a
                  href={`mailto:${String(lead.email)}`}
                  className="flex items-center gap-1.5 truncate font-medium text-slate-800 hover:text-blue-700"
                >
                  <Mail className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                  <span className="truncate">{String(lead.email)}</span>
                </a>
              )}
              {socialLinks.length > 0 && (
                <div className="flex flex-wrap gap-2 pt-0.5 text-xs">
                  {socialLinks.map(([label, url]) => (
                    <a
                      key={label}
                      href={String(url)}
                      target="_blank"
                      rel="noreferrer"
                      className="font-semibold text-blue-700 hover:underline"
                    >
                      {label}
                    </a>
                  ))}
                </div>
              )}
              {!lead.phone && !lead.email && socialLinks.length === 0 && (
                <p className="text-xs text-slate-500">No contacts recorded.</p>
              )}
            </div>
          </div>

          <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 text-xs">
            <p className="font-semibold uppercase tracking-wider text-slate-500">Opportunity</p>
            <p className="mt-1.5 text-sm font-semibold text-slate-900">{primaryOpportunity}</p>
            {detail.score?.recommended_outreach_angle &&
              detail.score.recommended_outreach_angle !== primaryOpportunity && (
                <p className="mt-1 text-slate-600">{detail.score.recommended_outreach_angle}</p>
              )}
          </div>
        </div>

        <div className="mt-5 rounded-xl border border-slate-200 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-bold text-slate-900">Outreach Actions</h2>
            <button
              type="button"
              onClick={() => void handleCopyOutreach()}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              {copied ? <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? "Copied Brief" : "Copy Outreach Brief"}
            </button>
          </div>
          <div className="mt-3 space-y-3">
            <label className="flex items-center gap-2 text-xs font-medium text-slate-700">
              <input
                type="checkbox"
                checked={outreachSent}
                onChange={(e) => setOutreachSent(e.target.checked)}
              />
              Outreach sent
            </label>
            <textarea
              rows={3}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="Call notes, next step, follow-up date..."
              className="w-full rounded-lg border border-slate-300 p-2.5 text-xs outline-none focus:border-blue-600"
            />
            <div className="flex items-center gap-3">
              <button
                type="button"
                disabled={saving}
                onClick={() => void handleSaveOutreach()}
                className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
              >
                {saving ? "Saving..." : "Save Notes"}
              </button>
              {savedNotice && <span className="text-xs text-emerald-700">{savedNotice}</span>}
              {saveError && <span role="alert" className="text-xs text-rose-700">{saveError}</span>}
            </div>
          </div>
        </div>
      </section>

      <div className="space-y-3">
        <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
          <summary className="cursor-pointer text-sm font-bold text-slate-900">
            Verification Evidence ({detail.observations?.length ?? 0} observation(s))
          </summary>
          <div className="mt-4 space-y-3 text-xs">
            {detail.resolved_evidence && Object.keys(detail.resolved_evidence).length > 0 && (
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {Object.entries(detail.resolved_evidence)
                  .filter(([, ev]) => Boolean(ev?.value))
                  .map(([field, ev]) => (
                    <div key={field} className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                      <p className="text-[11px] font-semibold uppercase text-slate-500">
                        {field.replaceAll("_", " ")} · {ev.status || "observed"}
                      </p>
                      <p className="mt-0.5 break-words font-medium text-slate-800">{ev.value}</p>
                      {ev.candidates?.[0]?.method && (
                        <p className="mt-0.5 text-[11px] text-slate-500">via {ev.candidates[0].method}</p>
                      )}
                    </div>
                  ))}
              </div>
            )}
            {(detail.observations?.length ?? 0) > 0 ? (
              <div className="space-y-1.5">
                {detail.observations!.map((obs, idx) => (
                  <div key={idx} className="rounded-lg border border-slate-100 p-2.5">
                    <p className="font-semibold text-slate-800">
                      {obs.field} · <span className="font-normal text-slate-600">{obs.value}</span>
                    </p>
                    <p className="mt-0.5 truncate text-[11px] text-slate-500">
                      {[obs.method, obs.source_url, obs.observed_at?.slice(0, 10)].filter(Boolean).join(" · ")}
                    </p>
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-slate-500">No verification observations stored.</p>
            )}
          </div>
        </details>

        {detail.opportunities.length > 0 && (
          <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
            <summary className="cursor-pointer text-sm font-bold text-slate-900">
              Opportunities &amp; Recommended Services ({detail.opportunities.length})
            </summary>
            <div className="mt-4 space-y-3">
              {detail.opportunities.map((opp) => (
                <div key={opp.category} className="rounded-xl border border-slate-200 p-3.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-semibold uppercase text-slate-500">
                        {opp.severity} severity · {opp.implementation_effort} effort
                      </span>
                      <h3 className="text-sm font-bold text-slate-900">{opp.label}</h3>
                    </div>
                    <ScorePill score={opp.score} />
                  </div>
                  <p className="mt-1.5 text-slate-700">{opp.business_impact}</p>
                  {opp.recommended_services.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {opp.recommended_services.map((svc) => (
                        <span
                          key={svc}
                          className="rounded-md bg-blue-50 px-2 py-0.5 font-medium text-blue-700"
                        >
                          {svc}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </details>
        )}

        <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
          <summary className="cursor-pointer text-sm font-bold text-slate-900">
            Scoring Breakdown ({finalScore}/100)
          </summary>
          <div className="mt-4 grid gap-6 lg:grid-cols-2">
            <div className="space-y-3">
              {dimensionEntries.map(([dim, val]) => (
                <div key={dim} className="space-y-1">
                  <div className="flex justify-between text-xs font-semibold">
                    <span className="capitalize text-slate-700">{dim.replaceAll("_", " ")}</span>
                    <span className="font-mono-num">{val}</span>
                  </div>
                  <div className="h-2 overflow-hidden rounded-full bg-slate-100">
                    <div
                      className="h-full rounded-full bg-slate-900"
                      style={{ width: `${Math.min(100, Math.max(0, Number(val)))}%` }}
                    />
                  </div>
                  {(detail.score?.dimension_reasons?.[dim] || []).map((reason) => (
                    <p key={reason} className="text-xs text-slate-500">
                      {reason}
                    </p>
                  ))}
                </div>
              ))}
              {dimensionEntries.length === 0 && (
                <p className="text-xs text-slate-500">No dimension scores recorded.</p>
              )}
            </div>

            <div className="space-y-3 text-xs">
              {(detail.score?.top_positive_reasons?.length ?? 0) > 0 && (
                <div className="rounded-xl border border-emerald-200 bg-emerald-50/70 p-3.5">
                  <h3 className="font-bold uppercase text-emerald-900">Positive Signals</h3>
                  <ul className="mt-1.5 space-y-1 text-emerald-800">
                    {detail.score!.top_positive_reasons!.map((r) => (
                      <li key={r}>• {r}</li>
                    ))}
                  </ul>
                </div>
              )}
              {(detail.score?.top_negative_reasons?.length ?? 0) > 0 && (
                <div className="rounded-xl border border-amber-200 bg-amber-50/70 p-3.5">
                  <h3 className="font-bold uppercase text-amber-900">Gaps &amp; Pain Points</h3>
                  <ul className="mt-1.5 space-y-1 text-amber-800">
                    {detail.score!.top_negative_reasons!.map((r) => (
                      <li key={r}>• {r}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          </div>
        </details>

        {(detail.seo || detail.detections.length > 0) && (
          <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
            <summary className="cursor-pointer text-sm font-bold text-slate-900">
              Technical Diagnostics &amp; Stack
              {detail.seo?.site_score != null ? ` (SEO ${detail.seo.site_score}/100)` : ""}
            </summary>
            <div className="mt-4 space-y-4 text-xs">
              {detail.detections.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {detail.detections.map((d) => (
                    <span
                      key={`${d.category}-${d.technology_name}`}
                      className="rounded-md border border-slate-200 bg-slate-50 px-2.5 py-1 font-medium text-slate-700"
                    >
                      {d.technology_name} ({d.confidence}%)
                    </span>
                  ))}
                </div>
              )}
              {detail.seo && (
                <>
                  <div className="flex flex-wrap items-center gap-3">
                    <span>
                      Site SEO Score: <strong className="font-mono-num">{detail.seo.site_score}/100</strong>
                    </span>
                    <HealthBadge label={detail.seo.overall_health} />
                  </div>
                  {(detail.seo.severity_summary?.length ?? 0) > 0 && (
                    <div className="space-y-1.5 rounded-xl border border-amber-200 bg-amber-50/70 p-3.5">
                      {detail.seo.severity_summary!.map((item) => (
                        <div key={item.code} className="text-amber-900">
                          <span className="font-semibold capitalize">{item.severity}:</span> {item.reason}
                          {item.fix && <span className="text-amber-800"> — {item.fix}</span>}
                        </div>
                      ))}
                    </div>
                  )}
                  {(detail.seo.pages?.length ?? 0) > 0 && (
                    <div className="overflow-x-auto rounded-xl border border-slate-200">
                      <table className="w-full text-left text-xs">
                        <thead className="border-b border-slate-200 bg-slate-50 text-slate-600">
                          <tr>
                            <th className="px-3 py-2">Page</th>
                            <th className="px-3 py-2">Title</th>
                            <th className="px-3 py-2">Words / Alt</th>
                            <th className="px-3 py-2">Score</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                          {detail.seo.pages!.map((page, i) => (
                            <tr key={`${page.url}-${i}`}>
                              <td className="font-mono-num px-3 py-2">{page.url}</td>
                              <td className="px-3 py-2">{page.title || (page.title_present ? "Present" : "Missing")}</td>
                              <td className="font-mono-num px-3 py-2">
                                {page.word_count ?? "—"}w · {page.images_missing_alt_count ?? page.images_missing_alt ?? 0} alt
                              </td>
                              <td className="px-3 py-2">
                                <ScorePill score={page.score ?? page.seo_score} />
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </>
              )}
            </div>
          </details>
        )}

        {detail.visual && (
          <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
            <summary className="cursor-pointer text-sm font-bold text-slate-900">
              Visual Audit &amp; Screenshots ({detail.visual.visual_score}/100)
            </summary>
            <div className="mt-4 space-y-4 text-xs">
              <div className="flex flex-wrap items-center gap-3">
                <HealthBadge label={detail.visual.visual_health_label} />
                {detail.visual.summary && <span className="text-slate-600">{detail.visual.summary}</span>}
              </div>
              {(detail.visual.pages || []).map((page, idx) => {
                const desktopSrc = resolveMediaSrc(page.screenshot_url || page.screenshot_path);
                const mobileSrc = resolveMediaSrc(page.mobile_screenshot_url || page.mobile_screenshot_path);
                return (
                  <div key={`${page.url}-${idx}`} className="rounded-xl border border-slate-200 p-3.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono-num font-semibold text-slate-800">
                        {page.url} ({page.page_type})
                      </span>
                      <ScorePill score={page.visual_score} />
                    </div>
                    <div className="mt-3 grid gap-4 md:grid-cols-2">
                      <div className="rounded-lg border border-slate-200 bg-slate-50 p-2.5">
                        <p className="mb-1.5 text-[11px] font-semibold uppercase text-slate-500">Desktop</p>
                        {desktopSrc ? (
                          <img
                            src={desktopSrc}
                            alt={`Desktop screenshot of ${page.url}`}
                            className="max-h-72 w-full rounded border border-slate-200 object-cover object-top"
                          />
                        ) : (
                          <p className="text-slate-400">Not captured.</p>
                        )}
                      </div>
                      <div className="rounded-lg border border-slate-200 bg-slate-50 p-2.5">
                        <p className="mb-1.5 text-[11px] font-semibold uppercase text-slate-500">Mobile</p>
                        {mobileSrc ? (
                          <img
                            src={mobileSrc}
                            alt={`Mobile screenshot of ${page.url}`}
                            className="mx-auto max-h-72 rounded border border-slate-200 object-cover object-top"
                          />
                        ) : (
                          <p className="text-slate-400">Not captured.</p>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </details>
        )}

        <details className="rounded-2xl border border-slate-200 bg-white px-5 py-4">
          <summary className="cursor-pointer text-sm font-bold text-slate-900">
            Raw Outreach Brief (JSON)
          </summary>
          <pre className="mt-3 max-h-80 overflow-auto rounded-xl border border-slate-200 bg-slate-950 p-4 font-mono-num text-xs text-slate-100">
            {JSON.stringify(detail.outreach_context || {}, null, 2)}
          </pre>
        </details>
      </div>
    </div>
  );
}
