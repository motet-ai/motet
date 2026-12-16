/**
 * Motet Client - API Access
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     How a call reaches the Motet API: the headers every request carries
 *     (the person's token, the organization, the project), where the API is
 *     (another origin for an app that is not served by Motet; the page's own
 *     origin when not given) and the ``fetch`` to use. Every call function
 *     in this package takes one as its first argument, and sends through
 *     ``apiFetch`` or ``apiJson`` here, so a failure always arrives the same
 *     way: a ``MotetApiError`` with a message a person can read, a code and
 *     a retry hint. An aborted request is rethrown as the abort it is.
 *
 *     An access can be a function, asked before each request. ``bearerAccess``
 *     builds that function for an app that signs its people in itself: it
 *     asks the app for the person's current token every time, so a token the
 *     app renewed is the one sent.
 *
 * Dependencies:
 *     - ./errors: MotetApiError and the normalizers for a refused request
 *       and a failed connection
 *
 * Usage:
 *     const access = bearerAccess({
 *       baseUrl: "https://motet.example.com", organization: "acme", getToken: () => session.idToken(),
 *     });
 *     const agents = await apiJson<{ agents: unknown[] }>(access, "/api/v1/agents");
 *     const res = await apiFetch(access, "/api/v1/chat", { method: "POST", body });
 *
 * Notes:
 *     - A path is always the API's own (``/api/v1/...``); ``baseUrl`` has no
 *       trailing slash and no path of its own
 *     - Headers named in ``init`` win over the access's
 */

import { MotetApiError, chatTurnErrorFromUnknown, motetApiErrorFromResponse } from "./errors.ts";

/** How a call reaches the API. */
export type ApiAccess = {
  /** Headers every request carries: the bearer token, the organization, the project. */
  headers: Record<string, string>;
  /** Where the API is, as an origin (``https://motet.example.com``); the page's own origin when not given. */
  baseUrl?: string;
  /** The ``fetch`` to send with; the global one when not given. */
  fetch?: typeof fetch;
};

/** An access, or a function asked for one before each request (a token that is renewed while a turn runs). */
export type AccessSource = ApiAccess | (() => ApiAccess | Promise<ApiAccess>);

export type BearerAccessOptions = {
  /** The signed-in person's token as it is now: asked before each request. */
  getToken: () => string | Promise<string>;
  /** Where the API is, as an origin; the page's own origin when not given. */
  baseUrl?: string;
  /**
   * The organization the person belongs to. A token of the organization's own identity provider
   * names no organization, so a request with one must; a token of the stack's own sign-in may leave it out.
   */
  organization?: string;
  /** The project the requests are for; the person's own project when not given. */
  project?: string;
  /** The ``fetch`` to send with; the global one when not given. */
  fetch?: typeof fetch;
};

/** The access of a person the app signed in itself: their token as a bearer, asked for before each request. */
export function bearerAccess(options: BearerAccessOptions): () => Promise<ApiAccess> {
  const { getToken, organization, project, ...where } = options;
  return async () => ({
    ...where,
    headers: {
      Authorization: `Bearer ${await getToken()}`,
      ...(organization ? { "X-Motet-Organization": organization } : {}),
      ...(project ? { "X-Project-Id": project } : {}),
    },
  });
}

/** The access to send one request with. */
export async function resolveAccess(source: AccessSource): Promise<ApiAccess> {
  return typeof source === "function" ? source() : source;
}

/** The chat endpoint: one turn, answered as a stream of events. */
export const CHAT_PATH = "/api/v1/chat";

/** One turn's task: its events to reattach to (``/events``) and its stop (``/cancel``). */
export function taskPath(taskId: string): string {
  return `/api/v1/tasks/${encodeURIComponent(taskId)}`;
}

/** The address of an API path for this access. */
export function apiUrl(access: Pick<ApiAccess, "baseUrl">, path: string): string {
  return `${(access.baseUrl ?? "").replace(/\/+$/, "")}${path}`;
}

/** The origin the API answers on: the access's, or the page's own. */
export function apiOrigin(access: Pick<ApiAccess, "baseUrl">, pageUrl: string): string {
  return new URL(apiUrl(access, "/"), pageUrl).origin;
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

/** Headers for a JSON body, on top of the access's own. */
export function jsonHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return { "Content-Type": "application/json", ...extra };
}

/**
 * Send one request. The answer comes back whatever its status; a connection
 * that fails throws ``MotetApiError`` (``network_error``, retryable), and an
 * abort is rethrown.
 */
export async function apiFetch(source: AccessSource, path: string, init: RequestInit = {}): Promise<Response> {
  const access = await resolveAccess(source);
  const send = access.fetch ?? fetch;
  const headers = { ...access.headers, ...(init.headers as Record<string, string> | undefined) };
  try {
    return await send(apiUrl(access, path), { ...init, headers });
  } catch (error) {
    if (isAbort(error)) throw error;
    throw new MotetApiError(chatTurnErrorFromUnknown(error));
  }
}

/** Send one request and read its JSON answer; a non-2xx answer throws ``MotetApiError``, a 204 answers ``undefined``. */
export async function apiJson<T>(access: AccessSource, path: string, init: RequestInit = {}): Promise<T> {
  const response = await apiFetch(access, path, init);
  if (!response.ok) throw await motetApiErrorFromResponse(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}
