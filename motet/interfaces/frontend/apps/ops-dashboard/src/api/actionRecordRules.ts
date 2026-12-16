/**
 * Motet - Ops Dashboard - Action record rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     The shapes of the action record (``/api/v1/action-record``) as Manage
 *     reads them, and the pure rules the Agent actions page uses: a
 *     retention's validity, what an entry was in words, why a read was
 *     allowed in words, and the cursor of the next page.
 *
 * Usage:
 *     retentionProblem(400)        // a message, or null
 *     entryWhat(entry)             // "mcp.shop.refund on mcp.shop" or "Turn"
 *     nextBefore(entries, 50)      // the oldest created_at, or null on the last page
 *
 * Notes:
 *     - Tested by ``actionRecordRules.test.ts`` (``npm test``).
 */
import type { PrincipalLabels } from "./principals";

export const MIN_RETENTION_DAYS = 7;
export const MAX_RETENTION_DAYS = 365;
export const DEFAULT_RETENTION_DAYS = 90;

export interface RecordScope {
  scope_id: string;
  project_id?: string | null;
  agent_id?: string | null;
  retention_days: number;
  created_by: string;
  created_at: string;
}

export interface RecordScopeList {
  scopes: RecordScope[];
  /** with_reason (entries keep their content) or off (clear part only, no reviewers). */
  admin_data_access: string;
  principals: PrincipalLabels;
}

export interface Reviewer {
  grant_id: string;
  principal_id: string;
  project_id?: string | null;
  agent_id?: string | null;
  assigned_by: string;
  assigned_at: string;
}

export interface ReviewerList {
  reviewers: Reviewer[];
  principals: PrincipalLabels;
}

export interface ActionEntry {
  entry_id: string;
  principal_id: string;
  project_id: string;
  agent_id: string;
  conversation_id: string;
  task_id: string;
  command_id: string;
  command_type: string;
  tool_name: string;
  target: string;
  approval_id: string;
  status: string;
  error_class: string;
  duration_ms?: number | null;
  created_at: string;
  expires_at: string;
  content_kept: boolean;
}

export interface ActionEntryList {
  entries: ActionEntry[];
  principals: PrincipalLabels;
}

export interface ActionEntryDetail {
  entry: ActionEntry;
  data: unknown;
  outcome: unknown;
  basis: string;
}

/** Why a retention cannot be stored, or null when it can (the API checks the same). */
export function retentionProblem(days: number | null | undefined): string | null {
  if (days == null || !Number.isInteger(days)) return "Keep entries a whole number of days.";
  if (days < MIN_RETENTION_DAYS || days > MAX_RETENTION_DAYS) {
    return `Keep entries ${MIN_RETENTION_DAYS} to ${MAX_RETENTION_DAYS} days.`;
  }
  return null;
}

/** What an entry was, in words: a tool call names its tool and the system it reached; a turn is "Turn". */
export function entryWhat(entry: Pick<ActionEntry, "tool_name" | "target">): string {
  if (!entry.tool_name) return "Turn";
  return entry.target && entry.target !== entry.tool_name ? `${entry.tool_name} on ${entry.target}` : entry.tool_name;
}

export const BASIS_LABELS: Record<string, string> = {
  owner: "Your own",
  review: "As a reviewer",
  case: "Inside a case",
  reason: "With a reason",
};

/** The ``before`` cursor of the next page: the oldest entry's time, or null when this page was the last. */
export function nextBefore(entries: Pick<ActionEntry, "created_at">[], limit: number): string | null {
  if (entries.length < limit || entries.length === 0) return null;
  return entries[entries.length - 1].created_at;
}
