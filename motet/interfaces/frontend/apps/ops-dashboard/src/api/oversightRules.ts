/**
 * Motet - Ops Dashboard - Tool policy and approval rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     The shapes of the tool policy (``/api/v1/tool-policy``) and approvals
 *     (``/api/v1/approvals``) as Manage reads them, and the pure rules the
 *     Tool policy and Approvals pages use (and the provider tools setting's
 *     shape): where a rule or an approver
 *     applies in words, a tool pattern's validity, a request's status and
 *     who decides it, a duration in words, and an approver's edited
 *     arguments parsed from the text boxes (only those that changed, never
 *     a command the person decides). The approval shapes are shared with
 *     Chat Explorer (``@motet/ui-common/types``). A rule on ``core.device_shell`` may
 *     name a command pattern and ``ask`` (the person whose device it is
 *     decides).
 *
 * Usage:
 *     ruleWhere(rule)                       // "project default, agent core.default"
 *     toolPatternProblem("mcp github")      // a message, or null
 *     commandPatternProblem("core.device_shell", "", "ask")   // ask needs a command pattern
 *     decidersText(approval)                // "The person decides, then approvers"
 *     editsFrom(calls, texts)               // { edits } or { error }
 *
 * Notes:
 *     - Tested by ``oversightRules.test.ts`` (``npm test``).
 */
import type { ApprovalCall, ApprovalView } from "@motet/client";
import type { PrincipalLabels } from "./principals";

export type {
  ApprovalCall,
  ApprovalDetail,
  ApprovalShell,
  ApprovalStatus,
  ApprovalView,
} from "@motet/client";

export type Effect = "allow" | "ask" | "approve" | "deny";

/** The one tool whose rules may name a command pattern. */
export const COMMAND_TOOL = "core.device_shell";

export interface ToolRule {
  rule_id: string;
  tool: string;
  effect: Effect;
  /** A command pattern on core.device_shell: the rule applies to the commands it matches. */
  command?: string | null;
  project_id?: string | null;
  agent_id?: string | null;
  note: string;
  created_by: string;
  created_at: string;
}

export interface ToolRuleList {
  rules: ToolRule[];
  principals: PrincipalLabels;
}

export interface ToolRuleCreate {
  tool: string;
  effect: Effect;
  command?: string | null;
  project_id?: string | null;
  agent_id?: string | null;
  note?: string;
}

export interface Approver {
  grant_id: string;
  principal_id: string;
  project_id?: string | null;
  agent_id?: string | null;
  assigned_by: string;
  assigned_at: string;
}

export interface ApproverList {
  approvers: Approver[];
  principals: PrincipalLabels;
}

export interface ApprovalList {
  approvals: ApprovalView[];
  principals: PrincipalLabels;
}

export interface ApprovalMetrics {
  days: number;
  approved: number;
  rejected: number;
  expired: number;
  pending: number;
  approval_rate?: number | null;
  median_seconds?: number | null;
  p90_seconds?: number | null;
}

export type ProviderToolMode = "denied" | "allowed";

export interface ProviderToolSetting {
  setting_id: string;
  mode: ProviderToolMode;
  project_id?: string | null;
  agent_id?: string | null;
  created_by: string;
  created_at: string;
}

export interface ProviderToolSettings {
  mode: ProviderToolMode;
  default_mode: ProviderToolMode;
  settings: ProviderToolSetting[];
  principals: PrincipalLabels;
}

export const EFFECT_LABELS: Record<Effect, string> = {
  allow: "Allow",
  ask: "Asks the person",
  approve: "Needs approval",
  deny: "Deny",
};

/** Who decides a request, in words. */
export function decidersText(a: Pick<ApprovalView, "deciders" | "person_decided_by">): string {
  switch (a.deciders) {
    case "person":
      return "The person decides (a command on their device)";
    case "person_then_approvers":
      return a.person_decided_by ? "The person approved; approvers decide now" : "The person decides, then approvers";
    case "person_or_approvers":
      return "The person or an approver decides";
    default:
      return "Approvers decide";
  }
}

/** Whether an approver may edit this request's arguments: never a command the person decides. */
export function approverEdits(a: Pick<ApprovalView, "deciders">): boolean {
  return a.deciders !== "person" && a.deciders !== "person_then_approvers";
}

/** Why a command pattern cannot go with this rule, or null when it can (the API checks the same). */
export function commandPatternProblem(tool: string, command: string, effect: Effect): string | null {
  const value = command.trim();
  if (!value) return effect === "ask" ? `Ask applies to a command pattern on ${COMMAND_TOOL}: name the command.` : null;
  if (tool.trim() !== COMMAND_TOOL) return `Only a rule on ${COMMAND_TOOL} names a command pattern.`;
  if (value.length > 200 || /[\r\n]/.test(value)) return "A command pattern is one line of at most 200 characters.";
  return null;
}

export const STATUS_LABELS: Record<string, string> = {
  pending: "Waiting",
  approved: "Approved",
  rejected: "Rejected",
  expired: "Expired",
};

/** Where a rule or an approver applies, in words. */
export function ruleWhere(scope: { project_id?: string | null; agent_id?: string | null }): string {
  const project = scope.project_id ? `project ${scope.project_id}` : "every project";
  return scope.agent_id ? `${project}, agent ${scope.agent_id}` : project;
}

const META_TOOLS = new Set(["core.tool_call", "core.tools_search", "core.tools_list"]);
const PATTERN = /^(\*|[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*(\.\*)?)$/;

/** Why a tool pattern cannot be a rule, or null when it can (the API checks the same). */
export function toolPatternProblem(pattern: string): string | null {
  const value = pattern.trim();
  if (!PATTERN.test(value)) return "Name a tool (mcp.github.create_issue), a group (mcp.github.*) or every tool (*).";
  if (META_TOOLS.has(value)) return `${value} finds or dispatches other tools; a rule on it would apply to every tool.`;
  return null;
}

/** A duration in seconds, in words: "40 s", "12 min", "3 h". */
export function durationText(seconds?: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 90) return `${Math.round(seconds)} s`;
  if (seconds < 90 * 60) return `${Math.round(seconds / 60)} min`;
  return `${Math.round(seconds / 3600)} h`;
}

/** The arguments an approver changed, parsed from each waiting call's text; an error names the call that is not JSON. */
export function editsFrom(
  calls: ApprovalCall[],
  texts: Record<string, string>,
): { edits: Record<string, Record<string, unknown>> } | { error: string } {
  const edits: Record<string, Record<string, unknown>> = {};
  for (const call of calls) {
    if (!call.gated) continue;
    const text = texts[call.tool_call_id];
    if (text === undefined) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      return { error: `The arguments of ${call.tool_name} are not valid JSON.` };
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { error: `The arguments of ${call.tool_name} must be a JSON object.` };
    }
    if (JSON.stringify(parsed) !== JSON.stringify(call.parameters)) {
      edits[call.tool_call_id] = parsed as Record<string, unknown>;
    }
  }
  return { edits };
}
