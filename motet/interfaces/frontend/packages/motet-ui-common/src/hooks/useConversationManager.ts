/**
 * Motet UI Common - Conversation Manager Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Framework-agnostic conversation list management. Encapsulates CRUD
 *     operations, API synchronization, localStorage caching, and scope-based
 *     conversation switching by agent and surface scope.
 *
 *     The hook accepts a ConversationStore interface that abstracts the
 *     underlying state management (e.g., Ant Design X useXConversations).
 *     This allows any UI framework to use the conversation management logic
 *     without coupling to a specific component library.
 *
 *     Features:
 *     - Create, switch, rename, delete conversations
 *     - Load conversation list from API when authenticated
 *     - Scope-based caching (agent_id, surface_id, and project_id when the
 *       app works in a chosen project). Switching project is a scope
 *       change: that project's cached list shows, then the server's list
 *       (the request's X-Project-Id) replaces it
 *     - localStorage persistence for active conversation and list snapshot
 *       (id, title, time and parent, so sub-agent chats nest before the API answers)
 *     - Stale response rejection via monotonic version counter
 *     - A conversation the person started, opened or writes in stays, and
 *       stays open, when a list from the server replaces the one on screen
 *     - Track auto-updated titles
 *     - Clear list/active conversation on logout; replace (not merge) on
 *       principal change so principals do not see each other's sidebar
 *     - The cache belongs to one principal: sign-out clears every scope's
 *       cache, nothing is cached while signed out, and a different
 *       principal clears it before the first paint
 *     - JWT refresh for the same principal does not reset or refetch the list
 *     - A failed list load or delete sets ``conversationListError`` (the
 *       API's user-safe message and retry hint) and keeps the current list.
 *       The next successful load clears a load failure; the next delete or
 *       ``dismissConversationListError`` clears a delete failure. A delete
 *       of an id the server never had (404 conversation_not_found) is not
 *       a failure
 *     - List entries carry ``memory_extraction: false`` for a conversation
 *       the person chose not to have remembered
 *
 * Dependencies:
 *     - React: useState, useCallback, useRef, useEffect
 *     - @motet/client: listConversations and the other conversation calls
 *     - This package: randomId, buildHeaders, conversationAuth (identity +
 *       sync plan), conversationCacheStorage (cache owner + cleanup),
 *       openedConversations (what stays when a list replaces another)
 *
 * Usage:
 *     import { useConversationManager } from "@motet/ui-common";
 *     const manager = useConversationManager(store, auth, scope);
 */
import { useState, useCallback, useRef, useEffect } from "react";
import type { AuthState } from "../types";
import { randomId } from "../utils";
import {
  qualifyWithCoreNamespace,
  CONVERSATION_NOT_FOUND_CODE,
  listConversations,
  updateConversationTitle,
  deleteConversation,
  type DeleteConversationOptions,
  chatTurnErrorFromUnknown,
  type ChatTurnError,
} from "@motet/client";
import { buildHeaders } from "./useAuth";
import {
  authIdentityKey,
  isAuthenticated,
  planConversationListSync,
} from "./conversationAuth";
import { claimConversationCaches } from "./conversationCacheStorage";
import { OpenedConversations } from "./openedConversations";

export {
  authIdentityKey,
  isAuthenticated,
  jwtSubject,
  jwtTenant,
  planConversationListSync,
} from "./conversationAuth";
export type { ConversationListSyncPlan } from "./conversationAuth";

// ─────────────────────────────────────────────────────────────────────────────
// TYPES
// ─────────────────────────────────────────────────────────────────────────────

/** A single conversation list entry. */
export type ConversationEntry = {
  key: string;
  label: string;
  timestamp?: number;
  /** List-scope agent that owns this conversation. */
  agent_id?: string;
  /** Follow-up agent when it differs from list scope (e.g. core.subagent). */
  turn_agent_id?: string;
  /** Immediate parent, or null for a root chat. */
  parent_conversation_id?: string | null;
  /** False after "don't remember this chat"; absent means remembered. */
  memory_extraction?: boolean;
};

/**
 * Abstraction over the conversation list state management.
 * Implementations must provide CRUD operations on the list; the hook
 * handles all orchestration, API calls, and caching.
 */
export interface ConversationStore {
  conversations: ConversationEntry[];
  activeConversationKey: string;
  setActiveConversationKey: (key: string) => void;
  addConversation: (entry: ConversationEntry, position: "prepend" | "append") => void;
  setConversation: (key: string, entry: ConversationEntry) => void;
  removeConversation: (key: string) => void;
  setConversations: (list: ConversationEntry[]) => void;
}

/** Scope for conversation list (agent + surface, and the chosen project). */
export type ConversationListScope = {
  agent_id?: string | null;
  surface_id?: string | null;
  /**
   * Project the list belongs to when the app sends X-Project-Id. Absent
   * means the request's default project; cache keys then carry no project.
   */
  project_id?: string | null;
};

/** Options for useConversationManager. */
export type UseConversationManagerOptions = {
  /** localStorage key prefix (defaults to "motet_conversation"). */
  storageKeyPrefix?: string;
  /**
   * A conversation the page's address names. It becomes the active one as
   * soon as a loaded list holds it, and stops being wanted once the person
   * opens another conversation.
   */
  linkedConversationId?: string;
  /** A list loaded from the server does not hold the linked conversation. */
  onLinkedConversationMissing?: (conversationId: string) => void;
};

// ─────────────────────────────────────────────────────────────────────────────
// PURE HELPERS (exported for reuse by wrapper hooks)
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Mirror the backend's resolve_id: bare names without a "." are assumed to
 * live under the "core" namespace. This ensures "default" and "core.default"
 * produce the same cache / scope key.
 */
export function normalizeAgentId(raw?: string | null): string {
  const id = (raw || "default").trim() || "default";
  return qualifyWithCoreNamespace(id);
}

/** ``:project`` when the scope names a project, else "" (keys without a project stay as they are). */
function projectSuffix(scope?: ConversationListScope | null): string {
  const project = (scope?.project_id || "").trim();
  return project ? `:${project}` : "";
}

export function scopeStorageKey(prefix: string, scope?: ConversationListScope | null): string {
  const agent = normalizeAgentId(scope?.agent_id);
  const surface = (scope?.surface_id || "*").trim() || "*";
  return `${prefix}_current:${agent}:${surface}${projectSuffix(scope)}`;
}

export function scopeListCacheKey(prefix: string, scope?: ConversationListScope | null): string {
  const agent = normalizeAgentId(scope?.agent_id);
  const surface = (scope?.surface_id || "*").trim() || "*";
  return `${prefix}_list:${agent}:${surface}${projectSuffix(scope)}`;
}

export function scopeKey(scope?: ConversationListScope | null): string {
  return `${normalizeAgentId(scope?.agent_id)}:${(scope?.surface_id || "*").trim() || "*"}${projectSuffix(scope)}`;
}

/** A conversation in the cached list: what the list shows before the API answers. */
type CachedConversation = { id: string; title: string; updated_at: number; parent_conversation_id?: string };

/**
 * Load cached conversation list from localStorage for a given scope.
 */
export function cachedConversationsFor(
  prefix: string,
  targetScope?: ConversationListScope | null,
): ConversationEntry[] {
  try {
    const raw = localStorage.getItem(scopeListCacheKey(prefix, targetScope));
    const arr = raw ? (JSON.parse(raw) as CachedConversation[]) : [];
    if (Array.isArray(arr) && arr.length > 0) {
      return arr.map((c) => ({
        key: c.id,
        label: c.title || "New Chat",
        timestamp: c.updated_at || Date.now(),
        ...(c.parent_conversation_id ? { parent_conversation_id: c.parent_conversation_id } : {}),
      }));
    }
  } catch { /* ignore */ }
  return [];
}

/**
 * Compute initial boot conversations and active key from localStorage cache.
 * Call once during hook initialization (inside useState initializer).
 *
 * Pass the principal's ``authIdentityKey`` as ``identity`` so another
 * principal's cache is cleared before it is shown; an empty identity
 * (signed out) starts from a fresh conversation.
 */
export function computeInitialConversations(
  prefix: string,
  scope?: ConversationListScope | null,
  identity?: string,
): { conversations: ConversationEntry[]; activeKey: string } {
  const fallbackKey = randomId();
  if (identity !== undefined) {
    claimConversationCaches(prefix, identity);
  }

  let convs: ConversationEntry[];
  try {
    const cached = cachedConversationsFor(prefix, scope);
    convs = cached.length > 0 ? cached : [{ key: fallbackKey, label: "New Chat", timestamp: Date.now() }];
  } catch {
    convs = [{ key: fallbackKey, label: "New Chat", timestamp: Date.now() }];
  }

  let activeKey = convs[0]?.key || fallbackKey;
  try {
    const stored = localStorage.getItem(scopeStorageKey(prefix, scope))?.trim();
    if (stored && convs.some((c) => c.key === stored)) {
      activeKey = stored;
    }
  } catch { /* ignore */ }

  return { conversations: convs, activeKey };
}

// ─────────────────────────────────────────────────────────────────────────────
// HOOK
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Framework-agnostic conversation management hook.
 *
 * Accepts a ConversationStore (provided by the UI framework adapter) and
 * orchestrates all CRUD, API sync, caching, and scope logic.
 */
export function useConversationManager(
  store: ConversationStore,
  auth?: AuthState | null,
  scope?: ConversationListScope | null,
  options?: UseConversationManagerOptions,
) {
  const prefix = options?.storageKeyPrefix || "motet_conversation";

  const {
    conversations,
    activeConversationKey,
    setActiveConversationKey,
    addConversation,
    setConversation,
    removeConversation,
    setConversations,
  } = store;

  const [conversationId, setConversationId] = useState<string>(activeConversationKey);
  const identity = authIdentityKey(auth);
  // The conversation the address names, until a list holds it or the person picks another.
  const linkedRef = useRef<string>(String(options?.linkedConversationId || "").trim());
  const [linkedPending, setLinkedPending] = useState(Boolean(linkedRef.current));
  const settleLinked = useCallback(() => {
    linkedRef.current = "";
    setLinkedPending(false);
  }, []);
  const onLinkedMissingRef = useRef(options?.onLinkedConversationMissing);
  onLinkedMissingRef.current = options?.onLinkedConversationMissing;

  // Rename modal state
  const [showRenameModal, setShowRenameModal] = useState(false);
  const [renameConvKey, setRenameConvKey] = useState<string>("");
  const [renameValue, setRenameValue] = useState<string>("");

  // Last list load failure (cleared by the next successful load) and last
  // delete failure (cleared by the next delete or by dismiss).
  const [listLoadError, setListLoadError] = useState<ChatTurnError | null>(null);
  const [deleteError, setDeleteError] = useState<ChatTurnError | null>(null);
  const dismissConversationListError = useCallback(() => {
    setListLoadError(null);
    setDeleteError(null);
  }, []);

  // ─────────────────────────────────────────────────────────────────────────────
  // REFS
  // ─────────────────────────────────────────────────────────────────────────────

  const updatedTitlesRef = useRef<Set<string>>(new Set());

  const authRef = useRef(auth);
  authRef.current = auth;
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;
  const prevScopeKeyRef = useRef<string | null>(null);
  const prevAuthIdentityRef = useRef<string | null>(null);
  const loadVersionRef = useRef(0);
  const [opened] = useState(() => new OpenedConversations());

  // ─────────────────────────────────────────────────────────────────────────────
  // INTERNAL HELPERS
  // ─────────────────────────────────────────────────────────────────────────────

  function clearScopeLocalCache(targetScope?: ConversationListScope | null) {
    try {
      localStorage.removeItem(scopeListCacheKey(prefix, targetScope));
      localStorage.removeItem(scopeStorageKey(prefix, targetScope));
    } catch {
      /* ignore */
    }
  }

  function resetToFreshConversation() {
    const newId = randomId();
    setConversations([{ key: newId, label: "New Chat", timestamp: Date.now() }]);
    setActiveConversationKey(newId);
    setConversationId(newId);
    updatedTitlesRef.current = new Set();
  }

  function restoreActiveForScope(
    targetScope: ConversationListScope | null | undefined,
    list: ConversationEntry[],
  ) {
    const active = opened.activeIn(list, {
      linked: linkedRef.current,
      stored: localStorage.getItem(scopeStorageKey(prefix, targetScope))?.trim(),
    });
    if (active === linkedRef.current) settleLinked();
    setActiveConversationKey(active);
    setConversationId(active);
  }

  // ─────────────────────────────────────────────────────────────────────────────
  // API SYNC
  // ─────────────────────────────────────────────────────────────────────────────

  const loadConversationList = useCallback(async (opts: { replace?: boolean; _v?: number } = {}) => {
    const replace = opts.replace === true;
    const version = opts._v;
    const currentAuth = authRef.current;
    if (!currentAuth || !isAuthenticated(currentAuth)) return;

    const headers = buildHeaders(currentAuth);
    const load = opened.beginLoad();
    let serverList: Awaited<ReturnType<typeof listConversations>>;
    try {
      serverList = await listConversations({ headers }, {
        agent_id: scope?.agent_id ?? undefined,
        surface_id: scope?.surface_id ?? undefined,
      });
    } catch (error) {
      if (version !== undefined && version !== loadVersionRef.current) return;
      const info = chatTurnErrorFromUnknown(error);
      console.warn("load_conversation_list_failed", info.code, info.message);
      setListLoadError(info);
      return;
    }

    if (version !== undefined && version !== loadVersionRef.current) return;
    if (serverList === null) return;
    setListLoadError(null);

    const rows: ConversationEntry[] = serverList.map((c) => ({
      key: c.id,
      label: c.title || "New Chat",
      timestamp: c.updated_at,
      ...(c.agent_id ? { agent_id: c.agent_id } : {}),
      ...(c.turn_agent_id ? { turn_agent_id: c.turn_agent_id } : {}),
      parent_conversation_id: c.parent_conversation_id,
      ...(c.memory_extraction === false ? { memory_extraction: false } : {}),
    }));
    const kept = opened.missingFrom(rows, load, conversationsRef.current);
    if (replace) {
      const items = [...kept, ...rows];
      if (items.length === 0) items.push({ key: randomId(), label: "New Chat", timestamp: Date.now() });
      setConversations(items);
      const linked = linkedRef.current;
      restoreActiveForScope(scope, items);
      if (linked && !items.some((c) => c.key === linked)) onLinkedMissingRef.current?.(linked);
    } else {
      const existingKeys = new Set(conversationsRef.current.map((c) => c.key));
      for (const row of rows) {
        if (!existingKeys.has(row.key)) addConversation(row, "append");
      }
    }
  }, [addConversation, setConversations, setActiveConversationKey, scope?.agent_id, scope?.surface_id, scope?.project_id, prefix]);

  // Load on auth/scope change. Logout and principal change reset locally;
  // JWT rotation for the same principal is a no-op. First mount keeps the
  // hydrated cache visible and replaces from the API when it arrives.
  useEffect(() => {
    const current = scopeKey(scope);
    const plan = planConversationListSync({
      identity,
      prevIdentity: prevAuthIdentityRef.current,
      scope: current,
      prevScope: prevScopeKeyRef.current,
    });

    prevAuthIdentityRef.current = identity || "";
    prevScopeKeyRef.current = identity ? current : null;

    // Signed out: drop every scope's cache. Signed in: a different
    // principal's cache is cleared before this one writes to it.
    claimConversationCaches(prefix, identity);

    if (plan.resetLocal || plan.restoreCached) opened.clear();
    if (plan.resetLocal) {
      setListLoadError(null);
      setDeleteError(null);
      if (identity) clearScopeLocalCache(scope);
      resetToFreshConversation();
    } else if (plan.restoreCached) {
      const cached = cachedConversationsFor(prefix, scope);
      if (cached.length > 0) {
        setConversations(cached);
        restoreActiveForScope(scope, cached);
      } else {
        resetToFreshConversation();
      }
    }

    if (!plan.load) return;

    let version: number | undefined;
    if (plan.replace) {
      loadVersionRef.current += 1;
      version = loadVersionRef.current;
    }
    loadConversationList({ replace: plan.replace, _v: version });
  }, [auth, identity, auth?.jwt, auth?.serviceAccountToken, auth?.apiKey, scope?.agent_id, scope?.surface_id, scope?.project_id, loadConversationList, setConversations, setActiveConversationKey, prefix]);

  // Persist active conversation per scope (signed in only)
  useEffect(() => {
    if (!identity) return;
    try {
      localStorage.setItem(scopeStorageKey(prefix, scope), conversationId);
    } catch { /* ignore */ }
  }, [identity, conversationId, scope?.agent_id, scope?.surface_id, scope?.project_id, prefix]);

  // Persist list snapshot (signed in only)
  useEffect(() => {
    if (!identity) return;
    try {
      const snapshot: CachedConversation[] = (conversations || []).map((c: any) => ({
        id: c.key,
        title: c.label || "New Chat",
        updated_at: Number(c.timestamp || Date.now()),
        ...(c.parent_conversation_id ? { parent_conversation_id: String(c.parent_conversation_id) } : {}),
      }));
      localStorage.setItem(scopeListCacheKey(prefix, scope), JSON.stringify(snapshot));
    } catch { /* ignore */ }
  }, [identity, conversations, scope?.agent_id, scope?.surface_id, scope?.project_id, prefix]);

  // Keep conversationId in sync
  useEffect(() => {
    setConversationId(activeConversationKey);
  }, [activeConversationKey]);

  // ─────────────────────────────────────────────────────────────────────────────
  // CRUD CALLBACKS
  // ─────────────────────────────────────────────────────────────────────────────

  const handleNewConversation = useCallback((): string => {
    settleLinked();
    const entry = { key: randomId(), label: "New Chat", timestamp: Date.now() };
    opened.create(entry);
    setConversationId(entry.key);
    addConversation(entry, "prepend");
    setActiveConversationKey(entry.key);
    return entry.key;
  }, [addConversation, setActiveConversationKey]);

  const handleConversationChange = useCallback((key: string) => {
    settleLinked();
    opened.choose(key);
    setActiveConversationKey(key);
    setConversationId(key);
  }, [setActiveConversationKey]);

  const openConversation = useCallback((key: string, opts?: { title?: string; agentId?: string }) => {
    const id = String(key || "").trim();
    if (!id) return;
    settleLinked();
    if (conversationsRef.current.some((c) => c.key === id)) {
      opened.choose(id);
    } else {
      const entry = { key: id, label: String(opts?.title || "").trim() || "Sub-agent", timestamp: Date.now() };
      opened.open(entry);
      addConversation(entry, "prepend");
    }
    setActiveConversationKey(id);
    setConversationId(id);
  }, [addConversation, setActiveConversationKey]);

  /** The person writes in the open conversation: it stays, also when the server does not have it yet. */
  const keepOpenConversation = useCallback(() => {
    const entry = conversationsRef.current.find((c) => c.key === conversationId);
    if (entry) opened.write(entry);
  }, [conversationId]);

  const handleRenameConversation = useCallback((convKey: string) => {
    const conv = conversations.find((c: any) => c.key === convKey);
    if (conv) {
      setRenameConvKey(convKey);
      setRenameValue(conv.label || "");
      setShowRenameModal(true);
    }
  }, [conversations]);

  const persistConversationTitle = useCallback(
    async (convKey: string, title: string) => {
      if (!auth || !isAuthenticated(auth) || !title.trim()) return;
      try {
        await updateConversationTitle({ headers: buildHeaders(auth) }, convKey, title.trim());
        loadConversationList();
      } catch (e) {
        console.warn("persist_conversation_title_failed", convKey, e);
      }
    },
    [auth, loadConversationList]
  );

  const handleRenameSubmit = useCallback(async () => {
    if (!renameConvKey || !renameValue.trim()) {
      setShowRenameModal(false);
      setRenameConvKey("");
      setRenameValue("");
      return;
    }
    const conv = conversations.find((c: any) => c.key === renameConvKey);
    if (conv) {
      if (auth && isAuthenticated(auth)) {
        try {
          await updateConversationTitle({ headers: buildHeaders(auth) }, renameConvKey, renameValue.trim());
        } catch (e) {
          console.warn("rename_conversation_api_failed", renameConvKey, e);
        }
        loadConversationList();
      }
      setConversation(renameConvKey, { ...conv, label: renameValue.trim() });
    }
    setShowRenameModal(false);
    setRenameConvKey("");
    setRenameValue("");
  }, [renameConvKey, renameValue, conversations, setConversation, auth, loadConversationList]);

  const handleDeleteConversation = useCallback(async (convKey: string, options: DeleteConversationOptions = {}) => {
    if (conversations.length === 1) return;

    opened.remove(convKey);
    if (convKey === activeConversationKey) {
      const otherConv = conversations.find((c: any) => c.key !== convKey);
      if (otherConv) {
        setActiveConversationKey(otherConv.key);
        setConversationId(otherConv.key);
      }
    }

    if (auth && isAuthenticated(auth)) {
      setDeleteError(null);
      try {
        await deleteConversation({ headers: buildHeaders(auth) }, convKey, options);
      } catch (e) {
        const info = chatTurnErrorFromUnknown(e);
        // Never created on the server (a fresh local chat): nothing to delete.
        if (info.code !== CONVERSATION_NOT_FOUND_CODE) {
          console.warn("delete_conversation_api_failed", convKey, info.code, info.message);
          setDeleteError({ ...info, message: `Could not delete the conversation. ${info.message}` });
        }
      }
      loadConversationList({ replace: true });
    }
    removeConversation(convKey);
  }, [conversations, activeConversationKey, removeConversation, setActiveConversationKey, auth, loadConversationList]);

  const handleDeleteAllConversations = useCallback(async (
    options: DeleteConversationOptions = {},
  ): Promise<string | undefined> => {
    if (conversations.length === 0) return undefined;
    const toDelete = [...conversations];
    const fresh = { key: randomId(), label: "New Chat", timestamp: Date.now() };
    const newId = fresh.key;
    opened.clear();
    opened.create(fresh);
    setConversations([fresh]);
    setActiveConversationKey(newId);
    setConversationId(newId);
    const headers = auth && isAuthenticated(auth) ? buildHeaders(auth) : null;
    setDeleteError(null);
    for (const c of toDelete) {
      if (headers) {
        try {
          await deleteConversation({ headers }, c.key, options);
        } catch (e) {
          const info = chatTurnErrorFromUnknown(e);
          if (info.code !== CONVERSATION_NOT_FOUND_CODE) {
            console.warn("delete_conversation_api_failed", c.key, info.code, info.message);
            setDeleteError({ ...info, message: `Could not delete every conversation. ${info.message}` });
          }
        }
      }
    }
    if (headers) loadConversationList({ replace: true });
    return newId;
  }, [conversations, setConversations, setActiveConversationKey, auth, loadConversationList]);

  return {
    conversations,
    activeConversationKey,
    setActiveConversationKey,
    setConversation,
    removeConversation,
    handleNewConversation,
    handleConversationChange,
    openConversation,
    keepOpenConversation,
    handleRenameConversation,
    handleRenameSubmit,
    handleDeleteConversation,
    handleDeleteAllConversations,
    persistConversationTitle,
    refreshConversationList: loadConversationList,
    /** The conversation the address names is still wanted: no list held it yet and the person picked no other. */
    linkedPending,
    /** List load failure, else the last delete failure; null when fine. */
    conversationListError: listLoadError ?? deleteError,
    dismissConversationListError,

    conversationId,
    setConversationId,
    showRenameModal,
    setShowRenameModal,
    renameConvKey,
    setRenameConvKey,
    renameValue,
    setRenameValue,
    updatedTitlesRef,
  };
}
