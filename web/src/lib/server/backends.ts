import "server-only";

// Each module talks to its OWN backend module; never point one at the other's.
// Read at request time (not build time) so one Docker image works everywhere.
//
// All modules are served by one ibex-api, each under its own prefix, so
// API_BASE_URL alone is enough (e.g. http://ibex-api). The per-module
// variables below still win when set, for a module run on its own.

const trim = (url: string) => url.replace(/\/+$/, "");

/** API_BASE_URL plus a module's prefix, or undefined when it is unset. */
function apiModuleUrl(prefix: string): string | undefined {
  const base = process.env.API_BASE_URL?.trim();
  return base ? `${trim(base)}/${prefix}` : undefined;
}

/** Ad generator: AD_GENERATOR_BACKEND_URL, then BACKEND_BASE_URL, then API_BASE_URL/ad. */
export function adGeneratorBackendUrl(): string {
  return trim(
    process.env.AD_GENERATOR_BACKEND_URL || process.env.BACKEND_BASE_URL || apiModuleUrl("ad") || "http://localhost:8000",
  );
}

/** Lead source: LEAD_SOURCE_BACKEND_URL, then legacy BACKEND_URL, then
 * API_BASE_URL/lead, then the config's default_url. Deliberately NOT
 * BACKEND_BASE_URL (that is the Ad generator's backend). */
export function leadSourceBackendUrl(configDefault: string): string {
  return trim(process.env.LEAD_SOURCE_BACKEND_URL || process.env.BACKEND_URL || apiModuleUrl("lead") || configDefault);
}

export function envFlag(name: string, fallback = false): boolean {
  const raw = process.env[name];
  if (raw === undefined) return fallback;
  return ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase());
}

/** Zoho integration: ZOHO_INTEGRATION_BACKEND_URL, then API_BASE_URL/zoho.
 * Never falls back to the other modules' backends. */
export function zohoIntegrationBackendUrl(): string {
  return trim(
    process.env.ZOHO_INTEGRATION_BACKEND_URL || apiModuleUrl("zoho") || "http://zoho-export.leadsource.local:8000",
  );
}

/** Bitrix export: BITRIX_EXPORT_BACKEND_URL, then API_BASE_URL/bitrix. Never
 * falls back to the other modules' backends. */
export function bitrixExportBackendUrl(): string {
  return trim(process.env.BITRIX_EXPORT_BACKEND_URL || apiModuleUrl("bitrix") || "http://localhost:8003");
}

/** The bitrixexport backend's EXPORT_API_KEY, sent as X-API-Key. Server-side
 * only; the browser never sees it. */
export function bitrixExportApiKey(): string | undefined {
  return process.env.BITRIX_EXPORT_API_KEY || undefined;
}

/** Apollo.io: APOLLO_BACKEND_URL, then API_BASE_URL/apollo. Never falls back
 * to the other modules' backends. */
export function apolloBackendUrl(): string {
  return trim(process.env.APOLLO_BACKEND_URL || apiModuleUrl("apollo") || "http://localhost:8000/apollo");
}

/** Lead Hub (where every lead source lands its leads; Postgres):
 * LEAD_HUB_BACKEND_URL, then API_BASE_URL/hub. With neither set it is not
 * connected, and sources can't send leads to it yet. */
export function leadHubBackendUrl(): string | undefined {
  const url = process.env.LEAD_HUB_BACKEND_URL?.trim() || apiModuleUrl("hub");
  return url ? trim(url) : undefined;
}
