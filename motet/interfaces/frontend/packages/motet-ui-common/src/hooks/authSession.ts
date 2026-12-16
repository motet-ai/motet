/**
 * Motet - Motet UI Common - Auth Session
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The one token path for an app's API requests. ``installAuthSession``
 *     wraps ``window.fetch`` so every same-origin ``/api/`` request that
 *     carries a Bearer JWT goes through it, whoever made the request (page
 *     queries, the cost and history polls, the event stream, uploads):
 *
 *     - A 401 refreshes the token once at ``/api/v1/auth/refresh`` (one
 *       refresh at a time; concurrent 401s share it) and sends the request
 *       once more with the new token. The refresh sends no token: the
 *       sign-in's refresh handle is an HttpOnly cookie only that route
 *       reads, and each answer replaces it. Refreshes are serialized across
 *       the browser's tabs (a Web Lock, ``motet-auth-refresh``); a tab that
 *       waited adopts the token another tab stored instead of refreshing
 *       again, so no tab sends a handle another tab already replaced.
 *     - A token that got a 401 is never sent again. Later requests that
 *       still carry it (a poll that captured old headers) use the newer
 *       token, or wait for the refresh.
 *     - When the refresh fails the session has expired: the app's SSO
 *       tokens are cleared, listeners hear ``expired`` (``useAuth`` drops the
 *       JWT, so the shell and its polls unmount), every request still
 *       carrying the dead token is answered locally with a 401 and never
 *       sent, and the browser goes to ``/api/v1/auth/login`` with the
 *       current path, query and hash as ``redirect_uri`` and
 *       ``prompt=login``, so sign-in lands where the person was. Recovery
 *       never calls the identity provider's end-session: that would end the
 *       browser's one sign-in session, which other tabs use. Only an
 *       explicit sign-out does (``finishRemoteLogout``). A second expiry
 *       within a minute does not redirect again; the app shows its
 *       signed-out page instead.
 *
 *     Every request it sends carries the tab's organization as
 *     ``X-Motet-Organization`` (``tabOrganization``) unless the request
 *     names one itself.
 *
 *     ``/api/v1/auth/*`` requests, service-account tokens, API keys and
 *     other origins pass through untouched.
 *
 * Dependencies:
 *     - ssoTokenStorage: the app's SSO token slots (read, written on refresh,
 *       cleared on expiry)
 *     - tabOrganization: the organization this tab sends
 *     - Browser fetch, Response, sessionStorage, location, navigator.locks
 *       (the cross-tab refresh lock; without it refreshes run unlocked)
 *
 * Usage:
 *     // main.tsx, before the first render
 *     installAuthSession({ tokenStoragePrefix: SSO_TOKEN_PREFIX }); // "motet", shared by both apps
 *
 *     // anywhere: plain fetch already goes through the session
 *     const res = await fetch("/api/v1/agents", { headers });
 *
 *     // useAuth subscribes for token changes and expiry
 *     getAuthSession()?.subscribe((event) => { ... });
 *
 * Notes:
 *     ``createAuthSession`` builds the same session around any fetch, for
 *     tests. A network error or a 5xx on refresh is not an expiry: the token
 *     stays unsent for ten seconds, then the next request tries the refresh
 *     again; the third 5xx for the same token expires the session. A proactive refresh (token about to expire) that fails leaves
 *     the token in use until the API refuses it.
 */

import { preferredSsoAccessToken, readSsoTokens, writeSsoTokens, clearSsoTokens } from "./ssoTokenStorage";
import { ORGANIZATION_HEADER, tabOrganizationFor } from "./tabOrganization";

export const SESSION_EXPIRED_MESSAGE = "Your session has expired. Sign in again.";
export const SESSION_EXPIRED_CODE = "session_expired";

/** What the session tells its listeners. */
export type AuthSessionEvent =
  | { type: "refreshed"; previousToken: string; token: string }
  | { type: "expired"; token: string };

export type AuthSessionListener = (event: AuthSessionEvent) => void;

export interface AuthSessionOptions {
  /** The SSO storage prefix (``motet``: Chat Explorer and Manage share one sign-in). */
  tokenStoragePrefix: string;
  refreshEndpoint?: string;
  loginEndpoint?: string;
  /** The fetch requests are finally sent with (defaults to ``window.fetch``). */
  fetchImpl?: typeof fetch;
  /** Leave the page for sign-in (defaults to ``window.location.assign``). */
  navigate?: (url: string) => void;
  /** Same-origin path, query and hash to come back to (defaults to the current location). */
  currentLocation?: () => string;
  /** This page's origin, for telling API requests from others. */
  origin?: () => string;
  now?: () => number;
  /** The organization to send with a token (defaults to the tab's, ``tabOrganizationFor``). */
  organizationFor?: (token: string) => string;
  /** Run a refresh under the browser-wide refresh lock (defaults to ``navigator.locks``). */
  refreshLock?: <T>(run: () => Promise<T>) => Promise<T>;
}

export interface AuthSession {
  readonly tokenStoragePrefix: string;
  /** fetch through the session (what ``window.fetch`` becomes once installed). */
  fetch: typeof fetch;
  /**
   * Exchange ``token`` for a new one; the new token, or null. Concurrent
   * calls share one request. Unless ``proactive``, a refused refresh
   * expires the session.
   */
  refresh: (token: string, opts?: { proactive?: boolean }) => Promise<string | null>;
  /** True when ``token`` belongs to a session that has expired. */
  isExpired: (token: string) => boolean;
  subscribe: (listener: AuthSessionListener) => () => void;
}

const REFRESH_RETRY_AFTER_NETWORK_ERROR_MS = 10_000;
const SIGN_IN_REDIRECT_GUARD_MS = 60_000;
const MAX_REFRESH_SERVER_FAILURES = 3;
const REFRESH_LOCK_NAME = "motet-auth-refresh";

/** One refresh at a time across the browser's tabs: each rotates the shared refresh cookie. */
function browserRefreshLock<T>(run: () => Promise<T>): Promise<T> {
  const locks = typeof navigator !== "undefined" ? (navigator as Navigator & { locks?: LockManager }).locks : undefined;
  return locks ? (locks.request(REFRESH_LOCK_NAME, run) as Promise<T>) : run();
}

function signInRedirectKey(prefix: string): string {
  return `${prefix}_signin_redirect_at`;
}

function readSession(key: string): string {
  try {
    return sessionStorage.getItem(key) || "";
  } catch {
    return "";
  }
}

function writeSession(key: string, value: string): void {
  try {
    sessionStorage.setItem(key, value);
  } catch {
    // Private mode — the guard just does not survive the redirect.
  }
}

function looksLikeJwt(token: string): boolean {
  return token.split(".").length === 3 && !token.startsWith("sa_");
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

function requestHeaders(input: RequestInfo | URL, init?: RequestInit): Headers {
  if (init?.headers) return new Headers(init.headers);
  if (typeof Request !== "undefined" && input instanceof Request) return new Headers(input.headers);
  return new Headers();
}

function bearerToken(headers: Headers): string {
  const value = headers.get("Authorization") || "";
  return value.startsWith("Bearer ") ? value.slice(7).trim() : "";
}

/** A 401 answered on the client: the session has expired and the request was not sent. */
export function sessionExpiredResponse(): Response {
  return new Response(
    JSON.stringify({ detail: SESSION_EXPIRED_MESSAGE, code: SESSION_EXPIRED_CODE, retryable: false }),
    { status: 401, headers: { "Content-Type": "application/json" } },
  );
}

/** Build a session around ``options.fetchImpl`` (see the module notes). */
export function createAuthSession(options: AuthSessionOptions): AuthSession {
  const prefix = options.tokenStoragePrefix;
  const refreshEndpoint = options.refreshEndpoint || "/api/v1/auth/refresh";
  const loginEndpoint = options.loginEndpoint || "/api/v1/auth/login";
  const baseFetch: typeof fetch = options.fetchImpl || ((...args) => window.fetch(...args));
  const now = options.now || (() => Date.now());
  const origin = options.origin || (() => window.location.origin);
  const currentLocation =
    options.currentLocation ||
    (() => `${window.location.pathname}${window.location.search}${window.location.hash}`);
  const navigate = options.navigate || ((url: string) => window.location.assign(url));
  const organizationFor = options.organizationFor || tabOrganizationFor;
  const refreshLock = options.refreshLock || browserRefreshLock;

  const listeners = new Set<AuthSessionListener>();
  // old token -> the token that replaced it
  const superseded = new Map<string, string>();
  // tokens that got a 401: never sent again
  const rejected = new Set<string>();
  // tokens whose session expired: requests carrying them are answered locally
  const dead = new Set<string>();
  const inflight = new Map<string, Promise<string | null>>();
  const networkFailureAt = new Map<string, number>();
  const serverFailures = new Map<string, number>();

  const emit = (event: AuthSessionEvent) => {
    for (const listener of Array.from(listeners)) {
      try {
        listener(event);
      } catch (err) {
        console.error("[auth] session listener failed", err);
      }
    }
  };

  const storedToken = (): string => preferredSsoAccessToken(readSsoTokens(prefix));

  /** A token nobody has refused, if storage holds one (a refresh or sign-in in another tab). */
  const freshStoredToken = (): string => {
    const stored = storedToken();
    return stored && !rejected.has(stored) && !dead.has(stored) ? stored : "";
  };

  const latest = (token: string): string => {
    let current = token;
    const seen = new Set<string>();
    while (superseded.has(current) && !seen.has(current)) {
      seen.add(current);
      current = superseded.get(current)!;
    }
    if (dead.has(current)) return freshStoredToken() || current;
    return current;
  };

  const isApiRequest = (url: string): boolean => {
    try {
      const parsed = new URL(url, origin());
      return (
        parsed.origin === origin() &&
        parsed.pathname.startsWith("/api/") &&
        !parsed.pathname.startsWith("/api/v1/auth/")
      );
    } catch {
      return false;
    }
  };

  const signIn = () => {
    const key = signInRedirectKey(prefix);
    const last = Number(readSession(key)) || 0;
    if (last && now() - last < SIGN_IN_REDIRECT_GUARD_MS) {
      console.warn("[auth] session expired again right after sign-in; showing the signed-out page");
      return;
    }
    writeSession(key, String(now()));
    // Re-authenticate this browser's sign-in session; never end it (other tabs use it).
    const params = new URLSearchParams({
      redirect_uri: currentLocation() || "/",
      storage_prefix: prefix,
      prompt: "login",
    });
    navigate(`${loginEndpoint}?${params.toString()}`);
  };

  const expire = (token: string) => {
    if (dead.has(token)) return;
    dead.add(token);
    rejected.add(token);
    // Clear only this session's token; a newer sign-in in another tab stays.
    if (storedToken() === token) clearSsoTokens(prefix);
    console.warn("[auth] session expired; sending the person to sign in");
    emit({ type: "expired", token });
    signIn();
  };

  const adopt = (previousToken: string, token: string) => {
    superseded.set(previousToken, token);
    emit({ type: "refreshed", previousToken, token });
  };

  const doRefresh = (token: string, proactive: boolean): Promise<string | null> =>
    refreshLock(() => refreshUnderLock(token, proactive));

  const refreshUnderLock = async (token: string, proactive: boolean): Promise<string | null> => {
    // Another tab refreshed while this one waited: its token is this sign-in's newest.
    const stored = freshStoredToken();
    if (stored && stored !== token) {
      adopt(token, stored);
      return stored;
    }
    let response: Response;
    try {
      // The refresh handle is the HttpOnly cookie; no token is sent.
      response = await baseFetch(refreshEndpoint, { method: "POST", credentials: "same-origin" });
    } catch (err) {
      console.warn("[auth] token refresh could not reach the server", err);
      networkFailureAt.set(token, now());
      return null;
    }
    if (response.ok) {
      try {
        const data = (await response.json()) as { access_token?: string; id_token?: string };
        const next = (data.access_token || data.id_token || "").trim();
        if (next) {
          writeSsoTokens(prefix, {
            jwt: next,
            access: data.access_token || next,
            id: data.id_token || undefined,
          });
          adopt(token, next);
          return next;
        }
      } catch (err) {
        console.error("[auth] token refresh answered without a token", err);
      }
    }
    if (response.status >= 500) {
      // The server could not answer: try again later, but not forever.
      const failures = (serverFailures.get(token) || 0) + 1;
      serverFailures.set(token, failures);
      if (failures < MAX_REFRESH_SERVER_FAILURES) {
        console.warn("[auth] token refresh failed on the server", response.status);
        networkFailureAt.set(token, now());
        return null;
      }
    }
    console.warn("[auth] token refresh refused", response.status);
    if (!proactive) expire(token);
    return null;
  };

  const refresh = async (token: string, opts?: { proactive?: boolean }): Promise<string | null> => {
    const current = latest(token);
    if (current !== token) return dead.has(current) ? null : current;
    if (dead.has(token)) return null;
    // Another tab may already have refreshed or signed in again.
    const stored = freshStoredToken();
    if (stored && stored !== token && rejected.has(token)) {
      adopt(token, stored);
      return stored;
    }
    const failedAt = networkFailureAt.get(token);
    if (failedAt && now() - failedAt < REFRESH_RETRY_AFTER_NETWORK_ERROR_MS) return null;
    const pending = inflight.get(token);
    if (pending) return pending;
    const run = doRefresh(token, !!opts?.proactive).finally(() => inflight.delete(token));
    inflight.set(token, run);
    return run;
  };

  const send = (input: RequestInfo | URL, init: RequestInit | undefined, token: string) => {
    const headers = requestHeaders(input, init);
    headers.set("Authorization", `Bearer ${token}`);
    if (!headers.has(ORGANIZATION_HEADER)) {
      const organization = organizationFor(token);
      if (organization) headers.set(ORGANIZATION_HEADER, organization);
    }
    if (typeof Request !== "undefined" && input instanceof Request) {
      return baseFetch(new Request(input, { ...init, headers }));
    }
    return baseFetch(input, { ...init, headers });
  };

  const sessionFetch: typeof fetch = async (input, init) => {
    const url = requestUrl(input);
    if (!isApiRequest(url)) return baseFetch(input, init);
    const sent = bearerToken(requestHeaders(input, init));
    if (!sent || !looksLikeJwt(sent)) return baseFetch(input, init);
    // A Request body can be read once; keep a copy for the retry.
    const retryInput =
      typeof Request !== "undefined" && input instanceof Request ? input.clone() : input;

    let token = latest(sent);
    if (dead.has(token)) return sessionExpiredResponse();
    if (rejected.has(token)) {
      const next = await refresh(token);
      if (!next) return sessionExpiredResponse();
      token = next;
    }

    const response = await send(input, init, token);
    if (response.status !== 401) return response;

    rejected.add(token);
    const next = await refresh(token);
    if (!next) return response;
    const retried = await send(retryInput, init, next);
    if (retried.status === 401) {
      // The new token is refused too: nothing more to try with this session.
      rejected.add(next);
      expire(next);
    }
    return retried;
  };

  return {
    tokenStoragePrefix: prefix,
    fetch: sessionFetch,
    refresh,
    isExpired: (token: string) => dead.has(latest(token)),
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

let installed: AuthSession | null = null;

/**
 * Route ``window.fetch`` through an auth session for this page; idempotent.
 * A page has one app, so a second call returns the installed session.
 */
export function installAuthSession(options: AuthSessionOptions): AuthSession {
  if (installed) {
    if (installed.tokenStoragePrefix !== options.tokenStoragePrefix) {
      console.warn(
        "[auth] an auth session is already installed for another app on this page",
        installed.tokenStoragePrefix,
        options.tokenStoragePrefix,
      );
    }
    return installed;
  }
  const original = window.fetch.bind(window);
  const session = createAuthSession({ fetchImpl: original, ...options });
  window.fetch = session.fetch;
  installed = session;
  return session;
}

/** The session installed on this page, if any. */
export function getAuthSession(): AuthSession | null {
  return installed;
}
