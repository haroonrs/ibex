import type { NextRequest } from "next/server";
import { apolloBackendUrl } from "@/lib/server/backends";
import { notFound, proxyJson } from "@/lib/server/proxy";

// Only these Apollo module endpoints are reachable through the proxy, each with
// its own timeout (contract in the README):
//   GET  config                                  -> {seniorities, max_enrich_per_request, max_per_page, configured, lead_hub_configured}
//   GET  lists                                   -> {items: [{id, name, count}]}
//   POST people/search {titles, seniorities, person_locations, organization_locations, employee_ranges, domains, keywords, page, per_page}
//                                                -> {people, page, per_page, total_entries, total_pages}   (free)
//   POST people/enrich {person_ids}              -> {items, not_found, credits_consumed, error}           (spends Apollo credits)
//   POST contacts/search {list_ids, keywords, page, per_page}
//                                                -> {items, page, per_page, total_entries, total_pages}   (free)
//   POST export-to-lead-hub {leads}              -> {sent, items: [{lead_id, email}]}
const GET_ENDPOINTS = new Map([
  ["config", 15_000],
  ["lists", 30_000],
]);
const POST_ENDPOINTS = new Map([
  ["people/search", 60_000],
  ["people/enrich", 180_000],
  ["contacts/search", 60_000],
  ["export-to-lead-hub", 120_000],
]);

export async function GET(_request: NextRequest, ctx: RouteContext<"/api/apollo/[...path]">) {
  const path = (await ctx.params).path.join("/");
  const timeoutMs = GET_ENDPOINTS.get(path);
  if (timeoutMs === undefined) return notFound();

  return proxyJson(`${apolloBackendUrl()}/${path}`, { method: "GET" }, timeoutMs);
}

export async function POST(request: NextRequest, ctx: RouteContext<"/api/apollo/[...path]">) {
  const path = (await ctx.params).path.join("/");
  const timeoutMs = POST_ENDPOINTS.get(path);
  if (timeoutMs === undefined) return notFound();

  return proxyJson(
    `${apolloBackendUrl()}/${path}`,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: await request.text() },
    timeoutMs,
  );
}
