/**
 * Motet - Ops Dashboard - Deploy API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Typed fetch helpers for the bundle install screen on the Bundles page,
 *     over /api/v1/deploy:
 *     - GET  /api/v1/deploy/packages?tenant_id=          package versions a tenant may install, and the one it runs
 *     - GET  /api/v1/deploy/namespaces?tenant_id=        the namespaces a tenant's installed bundles use, with their bundles
 *     - GET  /api/v1/deploy?tenant_id=                   a tenant's installs (its own and the platform's shared ones)
 *     - GET  /api/v1/deploy/{bundle}/status?tenant_id=   one install with the live workers' reports
 *     - GET  /api/v1/deploy/{bundle}/history?tenant_id=  installs, upgrades and uninstalls
 *     - POST /api/v1/deploy/{bundle}/install?tenant_id=  install a publisher's version (the newest when none is named)
 *     - POST /api/v1/deploy/{bundle}/rollback?tenant_id= install a version the tenant ran before
 *     - DELETE /api/v1/deploy/{bundle}?tenant_id=        uninstall for one tenant
 *     - POST /api/v1/deploy/{bundle}/withdraw            the platform withdraws a publisher's version
 *     - POST /api/v1/deploy/skills-import/preview        what a skills package from Agent Skills folders would publish
 *     - POST /api/v1/deploy/skills-import                publish that preview (its source_digest)
 *     - GET  /api/v1/identity/me                         who the actor is (tenant, admin flags)
 *
 *     A package is (publisher, name, version): the listing has one entry per
 *     publisher and name, and every action names the entry's publisher.
 *     The install route takes one tenant per call; the screen calls it once
 *     per tenant a platform admin picks. Errors carry the API's status and
 *     its ``detail`` text, so a 403 ("A tenant's admin deploys for its own
 *     tenant ...") reaches the operator as written. Each package version
 *     and each install's catalog carry ``permissions`` and ``depends_on``,
 *     the reach the tenant admin consents to at install, and ``secrets``,
 *     the values an admin sets on the bundle (``bundleSecrets.ts``); an
 *     install carries ``needs_setup`` when a required one is not set.
 *     Each package entry and each version carry the bundle's ``type``
 *     (tools, skills, mcp or app) and ``namespace`` (the prefix of every
 *     name it registers); an empty string means the version declared none.
 *
 * Notes:
 *     Only ``tenant_id`` goes on these requests: the project scope does not
 *     narrow a registry.
 */
import { getAuthHeaders } from "./http";
import type { PrincipalLabels } from "./principals";

/**
 * What a package's code may reach beyond its own commands and tools, as its
 * manifest declared it. Named areas hold fnmatch globs ("*" is everything);
 * level areas hold one step of a ladder ("none" reaches nothing).
 */
export interface PermissionBlock {
  tools?: string[];
  commands?: string[];
  agents?: string[];
  workflows?: string[];
  credentials?: string[];
  /** The Lockbox entries of the calling person its code may use, by exact id; each person allows it first. */
  entries?: string[];
  /** The scopes each person's sign-in has to hold, for each entry the manifest names any for. */
  entry_scopes?: Record<string, string[]>;
  /** Each entry's service by its title, for the organization ("google_workspace" → "Google Workspace"). */
  entry_titles?: Record<string, string>;
  memory?: string;
  artifacts?: string;
  conversations?: string;
  models?: string;
  events?: EventPermissionBlock;
  schedules?: string;
}

/** The `events` area: may it publish, which kinds may it observe, in which scope. */
export interface EventPermissionBlock {
  publish?: boolean;
  observe?: string[];
  observe_scope?: "own" | "tenant";
  /** The events it declares, which other bundles' handlers may subscribe to. */
  publishes?: { kind: string; schema_path?: string; schema?: Record<string, unknown> | null }[];
}

/** A value an admin sets on the bundle, as its manifest's ``secrets:`` declares it. */
export interface DeclaredSecret {
  name: string;
  description?: string;
  required?: boolean;
}

/** What a skills bundle's skills, or a tools bundle's code, may reach for the tenant, as approved at install. */
export interface NetworkReach {
  mode: "none" | "hosts" | "open";
  hosts: string[];
  /** "no network", "only api.deepl.com" or "the internet". */
  text: string;
  /** Whose reach it is: a skills bundle's scripts ("skills") or a tools bundle's code ("code"). */
  subject?: "skills" | "code";
  /**
   * A skills bundle's credentials: a bundle secret the proxy sends to one host, or each person's own Lockbox
   * entry the proxy sends to its service's hosts. Its scripts never see either.
   */
  credentials?: CredentialReach[];
}

/** One credentialed upstream a skills bundle declares. */
export interface UpstreamReach {
  /** The bundle secret it sends (set on the bundle). */
  name: string;
  host: string;
  header: string;
  scheme: string;
  /** "api.deepl.com with the secret deepl (in Authorization)". */
  text: string;
}

/** One credential that names each person's own Lockbox entry, sent by the proxy to the entry's service. */
export interface EntryReach {
  name: string;
  /** The Lockbox service's id ("github") and its title ("GitHub"). */
  entry: string;
  title?: string;
  /** Whose entry: each calling person's own. */
  from: "person";
  /** What the bundle declares it needs: to read, or to read and change. */
  access: "read" | "write";
  /** The publisher's one line on what it is for. */
  description?: string;
  scopes_needed?: string[];
  /** Every host the service needs, and the ones a request carries the credential to. */
  hosts: string[];
  rule_hosts: string[];
  /** The hosts it adds to the skill's own network list. */
  adds_hosts?: string[];
  text: string;
}

/** A bundle secret delivered inside the sandbox for each command: its scripts receive the value. */
export interface DeliveredReach {
  /** The bundle secret it delivers (set on the bundle). */
  name: string;
  /** In one environment variable, or in a file whose path the variable holds. */
  delivery: "env" | "file";
  /** The variable (``env``) or the variable that holds the file's path (``path_env``). */
  env?: string;
  path_env?: string;
  /** The publisher's one line on what it is for. */
  description?: string;
  receives_secret: true;
  text: string;
}

export type CredentialReach = UpstreamReach | EntryReach | DeliveredReach;

/** The workspace a skills bundle's skills run in for the tenant, as approved at install. */
export interface WorkspaceReach {
  size_class: "small" | "medium" | "large";
  /** "1 GiB memory, 2 vCPUs, 5 GiB disk". */
  text: string;
}

/** The parts of a catalog the install screen reads. */
export interface CatalogReach {
  /** The bundle's type: tools, skills, mcp or app. */
  type?: string;
  /** The prefix of every name the bundle registers. */
  namespace?: string;
  permissions?: PermissionBlock;
  depends_on?: string[];
  secrets?: DeclaredSecret[];
  /** A skills bundle's network, or the hosts a tools bundle declares for its code; null otherwise. */
  network?: NetworkReach | null;
  /** A skills bundle's workspace size; null for any other type. */
  workspace?: WorkspaceReach | null;
}

/** One vulnerability in a hosted version's dependencies (OSV). */
export interface AuditFinding {
  package: string;
  version: string;
  id: string;
  aliases?: string[];
  fix_versions: string[];
  severity: string[];
  /** An exec image's finding: what installs the package ("requirements" or a skill script's path). */
  used_by?: string[];
}

/** A hosted version's worker image: its pin, build, and latest scheduled audit. */
export interface VersionImage {
  worker_image_ref: string;
  content_key: string;
  /** Publish found the content key in the publisher's index and reused the pin. */
  reused: boolean;
  packages: string[];
  build_findings: AuditFinding[];
  /** The latest scheduled re-audit; null until one has run. */
  audit: { at?: number; findings: AuditFinding[]; fixable: AuditFinding[] } | null;
  /** True when it is the image the tenant's installed version runs; null when the tenant runs none. */
  dependencies_unchanged: boolean | null;
}

/** The exec image publish built for a version's skill scripts: its pin, packages, build and latest scheduled audit. */
export interface ExecImageView {
  oci_image_ref: string;
  content_key: string;
  /** Publish found the content key in the publisher's index and reused the pin. */
  reused: boolean;
  packages: string[];
  build_findings: AuditFinding[];
  /** The latest scheduled re-audit; null until one has run. */
  audit: { at?: number; findings: AuditFinding[]; fixable: AuditFinding[] } | null;
}

/** A dependency's version as a package version recorded it at publish (empty when its publisher held none). */
export interface DependencyVersion {
  publisher: string;
  bundle_version: string;
  manifest_version: string;
}

export interface PackageVersion {
  bundle_version: string;
  /** The bundle's type at this version: tools, skills, mcp or app; empty when it declared none. */
  type?: string;
  /** The prefix of every name this version registers; empty when it declared none. */
  namespace?: string;
  manifest_version: string;
  published_at: number | string;
  published_by: string;
  available_to: string[];
  hosted: boolean;
  /** The runtime a tools version's bundle process runs on (python3.14, node26); null for a bundle without code. */
  runtime?: string | null;
  /** The SDK version that process speaks, as publish recorded it; null when not recorded. */
  sdk_version?: string | null;
  /** The bundle interface version that process speaks, as publish recorded it; null when not recorded. */
  interface_version?: number | null;
  permissions?: PermissionBlock;
  /** The bundles whose commands, tools, agents and workflows this version's code may call. */
  depends_on?: string[];
  /** The version of each dependency its publisher held at publish; null when it was not recorded. */
  depends_on_versions?: Record<string, DependencyVersion> | null;
  /** The secrets an admin sets on the bundle; the install form asks for them. */
  secrets?: DeclaredSecret[];
  /** A skills bundle's network at this version for the tenant, or the hosts a tools bundle declares for its code; null otherwise. */
  network?: NetworkReach | null;
  /** A skills bundle's workspace size at this version; null for any other type. */
  workspace?: WorkspaceReach | null;
  /** A hosted version's image, build and audit. */
  image?: VersionImage;
  /** An mcp version's server image: from an image or a PyPI or npm package. */
  server_image?: ServerImageView;
  /** The exec image its skill scripts run in, when publish built one. */
  exec_image?: ExecImageView;
  /** Where an imported skills package's folders came from: a repository, ref, commit and path, or an archive. */
  source?: { kind?: string; url?: string; ref?: string; commit?: string; path?: string; filename?: string; archive_sha256?: string } | null;
}

/** An mcp version's server image: where it came from, its pin, signature (an image), build (a package) and audit. */
export interface ServerImageView {
  source: { kind?: string; ref?: string; package?: string; version?: string; bin?: string };
  exec_image: string;
  signature?: { status: string; reason?: string } | null;
  content_key: string;
  reused: boolean;
  bin?: string | null;
  packages: string[];
  build_findings: AuditFinding[];
  audit: VersionImage["audit"];
}

export interface InstalledVersion {
  bundle_version: string;
  manifest_version: string;
  follow: string;
  /** Whose package the tenant runs. */
  publisher?: string;
  /** The last deploy's status; ``withdrawn`` once the publisher withdrew the version (the workers keep running it). */
  status?: string;
  /** The packages its version depends on that the organization does not run. */
  missing_dependencies?: string[];
}

/** A version its publisher withdrew: kept in the listing so it is not published or installed again. */
export interface WithdrawnVersion {
  bundle_version: string;
  manifest_version?: string;
  reason?: string;
  at?: number | string;
  by?: string;
}

/** One entry per (publisher, name): a tenant may be offered the same name by two publishers. */
export interface PackageRow {
  bundle_id: string;
  publisher: string;
  /** The newest version's type: tools, skills, mcp or app. */
  type?: string;
  /** The newest version's namespace. */
  namespace?: string;
  /** Newest first. */
  versions: PackageVersion[];
  /** The tenant's install when it runs this publisher's package; null otherwise, or when no tenant is listed for. */
  installed: InstalledVersion | null;
  /** The publisher whose package the tenant runs under this name instead; a tenant holds one install per name. */
  blocked_by?: string | null;
  /** The versions this publisher withdrew; the platform admin's listing (and the publisher's own) shows them. */
  withdrawn?: WithdrawnVersion[];
}

export interface PackagesResponse {
  tenant_id: string | null;
  packages: PackageRow[];
  total: number;
}

/** One installed bundle in a namespace. */
export interface NamespaceBundle {
  bundle_id: string;
  type: string;
  publisher: string;
  bundle_version: string;
}

/** A namespace the tenant's installed bundles use, the publishers whose bundles are in it, and those bundles. */
export interface NamespaceEntry {
  namespace: string;
  publishers: string[];
  bundles: NamespaceBundle[];
}

export interface NamespacesResponse {
  tenant_id: string;
  namespaces: NamespaceEntry[];
  total: number;
}

export interface WorkerBundleState {
  bundle_version: string;
  status: string;
  commands: string[];
  tools: string[];
  loaded_at: string | number;
  generation: string;
  error?: string;
}

export interface InstallSummary {
  bundle_id: string;
  owner?: string;
  publisher?: string;
  shared?: boolean;
  follow?: string;
  bundle_version?: string;
  manifest_version?: string;
  status?: string;
  deployed_at?: string | number;
  deploy_job_id?: string;
  catalog?: CatalogReach;
  /** The workers that hold it: filled for a platform admin only. */
  worker_state?: Record<string, WorkerBundleState>;
  /** One state for the organization: installed, starting, or failed (``state_error`` says why). */
  state?: string;
  state_error?: string;
  /** True when the tenant has not set a required secret; null when it could not be read. */
  needs_setup?: boolean | null;
  missing_secrets?: string[];
  /** The class (and a tools package's count) its seats run on; null for an app. */
  seats?: { size_class: string; count?: number } | null;
  /** The packages its version depends on that the organization does not run. */
  missing_dependencies?: string[];
}

export interface InstallsResponse {
  bundles: InstallSummary[];
  total: number;
}

export interface BundleStatus {
  bundle_id: string;
  bundle_version: string;
  bundle_ref: string;
  manifest_version: string;
  tenant_id: string;
  publisher: string;
  shared: boolean;
  follow: string;
  status: string;
  deployed_at: string | number;
  targeting: Record<string, unknown>;
  deploy_job_id: string;
  catalog?: CatalogReach;
  /** The workers that hold it: filled for a platform admin only. */
  worker_state: Record<string, WorkerBundleState>;
  /** One state for the organization: installed, starting, or failed (``state_error`` says why). */
  state?: string;
  state_error?: string;
}

export interface HistoryEntry {
  /** install, upgrade, rollback, uninstall, or withdrawn (the version the tenant ran was withdrawn by its publisher). */
  event: string;
  at: number;
  by: string;
  bundle: string;
  owner: string;
  /** Why the version was withdrawn, on a ``withdrawn`` entry. */
  reason?: string;
  bundle_version?: string;
  manifest_version?: string;
  follow?: string;
  status?: string;
  publisher?: string;
  shared?: boolean;
  deploy_job_id?: string;
}

export interface HistoryResponse {
  bundle_id: string;
  history: HistoryEntry[];
  total: number;
  /** The name and email the directory knows for each entry's ``by``; an id it does not know is absent. */
  principals?: PrincipalLabels;
}

export interface DeployResult {
  deploy_job_id: string;
  bundle_id: string;
  tenant_id?: string;
  publisher?: string;
  bundle_version?: string;
  manifest_version?: string;
  status: string;
  /** A deploy's worker breakdown; absent on a withdrawal, which tells no worker. */
  acked_workers?: string[];
  failed_workers?: string[];
  pending_workers?: string[];
  note?: string;
  /** An install with its dependencies: each package it installed first. */
  dependencies_installed?: { bundle_id: string; publisher: string; manifest_version?: string; tenant_ids: string[] }[];
  /** An uninstall with its dependents: each package it also uninstalled, and for whom. */
  removed_with?: { bundle_id: string; uninstalled_for: string[]; deploy_status: string }[];
  /** A withdrawal: why, the tenants still running the version, and the tenants whose unused copy went. */
  reason?: string;
  running?: string[];
  copies_removed?: string[];
  /** A withdrawal: the tenants whose unused copy stays, because their data store did not wake. */
  copies_kept?: string[];
}

export interface Identity {
  id?: string | null;
  tenant_id?: string | null;
  project_id?: string | null;
  roles?: string[];
  /** motet-admin in the operator organization: acts for every tenant */
  is_platform_admin?: boolean;
  /** Administers its own tenant (tenant-admin, or a platform admin) */
  is_tenant_admin?: boolean;
}

/** An API refusal or failure, with the status and the ``detail`` the API sent. */
export class DeployApiError extends Error {
  status: number;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "DeployApiError";
    this.status = status;
  }
}

async function readError(response: Response): Promise<DeployApiError> {
  let detail = `HTTP ${response.status}: ${response.statusText}`;
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body?.detail === "string" && body.detail) {
      detail = body.detail;
    } else if (body?.detail !== undefined) {
      detail = JSON.stringify(body.detail);
    }
  } catch {
    // Not a JSON body; keep the status line.
  }
  return new DeployApiError(response.status, detail);
}

export async function request<T>(url: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: { ...getAuthHeaders(), ...(init.headers as Record<string, string> | undefined) },
  });
  if (!response.ok) {
    throw await readError(response);
  }
  return (await response.json()) as T;
}

export function withTenant(path: string, tenantId: string | null | undefined, extra?: Record<string, string>): string {
  const params = new URLSearchParams(extra);
  if (tenantId) params.set("tenant_id", tenantId);
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

const bundlePath = (bundleId: string, suffix = ""): string =>
  `/api/v1/deploy/${encodeURIComponent(bundleId)}${suffix}`;

export function fetchPackages(tenantId: string | null): Promise<PackagesResponse> {
  return request<PackagesResponse>(withTenant("/api/v1/deploy/packages", tenantId));
}

/** The namespaces ``tenantId``'s installed bundles use; a platform admin must name a tenant. */
export function fetchNamespaces(tenantId: string | null): Promise<NamespacesResponse> {
  return request<NamespacesResponse>(withTenant("/api/v1/deploy/namespaces", tenantId));
}

export function fetchInstalls(tenantId: string | null): Promise<InstallsResponse> {
  return request<InstallsResponse>(withTenant("/api/v1/deploy", tenantId));
}

export function fetchBundleStatus(bundleId: string, tenantId: string | null): Promise<BundleStatus> {
  return request<BundleStatus>(withTenant(bundlePath(bundleId, "/status"), tenantId));
}

export function fetchBundleHistory(bundleId: string, tenantId: string | null): Promise<HistoryResponse> {
  return request<HistoryResponse>(withTenant(bundlePath(bundleId, "/history"), tenantId));
}

/** Install ``publisher``'s package (the newest version when ``bundleVersion`` is empty) for one tenant;
 * ``withDependencies`` also installs the packages it depends on that the tenant does not run (without it they
 * refuse the install). */
export function installPackage(bundleId: string, tenantId: string | null, bundleVersion = "", publisher = "",
  withDependencies = false): Promise<DeployResult> {
  return request<DeployResult>(withTenant(bundlePath(bundleId, "/install"), tenantId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bundle_version: bundleVersion, publisher, ...(withDependencies ? { with_dependencies: true } : {}) }),
  });
}

export function rollbackBundle(bundleId: string, tenantId: string | null, bundleVersion: string, publisher = ""): Promise<DeployResult> {
  return request<DeployResult>(withTenant(bundlePath(bundleId, "/rollback"), tenantId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bundle_version: bundleVersion, publisher }),
  });
}

/** Uninstall for one tenant; ``publisher`` limits it to the owners that run that publisher's package, and
 * ``withDependents`` also uninstalls the installed packages that depend on it (without it they refuse it). */
export function uninstallBundle(bundleId: string, tenantId: string | null, publisher = "", withDependents = false): Promise<DeployResult> {
  const extra: Record<string, string> = {};
  if (publisher) extra.publisher = publisher;
  if (withDependents) extra.with_dependents = "true";
  return request<DeployResult>(withTenant(bundlePath(bundleId), tenantId, extra), {
    method: "DELETE",
  });
}

/** An installed package's seats for the organization (GET/PUT /api/v1/deploy/{bundle}/seats). */
export interface BundleSeats {
  bundle_id: string;
  tenant_id: string;
  /** The class its seats run in now. */
  size_class: string;
  /** The organization's choice; "" leaves it to the platform. */
  chosen_size_class: string;
  /** The version's resources.min_size; "" for none. */
  min_size: string;
  /** The classes the organization may choose (at or above the minimum, within the plan, offered on this stack). */
  size_classes: string[];
  plan_max_size_class: string;
  /** A tools package: how many seats run, the choice, and the most it may choose. */
  count?: number;
  chosen_count?: number | null;
  max_seats?: number;
  instances_restarted?: boolean;
}

export function fetchBundleSeats(bundleId: string, tenantId: string | null): Promise<BundleSeats> {
  return request<BundleSeats>(withTenant(bundlePath(bundleId, "/seats"), tenantId));
}

/** The organization's whole seat choice: an empty class and no count are the platform's. */
export function saveBundleSeats(bundleId: string, tenantId: string | null,
  body: { size_class: string; count?: number | null }): Promise<BundleSeats> {
  return request<BundleSeats>(withTenant(bundlePath(bundleId, "/seats"), tenantId), {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}

/** The platform withdraws one of ``publisher``'s versions; tenants running it keep running, marked withdrawn. */
/** One schedule an installed app package declares, as the organization runs it. */
export interface DeclaredSchedule {
  name: string;
  description: string;
  target: string;
  data: Record<string, unknown>;
  cron: string | null;
  interval_seconds: number | null;
  timezone: string | null;
  until: string | null;
  max_runs: number | null;
  run_as: string | null;
  enabled: boolean;
  /** The organization's changes: cron or interval_seconds, timezone, paused. */
  override: { cron?: string; interval_seconds?: number; timezone?: string; paused?: boolean };
  schedule_id: string | null;
  /** active, paused, or missing (its schedule could not be created; the deploy result says why). */
  status: string;
  next_run: string | null;
}

export interface DeclaredSchedules {
  bundle_id: string;
  tenant_id: string;
  project: string;
  schedules: DeclaredSchedule[];
}

export function fetchDeclaredSchedules(bundleId: string, tenantId: string | null): Promise<DeclaredSchedules> {
  return request<DeclaredSchedules>(withTenant(`/api/v1/deploy/${encodeURIComponent(bundleId)}/schedules`, tenantId));
}

export function saveDeclaredSchedules(bundleId: string, tenantId: string | null,
  body: { project?: string; overrides?: Record<string, DeclaredSchedule["override"]> }): Promise<DeclaredSchedules> {
  return request<DeclaredSchedules>(withTenant(`/api/v1/deploy/${encodeURIComponent(bundleId)}/schedules`, tenantId), {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}

export function withdrawVersion(bundleId: string, body: { bundle_version: string; publisher: string; reason: string }): Promise<DeployResult> {
  return request<DeployResult>(bundlePath(bundleId, "/withdraw"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function fetchIdentity(): Promise<Identity> {
  return request<Identity>("/api/v1/identity/me");
}

/** One skill a skills import would publish: its folder, license, scripts' packages and what it needs. */
export interface SkillsImportSkill {
  name: string;
  folder: string;
  renamed: boolean;
  description: string;
  license: string;
  license_files: string[];
  requires_bins: string[];
  links: string[];
  broken_links: { file: string; target: string }[];
  scripts: { path: string; dependencies: string[]; requires_python: string; problems: string[] }[];
}

/** A lint finding on an imported skill; an ``error`` makes publish refuse it. */
export interface SkillsImportLintFinding {
  file: string;
  line: number;
  message: string;
  severity: string;
}

/** What a skills import would publish (POST /api/v1/deploy/skills-import/preview). */
export interface SkillsImportPreview {
  bundle_id: string;
  passed: boolean;
  source_digest: string;
  lint: SkillsImportLintFinding[];
  preview: {
    bundle: { name: string; namespace: string; version: string };
    skills: SkillsImportSkill[];
    skipped: { folder: string; reason: string }[];
    source: Record<string, string>;
    stack: string;
  };
}

/** Preview a skills package made from Agent Skills folders (a git repository or a zip archive, as form fields). */
export function previewSkillsImport(form: FormData): Promise<SkillsImportPreview> {
  return request<SkillsImportPreview>("/api/v1/deploy/skills-import/preview", { method: "POST", body: form });
}

/** Publish exactly what a preview showed: the form names the preview's ``source_digest``. */
export function publishSkillsImport(form: FormData): Promise<DeployResult> {
  return request<DeployResult>("/api/v1/deploy/skills-import", { method: "POST", body: form });
}

/** Root of every deploy query key; invalidate it after an action. */
export const DEPLOY_QUERY_KEY = ["deploy"] as const;
export const IDENTITY_QUERY_KEY = ["identity", "me"] as const;

export const packagesQueryKey = (tenantId: string | null) => [...DEPLOY_QUERY_KEY, "packages", tenantId] as const;
export const namespacesQueryKey = (tenantId: string | null) => [...DEPLOY_QUERY_KEY, "namespaces", tenantId] as const;
export const installsQueryKey = (tenantId: string | null) => [...DEPLOY_QUERY_KEY, "installs", tenantId] as const;
export const statusQueryKey = (bundleId: string, tenantId: string | null) =>
  [...DEPLOY_QUERY_KEY, "status", bundleId, tenantId] as const;
export const historyQueryKey = (bundleId: string, tenantId: string | null) =>
  [...DEPLOY_QUERY_KEY, "history", bundleId, tenantId] as const;
