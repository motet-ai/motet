/**
 * Motet - Chat Explorer - Send to support wording
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What Send to support's confirmation says is shared: how many turns and
 *     files the organization's admins will be able to read, that it is a
 *     snapshot, that each read is recorded and that the person can withdraw
 *     it. The calls and the choice's turns and files are ``@motet/client``'s
 *     (``previewSupport``, ``shareWithSupport``, ``sharedTurns``,
 *     ``sharableFiles``).
 *
 * Dependencies:
 *     - none
 *
 * Usage:
 *     shareSummary(turns.length, fileIds.length)  // "Your organization's admins will be able to read 2 turns …"
 */

/** What the confirmation says is shared, in words. */
export function shareSummary(turnCount: number, fileCount: number): string {
  const turns = turnCount === 1 ? "1 turn" : `${turnCount} turns`;
  const files = fileCount === 0 ? "no files" : fileCount === 1 ? "1 file" : `${fileCount} files`;
  return (
    `Your organization's admins will be able to read ${turns} of this conversation and ${files}, exactly as they ` +
    "are now: later turns are not added. One admin picks it up, and each time they read it is recorded. " +
    "You can withdraw it at any time; it ends after 30 days."
  );
}
