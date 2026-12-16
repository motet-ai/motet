/**
 * Motet Client - Lockbox API Client Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     The list sends the page's headers and returns each service; one entry
 *     is read by its id; a token is sent once in the body, for every
 *     project unless told otherwise; a use names its consumer in the path;
 *     removing calls the lockbox, with the scope when one is named; each
 *     row's state reads in words; and a service that takes a sign-in is
 *     told from one that takes a token.
 *
 * Usage:
 *     npx tsx --test src/api/lockbox.test.ts
 */
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  acceptsSignIn, entryState, listEntries, onLockboxChange, removeEntry, saveToken, setUse, showEntry, type LockboxEntry,
} from "./lockbox.ts";

type Seen = Array<{ url: string; init: RequestInit }>;

function stubFetch(answer: unknown, seen: Seen): void {
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push({ url, init });
    return new Response(JSON.stringify(answer), { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
}

const row = (extra: Partial<LockboxEntry>): LockboxEntry => ({
  entry: "linear", title: "Linear", description: "", kinds: ["sign_in"], help: "",
  state: "needs_connection", kind: "", scope: "", account: "", last4: "", reconnect_reason: "", uses: [], ...extra,
});

test("the list sends the page's headers and returns each service", async () => {
  const seen: Seen = [];
  stubFetch({ project_id: "alpha", entries: [row({ state: "connected", kind: "sign_in" })] }, seen);
  const rows = await listEntries({ headers: { Authorization: "Bearer t", "X-Project-Id": "alpha" } });
  assert.equal(seen[0].url, "/api/v1/lockbox/entries");
  assert.deepEqual(seen[0].init.headers, { Authorization: "Bearer t", "X-Project-Id": "alpha" });
  assert.equal(rows[0].entry, "linear");
  stubFetch({}, seen);
  assert.deepEqual(await listEntries({ headers: {} }), []);
});

test("one entry is read by its id", async () => {
  const seen: Seen = [];
  stubFetch({ ...row({ state: "connected" }), scopes: ["read"], validated: true }, seen);
  const found = await showEntry({ headers: {} }, "google workspace");
  assert.equal(seen[0].url, "/api/v1/lockbox/entries/google%20workspace");
  assert.equal(found.validated, true);
});

test("a token is sent once, in the body, for every project unless told otherwise", async () => {
  const seen: Seen = [];
  stubFetch(row({ entry: "github", kinds: ["token"], kind: "token", state: "connected", last4: "4f2a" }), seen);
  const saved = await saveToken({ headers: { Authorization: "Bearer t" } }, "github", "ghp_secret");
  assert.equal(seen[0].url, "/api/v1/lockbox/entries/github");
  assert.equal(seen[0].init.method, "PUT");
  assert.deepEqual(JSON.parse(String(seen[0].init.body)), { token: "ghp_secret", every_project: true });
  assert.ok(!seen[0].url.includes("ghp_secret"));
  assert.equal(saved.last4, "4f2a");
  assert.ok(!JSON.stringify(saved).includes("ghp_secret"));
  await saveToken({ headers: {} }, "github", "ghp_secret", { everyProject: false, allow: "mcp:github" });
  assert.deepEqual(JSON.parse(String(seen[1].init.body)),
                   { token: "ghp_secret", every_project: false, allow: "mcp:github" });
});

test("a use names its consumer in the path and is switched by its body", async () => {
  const seen: Seen = [];
  stubFetch({ entry: "github", use: { consumer: "mcp:github", project_id: "alpha", allowed: true, on: false } }, seen);
  const use = await setUse({ headers: {} }, "github", "mcp:github", false);
  assert.equal(seen[0].url, "/api/v1/lockbox/entries/github/uses/mcp%3Agithub");
  assert.deepEqual(JSON.parse(String(seen[0].init.body)), { on: false });
  assert.equal(use.on, false);
});

test("a request says it approves a changed schedule only when the screen's action is that approval", async () => {
  const seen: Seen = [];
  stubFetch({ entry: "github", use: { consumer: "schedule:s1", project_id: "alpha", allowed: true, on: true } }, seen);
  await setUse({ headers: {} }, "github", "schedule:s1", true, "read");
  await setUse({ headers: {} }, "github", "schedule:s1", true, "read", { approveChanged: false });
  await setUse({ headers: {} }, "github", "schedule:s1", true, "read", { approveChanged: true });
  await setUse({ headers: {} }, "github", "schedule:s1", true, undefined, { approveChanged: true });
  assert.deepEqual(seen.map((s) => JSON.parse(String(s.init.body))), [
    { on: true, access: "read" }, { on: true, access: "read" }, { on: true, access: "read", approve_changed: true },
    { on: true, approve_changed: true },
  ]);
  seen.length = 0;
  stubFetch(row({ entry: "github", kinds: ["token"], kind: "token", state: "connected" }), seen);
  await saveToken({ headers: {} }, "github", "ghp_secret", { allow: "schedule:s1" });
  await saveToken({ headers: {} }, "github", "ghp_secret", { allow: "schedule:s1", approveChanged: true });
  assert.deepEqual(seen.map((s) => JSON.parse(String(s.init.body))), [
    { token: "ghp_secret", every_project: true, allow: "schedule:s1" },
    { token: "ghp_secret", every_project: true, allow: "schedule:s1", approve_changed: true },
  ]);
});

test("a view is told once a use, a token or a removal has been stored, and never for a read or a failure", async () => {
  let told = 0;
  const stop = onLockboxChange(() => { told += 1; });
  stubFetch({ entry: "github", use: { consumer: "conversation:c1", project_id: "alpha", allowed: true, on: true } }, []);
  await listEntries({ headers: {} });
  await showEntry({ headers: {} }, "github");
  assert.equal(told, 0);
  await setUse({ headers: {} }, "github", "conversation:c1", true, "read");
  await saveToken({ headers: {} }, "github", "ghp_x");
  await removeEntry({ headers: {} }, "github");
  assert.equal(told, 3);
  globalThis.fetch = (async () => new Response("{}", { status: 500 })) as typeof fetch;
  await assert.rejects(setUse({ headers: {} }, "github", "conversation:c1", false));
  assert.equal(told, 3);
  // A view that stopped listening is not told.
  stop();
  stubFetch({ entry: "github", removed: true }, []);
  await removeEntry({ headers: {} }, "github");
  assert.equal(told, 3);
});

test("removing calls the lockbox, with the scope when one is named", async () => {
  const seen: Seen = [];
  stubFetch({ entry: "linear", removed: true, scope: "project" }, seen);
  await removeEntry({ headers: {} }, "linear");
  await removeEntry({ headers: {} }, "github", "organization");
  assert.deepEqual(seen.map((s) => [s.init.method, s.url]),
                   [["DELETE", "/api/v1/lockbox/entries/linear"],
                    ["DELETE", "/api/v1/lockbox/entries/github?scope=organization"]]);
});

test("a row's state reads in words, a reconnect first", () => {
  assert.equal(entryState(row({ state: "connected" })), "connected");
  assert.equal(entryState(row({ state: "needs_reconnect" })), "needs reconnect");
  assert.equal(entryState(row({})), "not connected");
});

test("a service that takes a sign-in is told from one that takes a token", () => {
  assert.equal(acceptsSignIn(row({})), true);
  assert.equal(acceptsSignIn(row({ entry: "github", kinds: ["token"] })), false);
});
