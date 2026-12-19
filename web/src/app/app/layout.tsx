import { Suspense } from "react";
import { AppShell } from "@/components/app/AppShell";
import { isClerkEnabled } from "@/lib/session";

export default function AppSectionLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return <AppShell clerkEnabled={isClerkEnabled()}><Suspense fallback={<p>Loading…</p>}>{children}</Suspense></AppShell>;
}
