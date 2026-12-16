/**
 * Motet Client - Agents
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The agents the signed-in person can talk to (GET /api/v1/agents), for
 *     a picker: each agent's qualified id (what a turn's ``agent_id`` names),
 *     its name and its description. A person an organization's own identity
 *     provider signed in gets the agents allowed on that provider's surfaces.
 *
 * Dependencies:
 *     - ./access: the one request sender
 *
 * Usage:
 *     const agents = await listAgents(access);
 *     agents.filter((agent) => agent.selectable !== false)
 *
 * Notes:
 *     - Failures throw ``MotetApiError`` (user-safe message, code, retry hint)
 */

import { apiJson, type AccessSource } from "./access.ts";
import type { AgentRegistryEntry } from "../utils/agents.ts";

/** One agent as a picker shows it. */
export type AgentListing = AgentRegistryEntry & {
  description?: string;
  /** False for an agent that runs only as part of another's turn. */
  selectable?: boolean;
  /** The surfaces the agent may be used on; every surface when null or not given. */
  allowed_surface_ids?: string[] | null;
};

/** The agents the person can talk to in the request's project. */
export async function listAgents(access: AccessSource): Promise<AgentListing[]> {
  const found = await apiJson<{ agents?: AgentListing[] }>(access, "/api/v1/agents");
  return Array.isArray(found?.agents) ? found.agents : [];
}
