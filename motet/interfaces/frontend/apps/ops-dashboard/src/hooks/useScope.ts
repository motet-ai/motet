/**
 * Motet - Ops Dashboard - Scope Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     The organization / project scope, held once by the shell and mirrored
 *     in the URL (``tenant`` / ``project`` query params).
 *
 * Last Modified: 2026-12-10
 *
 * Notes:
 *     A location that names a scope sets it; one that names neither (a menu
 *     click, or a link from a page that did not carry it) keeps the held
 *     scope, which is written back to the URL so the address stays shareable.
 *     Choosing "All organizations" holds an empty scope, so it is not
 *     restored. The scope object is referentially stable while the tenant
 *     and project do not change, so catalog pages do not refetch on parent
 *     re-renders (JWT refresh, polling). Writing the scope back keeps the
 *     address's ``#section``.
 */
import { useCallback, useEffect, useMemo, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { scopeFromUrl, withScopeParams } from "../components/scopeRules";

export interface Scope {
  tenantId: string | null;  // null = "All organizations"
  projectId: string | null;  // null = "All projects"
}

export function useScope() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const named = scopeFromUrl(searchParams);
  // Updated as soon as a location names a scope or the selectors choose one,
  // so a deliberate "All organizations" is never restored.
  const held = useRef<Scope>(named ?? { tenantId: null, projectId: null });
  if (named) held.current = named;

  const { tenantId, projectId } = held.current;
  const scope = useMemo<Scope>(() => ({ tenantId, projectId }), [tenantId, projectId]);

  useEffect(() => {
    // Replace the query only: the path and any #section stay as they are.
    const rewrite = (query: string) =>
      navigate({ search: query ? `?${query}` : "", hash: window.location.hash }, { replace: true });
    const inAddress = scopeFromUrl(searchParams);
    if (inAddress) {
      // An address that repeats the path's organization in ``tenant`` is rewritten without it.
      const tidy = withScopeParams(searchParams, inAddress);
      if (searchParams.has("tenant") && !new URLSearchParams(tidy).has("tenant")) rewrite(tidy);
      return;
    }
    if (held.current.tenantId || held.current.projectId) {
      // The path's own organization is not written, so the held scope may already be what the address says.
      const restored = withScopeParams(searchParams, held.current);
      if (restored !== searchParams.toString()) rewrite(restored);
    }
  }, [searchParams, navigate]);

  // Changing the organization clears the project unless one is given. Stable
  // (react-router's navigate is not): it uses the latest navigate and the live
  // URL when called, so a caller holding an old setScope keeps the parameters
  // added since. Like the effect above it replaces the query only, so the
  // shell's own scope write on load keeps an address's #section.
  const latestNavigate = useRef(navigate);
  latestNavigate.current = navigate;
  const setScope = useCallback(
    (newScope: Partial<Scope>) => {
      const current = held.current;
      const next: Scope = {
        tenantId: newScope.tenantId !== undefined ? newScope.tenantId : current.tenantId,
        projectId:
          newScope.projectId !== undefined
            ? newScope.projectId
            : newScope.tenantId !== undefined
              ? null
              : current.projectId,
      };
      held.current = next;
      const query = withScopeParams(window.location.search, next);
      latestNavigate.current({ search: query ? `?${query}` : "", hash: window.location.hash }, { replace: true });
    },
    [],
  );

  return { scope, setScope };
}
