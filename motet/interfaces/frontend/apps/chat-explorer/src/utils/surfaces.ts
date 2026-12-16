/**
 * Motet - Chat Explorer - Surfaces
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     A surface is the channel a conversation came from (Chat Explorer's own
 *     ``demo_chat``, the CLI, the OpenAI-compatible API…); the conversation
 *     list shows one surface's chats. ``allowedSurfaces`` is the agent's
 *     allow-list held to the catalog (the whole catalog without one);
 *     ``fallbackSurface`` is where the list goes when the agent may not use
 *     the current surface. ``surfaceOptions`` builds the list's
 *     "Chats from" choices for an agent: the surfaces catalog, held to the
 *     agent's allow-list, the current one kept visible. ``surfaceFilterShown``
 *     decides when the list shows that choice: with Motet Settings' "Show
 *     other channels" on, or while the list is on a surface other than
 *     Chat Explorer's, so the person can see where they are and go back.
 *
 * Dependencies:
 *     - ./storageKeys: chat_explorer_* key prefix
 *
 * Usage:
 *     const options = surfaceOptions(availableSurfaces, agent?.allowed_surface_ids, selectedSurfaceId);
 *     const next = fallbackSurface(availableSurfaces, agent?.allowed_surface_ids, selectedSurfaceId);
 *     const shown = surfaceFilterShown(readShowSurfaces(), selectedSurfaceId);
 *
 * Notes:
 *     - "Show other channels" is per browser (``chat_explorer_show_surfaces``), off by default.
 */

import { storageKey } from "./storageKeys";

/** The surface Chat Explorer stamps on its own chats. */
export const DEFAULT_SURFACE_ID = "demo_chat";

export type SurfaceInfo = { id: string; display_name?: string };
export type SurfaceOption = { value: string; label: string };

/** A surface by name: its display name, else its id. */
export function surfaceLabel(s: SurfaceInfo): string {
  return String(s.display_name || "").trim() || s.id;
}

/** The catalog's surfaces an agent may use: all of them without an allow-list. */
export function allowedSurfaces(catalog: SurfaceInfo[], allowed: string[] | null | undefined): SurfaceInfo[] {
  return allowed == null || allowed.length === 0 ? catalog : catalog.filter((s) => allowed.includes(s.id));
}

/**
 * Where the list goes when the agent may not use ``current``: Chat
 * Explorer's own surface when allowed, else the first allowed one; null to
 * stay (it is allowed, the catalog is not read yet, or nothing is allowed).
 */
export function fallbackSurface(
  catalog: SurfaceInfo[],
  allowed: string[] | null | undefined,
  current: string,
): string | null {
  if (catalog.length === 0) return null;
  const ids = allowedSurfaces(catalog, allowed).map((s) => s.id);
  const here = current.trim() || DEFAULT_SURFACE_ID;
  if (ids.includes(here)) return null;
  if (ids.includes(DEFAULT_SURFACE_ID)) return DEFAULT_SURFACE_ID;
  return ids[0] ?? null;
}

/**
 * The surfaces an agent's chats can come from: the catalog, held to the
 * agent's allow-list when it has one. The current surface stays listed even
 * when it is outside, and Chat Explorer's own is there when nothing else is.
 */
export function surfaceOptions(
  catalog: SurfaceInfo[],
  allowed: string[] | null | undefined,
  current: string,
): SurfaceOption[] {
  const options = allowedSurfaces(catalog, allowed).map((s) => ({ value: s.id, label: surfaceLabel(s) }));
  const here = current.trim() || DEFAULT_SURFACE_ID;
  if (!options.some((o) => o.value === here)) options.unshift({ value: here, label: here });
  return options;
}

/** The list shows "Chats from" when the setting is on, or while it is on another surface. */
export function surfaceFilterShown(showSurfaces: boolean, current: string): boolean {
  return showSurfaces || (current.trim() || DEFAULT_SURFACE_ID) !== DEFAULT_SURFACE_ID;
}

export function readShowSurfaces(): boolean {
  try {
    return localStorage.getItem(storageKey("show_surfaces")) === "true";
  } catch {
    return false;
  }
}

export function writeShowSurfaces(show: boolean): void {
  try {
    localStorage.setItem(storageKey("show_surfaces"), show ? "true" : "false");
  } catch {
    // Storage blocked: the setting lasts for this page only.
  }
}
