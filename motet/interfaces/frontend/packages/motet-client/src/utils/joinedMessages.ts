/**
 * Motet Client - Messages That Join A Turn
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     A person can send a message while the agent works: it joins the
 *     running turn, and the agent reads it before its next step. The turn is
 *     one live message, so the messages that joined it are kept on its
 *     ``meta.joined``, each with the place in the reply where the agent read
 *     it. ``replyParts`` turns that one message into what a chat view shows:
 *     the reply so far, the person's message, then the rest of the reply,
 *     the order the stored conversation has after a reload.
 *
 *     A message the agent has not read yet comes after the reply so far
 *     (``meta.inbox.state`` ``waiting``); one it never read, in a turn that
 *     was stopped or failed, stays there as ``unanswered``.
 *
 * Dependencies:
 *     - ../api/chat: ChatMessage (types only)
 *
 * Usage:
 *     const rows = replyParts(liveMessage);   // [reply, person's message, rest of the reply]
 *
 * Notes:
 *     - A message nothing joined comes back as it is, so its identity holds
 *     - The turn's cost, sources, media, failure and notices are on the last
 *       part of the reply; each part has its own share of the text and
 *       thinking
 *     - A spawned child's stream is not split: its card and text are on the
 *       last part. A message sent to a running child arrives on its parent's
 *       stream; it is shown in the child's conversation only
 *       (``joinedOfChild``)
 */

import type { ChatMessage } from "../api/chat.ts";
import { isSpawnAgentId } from "./agents.ts";

/** How far a reply had come at a moment: the length of its text, and of each agent's text and thinking. */
export type ReplyMark = {
  content: number;
  agents: Record<string, { content: number; thinking: number; thinkingMs: number }>;
};

/** A message sent to the conversation while the turn ran. */
export type JoinedMessage = {
  messageId: string;
  /** Who sent it: ``person``, or ``parent`` for the agent that started this sub-agent. */
  sender: string;
  text: string;
  /** Unix seconds. */
  sentAt: number;
  attachments: NonNullable<ChatMessage["attachments"]>;
  /** Settings of its request that the running turn did not take, such as ``model_name``. */
  notApplied: string[];
  /** Where in the reply the agent read it; absent until it has. */
  readAt?: ReplyMark;
  /** The conversation it was sent to: a sub-agent's, when the person wrote to the sub-agent. */
  conversationId: string;
  /** The request this stream answers sent it: the caller shows the message itself. */
  own?: boolean;
};

/** What a chat view shows about a person's message that joined a turn (``meta.inbox`` on the message). */
export type InboxMark = {
  messageId: string;
  /** The agent that started this sub-agent sent it, not the person. */
  fromAgent?: boolean;
  /** The agent of another of the person's conversations asked it: which one. */
  askedBy?: { conversationId: string; title: string };
  sentAt: number;
  /** ``waiting``: the agent reads it at its next step. ``unanswered``: the turn ended without reading it. */
  state: "waiting" | "read" | "unanswered";
  notApplied: string[];
};

type Slice = Record<string, any>;

function slicesOf(message: Pick<ChatMessage, "meta">): Record<string, Slice> {
  return (message.meta?.agentStreams || {}) as Record<string, Slice>;
}

export function joinedMessagesOf(message: Pick<ChatMessage, "meta"> | null | undefined): JoinedMessage[] {
  const joined = message?.meta?.joined;
  return Array.isArray(joined) ? (joined as JoinedMessage[]) : [];
}

export function replyMark(message: ChatMessage): ReplyMark {
  const agents: ReplyMark["agents"] = {};
  for (const [aid, slice] of Object.entries(slicesOf(message))) {
    agents[aid] = {
      content: String(slice.contentText || "").length,
      thinking: String(slice.thinkingText || "").length,
      thinkingMs: typeof slice.thinkingMs === "number" ? slice.thinkingMs : 0,
    };
  }
  return { content: String(message.content || "").length, agents };
}

function asJoined(row: any, conversationId: unknown): JoinedMessage | null {
  const messageId = String(row?.message_id || "");
  if (!messageId) return null;
  return {
    messageId,
    conversationId: String(conversationId || ""),
    sender: String(row.sender || "person"),
    text: String(row.text || ""),
    sentAt: typeof row.sent_at === "number" ? row.sent_at : 0,
    attachments: Array.isArray(row.attachments) ? row.attachments : [],
    notApplied: Array.isArray(row.not_applied) ? row.not_applied.map(String) : [],
  };
}

function withJoined(message: ChatMessage, joined: JoinedMessage[]): ChatMessage {
  return { ...message, meta: { ...(message.meta || {}), joined } };
}

/** A ``steered`` frame: a message joined the turn, or (the stream's first frame) this request's own did. */
export function withSteered(message: ChatMessage, data: any): ChatMessage {
  const taskId = String(data?.task_id || "");
  const next = taskId ? { ...message, taskId } : message;
  const row = asJoined(data, data?.conversation_id);
  const joined = joinedMessagesOf(message);
  if (!row || joined.some((m) => m.messageId === row.messageId)) return next;
  return withJoined(next, [...joined, message.taskId ? row : { ...row, own: true }]);
}

/** A ``steer_taken`` frame: the agent read these; one not seen before is added where it was read. */
export function withSteerTaken(message: ChatMessage, data: any): ChatMessage {
  const rows = (Array.isArray(data?.messages) ? data.messages : []).map((row: any) => asJoined(row, data.conversation_id)).filter(Boolean) as JoinedMessage[];
  if (!rows.length) return message;
  const readAt = replyMark(message);
  const read = new Set(rows.map((m) => m.messageId));
  const joined = joinedMessagesOf(message);
  const known = new Set(joined.map((m) => m.messageId));
  return withJoined(message, [
    ...joined.map((m) => (read.has(m.messageId) && !m.readAt ? { ...m, readAt } : m)),
    ...rows.filter((m) => !known.has(m.messageId)).map((m) => ({ ...m, readAt })),
  ]);
}

/**
 * What joined a running child's own turn, for the child's view of its parent's stream (``projectLiveSpawnChildMessage``):
 * each place is one in the child's text, not in the parent's.
 */
export function joinedOfChild(
  meta: Record<string, unknown>, agentKey: string, childConversationId: string,
): JoinedMessage[] {
  return joinedMessagesOf({ meta }).filter((m) => m.conversationId === childConversationId).map((m) => ({
    ...m,
    ...(m.readAt ? { readAt: { ...m.readAt, content: m.readAt.agents[agentKey]?.content ?? 0 } } : {}),
  }));
}

/** The messages that joined this message's own turn, without those a running child was sent. */
function joinedHere(message: ChatMessage): JoinedMessage[] {
  const joined = joinedMessagesOf(message);
  if (!joined.length || message.meta?.childConversationId) return joined;
  const cards = (message.meta?.spawn_children || []) as Array<{ child_conversation_id?: string }>;
  const children = new Set([
    ...cards.map((card) => card.child_conversation_id),
    ...Object.values(slicesOf(message)).map((slice) => slice.childConversationId as string | undefined),
  ].filter(Boolean));
  return children.size ? joined.filter((m) => !children.has(m.conversationId)) : joined;
}

/** The turn ended and another starts with the messages it had not read: they are shown there. */
export function withoutUnread(meta: Record<string, any>): Record<string, any> {
  const joined = joinedMessagesOf({ meta });
  return joined.some((m) => !m.readAt) ? { ...meta, joined: joined.filter((m) => m.readAt) } : meta;
}

function personRow(m: JoinedMessage, ended: boolean): ChatMessage {
  const inbox: InboxMark = {
    messageId: m.messageId,
    sentAt: m.sentAt,
    state: m.readAt ? "read" : ended ? "unanswered" : "waiting",
    notApplied: m.notApplied,
    ...(m.sender === "parent" ? { fromAgent: true } : {}),
  };
  return {
    id: m.messageId,
    role: "user",
    content: m.text,
    status: "success",
    ...(m.attachments.length ? { attachments: m.attachments } : {}),
    meta: { inbox },
  };
}

/** The agents' streams between two marks (to the end without ``to``); a spawned child's only on the last part. */
function streamsBetween(message: ChatMessage, from: ReplyMark | null, to: ReplyMark | null): Record<string, Slice> {
  const out: Record<string, Slice> = {};
  const childView = message.meta?.childConversationId;
  for (const [aid, slice] of Object.entries(slicesOf(message))) {
    if (!childView && (slice.childConversationId || isSpawnAgentId(aid))) {
      if (!to) out[aid] = slice;
      continue;
    }
    const start = from?.agents[aid];
    const end = to?.agents[aid];
    if (to && !end) continue; // it had not begun by then
    const totalMs = end ? end.thinkingMs : slice.thinkingMs;
    const thinkingMs = typeof totalMs === "number" ? totalMs - (start?.thinkingMs ?? 0) : undefined;
    const part: Slice = {
      ...slice,
      contentText: String(slice.contentText || "").slice(start?.content ?? 0, end?.content),
      thinkingText: String(slice.thinkingText || "").slice(start?.thinking ?? 0, end?.thinking).trimStart(),
      ...(to ? { contentComplete: true, thinkingComplete: true } : {}),
    };
    if (thinkingMs != null && thinkingMs > 0) part.thinkingMs = thinkingMs;
    else delete part.thinkingMs;
    out[aid] = part;
  }
  return out;
}

function saysSomething(content: string, streams: Record<string, Slice>): boolean {
  return Boolean(content.trim()) || Object.values(streams).some((s) =>
    String(s.contentText || "").trim() || String(s.thinkingText || "").trim());
}

function splitReply(message: ChatMessage, joined: JoinedMessage[]): ChatMessage[] {
  const ended = message.status === "success" || message.status === "error";
  const text = String(message.content || "");
  const rows: ChatMessage[] = [];
  let from: ReplyMark | null = null;
  for (const m of joined) {
    if (!m.readAt) continue;
    const content = text.slice(from?.content ?? 0, m.readAt.content);
    const streams = streamsBetween(message, from, m.readAt);
    if (saysSomething(content, streams)) {
      rows.push({ role: "assistant", content, status: "success", meta: { agentStreams: streams } });
    }
    from = m.readAt;
    if (!m.own) rows.push(personRow(m, ended));
  }
  const { joined: _joined, ...meta } = message.meta || {};
  const last: ChatMessage = from
    ? { ...message, content: text.slice(from.content), meta: { ...meta, agentStreams: streamsBetween(message, from, null) } }
    : { ...message, meta };
  rows.push(last);
  for (const m of joined) if (!m.readAt && !m.own) rows.push(personRow(m, ended));
  return rows;
}

const shown = new WeakMap<ChatMessage, ChatMessage[]>();

/** A turn's reply as a chat view shows it: split where the agent read each message that joined it. */
export function replyParts(message: ChatMessage): ChatMessage[] {
  const joined = joinedHere(message);
  if (!joined.some((m) => !m.own)) return [message];
  let rows = shown.get(message);
  if (!rows) {
    rows = splitReply(message, joined);
    shown.set(message, rows);
  }
  return rows;
}
