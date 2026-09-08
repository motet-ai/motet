/**
 * Motet UI Common - Request Context Storage
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-09-07
 *
 * Description:
 *     localStorage helpers for composer overrides (model provider/name and
 *     thinking / reasoning-effort). Chat Explorer stores a map keyed by
 *     conversation id so switching chats restores that chat's picker state.
 *     A reserved last-used entry is updated on each save and copied onto new
 *     chats. Existing conversations with no entry stay Auto. A single-object
 *     key can seed the conversation that is open on first load after upgrade.
 *
 * Dependencies:
 *     - Overrides type from ../types/overrides
 *
 * Usage:
 *     const overrides = loadOverridesForConversation(
 *       "chat_explorer_overrides_by_conversation",
 *       conversationId,
 *       defaultRequestOverrides(),
 *       "chat_explorer_overrides",
 *     );
 *
 * Notes:
 *     - Writes re-read the map so two tabs on different conversations merge.
 *     - Unavailable catalog models are not wiped here; callers apply
 *       effectiveOverridesForRequest for display and send only.
 */

import type { Overrides } from "../types/overrides";

/** Map key for the last saved composer overrides (not a conversation id). */
export const LAST_USED_OVERRIDES_KEY = "__last_used__";

export const DEFAULT_REQUEST_OVERRIDES: Overrides = {
  model_provider: "",
  model_name: "",
  model_profile_name: "default",
  enable_thinking: false,
  reasoning_effort: "medium",
};

export type OverridesByConversation = Record<string, Overrides>;

/** Catalog row used to decide whether a saved model can still be selected. */
export type OverrideCatalogModel = {
  provider: string;
  name: string;
  requires_api_key?: boolean;
  has_api_key?: boolean;
};

export function defaultRequestOverrides(extra?: Partial<Overrides>): Overrides {
  return { ...DEFAULT_REQUEST_OVERRIDES, ...extra };
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** True when a parsed object looks like one Overrides blob, not a conversation map. */
export function looksLikeSingleOverrides(value: unknown): boolean {
  if (!isPlainObject(value)) return false;
  return (
    "model_provider" in value ||
    "model_name" in value ||
    "enable_thinking" in value ||
    "reasoning_effort" in value ||
    "model_profile_name" in value
  );
}

export function parseOverridesMap(raw: string | null | undefined): OverridesByConversation {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed) || looksLikeSingleOverrides(parsed)) return {};
    const map: OverridesByConversation = {};
    for (const [key, value] of Object.entries(parsed)) {
      const id = String(key || "").trim();
      if (!id || !isPlainObject(value)) continue;
      map[id] = value as Overrides;
    }
    return map;
  } catch {
    return {};
  }
}

export function readOverridesMap(storageKey: string): OverridesByConversation {
  try {
    return parseOverridesMap(localStorage.getItem(storageKey));
  } catch {
    return {};
  }
}

export function conversationOverrideCount(map: OverridesByConversation): number {
  return Object.keys(map).filter((key) => key !== LAST_USED_OVERRIDES_KEY).length;
}

export function readLastUsedOverrides(
  storageKey: string,
  defaults: Overrides,
): Overrides | null {
  const map = readOverridesMap(storageKey);
  const last = map[LAST_USED_OVERRIDES_KEY];
  if (!last) return null;
  return { ...defaults, ...last };
}

export function writeLastUsedOverrides(storageKey: string, overrides: Overrides): void {
  writeOverridesMapEntry(storageKey, LAST_USED_OVERRIDES_KEY, overrides);
}

/**
 * Copy the last saved composer overrides onto a new conversation id.
 * Falls back to `fallback`, then Auto defaults, and records last-used.
 */
export function seedConversationFromLastUsed(
  storageKey: string,
  conversationId: string,
  defaults: Overrides,
  fallback?: Overrides | null,
): Overrides {
  const id = String(conversationId || "").trim();
  const seeded = readLastUsedOverrides(storageKey, defaults) ?? fallback ?? defaults;
  if (id) {
    writeOverridesMapEntry(storageKey, id, seeded);
  }
  writeLastUsedOverrides(storageKey, seeded);
  return seeded;
}

export function writeOverridesMapEntry(
  storageKey: string,
  conversationId: string,
  overrides: Overrides,
): void {
  const id = String(conversationId || "").trim();
  if (!id) return;
  try {
    const map = readOverridesMap(storageKey);
    map[id] = overrides;
    localStorage.setItem(storageKey, JSON.stringify(map));
  } catch {
    // Ignore quota / private-mode failures (same as the single-object path).
  }
}

export function removeOverridesMapEntries(storageKey: string, conversationIds: string[]): void {
  const ids = conversationIds.map((id) => String(id || "").trim()).filter(Boolean);
  if (ids.length === 0) return;
  try {
    const map = readOverridesMap(storageKey);
    let changed = false;
    for (const id of ids) {
      if (id === LAST_USED_OVERRIDES_KEY) continue;
      if (id in map) {
        delete map[id];
        changed = true;
      }
    }
    if (changed) localStorage.setItem(storageKey, JSON.stringify(map));
  } catch {
    // Ignore localStorage access errors.
  }
}

export function readSingleOverrides(
  storageKey: string,
  defaults: Overrides,
): Overrides | null {
  try {
    const raw = localStorage.getItem(storageKey);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed)) return null;
    return { ...defaults, ...(parsed as Overrides) };
  } catch {
    return null;
  }
}

export function persistOverrides(
  storageKey: string,
  conversationId: string,
  overrides: Overrides,
): void {
  const id = String(conversationId || "").trim();
  if (id) {
    writeOverridesMapEntry(storageKey, id, overrides);
    writeLastUsedOverrides(storageKey, overrides);
    return;
  }
  try {
    localStorage.setItem(storageKey, JSON.stringify(overrides));
  } catch {
    // Ignore quota / private-mode failures.
  }
}

/**
 * Load overrides for a conversation. Missing entries are Auto defaults.
 * When the map is empty, copy a legacy single-object key onto this id once.
 */
export function loadOverridesForConversation(
  mapKey: string,
  conversationId: string,
  defaults: Overrides,
  legacyKey?: string,
): Overrides {
  const id = String(conversationId || "").trim();
  if (!id) return defaults;
  const map = readOverridesMap(mapKey);
  const existing = map[id];
  if (existing) return { ...defaults, ...existing };

  if (legacyKey && conversationOverrideCount(map) === 0) {
    const legacy = readSingleOverrides(legacyKey, defaults);
    if (legacy) {
      writeOverridesMapEntry(mapKey, id, legacy);
      writeLastUsedOverrides(mapKey, legacy);
      return legacy;
    }
  }
  return defaults;
}

/**
 * True when the saved model can be shown and sent. Auto is always usable.
 * An empty catalog is treated as not-yet-loaded, so the saved model stays.
 */
export function isSavedOverrideModelUsable(
  overrides: Overrides,
  models: OverrideCatalogModel[],
): boolean {
  const provider = String(overrides?.model_provider || "").trim();
  const name = String(overrides?.model_name || "").trim();
  if (!provider || !name) return true;
  if (!Array.isArray(models) || models.length === 0) return true;
  const match = models.find((m) => m.provider === provider && m.name === name);
  if (!match) return false;
  if (match.requires_api_key && match.has_api_key === false) return false;
  return true;
}

/**
 * Display/send view of stored overrides: Auto when the saved model is gone
 * or uncredentialed. Thinking fields stay as stored.
 */
export function effectiveOverridesForRequest(
  overrides: Overrides,
  models: OverrideCatalogModel[],
): Overrides {
  if (isSavedOverrideModelUsable(overrides, models)) return overrides;
  return {
    ...overrides,
    model_provider: "",
    model_name: "",
  };
}
