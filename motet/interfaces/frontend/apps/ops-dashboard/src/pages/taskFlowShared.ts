/**
 * Motet - Admin Dashboard - Task Flow Shared Types and Helpers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     Shared types, API fetch, and color/label helpers for task flow visualization.
 *     Used by TaskFlowPage (popup route) and TaskFlowGraph (React Flow diagram).
 *     Command nodes color by family (turn, analysis, model, …), not one
 *     hue per type. Live status is a chip + border: executing vs suspended.
 *     ``fetchTaskFlow`` reads the task from the audit record
 *     (``GET /api/v1/audit/tasks/{id}``): commands, the flow graph and a
 *     summary, metadata only. A node names what its step acted on (tool,
 *     workflow, model, loop round) from those fields, never from content.
 *     It throws an ``HttpError`` carrying the API's status and reason, so the
 *     page can stop on a refusal instead of retrying. ``fetchCommandDebugData``
 *     reads one command's inputs and result from the debug API, which only a
 *     developer stack serves. Both send the organization (``tenant_id``).
 */

import { getAuthHeaders, readHttpError } from "../api/http";
import { scopedUrl } from "../api/scope";
import type { Scope } from "../hooks/useScope";
import type { CommandContent } from "../api/commandContentRules";

/** One command of a task, as the audit record holds it (``AuditEvent``). */
export interface TaskFlowCommand {
  command_id: string;
  command_type: string;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  status: string;
  worker_id?: string | null;
  parent_command_id?: string | null;
  duration_ms?: number | null;
  conversation_id?: string | null;
  principal_id?: string | null;
  agent_id?: string | null;
  model_name?: string | null;
  tool_name?: string | null;
  workflow_id?: string | null;
  loop_iteration?: number | null;
  resume_epoch?: number | null;
  error_class?: string | null;
}

export interface TaskFlowSummary {
  total_duration_ms?: number;
  success_rate?: number;
  worker_distribution?: Record<string, number>;
  status?: string;
  message?: string;
}

export interface ExecutionFlowNode {
  id: string;
  type: string;
  status: string;
  worker_id?: string;
  duration_ms?: number;
  created_at?: string;
}

export interface ExecutionFlowEdge {
  source: string;
  target: string;
  type?: string;
}

export interface ExecutionFlow {
  nodes: ExecutionFlowNode[];
  edges: ExecutionFlowEdge[];
}

export interface TaskFlowData {
  task_id: string;
  tenant_id?: string | null;
  commands: TaskFlowCommand[];
  summary: TaskFlowSummary;
  execution_flow?: ExecutionFlow;
  truncated?: boolean;
}

/** The task's flow from the audit record; throws an ``HttpError`` with the API's reason when it refuses or fails. */
export async function fetchTaskFlow(taskId: string, scope: Scope): Promise<TaskFlowData> {
  const headers = getAuthHeaders();
  const response = await fetch(scopedUrl(`/api/v1/audit/tasks/${encodeURIComponent(taskId)}`, scope), { headers });
  if (!response.ok) throw await readHttpError(response);
  return await response.json();
}

/** "Show inputs and result": one command's content through the access check (GET /api/v1/audit/commands/{id}/content). */
export async function fetchCommandContent(commandId: string, scope: Scope, reason?: string): Promise<CommandContent> {
  const response = await fetch(
    scopedUrl(`/api/v1/audit/commands/${encodeURIComponent(commandId)}/content`, scope, reason ? { reason } : {}),
    { headers: getAuthHeaders() },
  );
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

export function commandStatusKey(status: string | undefined | null): string {
  return String(status || "").toLowerCase();
}

/** Dispatched or started and not yet ended (the audit record's in-flight statuses). */
export function isCommandRunning(status: string | undefined | null): boolean {
  return ["dispatched", "started"].includes(commandStatusKey(status));
}

export function isCommandSuspended(status: string | undefined | null): boolean {
  return commandStatusKey(status) === "suspended";
}

/** Live work: an executing slice or a suspended wait (not complete, not failed). */
export function isCommandInProgressStatus(status: string | undefined | null): boolean {
  return isCommandRunning(status) || isCommandSuspended(status);
}

export function getStatusColor(status: string): string {
  switch (commandStatusKey(status)) {
    case "completed":
      return "success";
    case "dispatched":
    case "started":
      return "processing";
    case "suspended":
      return "purple";
    case "failed":
      return "error";
    case "cancelled":
      return "warning";
    default:
      return "default";
  }
}

export function getResumeEpoch(
  cmd: TaskFlowCommand | null | undefined
): number | undefined {
  const raw = cmd?.resume_epoch;
  const n =
    typeof raw === "number"
      ? raw
      : typeof raw === "string"
        ? Number.parseInt(raw, 10)
        : NaN;
  if (!Number.isInteger(n) || n < 0) return undefined;
  return n;
}

/** Compact label when cmd:meta recorded a resume epoch (e.g. "epoch 2"). */
export function getResumeEpochLabel(
  cmd: TaskFlowCommand | null | undefined
): string {
  const n = getResumeEpoch(cmd);
  return n == null ? "" : `epoch ${n}`;
}

export type CommandFamily =
  | "turn"
  | "analysis"
  | "model"
  | "context"
  | "memory"
  | "tool"
  | "workflow"
  | "finalize"
  | "compose"
  | "unknown";

export interface CommandSwatch {
  fill: string;
  stroke: string;
  color: string;
}

export type CommandLiveStatus = "executing" | "suspended";

export interface CommandLiveStatusStyle {
  border: string;
  chipBg: string;
  chipFg: string;
  label: string;
}

/** Live wait vs live work — not a command-type color. */
export const COMMAND_LIVE_STATUS: Record<CommandLiveStatus, CommandLiveStatusStyle> = {
  executing: {
    border: "#2563eb",
    chipBg: "#2563eb",
    chipFg: "#fff",
    label: "executing",
  },
  suspended: {
    border: "#7c3aed",
    chipBg: "#7c3aed",
    chipFg: "#fff",
    label: "suspended",
  },
};

export function commandLiveStatus(
  cmd: TaskFlowCommand | null | undefined
): CommandLiveStatus | null {
  if (isCommandSuspended(cmd?.status)) return "suspended";
  if (isCommandRunning(cmd?.status)) return "executing";
  return null;
}

const COMMAND_FAMILY_BY_TYPE: Record<string, CommandFamily> = {
  agent_turn: "turn",
  agent_loop: "turn",
  agentic_loop: "turn",
  agent: "turn",
  conversation_analysis: "analysis",
  complexity_analysis: "analysis",
  intent_analysis: "analysis",
  tone_analysis: "analysis",
  context_analysis: "analysis",
  user_profile_analysis: "analysis",
  model_inference: "model",
  model_stream: "model",
  prepare_context: "context",
  tool_execution: "tool",
  workflow_execution: "workflow",
  finalize_turn: "finalize",
  gather: "compose",
  map: "compose",
  dispatch: "compose",
};

export function baseCommandType(typeStr: string | undefined): string {
  if (!typeStr || typeof typeStr !== "string") return typeStr || "unknown";
  return typeStr.replace(/^core\./, "") || typeStr;
}

export function resolveCommandFamily(typeStr: string | undefined): CommandFamily {
  const base = baseCommandType(typeStr);
  const exact = COMMAND_FAMILY_BY_TYPE[base];
  if (exact) return exact;
  if (base.startsWith("memory_")) return "memory";
  if (base.startsWith("model_")) return "model";
  if (base.startsWith("http_")) return "tool";
  if (base.endsWith("_analysis")) return "analysis";
  if (base.startsWith("workflow_")) return "workflow";
  return "unknown";
}

const COMMAND_FAMILY_COLORS_LIGHT: Record<CommandFamily, CommandSwatch> = {
  turn: { fill: "#1d4ed8", stroke: "#1e3a8a", color: "#fff" },
  analysis: { fill: "#c2410c", stroke: "#9a3412", color: "#fff" },
  model: { fill: "#16a34a", stroke: "#15803d", color: "#fff" },
  context: { fill: "#0891b2", stroke: "#0e7490", color: "#fff" },
  memory: { fill: "#64748b", stroke: "#475569", color: "#fff" },
  tool: { fill: "#db2777", stroke: "#be185d", color: "#fff" },
  workflow: { fill: "#ca8a04", stroke: "#a16207", color: "#fff" },
  finalize: { fill: "#7c3aed", stroke: "#6d28d9", color: "#fff" },
  compose: { fill: "#57534e", stroke: "#44403c", color: "#fff" },
  unknown: { fill: "#9ca3af", stroke: "#6b7280", color: "#fff" },
};

const COMMAND_FAMILY_COLORS_DARK: Record<CommandFamily, CommandSwatch> = {
  turn: { fill: "#60a5fa", stroke: "#93c5fd", color: "#000" },
  analysis: { fill: "#fb923c", stroke: "#fdba74", color: "#000" },
  model: { fill: "#4ade80", stroke: "#86efac", color: "#000" },
  context: { fill: "#22d3ee", stroke: "#67e8f9", color: "#000" },
  memory: { fill: "#94a3b8", stroke: "#cbd5e1", color: "#000" },
  tool: { fill: "#f472b6", stroke: "#f9a8d4", color: "#000" },
  workflow: { fill: "#facc15", stroke: "#fde047", color: "#000" },
  finalize: { fill: "#a78bfa", stroke: "#c4b5fd", color: "#000" },
  compose: { fill: "#a8a29e", stroke: "#d6d3d1", color: "#000" },
  unknown: { fill: "#9ca3af", stroke: "#d1d5db", color: "#000" },
};

export const COMMAND_FAMILY_LEGEND: { family: CommandFamily; label: string }[] = [
  { family: "turn", label: "turn (agent_turn / agent_loop)" },
  { family: "analysis", label: "analysis" },
  { family: "context", label: "prepare_context" },
  { family: "model", label: "model" },
  { family: "memory", label: "memory" },
  { family: "tool", label: "tool / http" },
  { family: "workflow", label: "workflow" },
  { family: "finalize", label: "finalize_turn" },
  { family: "compose", label: "gather / map / dispatch" },
];

export function getCommandFamilyColors(isDarkMode: boolean): Record<CommandFamily, CommandSwatch> {
  return isDarkMode ? COMMAND_FAMILY_COLORS_DARK : COMMAND_FAMILY_COLORS_LIGHT;
}

export function getCommandTypeColors(
  typeStr: string | undefined,
  isDarkMode: boolean
): CommandSwatch {
  const families = getCommandFamilyColors(isDarkMode);
  return families[resolveCommandFamily(typeStr)];
}

function isValidString(val: unknown): val is string {
  return typeof val === "string" && val.trim() !== "" && val.toLowerCase() !== "null";
}

/** 1-based agentic-loop round, or undefined if the command was not stamped. */
export function getAgenticLoopIterationNumber(
  cmd: TaskFlowCommand | null | undefined
): number | undefined {
  const raw = cmd?.loop_iteration;
  const n =
    typeof raw === "number"
      ? raw
      : typeof raw === "string"
        ? Number.parseInt(raw, 10)
        : NaN;
  if (!Number.isInteger(n) || n < 1) return undefined;
  return n;
}

/** Compact label for a stamped agentic-loop round (e.g. "iter 3"). */
export function getAgenticLoopIterationLabel(
  cmd: TaskFlowCommand | null | undefined
): string {
  const n = getAgenticLoopIterationNumber(cmd);
  return n == null ? "" : `iter ${n}`;
}

/** What a step acted on, by name: its tool, its workflow, or its model (metadata from the audit record). */
export function getCommandSubject(cmd: TaskFlowCommand | null | undefined): string {
  const baseType = baseCommandType(cmd?.command_type ?? "");
  if (baseType === "tool_execution" && isValidString(cmd?.tool_name)) return cmd.tool_name;
  if (baseType.includes("workflow") && isValidString(cmd?.workflow_id)) return cmd.workflow_id;
  if ((baseType === "model_inference" || baseType === "model_stream") && isValidString(cmd?.model_name)) {
    return cmd.model_name;
  }
  return "";
}

/**
 * Build compact multi-line label content for a command graph node.
 * Order: type, what it acted on (tool, workflow or model), duration, worker.
 * Loop round is shown by the iteration group box, not repeated on each node.
 */
export function getCommandNodeLabelLines(
  nodeType: string,
  cmd: TaskFlowCommand | null | undefined
): string[] {
  const baseType = baseCommandType(nodeType);
  const suspended = isCommandSuspended(cmd?.status);
  const running = isCommandRunning(cmd?.status);
  const duration = suspended
    ? "waiting"
    : running && (cmd?.duration_ms === undefined || cmd?.duration_ms === null)
      ? "TBD"
      : cmd?.duration_ms !== undefined && cmd.duration_ms !== null
        ? `${cmd.duration_ms}ms`
        : "";

  const lines: string[] = [nodeType || "unknown"];
  const subject = getCommandSubject(cmd);
  if (subject) lines.push(subject);
  if (duration) lines.push(duration);
  if (isValidString(cmd?.worker_id)) lines.push(cmd.worker_id);

  return lines;
}
