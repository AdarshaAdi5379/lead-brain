import type { Metadata } from "next";
import { ClerkProvider } from "@clerk/nextjs";
import "./globals.css";

export const metadata: Metadata = {
  title: "Lead-Brain — Deterministic Local Business Audit & Prospecting SaaS",
  description:
    "Discover local businesses, run automated 6-engine SEO, visual, tech-stack, and contact intelligence audits, and close high-value web redesign clients.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const publishableKey = process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY;

  if (publishableKey) {
    return (
      <ClerkProvider publishableKey={publishableKey}>
        <html lang="en">
          <body className="min-h-screen bg-[#f7f8fa] text-slate-900 antialiased">{children}</body>
        </html>
      </ClerkProvider>
    );
  }

  return (
    <html lang="en">
      <body className="min-h-screen bg-[#f7f8fa] text-slate-900 antialiased">{children}</body>
    </html>
  );
}
