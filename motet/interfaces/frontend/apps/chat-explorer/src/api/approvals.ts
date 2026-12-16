/**
 * Motet - Chat Explorer - Approval Card Wording and Timing
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     What the approval card says about a request (``approvalLine``) and
 *     when it looks again: every so often while a request waits, a few
 *     times right after a turn, and the chat's reloads after a decision.
 *     All pure, so ``approvals.test.ts`` checks the wording and the timing.
 *     The requests themselves, their calls and what a card shows of a
 *     waiting call come from ``@motet/client``.
 *
 * Dependencies:
 *     - @motet/client: the approval shapes and ``youDecide``
 *     - @motet/ui-common/utils: ``pollEvery`` (the records feed's fallback)
 *
 * Usage:
 *     approvalLine(approval)                       // the card's sentence
 *     nextLookMs(approvals, settledLooks, feedLive) // when to look again, or null
 *     reloadsAfterDecision(feedLive)                // the chat's timed reloads
 */

import { pollEvery } from "@motet/ui-common/utils";
import { youDecide, type ApprovalView } from "@motet/client";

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
        ? `The agent waits for your approval to use ${tools(a.tool_names)}; your organization's approvers decide after you.`
        : `The agent waits for your approval to use ${tools(a.tool_names)}: approve it or refuse it.`;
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

/** Without the records feed: look while a request waits this often. */
export const POLL_MS = 10_000;
/** Without the records feed, after a turn ends: look again at these delays while nothing is found. */
export const SETTLE_MS = [2_000, 5_000, 10_000];
/** Without the records feed: a sub-agent's decision resumes it first, then its parent turn; reload for a few minutes. */
export const RELOADS_MS = [4_000, 10_000, 20_000, 40_000, 60_000, 90_000, 120_000, 180_000];
/** With the feed: the resumed task's rows reload the chat; these reloads catch a parent turn resumed after it. */
export const FALLBACK_RELOADS_MS = [60_000, 120_000, 180_000];

/**
 * When the card looks again after a look found ``items`` (``settled`` settle looks done since the turn
 * ended), or null for not until something changes. With the feed live a request's arrival and its
 * decision each send an ``approvals`` change, so the card only keeps a slow look while one waits.
 */
export function nextLookMs(items: ApprovalView[], settled: number, live: boolean): number | null {
  if (items.some((a) => a.status === "pending")) return pollEvery(live, POLL_MS);
  if (!live && items.length === 0 && settled < SETTLE_MS.length) return SETTLE_MS[settled];
  return null;
}

/** The timed reloads after a decision: a short fallback with the feed live, else the full set. */
export function reloadsAfterDecision(live: boolean): number[] {
  return live ? FALLBACK_RELOADS_MS : RELOADS_MS;
}
