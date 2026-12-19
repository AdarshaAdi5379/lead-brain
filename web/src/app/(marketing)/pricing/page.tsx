import Link from "next/link";
import { Check } from "lucide-react";
import { MarketingFooter, MarketingNav } from "@/components/marketing/MarketingNav";

const TIERS = [
  {
    name: "Free Trial",
    price: "$0",
    cadence: "forever",
    credits: "25 monthly audit credits",
    highlight: false,
    cta: "Start Free",
    features: [
      "Discovery batches up to 50 items",
      "SEO, technology and contact audits",
      "20 chat requests per month",
      "CSV exports + grounded search",
    ],
  },
  {
    name: "Starter",
    price: "$49",
    cadence: "/month",
    credits: "250 monthly audit credits",
    highlight: false,
    cta: "Choose Starter",
    features: [
      "Everything in Free Trial",
      "CSV batch upload (up to 5 MB)",
      "Interactive MapLibre territory view",
      "Built-in CRM Kanban + bulk updates",
    ],
  },
  {
    name: "Pro",
    price: "$149",
    cadence: "/month",
    credits: "1,000 monthly audit credits",
    highlight: true,
    cta: "Choose Pro",
    features: [
      "Everything in Starter",
      "Streaming AI strategist chat with citations",
      "Multi-member agency workspace & roles",
      "Automatic credit refunds for unreachable domains",
    ],
  },
  {
    name: "Agency",
    price: "$399",
    cadence: "/month",
    credits: "5,000 monthly audit credits",
    highlight: false,
    cta: "Choose Agency",
    features: [
      "Everything in Pro",
      "Up to eight active jobs",
      "Workspace-scoped API keys",
      "Up to 500 items per discovery job",
    ],
  },
];

const FAQS = [
  {
    q: "How are audit credits counted?",
    a: "Discovering leads via OpenStreetMap or running search/chat uses zero crawl credits. Each successfully crawled and audited website consumes 1 credit—and any unreachable or rejected domain automatically refunds its reserved credit.",
  },
  {
    q: "Can we invite our agency team and export to our CRM?",
    a: "Yes. Pro and Agency workspaces support admin/member invitations, built-in Kanban & inline table CRM tracking, and formula-safe CSV exports.",
  },
  {
    q: "Does Lead-Brain hallucinate contact emails or SEO issues?",
    a: "Verify findings against the original source. Contact extraction runs deterministically across JSON-LD, mailto/tel links, and Schema.org markup with explicit confidence tags, while SEO and visual audits inspect actual DOM & pixel metrics.",
  },
];

export default function PricingPage() {
  return (
    <div className="min-h-screen bg-[#f7f8fa] text-slate-900">
      <MarketingNav />

      <main className="mx-auto max-w-7xl px-4 py-16 sm:px-6 lg:px-8">
        <div className="mx-auto max-w-2xl text-center">
          <h1 className="text-3xl font-extrabold tracking-tight text-slate-900 sm:text-4xl">
            Monthly audit plans · Test checkout
          </h1>
          <p className="mt-3 text-base text-slate-600">
            Discovery searches are free. You only spend 1 credit when a business site is
            successfully fetched and audited. Available checks depend on the crawler configuration.
          </p>
        </div>

        <div className="mt-12 grid gap-6 lg:grid-cols-4">
          {TIERS.map((tier) => (
            <div
              key={tier.name}
              className={`flex flex-col justify-between rounded-2xl border bg-white p-6 ${
                tier.highlight
                  ? "border-blue-600 ring-2 ring-blue-600/20 shadow-lg"
                  : "border-slate-200 shadow-xs"
              }`}
            >
              <div>
                <div className="flex items-center justify-between">
                  <h2 className="text-lg font-bold text-slate-900">{tier.name}</h2>
                  {tier.highlight && (
                    <span className="rounded-full bg-blue-50 px-2.5 py-0.5 text-xs font-semibold text-blue-700">
                      Most Popular
                    </span>
                  )}
                </div>
                <div className="mt-4 flex items-baseline gap-1">
                  <span className="font-mono-num text-3xl font-extrabold text-slate-900">
                    {tier.price}
                  </span>
                  <span className="text-sm text-slate-500">{tier.cadence}</span>
                </div>
                <p className="mt-1.5 text-xs font-semibold text-blue-700">{tier.credits}</p>

                <ul className="mt-6 space-y-2.5 text-sm text-slate-600">
                  {tier.features.map((feat) => (
                    <li key={feat} className="flex items-start gap-2">
                      <Check className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
                      <span>{feat}</span>
                    </li>
                  ))}
                </ul>
              </div>

              <Link
                href="/signup"
                className={`mt-8 block rounded-xl px-4 py-2.5 text-center text-sm font-semibold transition ${
                  tier.highlight
                    ? "bg-blue-600 text-white hover:bg-blue-700"
                    : "bg-slate-900 text-white hover:bg-slate-800"
                }`}
              >
                {tier.cta}
              </Link>
            </div>
          ))}
        </div>

        <section className="mx-auto mt-16 max-w-4xl">
          <h2 className="text-2xl font-bold text-slate-900">Frequently Asked Questions</h2>
          <div className="mt-6 grid gap-4 md:grid-cols-3">
            {FAQS.map((faq) => (
              <div key={faq.q} className="rounded-xl border border-slate-200 bg-white p-5">
                <h3 className="text-sm font-bold text-slate-900">{faq.q}</h3>
                <p className="mt-2 text-xs leading-relaxed text-slate-600">{faq.a}</p>
              </div>
            ))}
          </div>
        </section>
      </main>

      <MarketingFooter />
    </div>
  );
}
