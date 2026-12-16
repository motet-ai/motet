/**
 * Motet - Chat Explorer - Narrow Viewport Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-18
 *
 * Description:
 *     Whether the window is narrower than a tablet (NARROW_QUERY), kept
 *     current as it resizes. Chat Explorer lays out for a phone below it:
 *     the side panels start collapsed and open over the thread.
 *
 * Dependencies:
 *     - React: useState / useEffect
 *     - window.matchMedia
 *
 * Usage:
 *     const narrow = useNarrowViewport();
 *     const [collapsed, setCollapsed] = useState(isNarrowViewport);
 *
 * Notes:
 *     - isNarrowViewport reads the query once, for initial state.
 */
import { useEffect, useState } from "react";

export const NARROW_QUERY = "(max-width: 767px)";

export function isNarrowViewport(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(NARROW_QUERY).matches;
}

export function useNarrowViewport(): boolean {
  const [narrow, setNarrow] = useState<boolean>(isNarrowViewport);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const query = window.matchMedia(NARROW_QUERY);
    const onChange = () => setNarrow(query.matches);
    onChange();
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  return narrow;
}
