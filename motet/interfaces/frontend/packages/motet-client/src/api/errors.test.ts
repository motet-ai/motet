/**
 * Motet Client - API Error Contract Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Unit tests for chatTurnErrorFrom (SSE error frames, non-2xx bodies,
 *     older {error}/{detail} shapes), Retry-After parsing,
 *     motetApiErrorFromResponse, and chatTurnErrorFromUnknown.
 *     Run: npx tsx --test src/api/errors.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  GENERIC_ERROR_MESSAGE,
  MotetApiError,
  NETWORK_ERROR_MESSAGE,
  STREAM_LOST_MESSAGE,
  chatTurnErrorFrom,
  chatTurnErrorFromUnknown,
  motetApiErrorFromResponse,
  parseRetryAfter,
  retryAfterHint,
  networkError,
  streamLostError,
} from "./errors.ts";

test("chatTurnErrorFrom: reads the SSE error frame", () => {
  const info = chatTurnErrorFrom({
    error: "No worker is free right now.",
    message: "No worker is free right now.",
    code: "no_worker_available",
    retryable: true,
    retry_after_seconds: 3,
    task_id: "t-1",
    agent_id: "core.default",
  });
  assert.deepEqual(info, {
    code: "no_worker_available",
    message: "No worker is free right now.",
    retryable: true,
    retryAfterSeconds: 3,
    taskId: "t-1",
    agentId: "core.default",
  });
});

test("chatTurnErrorFrom: reads the HTTP body shape and Retry-After", () => {
  const info = chatTurnErrorFrom(
    { detail: "Agent listing unavailable.", code: "unavailable", retryable: true, retry_after_seconds: null },
    { status: 503, retryAfterHeader: "7" },
  );
  assert.equal(info.message, "Agent listing unavailable.");
  assert.equal(info.code, "unavailable");
  assert.equal(info.retryable, true);
  assert.equal(info.retryAfterSeconds, 7);
  assert.equal(info.status, 503);
});

test("chatTurnErrorFrom: older {detail} body takes code and retryable from the status", () => {
  const info = chatTurnErrorFrom({ detail: "Agent listing unavailable: boom" }, { status: 503 });
  assert.equal(info.message, "Agent listing unavailable: boom");
  assert.equal(info.code, "unavailable");
  assert.equal(info.retryable, true);
  assert.equal(info.retryAfterSeconds, null);

  const notFound = chatTurnErrorFrom({ detail: "Unknown agent" }, { status: 404 });
  assert.equal(notFound.code, "not_found");
  assert.equal(notFound.retryable, false);
});

test("chatTurnErrorFrom: explicit retryable false wins over a retryable status", () => {
  const info = chatTurnErrorFrom({ detail: "Denied", code: "access_denied", retryable: false }, { status: 503 });
  assert.equal(info.retryable, false);
});

test("chatTurnErrorFrom: older {error} frame and nested error objects", () => {
  assert.equal(chatTurnErrorFrom({ error: "provider 400" }).message, "provider 400");
  assert.equal(chatTurnErrorFrom({ error: { message: "nested" } }).message, "nested");
  assert.equal(chatTurnErrorFrom("plain text failure").message, "plain text failure");
  assert.equal(chatTurnErrorFrom({ error: "x" }).code, "turn_failed");
});

test("chatTurnErrorFrom: falls back to a generic or status message", () => {
  assert.equal(chatTurnErrorFrom(undefined).message, GENERIC_ERROR_MESSAGE);
  assert.equal(chatTurnErrorFrom({ detail: [{ loc: ["body"], msg: "bad" }] }).message, GENERIC_ERROR_MESSAGE);
  assert.match(chatTurnErrorFrom(undefined, { status: 503 }).message, /unavailable/i);
  assert.equal(chatTurnErrorFrom({}, { fallbackMessage: "from end.content" }).message, "from end.content");
});

test("parseRetryAfter: seconds, HTTP date, and junk", () => {
  assert.equal(parseRetryAfter("12"), 12);
  const now = Date.parse("2026-10-08T12:00:00Z");
  assert.equal(parseRetryAfter("Thu, 08 Oct 2026 12:00:30 GMT", now), 30);
  assert.equal(parseRetryAfter("soon"), null);
  assert.equal(parseRetryAfter(null), null);
});

test("retryAfterHint: only for retryable errors with a wait", () => {
  assert.equal(retryAfterHint({ retryable: true, retryAfterSeconds: 1 }), "Try again in 1 second.");
  assert.equal(retryAfterHint({ retryable: true, retryAfterSeconds: 9 }), "Try again in 9 seconds.");
  assert.equal(retryAfterHint({ retryable: false, retryAfterSeconds: 9 }), "");
  assert.equal(retryAfterHint({ retryable: true, retryAfterSeconds: null }), "");
});

test("motetApiErrorFromResponse: JSON body and Retry-After header", async () => {
  const res = new Response(
    JSON.stringify({ detail: "Your workspace is starting.", code: "tenant_waking", retryable: true }),
    { status: 503, headers: { "Content-Type": "application/json", "Retry-After": "15" } },
  );
  const err = await motetApiErrorFromResponse(res);
  assert.ok(err instanceof MotetApiError);
  assert.equal(err.message, "Your workspace is starting.");
  assert.equal(err.code, "tenant_waking");
  assert.equal(err.status, 503);
  assert.equal(err.retryable, true);
  assert.equal(err.retryAfterSeconds, 15);
});

test("motetApiErrorFromResponse: a non-JSON body never becomes the message", async () => {
  const res = new Response("<html>Bad Gateway</html>", { status: 502 });
  const err = await motetApiErrorFromResponse(res);
  assert.doesNotMatch(err.message, /html/i);
  assert.equal(err.code, "unavailable");
  assert.equal(err.retryable, true);
});

test("chatTurnErrorFromUnknown: network failure, MotetApiError, plain Error", () => {
  const network = chatTurnErrorFromUnknown(new TypeError("Failed to fetch"));
  assert.equal(network.code, "network_error");
  assert.equal(network.message, NETWORK_ERROR_MESSAGE);
  assert.equal(network.retryable, true);

  const api = new MotetApiError({ code: "unavailable", message: "Down", retryable: true, retryAfterSeconds: 2 });
  assert.equal(chatTurnErrorFromUnknown(api), api.info);

  assert.equal(chatTurnErrorFromUnknown(new Error("boom")).message, "boom");
});

test("streamLostError: not retryable and names the task", () => {
  const info = streamLostError("task-9");
  assert.equal(info.code, "stream_lost");
  assert.equal(info.retryable, false);
  assert.equal(info.taskId, "task-9");
  assert.equal(info.message, STREAM_LOST_MESSAGE);
  assert.equal("taskId" in streamLostError(), false);
});

test("networkError: the retryable failure chatTurnErrorFromUnknown gives a fetch TypeError", () => {
  assert.deepEqual(chatTurnErrorFromUnknown(new TypeError("fetch failed")), networkError());
  assert.equal(networkError().code, "network_error");
  assert.equal(networkError().retryable, true);
});
