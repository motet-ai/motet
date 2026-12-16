/**
 * Motet Client - Workspaces API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A conversation's workspaces and the person's reset. The agent runs its
 *     own code in the conversation's workspace and each skill in its own;
 *     their files stay for the conversation. A reset discards one (its
 *     files, packages and processes), so the next call starts empty;
 *     artifacts are kept. Each workspace comes with the disk it used at its
 *     last call out of its limit, when it is deleted if unused, its running
 *     managed processes and, for the conversation's own, its previews.
 *     GET  /api/v1/workspaces/conversations/{id}
 *     POST /api/v1/workspaces/conversations/{id}/reset
 *
 *     Keeping one of the chat's workspaces running while the rest of the
 *     organization sleeps, for a choice held to the organization's cap, and
 *     stopping it; each workspace says until when it is kept running, and
 *     the read says how each workspace's last keep-awake ended.
 *     GET / POST / DELETE /api/v1/workspaces/conversations/{id}/keep-awake
 *     ``KeepAwakeOffer`` is what the agent's ask carries in a turn's
 *     ``keep_awake_offer`` frame.
 *
 *     The person's own workspaces, kept beyond any one chat: listed, made,
 *     changed (name, days kept unused, default for new chats), reset and
 *     deleted, and attached to (or detached from) a chat, whose agent then
 *     runs its own code there.
 *     GET  /api/v1/workspaces/own, POST /api/v1/workspaces/own
 *     PATCH / DELETE /api/v1/workspaces/own/{id}, POST /api/v1/workspaces/own/{id}/reset
 *     PUT / DELETE /api/v1/workspaces/conversations/{id}/attachment
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { conversationWorkspaces, resetWorkspace, ownWorkspaces, attachWorkspace } from "@motet/client";
 *
 *     const { workspaces } = await conversationWorkspaces(access, conversationId);
 *     await resetWorkspace(access, conversationId, workspaces[0]);
 *     const own = await ownWorkspaces(access);
 *     await attachWorkspace(access, conversationId, own.workspaces[0].id);
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";

/** A preview a conversation's own workspace serves. */
export type WorkspacePreview = {
  id: string;
  process: string;
  port: number;
  state: string;
};

/** One of a conversation's workspaces: the agent's own code, or a skill's. */
export type ConversationWorkspace = {
  kind: "conversation" | "skill" | string;
  bundle_id: string;
  skill_name: string;
  state: string;
  last_active_at: number;
  used_bytes: number | null;
  limit_bytes: number | null;
  last_call_at: number | null;
  retires_at: number | null;
  running: string[];
  previews: WorkspacePreview[];
  /** Epoch seconds its person keeps it running until; absent or null when it is not kept running. */
  kept_awake_until?: number | null;
  kept_awake_choice?: string | null;
};

/** Whether the organization lets a workspace be kept running, its cap, and each choice held to it, in seconds. */
export type KeepAwakeSetting = {
  allowed: boolean;
  cap_seconds: number;
  choices: Record<string, number>;
};

function path(conversationId: string): string {
  return `/api/v1/workspaces/conversations/${encodeURIComponent(conversationId)}`;
}

/** The conversation's workspaces, the person's own workspace attached to it, and the keep-awake setting. */
export function conversationWorkspaces(
  access: AccessSource,
  conversationId: string,
): Promise<{
  conversation_id: string;
  workspaces: ConversationWorkspace[];
  attached_workspace_id: string | null;
  keep_awake?: KeepAwakeSetting | null;
}> {
  return apiJson(access, path(conversationId));
}

/** Keep one of the chat's workspaces running for ``choice`` (``1h``, ``4h``, ``8h`` or ``until_finished``). */
export function keepRunning(
  access: AccessSource,
  conversationId: string,
  workspace: Pick<ConversationWorkspace, "bundle_id" | "skill_name">,
  choice: string,
): Promise<{ seat_id: string; ends_at: number; choice: string }> {
  return apiJson(access, `${path(conversationId)}/keep-awake`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ bundle_id: workspace.bundle_id, skill_name: workspace.skill_name, choice }),
  });
}

/** Stop keeping a workspace running. */
export function stopKeepingRunning(
  access: AccessSource,
  conversationId: string,
  workspace: Pick<ConversationWorkspace, "bundle_id" | "skill_name">,
): Promise<unknown> {
  const query = new URLSearchParams({ bundle_id: workspace.bundle_id, skill_name: workspace.skill_name });
  return apiJson(access, `${path(conversationId)}/keep-awake?${query}`, { method: "DELETE" });
}

/** The agent's ask to keep a workspace running, as its ``keep_awake_offer`` frame carries it. */
export type KeepAwakeOffer = {
  conversation_id: string;
  bundle_id: string;
  skill_name: string;
  /** The workspace in the person's words: "The agent's own code", "Skill pdf". */
  workspace: string;
  running: string[];
  cap_seconds: number;
  choices: Record<string, number>;
  message: string;
  cost_note: string;
};

/** How one of the chat's workspaces' last keep-awake ended. */
export type KeepAwakeEnded = {
  seat_id: string;
  bundle_id: string;
  skill_name: string;
  kind: "finished" | "time_chosen" | "cap_reached" | "stopped_by_person" | "stopped_by_admin" | "organization"
    | "stopped" | string;
  ended_at: number;
  choice: string;
};

/** The chat's workspaces kept running, and how the last ones ended. */
export function conversationKeepAwake(
  access: AccessSource,
  conversationId: string,
): Promise<{ conversation_id: string; kept: { seat_id: string; ends_at: number }[]; ended: KeepAwakeEnded[] }> {
  return apiJson(access, `${path(conversationId)}/keep-awake`);
}

/** Discard one of the chat's workspaces: its files, packages and processes. */
export function resetWorkspace(
  access: AccessSource,
  conversationId: string,
  workspace: Pick<ConversationWorkspace, "bundle_id" | "skill_name">,
): Promise<{ reset: boolean }> {
  return apiJson(access, `${path(conversationId)}/reset`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ bundle_id: workspace.bundle_id, skill_name: workspace.skill_name }),
  });
}

/** One of the person's own workspaces. */
export type OwnWorkspace = {
  id: string;
  name: string | null;
  size_class: string;
  image_stack: string;
  default: boolean;
  retire_after_days: number;
  created_at: number;
  last_used_at: number;
  retires_at: number;
  state: string;
  used_bytes: number | null;
  limit_bytes: number | null;
  last_call_at: number | null;
  running: string[];
  conversations: string[];
};

/** The person's own workspaces, with the limits and sizes a new one may take. */
export type OwnWorkspaces = {
  workspaces: OwnWorkspace[];
  retire_after_days_default: number;
  retire_after_days_max: number;
  sizes: Record<string, string>;
};

/** What can be changed on one of the person's own workspaces. */
export type OwnWorkspaceChange = {
  name?: string;
  retire_after_days?: number;
  default?: boolean;
};

const OWN = "/api/v1/workspaces/own";

/** The person's own workspaces. */
export function ownWorkspaces(access: AccessSource): Promise<OwnWorkspaces> {
  return apiJson(access, OWN);
}

/** Make a workspace of the person's own. */
export function createOwnWorkspace(
  access: AccessSource,
  body: { name: string; size_class: string } & OwnWorkspaceChange,
): Promise<OwnWorkspace> {
  return apiJson(access, OWN, { method: "POST", headers: jsonHeaders(), body: JSON.stringify(body) });
}

/** Change a workspace's name, the days it is kept unused, or whether new chats use it. */
export function updateOwnWorkspace(
  access: AccessSource,
  workspaceId: string,
  change: OwnWorkspaceChange,
): Promise<OwnWorkspace> {
  return apiJson(access, `${OWN}/${encodeURIComponent(workspaceId)}`, {
    method: "PATCH",
    headers: jsonHeaders(),
    body: JSON.stringify(change),
  });
}

/** Discard everything in one of the person's own workspaces. */
export function resetOwnWorkspace(access: AccessSource, workspaceId: string): Promise<OwnWorkspace> {
  return apiJson(access, `${OWN}/${encodeURIComponent(workspaceId)}/reset`, { method: "POST" });
}

/** Delete one of the person's own workspaces; the chats it was attached to are detached. */
export function deleteOwnWorkspace(
  access: AccessSource,
  workspaceId: string,
): Promise<{ id: string; detached: string[]; discarded: boolean }> {
  return apiJson(access, `${OWN}/${encodeURIComponent(workspaceId)}`, { method: "DELETE" });
}

/** Attach one of the person's own workspaces to a chat: its agent runs its own code there. */
export function attachWorkspace(
  access: AccessSource,
  conversationId: string,
  workspaceId: string,
): Promise<{ conversation_id: string; workspace_id: string | null }> {
  return apiJson(access, `${path(conversationId)}/attachment`, {
    method: "PUT",
    headers: jsonHeaders(),
    body: JSON.stringify({ workspace_id: workspaceId }),
  });
}

/** Detach the person's own workspace from a chat. */
export function detachWorkspace(
  access: AccessSource,
  conversationId: string,
): Promise<{ conversation_id: string; workspace_id: string | null }> {
  return apiJson(access, `${path(conversationId)}/attachment`, { method: "DELETE" });
}
