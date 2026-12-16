/**
 * Motet - Ops Dashboard - MCP Server Gallery API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Typed fetch helpers for the MCP servers an organization installs from
 *     their publishers, over /api/v1/mcp/gallery (tenant-admin; a platform
 *     admin names the organization with ?tenant_id=):
 *     - GET    /gallery         each server, the operator's first: its newest version's tools, the
 *                               instance scopes it allows, the seat classes the organization's plan
 *                               allows it, and the organization's install and any update
 *     - PUT    /gallery/{id}    install it, or its update, with the organization's review (and its key,
 *                               for a server that signs in with the organization's key)
 *     - DELETE /gallery/{id}    remove it from the organization
 *
 * Notes:
 *     Errors are ``DeployApiError`` with the API's status and ``detail``.
 */
import { request, withTenant } from "./deploy";
import type { ChangeKind, Lifetime, ListedTool, ReviewedTool, ServerAuth, Share } from "./tenantServers";

/** Who shares an instance and how long it lives. */
export interface InstanceScope {
  visibility: Share;
  lifecycle_duration: Lifetime | "permanent";
}

export interface GalleryVersion {
  version: string;
  auth: ServerAuth;
  /** True when it signs in with the organization's own key, which installing it asks for. */
  org_key?: boolean;
  /** The lockbox entry each person gives it, for a server that acts as each caller; empty otherwise. */
  person_entry?: string;
  /** The organization's entry it reads as the organization, whoever calls it; empty otherwise. */
  organization_entry?: string;
  /** It can act as each person or as the organization: the install's instance scope decides. */
  entry_choice?: boolean;
  tools: ListedTool[];
  floor: InstanceScope;
  choices: InstanceScope[];
  /** The class an instance's seat runs in before the organization chooses one. */
  size_class?: string;
}

export interface GalleryInstall {
  version: string;
  instance: Partial<InstanceScope>;
  tools_off: string[];
  approve: string[];
  follow: string;
  /** True when the organization trusts it to change its tools while it runs. */
  trust_changes?: boolean;
  /** Whether the server may ask a person a question while one of its tools runs. */
  questions?: boolean;
  /** What its running instances listed differently from the review, tool names by kind; null when nothing. */
  changes?: Partial<Record<ChangeKind, string[]>> | null;
  /** For a server that signs in with the organization's key: whether it is stored. */
  key_stored?: boolean;
  update: { version: string; changes: Partial<Record<ChangeKind, string[]>> } | null;
}

export interface GalleryServer {
  server_id: string;
  publisher: string;
  name: string;
  remote: boolean;
  newest: GalleryVersion;
  installed: GalleryInstall | null;
  /** The seat classes it may run in: at or above its minimum, up to the organization's plan's largest. */
  size_classes?: string[];
  /** The largest seat class the organization's plan allows. */
  plan_max_size_class?: string;
}

export interface GalleryInstallRequest {
  version: string;
  tools: ReviewedTool[];
  visibility?: Share;
  lifecycle_duration?: InstanceScope["lifecycle_duration"];
  /** The organization's key, for a server that signs in with one; the stored one is kept when omitted. */
  key?: string;
  /** Whether the organization trusts it to change its tools while it runs; kept when omitted. */
  trust_changes?: boolean;
  /** Whether the server may ask a person a question while one of its tools runs. */
  questions?: boolean;
}

const base = "/api/v1/mcp/gallery";
const one = (serverId: string) => `${base}/${encodeURIComponent(serverId)}`;

export async function listGallery(tenantId: string | null): Promise<GalleryServer[]> {
  const found = await request<{ servers: GalleryServer[] }>(withTenant(base, tenantId));
  return found.servers ?? [];
}

export function installGalleryServer(tenantId: string | null, serverId: string,
  body: GalleryInstallRequest): Promise<GalleryServer> {
  return request<GalleryServer>(withTenant(one(serverId), tenantId), {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}

export function removeGalleryServer(tenantId: string | null, serverId: string): Promise<Record<string, unknown>> {
  return request(withTenant(one(serverId), tenantId), { method: "DELETE" });
}
