/**
 * Motet UI Common - Conversation Cache Storage Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Unit tests for the sidebar cache owner and cleanup: sign-out clears
 *     every scope, a different principal starts empty, the same principal
 *     keeps its cache.
 *     Run: npx tsx --test src/hooks/conversationCacheStorage.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  claimConversationCaches,
  clearConversationCaches,
  conversationCacheOwnerHash,
  conversationCacheOwnerKey,
  conversationCachePrefix,
} from "./conversationCacheStorage";

class MemoryStorage {
  store = new Map<string, string>();
  get length(): number {
    return this.store.size;
  }
  key(index: number): string | null {
    return Array.from(this.store.keys())[index] ?? null;
  }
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

const PREFIX = "chat_explorer_conversation";

function seedCaches(): void {
  storage.setItem(`${PREFIX}_list:core.default:demo_chat`, "[{\"id\":\"a\"}]");
  storage.setItem(`${PREFIX}_current:core.default:demo_chat`, "a");
  storage.setItem(`${PREFIX}_list:core.other:*`, "[{\"id\":\"b\"}]");
  storage.setItem(`${PREFIX}_current:core.other:*`, "b");
  storage.setItem("chat_explorer_dark_mode", "true");
  storage.setItem("chat_explorer_overrides_by_conversation", "{}");
}

test("clearConversationCaches removes every scope's list and active chat only", () => {
  storage.store.clear();
  seedCaches();
  storage.setItem(conversationCacheOwnerKey(PREFIX), "owner");
  clearConversationCaches(PREFIX);
  assert.deepEqual(
    Array.from(storage.store.keys()).sort(),
    ["chat_explorer_dark_mode", "chat_explorer_overrides_by_conversation"],
  );
});

test("each organization has its own cache; claiming one leaves the other, sign-out clears both", () => {
  storage.store.clear();
  const acme = conversationCachePrefix(PREFIX, "Acme");
  const demo = conversationCachePrefix(PREFIX, "demo-org");
  assert.equal(acme, `${PREFIX}@acme`);
  assert.equal(conversationCachePrefix(PREFIX, ""), PREFIX);
  storage.setItem(`${acme}_list:core.default:demo_chat`, "[]");
  storage.setItem(`${demo}_list:core.default:demo_chat`, "[]");
  storage.setItem(`${PREFIX}@acme-dev_list:core.default:demo_chat`, "[]");
  storage.setItem("chat_explorer_dark_mode", "true");
  claimConversationCaches(acme, "jwt:person-1:acme");
  assert.ok(storage.getItem(`${demo}_list:core.default:demo_chat`) !== null);
  assert.ok(storage.getItem(`${PREFIX}@acme-dev_list:core.default:demo_chat`) !== null);
  clearConversationCaches(PREFIX);
  assert.deepEqual(Array.from(storage.store.keys()), ["chat_explorer_dark_mode"]);
});

test("claimConversationCaches keeps the cache for the principal that wrote it", () => {
  storage.store.clear();
  claimConversationCaches(PREFIX, "jwt:alice:acme");
  seedCaches();
  claimConversationCaches(PREFIX, "jwt:alice:acme");
  assert.equal(storage.getItem(`${PREFIX}_current:core.default:demo_chat`), "a");
});

test("claimConversationCaches clears another principal's cache", () => {
  storage.store.clear();
  claimConversationCaches(PREFIX, "jwt:alice:acme");
  seedCaches();
  claimConversationCaches(PREFIX, "jwt:bob:acme");
  assert.equal(storage.getItem(`${PREFIX}_list:core.default:demo_chat`), null);
  assert.equal(storage.getItem(`${PREFIX}_current:core.other:*`), null);
  assert.equal(
    storage.getItem(conversationCacheOwnerKey(PREFIX)),
    conversationCacheOwnerHash("jwt:bob:acme"),
  );
});

test("claimConversationCaches clears an unowned cache and a signed-out tab", () => {
  storage.store.clear();
  seedCaches();
  claimConversationCaches(PREFIX, "jwt:alice:acme");
  assert.equal(storage.getItem(`${PREFIX}_list:core.default:demo_chat`), null);

  seedCaches();
  claimConversationCaches(PREFIX, "");
  assert.equal(storage.getItem(`${PREFIX}_list:core.default:demo_chat`), null);
  assert.equal(storage.getItem(conversationCacheOwnerKey(PREFIX)), null);
});

test("the owner value never holds the identity key in clear", () => {
  storage.store.clear();
  claimConversationCaches(PREFIX, "key:secret-api-key");
  const owner = storage.getItem(conversationCacheOwnerKey(PREFIX)) || "";
  assert.ok(!owner.includes("secret"));
  assert.match(owner, /^[0-9a-f]{8}$/);
});
