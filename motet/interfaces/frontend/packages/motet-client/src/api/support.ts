/**
 * Motet Client - Support Sharing API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     What a person shares with their organization's admins to get help with
 *     a conversation: the turns and files a choice would share (GET
 *     /api/v1/support/preview), the share itself (POST
 *     /api/v1/support/requests), the person's own requests (GET
 *     /api/v1/support/requests?mine=true) and withdrawing one (POST
 *     /api/v1/support/requests/{id}/withdraw). ``sharedTurns`` and
 *     ``sharableFiles`` work out, from the preview, what a choice shares
 *     before it is sent.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { previewSupport, sharedTurns, shareWithSupport } from "@motet/client";
 *
 *     const preview = await previewSupport(access, conversationId);
 *     const turns = sharedTurns(preview.turns, turnAt, "upto");
 *     await shareWithSupport(access, { conversation_id: conversationId, turn_at: turnAt, scope: "upto", file_ids: [], message });
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";

/** What a share covers: one turn, the turns up to it, or the whole conversation. */
export type SupportScope = "turn" | "upto" | "all";

/** A file a turn used. */
export type TurnFile = { artifact_id: string; name: string };

/** One turn as the person would share it. */
export type TurnPreview = { turn_at: string; question: string; reply: string; files: TurnFile[] };

/** The turns of a conversation a person can share. */
export type SupportPreview = { conversation_id: string; turns: TurnPreview[] };

/** What a share sends. */
export type SupportShareBody = {
  conversation_id: string;
  turn_at: string;
  scope: SupportScope;
  file_ids: string[];
  message: string;
};

/** One request for help, as the API sends it. */
export type SupportRequest = {
  request_id: string;
  person_id: string;
  conversation_id: string;
  scope: SupportScope;
  turn_count: number;
  file_count: number;
  message: string;
  holder_id?: string | null;
  created_at: string;
  ends_at?: string | null;
  ended_at?: string | null;
  open: boolean;
  yours: boolean;
};

const BASE = "/api/v1/support";

/** The turns and files of a conversation the person could share. */
export function previewSupport(access: AccessSource, conversationId: string): Promise<SupportPreview> {
  return apiJson<SupportPreview>(access, `${BASE}/preview?conversation_id=${encodeURIComponent(conversationId)}`);
}

/** Share the chosen turns and files with the organization's admins. */
export function shareWithSupport(access: AccessSource, body: SupportShareBody): Promise<SupportRequest> {
  return apiJson<SupportRequest>(access, `${BASE}/requests`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify(body),
  });
}

/** The person's own requests, open and ended. */
export function mySupportRequests(access: AccessSource): Promise<{ requests: SupportRequest[] }> {
  return apiJson<{ requests: SupportRequest[] }>(access, `${BASE}/requests?mine=true`);
}

/** Withdraw a request: admins can no longer read what it shared. */
export function withdrawSupportRequest(access: AccessSource, requestId: string): Promise<SupportRequest> {
  return apiJson<SupportRequest>(access, `${BASE}/requests/${encodeURIComponent(requestId)}/withdraw`, {
    method: "POST",
  });
}

/** The turns a choice shares: the chosen one, those up to it, or all. */
export function sharedTurns(turns: TurnPreview[], turnAt: string, scope: SupportScope): TurnPreview[] {
  if (scope === "all") return turns;
  const index = turns.findIndex((t) => t.turn_at === turnAt);
  if (index < 0) return [];
  return scope === "turn" ? [turns[index]] : turns.slice(0, index + 1);
}

/** The files those turns used, each once, in order: the person ticks the ones to share. */
export function sharableFiles(turns: TurnPreview[]): TurnFile[] {
  const seen = new Set<string>();
  const out: TurnFile[] = [];
  for (const turn of turns) {
    for (const file of turn.files) {
      if (!seen.has(file.artifact_id)) {
        seen.add(file.artifact_id);
        out.push(file);
      }
    }
  }
  return out;
}
