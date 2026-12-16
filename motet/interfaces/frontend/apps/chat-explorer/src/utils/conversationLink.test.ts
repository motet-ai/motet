/**
 * Motet - Chat Explorer - Conversation Links Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Pins the address of a conversation (/chat/<organization>/c/<id>): what
 *     an address names, what is written for an id, and that the two agree
 *     for ids that need encoding.
 *     Run: npx tsx --test src/utils/conversationLink.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { conversationFromPath, conversationPath } from "./conversationLink";

test("an address names a conversation only as /chat/<organization>/c/<id>", () => {
  assert.equal(conversationFromPath("/chat/acme/c/abc123"), "abc123");
  assert.equal(conversationFromPath("/chat/acme/c/abc123/"), "abc123");
  assert.equal(conversationFromPath("/chat/acme"), "");
  assert.equal(conversationFromPath("/chat"), "");
  assert.equal(conversationFromPath("/chat/acme/c"), "");
  assert.equal(conversationFromPath("/chat/acme/x/abc123"), "");
  assert.equal(conversationFromPath("/chat/acme/c/abc/extra"), "");
  assert.equal(conversationFromPath("/manage/acme/c/abc123"), "");
  assert.equal(conversationFromPath("/chatter/acme/c/abc123"), "");
  assert.equal(conversationFromPath("/chat/acme/c/%E0%A4%A"), "");
});

test("an id is written after the organization, and nothing without one", () => {
  assert.equal(conversationPath("Acme", "abc123"), "/chat/acme/c/abc123");
  assert.equal(conversationPath("acme", ""), "/chat/acme");
  assert.equal(conversationPath("", "abc123"), "/chat");
});

test("an id that needs encoding reads back as written", () => {
  const id = "deploy:1f0c/a b";
  const path = conversationPath("acme", id);
  assert.equal(path, "/chat/acme/c/deploy%3A1f0c%2Fa%20b");
  assert.equal(conversationFromPath(path), id);
});
