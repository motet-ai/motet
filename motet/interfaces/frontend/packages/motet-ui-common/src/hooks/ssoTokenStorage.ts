/**
 * Motet - Motet UI Common - SSO Token Storage
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     localStorage keys for SSO JWTs under a prefix. Every key is
 *     ``{prefix}_jwt_token`` / ``_access_token`` / ``_id_token``. Chat
 *     Explorer and Manage share one sign-in under ``motet``
 *     (``SSO_TOKEN_PREFIX``); the organization is per tab.
 *
 * Dependencies:
 *     - Browser localStorage
 *
 * Usage:
 *     const keys = ssoTokenKeys("chat_explorer");
 *     writeSsoTokens("chat_explorer", { access, jwt: access, id });
 *     const token = preferredSsoAccessToken(readSsoTokens("chat_explorer"));
 *
 * Notes:
 *     The sign-in callback page writes the keys of the prefix the sign-in
 *     named (the login route takes it from ``storage_prefix``, else
 *     ``motet`` for a redirect to either app). Refresh and Logout act on
 *     that prefix. A prefix that is not ``[a-z][a-z0-9_]{0,63}`` throws.
 */

export type SsoTokenKeys = {
  jwt: string;
  access: string;
  id: string;
};

export type SsoTokens = {
  jwt: string;
  access: string;
  id: string;
};

const PREFIX_RE = /^[a-z][a-z0-9_]{0,63}$/;

/** localStorage keys for this app's SSO tokens. */
export function ssoTokenKeys(prefix: string): SsoTokenKeys {
  if (!PREFIX_RE.test(prefix)) {
    throw new Error(`Invalid SSO token storage prefix: ${JSON.stringify(prefix)}`);
  }
  return {
    jwt: `${prefix}_jwt_token`,
    access: `${prefix}_access_token`,
    id: `${prefix}_id_token`,
  };
}

function readKey(key: string): string {
  try {
    return (localStorage.getItem(key) || "").trim();
  } catch {
    return "";
  }
}

function writeKey(key: string, value: string): void {
  try {
    if (value) {
      localStorage.setItem(key, value);
    } else {
      localStorage.removeItem(key);
    }
  } catch {
    // Private mode or quota — ignore.
  }
}

export function preferredSsoAccessToken(tokens: SsoTokens): string {
  if (tokens.access.length > 20) return tokens.access;
  if (tokens.jwt.length > 20) return tokens.jwt;
  return "";
}

export function writeSsoTokens(prefix: string, tokens: Partial<SsoTokens>): void {
  const keys = ssoTokenKeys(prefix);
  if (tokens.jwt !== undefined) writeKey(keys.jwt, tokens.jwt.trim());
  if (tokens.access !== undefined) writeKey(keys.access, tokens.access.trim());
  if (tokens.id !== undefined) writeKey(keys.id, tokens.id.trim());
}

export function clearSsoTokens(prefix: string): void {
  writeSsoTokens(prefix, { jwt: "", access: "", id: "" });
}

/** Read this app's tokens. */
export function readSsoTokens(prefix: string): SsoTokens {
  const keys = ssoTokenKeys(prefix);
  return {
    jwt: readKey(keys.jwt),
    access: readKey(keys.access),
    id: readKey(keys.id),
  };
}
