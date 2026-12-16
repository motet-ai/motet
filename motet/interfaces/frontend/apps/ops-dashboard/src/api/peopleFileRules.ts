/**
 * Motet - Ops Dashboard - People's files rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The shapes of Manage › Artifacts' admin file listing
 *     (GET /api/v1/artifacts/people-files) and of an admin's open
 *     (POST /api/v1/artifacts/{id}/open), and the pure helpers the page uses
 *     with them: which preview a content type gets, a size in words, and
 *     the listing's totals. No network here, so ``peopleFileRules.test.ts``
 *     runs under plain Node; the calls are in ``peopleFiles.ts``, which
 *     re-exports this module.
 *
 * Usage:
 *     const kind = previewKind(opened.metadata.content_type); // "image" | "video" | "pdf" | ...
 *
 * Notes:
 *     - A listing row carries a file's name, owner, kind, size, date and
 *       shared state, never its tags, conversation or text.
 */

/** One upload in the project as an admin sees it (the API's ``PeopleFile``). */
export interface PeopleFile {
  artifact_id: string;
  file: string;
  kind: string;
  content_type: string;
  bytes: number;
  /** Unix seconds. */
  uploaded_at: number;
  owner_id: string;
  /** Uploaded, a tool's result in the owner's chat, a screenshot a tool took there, or an image generated for them. */
  source: PeopleFileSource;
  /** The tool that made it (tool results and screenshots). */
  tool_name?: string | null;
  shared: boolean;
  /** The caller's own file. */
  owned: boolean;
}

export type PeopleFileSource = "upload" | "tool_result" | "screenshot" | "generated_image";

export const PEOPLE_FILE_SOURCES: PeopleFileSource[] = ["upload", "tool_result", "screenshot", "generated_image"];

const SOURCE_OPTION_LABELS: Record<PeopleFileSource, string> = {
  upload: "Uploads",
  tool_result: "Tool results",
  screenshot: "Screenshots",
  generated_image: "Generated images",
};

/** Where a file came from, in words: "Upload", "Tool result (core.code_shell)", "Screenshot (core.http_get_browser)", "Generated image". */
export function sourceLabel(file: Pick<PeopleFile, "source" | "tool_name">): string {
  if (file.source === "tool_result") return file.tool_name ? `Tool result (${file.tool_name})` : "Tool result";
  if (file.source === "screenshot") return file.tool_name ? `Screenshot (${file.tool_name})` : "Screenshot";
  if (file.source === "generated_image") return "Generated image";
  return "Upload";
}

/** The filter's option label for a source. */
export function sourceOptionLabel(source: PeopleFileSource): string {
  return SOURCE_OPTION_LABELS[source] ?? source;
}

/** One person's files (uploads, tool results, generated images), counted (the listing under the organization's ``off`` setting). */
export interface PersonFileTotals {
  owner_id: string;
  files: number;
  bytes: number;
  shared: number;
}

export interface PeopleFilesResponse {
  mode: "files" | "totals";
  admin_data_access: string;
  files: PeopleFile[];
  totals: PersonFileTotals[];
  truncated: boolean;
  principals: Record<string, { principal_id: string; display_name?: string | null; email?: string | null }>;
}

/** An opened file's metadata, as the API returns it. */
export interface OpenedFileMetadata {
  id: string;
  kind: string;
  content_type: string;
  bytes: number;
  created_at: number;
  principal_id?: string | null;
  metadata?: Record<string, unknown> | null;
}

export interface FileOpenResponse {
  metadata: OpenedFileMetadata;
  /** owner, project_share, case or reason. */
  basis: string;
  /** The content, inline, for a few minutes (a media src or a download link). */
  content_url: string;
  expires_in: number;
}

export type PreviewKind = "image" | "video" | "audio" | "pdf" | "text";

/** The preview a content type gets in the Open dialog, or null for download only. */
export function previewKind(contentType?: string | null): PreviewKind | null {
  const ct = (contentType || "").toLowerCase().split(";", 1)[0].trim();
  if (ct.startsWith("image/")) return "image";
  if (ct.startsWith("video/")) return "video";
  if (ct.startsWith("audio/")) return "audio";
  if (ct === "application/pdf") return "pdf";
  if (ct.startsWith("text/") || ct.endsWith("json") || ct.endsWith("+json") || ct.endsWith("xml") || ct === "application/javascript") {
    return "text";
  }
  return null;
}

/** A size in words: "0 B", "12 KB", "3.4 MB". */
export function formatBytes(bytes: number): string {
  if (!bytes || bytes < 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${parseFloat((bytes / Math.pow(1024, i)).toFixed(1))} ${units[i]}`;
}

export interface FileTotals {
  files: number;
  bytes: number;
  shared: number;
  people: number;
}

/** Files, total size, how many are shared and how many people own them, for either listing mode. */
export function fileTotals(listing: Pick<PeopleFilesResponse, "mode" | "files" | "totals">): FileTotals {
  if (listing.mode === "totals") {
    return listing.totals.reduce(
      (acc, t) => ({ files: acc.files + t.files, bytes: acc.bytes + t.bytes, shared: acc.shared + t.shared, people: acc.people + 1 }),
      { files: 0, bytes: 0, shared: 0, people: 0 },
    );
  }
  return {
    files: listing.files.length,
    bytes: listing.files.reduce((sum, f) => sum + (f.bytes || 0), 0),
    shared: listing.files.filter((f) => f.shared).length,
    people: new Set(listing.files.map((f) => f.owner_id)).size,
  };
}

/** The file name an opened file is saved as: its recorded name, else its id. */
export function openedFileName(meta: Pick<OpenedFileMetadata, "id" | "metadata">): string {
  const name = meta.metadata?.filename ?? meta.metadata?.original_filename;
  return typeof name === "string" && name.trim() ? name.trim() : meta.id;
}
