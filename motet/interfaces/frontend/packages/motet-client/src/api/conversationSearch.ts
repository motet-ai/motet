/**
 * Motet Client - Conversation Search API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Search the signed-in person's own conversations by what was said (GET
 *     /api/v1/memories/conversations/search): each result is a conversation
 *     with the passages that matched. ``includeOlder`` also runs the detailed
 *     search over chats with no message for 30 days; the answer's ``older``
 *     block says whether there are such chats, whether they were searched
 *     and whether that search was refused.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { searchConversations } from "@motet/client";
 *
 *     const { results, older } = await searchConversations(access, "quarterly report", { signal });
 */

import { apiJson, type AccessSource } from "./access.ts";

/** A passage of a conversation that matched, and who said it. */
export type ConversationPassage = { speaker: "you" | "agent" | "summary" | string; text: string };

/** One conversation a search found, with its matching passages. */
export type ConversationSearchResult = {
  conversation_id: string;
  title: string | null;
  at: string;
  date: string;
  passages: ConversationPassage[];
};

/** Whether the detailed search over the person's shelved chats (no message for 30 days) ran. */
export type ConversationOlderSearch = {
  available: boolean;
  searched: boolean;
  refused: string | null;
  scanned?: number | null;
  capped?: boolean | null;
};

/** What a search answers. */
export type ConversationSearchResponse = {
  query: string;
  results: ConversationSearchResult[];
  count: number;
  older?: ConversationOlderSearch | null;
};

/** Most results one search returns (the server's limit). */
export const CONVERSATION_SEARCH_LIMIT = 20;

/** Search the person's own conversations for what was said. */
export function searchConversations(
  access: AccessSource,
  query: string,
  init: { signal?: AbortSignal; includeOlder?: boolean } = {},
): Promise<ConversationSearchResponse> {
  const params = new URLSearchParams({ q: query, limit: String(CONVERSATION_SEARCH_LIMIT) });
  if (init.includeOlder) params.set("include_older", "true");
  return apiJson(access, `/api/v1/memories/conversations/search?${params}`, { signal: init.signal });
}
