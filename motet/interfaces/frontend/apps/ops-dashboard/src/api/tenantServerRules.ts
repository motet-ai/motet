/**
 * Motet - Ops Dashboard - Tenant MCP Server Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The decisions behind Manage's MCP servers an organization adds,
 *     remote, from an image or from a package, kept out of the components so they are tested on
 *     their own: a server's one status word (turned off, failed to start,
 *     needs review, tools changed, running, ready), the notes beside it
 *     (instances that did not start, people who must sign in again), the
 *     sentence under the questions switch, the review rows a listing
 *     starts from, what each change kind reads as, the server id a URL, an
 *     image or a package suggests and the id rule, the words for how a server signs
 *     in (Check's sentence, Remove's confirmation), an image or package
 *     server's form: its image reference or package, arguments and environment,
 *     and the People's accounts line of a server that acts as each person.
 *
 * Usage:
 *     serverStatus(server, health)          // { word: "Needs review", tone: "warning" }
 *     failedToStart(health)                 // true: nothing of it runs and its last start did not succeed
 *     serverNotes(health)                   // ["1 person must sign in again"]
 *     questionsSentence(true)               // the sentence under the questions switch
 *     trustChangesWarning(true, false)      // the sentence under the trust switch
 *     reviewRows(listed, server?.tools)     // the rows Review starts from
 *     patchTool(rows, "delete", { rule: "approve" })  // the rows with one tool changed
 *     changeSummary(server.changes)         // "2 new, 1 parameters changed"
 *     suggestServerId("https://mcp.linear.app/mcp")   // "linear"
 *     signInEntry("supabase")               // "org_supabase": the Lockbox entry of an OAuth server's sign-in
 *     suggestPackageServerId("@acme/crm-server")      // "crm_server"
 *     signInSentence(probe.auth)            // "Needs no sign-in"
 *     imageRefProblem("ghcr.io/x/y:latest") // "Name the image by digest (name@sha256:...)"
 *     imageFormProblem(ref, command, envText) // the first thing the image form still needs, or null
 *     packageFormProblem("npm", name, version, envText) // the same for a package server
 *     parseServerJson(text)                 // { doc, problem } for a pasted server.json
 *     resolvableTag("ghcr.io/x/y:1.2")      // true: the drawer offers Resolve
 *     parseArgs("--read-only\n--region eu") // ["--read-only", "--region eu"]
 *     parseEnv("REGION=eu")                 // { env: { REGION: "eu" }, problem: null }
 *     imageFormFrom(server.image)           // the drawer's form for an image or package server
 *     imageBlockFrom(form)                  // the image block the form sends
 *     peopleAccountWords(server, server.newest, titles)   // "GitHub, each person's own"
 *
 * Notes:
 *     - Run: npx tsx --test src/api/tenantServerRules.test.ts
 *     - A first review offers every tool that fits, each running without
 *       approval; a later review keeps each tool's state and rule, and a
 *       tool new since the last review starts off.
 */
import type { GalleryServer, InstanceScope } from "./gallery";
import type {
  ChangeKind, Lifetime, ListedTool, ServerAuth, ServerImage, ServerPackage, Share, SizeClass, TenantServer, ReviewedTool,
} from "./tenantServers";

export type Tone = "success" | "warning" | "error" | "default";

/**
 * The server's row from /api/v1/mcp/servers: running, not_started, failed or disabled, why its last start
 * failed, how many of its instances did not start and how many people must sign in to it again.
 */
export interface ServerHealth {
  status: string;
  last_error?: string | null;
  disabled?: boolean;
  failed_instances?: number;
  needs_sign_in?: number;
}

const CHANGE_WORDS: Record<ChangeKind, string> = {
  new: "new since review",
  removed: "no longer listed",
  schema_changed: "parameters changed",
  description_changed: "description changed",
};

/** The status word of a server none of whose instances serves because its last start did not succeed. */
export const FAILED_TO_START = "Failed to start";

/** True when nothing of the server runs and its last start did not succeed (and nobody turned it off). */
export function failedToStart(health?: ServerHealth | null): boolean {
  return !!health && !health.disabled && health.status === "failed";
}

/** The one word a server's row shows, from its record and its row in the servers listing. */
export function serverStatus(server: TenantServer, health?: ServerHealth | null): { word: string; tone: Tone } {
  if (!server.enabled || health?.disabled) return { word: "Turned off", tone: "default" };
  // Nothing of it runs and its last start did not succeed: that comes before anything about its tools.
  if (failedToStart(health)) return { word: FAILED_TO_START, tone: "error" };
  if (changeCount(server.changes) > 0) {
    // A server trusted to change offers what it lists: its report says what changed, and nothing waits.
    return { word: server.trust_changes ? "Tools changed" : "Needs review", tone: "warning" };
  }
  if (health?.status === "running") return { word: "Running", tone: "success" };
  return { word: "Ready", tone: "success" };
}

/** What else a server's row says beside its status: instances that did not start, people who must sign in again. */
export function serverNotes(health?: ServerHealth | null): string[] {
  if (!health || health.disabled) return [];
  const notes: string[] = [];
  const failed = health.failed_instances ?? 0;
  if (failed > 0 && health.status !== "failed") {
    notes.push(failed === 1 ? "1 instance did not start" : `${failed} instances did not start`);
  }
  const people = health.needs_sign_in ?? 0;
  if (people > 0) notes.push(people === 1 ? "1 person must sign in again" : `${people} people must sign in again`);
  return notes;
}

/** The one sentence under the questions switch: what on shows a person, or what off does with a question. */
export function questionsSentence(on: boolean): string {
  return on
    ? "While one of its tools runs, the server may ask the person who called it a question. They see it in the "
      + "chat, under the server's name, and may answer or decline. The agent is not shown it."
    : "The server's questions are declined for the person. A tool that needs an answer to go on will say so.";
}

/** The one sentence under the trust switch: what on means, or what off holds the server to. */
export function trustChangesWarning(on: boolean, perPerson: boolean): string {
  if (!on) {
    return "Off: the server is held to this review. A tool it adds, or one whose parameters change, waits for "
      + "your next review.";
  }
  if (perPerson) {
    return "On: whatever a person's own server lists while it runs is offered to that person's agents at once, "
      + "without a review: tools it adds, and descriptions and parameters it changes. A tool no review read asks "
      + "an approver before it runs. The tools you turn off stay off.";
  }
  return "On: whatever this server lists while it runs is offered to agents at once, without a review: tools it "
    + "adds, and descriptions and parameters it changes. A tool no review read asks an approver before it runs. "
    + "The tools you turn off stay off.";
}

export function changeWord(kind: ChangeKind): string {
  return CHANGE_WORDS[kind] ?? kind;
}

/** How many tools changed since review (a tool counted once, whatever changed). */
export function changeCount(changes: TenantServer["changes"]): number {
  return new Set(Object.values(changes ?? {}).flat()).size;
}

/** "2 new, 1 parameters changed": each kind with its count, in a fixed order. */
export function changeSummary(changes: TenantServer["changes"]): string {
  return (Object.keys(CHANGE_WORDS) as ChangeKind[])
    .filter((kind) => (changes?.[kind] ?? []).length > 0)
    .map((kind) => `${changes?.[kind]?.length} ${kind === "new" ? "new" : CHANGE_WORDS[kind]}`)
    .join(", ");
}

/** The rows a review starts from: the listing's tools, each with its state and rule. ``previous`` is the last
 * review's rows, or null for a first review. */
export function reviewRows(listed: ListedTool[], previous?: ReviewedTool[] | null): ReviewedTool[] {
  const before = new Map((previous ?? []).map((t) => [t.name, t]));
  return listed.map((tool) => {
    const prior = before.get(tool.name);
    const fresh = !previous || (!prior && tool.change !== "new");
    let state: ReviewedTool["state"] = tool.unfit ? "unfit" : "offered";
    if (!tool.unfit && !fresh) state = prior && prior.state !== "unfit" ? prior.state : "off";
    return {
      name: tool.name,
      title: tool.title ?? null,
      description: tool.description,
      inputSchema: tool.inputSchema,
      annotations: tool.annotations ?? null,
      state,
      rule: prior?.rule ?? "none",
    };
  });
}

/** A server id from its URL's host: the name before the domain (mcp.linear.app → linear). */
export function suggestServerId(url: string): string {
  let host = "";
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch {
    return suggestImageServerId(url);
  }
  const parts = host.split(".").filter((p) => p && !["mcp", "api", "www", "server"].includes(p));
  const name = (parts.length > 1 ? parts[parts.length - 2] : parts[0] ?? "").replace(/[^a-z0-9_]/g, "_");
  const id = /^[a-z]/.test(name) ? name : `mcp_${name}`;
  return id.slice(0, 31);
}

/** The id an image reference suggests: its repository's last part (``ghcr.io/acme/crm-mcp@...`` → ``crm_mcp``). */
export function suggestImageServerId(ref: string): string {
  const repo = ref.split("@")[0].split(":")[0];
  const last = (repo.split("/").pop() ?? "").toLowerCase().replace(/[^a-z0-9_]/g, "_").replace(/_+/g, "_");
  if (!last || !ref.includes("/") && !ref.includes("@")) return "";
  const id = /^[a-z]/.test(last) ? last : `mcp_${last}`;
  return id.slice(0, 31).replace(/_+$/, "");
}

/** The id a PyPI or npm package suggests: its name without an npm scope (``@acme/crm-server`` → ``crm_server``,
 * ``mcp-server-time`` → ``mcp_server_time``); "" when nothing fits the id rule. */
export function suggestPackageServerId(name: string): string {
  const bare = name.trim().replace(/^@[^/]*\//, "");
  const last = bare.toLowerCase().replace(/[^a-z0-9_]/g, "_").replace(/_+/g, "_").replace(/^_+|_+$/g, "");
  if (!last) return "";
  const id = (/^[a-z]/.test(last) ? last : `mcp_${last}`).slice(0, 31).replace(/_+$/, "");
  return serverIdProblem(id) ? "" : id;
}

/** Why an image reference is refused here (the API also checks the registry it names), or null. */
export function imageRefProblem(ref: string): string | null {
  if (!ref.trim()) return "Name the server's image";
  if (/\s/.test(ref)) return "An image reference has no spaces";
  if (!/@sha256:[0-9a-f]{64}$/.test(ref)) return "Name the image by digest (name@sha256:...), never by tag alone";
  return null;
}

/** An image server's arguments, one per line, as given (no shell, no splitting on spaces). */
export function parseArgs(text: string): string[] {
  return text.split("\n").map((line) => line.trim()).filter(Boolean);
}

/** An image server's plain environment, ``NAME=value`` per line; a secret is its key, not a value here. */
export function parseEnv(text: string): { env: Record<string, string>; problem: string | null } {
  const env: Record<string, string> = {};
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const at = line.indexOf("=");
    const name = at > 0 ? line.slice(0, at).trim() : "";
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) return { env, problem: `"${line}" is not NAME=value` };
    env[name] = line.slice(at + 1);
  }
  return { env, problem: null };
}

/** An image or package server's form as the drawer holds it: arguments and environment as typed text. */
export interface ImageForm {
  imageRef: string;
  fromPackage: boolean;
  pkg: ServerPackage;
  command: string;
  argsText: string;
  envText: string;
  keyEnv: string;
  sizeClass: SizeClass;
}

/** The form a server's image block fills (an empty npm package, a small seat, when it has none). */
export function imageFormFrom(image: ServerImage | null | undefined): ImageForm {
  return {
    imageRef: image?.ref ?? "",
    fromPackage: Boolean(image?.package),
    pkg: image?.package ?? { registry: "npm", name: "", version: "", bin: "" },
    command: image?.command ?? "",
    argsText: (image?.args ?? []).join("\n"),
    envText: Object.entries(image?.env ?? {}).map(([name, value]) => `${name}=${value}`).join("\n"),
    keyEnv: image?.key_env ?? "",
    sizeClass: image?.size_class ?? "small",
  };
}

/** The image block a form sends: an image by digest and its program, or a package; values trimmed. */
export function imageBlockFrom(form: ImageForm): ServerImage {
  const { fromPackage, pkg } = form;
  return {
    ref: fromPackage ? "" : form.imageRef.trim(), command: fromPackage ? "" : form.command.trim(),
    ...(fromPackage ? { package: { ...pkg, name: pkg.name.trim(), version: pkg.version.trim(), bin: pkg.bin.trim() } } : {}),
    args: parseArgs(form.argsText), env: parseEnv(form.envText).env, key_env: form.keyEnv.trim(), size_class: form.sizeClass,
  };
}

/** Why an image server's form cannot go on yet (its image, its program, then its environment), or null. */
export function imageFormProblem(ref: string, command: string, envText: string): string | null {
  return imageRefProblem(ref) ?? (command.trim() ? null : "Name the program the image runs") ?? parseEnv(envText).problem;
}

/** Why a package server's form cannot go on yet (its package's name, then its exact version, then its
 * environment), or null. */
export function packageFormProblem(registry: "pypi" | "npm", name: string, version: string, envText: string): string | null {
  const exact = registry === "npm" ? /^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$/ : /^[A-Za-z0-9][A-Za-z0-9.+!_-]*$/;
  const named = registry === "npm" ? /^(@[a-z0-9][a-z0-9._~-]*\/)?[a-z0-9][a-z0-9._~-]*$/
    : /^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$/;
  if (!named.test(name.trim())) return `Name the ${registry === "npm" ? "npm" : "PyPI"} package`;
  if (!exact.test(version.trim())) return "Name one exact version of the package";
  return parseEnv(envText).problem;
}

/** A package as people read it: "npm @scope/server 1.2.0". */
export const packageLabel = (p: { registry: string; name: string; version: string }): string =>
  `${p.registry === "pypi" ? "PyPI" : "npm"} ${p.name} ${p.version}`;

/** Why a pasted server.json cannot be read, or null and the parsed object. */
export function parseServerJson(text: string): { doc: unknown; problem: string | null } {
  try {
    const doc = JSON.parse(text);
    return doc && typeof doc === "object" && !Array.isArray(doc)
      ? { doc, problem: null }
      : { doc: null, problem: "A server.json is a JSON object" };
  } catch {
    return { doc: null, problem: "This is not JSON" };
  }
}

/** Whether an image reference names a tag the drawer can resolve (no digest yet, otherwise well formed). */
export const resolvableTag = (ref: string): boolean => Boolean(ref.trim()) && !ref.includes("@") && !/\s/.test(ref);

const SIGNATURE_WORDS: Record<string, string> = {
  verified: "signature verified", signed: "signed", unsigned: "unsigned", unchecked: "signature not checked",
};

/** Where an image's recorded signature stands, in the admin's words: "signature verified". */
export const signatureWord = (status: string): string => SIGNATURE_WORDS[status] ?? status;

/** What a server's row says it is: its URL; its image and where its signature stands; or its package and its
 * build's audit. */
export function serverWhere(server: TenantServer): { text: string; tag: string | null } {
  if (server.kind !== "image" || !server.image) return { text: server.url, tag: null };
  if (server.image.package) {
    const findings = server.image.build?.findings.length ?? 0;
    return { text: packageLabel(server.image.package),
             tag: server.image.build ? (findings ? `${findings} audit findings` : "audit clean") : null };
  }
  const status = server.image.signature?.status;
  return { text: server.image.ref, tag: status ? signatureWord(status) : null };
}

const SHARE_WORDS: Record<Share, string> = {
  tenant: "One for the organization", project: "One per project", user: "One per person",
};

/** Who shares a server's instances and how long they live, in the admin's words: "One per person, per conversation". */
export function instanceWords(scope: { visibility: Share; lifecycle_duration: Lifetime | "permanent" }): string {
  const share = SHARE_WORDS[scope.visibility] ?? scope.visibility;
  if (scope.lifecycle_duration === "permanent") return `${share}, kept running`;
  return scope.lifecycle_duration === "conversation" ? `${share}, per conversation` : `${share}, released when idle`;
}

/** A gallery server's review rows for its newest version: the install's review kept, a tool new since it off. */
export function galleryRows(server: GalleryServer): ReviewedTool[] {
  const installed = server.installed;
  const added = new Set(installed?.update?.changes.new ?? []);
  const listed: ListedTool[] = server.newest.tools.map((t) => (added.has(t.name) ? { ...t, change: "new" } : t));
  if (!installed) return reviewRows(listed);
  const off = new Set(installed.tools_off);
  const approve = new Set(installed.approve);
  const before = listed.filter((t) => !added.has(t.name)).map((t): ReviewedTool => ({
    name: t.name, description: t.description, inputSchema: t.inputSchema,
    state: off.has(t.name) ? "off" : "offered",
    rule: approve.has(t.name) ? "approve" : "none",
  }));
  return reviewRows(listed, before);
}

/** The scope a gallery server's review starts from: the install's choice, else the package's own. */
export function galleryScope(server: GalleryServer): InstanceScope {
  return { ...server.newest.floor, ...(server.installed?.instance ?? {}) } as InstanceScope;
}

/** The rows with one tool's fields changed: what a review table's switch or rule select sends. */
export function patchTool(rows: ReviewedTool[], name: string, patch: Partial<ReviewedTool>): ReviewedTool[] {
  return rows.map((row) => (row.name === name ? { ...row, ...patch } : row));
}

/** Why a server id is refused by its shape, or null (the API also refuses reserved and platform ids). */
export function serverIdProblem(id: string): string | null {
  if (!id) return "Give the server an id";
  if (!/^[a-z][a-z0-9_]{1,30}$/.test(id)) {
    return "Lowercase letters, digits and underscores, starting with a letter, 2 to 31 characters";
  }
  return null;
}

/**
 * The Lockbox entry of an OAuth server's sign-in: the organization's own service ``org_<server>``
 * (``lockbox_services.remote_entry_id``). The admin connects their account, and checks it, under this id.
 */
export function signInEntry(serverId: string): string {
  return `org_${serverId}`;
}

/** How a server signs in, in the admin's words: the card's column, Check's sentence, Remove's confirmation. */
const AUTH_WORDS: Record<ServerAuth, { word: string; sentence: string; removes: string }> = {
  none: { word: "no sign-in", sentence: "Needs no sign-in", removes: "Its tools go." },
  key: { word: "a key", sentence: "Signs in with a key", removes: "Its tools go, with its key." },
  oauth: {
    word: "each person signs in",
    sentence: "Each person signs in with their own account",
    removes: "Its tools go, and every person's connection to it is deleted.",
  },
  token: {
    word: "each person's own token",
    sentence: "Each person adds their own token to their lockbox",
    removes: "Its tools go. Each person's lockbox entry stays theirs.",
  },
};

/**
 * What a gallery row says a server signs in with: the organization's key, or its sign-in kind. A server
 * that asks for each person's lockbox entry says which entry.
 */
export function gallerySignIn(version: {
  auth: string; org_key?: boolean; person_entry?: string; organization_entry?: string; entry_choice?: boolean;
}): string {
  if (version.org_key) return "your organization's key";
  if (version.entry_choice && version.organization_entry) {
    return `each person's own token, or your organization's ${version.organization_entry} token for everyone: `
      + "one instance per person acts as each person, one per project as your organization";
  }
  if (version.organization_entry) {
    return `your organization's own ${version.organization_entry} token, for everyone who uses it `
      + "(installing it lets it use that token in this project; other projects in the organization's lockbox)";
  }
  if (version.person_entry) return `each person's own token (their lockbox entry ${version.person_entry})`;
  return authWord(version.auth);
}

const authWords = (auth: string) => AUTH_WORDS[auth as ServerAuth] ?? AUTH_WORDS.none;

export const authWord = (auth: string): string => authWords(auth).word;
export const signInSentence = (auth: string): string => authWords(auth).sentence;
export const removeWhat = (auth: string): string => authWords(auth).removes;

/**
 * An MCP server's People's accounts line, as a package's "What it reaches" says it: the service each person connects
 * ("GitHub, each person's own"), or, for a server each person signs in to with no Lockbox entry named, the server's
 * own sign-in. ``titles`` names a Lockbox entry by its service's title; an entry it does not name reads as its id.
 */
export function peopleAccountWords(
  server: Pick<GalleryServer, "name">, version: { auth?: string; person_entry?: string },
  titles?: Record<string, string> | null,
): string {
  const entry = (version.person_entry ?? "").trim();
  if (entry) return `${titles?.[entry] || entry}, each person's own`;
  return version.auth === "oauth" ? `${server.name}, each person's own sign-in` : "";
}
