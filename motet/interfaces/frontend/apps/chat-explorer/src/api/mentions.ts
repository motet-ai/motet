/**
 * Motet - Chat Explorer - Mentions of other conversations
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The composer's @: which conversations can be named, what is typed after
 *     the @, the text once one is picked, and which of the picked ones the
 *     sent text still names.
 *
 * Dependencies:
 *     - none
 *
 * Usage:
 *     const query = mentionQuery(text);                    // null: no @ being typed
 *     const rows = mentionable(conversations, activeId, query);
 *     setText(withMention(text, rows[0].title));
 *     const mentions = mentionsIn(text, picked);           // sent with the message
 *     const title = mentionsLast(text, rows.map((r) => r.title));
 *
 * Notes:
 *     - A long title is cut short, in the list and in the message's ``@``.
 *     - Only the person's own top-level conversations are offered, never one
 *       marked "don't remember this chat": the server refuses those.
 */

export type Mention = { id: string; title: string };

/** A conversation list row, as far as mentioning it goes. */
export type MentionRow = {
  key?: string;
  label?: unknown;
  parent_conversation_id?: string | null;
  memory_extraction?: boolean;
};

/** How many conversations one message can name (the chat route's limit). */
export const MAX_MENTIONS = 5;
const SHOWN = 8;
const TYPING = /(^|\s)@([^\s@]{0,60})$/;
const TITLE_CHARS = 40;

/** A title short enough to stand in the message: a chat is often titled with its whole first message. */
export function shortTitle(title: string): string {
  return title.length > TITLE_CHARS ? `${title.slice(0, TITLE_CHARS - 1).trimEnd()}…` : title;
}

/**
 * ``text`` as a chat's title: the conversations it opens by naming (``titles``, as the picker writes
 * them) go behind what was asked. A list cuts a title short, so chats that begin by naming the same one
 * would otherwise all read alike. Unchanged when it names none first, or nothing but names.
 */
export function mentionsLast(text: string, titles: readonly string[]): string {
  const longestFirst = [...titles].filter(Boolean).sort((a, b) => b.length - a.length);
  const named: string[] = [];
  let rest = text.trim();
  for (;;) {
    const title = longestFirst.find((t) => rest.startsWith(`@${t}`));
    if (!title) break;
    named.push(`@${title}`);
    rest = rest.slice(title.length + 1).replace(/^[\s,.:;-]+/, "");
  }
  return named.length && rest ? `${rest} (${named.join(", ")})` : text;
}

/** What is being typed after an @ at the end of the text; null when nothing is. */
export function mentionQuery(text: string): string | null {
  const match = TYPING.exec(text);
  return match ? match[2] : null;
}

/** The conversations the person can name whose title holds ``query``, newest first as the list gives them. */
export function mentionable(rows: readonly MentionRow[], activeId: string, query: string): Mention[] {
  const wanted = query.trim().toLowerCase();
  const starts: Mention[] = [];
  const holds: Mention[] = [];
  for (const row of rows) {
    const id = String(row.key || "");
    const title = typeof row.label === "string" ? row.label.trim() : "";
    if (!id || id === activeId || !title || title === "New Chat") continue;
    if (row.parent_conversation_id || row.memory_extraction === false) continue;
    if (wanted && !title.toLowerCase().includes(wanted)) continue;
    (title.toLowerCase().startsWith(wanted) ? starts : holds).push({ id, title: shortTitle(title) });
  }
  return [...starts, ...holds].slice(0, SHOWN);
}

/** ``text`` with the @ being typed replaced by the picked conversation's title. */
export function withMention(text: string, title: string): string {
  return text.replace(TYPING, (_all, before: string) => `${before}@${title} `);
}

/** The ids of the picked conversations the text still names. */
export function mentionsIn(text: string, picked: readonly Mention[]): string[] {
  const named = picked.filter((m) => text.includes(`@${m.title}`)).map((m) => m.id);
  return [...new Set(named)].slice(0, MAX_MENTIONS);
}
