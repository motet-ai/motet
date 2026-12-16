/**
 * Motet Client - Memory Facts API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Unit tests for the Memory facts client with a stubbed fetch: each
 *     call hits the right route and method with the caller's headers (the
 *     project header included), and a failed response or network error
 *     throws ``MotetApiError`` with the API's message instead of returning
 *     an empty result.
 *     Run: npx tsx --test src/api/memoryFacts.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { MotetApiError } from "./errors.ts";
import { createFact, forgetFact, listFacts, setConversationExtraction, updateFact } from "./memoryFacts.ts";

type Call = { url: string; init: RequestInit };
const realFetch = globalThis.fetch;
const headers = { Authorization: "Bearer t", "X-Project-Id": "sales" };

function stubFetch(status: number, body: unknown): Call[] {
  const calls: Call[] = [];
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    calls.push({ url, init });
    return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return calls;
}

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("listFacts asks for replaced facts too and sends the project header", async () => {
  const calls = stubFetch(200, { facts: [], count: 0, tenant_id: "acme", project_id: "sales" });
  const res = await listFacts({ headers });
  assert.equal(calls[0].url, "/api/v1/memories/facts?include_superseded=true");
  assert.equal((calls[0].init.headers as Record<string, string>)["X-Project-Id"], "sales");
  assert.deepEqual(res.facts, []);
});

test("createFact posts the text as JSON", async () => {
  const calls = stubFetch(200, { fact: { id: "f1" }, superseded: [] });
  await createFact({ headers }, { text: "I'm vegetarian" });
  assert.equal(calls[0].url, "/api/v1/memories/facts");
  assert.equal(calls[0].init.method, "POST");
  assert.deepEqual(JSON.parse(String(calls[0].init.body)), { text: "I'm vegetarian" });
  assert.equal((calls[0].init.headers as Record<string, string>)["Content-Type"], "application/json");
});

test("updateFact patches the fact by id; confirm is a field change", async () => {
  const calls = stubFetch(200, { fact: { id: "f/1" }, superseded: [] });
  await updateFact({ headers }, "f/1", { confirm: true });
  assert.equal(calls[0].url, "/api/v1/memories/facts/f%2F1");
  assert.equal(calls[0].init.method, "PATCH");
  assert.deepEqual(JSON.parse(String(calls[0].init.body)), { confirm: true });
});

test("forgetFact deletes and returns the cascade", async () => {
  const calls = stubFetch(200, { deleted: 2, ids: ["f1", "f0"], vector_deleted: 2, cascaded: [{ id: "f0" }] });
  const res = await forgetFact({ headers }, "f1");
  assert.equal(calls[0].init.method, "DELETE");
  assert.equal(res.cascaded.length, 1);
});

test("setConversationExtraction puts enabled=false for don't remember this chat", async () => {
  const calls = stubFetch(200, { conversation_id: "c1", memory_extraction: false });
  const res = await setConversationExtraction({ headers }, "c1", false);
  assert.equal(calls[0].url, "/api/v1/memories/conversations/c1/extraction");
  assert.equal(calls[0].init.method, "PUT");
  assert.deepEqual(JSON.parse(String(calls[0].init.body)), { enabled: false });
  assert.equal(res.memory_extraction, false);
});

test("a failed list throws the API's message, not an empty list", async () => {
  stubFetch(503, { detail: "Memory manager not available" });
  await assert.rejects(listFacts({ headers }), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.message, "Memory manager not available");
    assert.equal(err.status, 503);
    return true;
  });
});

test("a 404 on a new chat surfaces as a MotetApiError with status 404", async () => {
  stubFetch(404, { detail: "No conversation c9 of yours in this project" });
  await assert.rejects(setConversationExtraction({ headers }, "c9", false), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.status, 404);
    return true;
  });
});

test("a network failure throws a retryable network error", async () => {
  globalThis.fetch = (async () => {
    throw new TypeError("Failed to fetch");
  }) as typeof fetch;
  await assert.rejects(listFacts({ headers }), (err: unknown) => {
    assert.ok(err instanceof MotetApiError);
    assert.equal(err.code, "network_error");
    assert.equal(err.retryable, true);
    return true;
  });
});
