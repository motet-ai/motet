/**
 * Motet - Chat Explorer - localStorage Keys
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-09-28
 *
 * Description:
 *     The Chat Explorer localStorage key prefix (chat_explorer_*) and a helper
 *     that builds a key from a suffix.
 *
 * Dependencies:
 *     - None
 *
 * Usage:
 *     import { STORAGE_PREFIX, storageKey } from "./storageKeys";
 *     localStorage.getItem(storageKey("dark_mode"));
 */

/** Chat Explorer localStorage key prefix. */
export const STORAGE_PREFIX = "chat_explorer";

/** Build a Chat Explorer storage key from a suffix (e.g. "auth"). */
export function storageKey(suffix: string): string {
  return `${STORAGE_PREFIX}_${suffix}`;
}
