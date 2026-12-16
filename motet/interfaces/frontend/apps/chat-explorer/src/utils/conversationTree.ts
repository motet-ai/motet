/**
 * Motet - Chat Explorer - Conversation Tree
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     The conversation list as a tree: a chat a sub-agent ran (its
 *     ``parent_conversation_id`` names the chat that started it) sits under
 *     that chat instead of in the list. ``nestConversations`` turns the flat
 *     list into the rows to show: top-level chats in the list's order, each
 *     followed, when it is expanded, by its sub-agent chats, oldest first,
 *     one level deeper. A chat whose parent is not in the list is top-level.
 *     With a ``match`` (the title search), a row shows when it or a chat
 *     under it matches, and a parent with a match under it is shown open.
 *     ``ancestorsOf`` names the chats above one, so the list can open the
 *     path to the chat on screen.
 *
 * Dependencies:
 *     - None (pure functions; ``conversationTree.test.ts`` checks them)
 *
 * Usage:
 *     const rows = nestConversations(conversations, { expanded, match: (c) => matchesTitle(c.label, q) });
 *     const open = new Set([...expanded, ...ancestorsOf(conversations, activeKey)]);
 *
 * Notes:
 *     - A parent's position is its own; its sub-agent chats never move it.
 *     - A loop of parent links (not expected) does not hide its chats: they
 *       are top-level, and each shows once.
 */

export type TreeConversation = {
  key: string;
  timestamp?: number;
  parent_conversation_id?: string | null;
};

export type TreeRow<T> = {
  conversation: T;
  /** 0 for a top-level chat, 1 for a sub-agent chat under it, and so on. */
  depth: number;
  /** Its sub-agent chats in the list (all of them, shown or not). */
  childCount: number;
  /** Whether its sub-agent chats are shown below it. */
  expanded: boolean;
};

/** The chats above ``key`` in ``byKey``, nearest first; a loop ends with ``key`` itself. */
function parentChain<T extends TreeConversation>(byKey: ReadonlyMap<string, T>, key: string): string[] {
  const path: string[] = [];
  let parent = byKey.get(key)?.parent_conversation_id;
  while (parent && byKey.has(parent) && !path.includes(parent)) {
    path.push(parent);
    if (parent === key) break;
    parent = byKey.get(parent)?.parent_conversation_id;
  }
  return path;
}

function childrenByParent<T extends TreeConversation>(list: T[], byKey: ReadonlyMap<string, T>): Map<string, T[]> {
  const children = new Map<string, T[]>();
  for (const c of list) {
    const parent = c.parent_conversation_id;
    if (!parent || parent === c.key || !byKey.has(parent)) continue;
    const siblings = children.get(parent) ?? [];
    siblings.push(c);
    children.set(parent, siblings);
  }
  // Oldest first: the order the sub-agents were started in.
  for (const siblings of children.values()) siblings.sort((a, b) => (a.timestamp ?? 0) - (b.timestamp ?? 0));
  return children;
}

export function nestConversations<T extends TreeConversation>(
  list: T[],
  options: { expanded: ReadonlySet<string>; match?: (c: T) => boolean },
): TreeRow<T>[] {
  const byKey = new Map(list.map((c) => [c.key, c]));
  const children = childrenByParent(list, byKey);
  // A chat in a loop of parent links is top-level, so it still shows.
  const isChild = new Set(
    [...children.values()].flat().filter((c) => !parentChain(byKey, c.key).includes(c.key)).map((c) => c.key),
  );
  const { expanded, match } = options;

  // With a match: which chats match themselves or have a match under them.
  const shows = new Map<string, boolean>();
  const visiting = new Set<string>();
  const showsInSearch = (c: T): boolean => {
    const known = shows.get(c.key);
    if (known !== undefined) return known;
    if (visiting.has(c.key)) return false;
    visiting.add(c.key);
    const result = Boolean(match?.(c)) || (children.get(c.key) ?? []).some(showsInSearch);
    visiting.delete(c.key);
    shows.set(c.key, result);
    return result;
  };

  const rows: TreeRow<T>[] = [];
  const placed = new Set<string>();
  const place = (c: T, depth: number) => {
    if (placed.has(c.key)) return;
    if (match && !showsInSearch(c)) return;
    placed.add(c.key);
    const under = children.get(c.key) ?? [];
    const open = under.length > 0 && (match ? under.some(showsInSearch) : expanded.has(c.key));
    rows.push({ conversation: c, depth, childCount: under.length, expanded: open });
    if (open) for (const child of under) place(child, depth + 1);
  };
  for (const c of list) if (!isChild.has(c.key)) place(c, 0);
  return rows;
}

/**
 * The chats above ``key``, nearest first; [] for a top-level chat or one not
 * in the list. A loop of parent links ends with ``key`` itself.
 */
export function ancestorsOf<T extends TreeConversation>(list: T[], key: string): string[] {
  return parentChain(new Map(list.map((c) => [c.key, c])), key);
}
