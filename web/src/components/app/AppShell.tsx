"use client";

import { ReactNode, useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { UserButton } from "@clerk/nextjs";
import {
  Compass,
  Database,
  Home,
  Workflow,
  Settings,
  ListChecks,
  LogOut,
  Radar,
} from "lucide-react";
import { apiClient, ApiClientError } from "@/lib/api-client";
import { getDirectApiBaseUrl } from "@/lib/runtime-config";
import type { MePayload } from "@/lib/types";
import { cn } from "@/components/ui/badges";

const selfHosted = process.env.NEXT_PUBLIC_SELF_HOST === "1";
const NAV_ITEMS = [
  { href: "/app", label: "Home", icon: Home },
  { href: "/app/tasks", label: "Tasks", icon: ListChecks },
  { href: "/app/datasets", label: "Datasets", icon: Database },
  { href: "/app/workflows", label: "Workflows", icon: Workflow },
  { href: "/app/lead-finder", label: "Lead Finder", icon: Radar },
  { href: "/app/settings", label: "Settings", icon: Settings },
];
const leadPages = [
  ["lead-finder", "Overview"],
  ["discover", "Discovery & jobs"],
  ["leads", "Leads"],
  ["crm", "CRM"],
  ["map", "Map"],
  ["search", "Search"],
  ["chat", "Chat"],
];

export function AppShell({
  children,
  clerkEnabled,
}: {
  children: ReactNode;
  clerkEnabled: boolean;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const leads = leadPages.some(([slug]) => pathname.split("/")[2] === slug);
  const [loadError, setLoadError] = useState(false);
  const [switchingWorkspace, setSwitchingWorkspace] = useState(false);
  const [workspaceError, setWorkspaceError] = useState<string | null>(null);
  const [me, setMe] = useState<MePayload | null>(null);

  useEffect(() => {
    let active = true;
    apiClient
      .getMe()
      .then((payload) => {
        if (active) {
          setMe(payload);
          setLoadError(false);
        }
      })
      .catch(() => {
        if (active) setLoadError(true);
      });
    return () => {
      active = false;
    };
  }, [pathname]);

  if (loadError && clerkEnabled) {
    return (
      <main className="p-8">
        Unable to open your workspace. Verify your email and try again.
        <button
          className="ml-3 underline"
          onClick={async () => {
            await fetch("/api/auth/session", { method: "DELETE" });
            window.location.assign("/app");
          }}
        >
          Reset workspace selection
        </button>
        <UserButton />
      </main>
    );
  }

  async function handleWorkspaceChange(workspaceId: string) {
    if (switchingWorkspace || !workspaceId || workspaceId === me?.workspace_id)
      return;
    setSwitchingWorkspace(true);
    setWorkspaceError(null);
    try {
      await apiClient.selectWorkspace(workspaceId);
      window.location.assign("/app");
    } catch (err) {
      setWorkspaceError(
        err instanceof ApiClientError
          ? err.message
          : "Could not switch workspace. Try again.",
      );
      setSwitchingWorkspace(false);
    }
  }

  async function handleSignOut() {
    if (!getDirectApiBaseUrl()) {
      await fetch("/api/auth/session", { method: "DELETE" });
    }
    router.push("/login");
    router.refresh();
  }

  return (
    <div className="flex min-h-screen bg-[#f7f8fa] text-slate-900">
      <aside className="hidden w-64 shrink-0 flex-col border-r border-slate-200 bg-white lg:flex">
        <div className="flex h-16 items-center gap-2.5 border-b border-slate-200 px-5">
          <Link
            href="/app"
            className="flex items-center gap-2 font-bold text-slate-900"
          >
            <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-slate-900 text-white">
              <Compass className="h-4 w-4" />
            </span>
            <span>Lead-Brain</span>
          </Link>
        </div>

        <nav className="flex-1 space-y-1 p-3">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active =
              item.href === "/app"
                ? pathname === "/app"
                : (leads && item.href === "/app/lead-finder") ||
                  pathname === item.href ||
                  pathname.startsWith(`${item.href}/`);
            return (
              <Link
                key={item.href}
                href={item.href}
                prefetch={item.href === "/app/map" ? false : null}
                className={cn(
                  "flex items-center gap-2.5 rounded-lg px-3 py-2 text-sm font-medium transition",
                  active
                    ? "bg-slate-900 text-white shadow-xs"
                    : "text-slate-600 hover:bg-slate-100 hover:text-slate-900",
                )}
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span>{item.label}</span>
              </Link>
            );
          })}
        </nav>

        {!selfHosted && (
          <div className="border-t border-slate-200 p-4 text-xs">
            <p className="font-semibold text-slate-700">
              Monthly Audit Credits
            </p>
            <p className="font-mono-num mt-1 text-lg font-extrabold text-slate-900">
              {me?.workspace
                ? me.workspace.credit_balance.toLocaleString()
                : "—"}
            </p>
            <p className="mt-0.5 capitalize text-slate-500">
              Plan: {me?.workspace?.plan_tier || "free"}
            </p>
          </div>
        )}
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-md">
          <div className="flex h-14 items-center justify-between gap-3 px-4 sm:h-16 sm:px-6">
            <div className="flex min-w-0 flex-1 items-center gap-2.5">
              <Link
                href="/app"
                className="flex shrink-0 items-center gap-1.5 font-bold text-slate-900 lg:hidden"
                aria-label="Lead-Brain Home"
              >
                <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-900 text-white">
                  <Compass className="h-3.5 w-3.5" />
                </span>
              </Link>
              {me && me.workspaces.length > 0 && (
                <label className="flex min-w-0 items-center gap-2 text-xs text-slate-500">
                  <span className="hidden shrink-0 sm:inline">Workspace</span>
                  <select
                    aria-label="Workspace selector"
                    disabled={switchingWorkspace}
                    value={me.workspace_id}
                    onChange={(e) => void handleWorkspaceChange(e.target.value)}
                    className="max-w-[190px] truncate rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-800 outline-none focus:border-blue-600 disabled:opacity-60 sm:max-w-[280px]"
                  >
                    {me.workspaces.map((ws) => (
                      <option key={ws.id} value={ws.id}>
                        {ws.name} ({ws.plan_tier})
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>

            <div className="flex shrink-0 items-center gap-3">
              {!selfHosted && me?.workspace && (
                <Link
                  href="/app/settings/billing"
                  className="font-mono-num hidden rounded-full border border-slate-200 bg-slate-50 px-3 py-1 text-xs font-semibold text-slate-700 sm:inline-flex"
                >
                  {me.workspace.credit_balance} credits
                </Link>
              )}
              {me?.email && (
                <span className="hidden text-xs font-medium text-slate-600 md:inline">
                  {me.email}
                </span>
              )}
              {clerkEnabled ? (
                <UserButton />
              ) : (
                <button
                  type="button"
                  onClick={() => void handleSignOut()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-100 hover:text-slate-900"
                >
                  <LogOut className="h-3.5 w-3.5" />
                  <span>Sign out</span>
                </button>
              )}
            </div>
          </div>

          <nav
            aria-label="Mobile navigation"
            className="flex items-center gap-1 overflow-x-auto border-t border-slate-100 px-4 py-2 sm:flex-wrap sm:overflow-x-visible sm:px-6 lg:hidden"
          >
            {NAV_ITEMS.map((item) => {
              const active =
                item.href === "/app"
                  ? pathname === "/app"
                  : (leads && item.href === "/app/lead-finder") ||
                    pathname === item.href ||
                    pathname.startsWith(`${item.href}/`);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  prefetch={item.href === "/app/map" ? false : null}
                  className={cn(
                    "whitespace-nowrap rounded-md px-2.5 py-1 text-xs font-medium transition",
                    active
                      ? "bg-slate-900 text-white"
                      : "text-slate-700 hover:bg-slate-100",
                  )}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>

          {(workspaceError || (loadError && !clerkEnabled)) && (
            <div
              role="alert"
              data-testid="workspace-error"
              className="border-t border-rose-200 bg-rose-50 px-4 py-2 text-xs font-medium text-rose-700 sm:px-6"
            >
              {workspaceError ||
                "Could not load workspace details. Refresh the page or sign in again."}
            </div>
          )}
        </header>

        <main className="flex-1 p-4 sm:p-6 lg:p-8">
          {leads && (
            <nav aria-label="Lead Finder" className="mb-6 flex flex-wrap gap-2">
              {leadPages.map(([slug, name]) => (
                <Link
                  key={slug}
                  href={"/app/" + slug}
                  prefetch={false}
                  className={cn(
                    "rounded-lg px-3 py-2 text-sm",
                    pathname.split("/")[2] === slug
                      ? "bg-slate-900 text-white"
                      : "bg-white hover:bg-slate-100",
                  )}
                >
                  {name}
                </Link>
              ))}
            </nav>
          )}
          {children}
        </main>
        <footer className="border-t border-slate-200/70 px-4 py-3 text-xs text-slate-500 sm:px-6 lg:px-8">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
            {process.env.NEXT_PUBLIC_SOURCE_URL && (
              <a
                className="underline hover:text-slate-700"
                href={process.env.NEXT_PUBLIC_SOURCE_URL}
              >
                Corresponding source (AGPLv3)
              </a>
            )}
            <span>
              Includes{" "}
              <a
                className="underline hover:text-slate-700"
                href="https://github.com/unclecode/crawl4ai"
              >
                Crawl4AI
              </a>{" "}
              by{" "}
              <a
                className="underline hover:text-slate-700"
                href="https://x.com/unclecode"
              >
                UncleCode
              </a>
              . Map data:{" "}
              <a
                className="underline hover:text-slate-700"
                href="https://docs.overturemaps.org/attribution/#places"
              >
                Overture Maps
              </a>{" "}
              &amp; ©{" "}
              <a
                className="underline hover:text-slate-700"
                href="https://www.openstreetmap.org/copyright"
              >
                OpenStreetMap contributors
              </a>{" "}
              (ODbL).
            </span>
          </div>
        </footer>
      </div>
    </div>
  );
}
