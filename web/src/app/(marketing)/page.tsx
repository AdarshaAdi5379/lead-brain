import Link from "next/link";
import { ArrowRight, Check, Layers, MapPin, Radar, Sparkles } from "lucide-react";
import { MarketingFooter, MarketingNav } from "@/components/marketing/MarketingNav";
import { SampleAuditShowcase } from "@/components/marketing/SampleAuditShowcase";

const ROI_COMPARISON = [
  {
    step: "1. Find 100 Local Businesses",
    manual: "3.5 hours copy-pasting Google Maps & spreadsheets",
    leadBrain: "12 seconds via OpenStreetMap / CSV discovery",
  },
  {
    step: "2. Inspect Tech Stack, SEO & Mobile UX",
    manual: "4+ hours opening tabs, View Source & PageSpeed",
    leadBrain: "Automated Playwright + 6 deterministic audit engines",
  },
  {
    step: "3. Verify Decision-Maker Email & Phone",
    manual: "Guessing contact forms or paying per-lookup credits",
    leadBrain: "JSON-LD, Schema.org & mailto/tel provenance with confidence %",
  },
  {
    step: "4. Craft Custom Website Teardown Pitch",
    manual: "Generic cold templates with <1% reply rate",
    leadBrain: "Grounded AI brief quoting exact visual & SEO failures",
  },
];

export default function LandingPage() {
  return (
    <div className="min-h-screen bg-[#f7f8fa] text-slate-900">
      <MarketingNav />

      <main>
        <section className="mx-auto max-w-7xl px-4 pb-16 pt-16 sm:px-6 lg:px-8 lg:pt-22">
          <div className="mx-auto max-w-3xl text-center">
            <span className="inline-flex items-center gap-2 rounded-full border border-slate-200 bg-white px-3.5 py-1 text-xs font-semibold text-slate-700 shadow-xs">
              <Sparkles className="h-3.5 w-3.5 text-blue-600" />
              Deterministic Prospecting for Web Agencies &amp; Freelancers
            </span>
            <h1 className="mt-6 text-4xl font-extrabold tracking-tight text-slate-900 sm:text-5xl lg:text-6xl">
              Find local businesses whose websites are costing them customers.
            </h1>
            <p className="mt-5 text-lg leading-relaxed text-slate-600">
              Lead-Brain discovers businesses by city and niche, captures real desktop and mobile
              screenshots, runs deterministic SEO, tech-stack, and contact provenance engines, and
              ranks who needs a $3k–$15k redesign right now.
            </p>
            <div className="mt-8 flex flex-wrap items-center justify-center gap-4">
              <Link
                href="/signup"
                className="inline-flex items-center gap-2 rounded-xl bg-slate-900 px-6 py-3 text-sm font-semibold text-white shadow-lg shadow-slate-900/15 hover:bg-slate-800"
              >
                Start Free Workspace <ArrowRight className="h-4 w-4" />
              </Link>
              <Link
                href="/audit-sample/acme-plumbing-austin"
                className="inline-flex items-center gap-2 rounded-xl border border-slate-300 bg-white px-6 py-3 text-sm font-semibold text-slate-700 hover:bg-slate-50"
              >
                Inspect Live Sample Audit
              </Link>
            </div>
          </div>

          <div className="mt-14">
            <SampleAuditShowcase />
          </div>
        </section>

        <section className="border-y border-slate-200 bg-white py-16">
          <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
            <div className="grid gap-8 md:grid-cols-3">
              <div className="rounded-2xl border border-slate-200 bg-slate-50/70 p-6">
                <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-slate-900 text-white">
                  <Radar className="h-5 w-5" />
                </div>
                <h3 className="mt-4 text-base font-bold text-slate-900">
                  Zero-Fluff Deterministic Scoring
                </h3>
                <p className="mt-2 text-sm leading-relaxed text-slate-600">
                  Every score is computed offline by pure Python audit engines—no LLM guesswork on
                  SEO tags, mobile overflow, or detected frameworks.
                </p>
              </div>
              <div className="rounded-2xl border border-slate-200 bg-slate-50/70 p-6">
                <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-blue-600 text-white">
                  <Layers className="h-5 w-5" />
                </div>
                <h3 className="mt-4 text-base font-bold text-slate-900">
                  Visual &amp; Contact Proof Included
                </h3>
                <p className="mt-2 text-sm leading-relaxed text-slate-600">
                  Side-by-side desktop and mobile captures plus source-tagged emails and phones
                  (JSON-LD, Schema.org, mailto, tel) ready for pitch teardowns.
                </p>
              </div>
              <div className="rounded-2xl border border-slate-200 bg-slate-50/70 p-6">
                <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-emerald-600 text-white">
                  <MapPin className="h-5 w-5" />
                </div>
                <h3 className="mt-4 text-base font-bold text-slate-900">
                  Built-In CRM, Vector Map &amp; AI Chat
                </h3>
                <p className="mt-2 text-sm leading-relaxed text-slate-600">
                  Query your workspace with hybrid pgvector search, plot leads on an interactive
                  map, and manage your outbound pipeline end-to-end.
                </p>
              </div>
            </div>
          </div>
        </section>

        <section className="mx-auto max-w-7xl px-4 py-16 sm:px-6 lg:px-8">
          <div className="mx-auto max-w-2xl text-center">
            <h2 className="text-2xl font-extrabold tracking-tight text-slate-900 sm:text-3xl">
              Before &amp; After Agency Workflow ROI
            </h2>
            <p className="mt-2 text-sm text-slate-600">
              Replace 8 hours of manual prospecting per campaign with grounded audit intelligence.
            </p>
          </div>
          <div className="mt-8 overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wider text-slate-500">
                <tr>
                  <th className="px-6 py-3.5">Workflow Stage</th>
                  <th className="px-6 py-3.5">Manual Prospecting</th>
                  <th className="px-6 py-3.5">With Lead-Brain</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {ROI_COMPARISON.map((row) => (
                  <tr key={row.step}>
                    <td className="px-6 py-4 font-semibold text-slate-900">{row.step}</td>
                    <td className="px-6 py-4 text-slate-500">{row.manual}</td>
                    <td className="px-6 py-4 font-medium text-emerald-700">
                      <span className="inline-flex items-center gap-1.5">
                        <Check className="h-4 w-4 shrink-0" />
                        {row.leadBrain}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      </main>

      <MarketingFooter />
    </div>
  );
}
