export type AppRuntimeTarget = "web-bff" | "desktop-tauri" | "mobile-capacitor";

export function detectAppRuntime(): AppRuntimeTarget {
  if (typeof window !== "undefined") {
    const w = window as unknown as Record<string, unknown>;
    if (w.__TAURI_INTERNALS__ || w.__TAURI__) return "desktop-tauri";
    if (w.Capacitor) return "mobile-capacitor";
  }
  return "web-bff";
}

export function getDirectApiBaseUrl(): string | null {
  const envUrl = process.env.NEXT_PUBLIC_DIRECT_API_URL?.trim();
  return envUrl ? envUrl.replace(/\/+$/, "") : null;
}

export function buildApiEndpoint(path: string): string {
  const clean = path.startsWith("/") ? path : `/${path}`;
  const baseUrl = getDirectApiBaseUrl();
  return baseUrl ? `${baseUrl}/api/v1${clean}` : `/api/backend${clean}`;
}
