/**
 * Motet - Motet UI Common - Request Context Storage Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-09-07
 *
 * Description:
 *     Unit tests for per-conversation composer override persistence.
 *     Run: npx tsx --test src/hooks/requestContextStorage.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  defaultRequestOverrides,
  effectiveOverridesForRequest,
  isSavedOverrideModelUsable,
  loadOverridesForConversation,
  looksLikeSingleOverrides,
  parseOverridesMap,
  LAST_USED_OVERRIDES_KEY,
  persistOverrides,
  readLastUsedOverrides,
  readOverridesMap,
  removeOverridesMapEntries,
  seedConversationFromLastUsed,
  writeOverridesMapEntry,
} from "./requestContextStorage";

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
  clear(): void {
    this.store.clear();
  }
}

const storage = new MemoryStorage();
(globalThis as unknown as { localStorage: MemoryStorage }).localStorage = storage;

const MAP_KEY = "overrides_by_conversation";
const LEGACY_KEY = "overrides";
const defaults = defaultRequestOverrides();

test("parseOverridesMap ignores a single Overrides blob", () => {
  assert.deepEqual(
    parseOverridesMap(JSON.stringify({ model_provider: "openai", model_name: "gpt-5" })),
    {},
  );
  assert.equal(looksLikeSingleOverrides({ model_provider: "openai" }), true);
});

test("write then load restores model and thinking for that conversation only", () => {
  storage.clear();
  const a = defaultRequestOverrides({
    model_provider: "anthropic",
    model_name: "claude-sonnet-4",
    enable_thinking: true,
    reasoning_effort: "high",
  });
  writeOverridesMapEntry(MAP_KEY, "conv-a", a);
  writeOverridesMapEntry(MAP_KEY, "conv-b", defaultRequestOverrides({
    model_provider: "openai",
    model_name: "gpt-5",
  }));

  assert.deepEqual(loadOverridesForConversation(MAP_KEY, "conv-a", defaults), {
    ...defaults,
    ...a,
  });
  assert.equal(
    loadOverridesForConversation(MAP_KEY, "conv-b", defaults).model_name,
    "gpt-5",
  );
  assert.deepEqual(
    loadOverridesForConversation(MAP_KEY, "conv-c", defaults),
    defaults,
  );
});

test("keyed write merges so another conversation is not clobbered", () => {
  storage.clear();
  writeOverridesMapEntry(MAP_KEY, "conv-a", defaultRequestOverrides({
    model_provider: "openai",
    model_name: "gpt-5",
    enable_thinking: true,
  }));
  writeOverridesMapEntry(MAP_KEY, "conv-b", defaultRequestOverrides({
    model_provider: "moonshot",
    model_name: "kimi-k3",
    enable_thinking: true,
    reasoning_effort: "max",
  }));
  persistOverrides(MAP_KEY, "conv-a", defaultRequestOverrides({
    model_provider: "openai",
    model_name: "gpt-5.6",
    enable_thinking: false,
  }));

  const map = readOverridesMap(MAP_KEY);
  assert.equal(map["conv-a"].model_name, "gpt-5.6");
  assert.equal(map["conv-a"].enable_thinking, false);
  assert.equal(map["conv-b"].model_name, "kimi-k3");
  assert.equal(map["conv-b"].reasoning_effort, "max");
  assert.equal(map[LAST_USED_OVERRIDES_KEY].model_name, "gpt-5.6");
  assert.equal(readLastUsedOverrides(MAP_KEY, defaults)?.enable_thinking, false);
});

test("new conversations copy last saved model and thinking; unsaved chats stay Auto", () => {
  storage.clear();
  persistOverrides(MAP_KEY, "conv-a", defaultRequestOverrides({
    model_provider: "anthropic",
    model_name: "claude-sonnet-4",
    enable_thinking: true,
    reasoning_effort: "high",
  }));

  const seeded = seedConversationFromLastUsed(MAP_KEY, "conv-new", defaults);
  assert.equal(seeded.model_name, "claude-sonnet-4");
  assert.equal(seeded.enable_thinking, true);
  assert.equal(seeded.reasoning_effort, "high");
  assert.equal(
    loadOverridesForConversation(MAP_KEY, "conv-new", defaults).model_name,
    "claude-sonnet-4",
  );
  assert.deepEqual(
    loadOverridesForConversation(MAP_KEY, "older-unsaved", defaults),
    defaults,
  );
});

test("seedConversationFromLastUsed falls back to the current composer when last-used is missing", () => {
  storage.clear();
  const current = defaultRequestOverrides({
    model_provider: "openai",
    model_name: "gpt-5",
    enable_thinking: true,
    reasoning_effort: "low",
  });
  const seeded = seedConversationFromLastUsed(MAP_KEY, "conv-new", defaults, current);
  assert.equal(seeded.model_name, "gpt-5");
  assert.equal(seeded.enable_thinking, true);
  assert.equal(readLastUsedOverrides(MAP_KEY, defaults)?.reasoning_effort, "low");
});

test("legacy single-object key seeds only the first conversation when the map is empty", () => {
  storage.clear();
  storage.setItem(LEGACY_KEY, JSON.stringify({
    model_provider: "openai",
    model_name: "gpt-5",
    enable_thinking: true,
    reasoning_effort: "low",
  }));

  const seeded = loadOverridesForConversation(MAP_KEY, "open-now", defaults, LEGACY_KEY);
  assert.equal(seeded.model_name, "gpt-5");
  assert.equal(seeded.enable_thinking, true);
  assert.equal(seeded.reasoning_effort, "low");

  const other = loadOverridesForConversation(MAP_KEY, "other-chat", defaults, LEGACY_KEY);
  assert.deepEqual(other, defaults);
  assert.equal(readOverridesMap(MAP_KEY)["other-chat"], undefined);
});

test("removeOverridesMapEntries drops deleted conversations", () => {
  storage.clear();
  writeOverridesMapEntry(MAP_KEY, "keep", defaultRequestOverrides({ model_name: "gpt-5" }));
  writeOverridesMapEntry(MAP_KEY, "gone", defaultRequestOverrides({ model_name: "claude" }));
  removeOverridesMapEntries(MAP_KEY, ["gone"]);
  const map = readOverridesMap(MAP_KEY);
  assert.equal(map.keep.model_name, "gpt-5");
  assert.equal(map.gone, undefined);
});

test("isSavedOverrideModelUsable falls back when the catalog lacks a key", () => {
  const saved = defaultRequestOverrides({
    model_provider: "openai",
    model_name: "gpt-5",
  });
  assert.equal(isSavedOverrideModelUsable(saved, []), true);
  assert.equal(
    isSavedOverrideModelUsable(saved, [
      { provider: "openai", name: "gpt-5", requires_api_key: true, has_api_key: false },
    ]),
    false,
  );
  assert.equal(
    isSavedOverrideModelUsable(saved, [
      { provider: "openai", name: "gpt-5", requires_api_key: true, has_api_key: true },
    ]),
    true,
  );
  const missing = effectiveOverridesForRequest(saved, [
    { provider: "anthropic", name: "claude-sonnet-4" },
  ]);
  assert.equal(missing.model_provider, "");
  assert.equal(missing.model_name, "");
  assert.equal(missing.enable_thinking, false);
});
