/**
 * Motet - Ops Dashboard - HTTP auth headers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     Shared Authorization header for manage-app fetches, and ``getJson``
 *     for a plain authenticated GET. Calls that send a body or read
 *     something other than JSON still call fetch themselves.
 *
 *     Live ``AuthState`` from ``useAuth`` is the source of truth (JWT,
 *     service-account token, API key, and dev identity headers). App.tsx
 *     calls ``setLiveAuth`` on every auth change. Storage is only a
 *     first-paint fallback so catalog fetches before that effect still
 *     send a Bearer token.
 *
 *     ``HttpError`` carries a failed response's status, the API's
 *     ``detail`` and, when the API sent one, its machine-readable ``code``
 *     (for example ``reason_needed`` or ``admin_access_off``, which callers
 *     branch on instead of the message); ``readHttpError`` builds one. ``isClientError`` is true for
 *     a 4xx, which React Query does not retry: asking again cannot change
 *     a refusal or a missing resource. ``errorText`` is what a caught
 *     error says to a person (an Error's message, else the value as text).
 *
 * Notes:
 *     SSO tokens live under ``motet_*`` (``SSO_TOKEN_PREFIX``), the one
 *     sign-in Manage and Chat Explorer share; the auth session adds the
 *     tab's organization to every request.
 */

import {
  buildAuthHeaders,
  defaultAuthState,
  preferredSsoAccessToken,
  readSsoTokens,
  SSO_TOKEN_PREFIX,
  type AuthState,
} from "@motet/ui-common";

export const MANAGE_STORAGE_PREFIX = "admin_dashboard";

const AUTH_STORAGE_KEYS = [`${MANAGE_STORAGE_PREFIX}_auth`, "motet_auth"] as const;

let liveAuth: AuthState | null = null;

export function setLiveAuth(auth: AuthState | null): void {
  liveAuth = auth;
}

function readStoredJwt(): string {
  return preferredSsoAccessToken(readSsoTokens(SSO_TOKEN_PREFIX));
}

function authFromStorage(): AuthState {
  let persisted: Partial<AuthState> = {};
  for (const key of AUTH_STORAGE_KEYS) {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) {
        continue;
      }
      persisted = JSON.parse(raw) as Partial<AuthState>;
      break;
    } catch {
      // Ignore malformed persisted auth blobs.
    }
  }
  const jwt = readStoredJwt() || (persisted.jwt || "").trim();
  return {
    ...defaultAuthState,
    ...persisted,
    jwt,
  };
}

export function getAuthHeaders(): Record<string, string> {
  const stored = authFromStorage();
  const live = liveAuth;
  const jwt =
    live?.jwt && live.jwt.trim().length > 20 ? live.jwt.trim() : stored.jwt;
  const serviceAccountToken =
    (live?.serviceAccountToken || "").trim() || stored.serviceAccountToken;
  const apiKey = (live?.apiKey || "").trim() || stored.apiKey;
  return buildAuthHeaders({
    ...defaultAuthState,
    ...stored,
    ...live,
    jwt,
    serviceAccountToken,
    apiKey,
  });
}

/** GET ``url`` with the auth headers and parse its JSON; a failed response is raised as an ``HttpError``. */
export async function getJson<T>(url: string): Promise<T> {
  const response = await fetch(url, { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return (await response.json()) as T;
}

/** A failed API response: its status, the ``detail`` the API sent (else the status line) and its ``code``. */
export class HttpError extends Error {
  status: number;
  /** The API's error code (``body.code``), when it sent one. */
  code?: string;

  constructor(status: number, message: string, code?: string) {
    super(message);
    this.name = "HttpError";
    this.status = status;
    this.code = code;
  }
}

export async function readHttpError(response: Response): Promise<HttpError> {
  let detail = `${response.status} ${response.statusText}`.trim();
  let code: string | undefined;
  try {
    const body = (await response.json()) as { detail?: unknown; code?: unknown };
    if (typeof body?.code === "string" && body.code) code = body.code;
    if (typeof body?.detail === "string" && body.detail) {
      detail = body.detail;
    } else if (body?.detail && typeof body.detail === "object") {
      const message = (body.detail as { message?: unknown }).message;
      if (typeof message === "string" && message) detail = message;
    }
  } catch {
    /* keep the status line */
  }
  return new HttpError(response.status, detail, code);
}

/** What a caught error says to a person: an Error's message, anything else as text. */
export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** A 4xx: the request was refused or names nothing; retrying cannot help. */
export function isClientError(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === "number" && status >= 400 && status < 500;
}
