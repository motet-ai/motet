/**
 * Motet Client - Previews API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A conversation's previews: servers the agent runs in the conversation's
 *     workspace, each on its own address that only the person who owns the
 *     conversation opens.
 *     GET  /api/v1/previews?conversation_id={id}
 *     POST /api/v1/previews/{id}/open   (a one-time link for this browser)
 *     POST /api/v1/previews/{id}/wake   (wake its sleeping workspace)
 *     POST /api/v1/previews/{id}/close
 *     ``previewLaunch`` reads the page address a preview sends the owner to
 *     (``?open_preview=<id>&path=<page>``, with ``wake=1`` from its asleep
 *     page) when its browser has no cookie. ``previewStatus`` is the
 *     preview's state in words.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { conversationPreviews, closePreview } from "@motet/client";
 *
 *     const { previews } = await conversationPreviews(access, conversationId);
 *     await closePreview(access, previews[0].id);
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";

/** One preview of a conversation. */
export type Preview = {
  id: string;
  conversation_id: string;
  process: string;
  port: number;
  state: "open" | "ended" | string;
  url: string;
  live: boolean;
  ended_reason: string;
  ended_because: string;
  created_at: number;
  last_request_at: number;
};

/** The conversation's previews, open and ended. */
export function conversationPreviews(
  access: AccessSource,
  conversationId: string,
): Promise<{ conversation_id: string; previews: Preview[] }> {
  return apiJson(access, `/api/v1/previews?conversation_id=${encodeURIComponent(conversationId)}`);
}

/** A one-time link that opens the preview in this browser; spent at its first request. */
export function openPreview(
  access: AccessSource,
  previewId: string,
  path = "/",
): Promise<{ url: string; expires_in: number }> {
  return apiJson(access, `/api/v1/previews/${encodeURIComponent(previewId)}/open`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ path }),
  });
}

/** Wake the workspace of a sleeping preview; whether the relay reaches it again, or why it ended. */
export function wakePreview(
  access: AccessSource,
  previewId: string,
): Promise<{ preview_id: string; live: boolean; state: string; ended_because: string }> {
  return apiJson(access, `/api/v1/previews/${encodeURIComponent(previewId)}/wake`, { method: "POST" });
}

/** The preview a page address asks to open (``?open_preview=<id>&path=<page>&wake=1``), or null. */
export function previewLaunch(search: string): { previewId: string; path: string; wake: boolean } | null {
  const params = new URLSearchParams(search);
  const previewId = params.get("open_preview") ?? "";
  if (!/^[a-z2-7]{16}$/.test(previewId)) return null;
  const path = params.get("path") ?? "/";
  return {
    previewId,
    path: path.startsWith("/") && !path.startsWith("//") ? path : "/",
    wake: params.get("wake") === "1",
  };
}

/** Close a preview: its address stops answering. */
export function closePreview(access: AccessSource, previewId: string): Promise<Preview> {
  return apiJson(access, `/api/v1/previews/${encodeURIComponent(previewId)}/close`, { method: "POST" });
}

/** The preview's state in words: "Open", "Asleep", "Ended: it was closed". */
export function previewStatus(p: Pick<Preview, "state" | "live" | "ended_because">): string {
  if (p.state !== "open") return p.ended_because ? `Ended: ${p.ended_because}` : "Ended";
  return p.live ? "Open" : "Asleep";
}
