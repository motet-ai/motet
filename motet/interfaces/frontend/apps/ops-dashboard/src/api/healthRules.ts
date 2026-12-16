/**
 * Motet - Ops Dashboard - Health rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     The shapes of ``/api/v1/health`` (and its ``agents``, ``connections``
 *     reads, and ``/api/v1/devices/organization``) and the pure rules Home,
 *     Agents, Credentials and Devices use to say them in the admin's words:
 *     what each failure cause means, each thing that needs the admin and
 *     where to go about it, the agents' totals, a device's sandbox line.
 *
 * Usage:
 *     causeLines(health.runs)            // [{ cause: "tools", count: 2, text: "a tool failed" }]
 *     attentionLine(item)                // { text: "2 people must reconnect github", path: "/credentials" }
 *     agentTotals(health.agents)         // { turns, failed, slowest }
 *
 * Notes:
 *     - Run: npx tsx --test src/api/healthRules.test.ts
 */
import type { PrincipalLabels } from "./principals";
import { bundleStateWord, mcpStateWord } from "./vocabulary";

export type Cause = "agents" | "tools" | "files" | "handlers" | "other";

export interface AgentHealth {
  agent_id: string;
  turns: number;
  failed: number;
  median_reply_seconds: number | null;
}

export interface RunsHealth {
  total: number;
  failed: number;
  by_cause: Record<Cause, number>;
  starts: number;
  start_failures: number;
}

export interface Attention {
  kind: "connection" | "mcp_server" | "bundle" | "seat_budget" | "package_size";
  name: string;
  state: string;
  count: number;
  detail: string;
}

export interface Health {
  tenant_id: string;
  since: string;
  agents: AgentHealth[];
  runs: RunsHealth;
  approvals_waiting: number;
  attention: Attention[];
}

export interface AgentsHealth {
  tenant_id: string;
  since: string;
  agents: AgentHealth[];
}

export interface Connection {
  server_id: string;
  project_id: string;
  principal_id: string;
  since: number;
  reason: "refresh_refused" | "validation_failed" | string;
}

export interface Connections {
  tenant_id: string;
  connections: Connection[];
  principals: PrincipalLabels;
}

export interface OrganizationDevice {
  device_id: string;
  device_name: string;
  principal_id: string;
  created_at: string;
  last_connected_at: string | null;
  connected: boolean;
  sandboxed: boolean | null;
  runs_outside_sandbox: boolean;
  rule_count: number;
}

export interface OrganizationDevices {
  tenant_id: string;
  devices: OrganizationDevice[];
  principals: PrincipalLabels;
}

const CAUSE_WORDS: Record<Cause, string> = {
  agents: "an agent failed or could not start",
  tools: "a tool failed",
  files: "a file could not be read",
  handlers: "an event handler failed",
  other: "something else failed",
};

/** The failed runs' causes in the admin's words, most first; causes with none left out. */
export function causeLines(runs: RunsHealth): { cause: Cause; count: number; text: string }[] {
  return (Object.keys(CAUSE_WORDS) as Cause[])
    .map((cause) => ({ cause, count: runs.by_cause?.[cause] ?? 0, text: CAUSE_WORDS[cause] }))
    .filter((line) => line.count > 0)
    .sort((a, b) => b.count - a.count);
}

/** What one attention item asks of the admin, and the page where they act on it. */
export function attentionLine(item: Attention): { text: string; path: string } {
  if (item.kind === "connection") {
    const who = item.count === 1 ? "1 person must" : `${item.count} people must`;
    return { text: `${who} reconnect ${item.name}`, path: "/credentials" };
  }
  const detail = item.detail ? ` (${item.detail})` : "";
  if (item.kind === "seat_budget") {
    const seats = item.count === 1 ? "1 seat was" : `${item.count} seats were`;
    return { text: `${seats} refused at your seat budget this week${detail}`, path: "/cost/compute" };
  }
  if (item.kind === "package_size") {
    const ran = item.state === "out_of_memory"
      ? `${item.count === 1 ? "1 run" : `${item.count} runs`} ran out of memory`
      : "came near its memory limit";
    return { text: `Package ${item.name}: ${ran}${detail}`, path: "/cost/compute" };
  }
  if (item.kind === "mcp_server") {
    return { text: `MCP server ${item.name}: ${mcpStateWord(item.state)}${detail}`, path: "/tools/mcp-servers" };
  }
  return { text: `Bundle ${item.name}: ${bundleStateWord(item.state)}${detail}`, path: "/tools/bundles" };
}

/** Turns and failures across the organization's agents, and the slowest median reply among those that replied. */
export function agentTotals(agents: AgentHealth[]): { turns: number; failed: number; slowest: AgentHealth | null } {
  let turns = 0;
  let failed = 0;
  let slowest: AgentHealth | null = null;
  for (const agent of agents) {
    turns += agent.turns;
    failed += agent.failed;
    if (agent.median_reply_seconds !== null && (!slowest || agent.median_reply_seconds > (slowest.median_reply_seconds ?? 0))) {
      slowest = agent;
    }
  }
  return { turns, failed, slowest };
}

/** A failure rate as a whole percent, or null when nothing ran. */
export function failureRate(failed: number, total: number): number | null {
  return total > 0 ? Math.round((failed / total) * 100) : null;
}

/** How a device runs commands, in the admin's words. */
export function sandboxLine(device: Pick<OrganizationDevice, "sandboxed" | "runs_outside_sandbox">): string {
  if (device.sandboxed === null) return "not linked yet";
  if (!device.sandboxed) return "runs commands without a sandbox";
  return device.runs_outside_sandbox ? "sandboxed; may run outside it when approved" : "sandboxed";
}

/** Why a person's lockbox entry needs reconnecting, in the admin's words. */
export function reconnectReason(reason: string): string {
  if (reason === "refresh_refused") return "the service refused to renew it";
  return reason === "expired" ? "it expired" : "it no longer works";
}

/** The project part of an entry that serves every project of its owner's (the API's name for it). */
const ALL_PROJECTS = "_all";

/** Which projects a person's entry serves: all of theirs, or one project's own. */
export function entryServes(projectId: string): string {
  return !projectId || projectId === ALL_PROJECTS ? "all their projects" : `project ${projectId}`;
}
