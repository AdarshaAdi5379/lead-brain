import { SignIn } from "@clerk/nextjs";
import { WorkspaceAuthForm } from "@/components/auth/WorkspaceAuthForm";
import { isClerkEnabled } from "@/lib/session";

export default async function LoginPage({
  searchParams,
}: {
  searchParams: Promise<{ next?: string }>;
}) {
  const { next } = await searchParams;
  if (isClerkEnabled()) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#f7f8fa] p-6">
        <SignIn routing="hash" fallbackRedirectUrl={next?.startsWith("/app/") ? next : "/app"} signUpUrl="/signup" />
      </div>
    );
  }
  return <WorkspaceAuthForm selfHosted={Boolean(process.env.SELF_HOST_PASSWORD)} mode="login" nextPath={next || "/app"} />;
}
