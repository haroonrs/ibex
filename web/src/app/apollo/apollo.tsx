"use client";

import { useEffect, useState, type ReactNode } from "react";
import { ChevronLeft, ChevronRight, DatabaseZap, Download, MailSearch, RefreshCw, Search } from "lucide-react";
import { callApi } from "@/lib/backend-result";
import { createStore } from "@/lib/store";
import {
  Alert, Button, Card, Checkbox, ChipSelect, DataTable, Metric, MultiSelect, PageHeader, Tabs, TextInput,
  downloadText,
} from "@/components/ui";

// ---- Contract with the Apollo module (/api/apollo/*) ------------------------

type Config = {
  seniorities: string[];
  max_enrich_per_request: number;
  max_per_page: number;
  configured: boolean;
  lead_hub_configured: boolean;
};
/** A people-search row: free, no email, last name may be obscured. */
type Person = {
  apollo_person_id: string;
  first_name: string | null;
  last_name: string | null;
  job_title: string | null;
  company_name: string | null;
  has_email: boolean;
  has_location: boolean;
};
/** A lead ready for the Lead Hub: an enriched person or a saved contact.
 * Sent back unchanged to export-to-lead-hub. */
type Lead = {
  origin: "search" | "saved_contact";
  apollo_person_id: string | null;
  apollo_contact_id: string | null;
  first_name: string | null;
  last_name: string | null;
  email: string | null;
  email_status: string | null;
  phone: string | null;
  job_title: string | null;
  company_name: string | null;
  location: string | null;
  apollo_lists: string[];
  [field: string]: unknown;
};
type Page<T> = { page: number; per_page: number; total_entries: number; total_pages: number } & T;
type SearchResponse = Page<{ people: Person[] }>;
type ContactsResponse = Page<{ items: Lead[] }>;
type EnrichResponse = { items: Lead[]; not_found: string[]; credits_consumed: number; error: string | null };
type ExportResponse = { sent: number; items: { lead_id: number; email: string }[] };
type ApolloList = { id: string; name: string; count: number | null };
type Notice = { kind: "success" | "error" | "warning"; text: string };

// Apollo's company size buckets ("min,max" employees).
const SIZES = ["1,10", "11,50", "51,200", "201,500", "501,1000", "1001,5000", "5001,10000", "10001,1000000"];
const formatSize = (r: string) => {
  const [lo, hi] = r.split(",");
  return hi === "1000000" ? `${Number(lo).toLocaleString()}+` : `${Number(lo).toLocaleString()}–${Number(hi).toLocaleString()}`;
};
const formatSeniority = (s: string) =>
  ({ c_suite: "C-suite", vp: "VP" } as Record<string, string>)[s] ?? s.charAt(0).toUpperCase() + s.slice(1);
// Titles and domains are comma-separated; places use semicolons, since "Dallas, Texas" has a comma.
const splitCommas = (text: string) => text.split(/[,\n]/).map((t) => t.trim()).filter(Boolean);
const splitPlaces = (text: string) => text.split(/[;\n]/).map((t) => t.trim()).filter(Boolean);
const fullName = (p: { first_name: string | null; last_name: string | null }) =>
  [p.first_name, p.last_name].filter(Boolean).join(" ");
const PER_PAGE = 25;

// Kept for the life of the tab, so results survive switching modules.
const store = createStore({
  tab: "search" as "search" | "contacts",
  // Search filters (comma- or line-separated text fields).
  titles: "",
  seniorities: [] as string[],
  personLocations: "",
  orgLocations: "",
  sizes: [] as string[],
  domains: "",
  keywords: "",
  results: null as SearchResponse | null,
  // People ticked for email reveal, across result pages.
  picked: [] as string[],
  // Enriched people, waiting for review and export.
  enriched: [] as Lead[],
  enrichedSelected: [] as boolean[],
  // Saved contacts tab.
  lists: null as ApolloList[] | null,
  listNames: [] as string[],
  contactKeywords: "",
  contacts: null as ContactsResponse | null,
  contactsSelected: [] as boolean[],
  // Emails already sent to the Lead Hub in this tab.
  exported: [] as string[],
});

export function Apollo() {
  const [s, set] = store.useStore();
  const [config, setConfig] = useState<Config | null>(null);
  const [busy, setBusy] = useState<"" | "search" | "enrich" | "lists" | "contacts" | "export">("");
  const [notice, setNotice] = useState<Notice | null>(null);

  useEffect(() => {
    callApi<Config>("apollo", "config")
      .then(setConfig)
      .catch((e) => setNotice({ kind: "error", text: `Could not reach the Apollo module: ${(e as Error).message}` }));
  }, []);

  async function run<T>(kind: typeof busy, work: () => Promise<T>, failure: string): Promise<T | undefined> {
    setNotice(null);
    setBusy(kind);
    try {
      return await work();
    } catch (e) {
      setNotice({ kind: "error", text: `${failure}: ${(e as Error).message}` });
    } finally {
      setBusy("");
    }
  }

  // ---- Search ---------------------------------------------------------------

  async function search(page: number) {
    const result = await run("search", () => callApi<SearchResponse>("apollo", "people/search", {
      titles: splitCommas(s.titles),
      seniorities: s.seniorities,
      person_locations: splitPlaces(s.personLocations),
      organization_locations: splitPlaces(s.orgLocations),
      employee_ranges: s.sizes,
      domains: splitCommas(s.domains),
      keywords: s.keywords.trim() || null,
      page,
      per_page: PER_PAGE,
    }), "Apollo search failed");
    if (result) set({ results: result });
  }

  const people = s.results?.people ?? [];
  const enrichedIds = new Set(s.enriched.map((l) => l.apollo_person_id));
  const togglePeople = (ids: string[], on: boolean) =>
    set((st) => ({ picked: on ? [...new Set([...st.picked, ...ids])] : st.picked.filter((id) => !ids.includes(id)) }));
  const maxEnrich = config?.max_enrich_per_request ?? 50;

  async function revealEmails() {
    const ids = s.picked.filter((id) => !enrichedIds.has(id));
    if (!ids.length) {
      setNotice({ kind: "warning", text: "Tick the people whose emails you want first." });
      return;
    }
    if (ids.length > maxEnrich) {
      setNotice({ kind: "warning", text: `You can reveal at most ${maxEnrich} emails at a time. Untick ${ids.length - maxEnrich}.` });
      return;
    }
    if (!window.confirm(
      `Reveal emails for ${ids.length} people?\n\nThis spends Apollo credits: about 1 per person ` +
      `(up to ${ids.length}). People Apollo can't match cost nothing.`,
    )) return;
    const result = await run("enrich", () => callApi<EnrichResponse>("apollo", "people/enrich", { person_ids: ids }),
      "Revealing emails failed");
    if (!result) return;
    set((st) => {
      const known = new Set(st.enriched.map((l) => l.apollo_person_id));
      const added = result.items.filter((l) => !known.has(l.apollo_person_id));
      return {
        enriched: [...st.enriched, ...added],
        enrichedSelected: [...st.enrichedSelected, ...added.map((l) => Boolean(l.email) && !st.exported.includes(l.email!))],
        picked: st.picked.filter((id) => !ids.includes(id)),
      };
    });
    const withEmail = result.items.filter((l) => l.email).length;
    const parts = [
      `Apollo returned ${result.items.length} people, ${withEmail} with an email.`,
      result.not_found.length ? `${result.not_found.length} could not be matched.` : "",
      `Credits used: ${result.credits_consumed}.`,
    ];
    setNotice(result.error
      ? { kind: "warning", text: `${parts.join(" ")} Stopped early: ${result.error}` }
      : { kind: "success", text: parts.filter(Boolean).join(" ") });
  }

  // ---- Saved contacts ---------------------------------------------------------

  async function loadLists() {
    const result = await run("lists", () => callApi<{ items: ApolloList[] }>("apollo", "lists"), "Could not load Apollo lists");
    if (result) set({ lists: result.items });
  }

  async function loadContacts(page: number) {
    const ids = (s.lists ?? []).filter((l) => s.listNames.includes(l.name)).map((l) => l.id);
    const result = await run("contacts", () => callApi<ContactsResponse>("apollo", "contacts/search", {
      list_ids: ids, keywords: s.contactKeywords.trim() || null, page, per_page: 50,
    }), "Could not load Apollo contacts");
    if (result) {
      set((st) => ({
        contacts: result,
        contactsSelected: result.items.map((l) => Boolean(l.email) && !st.exported.includes(l.email!)),
      }));
    }
  }

  // ---- Export (both tabs) -------------------------------------------------------

  async function exportLeads(leads: Lead[], after: (sent: string[]) => void) {
    if (!leads.length) {
      setNotice({ kind: "warning", text: "Select at least one lead to export." });
      return;
    }
    if (!window.confirm(`Export ${leads.length} lead(s) to the Lead Hub?`)) return;
    const result = await run("export", () => callApi<ExportResponse>("apollo", "export-to-lead-hub", { leads }),
      "Export to the Lead Hub failed");
    if (!result) return;
    const emails = leads.map((l) => l.email!);
    set((st) => ({ exported: [...new Set([...st.exported, ...emails])] }));
    after(emails);
    setNotice({ kind: "success", text: `Exported ${result.sent} lead(s) to the Lead Hub. Exporting a lead again updates it rather than duplicating it.` });
  }

  const notConfigured = config && !config.configured;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Apollo.io"
        subtitle="Find people in Apollo's database or load contacts saved in your Apollo account, review them, and export the ones you approve to the Lead Hub."
      />

      {notConfigured && (
        <Alert kind="warning">Apollo isn&rsquo;t connected yet: set APOLLO_API_KEY on the API, then reload this page.</Alert>
      )}
      {config && !config.lead_hub_configured && (
        <Alert kind="warning">The API has no LEAD_HUB_API_URL, so leads can be reviewed but not exported yet.</Alert>
      )}

      <Tabs
        tabs={[
          { id: "search", label: "Search Apollo" },
          { id: "contacts", label: "Saved contacts" },
        ]}
        active={s.tab}
        onChange={(tab) => {
          set({ tab });
          // Lists load the first time the tab opens; "Refresh lists" reloads them.
          if (tab === "contacts" && s.lists === null && config?.configured) void loadLists();
        }}
      />

      {notice && <Alert kind={notice.kind}>{notice.text}</Alert>}

      {s.tab === "search" ? (
        <>
          <Card title="Who are you looking for?">
            <div className="space-y-4">
              <div className="grid gap-4 sm:grid-cols-2">
                <TextInput label="Job titles" hint="Comma-separated. Similar titles match too." placeholder="Owner, CPA, Practice manager"
                  value={s.titles} onChange={(titles) => set({ titles })} />
                <TextInput label="Keywords" placeholder="tax preparation"
                  value={s.keywords} onChange={(keywords) => set({ keywords })} />
                <TextInput label="Where the person is" hint="Cities, states or countries; separate with semicolons."
                  placeholder="Dallas, Texas; Austin, Texas" value={s.personLocations}
                  onChange={(personLocations) => set({ personLocations })} />
                <TextInput label="Company headquarters" hint="Separate with semicolons." placeholder="Texas, US"
                  value={s.orgLocations} onChange={(orgLocations) => set({ orgLocations })} />
                <TextInput label="Company domains" hint="Optional. Comma-separated." placeholder="example.com"
                  value={s.domains} onChange={(domains) => set({ domains })} />
              </div>
              <ChipSelect label="Seniority" options={config?.seniorities ?? []} selected={s.seniorities}
                format={formatSeniority} onChange={(seniorities) => set({ seniorities })} />
              <ChipSelect label="Company size (employees)" options={SIZES} selected={s.sizes} format={formatSize}
                onChange={(sizes) => set({ sizes })} />
              <div className="flex flex-col gap-3 border-t border-line pt-4 sm:flex-row sm:items-center sm:justify-between">
                <p className="text-sm text-muted">Searching is free. Emails are revealed only for the people you pick, and that uses credits.</p>
                <Button variant="primary" icon={Search} loading={busy === "search"} disabled={!!busy || !!notConfigured}
                  onClick={() => search(1)}>
                  Search Apollo
                </Button>
              </div>
            </div>
          </Card>

          {s.results && (
            <Card title="People found">
              <div className="space-y-4">
                <div className="grid gap-4 sm:grid-cols-4">
                  <Metric label="Matches in Apollo" value={s.results.total_entries.toLocaleString()} />
                  <Metric label="Page" value={`${s.results.page} of ${Math.max(s.results.total_pages, 1)}`} />
                  <Metric label="Picked for emails" value={s.picked.length} hint={`At most ${maxEnrich} at a time`} />
                  <Metric label="Emails revealed" value={s.enriched.length} />
                </div>
                {people.length ? (
                  <>
                    <Checkbox
                      label="Pick everyone on this page that Apollo has an email for"
                      checked={people.some((p) => p.has_email) &&
                        people.filter((p) => p.has_email && !enrichedIds.has(p.apollo_person_id))
                          .every((p) => s.picked.includes(p.apollo_person_id))}
                      onChange={(v) => togglePeople(
                        people.filter((p) => p.has_email && !enrichedIds.has(p.apollo_person_id)).map((p) => p.apollo_person_id), v)}
                    />
                    <DataTable
                      rows={people.map((p) => ({
                        name: fullName(p),
                        title: p.job_title ?? "",
                        company: p.company_name ?? "",
                        email_in_apollo: p.has_email ? "Yes" : "No",
                        status: enrichedIds.has(p.apollo_person_id) ? "Email revealed" : "",
                      }))}
                      columns={["name", "title", "company", "email_in_apollo", "status"]}
                      selected={people.map((p) => s.picked.includes(p.apollo_person_id))}
                      onSelectedChange={(shown) => set((st) => {
                        const onPage = new Set(people.map((p) => p.apollo_person_id));
                        const ticked = people.filter((_, i) => shown[i]).map((p) => p.apollo_person_id);
                        return { picked: [...st.picked.filter((id) => !onPage.has(id)), ...ticked] };
                      })}
                    />
                  </>
                ) : (
                  <Alert>No one in Apollo matches these filters.</Alert>
                )}
                <div className="flex flex-col gap-3 border-t border-line pt-4 sm:flex-row sm:items-center sm:justify-between">
                  <div className="flex gap-2">
                    <Button icon={ChevronLeft} disabled={!!busy || s.results.page <= 1} onClick={() => search(s.results!.page - 1)}>
                      Previous
                    </Button>
                    <Button icon={ChevronRight} disabled={!!busy || s.results.page >= s.results.total_pages}
                      onClick={() => search(s.results!.page + 1)}>
                      Next
                    </Button>
                  </div>
                  <Button variant="primary" icon={MailSearch} loading={busy === "enrich"} disabled={!!busy || !s.picked.length}
                    onClick={revealEmails}>
                    Reveal emails ({s.picked.length}) · uses credits
                  </Button>
                </div>
              </div>
            </Card>
          )}

          {s.enriched.length > 0 && (
            <LeadsCard
              title="Ready for the Lead Hub"
              leads={s.enriched}
              selected={s.enrichedSelected}
              exported={s.exported}
              busy={busy}
              onSelectedChange={(enrichedSelected) => set({ enrichedSelected })}
              onExport={(leads) => exportLeads(leads, (sent) =>
                set((st) => ({ enrichedSelected: st.enrichedSelected.map((v, i) => v && !sent.includes(st.enriched[i].email ?? "")) })))}
              fileName="apollo-search-leads.json"
            />
          )}
        </>
      ) : (
        <>
          <Card title="Contacts saved in Apollo">
            <div className="space-y-4">
              <div className="grid gap-4 sm:grid-cols-[2fr_1fr_auto] sm:items-end">
                <MultiSelect label="Lists" options={(s.lists ?? []).map((l) => l.name)} selected={s.listNames}
                  placeholder="All saved contacts" emptyText={s.lists === null ? "Lists not loaded" : "No contact lists in Apollo"}
                  onChange={(listNames) => set({ listNames })} />
                <TextInput label="Keywords" placeholder="Name, title, company or email" value={s.contactKeywords}
                  onChange={(contactKeywords) => set({ contactKeywords })} />
                <Button icon={RefreshCw} loading={busy === "lists"} disabled={!!busy || !!notConfigured} onClick={loadLists}>
                  Refresh lists
                </Button>
              </div>
              <div className="flex flex-col gap-3 border-t border-line pt-4 sm:flex-row sm:items-center sm:justify-between">
                <p className="text-sm text-muted">Loading saved contacts is free. Contacts without an email can&rsquo;t go to the Lead Hub.</p>
                <Button variant="primary" icon={Search} loading={busy === "contacts"} disabled={!!busy || !!notConfigured}
                  onClick={() => loadContacts(1)}>
                  Load contacts
                </Button>
              </div>
            </div>
          </Card>

          {s.contacts && (
            <LeadsCard
              title={`Contacts (page ${s.contacts.page} of ${Math.max(s.contacts.total_pages, 1)}, ${s.contacts.total_entries.toLocaleString()} in all)`}
              leads={s.contacts.items}
              selected={s.contactsSelected}
              exported={s.exported}
              busy={busy}
              showLists
              onSelectedChange={(contactsSelected) => set({ contactsSelected })}
              onExport={(leads) => exportLeads(leads, (sent) =>
                set((st) => ({ contactsSelected: st.contactsSelected.map((v, i) => v && !sent.includes(st.contacts!.items[i].email ?? "")) })))}
              fileName="apollo-contacts.json"
              pager={
                <div className="flex gap-2">
                  <Button icon={ChevronLeft} disabled={!!busy || s.contacts.page <= 1} onClick={() => loadContacts(s.contacts!.page - 1)}>
                    Previous
                  </Button>
                  <Button icon={ChevronRight} disabled={!!busy || s.contacts.page >= s.contacts.total_pages}
                    onClick={() => loadContacts(s.contacts!.page + 1)}>
                    Next
                  </Button>
                </div>
              }
            />
          )}
        </>
      )}
    </div>
  );
}

/** Leads to review, with selection, download and export. Leads without an
 * email start unticked and are never sent. */
function LeadsCard({ title, leads, selected, exported, busy, showLists, onSelectedChange, onExport, fileName, pager }: {
  title: string;
  leads: Lead[];
  selected: boolean[];
  exported: string[];
  busy: string;
  showLists?: boolean;
  onSelectedChange: (selected: boolean[]) => void;
  onExport: (leads: Lead[]) => void;
  fileName: string;
  pager?: ReactNode;
}) {
  const chosen = leads.filter((l, i) => selected[i] && l.email);
  const noEmail = leads.filter((l) => !l.email).length;
  const columns = ["name", "email", "email_status", "phone", "title", "company", "location", ...(showLists ? ["lists"] : []), "lead_hub"];
  return (
    <Card title={title}>
      <div className="space-y-4">
        {noEmail > 0 && (
          <Alert kind="warning">{noEmail} lead(s) have no email, so they can&rsquo;t be exported to the Lead Hub.</Alert>
        )}
        {leads.length ? (
          <>
            <Checkbox
              label={`Select all ${leads.length - noEmail} with an email`}
              checked={chosen.length > 0 && chosen.length === leads.length - noEmail}
              onChange={(v) => onSelectedChange(leads.map((l) => v && Boolean(l.email)))}
            />
            <DataTable
              rows={leads.map((l) => ({
                name: fullName(l),
                email: l.email ?? "",
                email_status: l.email_status ?? "",
                phone: l.phone ?? "",
                title: l.job_title ?? "",
                company: l.company_name ?? "",
                location: l.location ?? "",
                lists: l.apollo_lists.join(", "),
                lead_hub: l.email && exported.includes(l.email) ? "Exported" : "",
              }))}
              columns={columns}
              selected={selected}
              onSelectedChange={(next) => onSelectedChange(next.map((v, i) => v && Boolean(leads[i].email)))}
            />
          </>
        ) : (
          <Alert>No contacts match.</Alert>
        )}
        <div className="flex flex-col gap-3 border-t border-line pt-4 sm:flex-row sm:items-center sm:justify-between">
          {pager ?? <p className="text-sm text-muted">Leads are not saved until you export them.</p>}
          <div className="flex shrink-0 flex-wrap gap-3">
            <Button icon={Download} disabled={!chosen.length}
              onClick={() => downloadText(fileName, JSON.stringify({ leads: chosen }, null, 2), "application/json")}>
              Download JSON
            </Button>
            <Button variant="primary" icon={DatabaseZap} loading={busy === "export"} disabled={!!busy || !chosen.length}
              onClick={() => onExport(chosen)}>
              Export to Lead Hub ({chosen.length})
            </Button>
          </div>
        </div>
      </div>
    </Card>
  );
}
