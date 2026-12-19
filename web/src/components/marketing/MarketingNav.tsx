import Link from "next/link";
import { Compass } from "lucide-react";

export function MarketingNav() {
  return (
    <header className="sticky top-0 z-40 border-b border-slate-200/80 bg-white/90 backdrop-blur-md">
      <div className="mx-auto flex h-16 max-w-7xl items-center justify-between px-4 sm:px-6 lg:px-8">
        <Link href="/" className="flex items-center gap-2.5 font-semibold text-slate-900">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-slate-900 text-white">
            <Compass className="h-4 w-4" />
          </span>
          <span className="text-base tracking-tight">Lead-Brain</span>
        </Link>

        <nav className="hidden items-center gap-7 text-sm font-medium text-slate-600 md:flex">
          <Link href="/#showcase" className="hover:text-slate-900">
            Live Audit
          </Link>
          <Link href="/pricing" className="hover:text-slate-900">
            Pricing
          </Link>
          <Link href="/audit-sample/acme-plumbing-austin" className="hover:text-slate-900">
            Sample Reports
          </Link>
        </nav>

        <div className="flex items-center gap-3">
          <Link
            href="/login"
            className="rounded-lg px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-100"
          >
            Sign in
          </Link>
          <Link
            href="/signup"
            className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-sm font-semibold text-white shadow-sm hover:bg-slate-800"
          >
            Start Free
          </Link>
        </div>
      </div>
    </header>
  );
}

export function MarketingFooter() {
  return (
    <footer className="border-t border-slate-200 bg-white py-10">
      <div className="mx-auto flex max-w-7xl flex-col items-start justify-between gap-4 px-4 text-sm text-slate-500 sm:flex-row sm:items-center sm:px-6 lg:px-8">
        <div>
          <span className="font-semibold text-slate-800">Lead-Brain</span> — Deterministic Local
          Lead Intelligence for Web Agencies &amp; Freelancers.
        </div>
        <div className="flex items-center gap-6">
          <Link href="/pricing" className="hover:text-slate-800">
            Pricing
          </Link>
          <Link href="/audit-sample/acme-plumbing-austin" className="hover:text-slate-800">
            Sample Audit
          </Link>
          <Link href="/login" className="hover:text-slate-800">
            Dashboard
          </Link>
        </div>
      </div>
    </footer>
  );
}
