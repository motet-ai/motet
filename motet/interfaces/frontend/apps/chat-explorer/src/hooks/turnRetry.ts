/**
 * Motet - Chat Explorer - Turn Retry Helpers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-21
 *
 * Description:
 *     Pure helpers behind the Retry action on a failed chat turn. Retry
 *     resends the last user message; the failed exchange (that user row and
 *     the failed assistant row after it) is dropped from the visible thread
 *     first so the resend does not leave a duplicate question or a stale
 *     error notice behind.
 *
 * Dependencies:
 *     - @motet/client: ChatMessage, turnErrorOf, Continue-after-budget text
 *
 * Usage:
 *     const plan = planTurnRetry(storeMessages);
 *     if (plan) {
 *       setMessages(plan.keep);
 *       send(plan.request);
 *     }
 *
 * Notes:
 *     - Rows are useXChat message infos ({ id, message, status }) or bare
 *       ChatMessage objects; both shapes are read.
 *     - Retry is offered only when the last assistant row failed and it is
 *       the newest row in the thread.
 *     - Resending the Continue text keeps continue_after_budget so the retry
 *       is still a fresh-budget continue.
 */
import {
  CONTINUE_AFTER_BUDGET_USER_MESSAGE,
  turnErrorOf,
  type ChatInput,
  type ChatMessage,
} from "@motet/client";

import { threadRows } from "./threadRows";

type Row = { id?: string; message?: ChatMessage; status?: string } | ChatMessage;

function rowMessage(row: unknown): ChatMessage | undefined {
  if (!row || typeof row !== "object") return undefined;
  const wrapped = (row as { message?: ChatMessage }).message;
  if (wrapped && typeof wrapped === "object" && typeof wrapped.role === "string") return wrapped;
  const bare = row as ChatMessage;
  return typeof bare.role === "string" ? bare : undefined;
}

export type TurnRetryPlan = {
  /** Rows to keep (everything before the failed exchange). */
  keep: Row[];
  /** Request body fields for the resend (merge with the request context). */
  request: Pick<ChatInput, "messages"> & { continue_after_budget?: boolean };
};

/** True when the newest row is an assistant turn that failed. */
export function lastTurnFailed(rows: readonly unknown[]): boolean {
  const msg = rows.length ? rowMessage(rows[rows.length - 1]) : undefined;
  return msg?.role === "assistant" && turnErrorOf(msg) != null;
}

/**
 * Plan a retry of the last user message, or null when there is no failed
 * turn to retry or no user message before it.
 */
export function planTurnRetry(rows: readonly unknown[]): TurnRetryPlan | null {
  if (!lastTurnFailed(rows)) return null;
  // A message that joined the failed turn is a row of its own here, and the last one is sent again.
  rows = threadRows(rows).map((row) => row.info);
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const msg = rowMessage(rows[i]);
    if (msg?.role !== "user") continue;
    const content = String(msg.content || "");
    const attachments = Array.isArray(msg.attachments) && msg.attachments.length > 0
      ? msg.attachments.map((att) => ({
          artifact_id: att.artifact_id,
          filename: att.filename,
          content_type: att.content_type,
          bytes: att.bytes,
        }))
      : undefined;
    if (!content.trim() && !attachments) return null;
    return {
      keep: rows.slice(0, i) as Row[],
      request: {
        messages: [{ role: "user", content, ...(attachments ? { attachments } : {}) }],
        ...(content === CONTINUE_AFTER_BUDGET_USER_MESSAGE ? { continue_after_budget: true } : {}),
      },
    };
  }
  return null;
}
