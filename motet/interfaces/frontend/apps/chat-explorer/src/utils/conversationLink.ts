/**
 * Motet - Chat Explorer - Conversation Links
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The address of one conversation: ``/chat/<organization>/c/<conversation>``.
 *     ``conversationFromPath`` reads the conversation an address names and
 *     ``conversationPath`` writes one. The project is not in the address:
 *     a conversation belongs to one project.
 *
 * Usage:
 *     conversationFromPath("/chat/acme/c/abc123");   // "abc123"
 *     conversationPath("acme", "abc123");            // "/chat/acme/c/abc123"
 *     conversationPath("acme", "");                  // "/chat/acme"
 */

/** Chat Explorer's path on the server. */
export const CHAT_BASE = "/chat";
/** The segment before a conversation id. */
export const CONVERSATION_SEGMENT = "c";

/** The conversation ``pathname`` names, or "" (another app, no conversation, or an id that does not decode). */
export function conversationFromPath(pathname: string): string {
  const path = String(pathname || "");
  if (path !== CHAT_BASE && !path.startsWith(`${CHAT_BASE}/`)) return "";
  const segments = path.slice(CHAT_BASE.length).split("/").filter(Boolean);
  if (segments.length !== 3 || segments[1] !== CONVERSATION_SEGMENT) return "";
  try {
    return decodeURIComponent(segments[2]).trim();
  } catch {
    return "";
  }
}

/** The address of ``conversationId`` in ``organization``; the organization's start page when there is no id. */
export function conversationPath(organization: string, conversationId: string): string {
  const org = String(organization || "").trim().toLowerCase();
  const root = org ? `${CHAT_BASE}/${org}` : CHAT_BASE;
  const id = String(conversationId || "").trim();
  return org && id ? `${root}/${CONVERSATION_SEGMENT}/${encodeURIComponent(id)}` : root;
}
