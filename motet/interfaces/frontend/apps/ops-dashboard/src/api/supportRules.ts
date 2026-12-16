/**
 * Motet - Ops Dashboard - Support request rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-25
 *
 * Description:
 *     The shapes of Send to support (``/api/v1/support``) as Manage reads
 *     them, and the pure rules the Support page uses: a request's status
 *     in words, whether the caller may open it (open, and nobody else
 *     holds it), and the shared turns as messages to show.
 *
 * Usage:
 *     supportStatus(request, "Lee Lead") // "Waiting for an admin"
 *     canOpenRequest(request)            // false once another admin holds it
 *     sharedMessages(detail.turns)       // [{ role: "user", text, at }, ...]
 *
 * Notes:
 *     - Tested by ``supportRules.test.ts`` (``npm test``).
 */
import type { PrincipalLabels } from "./principals";

export type SupportScope = "turn" | "upto" | "all";

export interface SupportRequest {
  request_id: string;
  person_id: string;
  conversation_id: string;
  scope: SupportScope | string;
  turn_count: number;
  file_count: number;
  message: string;
  project_id?: string | null;
  holder_id?: string | null;
  created_at: string;
  ends_at?: string | null;
  ended_at?: string | null;
  open: boolean;
  yours: boolean;
}

export interface SupportRequestList {
  requests: SupportRequest[];
  principals: PrincipalLabels;
}

export interface SharedFile {
  artifact_id: string;
  file: string;
  content_type: string;
  available: boolean;
}

export interface SupportRequestDetail {
  request: SupportRequest;
  turns: Array<Array<Record<string, unknown>>>;
  files: SharedFile[];
  missing_turns: number;
}

export interface SharedMessage {
  role: "user" | "assistant" | string;
  text: string;
  at: string;
}

const SCOPE_WORDS: Record<string, string> = {
  turn: "One turn",
  upto: "Turns up to one",
  all: "Whole conversation",
};

/** How much the person chose to share, in words. */
export function scopeLabel(scope: string): string {
  return SCOPE_WORDS[scope] ?? scope;
}

/** Where a request stands: waiting, yours, picked up by another admin (``holderName``), or ended. */
export function supportStatus(request: SupportRequest, holderName?: string): string {
  if (!request.open) return "Ended";
  if (!request.holder_id) return "Waiting for an admin";
  if (request.yours) return "You picked it up";
  return `Picked up by ${holderName || "another admin"}`;
}

/** Whether the caller may open it: open, and held by nobody else (opening a waiting one picks it up). */
export function canOpenRequest(request: SupportRequest): boolean {
  return request.open && (!request.holder_id || request.yours);
}

/** The shared turns as messages to show, in order; items with no text are dropped. */
export function sharedMessages(turns: Array<Array<Record<string, unknown>>>): SharedMessage[] {
  const out: SharedMessage[] = [];
  for (const turn of turns) {
    for (const item of turn) {
      const text = typeof item.content === "string" ? item.content : "";
      if (!text.trim()) continue;
      out.push({ role: String(item.role ?? ""), text, at: String(item.created_at ?? "") });
    }
  }
  return out;
}
