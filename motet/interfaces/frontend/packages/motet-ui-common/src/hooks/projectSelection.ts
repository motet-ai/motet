/**
 * Motet UI Common - Project Selection
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Rules and storage for the project a chat app works in. A project
 *     keeps its own conversations, memory, connected-account credentials
 *     and bundle state inside an organization; requests choose it with the
 *     X-Project-Id header. The picker appears only when the organization
 *     has more than one active project; with one, nothing is sent and the
 *     request works in the token's project, else ``default``.
 *
 *     The chosen project is remembered per signed-in user in localStorage
 *     (a map from a hash of the principal's identity key to a project id),
 *     so two people sharing a browser each get their own.
 *
 * Dependencies:
 *     - conversationCacheStorage: conversationCacheOwnerHash (principal hash)
 *
 * Usage:
 *     const remembered = readRememberedProject("chat_explorer_project", identity);
 *     const project = requestProjectFor(remembered, activeProjects);
 *     const auth = withRequestProject(baseAuth, project);
 *
 * Notes:
 *     - Before the project list has loaded, the remembered project is used
 *       as is, so the first requests already go to it. Once the list is
 *       known, a remembered project that is no longer active is dropped.
 *     - Storage failures (private mode, quota) are ignored: the choice is
 *       then kept for the page's life only.
 */
import type { AuthState } from "../types";
import { conversationCacheOwnerHash } from "./conversationCacheStorage";

/** One active project of the organization, as the picker lists it. */
export type ProjectOption = {
  id: string;
  name: string;
};

type RememberedProjects = Record<string, string>;

function readMap(storageKey: string): RememberedProjects {
  try {
    const raw = localStorage.getItem(storageKey);
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const map: RememberedProjects = {};
    for (const [owner, project] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof project === "string" && project.trim()) map[owner] = project.trim();
    }
    return map;
  } catch {
    return {};
  }
}

/** The project this principal last chose, or null. */
export function readRememberedProject(storageKey: string, identity: string): string | null {
  if (!identity) return null;
  return readMap(storageKey)[conversationCacheOwnerHash(identity)] ?? null;
}

/** Remember (or with null, forget) this principal's project. */
export function rememberProject(storageKey: string, identity: string, projectId: string | null): void {
  if (!identity) return;
  try {
    const map = readMap(storageKey);
    const owner = conversationCacheOwnerHash(identity);
    const project = (projectId || "").trim();
    if (project) {
      map[owner] = project;
    } else {
      delete map[owner];
    }
    localStorage.setItem(storageKey, JSON.stringify(map));
  } catch {
    // Ignore storage failures; the choice lasts for this page.
  }
}

/** True when the organization has more than one active project to choose from. */
export function showsProjectPicker(projects: ProjectOption[] | null): boolean {
  return Array.isArray(projects) && projects.length > 1;
}

/**
 * The project requests name (X-Project-Id), or null to send none.
 *
 * ``projects`` null means the list is not known yet: the remembered
 * project is used as is. With one active project or none, nothing is
 * sent. A remembered project that is not active is dropped.
 */
export function requestProjectFor(remembered: string | null, projects: ProjectOption[] | null): string | null {
  const project = (remembered || "").trim();
  if (!project) return null;
  if (projects === null) return project;
  if (!showsProjectPicker(projects)) return null;
  return projects.some((p) => p.id === project) ? project : null;
}

/** The project the picker shows: the requested one, else the identity's own, else ``default``. */
export function displayedProject(requestProject: string | null, homeProject: string | null | undefined): string {
  return (requestProject || "").trim() || (homeProject || "").trim() || "default";
}

/** ``auth`` with ``project`` set for requests, or without one; the same object when nothing changes. */
export function withRequestProject(auth: AuthState, project: string | null): AuthState {
  const next = (project || "").trim() || undefined;
  if ((auth.project || undefined) === next) return auth;
  const copy: AuthState = { ...auth };
  if (next) {
    copy.project = next;
  } else {
    delete copy.project;
  }
  return copy;
}
