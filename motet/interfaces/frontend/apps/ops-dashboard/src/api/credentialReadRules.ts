/**
 * Motet - Ops Dashboard - Credential Read Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-13
 *
 * Description:
 *     How Audit's "Credential reads" view reads and filters its rows. A
 *     use of a person's lockbox entry is a row of type
 *     ``credential_read:lockbox:<entry>`` whose detail names the entry, its
 *     kind, what used it and which entry it was (this project's own, or
 *     the one for all projects); a bundle's read of a vault row is
 *     ``credential_read:<key>``. Neither row carries a value. The filters
 *     turn what an admin types (an entry's id, a server's id) into the
 *     API's parameters.
 *
 * Usage:
 *     entryFilter("github")               // "credential_read:lockbox:github" (the command_type filter)
 *     entryOfFilter(filters.command_type) // "github", to show in the field
 *     usedByFilter("github")              // "mcp:github" (the used_by filter)
 *     credentialRead(row)                 // { what: "github", kind: "token", usedBy: "GitHub server", ... }
 */
export const CREDENTIAL_READ_PREFIX = "credential_read:";
export const ENTRY_USE_PREFIX = "credential_read:lockbox:";

/** The command type filter for one lockbox entry; undefined for an empty field. */
export function entryFilter(entry: string): string | undefined {
  const id = entry.trim();
  return id ? `${ENTRY_USE_PREFIX}${id}` : undefined;
}

/** The entry a command type filter names, for the field; empty when it names none. */
export function entryOfFilter(commandType?: string): string {
  return commandType?.startsWith(ENTRY_USE_PREFIX) ? commandType.slice(ENTRY_USE_PREFIX.length) : "";
}

/** The ``used_by`` filter for what an admin typed: a server's id, or the use's full name. */
export function usedByFilter(text: string): string | undefined {
  const name = text.trim();
  if (!name) return undefined;
  return name.includes(":") ? name : `mcp:${name}`;
}

export type CredentialRead = {
  /** True for a use of a person's lockbox entry; false for a bundle's read of a vault row. */
  lockbox: boolean;
  /** The entry's id, or the vault row's key. */
  what: string;
  /** ``token`` or ``sign_in``, for a lockbox entry. */
  kind: string;
  /** What used it, in words. */
  usedBy: string;
  /** Which entry it was, in words. */
  scope: string;
};

const SCOPES: Record<string, string> = { organization: "for all projects", project: "the project's own" };
const KINDS: Record<string, string> = { token: "token", sign_in: "sign-in" };

type Row = { command_type?: string | null; detail?: string | null; recorded_by?: string[] };

/** What one credential-read row says, or null for any other row. */
export function credentialRead(row: Row): CredentialRead | null {
  const type = row.command_type ?? "";
  if (!type.startsWith(CREDENTIAL_READ_PREFIX)) return null;
  if (!type.startsWith(ENTRY_USE_PREFIX)) {
    return { lockbox: false, what: type.slice(CREDENTIAL_READ_PREFIX.length), kind: "", usedBy: "a bundle", scope: "" };
  }
  const facts = new Map<string, string>();
  for (const part of (row.detail ?? "").split(/\s+/)) {
    const at = part.indexOf("=");
    if (at > 0) facts.set(part.slice(0, at), part.slice(at + 1));
  }
  const consumer = facts.get("consumer") || (row.recorded_by ?? []).find((side) => side.startsWith("mcp:")) || "";
  return {
    lockbox: true,
    what: facts.get("entry") || type.slice(ENTRY_USE_PREFIX.length),
    kind: KINDS[facts.get("kind") ?? ""] ?? (facts.get("kind") ?? ""),
    usedBy: consumer.startsWith("mcp:") ? `the ${consumer.slice(4)} MCP server` : consumer,
    scope: SCOPES[facts.get("scope") ?? ""] ?? "",
  };
}
