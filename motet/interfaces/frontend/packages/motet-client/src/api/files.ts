/**
 * Motet Client - Files API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Typed client for the signed-in person's files, the files their chats
 *     produced and the project's shared files: list them (GET
 *     /api/v1/artifacts/files), share one of their own (an upload or a file
 *     from a chat) with the project or stop sharing it (POST
 *     /api/v1/artifacts/{id}/share), delete one (DELETE
 *     /api/v1/artifacts/{id}), every file their chats made (DELETE
 *     /api/v1/artifacts/from-chats) or every file of theirs the listing holds
 *     (DELETE /api/v1/artifacts/files). Everything is scoped to the caller and
 *     the project the access names (X-Project-Id).
 *
 *     Uploading: ``uploadFile`` sends one file (POST /api/v1/artifacts, for a
 *     conversation when one is named) and answers its id, which a chat turn
 *     then names as an attachment. ``filePreview`` reads an image's bytes
 *     to show (GET /api/v1/artifacts/{id}/preview), ``videoPlayback`` a
 *     short-lived address a ``<video>`` element plays and seeks in (POST
 *     /api/v1/artifacts/{id}/playback-token), and ``downloadFile`` a
 *     file's bytes from its download path.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { listFiles, shareFile } from "@motet/client";
 *
 *     const { files, file_sharing } = await listFiles(access);
 *     await shareFile(access, files[0].artifact_id, true);
 *
 *     const uploaded = await uploadFile(access, input.files[0], { conversationId });
 *     image.src = URL.createObjectURL(await filePreview(access, uploaded.artifact_id));
 *
 * Notes:
 *     - ``can_share`` / ``can_unshare`` on each file already apply the
 *       project's setting and the caller's role: offer the action only when
 *       it is true.
 *     - The server prepares an upload after it answers (an image's sizes, a
 *       document's text, a video's frames and transcript); a file is
 *       ``searchable`` in the listing once the agent's search can find it.
 */

import { apiFetch, apiJson, jsonHeaders, resolveAccess, type AccessSource } from "./access.ts";
import { motetApiErrorFromResponse } from "./errors.ts";

/** Who may share a file with the project. */
export type FileSharing = "members" | "admins" | "off" | string;

/** One file as GET /api/v1/artifacts/files returns it (the server's ``PersonFile``). */
export type PersonFile = {
  artifact_id: string;
  file: string;
  kind: string;
  content_type: string;
  bytes: number;
  pages?: number | null;
  uploaded_at: number;
  conversation_id?: string | null;
  /** Whether the agent's search can find it yet. */
  searchable: boolean;
  /** The caller's own file. */
  owned: boolean;
  /** Shared with the project. */
  shared: boolean;
  owner_id: string;
  shared_by?: string | null;
  shared_at?: number | null;
  can_share: boolean;
  can_unshare: boolean;
  /** A file someone's chat made, shared with the project; search finds a text one once it is indexed. */
  from_chat?: boolean;
};

/** Where a file from a chat came from. */
export type ChatFileSource = "tool_result" | "screenshot" | "generated_image";

/** A file the caller's chats produced (the server's ``ChatFile``): kept until the person deletes it. */
export type ChatFile = {
  artifact_id: string;
  file: string;
  source: ChatFileSource;
  tool_name?: string | null;
  kind: string;
  content_type: string;
  bytes: number;
  created_at: number;
  conversation_id?: string | null;
  /** Shared with the project. */
  shared?: boolean;
  shared_at?: number | null;
  can_share?: boolean;
  can_unshare?: boolean;
};

/** A person's directory labels. */
export type PrincipalLabel = { principal_id: string; display_name?: string | null; email?: string | null };

/** What the files listing answers. */
export type PersonFilesResponse = {
  files: PersonFile[];
  /** Generated images, screenshots and files tools wrote, newest first. */
  from_chats?: ChatFile[];
  file_sharing: FileSharing;
  /** Whether the caller may share their own files under the project's setting. */
  can_share: boolean;
  principals: Record<string, PrincipalLabel>;
};

/** What a share or an unshare answers. */
export type FileShareResponse = {
  artifact_id: string;
  shared: boolean;
  shared_by?: string | null;
  shared_at?: number | null;
};

const BASE = "/api/v1/artifacts";

/** The caller's files and the project's shared files, newest first. */
export function listFiles(access: AccessSource): Promise<PersonFilesResponse> {
  return apiJson<PersonFilesResponse>(access, `${BASE}/files`);
}

/** Share one of the caller's files with the project (``shared`` true), or stop sharing it. */
export function shareFile(access: AccessSource, artifactId: string, shared: boolean): Promise<FileShareResponse> {
  return apiJson<FileShareResponse>(access, `${BASE}/${encodeURIComponent(artifactId)}/share`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ shared }),
  });
}

/** Delete one of the caller's files (its derived text and chunks go with it). */
export function deleteFile(access: AccessSource, artifactId: string): Promise<unknown> {
  return apiJson<unknown>(access, `${BASE}/${encodeURIComponent(artifactId)}`, { method: "DELETE" });
}

/** How many files a bulk delete removed, and how many it could not. */
export type BulkDeleteResponse = { deleted_count: number; failed_count: number };

/** Delete every file the caller's chats made (uploads and the chats stay). */
export function deleteChatFiles(access: AccessSource): Promise<BulkDeleteResponse> {
  return apiJson<BulkDeleteResponse>(access, `${BASE}/from-chats`, { method: "DELETE" });
}

/** Delete every file the Files panel lists as the caller's: uploads and files from chats (the chats stay). */
export function deleteAllFiles(access: AccessSource): Promise<BulkDeleteResponse> {
  return apiJson<BulkDeleteResponse>(access, `${BASE}/files`, { method: "DELETE" });
}

/** The download endpoint for a file. */
export function fileDownloadPath(artifactId: string): string {
  return `${BASE}/${encodeURIComponent(artifactId)}/download`;
}

/** A person's name for a principal id, from the response's directory labels. */
export function personName(principals: Record<string, PrincipalLabel>, principalId?: string | null): string {
  if (!principalId) return "someone";
  const label = principals[principalId];
  return (label?.display_name || label?.email || "someone").trim() || "someone";
}

/** One uploaded file, as the upload answers. */
export type UploadedFile = {
  artifact_id: string;
  filename: string;
  content_type: string;
  bytes: number;
  kind: string;
};

/**
 * Upload one file; ``conversationId`` ties it to the conversation it is attached in. The file goes as a multipart
 * body, so a ``Content-Type`` the access's headers carry is left out of this request.
 */
export async function uploadFile(
  access: AccessSource,
  file: Blob,
  options: { conversationId?: string; filename?: string; signal?: AbortSignal } = {},
): Promise<UploadedFile> {
  const resolved = await resolveAccess(access);
  const headers = Object.fromEntries(
    Object.entries(resolved.headers).filter(([name]) => !["content-type", "accept"].includes(name.toLowerCase())),
  );
  const form = new FormData();
  if (options.filename) form.append("file", file, options.filename);
  else form.append("file", file);
  const query = options.conversationId ? `?conversation_id=${encodeURIComponent(options.conversationId)}` : "";
  return apiJson<UploadedFile>({ ...resolved, headers }, `${BASE}${query}`, {
    method: "POST",
    body: form,
    signal: options.signal,
  });
}

/** The bytes of an API path that answers a file (``fileDownloadPath``, a citation's ``api_path``). */
export async function downloadFile(access: AccessSource, path: string, init: { signal?: AbortSignal } = {}): Promise<Blob> {
  const response = await apiFetch(access, path, { signal: init.signal });
  if (!response.ok) throw await motetApiErrorFromResponse(response);
  return response.blob();
}

/** A file's bytes to show inline: an image, text or a video. */
export function filePreview(access: AccessSource, artifactId: string, init: { signal?: AbortSignal } = {}): Promise<Blob> {
  return downloadFile(access, `${BASE}/${encodeURIComponent(artifactId)}/preview`, init);
}

/** Where a video plays from: an address a media element uses as its ``src``, good for ``expires_in`` seconds. */
export type VideoPlayback = {
  artifact_id: string;
  token: string;
  expires_in: number;
  stream_url: string;
};

/** A short-lived address a ``<video>`` element plays one of the caller's videos from, with seeking. */
export function videoPlayback(access: AccessSource, artifactId: string): Promise<VideoPlayback> {
  return apiJson<VideoPlayback>(access, `${BASE}/${encodeURIComponent(artifactId)}/playback-token`, { method: "POST" });
}
