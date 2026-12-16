/**
 * Motet UI Common - Project Selection Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Loads the signed-in organization's active projects
 *     (GET /api/v1/tenants/{tenant}/projects?status=active) and holds the
 *     project the app works in. Hand ``requestAuth`` to every request hook:
 *     it carries ``project`` (sent as X-Project-Id) only when the
 *     organization has more than one active project and one is chosen.
 *     The choice is remembered per signed-in user.
 *
 * Dependencies:
 *     - React: useState, useEffect, useMemo, useCallback
 *     - projectSelection: rules and per-user storage
 *     - conversationAuth: authIdentityKey, isAuthenticated
 *     - useAuth: buildAuthHeaders
 *
 * Usage:
 *     const projects = useProjectSelection({
 *       auth, tenantId: userTenantId, homeProjectId: userProjectId,
 *       storageKey: "chat_explorer_project",
 *     });
 *     useConversation(projects.requestAuth, { ..., project_id: projects.requestProjectId });
 *     {projects.showPicker && <Select value={projects.selectedProjectId} ... />}
 *
 * Notes:
 *     - The project list is read without X-Project-Id, so a remembered
 *       project that has since been disabled cannot block it.
 *     - A failed list read keeps the remembered project and hides the
 *       picker; ``refreshProjects`` (for example when the picker opens)
 *       reads it again.
 *     - ``enabled`` false (a service account works only in its own
 *       project) sends no project and shows no picker.
 *     - Choosing the identity's own project forgets the choice: requests
 *       then name no project and land in that same project.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import type { AuthState } from "../types";
import { buildAuthHeaders } from "./useAuth";
import { authIdentityKey, isAuthenticated } from "./conversationAuth";
import {
  displayedProject,
  readRememberedProject,
  rememberProject,
  requestProjectFor,
  showsProjectPicker,
  withRequestProject,
  type ProjectOption,
} from "./projectSelection";

export type UseProjectSelectionOptions = {
  /** Signed-in credentials (without a project). */
  auth: AuthState;
  /** The principal's organization (tenant id) from the identity endpoint. */
  tenantId: string | null | undefined;
  /** The project the identity endpoint reports for a request that names none. */
  homeProjectId?: string | null;
  /** localStorage key for the per-user choice. */
  storageKey: string;
  /** False to work only in the credentials' own project (no picker). */
  enabled?: boolean;
};

async function fetchActiveProjects(auth: AuthState, tenantId: string): Promise<ProjectOption[]> {
  const response = await fetch(
    `/api/v1/tenants/${encodeURIComponent(tenantId)}/projects?status=active`,
    { headers: buildAuthHeaders(withRequestProject(auth, null)) },
  );
  if (!response.ok) {
    throw new Error(`project list ${response.status}`);
  }
  const body = (await response.json()) as { projects?: Array<{ id?: string; name?: string; status?: string }> };
  return (body.projects ?? [])
    .filter((p) => p.id && p.status !== "disabled")
    .map((p) => ({ id: String(p.id), name: String(p.name || p.id) }));
}

export function useProjectSelection(options: UseProjectSelectionOptions) {
  const { auth, tenantId, homeProjectId, storageKey, enabled = true } = options;
  const identity = authIdentityKey(auth);
  const signedIn = isAuthenticated(auth);
  const tenant = (tenantId || "").trim();

  const [remembered, setRemembered] = useState<string | null>(() =>
    enabled ? readRememberedProject(storageKey, identity) : null,
  );
  const [projects, setProjects] = useState<ProjectOption[] | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);

  // A different principal (or sign-out) brings its own remembered choice.
  useEffect(() => {
    setRemembered(enabled ? readRememberedProject(storageKey, identity) : null);
    setProjects(null);
  }, [identity, storageKey, enabled]);

  // Credentials, not the JWT string: rotation must not refetch.
  useEffect(() => {
    if (!enabled || !signedIn || !tenant) return;
    let cancelled = false;
    fetchActiveProjects(auth, tenant)
      .then((list) => {
        if (!cancelled) setProjects(list);
      })
      .catch((error: unknown) => {
        console.warn("project_list_failed", tenant, error instanceof Error ? error.message : error);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [identity, tenant, enabled, signedIn, loadAttempt]);

  const requestProjectId = enabled ? requestProjectFor(remembered, projects) : null;
  const requestAuth = useMemo(() => withRequestProject(auth, requestProjectId), [auth, requestProjectId]);

  // Choosing the identity's own project is the same as choosing none: no
  // header, and the conversation cache keys stay those of a plain sign-in.
  const selectProject = useCallback(
    (projectId: string) => {
      const chosen = (projectId || "").trim();
      const home = (homeProjectId || "").trim();
      const next = chosen && chosen !== home ? chosen : null;
      setRemembered(next);
      rememberProject(storageKey, identity, next);
    },
    [homeProjectId, identity, storageKey],
  );

  const refreshProjects = useCallback(() => setLoadAttempt((n) => n + 1), []);

  return {
    /** The organization's active projects; null until loaded. */
    projects,
    /** True when the organization has more than one active project. */
    showPicker: enabled && showsProjectPicker(projects),
    /** The project the picker shows. */
    selectedProjectId: displayedProject(requestProjectId, homeProjectId),
    /** The project requests name (X-Project-Id), or null for none. */
    requestProjectId,
    /** ``auth`` with ``project`` set when requests name one. */
    requestAuth,
    selectProject,
    refreshProjects,
  };
}
