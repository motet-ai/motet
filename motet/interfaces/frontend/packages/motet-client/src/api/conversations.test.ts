/**
 * Motet Client - Conversations API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for the conversations client's error handling: list and get
 *     throw MotetApiError on failure instead of returning empty results, a
 *     401 list is null, and a never-created conversation id loads as null
 *     (new, empty chat). get sends a page cursor and size, and several pages
 *     join oldest first. fetch is stubbed per test.
 *     Run: npx tsx --test src/api/conversations.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { deleteConversation, getConversation, getConversationPages, listConversations } from "./conversations.ts";
import { MotetApiError } from "./errors.ts";

const realFetch = globalThis.fetch;

function stubFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response>): void {
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) =>
    handler(String(input), init)) as typeof fetch;
}

function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("listConversations: 503 throws the API message instead of an empty list", async () => {
  stubFetch(() =>
    json({ detail: "Conversations are unavailable right now.", code: "unavailable", retryable: true }, 503, {
      "Retry-After": "5",
    }),
  );
  await assert.rejects(listConversations({ headers: {} }), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.message, "Conversations are unavailable right now.");
    assert.equal(err.retryable, true);
    assert.equal(err.retryAfterSeconds, 5);
    return true;
  });
});

test("listConversations: 401 is null (signed out), 200 is the list", async () => {
  stubFetch(() => json({ detail: "Not authenticated" }, 401));
  assert.equal(await listConversations({ headers: {} }), null);

  stubFetch(() =>
    json({ conversations: [{ id: "c1", title: "Hi", created_at: 1, updated_at: 2, parent_conversation_id: null }] }),
  );
  const list = await listConversations({ headers: {} }, { agent_id: "core.default", surface_id: "demo_chat" });
  assert.equal(list?.length, 1);
});

test("listConversations: a network failure throws a retryable network_error", async () => {
  stubFetch(() => {
    throw new TypeError("Failed to fetch");
  });
  await assert.rejects(listConversations({ headers: {} }), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.code, "network_error");
    assert.equal(err.retryable, true);
    return true;
  });
});

test("getConversation: 404 conversation_not_found is a new, empty conversation", async () => {
  stubFetch(() =>
    json({ detail: "Conversation not found", code: "conversation_not_found", retryable: false }, 404),
  );
  assert.equal(await getConversation({ headers: {} }, "fresh-id"), null);
});

test("getConversation: a 404 without conversation_not_found throws", async () => {
  stubFetch(() => json({ detail: "Not Found" }, 404));
  await assert.rejects(getConversation({ headers: {} }, "fresh-id"), /Not Found/);
});

test("getConversation: other failures throw", async () => {
  stubFetch(() => json({ detail: "History unavailable.", code: "unavailable", retryable: true }, 503));
  await assert.rejects(getConversation({ headers: {} }, "c1"), /History unavailable\./);

  stubFetch(() => json({ detail: "Not yours.", code: "access_denied", retryable: false }, 403));
  await assert.rejects(getConversation({ headers: {} }, "c1"), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.code, "access_denied");
    return true;
  });
});

test("deleteConversation: 404 carries conversation_not_found", async () => {
  stubFetch(() => json({ detail: "Conversation not found", code: "conversation_not_found" }, 404));
  await assert.rejects(deleteConversation({ headers: {} }, "never-created"), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.code, "conversation_not_found");
    return true;
  });
});

test("getConversation: the cursor and page size go on the query", async () => {
  const urls: string[] = [];
  stubFetch((url) => {
    urls.push(url);
    return json({ conversation_id: "c1", history: [], counts: {}, parent_conversation_id: null, next_cursor: null });
  });
  await getConversation({ headers: {} }, "c1");
  await getConversation({ headers: {} }, "c1", { cursor: "151", pageSize: 20 });
  assert.deepEqual(urls, ["/api/v1/conversations/c1", "/api/v1/conversations/c1?cursor=151&page_size=20"]);
});

test("getConversationPages: joins the newest pages oldest first and stops at the start", async () => {
  const pages: Record<string, { history: string[]; next: string | null }> = {
    "": { history: ["q3", "a3"], next: "3" },
    "3": { history: ["q2", "a2"], next: "2" },
    "2": { history: ["q1", "a1"], next: null },
  };
  const urls: string[] = [];
  stubFetch((url) => {
    urls.push(url);
    const cursor = new URL(url, "http://x").searchParams.get("cursor") ?? "";
    const page = pages[cursor];
    return json({
      conversation_id: "c1",
      history: page.history.map((content) => ({ role: content.startsWith("q") ? "user" : "assistant", content })),
      counts: {},
      parent_conversation_id: null,
      next_cursor: page.next,
    });
  });
  const two = await getConversationPages({ headers: {} }, "c1", 2);
  assert.deepEqual(two?.history.map((h) => h.content), ["q2", "a2", "q3", "a3"]);
  assert.equal(two?.next_cursor, "2");
  urls.length = 0;
  const all = await getConversationPages({ headers: {} }, "c1", 9);
  assert.deepEqual(all?.history.map((h) => h.content), ["q1", "a1", "q2", "a2", "q3", "a3"]);
  assert.equal(all?.next_cursor, null);
  assert.equal(urls.length, 3);
});
