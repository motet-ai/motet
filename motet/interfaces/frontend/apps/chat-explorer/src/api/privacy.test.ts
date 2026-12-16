/**
 * Motet - Chat Explorer - Privacy Notice, asked once: tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The privacy notice is asked once per project and credential and kept,
 *     so the Files and Memory panels share one request; a failure is not
 *     kept, so the next panel open asks again.
 *     Run: npx tsx --test src/api/privacy.test.ts
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { sessionPrivacyNotice } from "./privacy";

const realFetch = globalThis.fetch;
const notice = {
  tenant_id: "acme",
  project_id: "sales",
  admin_data_access: "with_reason",
  file_sharing: "members",
  admin_access_text: "Your organization's admins can …",
  file_sharing_text: "Your files are private until you share one with the project.",
};

function stubFetch(responses: { status: number; body: unknown }[]): string[] {
  const calls: string[] = [];
  globalThis.fetch = (async (url: string) => {
    calls.push(url);
    const next = responses[Math.min(calls.length - 1, responses.length - 1)];
    return new Response(JSON.stringify(next.body), { status: next.status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
  return calls;
}

afterEach(() => {
  globalThis.fetch = realFetch;
});

test("the notice is read once per project and kept", async () => {
  const calls = stubFetch([{ status: 200, body: notice }]);
  const headers = { Authorization: "Bearer one", "X-Project-Id": "sales" };
  const first = await sessionPrivacyNotice(headers, "sales");
  const second = await sessionPrivacyNotice(headers, "sales");
  assert.equal(first.admin_access_text, notice.admin_access_text);
  assert.equal(second, first);
  assert.deepEqual(calls, ["/api/v1/privacy/notice"]);
  await sessionPrivacyNotice({ ...headers, "X-Project-Id": "ops" }, "ops");
  assert.equal(calls.length, 2);
});

test("a failed read is not kept: the next open asks again", async () => {
  const calls = stubFetch([
    { status: 503, body: { detail: "The privacy notice cannot be read right now" } },
    { status: 200, body: notice },
  ]);
  const headers = { Authorization: "Bearer two", "X-Project-Id": "sales" };
  await assert.rejects(sessionPrivacyNotice(headers, "sales"));
  const retried = await sessionPrivacyNotice(headers, "sales");
  assert.equal(retried.file_sharing, "members");
  assert.equal(calls.length, 2);
});
