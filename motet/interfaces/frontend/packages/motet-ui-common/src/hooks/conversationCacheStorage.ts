/**
 * Motet - Motet UI Common - Conversation Cache Storage
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Ownership and cleanup for the sidebar's localStorage cache. The cache
 *     keys (``{prefix}_list:{agent}:{surface}`` and
 *     ``{prefix}_current:{agent}:{surface}``) are not per principal, so an
 *     owner key records whose list they hold. A different principal clears
 *     them before the first paint, and sign-out clears them outright.
 *
 * Dependencies:
 *     - Browser localStorage
 *
 * Usage:
 *     claimConversationCaches("chat_explorer_conversation", authIdentityKey(auth));
 *     clearConversationCaches("chat_explorer_conversation");
 *
 * Notes:
 *     The owner value is a short hash of the identity key, so an API key
 *     identity is never written in clear. One sign-in serves several
 *     organizations, and tabs in different ones share localStorage, so each
 *     organization's cache has its own prefix
 *     (``conversationCachePrefix``: ``{base}@{org}``);
 *     ``clearConversationCaches(base)`` clears every organization's.
 */

/** localStorage key that records which principal the cache belongs to. */
export function conversationCacheOwnerKey(prefix: string): string {
  return `${prefix}_owner`;
}

/** FNV-1a hash of an identity key, as hex. */
export function conversationCacheOwnerHash(identity: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < identity.length; i += 1) {
    hash ^= identity.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash.toString(16).padStart(8, "0");
}

/** The cache prefix for one organization's lists under ``base`` (``base`` itself without one). */
export function conversationCachePrefix(base: string, organization?: string | null): string {
  const org = (organization || "").trim().toLowerCase();
  return org ? `${base}@${org}` : base;
}

const CACHE_KEY_REST = /^(@[a-z0-9-]+)?(_list:|_current:|_owner$)/;

/** Remove every cached list, active conversation, and owner under a prefix, every organization's included. */
export function clearConversationCaches(prefix: string): void {
  try {
    const doomed: string[] = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (!key) continue;
      if (key.startsWith(prefix) && CACHE_KEY_REST.test(key.slice(prefix.length))) {
        doomed.push(key);
      }
    }
    for (const key of doomed) localStorage.removeItem(key);
  } catch {
    // Storage unavailable — nothing cached to clear.
  }
}

/**
 * Make the cache belong to ``identity``. When another principal (or no
 * recorded owner) holds it, clear it first. An empty identity clears it.
 */
export function claimConversationCaches(prefix: string, identity: string): void {
  if (!identity) {
    clearConversationCaches(prefix);
    return;
  }
  const owner = conversationCacheOwnerHash(identity);
  try {
    if (localStorage.getItem(conversationCacheOwnerKey(prefix)) === owner) return;
  } catch {
    return;
  }
  clearConversationCaches(prefix);
  try {
    localStorage.setItem(conversationCacheOwnerKey(prefix), owner);
  } catch {
    // ignore
  }
}
