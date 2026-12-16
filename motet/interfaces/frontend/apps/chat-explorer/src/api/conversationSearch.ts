/**
 * Motet - Chat Explorer - Conversation Search wording
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What the left rail's search says and decides around the client's
 *     ``searchConversations``. Typing filters the loaded conversation list by
 *     title (``matchesTitle``: every word of the query, in any order,
 *     ignoring case and accents). Chats with no message for 30 days are
 *     shelved; ``older`` in a search's answer says whether the person has any
 *     and whether the detailed search over them ran (on its own when nothing
 *     else matched). ``olderSearchNote`` turns it into the link "Search older
 *     chats too" (which asks again with ``includeOlder``) and a line saying
 *     what happened. ``resultDateText`` words a result's day and
 *     ``plainPassage`` drops the markdown marks a reply's sentence carries;
 *     the helpers are pure, so ``conversationSearch.test.ts`` checks them.
 *
 * Dependencies:
 *     - @motet/client: the ConversationOlderSearch type a search answers with
 *
 * Usage:
 *     const shown = conversations.filter((c) => matchesTitle(c.label, query));
 *     const { offer, note } = olderSearchNote(response.older);
 */

import type { ConversationOlderSearch } from "@motet/client";

function fold(text: string): string {
  return text.normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase();
}

/** True when every word of ``query`` is in ``title`` (any order, case and accents ignored); an empty query matches. */
export function matchesTitle(title: string, query: string): boolean {
  const words = fold(query).split(/\s+/).filter(Boolean);
  if (words.length === 0) return true;
  const haystack = fold(title);
  return words.every((w) => haystack.includes(w));
}

/** A result's day: "Today", "Yesterday", "3 Oct" this year, "3 Oct 2025" before. */
export function resultDateText(date: string, now: Date = new Date(), locale?: string): string {
  const [y, m, d] = date.split("-").map(Number);
  if (!y || !m || !d) return date;
  const day = new Date(y, m - 1, d);
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const days = Math.round((today.getTime() - day.getTime()) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return day.toLocaleDateString(locale, {
    day: "numeric",
    month: "short",
    ...(y === now.getFullYear() ? {} : { year: "numeric" }),
  });
}

/** What a search's ``older`` block offers: the "Search older chats too" link, and a line saying what happened. */
export function olderSearchNote(older: ConversationOlderSearch | null | undefined): {
  offer: boolean;
  note: string | null;
} {
  if (!older || !older.available) return { offer: false, note: null };
  if (older.refused) {
    return { offer: true, note: "Older chats weren't searched: too many searches of them are running. Try again shortly." };
  }
  if (older.searched) {
    return {
      offer: false,
      note: older.capped ? "Older chats searched too (their newest 20,000 messages)." : "Older chats searched too.",
    };
  }
  return { offer: true, note: null };
}

/** A passage without markdown's marks ("**391**", "`code`", "\\(x\\)", "## Heading"), for a one-line preview. */
export function plainPassage(text: string): string {
  return text
    .replace(/\*\*|__|`/g, "")
    .replace(/\\[()[\]]/g, "")
    .replace(/^\s*(#{1,6}|[-*+]|\d+[.)])\s+/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}
