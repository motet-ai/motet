/**
 * Motet - Motet UI Common - Auth Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Central authentication management hook for Motet UI applications.
 *     Handles multiple authentication methods and provides header construction.
 *
 *     Authentication Methods (in priority order):
 *     1. JWT (Bearer token) - From SSO/Keycloak login
 *     2. Service Account Token - For machine-to-machine auth
 *     3. API Key (X-API-Key header) - Simple key-based auth
 *     4. Dev Headers (X-Principal-Id, X-Tenant-Id) - Development mode fallback
 *
 *     Identity display-name fetch keys on the principal (JWT sub + tenant /
 *     API key), so token refresh does not refetch or re-render the shell.
 *     SSO tokens are stored under the app's own prefix so Chat Explorer
 *     and Manage can keep independent Keycloak sessions. The app's SSO keys
 *     win over the persisted auth blob from the first render, so a sign-in
 *     that wrote new tokens replaces the previous person's session; a
 *     sign-in or sign-out in another tab is picked up from storage events.
 *     Logout clears the app's tokens.
 *     Every API request goes through the app's auth session
 *     (``authSession.ts``): a 401 refreshes once and retries once; when the
 *     refresh fails the session has expired, the JWT is dropped, and the
 *     person is sent to sign in. The hook follows the session's
 *     ``refreshed`` and ``expired`` events and exposes ``sessionExpired``
 *     so the signed-out page can say the session ended. It also refreshes a
 *     token that is about to expire.
 *     ``userProjectId`` is the project the identity endpoint reports for a
 *     request that names none (the token's project, else ``default``).
 *     ``buildHeaders`` sends ``X-Project-Id`` when ``auth.project`` is set.
 *
 * Dependencies:
 *     - React: useState, useEffect, useRef, useCallback, useMemo
 *     - conversationAuth: authIdentityKey for stable principal identity
 *     - authSession: the token path every request takes (refresh, expiry)
 *     - oauthPopup: the popup's ticket, tied to this page by a verifier the popup's page asks for
 *
 * Usage:
 *     import { useAuth, buildHeaders } from "@motet/ui-common/hooks";
 *     const { auth, setAuth, handleSsoLogin, userDisplayName } = useAuth({
 *       tokenStoragePrefix: SSO_TOKEN_PREFIX,
 *     });
 */
import { useState, useEffect, useRef, useCallback, useMemo } from "react";
import { AuthState, defaultAuthState } from "../types";
import { debugLog } from "../utils";
import { authIdentityKey } from "./conversationAuth";
import {
  clearSsoTokens,
  preferredSsoAccessToken,
  readSsoTokens,
  ssoTokenKeys,
  writeSsoTokens,
} from "./ssoTokenStorage";
import { installAuthSession } from "./authSession";
import { openPopupWindow, signInThroughPopup } from "@motet/client";
import { useActivityStamp } from "./useIdleSignOut";
import { authorityFromIdentity } from "../components/auth/RequireAuthority";

/**
 * Constructs HTTP headers for API requests based on current auth state.
 * Used for streaming SSE endpoints (includes Accept: text/event-stream).
 *
 * Priority: JWT > Service Account Token > API Key > Dev Headers
 */
export function buildHeaders(auth: AuthState): Record<string, string> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream"
  };
  if (auth.apiKey) headers["X-API-Key"] = auth.apiKey;
  if (auth.jwt) {
    headers["Authorization"] = `Bearer ${auth.jwt}`;
  } else if (auth.serviceAccountToken) {
    headers["Authorization"] = `Bearer ${auth.serviceAccountToken}`;
  }
  // Always include dev identity headers. In production the backend ignores
  // them (allow_insecure_principal_headers=false). In Docker dev mode they
  // provide principal identity as a fallback when JWT is missing or stale.
  headers["X-Principal-Id"] = auth.principal || "demo-user";
  headers["X-Tenant-Id"] = auth.tenant || "default";
  if (auth.roles) headers["X-Roles"] = auth.roles;
  const project = (auth.project || "").trim();
  if (project) headers["X-Project-Id"] = project;
  return headers;
}

/**
 * Constructs HTTP headers for non-streaming API requests.
 * Omits Accept and Content-Type headers to allow browser to set them.
 */
export function buildAuthHeaders(auth: AuthState): Record<string, string> {
  const headers = buildHeaders(auth);
  delete headers["Accept"];
  delete headers["Content-Type"];
  return headers;
}

/** Configuration options for useAuth hook */
export interface UseAuthOptions {
  /** localStorage key for persisting auth state */
  storageKey?: string;
  /** Prefix for the SSO JWT localStorage keys (``SSO_TOKEN_PREFIX``, shared by both apps). */
  tokenStoragePrefix: string;
  /** Redirect URI for SSO login */
  ssoRedirectUri?: string;
  /** Identity endpoint for fetching user info */
  identityEndpoint?: string;
  /** Token refresh endpoint */
  refreshEndpoint?: string;
}

const defaultOptions: Omit<UseAuthOptions, "tokenStoragePrefix"> = {
  storageKey: "motet_auth",
  ssoRedirectUri: "/",
  identityEndpoint: "/api/v1/identity/me",
  refreshEndpoint: "/api/v1/auth/refresh"
};

/**
 * React hook for managing authentication state and flows.
 * Provides auth credentials, header builders, and OAuth popup handlers.
 */
export function useAuth(options: UseAuthOptions) {
  const opts = { ...defaultOptions, ...options };
  const apiKeyStorageKey = `${opts.storageKey!}_api_key`;
  const tokenPrefix = opts.tokenStoragePrefix;

  // Main auth state - restored from localStorage on mount
  const [auth, setAuth] = useState<AuthState>(() => {
    const saved = localStorage.getItem(opts.storageKey!);
    const base = saved ? { ...defaultAuthState, ...JSON.parse(saved) } : { ...defaultAuthState };
    // Fallback for API-key workflows: keep key in a dedicated slot to avoid losing it on refresh races.
    if (!base.apiKey) {
      const fallbackApiKey = localStorage.getItem(apiKeyStorageKey) || "";
      if (fallbackApiKey.trim()) {
        base.apiKey = fallbackApiKey;
      }
    }
    // The SSO keys hold the latest sign-in; the blob may hold an older one.
    const ssoToken = preferredSsoAccessToken(readSsoTokens(tokenPrefix));
    if (ssoToken) {
      base.jwt = ssoToken;
    }
    return base;
  });

  // User display name and tenant fetched from identity endpoint
  const [userDisplayName, setUserDisplayName] = useState<string | null>(null);
  const [userOrganizationName, setUserOrganizationName] = useState<string | null>(null);
  const [userTenantId, setUserTenantId] = useState<string | null>(null);
  const [userProjectId, setUserProjectId] = useState<string | null>(null);
  // Administers the tab's organization, as the identity reports it.
  const [userIsAdmin, setUserIsAdmin] = useState<boolean>(false);

  const clearIdentity = useCallback(() => {
    setUserDisplayName(null);
    setUserOrganizationName(null);
    setUserTenantId(null);
    setUserProjectId(null);
    setUserIsAdmin(false);
  }, []);

  const applyIdentity = useCallback((data: {
    display_name?: string | null;
    organization_name?: string | null;
    tenant_id?: string | null;
    project_id?: string | null;
    is_platform_admin?: boolean | null;
    is_tenant_admin?: boolean | null;
  }) => {
    const nextName = data.display_name || null;
    const nextOrg = data.organization_name || null;
    const nextTenant = data.tenant_id || null;
    const nextProject = data.project_id || null;
    setUserDisplayName((prev) => (prev === nextName ? prev : nextName));
    setUserOrganizationName((prev) => (prev === nextOrg ? prev : nextOrg));
    setUserTenantId((prev) => (prev === nextTenant ? prev : nextTenant));
    setUserProjectId((prev) => (prev === nextProject ? prev : nextProject));
    setUserIsAdmin(authorityFromIdentity(data).tenantAdmin);
  }, []);

  // Tracks messages that triggered OAuth and were successfully authorized
  const [authorizedMessages, setAuthorizedMessages] = useState<Map<string, { serviceId: string; displayName: string }>>(new Map());

  // Controls visibility of the auth settings modal
  const [showAuthModal, setShowAuthModal] = useState<boolean>(false);
  
  // Refs for mutable state
  const pendingAuthMessagesRef = useRef<Map<string, string>>(new Map());
  const lastRefreshTimeRef = useRef<number>(0);
  const REFRESH_COOLDOWN_MS = 60 * 1000;

  // Every API request goes through the app's auth session (refresh once on
  // a 401, sign-in when that fails). The app installs it before rendering;
  // this returns that session, or installs one.
  const session = useMemo(
    () => installAuthSession({ tokenStoragePrefix: tokenPrefix, refreshEndpoint: opts.refreshEndpoint }),
    [tokenPrefix, opts.refreshEndpoint]
  );
  // True once a refresh failed and the person has been sent to sign in.
  const [sessionExpired, setSessionExpired] = useState<boolean>(false);

  // Principal identity (JWT sub / API key), not the raw token string.
  const identityKey = useMemo(
    () => authIdentityKey(auth),
    [auth.jwt, auth.serviceAccountToken, auth.apiKey]
  );
  const authRef = useRef(auth);
  authRef.current = auth;

  // Persist auth state immediately to avoid refresh races.
  const prevAuthRef = useRef<string>("");
  useEffect(() => {
    const authStr = JSON.stringify(auth);
    if (authStr === prevAuthRef.current) return;
    prevAuthRef.current = authStr;

    try {
      localStorage.setItem(opts.storageKey!, authStr);
      if (auth.apiKey && auth.apiKey.trim()) {
        localStorage.setItem(apiKeyStorageKey, auth.apiKey);
      } else {
        localStorage.removeItem(apiKeyStorageKey);
      }
    } catch (err) {
      console.error("Failed to persist auth:", err);
    }
  }, [auth, opts.storageKey, apiKeyStorageKey]);

  // Check for this app's SSO tokens on mount
  useEffect(() => {
    const token = preferredSsoAccessToken(readSsoTokens(tokenPrefix));
    if (token) {
      setAuth((prev) => {
        if (prev.jwt === token) return prev;
        return { ...prev, jwt: token };
      });
    }
  }, [tokenPrefix]);

  // Another tab signed this app in, refreshed, or signed out.
  useEffect(() => {
    const keys = ssoTokenKeys(tokenPrefix);
    const onStorage = (event: StorageEvent) => {
      if (event.key !== keys.access && event.key !== keys.jwt) return;
      const token = preferredSsoAccessToken(readSsoTokens(tokenPrefix));
      setAuth((prev) => {
        if (token) return prev.jwt === token ? prev : { ...prev, jwt: token };
        // Only drop a JWT that came from these keys, not one pasted by hand.
        const removed = (event.oldValue || "").trim();
        return removed && prev.jwt === removed ? { ...prev, jwt: "" } : prev;
      });
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [tokenPrefix]);

  // Listen for OAuth success messages (SSO)
  useEffect(() => {
    const messageHandler = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (event.data && event.data.type === "oauth_success") {
        // Only the sign-in this app started (same storage prefix).
        if (String(event.data.storage_prefix || "").trim() !== tokenPrefix) {
          return;
        }
        const accessToken = event.data.access_token;
        const idToken = event.data.id_token;
        if (accessToken) {
          setAuth((prev) => ({ ...prev, jwt: accessToken }));
          writeSsoTokens(tokenPrefix, {
            jwt: accessToken,
            access: accessToken,
            id: idToken || undefined,
          });
          lastRefreshTimeRef.current = Date.now();
        } else if (idToken) {
          writeSsoTokens(tokenPrefix, { id: idToken });
        }
        try {
          const decode = (token: string) => {
            const parts = token.split(".");
            if (parts.length !== 3) return null;
            return JSON.parse(atob(parts[1]));
          };
          const accessClaims = accessToken ? decode(accessToken) : null;
          const idClaims = idToken ? decode(idToken) : null;
          console.debug("[auth] access token claims", accessClaims);
          console.debug("[auth] id token claims", idClaims);
        } catch (err) {
          console.warn("[auth] failed to decode token claims", err);
        }
        debugLog("✅ OAuth authentication successful");
      }
    };
    window.addEventListener("message", messageHandler);
    return () => window.removeEventListener("message", messageHandler);
  }, [tokenPrefix]);

  // Listen for OAuth completion messages from popup (Service Authorization)
  useEffect(() => {
    const messageHandler = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      
      if (event.data && event.data.type === "oauth_complete") {
        const { provider, display_name, success, error } = event.data;
        debugLog("OAuth complete:", event.data);
        
        if (success) {
          const serviceId = provider || "unknown";
          const messageId = pendingAuthMessagesRef.current.get(serviceId);
          
          if (messageId) {
            setAuthorizedMessages((prev) => {
              const newMap = new Map(prev);
              newMap.set(messageId, { serviceId, displayName: display_name || serviceId });
              return newMap;
            });
            pendingAuthMessagesRef.current.delete(serviceId);
          }
          debugLog(`✅ ${display_name || provider} authorized successfully!`);
        } else {
          console.error(`❌ ${display_name || provider} authorization failed: ${error || "Unknown error"}`);
          const serviceId = provider || "unknown";
          pendingAuthMessagesRef.current.delete(serviceId);
        }
      }
    };
    
    window.addEventListener("message", messageHandler);
    return () => window.removeEventListener("message", messageHandler);
  }, []);

  // Helper: decode JWT expiration
  const getTokenExpiration = useCallback((jwt: string): number | null => {
    try {
      const parts = jwt.split('.');
      if (parts.length !== 3) return null;
      const payload = JSON.parse(atob(parts[1]));
      return payload.exp ? payload.exp * 1000 : null;
    } catch {
      return null;
    }
  }, []);

  // Helper: check if token is expiring soon
  const isTokenExpiringSoon = useCallback((jwt: string): boolean => {
    const exp = getTokenExpiration(jwt);
    if (!exp) return false;
    return (exp - Date.now()) < 5 * 60 * 1000;
  }, [getTokenExpiration]);

  // The session refreshed the token or expired; follow it.
  useEffect(() => {
    return session.subscribe((event) => {
      if (event.type === "refreshed") {
        lastRefreshTimeRef.current = Date.now();
        setAuth((prev) => (prev.jwt === event.previousToken ? { ...prev, jwt: event.token } : prev));
        debugLog("✅ Token refreshed successfully");
        return;
      }
      setAuth((prev) => (prev.jwt === event.token ? { ...prev, jwt: "" } : prev));
      clearIdentity();
      setSessionExpired(true);
    });
  }, [session, clearIdentity]);

  // A new sign-in (popup, another tab, a pasted token) ends the expired state.
  useEffect(() => {
    if (auth.jwt && !session.isExpired(auth.jwt)) setSessionExpired(false);
  }, [auth.jwt, session]);

  // Refresh a token that is about to expire. A refused proactive refresh
  // leaves the token in use; the API's 401 later ends the session.
  const refreshJwtToken = useCallback(async (): Promise<boolean> => {
    if (!auth.jwt) return false;
    const timeSinceLastRefresh = Date.now() - lastRefreshTimeRef.current;
    if (timeSinceLastRefresh < REFRESH_COOLDOWN_MS) {
      debugLog(`Token refresh on cooldown (${Math.round((REFRESH_COOLDOWN_MS - timeSinceLastRefresh) / 1000)}s remaining)`);
      return false;
    }
    const next = await session.refresh(auth.jwt, { proactive: true });
    return !!next;
  }, [auth.jwt, session, REFRESH_COOLDOWN_MS]);

  // Fetch user identity information. JWT rotation for the same principal
  // does not retrigger this (identityKey uses JWT sub, not the raw token).
  useEffect(() => {
    const fetchUserInfo = async () => {
      const currentAuth = authRef.current;
      if (!currentAuth.jwt && !currentAuth.serviceAccountToken && !currentAuth.apiKey) {
        clearIdentity();
        return;
      }

      try {
        const headers = buildHeaders(currentAuth);
        delete headers["Accept"];
        headers["Content-Type"] = "application/json";
        
        // A 401 here has already been refreshed and retried by the session.
        const response = await fetch(opts.identityEndpoint!, { headers });
        if (response.ok) {
          const data = await response.json();
          applyIdentity(data);
        } else {
          clearIdentity();
        }
      } catch (err) {
        console.error("Failed to fetch user info:", err);
        clearIdentity();
      }
    };

    fetchUserInfo();
  }, [identityKey, opts.identityEndpoint, applyIdentity, clearIdentity]);

  // Proactive token refresh
  useEffect(() => {
    if (!auth.jwt) return;

    const checkAndRefresh = async () => {
      const timeSinceLastRefresh = Date.now() - lastRefreshTimeRef.current;
      if (timeSinceLastRefresh < REFRESH_COOLDOWN_MS) return;

      if (isTokenExpiringSoon(auth.jwt)) {
        debugLog("Token expiring soon, refreshing...");
        await refreshJwtToken();
      }
    };

    const interval = setInterval(checkAndRefresh, 2 * 60 * 1000);
    return () => clearInterval(interval);
  }, [auth.jwt, isTokenExpiringSoon, refreshJwtToken, REFRESH_COOLDOWN_MS]);

  // Handle SSO login
  const handleSsoLogin = useCallback(() => {
    const width = 600;
    const height = 700;
    const left = (screen.width - width) / 2;
    const top = (screen.height - height) / 2;
    const params = new URLSearchParams({
      redirect_uri: opts.ssoRedirectUri || "/",
      prompt: "login",
      storage_prefix: tokenPrefix,
    });
    const popup = window.open(
      `/api/v1/auth/login?${params.toString()}`,
      `oauth_login_${tokenPrefix}`,
      `width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`
    );
    if (!popup || popup.closed || typeof popup.closed === "undefined") {
      alert("Popup blocked. Please allow popups for this site and try again.");
    }
  }, [opts.ssoRedirectUri, tokenPrefix]);

  // Handle OAuth authorization for services
  const openOAuthPopup = useCallback((authEndpoint: string, serviceId: string, messageId: string, conversationId?: string) => {
    debugLog("Opening OAuth popup for:", serviceId, authEndpoint);
    pendingAuthMessagesRef.current.set(serviceId, messageId);

    // The popup must open inside the click, before any await, or the browser blocks it.
    const oauthPopup = openPopupWindow("oauth_popup");
    if (!oauthPopup) {
      alert("Popup blocked. Please allow popups for this site and try again.");
      return;
    }
    const params: Record<string, string> = conversationId ? { conversation_id: conversationId } : {};

    // The popup cannot send this page's credentials, and a token in a URL lands in proxy logs and
    // history, so the page mints a one-time ticket with its own headers and the popup presents that.
    const headers = buildAuthHeaders(auth);
    const storedJwt = preferredSsoAccessToken(readSsoTokens(tokenPrefix));
    if (storedJwt && storedJwt.length > 20) headers.Authorization = `Bearer ${storedJwt}`;
    const hasCredential = Boolean(headers.Authorization || headers["X-API-Key"]);
    if (!hasCredential) {
      // Insecure-header development mode: the dev principal rides the query.
      const address = new URL(authEndpoint, window.location.href);
      Object.entries({ ...params, principal_id: auth.principal || "demo-user", tenant_id: auth.tenant || "demo-org" })
        .forEach(([name, value]) => address.searchParams.set(name, value));
      oauthPopup.location.href = address.toString();
      return;
    }
    // The ticket is tied to this page by a verifier it keeps: the popup's page asks for it before the
    // sign-in starts, so a ticket link opened anywhere else starts nothing.
    signInThroughPopup({ headers }, oauthPopup, authEndpoint, params).catch((error: unknown) => {
      console.error("oauth_popup_ticket_failed", error);
      try {
        oauthPopup.close();
      } catch {
        // The popup may already be gone.
      }
      alert("Could not start the authorization. Sign in again and retry.");
    });
  }, [auth, tokenPrefix]);

  // Check if user is authenticated
  const isAuthenticated = useMemo(() => {
    return !!(auth.jwt || auth.serviceAccountToken || auth.apiKey);
  }, [auth.jwt, auth.serviceAccountToken, auth.apiKey]);

  // A signed-in person's input is stamped for every Motet tab, so an app
  // that signs idle people out sees work done in another app's tab.
  useActivityStamp(isAuthenticated);

  // Logout clears this app's tokens, so no signed-out credential is left
  // in the browser.
  const logout = useCallback(() => {
    setAuth(defaultAuthState);
    clearIdentity();
    clearSsoTokens(tokenPrefix);
    localStorage.removeItem(opts.storageKey!);
  }, [opts.storageKey, tokenPrefix, clearIdentity]);

  return {
    auth,
    setAuth,
    userDisplayName,
    setUserDisplayName,
    userOrganizationName,
    userTenantId,
    userProjectId,
    userIsAdmin,
    tokenStoragePrefix: tokenPrefix,
    authorizedMessages,
    setAuthorizedMessages,
    showAuthModal,
    setShowAuthModal,
    handleSsoLogin,
    openOAuthPopup,
    isAuthenticated,
    sessionExpired,
    logout,
    buildHeaders: () => buildHeaders(auth),
    buildAuthHeaders: () => buildAuthHeaders(auth)
  };
}
