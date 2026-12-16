/**
 * Motet Client - Approvals
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The person's own approval requests in a conversation
 *     (GET /api/v1/approvals?mine=true&conversation_id=). A call the
 *     organization's tool policy says needs approval waits for an approver;
 *     a command on the person's own device, or a tool that asks the person
 *     before each call, waits for the person (``awaits_person``), and they
 *     decide it: approve it (with ``remember``, always allow a command's
 *     pattern on that device) or refuse it. Either way the turn continues
 *     and its reply lands in the conversation.
 *
 *     ``youDecide``, ``commandsOf``, ``callsOf``, ``decidedSince`` and
 *     ``resumedTasks`` are pure: what a card shows of a waiting request, and
 *     which requests were decided since the last look.
 *
 * Dependencies:
 *     - ./access: the one request sender
 *     - ../types/approvals: the approval shapes
 *
 * Usage:
 *     const { approvals } = await myApprovals(access, conversationId);
 *     const mine = approvals.filter(youDecide);
 *     const detail = await approvalDetail(access, mine[0].approval_id);
 *     commandsOf(detail); callsOf(detail);           // what the person is asked to allow
 *     await decideApproval(access, mine[0].approval_id, "approve", { remember: true });
 *
 * Notes:
 *     - Failures throw ``MotetApiError`` (user-safe message, code, retry hint)
 *     - A long argument is cut to 300 characters in ``callsOf``
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";
import type { ApprovalDetail, ApprovalView } from "../types/approvals.ts";

/** One waiting command, as the card shows it. */
export type WaitingCommand = {
  command: string;
  cwd: string;
  escalate: boolean;
  reason: string;
  asks: string[];
  suggested: string[];
};

/** One waiting call of a tool that asks the person (not a command on their device), as the card shows it. */
export type WaitingCall = {
  tool: string;
  /** Each argument the agent gave, as [name, text]; long values are cut. */
  fields: [string, string][];
};

const BASE = "/api/v1/approvals";
const FIELD_MAX_CHARS = 300;

/** The person's own requests in one conversation, waiting and decided. */
export function myApprovals(access: AccessSource, conversationId: string): Promise<{ approvals: ApprovalView[] }> {
  return apiJson<{ approvals: ApprovalView[] }>(
    access,
    `${BASE}?mine=true&conversation_id=${encodeURIComponent(conversationId)}`,
  );
}

/** One request with its calls: what the person is asked to allow. */
export function approvalDetail(access: AccessSource, approvalId: string): Promise<ApprovalDetail> {
  return apiJson<ApprovalDetail>(access, `${BASE}/${encodeURIComponent(approvalId)}`);
}

/**
 * Approve or refuse a request the person decides. ``remember`` always allows a command's pattern on that device;
 * ``note`` is shown with the decision.
 */
export function decideApproval(
  access: AccessSource,
  approvalId: string,
  decision: "approve" | "reject",
  options: { remember?: boolean; note?: string } = {},
): Promise<ApprovalView> {
  const body = decision === "approve" ? { remember: Boolean(options.remember), note: options.note || "" } : { note: options.note || "" };
  return apiJson<ApprovalView>(access, `${BASE}/${encodeURIComponent(approvalId)}/${decision}`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify(body),
  });
}

/** Whether the person decides this request now (a command on their own device, or a tool that asks them). */
export function youDecide(a: ApprovalView): boolean {
  return a.status === "pending" && Boolean(a.awaits_person && a.can_decide);
}

/** The commands waiting in a request, with what the card shows of each. */
export function commandsOf(detail: ApprovalDetail): WaitingCommand[] {
  return detail.calls
    .filter((c) => c.gated && c.shell)
    .map((c) => ({
      command: String(c.parameters.command ?? ""),
      cwd: String(c.parameters.cwd ?? ""),
      escalate: Boolean(c.shell?.escalate),
      reason: c.shell?.reason || "",
      asks: c.shell?.asks || [],
      suggested: c.shell?.suggested_patterns || [],
    }));
}

function fieldText(value: unknown): string {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > FIELD_MAX_CHARS ? `${text.slice(0, FIELD_MAX_CHARS)}…` : text;
}

/** The calls waiting in a request that are not commands on a device, with the arguments the agent gave. */
export function callsOf(detail: ApprovalDetail): WaitingCall[] {
  return detail.calls
    .filter((c) => c.gated && !c.shell)
    .map((c) => ({
      tool: c.tool_name,
      fields: Object.entries(c.parameters || {})
        .filter(([, v]) => v !== null && v !== undefined && v !== "" && !(Array.isArray(v) && v.length === 0))
        .map(([k, v]) => [k, fieldText(v)] as [string, string]),
    }));
}

/** Requests decided since the last look: the ones whose resumed turn the chat should pick up. */
export function decidedSince(before: ApprovalView[], now: ApprovalView[]): ApprovalView[] {
  const waiting = new Set(before.filter((a) => a.status === "pending").map((a) => a.approval_id));
  return now.filter((a) => a.status !== "pending" && waiting.has(a.approval_id));
}

/** The tasks decided requests resumed their turns under: a runs change naming one reloads the chat. */
export function resumedTasks(items: ApprovalView[]): string[] {
  return items.filter((a) => a.status !== "pending" && a.resume_task_id).map((a) => String(a.resume_task_id));
}
