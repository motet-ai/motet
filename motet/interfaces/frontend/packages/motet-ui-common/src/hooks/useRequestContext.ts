/**
 * Motet UI Common - Request Context Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-09-07
 *
 * Description:
 *     Manages model overrides (provider, name, thinking mode, reasoning effort)
 *     with localStorage persistence. When conversationId is set, each chat has
 *     its own override blob; switching conversations restores that chat's
 *     picker. Without conversationId the hook still stores one global object.
 *
 * Dependencies:
 *     - React: useState, useCallback
 *     - requestContextStorage: map load/write and legacy single-object seed
 *
 * Usage:
 *     import { useRequestContext } from "@motet/ui-common";
 *     const { overrides, setOverrides } = useRequestContext({
 *       storageKey: "chat_explorer_overrides_by_conversation",
 *       legacyStorageKey: "chat_explorer_overrides",
 *       conversationId,
 *     });
 *
 * Notes:
 *     - Persist runs in setters only so a conversation switch cannot write
 *       the previous chat's picker into the new chat's map entry.
 *     - New conversations copy the last saved model and thinking.
 *     - Existing conversations with no map entry stay Auto.
 *     - forgetConversations removes map entries when chats are deleted.
 */

import { useCallback, useMemo, useState } from "react";
import type { Overrides, ReasoningEffort } from "../types/overrides";
import {
  DEFAULT_REQUEST_OVERRIDES,
  loadOverridesForConversation,
  persistOverrides,
  readSingleOverrides,
  removeOverridesMapEntries,
  seedConversationFromLastUsed,
} from "./requestContextStorage";

// ─────────────────────────────────────────────────────────────────────────────
// TYPES
// ─────────────────────────────────────────────────────────────────────────────

export type UseRequestContextOptions = {
  /** localStorage key. Map when conversationId is set; single object otherwise. */
  storageKey?: string;
  /** Custom default overrides (merged with built-in defaults). */
  defaults?: Partial<Overrides>;
  /** When set, persist and restore overrides for this conversation only. */
  conversationId?: string;
  /** Single-object key used once to seed the open conversation when the map is empty. */
  legacyStorageKey?: string;
};

type RequestContextState = {
  conversationId: string;
  overrides: Overrides;
};

function initialOverrides(
  storageKey: string,
  conversationId: string,
  defaults: Overrides,
  legacyStorageKey?: string,
): Overrides {
  if (conversationId) {
    return loadOverridesForConversation(
      storageKey,
      conversationId,
      defaults,
      legacyStorageKey,
    );
  }
  return readSingleOverrides(storageKey, defaults) ?? defaults;
}

// ─────────────────────────────────────────────────────────────────────────────
// HOOK
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Manages model/behavior overrides with localStorage persistence.
 */
export function useRequestContext(options?: UseRequestContextOptions) {
  const storageKey = options?.storageKey || "motet_overrides";
  const conversationId = String(options?.conversationId || "").trim();
  const legacyStorageKey = options?.legacyStorageKey;
  const optionDefaults = options?.defaults;
  const defaults = useMemo<Overrides>(
    () => ({ ...DEFAULT_REQUEST_OVERRIDES, ...optionDefaults }),
    [optionDefaults],
  );

  const [state, setState] = useState<RequestContextState>(() => ({
    conversationId,
    overrides: initialOverrides(storageKey, conversationId, defaults, legacyStorageKey),
  }));

  if (conversationId !== state.conversationId) {
    setState({
      conversationId,
      overrides: initialOverrides(storageKey, conversationId, defaults, legacyStorageKey),
    });
  }

  const overrides =
    conversationId === state.conversationId
      ? state.overrides
      : initialOverrides(storageKey, conversationId, defaults, legacyStorageKey);

  const setOverrides = useCallback((
    updater: Overrides | ((prev: Overrides) => Overrides),
  ) => {
    setState((prev) => {
      const current =
        prev.conversationId === conversationId
          ? prev.overrides
          : initialOverrides(storageKey, conversationId, defaults, legacyStorageKey);
      const next = typeof updater === "function" ? updater(current) : updater;
      persistOverrides(storageKey, conversationId, next);
      return { conversationId, overrides: next };
    });
  }, [conversationId, defaults, legacyStorageKey, storageKey]);

  const setModelProvider = useCallback((provider: string) => {
    setOverrides((prev) => ({ ...prev, model_provider: provider }));
  }, [setOverrides]);

  const setModelName = useCallback((name: string) => {
    setOverrides((prev) => ({ ...prev, model_name: name }));
  }, [setOverrides]);

  const setModelProfileName = useCallback((name: string) => {
    setOverrides((prev) => ({ ...prev, model_profile_name: name }));
  }, [setOverrides]);

  const setEnableThinking = useCallback((enabled: boolean) => {
    setOverrides((prev) => ({ ...prev, enable_thinking: enabled }));
  }, [setOverrides]);

  const setReasoningEffort = useCallback((effort: ReasoningEffort) => {
    setOverrides((prev) => ({ ...prev, reasoning_effort: effort }));
  }, [setOverrides]);

  const forgetConversations = useCallback((conversationIds: string[]) => {
    removeOverridesMapEntries(storageKey, conversationIds);
    setState((prev) => {
      if (!conversationIds.some((id) => String(id || "").trim() === prev.conversationId)) {
        return prev;
      }
      return { conversationId: prev.conversationId, overrides: defaults };
    });
  }, [defaults, storageKey]);

  const seedNewConversation = useCallback((newConversationId: string) => {
    const seeded = seedConversationFromLastUsed(
      storageKey,
      newConversationId,
      defaults,
      conversationId === state.conversationId ? state.overrides : overrides,
    );
    if (String(newConversationId || "").trim() === conversationId) {
      setState({ conversationId, overrides: seeded });
    }
  }, [conversationId, defaults, overrides, state.conversationId, state.overrides, storageKey]);

  return {
    overrides,
    setOverrides,
    forgetConversations,
    seedNewConversation,

    // Typed convenience setters
    setModelProvider,
    setModelName,
    setModelProfileName,
    setEnableThinking,
    setReasoningEffort,
  };
}
