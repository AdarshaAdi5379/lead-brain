import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

const PRIORITY_STYLES: Record<string, string> = {
  Hot: "bg-rose-50 text-rose-700 border-rose-200",
  Warm: "bg-amber-50 text-amber-800 border-amber-200",
  Cold: "bg-sky-50 text-sky-700 border-sky-200",
  Low: "bg-slate-100 text-slate-600 border-slate-200",
  Avoid: "bg-slate-100 text-slate-500 border-slate-200",
};

const HEALTH_STYLES: Record<string, string> = {
  Excellent: "bg-emerald-50 text-emerald-700 border-emerald-200",
  Good: "bg-teal-50 text-teal-700 border-teal-200",
  Fair: "bg-amber-50 text-amber-800 border-amber-200",
  Poor: "bg-orange-50 text-orange-800 border-orange-200",
  Critical: "bg-rose-50 text-rose-700 border-rose-200",
};

export function PriorityBadge({ priority }: { priority?: string | null }) {
  const label = priority || "Low";
  const style = PRIORITY_STYLES[label] || PRIORITY_STYLES.Low;
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold tracking-tight",
        style
      )}
    >
      {label}
    </span>
  );
}

export function HealthBadge({ label }: { label?: string | null }) {
  if (!label) {
    return <span className="text-xs text-slate-400">—</span>;
  }
  const style = HEALTH_STYLES[label] || "bg-slate-100 text-slate-700 border-slate-200";
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium",
        style
      )}
    >
      {label}
    </span>
  );
}

export function ScorePill({ score }: { score?: number | null }) {
  if (score === null || score === undefined) {
    return <span className="font-mono-num text-xs text-slate-400">—</span>;
  }
  const tone =
    score >= 75
      ? "text-rose-700 bg-rose-50 border-rose-200"
      : score >= 55
        ? "text-amber-800 bg-amber-50 border-amber-200"
        : "text-slate-700 bg-slate-100 border-slate-200";
  return (
    <span
      className={cn(
        "font-mono-num inline-flex min-w-[2.5rem] items-center justify-center rounded-md border px-2 py-0.5 text-xs font-bold",
        tone
      )}
    >
      {score}
    </span>
  );
}

export function StatusBadge({ status }: { status?: string | null }) {
  const value = (status || "queued").toLowerCase();
  const styles: Record<string, string> = {
    awaiting_user_decision: "bg-amber-50 text-amber-800 border-amber-200",
    completed: "bg-emerald-50 text-emerald-700 border-emerald-200",
    running: "bg-blue-50 text-blue-700 border-blue-200",
    queued: "bg-slate-100 text-slate-700 border-slate-200",
    failed: "bg-rose-50 text-rose-700 border-rose-200",
    canceled: "bg-slate-100 text-slate-500 border-slate-200",
  };
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium capitalize",
        styles[value] || styles.queued
      )}
    >
      {value === "awaiting_user_decision" ? "Decision needed" : value}
    </span>
  );
}
