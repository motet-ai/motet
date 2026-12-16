/**
 * Motet - Ops Dashboard - History Size API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     The organization's memory policy (GET and PUT /api/v1/memories/policy)
 *     for the conversation history card on Cost › Budgets, and the projects
 *     and agents the card offers for a row of their own. The form and the
 *     request body are in ``historySizeRules.ts``; the PUT sends the whole
 *     policy with only the history fields changed. A refusal raises the
 *     API's error.
 *
 * Usage:
 *     const { policy, tenant_id } = await fetchMemoryPolicy();
 *     const { projects, agents } = await fetchHistoryChoices(tenant_id);
 *     await saveHistorySize(policy, form);
 */
import { getAuthHeaders, readHttpError } from "./http";
import { historySizeUpdate, type HistorySizeForm, type MemoryPolicyDocument, type MemoryPolicyResponse } from "./historySizeRules";
import { fetchTenant } from "./tenants";

const POLICY = "/api/v1/memories/policy";

export async function fetchMemoryPolicy(): Promise<MemoryPolicyResponse> {
  const response = await fetch(POLICY, { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

export async function saveHistorySize(policy: MemoryPolicyDocument | undefined, form: HistorySizeForm): Promise<MemoryPolicyResponse> {
  const response = await fetch(POLICY, {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(historySizeUpdate(policy, form)),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/** One project or agent the card offers: its id and the name shown beside it. */
export interface HistoryChoice {
  id: string;
  name: string;
}

/** The organization's projects and the agents its people can use, for the rows' two fields. */
export async function fetchHistoryChoices(tenantId: string): Promise<{ projects: HistoryChoice[]; agents: HistoryChoice[] }> {
  const [tenant, response] = await Promise.all([
    fetchTenant(tenantId, true),
    fetch("/api/v1/agents", { headers: getAuthHeaders() }),
  ]);
  if (!response.ok) throw await readHttpError(response);
  const listed = (await response.json()) as { agents?: Array<{ qualified_id: string; display_name?: string }> };
  return {
    projects: (tenant.projects ?? []).map((project) => ({ id: project.id, name: project.name || project.id })),
    agents: (listed.agents ?? []).map((agent) => ({ id: agent.qualified_id, name: agent.display_name || agent.qualified_id })),
  };
}
