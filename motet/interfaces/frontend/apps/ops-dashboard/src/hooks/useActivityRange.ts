/**
 * Motet - Ops Dashboard - Activity Range Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     The time range Activity's tabs share, read from the URL
 *     (../api/activityRange.ts) and set by the picker in the tab bar.
 *     ``rangeId`` goes in a page's query key; ``resolve`` gives the bounds
 *     as of the moment a page fetches, so a preset follows the clock on
 *     every poll and refetch without dropping what a page has loaded.
 *
 * Usage:
 *     const { range, rangeId, resolve } = useActivityRange();
 *     useQuery({ queryKey: ["runs", rangeId], queryFn: () => fetchRuns(resolve()) });
 */
import { useCallback, useMemo } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { RANGE_PARAMS, activityRange, rangeFallback, rangeId, type RangeKey } from "../api/activityRange";
import { tabPathOf } from "../layout/navModel";

export function useActivityRange(fallback?: RangeKey) {
  const [params, setParams] = useSearchParams();
  const { pathname } = useLocation();
  const base = fallback ?? rangeFallback(tabPathOf(pathname));
  const resolve = useCallback(() => activityRange(params, Date.now(), base), [params, base]);
  const range = useMemo(() => resolve(), [resolve]);
  const setRange = useCallback(
    (key: RangeKey) => {
      setParams(
        (current) => {
          const next = new URLSearchParams(current);
          for (const name of RANGE_PARAMS) next.delete(name);
          next.set("range", key);
          return next;
        },
        { replace: true },
      );
    },
    [setParams],
  );
  return { range, rangeId: rangeId(range), resolve, setRange };
}
