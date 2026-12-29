/**
 * Motet - Ops Dashboard - Bundle type, namespace and publisher rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     How the Bundles page reads a bundle's type, namespace and publisher.
 *     A bundle has one type (tools, skills, mcp or app) and a namespace, the
 *     prefix of every name it registers; one publisher's bundles share it.
 *     Whose a bundle is depends on who looks: the organization in the
 *     header's own, the platform's, or another publisher's. The Namespaces
 *     tab lists each namespace once with its bundles beneath it.
 *
 * Usage:
 *     publisherSource("acme", "acme").label        // "own"
 *     publisherSource("platform", "acme").label    // "platform"
 *     publisherSource("vendor", "acme").label      // "third party"
 *     publisherName("platform")                     // "Motet"
 *     bundleTypeColor("mcp")                        // "cyan"
 *     namespaceTableRows(response.namespaces)       // one row per bundle, the namespace spanning its rows
 *     dependentsOf("shop-tools", installs)          // ["shop"]: what an uninstall of it also removes
 *     dependenciesToInstall("shop", ["shop-tools"], installedNames, packages, "platform")  // what Install adds
 *     publishedWith(version.depends_on_versions)     // "shop-tools 0.5.0", or "" when not recorded
 *     runtimeDetail(version)                         // "SDK 0.9.0 · interface 1"; "" for a version without a runtime
 *     credentialLine(version.network.credentials[0]) // the install screen's line for one credential of a skills bundle
 *     entryScopesLines(block.entry_scopes, block.entry_titles)   // a tools bundle's lines for its entries' scopes
 *     peopleAccounts(block, version.network)         // "What it reaches" › People's accounts: service, level, reason
 *     networkLine(version.network)                   // its hosts as chips, or "No network" / "The internet"
 *     workspaceLine(version.workspace)               // "Medium: 1 GiB memory, ... Counts in your seat budget while it runs."
 *
 * Notes:
 *     - Run: npx tsx --test src/api/bundleRules.test.ts
 *     - Publisher and tenant ids compare without case; the platform
 *       publishes as ``platform``.
 *     - A bundle published without a type or namespace reads as "—".
 *     - A hosted version's SDK and interface version are what publish
 *       recorded; one not recorded reads as "-", never a guess.
 *     - A package's dependents are the organization's installed packages
 *       whose version names it in ``depends_on``, and theirs; the server
 *       refuses an uninstall that would leave them, unless they go too.
 *     - What an install adds mirrors the server's plan: each missing
 *       dependency from the dependent's publisher, else the one publisher
 *       listing it, at its newest listed version, and theirs in turn. The
 *       server decides; the dialog shows what it would do.
 *     - A skills bundle's credential is a bundle secret sent to one host, or
 *       each person's own Lockbox entry: that line names the hosts the
 *       credential goes to, the service, the level the bundle declares
 *       ("to read", "to read and change", the second flagged), that each
 *       person allows it once, and the hosts it adds to the skill's network.
 *       A bundle secret delivered inside the sandbox (``delivery: env |
 *       file``) says the scripts receive it, in which variable or as a file,
 *       for each command, and carries the "sees the secret" flag.
 *     - A tools bundle that names scopes for a Lockbox entry
 *       (``permissions.entries`` with ``{entry, scopes_needed}``) has one
 *       line per such entry: the scopes each person's sign-in has to hold,
 *       and that a person whose sign-in lacks one is asked to reconnect. The
 *       line names the service by its title (``entry_titles``), and by its
 *       id only when the server gave no title.
 */
import type {
  CredentialReach, DeliveredReach, DependencyVersion, EntryReach, NamespaceEntry, NetworkReach, PackageRow, PackageVersion,
  PermissionBlock, WorkspaceReach,
} from "./deploy";
import { CLASS_MIB, fmtMiB } from "./sizeClasses";

/** The publisher id the platform's own bundles carry. */
export const PLATFORM_PUBLISHER = "platform";

/** A publisher as a person reads it: the platform's is "Motet", any other by its id. */
export function publisherName(publisher: string | null | undefined): string {
  return (publisher ?? "").trim().toLowerCase() === PLATFORM_PUBLISHER ? "Motet" : publisher ?? "";
}

/** The same colors the page uses for each part in a bundle's catalog. */
const TYPE_COLORS: Record<string, string> = {
  tools: "green",
  skills: "magenta",
  mcp: "cyan",
  app: "geekblue",
};

/** The tag color for a bundle type; an unknown type is plain. */
export function bundleTypeColor(type: string | null | undefined): string {
  return TYPE_COLORS[(type ?? "").trim().toLowerCase()] ?? "default";
}

export type PublisherKind = "own" | "platform" | "third_party" | "organization";

export interface PublisherSource {
  kind: PublisherKind;
  /** The short word in the tag. */
  label: string;
  /** The sentence on hover. */
  hint: string;
  /** The tag color. */
  color: string;
}

/**
 * Whose bundle this is, from the organization in view: its own, the
 * platform's, or another publisher's. With no organization in view (a
 * platform admin's "All organizations"), a tenant's bundle is just an
 * organization's.
 */
export function publisherSource(publisher: string | null | undefined, tenantId: string | null | undefined): PublisherSource {
  const who = (publisher ?? "").trim().toLowerCase();
  const viewer = (tenantId ?? "").trim().toLowerCase();
  if (who === PLATFORM_PUBLISHER) {
    return { kind: "platform", label: "platform", hint: "Published by the platform", color: "geekblue" };
  }
  if (viewer && who === viewer) {
    return { kind: "own", label: "own", hint: `Published by ${viewer}`, color: "green" };
  }
  if (viewer) {
    return {
      kind: "third_party",
      label: "third party",
      hint: `Published by ${who || "another publisher"}, not ${viewer}`,
      color: "orange",
    };
  }
  return { kind: "organization", label: "organization", hint: `Published by the organization ${who || "—"}`, color: "default" };
}

/** One row of the Namespaces table: a bundle, under its namespace. */
export interface NamespaceTableRow {
  key: string;
  namespace: string;
  /** Rows the namespace cell spans: its bundle count on the first row, 0 on the rest. */
  namespaceRowSpan: number;
  /** The publishers whose bundles are in the namespace. */
  publishers: string[];
  bundle_id: string;
  type: string;
  publisher: string;
  bundle_version: string;
}

/** Namespaces by name, each bundle by id under it, the namespace cell spanning its bundles. */
export function namespaceTableRows(namespaces: NamespaceEntry[] | null | undefined): NamespaceTableRow[] {
  const rows: NamespaceTableRow[] = [];
  const sorted = [...(namespaces ?? [])].sort((a, b) => a.namespace.localeCompare(b.namespace));
  for (const entry of sorted) {
    const publishers = [...(entry.publishers ?? [])];
    const bundles = [...(entry.bundles ?? [])].sort(
      (a, b) => a.bundle_id.localeCompare(b.bundle_id) || a.publisher.localeCompare(b.publisher),
    );
    if (bundles.length === 0) {
      rows.push({
        key: `${entry.namespace}/`,
        namespace: entry.namespace,
        namespaceRowSpan: 1,
        publishers,
        bundle_id: "",
        type: "",
        publisher: "",
        bundle_version: "",
      });
      continue;
    }
    bundles.forEach((bundle, index) => {
      rows.push({
        key: `${entry.namespace}/${bundle.publisher}/${bundle.bundle_id}`,
        namespace: entry.namespace,
        namespaceRowSpan: index === 0 ? bundles.length : 0,
        publishers,
        bundle_id: bundle.bundle_id,
        type: bundle.type ?? "",
        publisher: bundle.publisher ?? "",
        bundle_version: bundle.bundle_version ?? "",
      });
    });
  }
  return rows;
}

/** What a seat choice commits, in the install screen's words: "up to 2 seats of 2 GiB while it runs". */
export function seatsCommitment(sizeClass: string, count: number | null | undefined): string {
  const mib = CLASS_MIB[sizeClass];
  if (!mib) return "";
  const n = Math.max(1, count ?? 1);
  return n > 1 ? `up to ${n} seats of ${fmtMiB(mib)} while it runs` : `a seat of ${fmtMiB(mib)} while it runs`;
}

/** What one MCP server instance commits for its lifetime: one per conversation names the conversation. */
export function mcpInstanceCommitment(sizeClass: string, lifetime: string | null | undefined): string {
  const mib = CLASS_MIB[sizeClass];
  if (!mib) return "";
  const per = lifetime === "conversation" ? "per active conversation" : "per running instance";
  return `a seat of ${fmtMiB(mib)} ${per}, counted in your seat budget`;
}

/** An installed package as the dependency rules read it: its name and its version's ``depends_on``. */
export interface InstalledDependencies {
  bundle_id: string;
  depends_on?: string[] | null;
}

/** The installed packages that depend on ``bundleId``, directly or through another; by name, ``bundleId`` excluded. */
export function dependentsOf(bundleId: string, installed: InstalledDependencies[]): string[] {
  const leaving = new Set([bundleId.toLowerCase()]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const pkg of installed) {
      const name = pkg.bundle_id.toLowerCase();
      if (leaving.has(name)) continue;
      if ((pkg.depends_on ?? []).some((dep) => leaving.has(dep.toLowerCase()))) {
        leaving.add(name);
        grew = true;
      }
    }
  }
  leaving.delete(bundleId.toLowerCase());
  return [...leaving].sort();
}

/** A package an install adds because the one installed depends on it; ``problem`` when it cannot be added. */
export interface DependencyToInstall {
  bundle_id: string;
  publisher: string;
  version: PackageVersion | null;
  problem?: string;
}

/** The packages installing ``bundleId`` (whose version names ``dependsOn``) would add, given the names the
 * organization runs and the listing it may install from; the order they are found in. */
export function dependenciesToInstall(
  bundleId: string,
  dependsOn: string[] | null | undefined,
  installedNames: Iterable<string>,
  packages: PackageRow[],
  publisher: string,
): DependencyToInstall[] {
  const have = new Set([...installedNames].map((n) => n.toLowerCase()));
  have.add(bundleId.toLowerCase());
  const out: DependencyToInstall[] = [];
  const queue: Array<{ name: string; from: string }> = (dependsOn ?? []).map((name) => ({ name: name.toLowerCase(), from: publisher }));
  while (queue.length) {
    const { name, from } = queue.shift()!;
    if (have.has(name)) continue;
    have.add(name);
    const rows = packages.filter((p) => p.bundle_id.toLowerCase() === name && p.versions.length);
    const row = rows.find((p) => p.publisher === from) ?? (rows.length === 1 ? rows[0] : undefined);
    if (!row) {
      out.push({
        bundle_id: name, publisher: "", version: null,
        problem: rows.length ? `offered by ${rows.map((p) => p.publisher).join(", ")}: install it first, naming the publisher` : "no publisher offers it",
      });
      continue;
    }
    const version = row.versions[0];
    const isMcp = (version.type || row.type) === "mcp";
    out.push({ bundle_id: name, publisher: row.publisher, version, ...(isMcp ? { problem: "an MCP server: add it from MCP servers first" } : {}) });
    for (const dep of version.depends_on ?? []) queue.push({ name: dep.toLowerCase(), from: row.publisher });
  }
  return out;
}

/** What a version was published with, "shop-tools 0.5.0, crm (none held)"; "" when nothing was recorded. */
export function publishedWith(recorded: Record<string, DependencyVersion> | null | undefined): string {
  return Object.entries(recorded ?? {})
    .map(([name, held]) => `${name} ${held.manifest_version || held.bundle_version.slice(0, 12) || "(none held)"}`)
    .join(", ");
}

/** A hosted version's SDK and interface version, "SDK 0.9.0 · interface 1" ("-" for one not recorded); "" without a runtime. */
export function runtimeDetail(v: Pick<PackageVersion, "runtime" | "sdk_version" | "interface_version">): string {
  if (!v.runtime) return "";
  const shown = (value: string | number | null | undefined) => (value === null || value === undefined || value === "" ? "-" : String(value));
  return `SDK ${shown(v.sdk_version)} · interface ${shown(v.interface_version)}`;
}

/** "a", "a and b", "a, b and c". */
function listed(names: string[]): string {
  return names.length <= 1 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** Whether a credential names each person's own Lockbox entry, not a secret of the bundle. */
export function isEntryReach(credential: CredentialReach): credential is EntryReach {
  return typeof (credential as EntryReach).entry === "string" && (credential as EntryReach).entry !== "";
}

/** Whether a credential is a bundle secret delivered inside the sandbox, which its scripts receive. */
export function isDeliveredReach(credential: CredentialReach): credential is DeliveredReach {
  const delivery = (credential as DeliveredReach).delivery;
  return delivery === "env" || delivery === "file";
}

/**
 * The install screen's line for one credential of a skills bundle, whether it is worth the admin's eye (a person's
 * entry the bundle may change things with is), and whether its scripts receive the secret (a delivered one does).
 */
export function credentialLine(credential: CredentialReach): { text: string; wide: boolean; holdsSecret?: boolean } {
  if (isDeliveredReach(credential)) {
    const variable = (credential.delivery === "file" ? credential.path_env : credential.env) ?? "";
    const where = credential.delivery === "file" ? `as a file whose path is in $${variable}` : `in $${variable}`;
    const note = (credential.description ?? "").trim();
    const text = `Its skills' scripts receive your secret ${credential.name}, ${where}, for each command they run`
      + (note ? `. Its publisher says: "${note}"` : "");
    return { text, wide: false, holdsSecret: true };
  }
  if (!isEntryReach(credential)) {
    const text = `Its skills call ${credential.host} with your secret ${credential.name} (in ${credential.header}); the scripts never see it`;
    return { text, wide: false };
  }
  const write = credential.access !== "read";
  const sentTo = credential.rule_hosts?.length ? credential.rule_hosts : credential.hosts ?? [];
  const adds = credential.adds_hosts ?? [];
  const note = (credential.description ?? "").trim();
  const text =
    `Its skills call ${listed(sentTo)} as each person, with their own ${credential.title || credential.entry} entry, `
    + `${write ? "to read and change" : "to read"}; each person allows it once; the scripts never see it`
    + (adds.length ? `. It adds ${listed(adds)} to what its skills reach` : "")
    + (note ? `. Its publisher says: "${note}"` : "");
  return { text, wide: write };
}

/** A tools bundle's install lines for the scopes its Lockbox entries need (``permissions.entry_scopes``): one per
 * entry that names any, in entry order. */
export function entryScopesLines(
  entryScopes: Record<string, string[]> | null | undefined,
  titles?: Record<string, string> | null,
): string[] {
  return Object.entries(entryScopes ?? {})
    .map(([entry, scopes]) => [entry, (scopes ?? []).map((s) => String(s).trim()).filter(Boolean)] as const)
    .filter(([, scopes]) => scopes.length > 0)
    .map(([entry, scopes]) =>
      `Needs each person's ${entryTitle(entry, titles)} sign-in to grant ${listed(scopes)}; a person whose sign-in lacks one is asked to reconnect`);
}

/** A Lockbox entry as people read it: its service's title, else its id. */
export function entryTitle(entry: string, titles?: Record<string, string> | null): string {
  return String(titles?.[entry] ?? "").trim() || entry;
}

// ------------------------------------------------------------------ "What it reaches", in three labeled lines

/** One person's account a package acts with: the service, the level it declares, and the publisher's reason. */
export interface PersonAccount {
  entry: string;
  title: string;
  /** What a skills bundle declares it does with the account; null for a tools bundle, whose code decides. */
  access: "read" | "write" | null;
  /** The publisher's one line on what it is for, as they wrote it; "" when they gave none. */
  reason: string;
  /** True when the package's code receives the token (a tools bundle); a skills bundle's scripts never see it. */
  codeSeesToken: boolean;
}

/** What the people's accounts line says once, under the services: who allows it and who sees the token. */
export const ACCOUNTS_SCRIPTS_NEVER_SEE = "Each person allows it once; its scripts never see the token.";
export const ACCOUNTS_CODE_RECEIVES = "Each person allows it once; its code receives the token.";

/** A level as a pill reads it. */
export function levelPill(access: "read" | "write"): "Read only" | "Read and write" {
  return access === "read" ? "Read only" : "Read and write";
}

/**
 * The people's accounts a package acts with: each Lockbox entry a skills bundle's credentials name (with its
 * declared level and the publisher's reason), then each entry a tools bundle's code may use. One entry once.
 */
export function peopleAccounts(
  block: Pick<PermissionBlock, "entries" | "entry_titles"> | null | undefined,
  network: Pick<NetworkReach, "credentials"> | null | undefined,
): PersonAccount[] {
  const found: PersonAccount[] = [];
  const seen = new Set<string>();
  for (const credential of network?.credentials ?? []) {
    if (!isEntryReach(credential) || seen.has(credential.entry)) continue;
    seen.add(credential.entry);
    found.push({
      entry: credential.entry, title: credential.title || credential.entry,
      // A level the screen does not know is read as the wider one.
      access: credential.access === "read" ? "read" : "write",
      reason: (credential.description ?? "").trim(), codeSeesToken: false,
    });
  }
  for (const entry of block?.entries ?? []) {
    const id = String(entry).trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    found.push({ entry: id, title: entryTitle(id, block?.entry_titles), access: null, reason: "", codeSeesToken: true });
  }
  return found;
}

/** The Network line: the hosts as chips, or what it reaches in words when it names none ("No network"). */
export function networkLine(
  network: Pick<NetworkReach, "mode" | "hosts"> | null | undefined,
): { hosts: string[]; words: string; open: boolean } | null {
  if (!network) return null;
  if (network.mode === "open") return { hosts: [], words: "The internet", open: true };
  if (network.mode === "none" || !(network.hosts ?? []).length) return { hosts: [], words: "No network", open: false };
  return { hosts: network.hosts, words: "", open: false };
}

/** The Workspace line: its size class and what it holds, and that a running workspace counts in the seat budget. */
export function workspaceLine(workspace: Pick<WorkspaceReach, "size_class" | "text"> | null | undefined): string {
  if (!workspace) return "";
  const size = workspace.size_class.charAt(0).toUpperCase() + workspace.size_class.slice(1);
  return `${size}: ${workspace.text}. Counts in your seat budget while it runs.`;
}

/**
 * Who a publish installs for: the organization in scope, or every one ("*") when a platform admin has
 * all of them in scope. Undefined for an organization's own admin, whose publish is always for its own.
 */
export function publishTargeting(tenantId: string | null, platformAdmin: boolean): { tenant_ids: string[] } | undefined {
  if (tenantId) return { tenant_ids: [tenantId] };
  return platformAdmin ? { tenant_ids: ["*"] } : undefined;
}

/** The words a publish button ends with, for the same choice as ``publishTargeting``. */
export function publishFor(tenantId: string | null, platformAdmin: boolean): string {
  if (tenantId) return ` for ${tenantId}`;
  return platformAdmin ? " for every organization" : "";
}

/** What the list of every organization's bundles says of one install. */
export interface ListedInstall {
  bundle_id: string;
  /** Whose install it is; only in the list over every organization. */
  tenant_id?: string;
  publisher?: string;
  shared?: boolean;
}

/** Whose an install in that list is; the platform's shared install is every organization's. */
export function installedIn(row: ListedInstall): string {
  return row.shared && row.tenant_id === "platform" ? "Every organization" : row.tenant_id ?? "";
}

/**
 * Whose install Undeploy removes, and the question it asks first: the organization in scope; with every
 * one in scope, the row's own. Only the platform's shared install goes from every organization (a null
 * ``tenantId``), and only from those that run the same publisher's package. Null for a row that does not say
 * whose it is: there is nothing to undeploy it from.
 */
export function undeployOf(row: ListedInstall, scopeTenant: string | null, platformAdmin: boolean):
  { tenantId: string | null; publisher: string; question: string } | null {
  if (!platformAdmin) {
    return { tenantId: scopeTenant, publisher: "",
      question: `Remove bundle "${row.bundle_id}" from your organization? Other organizations keep theirs.` };
  }
  if (!scopeTenant && row.shared && row.tenant_id === "platform") {
    return { tenantId: null, publisher: row.publisher ?? "",
      question: `Remove bundle "${row.bundle_id}" from every organization?` };
  }
  const tenantId = scopeTenant ?? row.tenant_id;
  if (!tenantId) return null;
  return { tenantId, publisher: "",
    question: `Remove bundle "${row.bundle_id}" from ${tenantId}? Other organizations keep theirs.` };
}
