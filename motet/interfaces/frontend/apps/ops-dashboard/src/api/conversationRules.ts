/**
 * Motet - Ops Dashboard - People's conversation rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The shapes and pure helpers behind Manage › Conversations, an
 *     admin's view of the conversations people had in a project:
 *
 *     - ``PeopleConversationsResponse``: the listing (GET
 *       /api/v1/conversations/people): each conversation's owner, agent,
 *       surface, start, last activity and parent (a spawned conversation),
 *       never its title or what was said; or per-person totals when the
 *       organization's admin data access is off.
 *     - ``AdminConversationResponse``: one conversation an admin opened or
 *       exported, with its title and transcript, read only.
 *     - ``conversationTotals``: the page's counters (conversations,
 *       people, spawned ones).
 *     - ``conversationFileName``: the name the browser saves an export as.
 *     - ``transcriptSpeaker``: who said a transcript message, in words.
 *     - ``unixTime``: a Unix-seconds stamp in the reader's local time.
 *
 *     No network here, so ``conversationRules.test.ts`` runs under plain
 *     Node; the calls are in ``conversations.ts``, which re-exports this
 *     module.
 *
 * Usage:
 *     const totals = conversationTotals(listing);
 *     downloadJson(conversationFileName(exported, conversationId), exported);
 *
 * Notes:
 *     - Times in the listing are Unix seconds; in a transcript, ISO 8601.
 */
import type { PrincipalLabels } from "./principals";

export interface PeopleConversation {
  conversation_id: string;
  owner_id: string;
  agent_id?: string | null;
  surface_id?: string | null;
  /** Unix seconds. */
  created_at?: number | null;
  /** Unix seconds. */
  updated_at?: number | null;
  parent_conversation_id?: string | null;
  /** The caller's own conversation. */
  owned: boolean;
}

export interface PersonConversationTotals {
  owner_id: string;
  conversations: number;
  /** Unix seconds. */
  last_activity?: number | null;
}

export interface PeopleConversationsResponse {
  tenant_id: string;
  project_id: string;
  mode: "conversations" | "totals";
  admin_data_access: string;
  conversations: PeopleConversation[];
  totals: PersonConversationTotals[];
  truncated: boolean;
  principals: PrincipalLabels;
}

export interface TranscriptMessage {
  role: "user" | "assistant";
  content: string;
  created_at: string;
  agent_id?: string | null;
  parent_agent_id?: string | null;
  attachments?: { artifact_id: string; filename: string; content_type: string; size_bytes: number }[] | null;
  tool_summaries?: { tool_name: string; status: string }[] | null;
  spawn_children?: { child_conversation_id: string; agent_id?: string | null; title: string }[] | null;
}

export interface ConversationDetail {
  conversation_id: string;
  history: TranscriptMessage[];
  counts?: Record<string, number>;
  parent_conversation_id?: string | null;
}

export interface AdminConversationResponse {
  owner_id: string;
  title?: string | null;
  /** owner, case or reason. */
  basis: string;
  conversation: ConversationDetail;
  /** ISO 8601, an export only. */
  exported_at?: string | null;
}

export interface ConversationTotals {
  conversations: number;
  people: number;
  spawned: number;
}

/** The counters over the listing: conversations, people and spawned conversations (or per-person totals). */
export function conversationTotals(listing: Pick<PeopleConversationsResponse, "mode" | "conversations" | "totals">): ConversationTotals {
  if (listing.mode === "totals") {
    return {
      conversations: listing.totals.reduce((sum, t) => sum + t.conversations, 0),
      people: listing.totals.length,
      spawned: 0,
    };
  }
  return {
    conversations: listing.conversations.length,
    people: new Set(listing.conversations.map((c) => c.owner_id)).size,
    spawned: listing.conversations.filter((c) => c.parent_conversation_id).length,
  };
}

/** The file name an export is saved as: conversation-<project>-<conversation>-<day>.json. */
export function conversationFileName(
  exported: Pick<AdminConversationResponse, "exported_at" | "conversation">,
  projectId?: string | null,
): string {
  const safe = (value: string) => value.replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 64) || "unknown";
  const day = (exported.exported_at || "").slice(0, 10) || "export";
  const project = projectId ? `${safe(projectId)}-` : "";
  return `conversation-${project}${safe(exported.conversation.conversation_id)}-${safe(day)}.json`;
}

/** Who said a message: the owner's name for the person's turns, the agent for the replies. */
export function transcriptSpeaker(message: Pick<TranscriptMessage, "role" | "agent_id">, ownerName: string): string {
  if (message.role === "user") return ownerName;
  return message.agent_id ? `Agent (${message.agent_id})` : "Agent";
}

/** A Unix-seconds stamp in local time, or "—". */
export function unixTime(seconds?: number | null): string {
  return seconds ? new Date(seconds * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}
