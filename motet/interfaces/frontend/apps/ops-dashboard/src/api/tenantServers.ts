/**
 * Motet - Ops Dashboard - Tenant MCP Servers API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Typed fetch helpers for an organization's own MCP servers, remote (a
 *     URL) or image (a stdio server run from an image by digest), over
 *     /api/v1/mcp/tenant-servers (tenant-admin; a platform admin names the
 *     organization with ?tenant_id=):
 *     - GET    /tenant-servers                     the organization's servers, changes, people connected, and
 *                                                  the seat classes its plan allows
 *     - POST   /tenant-servers/probe               what a URL asks for (none, key, oauth and where)
 *     - POST   /tenant-servers/{id}/sign-in        set up an OAuth server's sign-in (client chosen there)
 *     - POST   /tenant-servers/review-listing      every tool the server lists, raw, with changes marked
 *                                                  (an image server: a draft version is published and listed)
 *     - PUT    /tenant-servers/{id}                turn it on (or a new review): publish the reviewed version
 *     - POST   /tenant-servers/{id}/key            replace a key server's key
 *     - DELETE /tenant-servers/{id}                remove it, its key or sign-in and members' tokens
 *     - POST   /tenant-servers/import              an MCP Registry server.json read into add choices
 *     - POST   /tenant-servers/resolve-image       an image's digest and the program it declares
 *     and whether the admin's own account is connected (their lockbox
 *     entry for the server's sign-in, /api/v1/lockbox/entries/org_{id}). Connecting it is
 *     ``connectInPopup`` from ``@motet/client``.
 *
 * Notes:
 *     Errors are ``DeployApiError`` with the API's status and ``detail``;
 *     409 from sign-in means the provider registers no clients (enter one).
 */
import { request, withTenant, type AuditFinding } from "./deploy";
import type { McpSizeClass } from "./sizeClasses";

/** ``token``: each person's own token, from their lockbox (a catalog server that acts as each caller). */
export type ServerAuth = "none" | "key" | "oauth" | "token";
export type ServerKind = "remote" | "image";
/** The seat an image or package server runs in (``sizeClasses.MCP_SIZE_CLASSES``, up to the plan's largest). */
export type SizeClass = McpSizeClass;

/** A PyPI or npm package the platform builds a server's image from. */
export interface ServerPackage {
  registry: "pypi" | "npm";
  name: string;
  /** One exact version. */
  version: string;
  /** The package's executable to run; its only one, or the one named after it, when empty. */
  bin: string;
}

/** What a package server's publish built: its packages, their audit findings and the executable it runs. */
export interface ServerBuild {
  packages: string[];
  findings: AuditFinding[];
  bin?: string;
  reused?: boolean;
}

/** How a server in its own seat runs: an image by digest and the program it starts, or a package. */
export interface ServerImage {
  /** The image by digest; empty for a package. */
  ref: string;
  package?: ServerPackage | null;
  /** What a package server's publish built. */
  build?: ServerBuild | null;
  signed_by?: { identity: string; issuer: string } | null;
  command: string;
  args: string[];
  env: Record<string, string>;
  key_env: string;
  size_class: SizeClass;
  /** What its publish recorded of the image's signature. */
  signature?: { status: "verified" | "signed" | "unsigned" | "unchecked"; reason?: string } | null;
}
export type ToolState = "offered" | "off" | "unfit";
export type ToolRule = "approve" | "none";
export type ChangeKind = "new" | "removed" | "schema_changed" | "description_changed";

export interface SignInSummary {
  issuer: string;
  scopes: string[];
  client: "metadata_document" | "dynamic" | "manual" | string;
  revocation?: boolean;
  /** The Lockbox entry a person connects the server's sign-in under (``org_<server>``). */
  entry?: string;
}

export interface ProbeResult {
  auth: ServerAuth;
  tools: ListedTool[];
  oauth: SignInSummary | null;
}

export interface ListedTool {
  name: string;
  title?: string | null;
  description: string;
  inputSchema: Record<string, unknown>;
  annotations?: Record<string, unknown> | null;
  unfit?: string | null;
  change?: Exclude<ChangeKind, "removed"> | null;
}

export interface ReviewedTool {
  name: string;
  title?: string | null;
  description: string;
  inputSchema: Record<string, unknown>;
  annotations?: Record<string, unknown> | null;
  state: ToolState;
  rule: ToolRule;
}

export interface TenantServer {
  server_id: string;
  version: string;
  kind: ServerKind;
  url: string;
  image: ServerImage | null;
  auth: ServerAuth;
  key_header: string;
  visibility: Share;
  lifecycle_duration: Lifetime;
  tools: ReviewedTool[];
  enabled: boolean;
  key_stored: boolean;
  sign_in: Record<string, unknown> | null;
  connected: number | null;
  changes: Partial<Record<ChangeKind, string[]>> | null;
  /** True when the organization trusts it to change its tools while it runs. */
  trust_changes?: boolean;
  /** Whether the server may ask a person a question while one of its tools runs. */
  questions?: boolean;
  /** The seat classes it may run in under the organization's plan, smallest first. */
  size_classes?: SizeClass[];
  /** The largest seat class the organization's plan allows. */
  plan_max_size_class?: string;
}

/** The organization's own servers, and the seat classes a server it adds may run in. */
export interface TenantServerList {
  servers: TenantServer[];
  size_classes?: SizeClass[];
  plan_max_size_class?: string;
}

/** Who shares one instance of a server: the organization, each project, or each person in a project. */
export type Share = "tenant" | "project" | "user";
/** How long an instance lives: shared and released when idle, or one per conversation. */
export type Lifetime = "idle_timeout" | "conversation";

export interface ListingRequest {
  server_id: string;
  kind: ServerKind;
  url: string;
  image?: ServerImage;
  auth: ServerAuth;
  key?: string;
  key_header?: string;
}

export interface TurnOnRequest {
  kind: ServerKind;
  url: string;
  image?: ServerImage;
  auth: ServerAuth;
  key?: string;
  key_header?: string;
  visibility: Share;
  lifecycle_duration: Lifetime;
  tools: ReviewedTool[];
  description?: string;
  /** Whether the organization trusts it to change its tools while it runs; kept when omitted. */
  trust_changes?: boolean;
  /** Whether the server may ask a person a question while one of its tools runs. */
  questions?: boolean;
}

/** One way to add the server a server.json describes, as the drawer's form would hold it. */
export interface ImportChoice {
  kind: ServerKind;
  label: string;
  supported: boolean;
  why_not: string;
  url: string;
  auth: ServerAuth;
  key_header: string;
  image: ServerImage | null;
  needs: string[];
}

export interface ImportResult {
  name: string;
  title: string;
  description: string;
  version: string;
  suggested_id: string;
  choices: ImportChoice[];
}

export interface ResolvedImage {
  ref: string;
  digest: string;
  tag: string;
  command: string;
  args: string[];
}

export interface ManualClient {
  client_id: string;
  client_secret?: string;
  token_endpoint_auth_method?: "client_secret_basic" | "client_secret_post" | "none";
}

const base = "/api/v1/mcp/tenant-servers";
const one = (serverId: string, suffix = "") => `${base}/${encodeURIComponent(serverId)}${suffix}`;
const json = (method: string, body: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export async function listTenantServers(tenantId: string | null): Promise<TenantServerList> {
  const found = await request<TenantServerList>(withTenant(base, tenantId));
  return { ...found, servers: found.servers ?? [] };
}

export function probeTenantServer(tenantId: string | null, url: string): Promise<ProbeResult> {
  return request<ProbeResult>(withTenant(`${base}/probe`, tenantId), json("POST", { url }));
}

export function setUpSignIn(
  tenantId: string | null, serverId: string, url: string, client?: ManualClient,
): Promise<SignInSummary> {
  return request<SignInSummary>(withTenant(one(serverId, "/sign-in"), tenantId), json("POST", { url, ...client }));
}

export function reviewListing(
  tenantId: string | null, body: ListingRequest,
): Promise<{ tools: ListedTool[]; removed: string[] }> {
  return request(withTenant(`${base}/review-listing`, tenantId), json("POST", body));
}

export function turnOnTenantServer(tenantId: string | null, serverId: string, body: TurnOnRequest): Promise<TenantServer> {
  return request<TenantServer>(withTenant(one(serverId), tenantId), json("PUT", body));
}

export function importServerJson(tenantId: string | null, serverJson: unknown): Promise<ImportResult> {
  return request<ImportResult>(withTenant(`${base}/import`, tenantId), json("POST", { server_json: serverJson }));
}

export function resolveImage(tenantId: string | null, ref: string): Promise<ResolvedImage> {
  return request<ResolvedImage>(withTenant(`${base}/resolve-image`, tenantId), json("POST", { ref }));
}

export function setTenantServerKey(tenantId: string | null, serverId: string, key: string): Promise<TenantServer> {
  return request<TenantServer>(withTenant(one(serverId, "/key"), tenantId), json("POST", { key }));
}

export function removeTenantServer(tenantId: string | null, serverId: string): Promise<Record<string, unknown>> {
  return request(withTenant(one(serverId), tenantId), { method: "DELETE" });
}

/** Whether the signed-in admin has connected their own account to a server's sign-in (its entry, ``signInEntry``). */
export async function connectedHere(entry: string): Promise<boolean> {
  const found = await request<{ state?: string }>(`/api/v1/lockbox/entries/${encodeURIComponent(entry)}`);
  return found.state === "connected";
}
