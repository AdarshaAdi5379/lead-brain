import { captureWebException } from "@/lib/sentry";

export async function register(): Promise<void> {
  // Instrumentation hook enabled for Next.js App Router runtime observability.
}

export async function onRequestError(
  err: unknown,
  request: { path: string; method: string },
  context: { routerKind: string; routePath: string; routeType: string }
): Promise<void> {
  await captureWebException(err, {
    surface: "server",
    path: request.path,
    extra: {
      method: request.method,
      routerKind: context.routerKind,
      routePath: context.routePath,
      routeType: context.routeType,
    },
  });
}
