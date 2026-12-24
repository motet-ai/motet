/**
 * Motet Client - Conversations API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Typed client for /api/v1/conversations (list, get, rename, delete).
 *     ``getConversation`` reads one page of a conversation's turns (the
 *     newest without ``cursor``; ``next_cursor`` reads the page before);
 *     ``getConversationPages`` reads the newest few pages as one.
 *     List items carry ``memory_extraction`` (false after "don't remember
 *     this chat").
 *     No framework dependencies. mapHistoryToMessages
 *     groups consecutive attributed assistant rows into one turn.
 *
 *     Failures throw ``MotetApiError`` (user-safe message, code, retry hint)
 *     so UIs show an error state instead of an empty list or thread. A 401
 *     on list returns null (signed out). ``getConversation`` returns null for
 *     an id the server has never seen (404 ``conversation_not_found``): a
 *     freshly minted id is a new, empty conversation.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender
 *     - ./errors: response normalization
 *
 * Usage:
 *     import { listConversations, getConversation } from "@motet/client";
 *
 *     try {
 *       const detail = await getConversation(access, id); // null → new chat
 *     } catch (err) {
 *       showError(chatTurnErrorFromUnknown(err).message);
 *     }
 */

import type { ConversationOffer, ModelCallRow, SpawnChildCard, ToolSummaryRow } from "../types/index.ts";
import type { MediaPart, TurnCitation } from "./chat.ts";
import { asTurnCitations } from "./chat.ts";
import { groupTranscriptAssistantTurns } from "../utils/assistantTurn.ts";
import { asModelCalls, knownCostUsd, knownThinkingMs } from "../utils/formatting.ts";
import type { InboxMark } from "../utils/joinedMessages.ts";
import { asHistorySent, type HistorySent } from "../utils/historySent.ts";
import { apiFetch, jsonHeaders, type AccessSource } from "./access.ts";
import { motetApiErrorFromResponse } from "./errors.ts";

// ─────────────────────────────────────────────────────────────────────────────
// RESPONSE TYPES
// ─────────────────────────────────────────────────────────────────────────────

export type ConversationItem = {
  id: string;
  title: string;
  created_at: number;
  updated_at: number;
  /** Agent scope (e.g. core.default) */
  agent_id?: string | null;
  /** Surface/channel (e.g. demo_chat, ops_dashboard) */
  surface_id?: string | null;
  /** Follow-up agent when it differs from list-scope agent_id */
  turn_agent_id?: string | null;
  /** Immediate parent, or null for a root chat */
  parent_conversation_id: string | null;
  /** False after "don't remember this chat"; absent or true means remembered. */
  memory_extraction?: boolean;
};

export type ConversationListResponse = {
  conversations: ConversationItem[];
};

export type ConversationHistoryAttachment = {
  artifact_id: string;
  content_type: string;
  filename?: string;
  bytes?: number;
};

export type ConversationHistoryItem = {
  content?: string;
  text?: string;
  /** History holds user and assistant items only; tools are tool_summaries */
  role?: "user" | "assistant";
  created_at?: string;
  /** Qualified agent id when present */
  agent_id?: string;
  /** Immediate parent agent when this row is a nested loop */
  parent_agent_id?: string;
  /** Provider reasoning stored for this assistant turn (reload display) */
  thinking_text?: string;
  /** How long the agent thought this turn, in milliseconds (with thinking_text) */
  thinking_ms?: number;
  /** This turn's model calls as their live activity rows read */
  model_calls?: ModelCallRow[];
  /** Short tool name/status/preview for this assistant turn (reload display) */
  tool_summaries?: ToolSummaryRow[];
  /** Priced estimate for this assistant row; omitted when unknown */
  cost_usd?: number;
  /** How much of the conversation this turn's model was sent (same record as live end.history_sent) */
  history_sent?: HistorySent;
  /** Isolated spawn-child conversations created during this assistant turn */
  spawn_children?: SpawnChildCard[];
  /** True on a reply the person stopped: its text is what had streamed when they pressed Stop */
  stopped?: boolean;
  /** Artifact references for media (e.g. images) so UI can display them */
  attachments?: ConversationHistoryAttachment[];
  /** Artifact-backed images produced this assistant turn (same as live end.media) */
  media?: MediaPart[];
  /** Sources this turn's tools showed the model: file places and links (same as live end.citations) */
  citations?: TurnCitation[];
  /** Set on the first message of a chat started from another one: the agent's brief, not the person's words */
  brief?: { from_conversation_id: string };
  /** On a message sent to a turn while it ran; ``answered`` is false when that turn ended without reading it */
  inbox?: {
    sender?: string; message_id?: string; sent_at?: number; answered?: boolean;
    /** With ``sender: "agent"``: the conversation whose agent asked. */
    from_conversation_id?: string; from_title?: string;
  };
};

/** Why a conversation's queue waits for the person: the turn before it ended without a reply, or one may not start. */
export type QueueHold = "stopped" | "failed" | "limit" | "auth_required" | "expired" | "refused";

/** A message that waits for its own turn. */
export type QueuedConversationMessage = {
  message_id: string;
  text: string;
  attachments: ConversationHistoryAttachment[];
  /** Unix seconds */
  sent_at: number;
  /** 1 for the next to run */
  place: number;
};

/** The person's messages that wait for their own turns, in the order they run. */
export type ConversationQueue = {
  /** Null when the queue goes on by itself after the running turn */
  held: QueueHold | null;
  messages: QueuedConversationMessage[];
};

/** A conversation's summary: written once it went quiet, refreshed after enough new turns. */
export type ConversationSummary = {
  text: string;
  /** Each sentence with the ids of the person's facts it states */
  sentences: { text: string; fact_ids: string[] }[];
  /** The newest turn it covers (ISO 8601, UTC) */
  summarized_at: string | null;
};

export type ConversationDetailResponse = {
  conversation_id: string;
  /** A page of the conversation's turns, oldest message first */
  history: ConversationHistoryItem[];
  /** Pass as ``cursor`` for the turns before this page; null when this page starts the conversation */
  next_cursor?: string | null;
  counts: { memory?: number; vector?: number };
  /** Null until it has gone quiet, for a conversation too short for one, with summaries off, or after "don't remember this chat" */
  summary?: ConversationSummary | null;
  /** Priced conversation rollup; omitted when unknown */
  cost_usd?: number | null;
  /** Follow-up agent when it differs from the list-scope agent */
  turn_agent_id?: string | null;
  /** Immediate parent, or null for a root chat */
  parent_conversation_id: string | null;
  /** The person's queued messages */
  queue?: ConversationQueue;
  /** The conversation this one was started from, or null */
  started_from?: ConversationStartedFrom | null;
  /** The new chats this conversation's cards created */
  started?: ConversationStartedChat[];
};

/** The conversation another was started from. */
export type ConversationStartedFrom = {
  conversation_id: string;
  title?: string | null;
  /** False once it has been deleted */
  exists?: boolean;
};

/** A new chat one of a conversation's cards created. */
export type ConversationStartedChat = {
  offer_id: string;
  conversation_id: string;
  /** False once it has been deleted */
  exists?: boolean;
};

/** The person's click on a new-chat card. */
export type StartConversationRequest = {
  offer_id: string;
  title: string;
  /** Written as the new chat's first message with ``discuss``; with ``do``, send it through the chat endpoint */
  brief: string;
  mode: ConversationOffer["mode"];
};

export type StartConversationResponse = {
  conversation_id: string;
  /** False when an earlier click had created it */
  created: boolean;
  /** The agent it talks to, the original's */
  agent_id?: string | null;
};

// ─────────────────────────────────────────────────────────────────────────────
// REQUEST TYPES
// ─────────────────────────────────────────────────────────────────────────────

/** Which conversations to list. */
export type ListConversationsParams = {
  /** The agent whose conversations are listed, by qualified id; the default agent when not given. */
  agent_id?: string | null;
  /** Only the conversations on this surface; every surface when not given. */
  surface_id?: string | null;
};

// ─────────────────────────────────────────────────────────────────────────────
// API FUNCTIONS
// ─────────────────────────────────────────────────────────────────────────────

const BASE = "/api/v1/conversations";

/** Error code for a conversation id the server has never created. */
export const CONVERSATION_NOT_FOUND_CODE = "conversation_not_found";

/**
 * List the current principal's conversations with one agent: ``agent_id``
 * names it, and without it the list is the default agent's. ``surface_id``
 * keeps the conversations on one surface.
 * Returns null on 401 (signed out). Throws ``MotetApiError`` on any other
 * failure, including 503 when the list cannot be read.
 */
export async function listConversations(
  access: AccessSource,
  params?: ListConversationsParams
): Promise<ConversationItem[] | null> {
  const search = new URLSearchParams();
  if (params?.agent_id != null && params.agent_id !== "") search.set("agent_id", params.agent_id);
  if (params?.surface_id != null && params.surface_id !== "") search.set("surface_id", params.surface_id);
  const url = search.toString() ? `${BASE}?${search.toString()}` : BASE;
  const r = await apiFetch(access, url);
  if (!r.ok) {
    if (r.status === 401) return null;
    throw await motetApiErrorFromResponse(r);
  }
  const data: ConversationListResponse = await r.json();
  return data.conversations ?? [];
}

/** Turns on a page when the caller names none (the server's default). */
export const CONVERSATION_PAGE_TURNS = 50;

/** Which page of a conversation to read: the newest without ``cursor``. */
export type ConversationPageParams = {
  /** ``next_cursor`` of the page read before */
  cursor?: string | null;
  /** Turns on the page (1 to 200; the server's default is 50) */
  pageSize?: number;
};

/**
 * Get one conversation: a page of its history (the newest without
 * ``cursor``) and its metadata. ``next_cursor`` reads the page before.
 *
 * Returns null when the server has never seen the id (404 with code
 * ``conversation_not_found``): the caller treats it as a new, empty
 * conversation. Throws ``MotetApiError`` on any
 * other failure.
 */
export async function getConversation(
  access: AccessSource,
  conversationId: string,
  page: ConversationPageParams = {}
): Promise<ConversationDetailResponse | null> {
  const search = new URLSearchParams();
  if (page.cursor) search.set("cursor", page.cursor);
  if (page.pageSize != null) search.set("page_size", String(page.pageSize));
  const query = search.toString() ? `?${search.toString()}` : "";
  const r = await apiFetch(access, `${BASE}/${conversationId}${query}`);
  if (!r.ok) {
    const err = await motetApiErrorFromResponse(r);
    if (r.status === 404 && err.code === CONVERSATION_NOT_FOUND_CODE) {
      return null;
    }
    throw err;
  }
  return (await r.json()) as ConversationDetailResponse;
}

/**
 * The newest ``pages`` pages of a conversation as one detail: their history
 * joined oldest first, and the ``next_cursor`` of the oldest page read (null
 * once the conversation's start is reached). Reads one page at a time, newest
 * first, and stops at the conversation's start. Null for an id the server has
 * never seen.
 */
export async function getConversationPages(
  access: AccessSource,
  conversationId: string,
  pages: number
): Promise<ConversationDetailResponse | null> {
  const newest = await getConversation(access, conversationId);
  if (!newest) return null;
  let history = newest.history ?? [];
  let cursor = newest.next_cursor ?? null;
  for (let read = 1; read < pages && cursor; read += 1) {
    const older = await getConversation(access, conversationId, { cursor });
    if (!older) break;
    history = [...(older.history ?? []), ...history];
    cursor = older.next_cursor ?? null;
  }
  return { ...newest, history, next_cursor: cursor };
}

/**
 * Create the chat a new-chat card in ``conversationId`` offers, or get the one
 * it already created. Throws ``MotetApiError``, with why when none can be.
 */
export async function startConversationFrom(
  access: AccessSource,
  conversationId: string,
  request: StartConversationRequest
): Promise<StartConversationResponse> {
  const r = await apiFetch(access, `${BASE}/${conversationId}/start`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify(request),
  });
  if (!r.ok) throw await motetApiErrorFromResponse(r);
  return (await r.json()) as StartConversationResponse;
}

/**
 * Rename a conversation (update display title). Throws ``MotetApiError``.
 */
export async function updateConversationTitle(
  access: AccessSource,
  conversationId: string,
  title: string
): Promise<{ conversation_id: string; title: string }> {
  const r = await apiFetch(access, `${BASE}/${conversationId}`, {
    method: "PATCH",
    headers: jsonHeaders(),
    body: JSON.stringify({ title: title.trim() }),
  });
  if (!r.ok) throw await motetApiErrorFromResponse(r);
  return (await r.json()) as { conversation_id: string; title: string };
}

/** The person's queued messages in a conversation. */
export async function getConversationQueue(access: AccessSource, conversationId: string): Promise<ConversationQueue> {
  const detail = await getConversation(access, conversationId, { pageSize: 1 });
  return detail?.queue ?? { held: null, messages: [] };
}

async function changeQueued<T>(access: AccessSource, conversationId: string, messageId: string, suffix: string, init: RequestInit): Promise<T> {
  const path = `${BASE}/${encodeURIComponent(conversationId)}/queue/${encodeURIComponent(messageId)}${suffix}`;
  const r = await apiFetch(access, path, init);
  if (!r.ok) throw await motetApiErrorFromResponse(r);
  return (await r.json()) as T;
}

/** Change what a queued message says. Throws ``MotetApiError``; code ``not_queued`` once its turn has started. */
export function editQueuedMessage(access: AccessSource, conversationId: string, messageId: string, text: string): Promise<ConversationQueue> {
  return changeQueued(access, conversationId, messageId, "", { method: "PUT", headers: jsonHeaders(), body: JSON.stringify({ text }) });
}

/** Take a message off the queue. Throws ``MotetApiError``; code ``not_queued`` once its turn has started. */
export function deleteQueuedMessage(access: AccessSource, conversationId: string, messageId: string): Promise<ConversationQueue> {
  return changeQueued(access, conversationId, messageId, "", { method: "DELETE" });
}

/** What became of a queued message sent now. */
export type SentQueuedMessage = {
  message_id: string;
  /** It started its turn, joined the running one, or may not run and is back in the queue */
  outcome: "started" | "joined" | "held";
  task_id: string | null;
};

/** Send a queued message now: it joins the running turn, or starts its own. Throws ``MotetApiError``. */
export function sendQueuedMessage(access: AccessSource, conversationId: string, messageId: string): Promise<SentQueuedMessage> {
  return changeQueued(access, conversationId, messageId, "/send", { method: "POST" });
}

/** Options for deleting a conversation. */
export type DeleteConversationOptions = {
  /** Also delete the files the chat made (screenshots, generated images, files tools wrote); they stay otherwise. */
  deleteFiles?: boolean;
};

/**
 * Delete a conversation (registry + memory/vector; its files too with
 * ``deleteFiles``). Throws ``MotetApiError``; a 404 means the server never
 * had it (code ``conversation_not_found``).
 */
export async function deleteConversation(
  access: AccessSource,
  conversationId: string,
  options: DeleteConversationOptions = {}
): Promise<{ conversation_id: string; cleared: { memory?: number; vector?: number } }> {
  const query = options.deleteFiles ? "?delete_files=true" : "";
  const r = await apiFetch(access, `${BASE}/${conversationId}${query}`, { method: "DELETE" });
  if (!r.ok) throw await motetApiErrorFromResponse(r);
  return (await r.json()) as { conversation_id: string; cleared: { memory?: number; vector?: number } };
}

function inboxMark(inbox: NonNullable<ConversationHistoryItem["inbox"]>): InboxMark {
  return {
    messageId: String(inbox.message_id),
    ...(inbox.sender === "parent" ? { fromAgent: true } : {}),
    ...(inbox.sender === "agent"
      ? { askedBy: { conversationId: String(inbox.from_conversation_id || ""), title: String(inbox.from_title || "") } }
      : {}),
    sentAt: inbox.sent_at ?? 0,
    state: inbox.answered === false ? "unanswered" : "read",
    notApplied: [],
  };
}

/**
 * Map API history items to chat message shape (role, content, attachments).
 * Consecutive attributed assistant rows from one user turn are folded into a
 * single message with reconstructed agentStreams (selected agent, else last row).
 * thinking_text, thinking_ms, model_calls, tool_summaries, media, cost_usd, and spawn_children on a
 * history item are copied onto that agent's stream / the parent message; history_sent becomes
 * the message's meta.historySent, and stopped (a reply the person stopped) meta.stopped. A message
 * that joined a running turn has its InboxMark on meta.inbox.
 */
export function mapHistoryToMessages(
  history: ConversationHistoryItem[],
  selectedAgentId?: string
): Array<{
  role: "user" | "assistant";
  content: string;
  meta?: Record<string, unknown>;
  attachments?: Array<{
    artifact_id: string;
    content_type: string;
    filename: string;
    bytes: number;
    status: "ready";
  }>;
  media?: MediaPart[];
  citations?: TurnCitation[];
}> {
  const mapped = (history || [])
    .filter((m) => {
      const role = m.role || "user";
      const thinking = (m.thinking_text || "").trim();
      const summaries = Array.isArray(m.tool_summaries) ? m.tool_summaries : [];
      const media = Array.isArray(m.media) ? m.media : [];
      const cost = knownCostUsd(m.cost_usd);
      const spawnChildren = Array.isArray(m.spawn_children) ? m.spawn_children : [];
      if (role === "assistant" && !(m.content ?? m.text ?? "").trim() && !thinking && summaries.length === 0 && asModelCalls(m.model_calls).length === 0 && media.length === 0 && cost == null && spawnChildren.length === 0 && !m.stopped) return false;
      return true;
    })
    .map((m) => {
      const attachments = m.attachments?.map((a) => ({
        artifact_id: a.artifact_id,
        content_type: a.content_type,
        filename: a.filename ?? "image",
        bytes: a.bytes ?? 0,
        status: "ready" as const,
      }));
      const thinking = (m.thinking_text || "").trim();
      const thinkingMs = thinking ? knownThinkingMs(m.thinking_ms) : undefined;
      const modelCalls = asModelCalls(m.model_calls);
      const summaries = Array.isArray(m.tool_summaries) ? m.tool_summaries : [];
      const media = Array.isArray(m.media) ? m.media.filter((part) => part && (part.artifact_id || part.url)) : [];
      const citations = asTurnCitations(m.citations);
      const cost = knownCostUsd(m.cost_usd);
      const historySent = asHistorySent(m.history_sent);
      const spawnChildren = Array.isArray(m.spawn_children) ? m.spawn_children : [];
      const offers = Object.fromEntries(
        summaries.flatMap((row) => (row.conversation_offer ? [[row.conversation_offer.offer_id, row.conversation_offer]] : []))
      );
      const hasOffers = Object.keys(offers).length > 0;
      return {
        role: (m.role || "user") as "user" | "assistant",
        content: m.content ?? m.text ?? "",
        ...((m.brief || m.inbox?.message_id || m.agent_id || m.parent_agent_id || thinking || summaries.length || cost != null || historySent || spawnChildren.length || m.stopped)
          ? {
              meta: {
                ...(m.brief ? { brief: m.brief } : {}),
                ...(hasOffers ? { conversation_offer: offers } : {}),
                ...(m.inbox?.message_id ? { inbox: inboxMark(m.inbox) } : {}),
                ...(m.agent_id ? { agent_id: m.agent_id } : {}),
                ...(m.parent_agent_id ? { parent_agent_id: m.parent_agent_id } : {}),
                ...(thinking ? { thinking_text: thinking } : {}),
                ...(thinkingMs != null ? { thinking_ms: thinkingMs } : {}),
                ...(modelCalls.length ? { model_calls: modelCalls } : {}),
                ...(summaries.length ? { tool_summaries: summaries } : {}),
                ...(cost != null ? { cost_usd: cost } : {}),
                ...(historySent ? { historySent } : {}),
                ...(spawnChildren.length ? { spawn_children: spawnChildren } : {}),
                ...(m.stopped === true ? { stopped: true } : {}),
              },
            }
          : {}),
        ...(attachments?.length ? { attachments } : {}),
        ...(media.length ? { media } : {}),
        ...(citations.length ? { citations } : {}),
      };
    });
  return groupTranscriptAssistantTurns(mapped, selectedAgentId);
}
