/**
 * Motet Client - Sign-in Popup
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     What a page does to open a service's sign-in popup as its signed-in
 *     person. The page keeps a random verifier and asks the API for a
 *     one-time ticket (POST /api/v1/oauth/{service}/popup-ticket) with its
 *     own credentials and the verifier's SHA-256. The popup opens the
 *     sign-in address with the ticket; the API's page there asks this page
 *     for the verifier and only then starts the sign-in. A ticket link
 *     opened anywhere else gets no verifier and starts nothing.
 *
 *     No cookie is involved, so a page on another origin than the API
 *     uses the same functions.
 *
 * Dependencies:
 *     - Web Crypto (``crypto.getRandomValues``, ``crypto.subtle``),
 *       ``window.open`` and ``postMessage``; no framework
 *     - ./access: the ticket request, and where the API is
 *
 * Usage:
 *     // Inside the click: a window opened after an await is blocked.
 *     const popup = openPopupWindow("motet_sign_in");
 *     if (!popup) return showPopupsBlocked();
 *     // ``sign_in_address`` is what the turn's sign-in request named.
 *     signInThroughPopup(access, popup, sign_in_address, { conversation_id }).catch((error) => {
 *       popup.close();
 *       show(error);
 *     });
 *
 * Notes:
 *     - The verifier is handed only to the popup this page opened, and
 *       only when the asking page is on the API's origin
 *     - Run: npx tsx --test src/api/oauthPopup.test.ts
 */

import { apiJson, apiUrl, jsonHeaders, resolveAccess, type AccessSource } from "./access.ts";
import { GENERIC_ERROR_MESSAGE, MotetApiError } from "./errors.ts";

/** What the API's popup page asks its opener, and what the opener answers. */
export const VERIFIER_REQUEST = "motet_oauth_verifier_request";
export const VERIFIER_ANSWER = "motet_oauth_verifier";

function base64Url(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** A random verifier this page keeps: 43 URL-safe characters (32 random bytes). */
export function newVerifier(): string {
  return base64Url(crypto.getRandomValues(new Uint8Array(32)));
}

/** What the ticket stores of a verifier: base64url(SHA-256(verifier)), no padding. */
export async function verifierHash(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

/** Where the ticket for a sign-in is asked for, given the address its popup opens (``…/initiate``). */
export function popupTicketPath(signInAddress: string): string {
  return signInAddress.replace(/\/initiate(\?.*)?$/, "/popup-ticket");
}

/** A ticket lasts a minute; after that nothing can ask for its verifier. */
const TICKET_LIFETIME_MS = 60_000;
const POPUP_WIDTH = 600;
const POPUP_HEIGHT = 700;

/**
 * Open the blank window a sign-in will run in, centered on the screen. Call it inside the click, before any
 * await, or the browser blocks it; ``null`` when the browser blocked it anyway.
 */
export function openPopupWindow(name: string): Window | null {
  const left = Math.max(0, (window.screen.width - POPUP_WIDTH) / 2);
  const top = Math.max(0, (window.screen.height - POPUP_HEIGHT) / 2);
  const popup = window.open(
    "about:blank",
    name,
    `width=${POPUP_WIDTH},height=${POPUP_HEIGHT},left=${left},top=${top},scrollbars=yes,resizable=yes`,
  );
  popup?.focus();
  return popup;
}

/**
 * Start a service's sign-in in ``popup`` as the access's person: ask for a ticket, answer the popup's request
 * for the verifier, and send the popup to ``signInAddress`` (the API path a turn's sign-in request names) with
 * the ticket and ``params``. Throws ``MotetApiError`` when the API refuses the ticket; the caller closes the popup.
 */
export async function signInThroughPopup(
  source: AccessSource,
  popup: Window,
  signInAddress: string,
  params: Record<string, string> = {},
): Promise<void> {
  const access = await resolveAccess(source);
  const verifier = newVerifier();
  const { ticket } = await apiJson<{ ticket?: string }>(access, popupTicketPath(signInAddress), {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ verifier_hash: await verifierHash(verifier) }),
  });
  if (!ticket) throw new MotetApiError({ message: GENERIC_ERROR_MESSAGE, code: "popup_ticket_missing", retryable: true, retryAfterSeconds: null });
  const address = new URL(apiUrl(access, signInAddress), window.location.href);
  const stop = answerVerifierRequest(popup, address.origin, ticket, verifier);
  window.setTimeout(stop, TICKET_LIFETIME_MS);
  for (const [name, value] of Object.entries(params)) address.searchParams.set(name, value);
  address.searchParams.set("ticket", ticket);
  popup.location.href = address.toString();
}

/** The slice of ``window`` the verifier exchange uses (a test passes its own). */
export interface MessageHost {
  addEventListener(type: "message", listener: (event: MessageEvent) => void): void;
  removeEventListener(type: "message", listener: (event: MessageEvent) => void): void;
}

/**
 * Hand ``verifier`` to the popup when its page asks for ``ticket``'s: once, only to ``popup``, and only when
 * the asking page is on ``apiOrigin``. Returns a function that stops listening.
 */
export function answerVerifierRequest(
  popup: Pick<Window, "postMessage">,
  apiOrigin: string,
  ticket: string,
  verifier: string,
  host: MessageHost = window,
): () => void {
  const listener = (event: MessageEvent) => {
    if (event.origin !== apiOrigin || event.source !== popup) return;
    const data = event.data as { type?: string; ticket?: string } | null;
    if (!data || data.type !== VERIFIER_REQUEST || data.ticket !== ticket) return;
    host.removeEventListener("message", listener);
    popup.postMessage({ type: VERIFIER_ANSWER, ticket, verifier }, apiOrigin);
  };
  host.addEventListener("message", listener);
  return () => host.removeEventListener("message", listener);
}
