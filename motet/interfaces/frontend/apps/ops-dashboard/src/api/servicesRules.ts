/**
 * Motet - Ops Dashboard - Services rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The types of Credentials › Services (GET /api/v1/services) and the
 *     words its rows say, kept apart from React so they are unit-tested:
 *     the page's one-line intro, whose a service is and a short
 *     description with no web address ("From acme · The CRM's own API."),
 *     what a person connects it with, the first host it is sent to and how
 *     many more, what uses it grouped as Tools and Skills (as Manage's
 *     "Tools and skills" menu groups what is installed), how many people
 *     connected it, and what the organization does not allow with it (its
 *     four narrowing switches; "No limits" when none is on). It also holds
 *     the table's column widths and minimum width, so the page reads from
 *     1024 px up without breaking a word. Also the form of a token service
 *     the organization adds: its limits (exact hosts, at most five, one
 *     header format, a check on one of its hosts), what a change that moves
 *     where a token goes warns, and what removing one says. And the form
 *     of a sign-in the organization adds with its own OAuth client: its
 *     https addresses on exact hosts, its scopes, the extra authorization
 *     parameters it may send, its client, and the callback the admin
 *     registers with the provider.
 *
 * Dependencies:
 *     - none (pure TypeScript)
 *
 * Usage:
 *     serviceSubline(row, "acme")          // "From acme · The CRM's own API."
 *     takesText(row.kinds)                 // "Sign-in or token"
 *     sentToSummary(row.hosts)             // { first: "api.github.com", more: 2 }
 *     usedByGroups(row.asked_by)           // [{ label: "Tools", names: ["GitHub", "crm-tools"] }, ...]
 *     peopleText(row)                      // "4 connected, 1 needs to reconnect"
 *     narrowingTags(row.narrowed)          // [{ text: "Read only", color: "gold" }]
 *     narrowingWords(row.narrowed, "GitHub")   // what the change dialog says before saving
 *     changeLabel(row)                     // "Change Google Workspace", the Change button's accessible name
 *     hostParts("objects.githubusercontent.com")  // ["objects.", "githubusercontent.", "com"]
 *     formProblems(form, true)             // why a token service's form cannot be saved yet
 *     formBody(form, false)                // what a save and the server's preview (services.ts) are sent
 *     removalWords(removal)                // "3 people lose their connection to it, ..."
 *     signInProblems(form, true, false)    // why a sign-in's form cannot be saved yet
 *     callbackUrl(location.origin, "acme", "org_acme_crm")   // what to register with the provider
 *
 * Notes:
 *     - Run: npx tsx --test src/api/servicesRules.test.ts
 *     - A switch only narrows. "Not offered" includes the other two refusals
 *       (no agent code, no skills), so the dialog shows those as implied.
 *     - An MCP server or tools bundle the organization installed is never
 *       narrowed by these switches: the words say so where it matters.
 */

export type ServiceSource = "platform" | "organization";
export type AskerKind = "mcp_server" | "skills_bundle" | "tools_bundle";

export interface ServiceNarrowing {
  not_offered: boolean;
  read_only: boolean;
  not_for_agent_code: boolean;
  not_for_skills_bundles: boolean;
}

export interface ServiceAsker {
  kind: AskerKind;
  id: string;
  title: string;
}

/** What an organization's admin says of a token service the organization adds (POST/PUT /api/v1/services). */
export interface TokenServiceForm {
  /** The id after ``org_``; only when adding, and empty to make one from the title. */
  id?: string;
  title: string;
  description: string;
  help: string;
  hosts: string[];
  header_format: "bearer" | "named";
  header_name: string;
  check_url: string;
  account_field: string;
}

/** What an organization's admin says of a sign-in the organization adds with its own OAuth client
 *  (POST /api/v1/services/sign-ins, PUT /api/v1/services/{service}/sign-in). */
export interface SignInServiceForm {
  /** The id after ``org_``; only when adding, and empty to make one from the title. */
  id?: string;
  title: string;
  description: string;
  help: string;
  auth_url: string;
  token_url: string;
  revoke_url: string;
  scopes: string[];
  params: Record<string, string>;
  client_id: string;
  /** Written only: needed when adding and with a new client id; empty keeps the stored one. Never read back. */
  client_secret: string;
  client_auth: "client_secret_post" | "client_secret_basic";
  hosts: string[];
  header_format: "bearer" | "named";
  header_name: string;
  check_url: string;
  account_field: string;
}

/** What removing an organization's service takes with it (GET /api/v1/services/{service}/removal). */
export interface ServiceRemoval {
  service: string;
  title: string;
  people: number;
  entries: number;
  /** On a removal: entries saved after the count and removed with the service. */
  late_entries?: number;
}

export interface ServiceRow {
  service: string;
  title: string;
  description: string;
  source: ServiceSource | string;
  kinds: string[];
  hosts: string[];
  reaches: string;
  asked_by: ServiceAsker[];
  connected: number;
  needs_reconnect: number;
  narrowable: boolean;
  narrowed: ServiceNarrowing;
  narrowed_by: string;
  narrowed_at: string;
  /** True for a token service the organization added: its admin changes and removes it here. */
  editable?: boolean;
  /** For a remote MCP server's sign-in: the server, with which it changes. */
  mcp_server?: string;
  /** The definition's revision, raised when where it sends a credential changes; 0 for a platform service. */
  revision?: number;
  /** For a token service the organization added: the form it was made from. */
  form?: TokenServiceForm | null;
  /** For a sign-in the organization added: the form it was made from, with no client secret. */
  sign_in_form?: SignInServiceForm | null;
  /** For a sign-in the organization added: whether its client secret is stored. */
  client_secret_set?: boolean;
  /** For a sign-in the organization added: the redirect URLs to register with the provider. */
  callback_urls?: string[];
  /** For a sign-in the organization added: the host a person signs in at. */
  signs_in_at?: string;
  defined_by?: string;
}

export interface ServicesList {
  tenant_id: string;
  services: ServiceRow[];
  askers_known: boolean;
  people_known: boolean;
  reconnect_known: boolean;
}

/** Whether a row is a service the organization defined itself (its own definition is what the switches narrow). */
export function ownService(row: { source: string }): boolean {
  return row.source === "organization";
}

/** Whose service it is, in a few words; a remote MCP server's sign-in says so, never by the server's id. */
export function sourceText(source: string, mcpServer = ""): string {
  if (source === "organization") return mcpServer ? REMOTE_SIGN_IN : "Added by your organization";
  return "Platform service";
}

/** What a remote MCP server's sign-in says of itself, after the organization's name. */
export const REMOTE_SIGN_IN = "Sign-in for its MCP server";

/** What the Services page says under its title, in one line; the rest is behind its info icon. */
export const SERVICES_INTRO =
  "What people here can connect in their Lockbox, where each one is sent, what uses it, and what this organization allows.";

/** What the info icon beside the title says: what the page never shows, and what an admin can do here. */
export const SERVICES_MORE =
  "People connect their own accounts; nothing here shows a token or an account name. You can keep a service from "
  + "the agent's own code or from skills, hold it to reading, or add a service the platform doesn't have.";

/**
 * Whose a service is, in a word or two: the platform's, or the organization's by its name; a remote MCP server's
 * sign-in adds that it is one ("From acme · sign-in for its MCP server"), with no server id or address.
 */
export function originText(row: Pick<ServiceRow, "source" | "mcp_server">, organization: string): string {
  if (row.source !== "organization") return "Platform";
  const from = organization ? `From ${organization}` : "From your organization";
  return row.mcp_server ? `${from} · ${REMOTE_SIGN_IN.charAt(0).toLowerCase()}${REMOTE_SIGN_IN.slice(1)}` : from;
}

const DESCRIPTION_MAX = 80;

/**
 * A description short enough for a table row: its first sentence, with no web address, cut to fit. The whole
 * description is a hover away.
 */
export function shortDescription(text: string | null | undefined): string {
  const flat = (text ?? "").replace(/\bhttps?:\/\/[^\s)]+/g, "").replace(/\(\s*\)/g, "").replace(/\s+/g, " ").trim();
  if (!flat) return "";
  const first = flat.split(/(?<=[.!?])\s/)[0].trim();
  return first.length > DESCRIPTION_MAX ? `${first.slice(0, DESCRIPTION_MAX - 1).trimEnd()}…` : first;
}

/** The line under a service's name: whose it is and what it is ("From acme · The CRM's own API."). */
export function serviceSubline(
  row: Pick<ServiceRow, "source" | "mcp_server" | "description">, organization: string,
): string {
  return [originText(row, organization), shortDescription(row.description)].filter(Boolean).join(" · ");
}

// ------------------------------------------------------------------ an organization's own token service

/** The most hosts a token service may name, as the API holds it (``lockboxRules.json`` holds them equal). */
export const MAX_HOSTS = 5;
/** The part of an organization's service id after ``org_``, as the API holds it. */
export const SLUG_PATTERN = /^[a-z][a-z0-9_]{1,30}$/;
/** Headers a token never goes in: the request's framing, routing and cookies (as the API refuses them). */
export const REFUSED_HEADERS = new Set([
  "host", "cookie", "set-cookie", "connection", "content-length", "content-type", "transfer-encoding", "te",
  "trailer", "upgrade", "keep-alive", "proxy-authorization", "proxy-connection", "proxy-authenticate",
  "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via", "expect",
]);

/** A new form: Authorization: Bearer, no host yet. */
export const EMPTY_FORM: TokenServiceForm = {
  id: "", title: "", description: "", help: "", hosts: [], header_format: "bearer", header_name: "",
  check_url: "", account_field: "",
};

/** The id the API makes from a title when none is given ("Acme CRM" → "acme_crm"); "" when it cannot make one. */
export function slugFromTitle(title: string): string {
  const words = title.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").replace(/^[^a-z]+/, "");
  const cut = words.slice(0, 31).replace(/_+$/, "");
  return SLUG_PATTERN.test(cut) ? cut : "";
}

/** Why a host cannot be one of a token service's hosts; "" when it can. The API checks again, and resolves it. */
export function hostProblem(host: string): string {
  const h = host.trim();
  if (!h) return "A host is empty.";
  if (/[*?[\]]/.test(h)) return `${h} is a pattern. Name each host exactly.`;
  if (/[/:@ ]/.test(h) || h.endsWith(".")) return `${h} is not a host name. Leave out https:// and any path or port.`;
  if (h !== h.toLowerCase()) return `${h} has capital letters. Write it in lower case.`;
  const labels = h.split(".");
  if (h.length > 253 || labels.length < 2 || labels.some((l) => !/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(l))) {
    return `${h} is not a host name like api.example.com.`;
  }
  if (/^\d+$/.test(labels[labels.length - 1])) return `${h} is an address. Name the host.`;
  return "";
}

/** Every reason the form cannot be saved yet, in the order the form shows its fields. */
export function formProblems(form: TokenServiceForm, adding: boolean): string[] {
  const found: string[] = [];
  if (!form.title.trim()) found.push("Give the service a name.");
  if (adding && !(form.id?.trim() || slugFromTitle(form.title))) found.push("Give the service an id.");
  if (adding && form.id?.trim() && !SLUG_PATTERN.test(form.id.trim())) {
    found.push("An id is 2 to 31 lower-case letters, digits and underscores, starting with a letter.");
  }
  if (!form.hosts.length) found.push("Name at least one host the token is sent to.");
  if (form.hosts.length > MAX_HOSTS) found.push(`Name at most ${MAX_HOSTS} hosts.`);
  for (const host of form.hosts) {
    const why = hostProblem(host);
    if (why) found.push(why);
  }
  if (form.header_format === "named") {
    const name = form.header_name.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9-]{0,63}$/.test(name)) found.push("Name the header: letters, digits and dashes.");
    else if (REFUSED_HEADERS.has(name.toLowerCase())) found.push(`A token cannot go in the ${name} header.`);
  }
  const check = form.check_url.trim();
  if (check) {
    let url: URL | null = null;
    try { url = new URL(check); } catch { url = null; }
    if (!url || url.protocol !== "https:") found.push("The check address is an https address.");
    else if (!form.hosts.includes(url.hostname)) found.push("The check address is on one of the service's hosts.");
    else if (url.port || url.username || url.search || url.hash) found.push("The check address has no port, user or query.");
  }
  return found;
}

/** The form as the API takes it: hosts trimmed, lower case and once each; no header name with Bearer. */
export function formBody(form: TokenServiceForm, adding: boolean): TokenServiceForm {
  const hosts = [...new Set(form.hosts.map((h) => h.trim()).filter(Boolean))];
  const body: TokenServiceForm = {
    title: form.title.trim(), description: form.description.trim(), help: form.help.trim(), hosts,
    header_format: form.header_format, header_name: form.header_format === "named" ? form.header_name.trim() : "",
    check_url: form.check_url.trim(), account_field: form.check_url.trim() ? form.account_field.trim() : "",
  };
  return adding ? { ...body, id: (form.id ?? "").trim() } : body;
}

/** What the change dialog warns before a save that moves where a token goes. */
export function movedWords(title: string, connected: number): string {
  const who = connected === 1 ? "The 1 person who connected it" : connected ? `The ${connected} people who connected it`
    : "Anyone who connects it";
  return `This changes where ${title || "this service"}'s tokens are sent. ${who} will be asked to allow each use `
    + "again before anything uses it.";
}

/** What the removal confirm says: who loses a connection, and that it cannot be undone. */
export function removalWords(removal: ServiceRemoval): string {
  if (removal.people === 0) return "Nobody has connected it. This can't be undone.";
  const lose = removal.people === 1 ? "1 person loses their connection to it, and the token they saved is deleted."
      : `${removal.people} people lose their connection to it, and the tokens they saved are deleted.`;
  return `${lose} What they allowed to use it is forgotten. This can't be undone.`;
}

/** The removal button's words: how many people it disconnects. */
export function removeButton(removal: ServiceRemoval): string {
  if (removal.people === 0) return "Remove";
  return removal.people === 1 ? "Remove, disconnecting 1 person" : `Remove, disconnecting ${removal.people} people`;
}

// ------------------------------------------------------------------ a sign-in of the organization's own

/** The extra authorization parameters a sign-in may send, and the values each takes (as the API holds them). */
export const SIGN_IN_PARAMS = {
  access_type: ["online", "offline"],
  prompt: ["none", "login", "consent", "select_account"],
  include_granted_scopes: ["true", "false"],
} as const;

/** A new sign-in: Authorization: Bearer, the client in the form body, nothing named yet. */
export const EMPTY_SIGN_IN_FORM: SignInServiceForm = {
  id: "", title: "", description: "", help: "", auth_url: "", token_url: "", revoke_url: "", scopes: [], params: {},
  client_id: "", client_secret: "", client_auth: "client_secret_post", hosts: [], header_format: "bearer",
  header_name: "", check_url: "", account_field: "",
};

/** Why ``url`` cannot be one of a sign-in's addresses; "" when it can. The API checks again, and resolves it. */
export function addressProblem(url: string, what: string): string {
  const text = url.trim();
  let parsed: URL | null = null;
  try { parsed = new URL(text); } catch { parsed = null; }
  if (!parsed || parsed.protocol !== "https:") return `The ${what} is an https address.`;
  const host = parsed.hostname.replace(/^\[|\]$/g, "");
  const why = hostProblem(host);
  if (why) return `The ${what}: ${why}`;
  if (parsed.port || parsed.username || parsed.password || parsed.search || parsed.hash) {
    return `The ${what} has no port, user or query. Put extra parameters below.`;
  }
  return "";
}

/** The hosts of the sign-in's own addresses: where a person signs in and where tokens are exchanged. */
export function signInHosts(form: Pick<SignInServiceForm, "auth_url" | "token_url">): string[] {
  const found: string[] = [];
  for (const url of [form.auth_url, form.token_url]) {
    try {
      const host = new URL(url.trim()).hostname.toLowerCase();
      if (host && !found.includes(host)) found.push(host);
    } catch { /* not an address yet */ }
  }
  return found;
}

/** Why a parameter's value is not one the API takes; "" when it is. */
export function paramProblem(name: string, value: string): string {
  if (name === "audience") return /^[A-Za-z0-9._:/-]{1,200}$/.test(value) ? "" : "An audience is one word or address.";
  if (name === "prompt") {
    const words = value.split(" ");
    const ok = words.length > 0 && new Set(words).size === words.length
      && words.every((w) => (SIGN_IN_PARAMS.prompt as readonly string[]).includes(w));
    return ok ? "" : "prompt takes none, login, consent and select_account.";
  }
  const allowed = (SIGN_IN_PARAMS as Record<string, readonly string[]>)[name];
  if (!allowed) return `${name} is not a parameter a sign-in may send.`;
  return allowed.includes(value) ? "" : `${name} takes ${allowed.join(" or ")}.`;
}

/** Every reason a sign-in's form cannot be saved yet, in the order the form shows its fields. ``secretStored``:
 *  a secret is kept for the service already, so an empty one keeps it unless the client id changes. */
export function signInProblems(form: SignInServiceForm, adding: boolean, secretStored = false,
                               before?: SignInServiceForm | null): string[] {
  const found: string[] = [];
  if (!form.title.trim()) found.push("Give the service a name.");
  if (adding && !(form.id?.trim() || slugFromTitle(form.title))) found.push("Give the service an id.");
  if (adding && form.id?.trim() && !SLUG_PATTERN.test(form.id.trim())) {
    found.push("An id is 2 to 31 lower-case letters, digits and underscores, starting with a letter.");
  }
  for (const [url, what, required] of [[form.auth_url, "sign-in address", true], [form.token_url, "token address", true],
                                       [form.revoke_url, "revocation address", false]] as const) {
    if (!url.trim()) {
      if (required) found.push(`Enter the ${what}.`);
      continue;
    }
    const why = addressProblem(url, what);
    if (why) found.push(why);
  }
  for (const scope of form.scopes) {
    if (!/^[\x21\x23-\x5B\x5D-\x7E]{1,200}$/.test(scope)) found.push(`${scope} is not a scope (no spaces or quotes).`);
  }
  for (const [name, value] of Object.entries(form.params)) {
    const why = paramProblem(name, value);
    if (why) found.push(why);
  }
  if (!/^[\x21-\x7E]{1,256}$/.test(form.client_id.trim())) found.push("Enter the client id (no spaces).");
  const newClient = !!before && before.client_id.trim() !== form.client_id.trim();
  if (!form.client_secret && (adding || !secretStored || newClient)) {
    found.push(newClient ? "A new client id needs its secret." : "Enter the client secret.");
  }
  if (/[\x00-\x1f]/.test(form.client_secret)) found.push("The client secret has a line break or a control character.");
  const token = formProblems({ ...form, help: form.help, check_url: "", account_field: "" } as TokenServiceForm, false)
    .filter((why) => !why.startsWith("Give the service a name"))
    .map((why) => why.replace("the token is sent to", "the access token is sent to"));
  found.push(...token);
  const check = form.check_url.trim();
  if (check) {
    const why = addressProblem(check, "check address");
    if (why) found.push(why);
    else {
      const host = new URL(check).hostname.toLowerCase();
      if (!form.hosts.includes(host) && !signInHosts(form).includes(host)) {
        found.push("The check address is on one of the hosts, or on the sign-in's own host.");
      }
    }
  }
  return found;
}

/** The sign-in's form as the API takes it: trimmed, hosts and scopes once each, empty parameters left out. */
export function signInBody(form: SignInServiceForm, adding: boolean): SignInServiceForm {
  const unique = (items: string[]) => [...new Set(items.map((i) => i.trim()).filter(Boolean))];
  const params = Object.fromEntries(Object.entries(form.params).map(([k, v]) => [k, v.trim()]).filter(([, v]) => v));
  const body: SignInServiceForm = {
    title: form.title.trim(), description: form.description.trim(), help: form.help.trim(),
    auth_url: form.auth_url.trim(), token_url: form.token_url.trim(), revoke_url: form.revoke_url.trim(),
    scopes: unique(form.scopes), params, client_id: form.client_id.trim(), client_secret: form.client_secret,
    client_auth: form.client_auth, hosts: unique(form.hosts), header_format: form.header_format,
    header_name: form.header_format === "named" ? form.header_name.trim() : "", check_url: form.check_url.trim(),
    account_field: form.check_url.trim() ? form.account_field.trim() : "",
  };
  return adding ? { ...body, id: (form.id ?? "").trim() } : body;
}

/** What the change dialog warns before a save that moves where a sign-in goes. */
export function signInMovedWords(title: string, connected: number): string {
  const who = connected === 1 ? "The 1 person who signed in" : connected ? `The ${connected} people who signed in`
    : "Anyone who signs in";
  return `This changes where people sign in to ${title || "this service"}, or where their access is sent. ${who} `
    + "will have to sign in again before anything uses it.";
}

/** The redirect URL to register with the provider for the sign-in ``service`` (``org_<id>``) of the organization
 *  ``tenantId``, on ``origin``: the organization is in it, so a client registered for one organization never sends a
 *  code to another's address. */
export function callbackUrl(origin: string, tenantId: string, service: string): string {
  // "…" stands for a part not typed yet, and is shown as it is rather than as %E2%80%A6.
  const part = (s: string) => encodeURIComponent(s).replace(/%E2%80%A6/g, "…");
  return `${origin.replace(/\/+$/, "")}/api/v1/oauth/organizations/${part(tenantId)}/${part(service)}/callback`;
}

/** What a person connects it with. */
export function takesText(kinds: string[] | null | undefined): string {
  const k = kinds ?? [];
  const signIn = k.includes("sign_in");
  const token = k.includes("token");
  if (signIn && token) return "Sign-in or token";
  if (signIn) return "Sign-in";
  if (token) return "Token";
  return "—";
}

/** Where a service is sent, as one cell shows it: the first host, and how many more are a hover away. */
export function sentToSummary(hosts: string[] | null | undefined): { first: string; more: number } {
  const h = hosts ?? [];
  return { first: h[0] ?? "", more: Math.max(0, h.length - 1) };
}

export type UsedByGroup = { label: "Tools" | "Skills"; names: string[] };

/**
 * What uses a service, grouped as Manage's "Tools and skills" menu groups what is installed: Tools (MCP servers,
 * then tools bundles), then Skills.
 */
export function usedByGroups(askers: ServiceAsker[] | null | undefined): UsedByGroup[] {
  const named = (kinds: AskerKind[]) =>
    kinds.flatMap((kind) => (askers ?? []).filter((a) => a.kind === kind).map((a) => a.title || a.id));
  const tools = named(["mcp_server", "tools_bundle"]);
  const skills = named(["skills_bundle"]);
  return [
    ...(tools.length ? [{ label: "Tools" as const, names: tools }] : []),
    ...(skills.length ? [{ label: "Skills" as const, names: skills }] : []),
  ];
}

/** How many people connected it and how many need to reconnect. */
export function peopleText(row: Pick<ServiceRow, "connected" | "needs_reconnect">): string {
  if (!row.connected) return "Nobody yet";
  const base = `${row.connected} connected`;
  if (!row.needs_reconnect) return base;
  return `${base}, ${row.needs_reconnect} ${row.needs_reconnect === 1 ? "needs" : "need"} to reconnect`;
}

/** What the Limits cell says when the organization narrows nothing. */
export const NO_LIMITS = "No limits";

/** The row's tags for what the organization does not allow; none when every switch is off. */
export function narrowingTags(n: ServiceNarrowing | null | undefined): { text: string; color: string }[] {
  if (!n) return [];
  if (n.not_offered) return [{ text: "Not offered here", color: "red" }];
  const tags: { text: string; color: string }[] = [];
  if (n.not_for_agent_code) tags.push({ text: "Not for agent code", color: "orange" });
  if (n.not_for_skills_bundles) tags.push({ text: "Not for skills", color: "orange" });
  if (n.read_only) tags.push({ text: "Read only", color: "gold" });
  return tags;
}

/** One switch as the change dialog shows it. */
export interface NarrowingSwitch {
  key: keyof ServiceNarrowing;
  label: string;
  help: string;
}

/** The four switches, in the order the dialog lists them. */
export const NARROWING_SWITCHES: NarrowingSwitch[] = [
  {
    key: "not_offered",
    label: "Don't offer it in this organization",
    help: "People can't add it, and the agent's own code, schedules and skills can't use it. An MCP server or "
      + "tools bundle you installed that asks for it still works; uninstall it or turn it off to stop that.",
  },
  {
    key: "not_for_agent_code",
    label: "Not for the agent's own code",
    help: "Code the agent runs in a workspace, including a schedule's runs, can't act as a person with it.",
  },
  {
    key: "not_for_skills_bundles",
    label: "Not for skills",
    help: "Skills can't act as a person with it.",
  },
  {
    key: "read_only",
    label: "Read only",
    help: "The agent's own code, schedules and skills can only read with it, whatever a person allowed.",
  },
];

/** Whether a switch is implied by "not offered", which already refuses what it would. */
export function impliedByNotOffered(key: keyof ServiceNarrowing, n: ServiceNarrowing): boolean {
  return n.not_offered && key !== "not_offered";
}

/** What the dialog says the switches will do, before they are saved. */
export function narrowingWords(n: ServiceNarrowing, title: string, own = false): string {
  if (n.not_offered) {
    return `${title} won't be offered here: people can't add it, and the agent's own code, schedules and skills `
      + "can't use it. MCP servers and tools bundles you installed are not affected.";
  }
  const code = n.not_for_agent_code;
  const skills = n.not_for_skills_bundles;
  const refused = code && skills ? "the agent's own code, schedules and skills"
    : code ? "the agent's own code and schedules" : skills ? "skills" : "";
  const parts: string[] = [];
  if (refused) parts.push(`${refused} can't use ${title}`);
  if (n.read_only) {
    const who = code && skills ? "" : code ? "skills" : skills ? "the agent's own code and schedules"
      : "the agent's own code, schedules and skills";
    if (who) parts.push(`${who} can only read with it`);
  }
  if (!parts.length) return `${title} works as ${own ? "your organization" : "the platform"} defines it.`;
  const sentence = parts.join("; ");
  return `${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}. MCP servers and tools bundles you installed are not affected.`;
}

/** Whether two sets of switches differ. */
export function narrowingChanged(a: ServiceNarrowing, b: ServiceNarrowing): boolean {
  return NARROWING_SWITCHES.some(({ key }) => a[key] !== b[key]);
}

/**
 * The Services table's column widths, in pixels, and the width below which it scrolls sideways rather than
 * squeeze a column until its words break mid-word.
 */
export const SERVICES_COLUMN_WIDTHS = {
  service: 216, connect: 100, hosts: 160, used_by: 160, people: 112, limits: 160,
} as const;
export const SERVICES_TABLE_MIN_WIDTH = Object.values(SERVICES_COLUMN_WIDTHS).reduce((sum, w) => sum + w, 0);

/** The accessible name of a row's Change button: which service's switches it opens. */
export function changeLabel(row: Pick<ServiceRow, "title">): string {
  return `Change ${row.title}`;
}

/**
 * A host split after each dot, so a long name (objects.githubusercontent.com) wraps between its labels and never
 * inside one: the page puts a line-break opportunity between the parts.
 */
export function hostParts(host: string): string[] {
  return host.split(/(?<=\.)/);
}
