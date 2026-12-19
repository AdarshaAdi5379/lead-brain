import { clerkMiddleware, createRouteMatcher } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE, isClerkEnabled, verifySessionToken } from "@/lib/session";

const isProtectedAppRoute = createRouteMatcher(["/app(.*)"]);

async function standaloneMiddleware(request: NextRequest) {
  if (process.env.NEXT_PUBLIC_SELF_HOST === "1" &&
      ["/", "/pricing", "/app/settings/billing"].includes(request.nextUrl.pathname)) {
    return NextResponse.redirect(new URL("/app", request.url));
  }
  if (!isProtectedAppRoute(request)) {
    return NextResponse.next();
  }
  const token = request.cookies.get(SESSION_COOKIE)?.value ?? "";
  const claims = await verifySessionToken(token);
  if (!claims) {
    const loginUrl = new URL("/login", request.url);
    loginUrl.searchParams.set("next", request.nextUrl.pathname);
    return NextResponse.redirect(loginUrl);
  }
  return NextResponse.next();
}

const clerkHandler = clerkMiddleware(async (auth, request) => {
  if (isProtectedAppRoute(request)) {
    await auth.protect();
  }
});

export default function middleware(request: NextRequest, event: unknown) {
  if (isClerkEnabled()) {
    return (clerkHandler as (req: NextRequest, evt: unknown) => Response)(request, event);
  }
  return standaloneMiddleware(request);
}

export const config = {
  matcher: [
    "/((?!_next|[^?]*\\.(?:html?|css|js(?!on)|jpe?g|webp|png|gif|svg|ttf|woff2?|ico|csv|docx?|xlsx?|zip|webmanifest)).*)",
    "/(api|trpc)(.*)",
  ],
};
