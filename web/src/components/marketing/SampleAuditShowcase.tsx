"use client";

import { useState } from "react";
import Link from "next/link";
import { ArrowUpRight, CheckCircle2, Eye, Globe2, Mail, ShieldAlert, TrendingUp } from "lucide-react";
import { SAMPLE_AUDITS } from "@/lib/sample-audits";
import { HealthBadge, PriorityBadge, ScorePill } from "@/components/ui/badges";

type ShowcaseTab = "score" | "opportunities" | "seo" | "outreach";

export function SampleAuditShowcase() {
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [tab, setTab] = useState<ShowcaseTab>("score");
  const audit = SAMPLE_AUDITS[selectedIdx];

  return (
    <div id="showcase" className="rounded-2xl border border-slate-200 bg-white shadow-xl shadow-slate-200/60">
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-200 bg-slate-50/70 px-6 py-4">
        <div className="flex flex-wrap items-center gap-2">
          {SAMPLE_AUDITS.map((item, idx) => (
            <button
              key={item.slug}
              type="button"
              onClick={() => setSelectedIdx(idx)}
              className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                selectedIdx === idx
                  ? "bg-slate-900 text-white shadow-sm"
                  : "border border-slate-200 bg-white text-slate-600 hover:text-slate-900"
              }`}
            >
              {item.businessName} · {item.location}
            </button>
          ))}
        </div>
        <Link
          href={`/audit-sample/${audit.slug}`}
          className="inline-flex items-center gap-1 text-xs font-semibold text-blue-600 hover:text-blue-700"
        >
          Open full sample report <ArrowUpRight className="h-3.5 w-3.5" />
        </Link>
      </div>

      <div className="grid gap-0 lg:grid-cols-12">
        <div className="border-b border-slate-200 p-6 lg:col-span-4 lg:border-b-0 lg:border-r">
          <div className="flex items-start justify-between gap-3">
            <div>
              <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
                {audit.category} · {audit.location}
              </p>
              <h3 className="mt-1 text-lg font-bold text-slate-900">{audit.businessName}</h3>
              <p className="mt-0.5 truncate text-xs text-slate-500">{audit.websiteUrl}</p>
            </div>
            <PriorityBadge priority={audit.priority} />
          </div>

          <div className="mt-6 grid grid-cols-3 gap-2.5">
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-3">
              <p className="text-[11px] font-medium text-slate-500">Lead Score</p>
              <p className="font-mono-num mt-1 text-xl font-bold text-slate-900">{audit.finalScore}</p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-3">
              <p className="text-[11px] font-medium text-slate-500">SEO</p>
              <p className="font-mono-num mt-1 text-xl font-bold text-slate-900">{audit.seoScore}</p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-3">
              <p className="text-[11px] font-medium text-slate-500">Visual</p>
              <p className="font-mono-num mt-1 text-xl font-bold text-slate-900">{audit.visualScore}</p>
            </div>
          </div>

          <div className="mt-5 space-y-2.5 rounded-xl border border-emerald-200 bg-emerald-50/70 p-4 text-xs">
            <p className="font-semibold text-emerald-900">Estimated Deal Potential</p>
            <p className="font-bold text-emerald-800">{audit.estimatedDealValue}</p>
            <p className="text-emerald-700">Platform: {audit.platform}</p>
          </div>
        </div>

        <div className="p-6 lg:col-span-8">
          <div className="flex flex-wrap gap-2 border-b border-slate-200 pb-3">
            {(
              [
                { id: "score", label: "Score Drivers", icon: TrendingUp },
                { id: "opportunities", label: "Opportunities", icon: ShieldAlert },
                { id: "seo", label: "Technical SEO & Visual", icon: Globe2 },
                { id: "outreach", label: "Verified Contact & Pitch", icon: Mail },
              ] as const
            ).map((item) => {
              const Icon = item.icon;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setTab(item.id)}
                  className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold transition ${
                    tab === item.id
                      ? "bg-blue-600 text-white"
                      : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {item.label}
                </button>
              );
            })}
          </div>

          {tab === "score" && (
            <div className="mt-5 space-y-4">
              {audit.dimensions.map((dim) => (
                <div key={dim.name} className="space-y-1.5">
                  <div className="flex items-center justify-between text-sm">
                    <span className="font-semibold text-slate-800">{dim.name}</span>
                    <ScorePill score={dim.score} />
                  </div>
                  <div className="h-2 overflow-hidden rounded-full bg-slate-100">
                    <div
                      className="h-full rounded-full bg-slate-900"
                      style={{ width: `${dim.score}%` }}
                    />
                  </div>
                  <p className="text-xs text-slate-600">{dim.reason}</p>
                </div>
              ))}
            </div>
          )}

          {tab === "opportunities" && (
            <div className="mt-5 space-y-4">
              {audit.opportunities.map((opp) => (
                <div key={opp.label} className="rounded-xl border border-slate-200 p-4">
                  <div className="flex items-center justify-between gap-2">
                    <h4 className="text-sm font-bold text-slate-900">{opp.label}</h4>
                    <ScorePill score={opp.score} />
                  </div>
                  <p className="mt-1.5 text-xs text-slate-600">{opp.impact}</p>
                  <div className="mt-3 flex flex-wrap gap-1.5">
                    {opp.services.map((svc) => (
                      <span
                        key={svc}
                        className="rounded-md bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700"
                      >
                        {svc}
                      </span>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}

          {tab === "seo" && (
            <div className="mt-5 space-y-4">
              <div className="flex flex-wrap items-center gap-3 text-xs">
                <span className="font-semibold text-slate-600">SEO Health:</span>
                <HealthBadge label={audit.seoHealth} />
                <span className="font-semibold text-slate-600">Visual Health:</span>
                <HealthBadge label={audit.visualHealth} />
              </div>
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50 p-4">
                <p className="flex items-center gap-1.5 text-xs font-semibold text-slate-700">
                  <Eye className="h-3.5 w-3.5" /> Deterministic Visual Audit Findings
                </p>
                <ul className="space-y-1 text-xs text-slate-600">
                  {audit.visualFindings.map((finding) => (
                    <li key={finding} className="flex items-start gap-2">
                      <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      <span>{finding}</span>
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          {tab === "outreach" && (
            <div className="mt-5 space-y-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="rounded-xl border border-slate-200 p-3.5">
                  <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                    Verified Email ({audit.contact.emailSource} ·{" "}
                    {Math.round(audit.contact.emailConfidence * 100)}%)
                  </p>
                  <p className="mt-1 truncate text-sm font-semibold text-slate-900">
                    {audit.contact.email}
                  </p>
                </div>
                <div className="rounded-xl border border-slate-200 p-3.5">
                  <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                    Phone ({audit.contact.phoneSource} ·{" "}
                    {Math.round(audit.contact.phoneConfidence * 100)}%)
                  </p>
                  <p className="mt-1 text-sm font-semibold text-slate-900">{audit.contact.phone}</p>
                </div>
              </div>
              <div className="rounded-xl border border-blue-200 bg-blue-50/70 p-4">
                <p className="text-xs font-bold text-blue-900">Recommended Outreach Angle</p>
                <p className="mt-1 text-xs leading-relaxed text-blue-800">{audit.outreachAngle}</p>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
