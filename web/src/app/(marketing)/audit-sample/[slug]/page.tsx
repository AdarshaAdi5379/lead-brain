import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { ArrowLeft, CheckCircle2, ExternalLink } from "lucide-react";
import { MarketingFooter, MarketingNav } from "@/components/marketing/MarketingNav";
import { HealthBadge, PriorityBadge, ScorePill } from "@/components/ui/badges";
import { SAMPLE_AUDITS, getSampleAudit } from "@/lib/sample-audits";

export function generateStaticParams() {
  return SAMPLE_AUDITS.map((item) => ({ slug: item.slug }));
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await params;
  const audit = getSampleAudit(slug);
  if (!audit) {
    return { title: "Sample Audit Not Found | Lead-Brain" };
  }
  return {
    title: `${audit.businessName} (${audit.location}) Website Audit | Lead-Brain`,
    description: `Full SEO (${audit.seoScore}/100), visual (${audit.visualScore}/100), and conversion audit for ${audit.businessName}.`,
  };
}

export default async function SampleAuditPage({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  const audit = getSampleAudit(slug);
  if (!audit) {
    notFound();
  }

  return (
    <div className="min-h-screen bg-[#f7f8fa] text-slate-900">
      <MarketingNav />

      <main className="mx-auto max-w-6xl px-4 py-12 sm:px-6 lg:px-8">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <Link
            href="/"
            className="inline-flex items-center gap-1.5 text-sm font-medium text-slate-600 hover:text-slate-900"
          >
            <ArrowLeft className="h-4 w-4" /> Back to Overview
          </Link>
          <div className="flex flex-wrap gap-2">
            {SAMPLE_AUDITS.map((item) => (
              <Link
                key={item.slug}
                href={`/audit-sample/${item.slug}`}
                className={`rounded-lg border px-3 py-1 text-xs font-medium ${
                  item.slug === audit.slug
                    ? "border-slate-900 bg-slate-900 text-white"
                    : "border-slate-200 bg-white text-slate-600 hover:text-slate-900"
                }`}
              >
                {item.businessName}
              </Link>
            ))}
          </div>
        </div>

        <section className="mt-6 rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8">
          <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-200 pb-6">
            <div>
              <p className="text-xs font-semibold uppercase tracking-wider text-blue-700">
                Public Sample Audit · {audit.category} · {audit.location}
              </p>
              <h1 className="mt-1 text-2xl font-extrabold text-slate-900 sm:text-3xl">
                {audit.businessName}
              </h1>
              <p className="mt-1 inline-flex items-center gap-1.5 text-sm text-slate-500">
                <span>{audit.websiteUrl}</span>
                <ExternalLink className="h-3.5 w-3.5" />
                <span>· Platform: {audit.platform}</span>
              </p>
            </div>
            <div className="flex items-center gap-3">
              <PriorityBadge priority={audit.priority} />
              <div className="text-right">
                <p className="text-xs text-slate-500">Composite Score</p>
                <p className="font-mono-num text-2xl font-extrabold text-slate-900">
                  {audit.finalScore}/100
                </p>
              </div>
            </div>
          </div>

          <div className="mt-6 grid gap-4 sm:grid-cols-4">
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <p className="text-xs text-slate-500">SEO Score</p>
              <div className="mt-1 flex items-center justify-between">
                <span className="font-mono-num text-xl font-bold">{audit.seoScore}/100</span>
                <HealthBadge label={audit.seoHealth} />
              </div>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <p className="text-xs text-slate-500">Visual Score</p>
              <div className="mt-1 flex items-center justify-between">
                <span className="font-mono-num text-xl font-bold">{audit.visualScore}/100</span>
                <HealthBadge label={audit.visualHealth} />
              </div>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <p className="text-xs text-slate-500">Opportunity</p>
              <p className="font-mono-num mt-1 text-xl font-bold text-slate-900">
                {audit.opportunityScore}/100
              </p>
            </div>
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4">
              <p className="text-xs text-emerald-800">Estimated Deal Size</p>
              <p className="mt-1 text-sm font-bold text-emerald-900">{audit.estimatedDealValue}</p>
            </div>
          </div>

          <div className="mt-8 grid gap-8 lg:grid-cols-2">
            <div>
              <h2 className="text-base font-bold text-slate-900">Score Drivers</h2>
              <div className="mt-3 space-y-3">
                {audit.dimensions.map((d) => (
                  <div key={d.name} className="rounded-xl border border-slate-200 p-4">
                    <div className="flex items-center justify-between">
                      <span className="text-sm font-semibold text-slate-900">{d.name}</span>
                      <ScorePill score={d.score} />
                    </div>
                    <p className="mt-1.5 text-xs text-slate-600">{d.reason}</p>
                  </div>
                ))}
              </div>
            </div>

            <div>
              <h2 className="text-base font-bold text-slate-900">Contact &amp; Outreach Brief</h2>
              <div className="mt-3 space-y-3 rounded-xl border border-slate-200 p-4 text-sm">
                <div className="flex justify-between gap-4 border-b border-slate-100 pb-2">
                  <span className="text-slate-500">Email</span>
                  <span className="font-semibold text-slate-900">
                    {audit.contact.email} ({audit.contact.emailSource})
                  </span>
                </div>
                <div className="flex justify-between gap-4 border-b border-slate-100 pb-2">
                  <span className="text-slate-500">Phone</span>
                  <span className="font-semibold text-slate-900">
                    {audit.contact.phone} ({audit.contact.phoneSource})
                  </span>
                </div>
                <div className="flex justify-between gap-4 border-b border-slate-100 pb-2">
                  <span className="text-slate-500">Address</span>
                  <span className="font-medium text-slate-800">{audit.contact.address}</span>
                </div>
                <div className="rounded-lg bg-blue-50 p-3 text-xs text-blue-900">
                  <span className="font-bold">Recommended Pitch: </span>
                  {audit.outreachAngle}
                </div>
              </div>

              <h2 className="mt-6 text-base font-bold text-slate-900">Visual Findings</h2>
              <ul className="mt-3 space-y-2 rounded-xl border border-slate-200 p-4 text-xs text-slate-700">
                {audit.visualFindings.map((f) => (
                  <li key={f} className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                    <span>{f}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>

          <div className="mt-8">
            <h2 className="text-base font-bold text-slate-900">Technical SEO Page Breakdown</h2>
            <div className="mt-3 overflow-x-auto rounded-xl border border-slate-200">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-200 bg-slate-50 font-semibold text-slate-600">
                  <tr>
                    <th className="px-4 py-2.5">Page URL</th>
                    <th className="px-4 py-2.5">Status</th>
                    <th className="px-4 py-2.5">Title</th>
                    <th className="px-4 py-2.5">Meta Description</th>
                    <th className="px-4 py-2.5">Viewport</th>
                    <th className="px-4 py-2.5">Score</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200">
                  {audit.seoPages.map((p) => (
                    <tr key={p.url}>
                      <td className="font-mono-num px-4 py-2.5 font-semibold">{p.url}</td>
                      <td className="font-mono-num px-4 py-2.5">{p.status}</td>
                      <td className="px-4 py-2.5">{p.title}</td>
                      <td className="px-4 py-2.5 text-slate-500">{p.metaDescription}</td>
                      <td className="px-4 py-2.5">{p.viewportMeta ? "Yes" : "Missing"}</td>
                      <td className="px-4 py-2.5">
                        <ScorePill score={p.score} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="mt-8 flex flex-wrap items-center justify-between gap-4 rounded-xl bg-slate-900 p-6 text-white">
            <div>
              <h3 className="text-base font-bold">Want audits like this across your target city?</h3>
              <p className="mt-1 text-xs text-slate-300">
                Create a free Lead-Brain workspace with 25 monthly site audits included.
              </p>
            </div>
            <Link
              href="/signup"
              className="rounded-lg bg-white px-5 py-2.5 text-sm font-semibold text-slate-900 hover:bg-slate-100"
            >
              Launch Your First Run
            </Link>
          </div>
        </section>
      </main>

      <MarketingFooter />
    </div>
  );
}
