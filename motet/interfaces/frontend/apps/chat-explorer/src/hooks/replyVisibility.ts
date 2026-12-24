/**
 * Motet - Chat Explorer - Reply Visibility
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Which assistant rows the thread draws. A finished assistant row with
 *     nothing to show (the placeholder a tool-only step leaves) is hidden;
 *     a row is shown while it streams, and once done when it has text,
 *     thinking, media, a turn error, a stop, or a sign-in request
 *     (``meta.auth_required``, drawn as the connect card).
 *
 * Dependencies:
 *     - @motet/client: turnErrorOf (the failure a row carries)
 *
 * Usage:
 *     rows.filter((info) => isAssistantRowShown(info.message, info.status))
 *
 * Notes:
 *     - A turn that stops for a sign-in before the agent said anything has
 *       no text: the ``auth_required`` frame marks the row failed and ``end``
 *       keeps its content empty, so the request itself is what keeps the row
 *       (and its card) in the thread. When the agent did reply (a background
 *       call's sign-in waits for that), the reply stays, above the card.
 */
import { turnErrorOf } from "@motet/client";

type Meta = Record<string, unknown> | undefined;

interface AssistantRow {
  role?: string;
  content?: string | null;
  status?: string;
  media?: unknown[];
  meta?: Meta;
}

/** Stopped here (local stopped event) or reported cancelled by the server. */
export function isStoppedReply(meta: Meta): boolean {
  return !!meta?.stopped || meta?.stop_reason === "cancelled";
}

/** True if model thinking text is present on the assistant message (any agent bucket). */
export function hasAssistantThinkingMeta(meta: Meta): boolean {
  if (!meta) return false;
  const streams = meta.agentStreams as Record<string, { thinkingText?: string }> | undefined;
  if (!streams) return false;
  return Object.values(streams).some((a) => (a?.thinkingText || "").length > 0);
}

/** True when the row asks the user to connect an account (the connect card). */
export function asksForSignIn(meta: Meta): boolean {
  return !!meta?.auth_required;
}

/** Whether a row with a sign-in request also has a reply to draw above the card. */
export function showsReplyWithSignIn(msg: AssistantRow | null | undefined): boolean {
  return !!(msg?.content ?? "").trim();
}

/** Whether the thread draws this row; rows other than the assistant's are always drawn. */
export function isAssistantRowShown(msg: AssistantRow | null | undefined, status?: string): boolean {
  if (msg?.role !== "assistant") return true;
  const st = status ?? msg?.status;
  if (st === "loading" || st === "updating") return true;
  const hasMedia = Array.isArray(msg?.media) && msg.media.length > 0;
  return !!(
    (msg?.content ?? "").trim() ||
    hasAssistantThinkingMeta(msg?.meta) ||
    hasMedia ||
    turnErrorOf(msg as never) ||
    // A turn stopped before its first token still shows "Stopped".
    isStoppedReply(msg?.meta) ||
    asksForSignIn(msg?.meta)
  );
}
