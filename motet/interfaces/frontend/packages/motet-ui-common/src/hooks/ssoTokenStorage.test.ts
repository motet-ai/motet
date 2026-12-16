/**
 * Motet - Motet UI Common - SSO Token Storage Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Unit tests for per-app SSO token localStorage keys: every key carries
 *     the app prefix, and an app reads and clears only its own.
 *     Run: npx tsx --test src/hooks/ssoTokenStorage.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  clearSsoTokens,
  preferredSsoAccessToken,
  readSsoTokens,
  ssoTokenKeys,
  writeSsoTokens,
} from "./ssoTokenStorage";

class MemoryStorage {
  store = new Map<string, string>();
  getItem(key: string): string | null {
    return this.store.has(key) ? this.store.get(key)! : null;
  }
  setItem(key: string, value: string): void {
    this.store.set(key, String(value));
  }
  removeItem(key: string): void {
    this.store.delete(key);
  }
}

const storage = new MemoryStorage();
(globalThis as unknown as { localStorage: MemoryStorage }).localStorage = storage;

function longToken(label: string): string {
  return `${label}-${"x".repeat(24)}`;
}

test("ssoTokenKeys prefixes every key", () => {
  assert.deepEqual(ssoTokenKeys("chat_explorer"), {
    jwt: "chat_explorer_jwt_token",
    access: "chat_explorer_access_token",
    id: "chat_explorer_id_token",
  });
});

test("ssoTokenKeys refuses an empty or unsafe prefix", () => {
  for (const bad of ["", "Chat_Explorer", "chat-explorer", "_x"]) {
    assert.throws(() => ssoTokenKeys(bad), /Invalid SSO token storage prefix/);
  }
});

test("write and clear only touch the given prefix", () => {
  storage.store.clear();
  const chat = longToken("chat");
  const manage = longToken("manage");
  writeSsoTokens("chat_explorer", { access: chat, jwt: chat, id: "id-chat" });
  writeSsoTokens("admin_dashboard", { access: manage, jwt: manage, id: "id-manage" });
  clearSsoTokens("chat_explorer");
  assert.equal(storage.getItem("chat_explorer_access_token"), null);
  assert.equal(storage.getItem("chat_explorer_id_token"), null);
  assert.equal(storage.getItem("admin_dashboard_access_token"), manage);
});

test("readSsoTokens reads only the app's own keys", () => {
  storage.store.clear();
  const manage = longToken("manage");
  writeSsoTokens("admin_dashboard", { access: manage, jwt: manage, id: "id-manage" });
  assert.equal(preferredSsoAccessToken(readSsoTokens("chat_explorer")), "");
  const tokens = readSsoTokens("admin_dashboard");
  assert.equal(preferredSsoAccessToken(tokens), manage);
  assert.equal(tokens.id, "id-manage");
});
