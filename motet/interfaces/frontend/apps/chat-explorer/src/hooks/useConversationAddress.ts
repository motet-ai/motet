/**
 * Motet - Chat Explorer - Conversation Address Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Keeps the page's address on the open conversation
 *     (``/chat/<organization>/c/<conversation>``). Opening another
 *     conversation adds a history entry, so Back and Forward move between
 *     conversations; the first address written after the page loads
 *     replaces the one it loaded with. While the address still names a
 *     conversation the list has not delivered (``waitingForLinked``), the
 *     address is left alone.
 *
 * Dependencies:
 *     - ../utils/conversationLink: conversationFromPath, conversationPath
 *     - @motet/ui-common: organizationFromPath (the organization the address names)
 *     - Browser history and location
 *
 * Usage:
 *     useConversationAddress({
 *       enabled: authenticated,
 *       waitingForLinked,
 *       activeConversationKey,
 *       conversations,
 *       onNavigate: handleConversationChange,
 *     });
 *
 * Notes:
 *     - The query and hash are kept on every write.
 *     - Back or Forward to a conversation that is no longer in the list
 *       changes nothing on screen; the address is corrected to the open one.
 */
import { useEffect, useRef } from "react";
import { organizationFromPath } from "@motet/ui-common";
import { CHAT_BASE, conversationFromPath, conversationPath } from "../utils/conversationLink";

export interface ConversationAddressOptions {
  /** Signed in, with the shell on screen. */
  enabled: boolean;
  /** The address names a conversation the list has not delivered yet. */
  waitingForLinked: boolean;
  activeConversationKey: string;
  conversations: Array<{ key?: string }>;
  /** Open a conversation that is in the list (Back / Forward). */
  onNavigate: (conversationId: string) => void;
}

export function useConversationAddress(options: ConversationAddressOptions): void {
  const { enabled, waitingForLinked, activeConversationKey, conversations, onNavigate } = options;
  const wroteOnce = useRef(false);
  const fromHistory = useRef(false);
  const latest = useRef({ conversations, onNavigate, activeConversationKey });
  latest.current = { conversations, onNavigate, activeConversationKey };

  useEffect(() => {
    if (!enabled || waitingForLinked || !activeConversationKey) return;
    const organization = organizationFromPath(CHAT_BASE);
    if (!organization) return;
    const target = conversationPath(organization, activeConversationKey);
    const viaHistory = fromHistory.current;
    fromHistory.current = false;
    if (window.location.pathname === target) {
      wroteOnce.current = true;
      return;
    }
    const address = `${target}${window.location.search}${window.location.hash}`;
    if (wroteOnce.current && !viaHistory) window.history.pushState(null, "", address);
    else window.history.replaceState(window.history.state, "", address);
    wroteOnce.current = true;
  }, [enabled, waitingForLinked, activeConversationKey]);

  useEffect(() => {
    if (!enabled) return;
    const onPopState = () => {
      const { conversations: list, onNavigate: navigate, activeConversationKey: active } = latest.current;
      const id = conversationFromPath(window.location.pathname);
      if (id && id !== active && list.some((c) => c.key === id)) {
        fromHistory.current = true;
        navigate(id);
        return;
      }
      // Not a conversation this list holds: put the address back on the open one.
      const organization = organizationFromPath(CHAT_BASE);
      if (organization && active) {
        const target = conversationPath(organization, active);
        if (window.location.pathname !== target) {
          window.history.replaceState(window.history.state, "", `${target}${window.location.search}${window.location.hash}`);
        }
      }
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [enabled]);
}
