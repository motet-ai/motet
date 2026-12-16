/**
 * Motet - Motet UI Common - Signed-Out Session Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Unit tests for the signed-out session flag helpers, and remote
 *     logout with an expired access token.
 *     Run: npx tsx --test src/components/auth/signedOutSession.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  SIGNED_OUT_STORAGE_KEY,
  clearSignedOutFlag,
  finishRemoteLogout,
  markSignedOut,
  signedOutReason,
  signedOutStorageKey,
  wasSignedOut,
} from "./signedOutSession";

const store = new Map<string, string>();

function installSessionStorage(): void {
  const memory: Storage = {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(key, value);
    },
  };
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    value: memory,
  });
}

installSessionStorage();

test("wasSignedOut is false until markSignedOut", () => {
  store.clear();
  assert.equal(wasSignedOut(), false);
  markSignedOut();
  assert.equal(wasSignedOut(), true);
  assert.equal(store.get(SIGNED_OUT_STORAGE_KEY), "1");
});

test("clearSignedOutFlag drops the session marker", () => {
  store.clear();
  markSignedOut();
  clearSignedOutFlag();
  assert.equal(wasSignedOut(), false);
  assert.equal(store.has(SIGNED_OUT_STORAGE_KEY), false);
});

test("signed-out flags are isolated per app prefix", () => {
  store.clear();
  markSignedOut("admin_dashboard");
  assert.equal(wasSignedOut("admin_dashboard"), true);
  assert.equal(wasSignedOut("chat_explorer"), false);
  assert.equal(store.get(signedOutStorageKey("admin_dashboard")), "1");
  clearSignedOutFlag("admin_dashboard");
  assert.equal(wasSignedOut("admin_dashboard"), false);
});

test("the flag says why: the person chose to sign out, or was idle", () => {
  store.clear();
  assert.equal(signedOutReason("manage"), null);
  markSignedOut("manage");
  assert.equal(signedOutReason("manage"), "chosen");
  markSignedOut("manage", "idle");
  assert.equal(signedOutReason("manage"), "idle");
  assert.equal(wasSignedOut("manage"), true);
  clearSignedOutFlag("manage");
  assert.equal(signedOutReason("manage"), null);
});

test("logout with an expired access token renews through the refresh cookie and signs out with the new one", async () => {
  const calls: Array<{ url: string; auth: string | null; credentials?: RequestCredentials }> = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const auth = new Headers(init?.headers).get("Authorization");
    calls.push({ url, auth, credentials: init?.credentials });
    if (url === "/api/v1/auth/logout") return new Response("{}", { status: auth === "Bearer fresh" ? 200 : 401 });
    if (url === "/api/v1/auth/refresh") return new Response(JSON.stringify({ access_token: "fresh" }), { status: 200 });
    return new Response(JSON.stringify({ url: null }), { status: 200 });
  }) as typeof fetch;
  try {
    await finishRemoteLogout({ headers: { Authorization: "Bearer expired" }, redirectUri: "http://localhost:8000" });
  } finally {
    globalThis.fetch = original;
  }
  assert.deepEqual(calls.slice(0, 3).map((c) => [c.url, c.auth]), [
    ["/api/v1/auth/logout", "Bearer expired"],
    ["/api/v1/auth/refresh", null],
    ["/api/v1/auth/logout", "Bearer fresh"],
  ]);
  assert.equal(calls[1].credentials, "same-origin");
});
