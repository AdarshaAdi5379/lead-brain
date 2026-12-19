import { redirect } from "next/navigation";
import { SignUp } from "@clerk/nextjs";
import { WorkspaceAuthForm } from "@/components/auth/WorkspaceAuthForm";
import { isClerkEnabled } from "@/lib/session";

export default async function SignupPage({
  searchParams,
}: {
  searchParams: Promise<{ next?: string }>;
}) {
  if (process.env.SELF_HOST_PASSWORD) redirect("/login");
  const { next } = await searchParams;
  if (isClerkEnabled()) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#f7f8fa] p-6">
        <SignUp routing="hash" fallbackRedirectUrl={next?.startsWith("/app/") ? next : "/app"} signInUrl="/login" />
      </div>
    );
  }
  return <WorkspaceAuthForm mode="signup" nextPath={next || "/app"} />;
}
