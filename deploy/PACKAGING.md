# Lead-Brain Desktop (Tauri v2) & Mobile (Capacitor) Packaging Guide

The SaaS frontend under `web/` already supports direct API / BYOK routing via [web/src/lib/runtime-config.ts](../web/src/lib/runtime-config.ts) (`localStorage` keys `lead_brain_direct_api_url` + `lead_brain_byok_api_key` or build-time `NEXT_PUBLIC_DIRECT_API_URL`) alongside the standard cookie/Clerk BFF web mode.

## Desktop App (Tauri v2)

Scaffolding lives in `web/src-tauri/` ([tauri.conf.json](../web/src-tauri/tauri.conf.json), [Cargo.toml](../web/src-tauri/Cargo.toml), [capabilities/default.json](../web/src-tauri/capabilities/default.json)).

1. Start local Next.js + FastAPI backend or point Tauri's window URL at your hosted SaaS domain:
   ```bash
   uvicorn api.app:get_app --factory --port 8000
   cd web && npm run tauri:dev
   ```
2. Build native installers (`.dmg` / `.msi` / `.AppImage` / `.deb`):
   ```bash
   cd web && npm run tauri:build
   ```

## Mobile Companion App (Capacitor — iOS / Android)

Configuration lives in [web/capacitor.config.ts](../web/capacitor.config.ts) (`appId: io.leadbrain.mobile`).

1. Point the native wrapper at your deployed SaaS HTTPS URL (for live CRM, map, search, and AI chat access without bundling SSR server code into the app binary):
   ```bash
   cd web
   CAPACITOR_SERVER_URL=https://app.example.com npm run cap:sync
   npx @capacitor/cli open ios   # or android
   ```
2. For direct API/API-key companion auth outside browser cookies, configure `NEXT_PUBLIC_DIRECT_API_URL` or set `lead_brain_direct_api_url` + `lead_brain_byok_api_key` inside the companion settings view.
