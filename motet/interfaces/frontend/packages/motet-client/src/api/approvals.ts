/**
 * Motet Client - Approvals
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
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
 *     ``approvalLine``, ``youDecide``, ``commandsOf``, ``callsOf``,
 *     ``summaryLineText``, ``decidedSince`` and ``resumedTasks`` are pure: the
 *     sentence a card leads with, what it shows of a waiting request, and
 *     which requests were decided since the last look. When to look, and what
 *     to do once one is decided, is ``../utils/approvalWatcher.ts``.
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
 *     - Every call but an ask leads with words (``summary``); ``callsOf``
 *       gives its arguments whole
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";
import type { ApprovalDetail, ApprovalSummary, ApprovalView } from "../types/approvals.ts";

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
  /** Each argument the agent gave, as [name, text]. */
  fields: [string, string][];
  /** Set for a call that asks another of the person's conversations: that conversation's title. */
  askTitle?: string;
  /** The call in words; every call but an ask has one. */
  summary?: ApprovalSummary;
};

const BASE = "/api/v1/approvals";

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

/** The device command tool: its calls show as commands, the rest as calls. */
const DEVICE_SHELL = "core.device_shell";

function tools(names: string[]): string {
  return names.length ? names.join(", ") : "a tool";
}

/** What the card says about one request. */
export function approvalLine(a: ApprovalView): string {
  if (a.status === "pending") {
    if (youDecide(a) && !a.tool_names.includes(DEVICE_SHELL)) {
      return a.deciders === "person_then_approvers"
        ? "The agent needs your approval; your organization's approvers decide after you."
        : "The agent needs your approval.";
    }
    if (youDecide(a)) {
      return a.deciders === "person_then_approvers"
        ? "A command on your device waits for your approval; your organization's approvers decide after you."
        : "A command on your device waits for your approval: run it once, always allow it there, or refuse it.";
    }
    if (a.person_decided_by) {
      return `You approved it; waiting for your organization's approvers to approve ${tools(a.tool_names)}.`;
    }
    return `Waiting for approval to use ${tools(a.tool_names)}. Approvers in your organization see the call's details; the chat continues once one decides.`;
  }
  const yourCall = Boolean(a.deciders && a.deciders !== "approvers" && a.decided_by && a.yours);
  if (a.status === "approved") {
    return `Approved${a.edited ? " with changes" : ""}: the agent is continuing with ${tools(a.tool_names)}.`;
  }
  if (a.status === "rejected") {
    const who = yourCall ? "You refused it" : "Not approved";
    return `${who}: the agent continues without ${tools(a.tool_names)}.${a.decision_note ? ` Note: ${a.decision_note}` : ""}`;
  }
  return `Nobody approved ${tools(a.tool_names)} within 24 hours; the agent continues without it.`;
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

function wholeText(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

/** A summary line's value: an instant in the reader's own time, anything else as written. */
export function summaryLineText(line: ApprovalSummary["lines"][number]): string {
  const at = line.time ? new Date(line.time) : null;
  if (!at || Number.isNaN(at.getTime())) return line.text;
  return at.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", year: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short" });
}

/** The calls waiting in a request that are not commands on a device, with the arguments the agent gave. */
export function callsOf(detail: ApprovalDetail): WaitingCall[] {
  return detail.calls
    .filter((c) => c.gated && !c.shell)
    .map((c) => {
      // An ask shows which conversation, by title, and the whole message; the id and wait flag tell the person nothing.
      if (c.ask) return { tool: c.tool_name, askTitle: c.ask.title, fields: [["message", String(c.parameters?.message ?? "")]] };
      return {
        tool: c.tool_name,
        fields: Object.entries(c.parameters || {})
          .filter(([, v]) => v !== null && v !== undefined && v !== "" && !(Array.isArray(v) && v.length === 0))
          .map(([k, v]) => [k, wholeText(v)] as [string, string]),
        ...(c.summary ? { summary: c.summary } : {}),
      };
    });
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
