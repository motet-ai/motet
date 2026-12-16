/**
 * Motet - Ops Dashboard - Workspace Account Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-18
 *
 * Description:
 *     What the Workspaces page says of a workspace whose code a person
 *     lets use their Lockbox entries, kept apart from React so it is
 *     unit-tested: the entries by name, and one sentence on what that
 *     means for the workspace's network. Names only: the page never has
 *     who the person is, an account name or a value.
 *
 * Dependencies:
 *     - none
 *
 * Usage:
 *     accountNames(row.accounts)   // ["github"]
 *     accountsNote(["github"])     // "Its code acts as its person on github: ..."
 *     accountsNote(["github"], "triage")   // the same, with a skill workspace's network
 *
 * Notes:
 *     - A row from an older API has no ``accounts``; it reads as none.
 */

/** The entry names of a row, or none. */
export function accountNames(accounts: string[] | undefined | null): string[] {
  return accounts ?? [];
}

/** What it means that a workspace was given these entries, for the column's tooltip. */
export function accountsNote(accounts: string[], skillName?: string | null): string {
  const network = skillName
    ? "Its network is what its skill's policy allows."
    : "Its network is open to the internet through that proxy.";
  return (
    `Its code acts as its person on ${accounts.join(", ")}: the workspace's proxy adds that person's credential to `
    + `requests for the service, and the code never holds it. ${network}`
  );
}
