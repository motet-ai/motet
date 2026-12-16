/**
 * Motet - Motet UI Common - Signed-Out Session
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Session flag and remote logout helpers for the signed-out landing page.
 *     The flag survives an identity-provider redirect so returning users still
 *     see "You've been signed out" instead of a first-visit welcome. The
 *     flag says why: a sign-out the person chose, or one after a time
 *     without activity (``markSignedOut(prefix, "idle")``).
 *
 * Dependencies:
 *     - sessionStorage for the in-tab signed-out flag
 *     - fetch for Motet and identity-provider logout
 *
 * Usage:
 *     markSignedOut("chat_explorer");
 *     logout();
 *     void finishRemoteLogout({ headers, idToken, redirectUri: appLogoutRedirectUri() });
 *
 * Notes:
 *     Call markSignedOut and clear local credentials before finishRemoteLogout.
 *     Do not await remote logout before clearing or the UI looks frozen.
 *     finishRemoteLogout ends the browser's one identity-provider session,
 *     which every tab and app signed in through it shares: call it only for
 *     an explicit sign-out of a single sign-on session. An expired session
 *     signs in again (``authSession``); a service-account token or API key
 *     is cleared locally. Motet's logout needs a live access token: when the
 *     one held has expired (401), the sign-in is renewed once through the
 *     refresh cookie and logout sent with the new token, so the server ends
 *     the sign-in's refresh sessions and clears the cookie.
 */

export const SIGNED_OUT_STORAGE_KEY = "motet_signed_out";

/** sessionStorage key for this app's signed-out flag. */
export function signedOutStorageKey(appPrefix?: string | null): string {
  const prefix = String(appPrefix || "").trim();
  return prefix ? `${prefix}_signed_out` : SIGNED_OUT_STORAGE_KEY;
}

/** Why this tab was signed out: the person chose to, or was idle. */
export type SignedOutReason = "chosen" | "idle";

const IDLE_FLAG = "idle";

/** Record a sign-out in this tab: the person's own, or one after a time without activity. */
export function markSignedOut(appPrefix?: string | null, reason: SignedOutReason = "chosen"): void {
  try {
    sessionStorage.setItem(signedOutStorageKey(appPrefix), reason === "idle" ? IDLE_FLAG : "1");
  } catch {
    // Private mode or disabled storage — copy falls back to welcome.
  }
}

/** Clear the signed-out flag after a successful login. */
export function clearSignedOutFlag(appPrefix?: string | null): void {
  try {
    sessionStorage.removeItem(signedOutStorageKey(appPrefix));
  } catch {
    // ignore
  }
}

/** True when this tab signed out (including after an IdP redirect back). */
export function wasSignedOut(appPrefix?: string | null): boolean {
  return signedOutReason(appPrefix) !== null;
}

/** Why this tab signed out; null when it did not. */
export function signedOutReason(appPrefix?: string | null): SignedOutReason | null {
  try {
    const flag = sessionStorage.getItem(signedOutStorageKey(appPrefix));
    return flag === IDLE_FLAG ? "idle" : flag === "1" ? "chosen" : null;
  } catch {
    return null;
  }
}

/** Current app URL without a trailing slash, for post_logout_redirect_uri. */
export function appLogoutRedirectUri(): string {
  return (
    `${window.location.origin}${window.location.pathname}`.replace(/\/$/, "") ||
    window.location.origin
  );
}

/**
 * Revoke the Motet refresh token and redirect to the identity provider
 * when a logout URL is available. The local session must already be cleared.
 */
export async function finishRemoteLogout(options: {
  headers?: Record<string, string>;
  idToken?: string | null;
  redirectUri: string;
  timeoutMs?: number;
}): Promise<void> {
  const timeoutMs = options.timeoutMs ?? 4000;
  const headers = options.headers || {};
  try {
    if (headers.Authorization) {
      const logout = (auth: Record<string, string>) =>
        fetch("/api/v1/auth/logout", { method: "GET", headers: auth, signal: AbortSignal.timeout(timeoutMs) });
      const answer = await logout(headers);
      if (answer.status === 401) {
        // The access token expired: renew once through the refresh cookie, then sign out with it.
        const renewed = await fetch("/api/v1/auth/refresh", {
          method: "POST",
          credentials: "same-origin",
          signal: AbortSignal.timeout(timeoutMs),
        });
        const token = renewed.ok ? ((await renewed.json()) as { access_token?: string }).access_token : "";
        if (token) await logout({ ...headers, Authorization: `Bearer ${token}` });
      }
    }
  } catch {
    // Local session is already cleared.
  }
  try {
    const logoutParams = new URLSearchParams({
      post_logout_redirect_uri: options.redirectUri,
    });
    if (options.idToken) {
      logoutParams.set("id_token_hint", options.idToken);
    }
    const res = await fetch(
      `/api/v1/auth/identity-provider-logout?${logoutParams.toString()}`,
      { signal: AbortSignal.timeout(timeoutMs) },
    );
    if (!res.ok) {
      return;
    }
    const data = (await res.json()) as { url?: string | null };
    if (data.url) {
      window.location.href = data.url;
    }
  } catch {
    // Stay on the signed-out page if IdP logout is unavailable.
  }
}
