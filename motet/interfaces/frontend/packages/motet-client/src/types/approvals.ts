/**
 * Motet Client - Approval Types
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The shapes /api/v1/approvals returns: a request (ApprovalView), its
 *     calls (ApprovalCall, with ApprovalShell for a command on the person's
 *     device and ApprovalSummary for a call in words) and a request with its calls
 *     (ApprovalDetail). Chat Explorer
 *     shows the person's own requests as cards; Manage lists and decides
 *     the organization's.
 *
 * Dependencies:
 *     - None (types-only module)
 *
 * Usage:
 *     import type { ApprovalDetail, ApprovalView } from "@motet/client";
 */

export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";

/** One approval request. */
export interface ApprovalView {
  approval_id: string;
  principal_id: string;
  project_id: string;
  agent_id: string;
  conversation_id: string;
  tool_names: string[];
  status: ApprovalStatus | string;
  created_at: string;
  expires_at: string;
  decided_by?: string | null;
  decided_at?: string | null;
  decision_note: string;
  edited: boolean;
  resume_task_id?: string | null;
  /** What it holds up: turn, subagent (its parent turn waits too) or workflow. */
  waits?: string;
  /** Who decides: approvers, person_or_approvers, person, person_then_approvers. */
  deciders?: string;
  /** Only the person decides it now. */
  awaits_person?: boolean;
  person_decided_by?: string | null;
  can_decide: boolean;
  yours: boolean;
}

/** A command on the person's device: where it runs and why it asks. */
export interface ApprovalShell {
  device_id: string;
  escalate: boolean;
  reason: string;
  asks: string[];
  suggested_patterns: string[];
}

/** A waiting call in words, built from its arguments by its tool. */
export interface ApprovalSummary {
  title: string;
  /** ``time`` is the line's instant (ISO 8601) when its value is one. */
  lines: { label: string; text: string; time?: string }[];
}

/** One call of the step a request holds. */
export interface ApprovalCall {
  tool_call_id: string;
  tool_name: string;
  parameters: Record<string, unknown>;
  gated: boolean;
  shell?: ApprovalShell | null;
  /** For core.ask_agent asking another of the person's conversations: which one. */
  ask?: { title: string } | null;
  /** The call in words, for every waiting call but a device command or an ask. */
  summary?: ApprovalSummary | null;
}

/** A request with its step's calls. */
export interface ApprovalDetail {
  approval: ApprovalView;
  calls: ApprovalCall[];
}
