/**
 * Motet Client - Memory Facts API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Typed client for the signed-in person's own facts under
 *     /api/v1/memories: list, add, edit, forget, and the per-conversation
 *     "don't remember this chat" switch. Everything is scoped to the caller
 *     and to the project the access names (X-Project-Id).
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { listFacts, createFact, forgetFact } from "@motet/client";
 *
 *     const facts = await listFacts(access, { includeSuperseded: true });
 *     const written = await createFact(access, { text: "I'm vegetarian" });
 *     const removed = await forgetFact(access, written.fact.id);
 *
 * Notes:
 *     - ``updateFact`` with new text stores a new fact that replaces the old
 *       one; the response's ``fact.id`` is the new fact.
 *     - ``forgetFact`` also deletes the older facts the fact replaced
 *       (``cascaded`` in the response).
 *     - ``listFacts`` also returns the project's facts an admin wrote
 *       (``owner: "organization"``), which the person cannot change.
 *     - A current instruction carries ``every_turn``: whether every chat
 *       applies it, and why not.
 *     - ``setConversationExtraction`` works on a new chat before its first
 *       message; pass the chat's agent and surface so it is listed with
 *       the others.
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";

/** What a fact is about. */
export type FactKind = "preference" | "profile" | "instruction" | "plan" | "event" | "knowledge";

/** Where a fact came from. */
export type FactSource = "user_stated" | "user_confirmed" | "admin" | "bundle" | "tool_result" | "inferred";

/** One fact as GET /facts returns it (the server's ``FactView``). */
export type Fact = {
  id: string;
  principal_id?: string | null;
  scope: string;
  kind: FactKind;
  source: FactSource;
  /** ``current``; ``held`` while it contradicts a current fact and waits for the person; ``superseded`` once replaced. */
  status: "current" | "held" | "superseded" | string;
  /** ``you`` for the person's own fact, ``organization`` for a project fact (an admin's or a bundle's). */
  owner: "you" | "organization";
  /** The bundle that wrote a project fact (source ``bundle``). */
  bundle_id?: string | null;
  /** Ids of the current facts a held fact contradicts. */
  conflicts_with: string[];
  sensitive_category?: string | null;
  pinned: boolean;
  confidence: number;
  sensitivity: string;
  created_at: string;
  valid_from: string;
  /** When it stopped being true (set on a superseded fact). */
  valid_to?: string | null;
  updated_at?: string | null;
  superseded_by?: string | null;
  supersedes: string[];
  created_by: string;
  evidence?: { conversation_id?: string | null; turn_id?: string | null } | null;
  text: string;
  subject?: string | null;
  entities: string[];
  /** For a current instruction: whether every chat applies it. */
  every_turn?: InstructionState | null;
};

/**
 * Whether every chat applies a current instruction: ``applied``; ``over_limit`` (more instructions
 * than a chat holds, the newest are applied); ``unconfirmed`` (applied once confirmed); ``off`` (the
 * organization's memory settings keep no instructions here).
 */
export type InstructionState = "applied" | "over_limit" | "unconfirmed" | "off";

/** What the facts listing answers. */
export type FactListResponse = {
  facts: Fact[];
  count: number;
  tenant_id: string;
  project_id: string;
  principal_id?: string | null;
};

/** A fact to store. */
export type FactCreateRequest = {
  text: string;
  kind?: FactKind;
  subject?: string | null;
  entities?: string[];
  pinned?: boolean | null;
};

/** A change to one of the person's facts. */
export type FactUpdateRequest = {
  text?: string;
  kind?: FactKind;
  subject?: string;
  entities?: string[];
  pinned?: boolean;
  confirm?: boolean;
};

/** What storing or changing a fact answers. */
export type FactWriteResponse = {
  fact: Fact;
  /** Facts the write replaced: ``{id, content}`` each. */
  superseded: Array<{ id: string; content?: string }>;
  /** Set when the text was already a current fact: that fact's id. */
  duplicate_of?: string | null;
};

/** What forgetting a fact answers. */
export type FactForgetResponse = {
  deleted: number;
  ids: string[];
  vector_deleted: number;
  /** Older facts deleted with it: ``{id, content}`` each. */
  cascaded: Array<{ id: string; content?: string }>;
};

/** Whether a conversation's facts are remembered. */
export type ConversationExtractionResponse = {
  conversation_id: string;
  memory_extraction: boolean;
};

const BASE = "/api/v1/memories";

function jsonInit(method: string, body: unknown): RequestInit {
  return { method, headers: jsonHeaders(), body: JSON.stringify(body) };
}

/** The caller's facts in the current project, newest first. */
export async function listFacts(
  access: AccessSource,
  opts: { includeSuperseded?: boolean; signal?: AbortSignal } = {},
): Promise<FactListResponse> {
  const include = opts.includeSuperseded ?? true;
  return apiJson<FactListResponse>(access, `${BASE}/facts?include_superseded=${include ? "true" : "false"}`, {
    signal: opts.signal,
  });
}

/** Store a fact the caller states. */
export async function createFact(
  access: AccessSource,
  body: FactCreateRequest,
): Promise<FactWriteResponse> {
  return apiJson<FactWriteResponse>(access, `${BASE}/facts`, jsonInit("POST", body));
}

/** Change one of the caller's current facts (new text replaces it with a new fact). */
export async function updateFact(
  access: AccessSource,
  factId: string,
  body: FactUpdateRequest,
): Promise<FactWriteResponse> {
  return apiJson<FactWriteResponse>(access, `${BASE}/facts/${encodeURIComponent(factId)}`, jsonInit("PATCH", body));
}

/** Forget one of the caller's facts and the older facts it replaced. */
export async function forgetFact(access: AccessSource, factId: string): Promise<FactForgetResponse> {
  return apiJson<FactForgetResponse>(access, `${BASE}/facts/${encodeURIComponent(factId)}`, { method: "DELETE" });
}

/** Turn "don't remember this chat" on (``enabled: false``) or off for one conversation. */
export async function setConversationExtraction(
  access: AccessSource,
  conversationId: string,
  enabled: boolean,
  chat: { agentId?: string | null; surfaceId?: string | null; title?: string | null } = {},
): Promise<ConversationExtractionResponse> {
  const body: Record<string, unknown> = { enabled };
  if (chat.agentId) body.agent_id = chat.agentId;
  if (chat.surfaceId) body.surface_id = chat.surfaceId;
  if (chat.title) body.title = chat.title;
  return apiJson<ConversationExtractionResponse>(
    access,
    `${BASE}/conversations/${encodeURIComponent(conversationId)}/extraction`,
    jsonInit("PUT", body),
  );
}
