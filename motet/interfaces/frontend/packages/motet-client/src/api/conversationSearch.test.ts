/**
 * Motet Client - Conversation Search API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The request a message search sends, with and without the older chats.
 *     Run: npx tsx --test src/api/conversationSearch.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { searchConversations } from "./conversationSearch.ts";

test("a message search asks for up to 20 results and sends the query encoded", async () => {
  const seen: string[] = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string) => {
    seen.push(url);
    return new Response(JSON.stringify({ query: "q", results: [], count: 0 }), { status: 200 });
  }) as typeof fetch;
  try {
    await searchConversations({ headers: {} }, "the boat & the dock");
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0], "/api/v1/memories/conversations/search?q=the+boat+%26+the+dock&limit=20");
});

test("asking for older chats adds include_older", async () => {
  const seen: string[] = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: string) => {
    seen.push(url);
    return new Response(JSON.stringify({ query: "q", results: [], count: 0 }), { status: 200 });
  }) as typeof fetch;
  try {
    await searchConversations({ headers: {} }, "boat", { includeOlder: true });
  } finally {
    globalThis.fetch = original;
  }
  assert.equal(seen[0], "/api/v1/memories/conversations/search?q=boat&limit=20&include_older=true");
});
