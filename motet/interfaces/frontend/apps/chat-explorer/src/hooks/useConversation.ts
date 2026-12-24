/**
 * Motet - Chat Explorer - Conversation Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Ant Design X adapter for the shared useConversationManager hook.
 *     Bridges useXConversations (Ant Design X SDK) to the framework-agnostic
 *     ConversationStore interface from @motet/ui-common.
 *
 *     All CRUD, API sync, caching, and scope logic lives in
 *     useConversationManager. This file only provides the Ant Design X
 *     state layer.
 *
 * Dependencies:
 *     - @ant-design/x-sdk: useXConversations
 *     - @motet/ui-common: useConversationManager, computeInitialConversations,
 *       authIdentityKey
 *
 * Usage:
 *     const result = useConversation(auth, scope);
 *
 * Notes:
 *     - Storage prefix is chat_explorer_conversation, one per organization
 *       (``chat_explorer_conversation@acme``): tabs in different
 *       organizations share localStorage.
 *     - A conversation the address names (``/chat/<organization>/c/<id>``)
 *       opens as soon as a list holds it; ``waitingForLinked`` is true
 *       until then, or until the person opens another. When the server's list does not hold it, the person is
 *       told once, unless this browser was already on that conversation (a
 *       reload of a chat with no messages yet).
 *     - The boot cache is read only for the principal that wrote it; a
 *       different principal or a signed-out tab starts from a new chat.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { message } from "antd";
import { useXConversations } from "@ant-design/x-sdk";
import {
  useConversationManager,
  computeInitialConversations,
  scopeStorageKey,
  resolvePathOrganization,
  authIdentityKey,
  conversationCachePrefix,
  tabOrganizationFor,
  type ConversationEntry,
  type ConversationListScope,
  type AuthState,
} from "@motet/ui-common";
import { conversationFromPath } from "../utils/conversationLink";

/** localStorage prefix for the cached conversation list and active chat. */
export const CONVERSATION_STORAGE_PREFIX = "chat_explorer_conversation";
export type { ConversationListScope };

/**
 * React hook for managing conversation list and CRUD operations.
 * Wraps the shared useConversationManager with Ant Design X state management.
 */
export function useConversation(auth?: AuthState | null, scope?: ConversationListScope | null) {
  const organization = auth?.jwt ? tabOrganizationFor(auth.jwt) : "";
  const storagePrefix = useMemo(
    () => conversationCachePrefix(CONVERSATION_STORAGE_PREFIX, organization),
    [organization],
  );
  // The conversation the address named when the page loaded, and whether this browser was already on it.
  const [linked] = useState(() => {
    // Only in an organization this sign-in lists: the not-a-member page has no conversation to open.
    const inOrganization = !auth?.jwt || resolvePathOrganization(auth.jwt).status !== "not_member";
    const id = inOrganization ? conversationFromPath(window.location.pathname) : "";
    let wasHere = false;
    try {
      wasHere = Boolean(id) && localStorage.getItem(scopeStorageKey(storagePrefix, scope))?.trim() === id;
    } catch {
      wasHere = false;
    }
    return { id, wasHere };
  });
  const [initial] = useState(() => {
    const computed = computeInitialConversations(storagePrefix, scope, authIdentityKey(auth));
    return linked.id && computed.conversations.some((c) => c.key === linked.id)
      ? { ...computed, activeKey: linked.id }
      : computed;
  });
  const [linkedMissing, setLinkedMissing] = useState(false);
  const onLinkedConversationMissing = useCallback(() => setLinkedMissing(true), []);

  const xConversations = useXConversations({
    defaultConversations: initial.conversations,
    defaultActiveConversationKey: initial.activeKey,
  }) as ReturnType<typeof useXConversations> & {
    setConversations: (list: Array<{ key: string; label: string; timestamp?: number }>) => void;
  };

  // ConversationData extends AnyObject — label/timestamp exist at runtime
  // but aren't declared in the type. Cast through the adapter boundary.
  const manager = useConversationManager(
    {
      conversations: xConversations.conversations as ConversationEntry[],
      activeConversationKey: xConversations.activeConversationKey,
      setActiveConversationKey: xConversations.setActiveConversationKey,
      addConversation: xConversations.addConversation,
      setConversation: xConversations.setConversation,
      removeConversation: xConversations.removeConversation,
      setConversations: xConversations.setConversations,
    },
    auth,
    scope,
    { storageKeyPrefix: storagePrefix, linkedConversationId: linked.id, onLinkedConversationMissing },
  );

  // Tell the person once, after the list had a moment to deliver the conversation in another scope.
  const reached = Boolean(linked.id) && manager.activeConversationKey === linked.id;
  useEffect(() => {
    if (!linkedMissing || reached || linked.wasHere) return;
    const timer = window.setTimeout(() => {
      void message.info("The conversation in this link is not in your list here. It may be in another project, or belong to someone else.", 8);
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [linkedMissing, reached, linked.wasHere]);

  return { ...manager, waitingForLinked: manager.linkedPending && !reached && !linkedMissing };
}
