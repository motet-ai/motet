/**
 * Motet Client - API Access Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A request goes to the access's API with the access's headers, a
 *     function is asked for the access before each request (so a renewed
 *     token is the one sent), and every failure arrives as ``MotetApiError``
 *     while an abort stays an abort.
 *     Run: npx tsx --test src/api/access.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { apiFetch, apiJson, apiOrigin, apiUrl, bearerAccess, jsonHeaders, taskPath } from "./access.ts";
import { MotetApiError } from "./errors.ts";

type Sent = { url: string; headers: Record<string, string>; method: string };

function recording(answer: () => Response | Promise<Response>): { fetch: typeof fetch; sent: Sent[] } {
  const sent: Sent[] = [];
  const send = (async (url: string, init: RequestInit = {}) => {
    sent.push({ url, headers: { ...(init.headers as Record<string, string>) }, method: String(init.method || "GET") });
    return answer();
  }) as typeof fetch;
  return { fetch: send, sent };
}

const ok = (body: unknown) => () => new Response(JSON.stringify(body), { status: 200 });

test("a path is the page's own without a base, and the API's with one", () => {
  assert.equal(apiUrl({}, "/api/v1/agents"), "/api/v1/agents");
  assert.equal(apiUrl({ baseUrl: "https://motet.example/" }, "/api/v1/agents"), "https://motet.example/api/v1/agents");
  assert.equal(apiOrigin({}, "https://app.example/support"), "https://app.example");
  assert.equal(apiOrigin({ baseUrl: "https://motet.example" }, "https://app.example/support"), "https://motet.example");
  assert.equal(taskPath("t/1"), "/api/v1/tasks/t%2F1");
});

test("a request carries the access's headers, and its own win", async () => {
  const api = recording(ok({ agents: [] }));
  const access = { baseUrl: "https://motet.example", headers: { Authorization: "Bearer t", Accept: "text/event-stream" }, fetch: api.fetch };
  assert.deepEqual(await apiJson(access, "/api/v1/agents", { headers: jsonHeaders({ Accept: "application/json" }) }), { agents: [] });
  assert.deepEqual(api.sent, [{
    url: "https://motet.example/api/v1/agents",
    method: "GET",
    headers: { Authorization: "Bearer t", Accept: "application/json", "Content-Type": "application/json" },
  }]);
});

test("a person the app signed in is sent as a bearer token, asked for before each request", async () => {
  const api = recording(ok({}));
  const tokens = ["first", "renewed"];
  const access = bearerAccess({
    baseUrl: "https://motet.example", organization: "acme", project: "support", fetch: api.fetch,
    getToken: async () => tokens.shift() || "",
  });
  await apiJson(access, "/api/v1/conversations");
  await apiJson(access, "/api/v1/conversations");
  assert.deepEqual(api.sent.map((request) => request.headers), [
    { Authorization: "Bearer first", "X-Motet-Organization": "acme", "X-Project-Id": "support" },
    { Authorization: "Bearer renewed", "X-Motet-Organization": "acme", "X-Project-Id": "support" },
  ]);
  assert.equal(api.sent[0].url, "https://motet.example/api/v1/conversations");

  const plain = recording(ok({}));
  await apiJson(bearerAccess({ fetch: plain.fetch, getToken: () => "t" }), "/api/v1/conversations");
  assert.deepEqual(plain.sent[0].headers, { Authorization: "Bearer t" });
});

test("a refused request and a failed connection are both a MotetApiError; no content answers undefined", async () => {
  const refused = recording(() => new Response(JSON.stringify({ detail: "Not allowed" }), { status: 403 }));
  await assert.rejects(apiJson({ headers: {}, fetch: refused.fetch }, "/api/v1/agents"),
    (error: unknown) => error instanceof MotetApiError && error.status === 403);

  const down = recording(() => { throw new TypeError("fetch failed"); });
  await assert.rejects(apiFetch({ headers: {}, fetch: down.fetch }, "/api/v1/agents"),
    (error: unknown) => error instanceof MotetApiError && error.info.retryable);

  const empty = recording(() => new Response(null, { status: 204 }));
  assert.equal(await apiJson({ headers: {}, fetch: empty.fetch }, "/api/v1/conversations/c1", { method: "DELETE" }), undefined);
});

test("an aborted request stays an abort", async () => {
  const aborted = recording(() => { throw new DOMException("Aborted", "AbortError"); });
  await assert.rejects(apiFetch({ headers: {}, fetch: aborted.fetch }, "/api/v1/chat"),
    (error: unknown) => error instanceof DOMException && error.name === "AbortError");
});
