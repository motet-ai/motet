/**
 * Motet - Ops Dashboard - Health API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Calls for an organization's health: the summary Home shows
 *     (``/api/v1/health``), each agent's numbers (``/health/agents``), who
 *     must reconnect a service (``/health/connections``) and the
 *     organization's devices (``/api/v1/devices/organization``). A refusal
 *     is raised as an ``HttpError`` with the API's message. The shapes and
 *     the pure rules are in ``healthRules.ts``, re-exported here.
 *
 * Usage:
 *     const health = await fetchHealth(scope);
 *     const { agents } = await fetchAgentsHealth(scope);
 *
 * Notes:
 *     - Each read takes the scope's organization (``tenant_id``); a platform
 *       admin on "All organizations" gets 400 and the page asks for one.
 */
import { getJson } from "./http";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { AgentsHealth, Connections, Health, OrganizationDevices } from "./healthRules";

export * from "./healthRules";

/** The health reads' query keys: one place, so a page's refetch and its query cannot drift apart. */
export const healthKeys = {
  summary: (tenantId: string | null) => ["health", "summary", tenantId] as const,
  agents: (tenantId: string | null) => ["health", "agents", tenantId] as const,
  connections: (tenantId: string | null) => ["health", "connections", tenantId] as const,
  devices: (tenantId: string | null) => ["devices", "organization", tenantId] as const,
};

export const fetchHealth = (scope: Scope) => getJson<Health>(scopedUrl("/api/v1/health", organizationScope(scope)));

export const fetchAgentsHealth = (scope: Scope, hours = 24 * 7) =>
  getJson<AgentsHealth>(scopedUrl("/api/v1/health/agents", organizationScope(scope), { hours }));

export const fetchConnections = (scope: Scope) =>
  getJson<Connections>(scopedUrl("/api/v1/health/connections", organizationScope(scope)));

export const fetchOrganizationDevices = (scope: Scope) =>
  getJson<OrganizationDevices>(scopedUrl("/api/v1/devices/organization", organizationScope(scope)));
