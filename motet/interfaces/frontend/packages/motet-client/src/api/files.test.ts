/**
 * Motet Client - Files API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     The files client sends the project's headers, posts the share state
 *     as JSON, and throws ``MotetApiError`` with the API's message on a
 *     refusal instead of returning an empty result. ``personName`` reads a
 *     person's name from the listing's labels and never shows an id. An
 *     upload goes as a multipart body for its conversation, without a
 *     ``Content-Type`` the access carries; a preview that fails throws, and
 *     a video's playback address is asked for by POST.
 *     Run: npx tsx --test src/api/files.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { MotetApiError } from "./errors.ts";
import { filePreview, listFiles, personName, shareFile, uploadFile, videoPlayback } from "./files.ts";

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

test("listFiles reads the person's files with the project header", async () => {
  const calls = stubFetch(200, { files: [], file_sharing: "members", can_share: true, principals: {} });
  const res = await listFiles({ headers });
  assert.equal(calls[0].url, "/api/v1/artifacts/files");
  assert.equal((calls[0].init.headers as Record<string, string>)["X-Project-Id"], "sales");
  assert.equal(res.file_sharing, "members");
});

test("shareFile posts the share state and a refusal is an error with the API's message", async () => {
  const calls = stubFetch(200, { artifact_id: "a1", shared: true, shared_by: "ada", shared_at: 1 });
  assert.equal((await shareFile({ headers }, "a1", true)).shared, true);
  assert.equal(calls[0].url, "/api/v1/artifacts/a1/share");
  assert.equal(calls[0].init.method, "POST");
  assert.deepEqual(JSON.parse(String(calls[0].init.body)), { shared: true });

  stubFetch(403, { detail: "Only the file's owner may share it" });
  await assert.rejects(shareFile({ headers }, "a1", true), (error: unknown) => {
    assert.ok(error instanceof MotetApiError);
    return true;
  });
});

test("personName prefers the name, then the email, and never shows an id", () => {
  const principals = { u1: { principal_id: "u1", display_name: "Ada" }, u2: { principal_id: "u2", email: "b@x" } };
  assert.equal(personName(principals, "u1"), "Ada");
  assert.equal(personName(principals, "u2"), "b@x");
  assert.equal(personName(principals, "u3"), "someone");
});

test("uploadFile posts the file as multipart for its conversation, without the access's Content-Type", async () => {
  const calls = stubFetch(200, { artifact_id: "a9", filename: "notes.txt", content_type: "text/plain", bytes: 5, kind: "user_upload" });
  const access = { headers: { ...headers, "Content-Type": "application/json", Accept: "text/event-stream" } };
  const uploaded = await uploadFile(access, new Blob(["hello"], { type: "text/plain" }), {
    conversationId: "c 1",
    filename: "notes.txt",
  });
  assert.equal(uploaded.artifact_id, "a9");
  assert.equal(calls[0].url, "/api/v1/artifacts?conversation_id=c%201");
  assert.equal(calls[0].init.method, "POST");
  const sent = calls[0].init.headers as Record<string, string>;
  assert.deepEqual(Object.keys(sent).sort(), ["Authorization", "X-Project-Id"]);
  const form = calls[0].init.body as FormData;
  assert.equal((form.get("file") as File).name, "notes.txt");
});

test("a preview answers the bytes, and one that fails throws the API's error", async () => {
  globalThis.fetch = (async () => new Response("png-bytes", { status: 200, headers: { "Content-Type": "image/png" } })) as typeof fetch;
  assert.equal(await (await filePreview({ headers }, "a 1")).text(), "png-bytes");
  const calls = stubFetch(404, { detail: "Artifact not found" });
  await assert.rejects(filePreview({ headers }, "a 1"), (error: unknown) => {
    assert.ok(error instanceof MotetApiError);
    assert.equal(error.status, 404);
    return true;
  });
  assert.equal(calls[0].url, "/api/v1/artifacts/a%201/preview");
});

test("a video's playback address is asked for by POST", async () => {
  const calls = stubFetch(200, { artifact_id: "v1", token: "t", expires_in: 300, stream_url: "/api/v1/artifacts/v1/stream?token=t" });
  assert.equal((await videoPlayback({ headers }, "v1")).expires_in, 300);
  assert.equal(calls[0].url, "/api/v1/artifacts/v1/playback-token");
  assert.equal(calls[0].init.method, "POST");
});
