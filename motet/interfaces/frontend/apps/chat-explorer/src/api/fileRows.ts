/**
 * Motet - Chat Explorer - File Rows
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The pure rules behind the Files panel's one list. ``fileRows`` merges
 *     what GET /api/v1/artifacts/files returns (the person's uploads and
 *     the project's shared files under ``files``, the files the person's
 *     chats made under ``from_chats``) into rows, newest first, each with
 *     where it came from (``upload`` or ``chat``), whether it is the
 *     person's own, its sharing badge ("Shared" on their own shared file,
 *     "From <name>" on another person's) and its detail line.
 *     ``filterRows`` keeps All, Mine (the person's own, shared or not) or
 *     Project (every file shared with the project, theirs and other
 *     people's); ``filterCounts`` counts each; ``ownCounts`` counts what the two delete-all choices
 *     remove.
 *
 * Dependencies:
 *     - @motet/client: the listing types and personName
 *
 * Usage:
 *     const rows = fileRows(listing);
 *     filterRows(rows, "project");  // every file shared with the project, the person's own included
 *     ownCounts(rows);              // { uploads: 3, chats: 5, shared: 1 }
 *
 * Notes:
 *     - Files are shared with the project, never with one person, so a file
 *       the person shared is in both Mine and Project; its badge ("Shared"
 *       or "From <name>") says whose it is.
 */
import { personName, type ChatFile, type PersonFile, type PersonFilesResponse } from "@motet/client";

/** Where a chat's file came from, in words: "Screenshot", "Generated image", "From core.skill_shell". */
export function chatFileSource(file: Pick<ChatFile, "source" | "tool_name">): string {
  if (file.source === "screenshot") return "Screenshot";
  if (file.source === "generated_image") return "Generated image";
  return file.tool_name ? `From ${file.tool_name}` : "From a tool";
}

export type FileOrigin = "upload" | "chat";
export type FileFilter = "all" | "mine" | "project";

export type FileRow = {
  artifact_id: string;
  file: string;
  origin: FileOrigin;
  owned: boolean;
  shared: boolean;
  /** "Shared" on the person's own shared file, "From <name>" on another person's; null on a private one. */
  badge: string | null;
  /** Kind, pages or where it came from, and the date: one line under the name. */
  details: string;
  /** When it was uploaded or made (Unix seconds), for the order. */
  at: number;
  can_share: boolean;
  can_unshare: boolean;
};

function formatDate(seconds?: number | null): string {
  if (!seconds) return "";
  return new Date(seconds * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

function uploadRow(f: PersonFile, principals: PersonFilesResponse["principals"]): FileRow {
  const origin: FileOrigin = f.from_chat ? "chat" : "upload";
  const parts = [f.kind];
  if (f.pages) parts.push(f.pages === 1 ? "1 page" : `${f.pages} pages`);
  parts.push(formatDate(f.uploaded_at));
  if (origin === "upload" && !f.searchable) parts.push("not searchable yet");
  return {
    artifact_id: f.artifact_id, file: f.file, origin, owned: f.owned, shared: f.shared,
    badge: f.owned ? (f.shared ? "Shared" : null) : `From ${personName(principals, f.shared_by)}`,
    details: parts.filter(Boolean).join(" · "), at: f.uploaded_at,
    can_share: f.can_share, can_unshare: f.can_unshare,
  };
}

function chatRow(f: ChatFile): FileRow {
  return {
    artifact_id: f.artifact_id, file: f.file, origin: "chat", owned: true, shared: Boolean(f.shared),
    badge: f.shared ? "Shared" : null,
    details: [chatFileSource(f), f.kind, formatDate(f.created_at)].filter(Boolean).join(" · "), at: f.created_at,
    can_share: Boolean(f.can_share), can_unshare: Boolean(f.can_unshare),
  };
}

/** Every file in the listing as one list, newest first. */
export function fileRows(listing: PersonFilesResponse | null): FileRow[] {
  if (!listing) return [];
  const principals = listing.principals ?? {};
  const rows = [...listing.files.map((f) => uploadRow(f, principals)), ...(listing.from_chats ?? []).map(chatRow)];
  return rows.sort((a, b) => b.at - a.at);
}

export function filterRows(rows: FileRow[], filter: FileFilter): FileRow[] {
  if (filter === "mine") return rows.filter((r) => r.owned);
  if (filter === "project") return rows.filter((r) => r.shared);
  return rows;
}

export function filterCounts(rows: FileRow[]): Record<FileFilter, number> {
  return {
    all: rows.length,
    mine: rows.filter((r) => r.owned).length,
    project: rows.filter((r) => r.shared).length,
  };
}

/** The person's own files by origin, and how many of them are shared: what the delete-all choices remove. */
export function ownCounts(rows: FileRow[]): { uploads: number; chats: number; shared: number } {
  const own = rows.filter((r) => r.owned);
  return {
    uploads: own.filter((r) => r.origin === "upload").length,
    chats: own.filter((r) => r.origin === "chat").length,
    shared: own.filter((r) => r.shared).length,
  };
}

/** "1 file" / "12 files". */
export function filesCount(n: number): string {
  return n === 1 ? "1 file" : `${n} files`;
}
