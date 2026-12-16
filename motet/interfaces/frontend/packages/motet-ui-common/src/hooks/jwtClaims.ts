/**
 * Motet - Motet UI Common - JWT Claims
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Reads a JWT's payload in the browser, without verifying it, for
 *     display and for choosing what to send (identity keys, the tab's
 *     organization). The API verifies every token it receives.
 *
 * Dependencies:
 *     - Browser atob
 *
 * Usage:
 *     const claims = decodeJwtPayload(jwt); // null when it is not a JWT
 */

/** The JWT's payload claims, or null when ``jwt`` is not a readable JWT. */
export function decodeJwtPayload(jwt: string): Record<string, unknown> | null {
  try {
    const parts = jwt.split(".");
    if (parts.length !== 3) return null;
    const payloadPart = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = payloadPart + "=".repeat((4 - (payloadPart.length % 4)) % 4);
    const payload = JSON.parse(atob(padded));
    return payload && typeof payload === "object" ? (payload as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}
