/**
 * Motet React - Conversations Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The signed-in person's conversations for a list component: the rows
 *     as the API orders them, whether they are being read, why they could
 *     not be, and reload, rename and remove. A rename or a removal changes
 *     the list once the server has answered, so the list never shows what
 *     the server refused.
 *
 * Dependencies:
 *     - react: useCallback, useEffect, useMemo, useRef, useState
 *     - @motet/client: listConversations, updateConversationTitle, deleteConversation
 *     - ./MotetProvider: the tree's access
 *
 * Usage:
 *     const { conversations, loading, error, reload, rename, remove } = useConversations({ agentId });
 *     conversations.map((c) => <button key={c.id} onClick={() => open(c.id)}>{c.title || "Untitled"}</button>)
 *     await rename(id, "Quarterly report");
 *     await remove(id, { deleteFiles: true });
 *
 * Notes:
 *     - Motet lists one agent's conversations at a time: ``agentId`` names
 *       the agent, and without it the list is the default agent's. An app
 *       that lets the person choose an agent passes the chosen one
 *     - A conversation exists on the server from its first turn: call
 *       ``reload`` after a turn of a new conversation ends to list it
 *     - ``rename`` and ``remove`` throw ``MotetApiError`` when the server
 *       refuses; the list is unchanged then
 *     - ``signedOut`` is true when the server answered 401: the list is
 *       empty and ``error`` is null
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  deleteConversation, listConversations, updateConversationTitle, type ConversationItem,
  type DeleteConversationOptions,
} from "@motet/client";

import { useMotet } from "./MotetProvider.tsx";

export type UseConversationsOptions = {
  /** The agent whose conversations are listed, by qualified id; the default agent when not given. */
  agentId?: string;
  /** Only the conversations on this surface. */
  surfaceId?: string;
};

export type UseConversationsResult = {
  /** The person's conversations, in the API's order. */
  conversations: ConversationItem[];
  /** True while the list is being read. */
  loading: boolean;
  /** Why the list could not be read; null otherwise. */
  error: unknown;
  /** True when the server answered that nobody is signed in. */
  signedOut: boolean;
  /** Read the list again. */
  reload: () => Promise<void>;
  /** Rename a conversation; the row changes once the server has answered. */
  rename: (conversationId: string, title: string) => Promise<void>;
  /** Delete a conversation (its files too with ``deleteFiles``); the row goes once the server has answered. */
  remove: (conversationId: string, options?: DeleteConversationOptions) => Promise<void>;
};

/** The list with one conversation's title changed. */
export function withTitle(rows: ConversationItem[], conversationId: string, title: string): ConversationItem[] {
  return rows.map((row) => (row.id === conversationId ? { ...row, title } : row));
}

/** The list without one conversation. */
export function withoutConversation(rows: ConversationItem[], conversationId: string): ConversationItem[] {
  return rows.filter((row) => row.id !== conversationId);
}

export function useConversations(options: UseConversationsOptions = {}): UseConversationsResult {
  const { access } = useMotet();
  const { agentId, surfaceId } = options;
  const [conversations, setConversations] = useState<ConversationItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [signedOut, setSignedOut] = useState(false);
  // The newest read wins: an answer to an older one (another agent, a slower request) is dropped.
  const reads = useRef(0);

  const reload = useCallback(async () => {
    const read = ++reads.current;
    setLoading(true);
    try {
      const found = await listConversations(access, { agent_id: agentId, surface_id: surfaceId });
      if (read !== reads.current) return;
      setConversations(found ?? []);
      setSignedOut(found === null);
      setError(null);
    } catch (failure) {
      if (read !== reads.current) return;
      setError(failure);
    } finally {
      if (read === reads.current) setLoading(false);
    }
  }, [access, agentId, surfaceId]);

  useEffect(() => {
    void reload();
    return () => {
      reads.current += 1;
    };
  }, [reload]);

  const rename = useCallback(async (conversationId: string, title: string) => {
    const saved = await updateConversationTitle(access, conversationId, title);
    setConversations((rows) => withTitle(rows, conversationId, saved.title));
  }, [access]);

  const remove = useCallback(async (conversationId: string, removeOptions?: DeleteConversationOptions) => {
    await deleteConversation(access, conversationId, removeOptions);
    setConversations((rows) => withoutConversation(rows, conversationId));
  }, [access]);

  return useMemo(
    () => ({ conversations, loading, error, signedOut, reload, rename, remove }),
    [conversations, loading, error, signedOut, reload, rename, remove],
  );
}
