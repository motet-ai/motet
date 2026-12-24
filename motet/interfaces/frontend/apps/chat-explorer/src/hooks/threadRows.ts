/**
 * Motet - Chat Explorer - Thread Rows
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The rows the thread draws from the messages the chat store holds. The
 *     store keeps a turn's reply as one message; a message the person sent
 *     while the agent worked is part of it, and the thread draws it as the
 *     person's own bubble, between the reply so far and the rest.
 *
 * Dependencies:
 *     - @motet/client: replyParts (the split), InboxMark
 *
 * Usage:
 *     const rows = threadRows(storeMessages);   // [{ info, rowIndex }]
 *     const note = inboxNote(message.meta?.inbox);
 *
 * Notes:
 *     - The last part of a reply keeps its store row's id and status, so its
 *       bubble's key, cards and loading state are those of the turn
 */
import { shortTitle } from "../api/mentions.ts";
import { replyParts, type ChatMessage, type InboxMark } from "@motet/client";

type StoreRow = { id?: string | number; message?: ChatMessage; status?: string } | ChatMessage;

export type ThreadRow = {
  info: StoreRow;
  /** The store row it came from. */
  rowIndex: number;
};

function messageOf(row: StoreRow): ChatMessage {
  return ((row as { message?: ChatMessage }).message || row) as ChatMessage;
}

export function threadRows(rows: readonly unknown[]): ThreadRow[] {
  return (rows as StoreRow[]).flatMap((row, rowIndex) => {
    const message = messageOf(row);
    const parts = message?.role === "assistant" ? replyParts(message) : [message];
    if (parts.length === 1 && parts[0] === message) return [{ info: row, rowIndex }];
    const last = parts.map((part) => part.role).lastIndexOf("assistant");
    const id = String((row as { id?: string | number }).id ?? `row-${rowIndex}`);
    return parts.map((part, i) => ({
      info: i === last
        ? { ...(row as object), id, message: part }
        : { id: `${id}:${part.id || i}`, message: part, status: "success" },
      rowIndex,
    }));
  });
}

/** What the thread says under a message that was sent while the agent worked; "" when there is nothing to say. */
export function inboxNote(inbox: InboxMark | undefined): string {
  if (inbox?.fromAgent) return "From the agent that started this sub-agent";
  if (inbox?.askedBy) return `Asked by the agent of “${shortTitle(inbox.askedBy.title) || "another chat"}”`;
  if (inbox?.state === "waiting") return "The agent reads this at its next step";
  if (inbox?.state === "unanswered") return "Not answered: the turn ended before the agent read this";
  return "";
}
