/**
 * Motet UI Common - Conversations Opened On This Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Which conversations stay when the server's list replaces the one on
 *     screen, and which of them is open afterwards. The server does not know a
 *     new conversation before its first message, and a list asked for earlier
 *     does not hold one opened since. Without this the page would drop it and
 *     open another, and what the person types next would go there.
 *
 * Dependencies:
 *     - ConversationEntry (type only)
 *
 * Usage:
 *     const opened = new OpenedConversations();
 *     opened.create(entry);                          // New conversation
 *     const load = opened.beginLoad();
 *     const rows = await fetchList();
 *     const list = [...opened.missingFrom(rows, load, onScreen), ...rows];
 *     const active = opened.activeIn(list, { linked, stored });
 *
 * Notes:
 *     - One the server listed is the server's from then on: a later list
 *       without it means it was deleted.
 *     - ``clear`` on sign-out, another principal and another agent, surface or
 *       project: nothing opened there is kept.
 */
import type { ConversationEntry } from "./useConversationManager";

type Opened = {
  entry: ConversationEntry;
  /** The last load that may miss it: a list asked for later is right about it. */
  lastLoad: number;
};

export class OpenedConversations {
  private loads = 0;
  private opened = new Map<string, Opened>();
  private listed = new Set<string>();
  /** The conversation the person chose last. */
  private chosen = "";

  /** The person started a conversation: it stays until the server lists it. */
  create(entry: ConversationEntry): void {
    this.opened.set(entry.key, { entry, lastLoad: Infinity });
    this.chosen = entry.key;
  }

  /** The person opened a conversation the list did not show: it stays through the load now running. */
  open(entry: ConversationEntry): void {
    if (!this.opened.has(entry.key)) this.opened.set(entry.key, { entry, lastLoad: this.loads });
    this.chosen = entry.key;
  }

  /** The person picked a conversation from the list. */
  choose(key: string): void {
    this.chosen = key;
  }

  /** The person writes in a conversation: one the server has not listed stays, as a new one does. */
  write(entry: ConversationEntry): void {
    if (this.listed.has(entry.key)) this.chosen = entry.key;
    else this.create(entry);
  }

  /** The person deleted it. */
  remove(key: string): void {
    this.opened.delete(key);
    if (this.chosen === key) this.chosen = "";
  }

  clear(): void {
    this.opened.clear();
    this.listed.clear();
    this.chosen = "";
  }

  /** Call as the list is asked for; pass the result with what arrives. */
  beginLoad(): number {
    this.loads += 1;
    return this.loads;
  }

  /** What stays beside the rows of a load, as ``onScreen`` shows it, newest first. */
  missingFrom(rows: ConversationEntry[], load: number, onScreen: ConversationEntry[]): ConversationEntry[] {
    const keys = new Set(rows.map((row) => row.key));
    for (const key of keys) {
      this.listed.add(key);
      const found = this.opened.get(key);
      if (found) found.lastLoad = Math.min(found.lastLoad, load);
    }
    return [...this.opened.values()]
      .filter(({ entry, lastLoad }) => !keys.has(entry.key) && lastLoad >= load)
      .map(({ entry }) => onScreen.find((shown) => shown.key === entry.key) ?? entry)
      .reverse();
  }

  /**
   * The conversation to show in a list: the one the address names, else the
   * person's own choice on this page, else the one this browser had open,
   * else the first. Empty for an empty list.
   */
  activeIn(list: Array<{ key: string }>, wanted: { linked?: string; stored?: string } = {}): string {
    const keys = new Set(list.map((entry) => entry.key));
    return [wanted.linked, this.chosen, wanted.stored].find((key) => key && keys.has(key)) || list[0]?.key || "";
  }
}
