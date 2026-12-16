/**
 * Motet - Ops Dashboard - Records Refetch Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     A page names the records it shows and the query keys that read them;
 *     when the shell's records feed says one changed, those queries are
 *     invalidated (refetched if shown). ``every(ms)`` is the page's poll:
 *     ``RECORDS_FALLBACK_MS`` while the feed is live, ``ms`` otherwise.
 *
 * Usage:
 *     const { every } = useRecordsRefetch(["runs"], [["audit-tasks"]]);
 *     useQuery({ queryKey: ["audit-tasks", ...], queryFn, refetchInterval: every(10_000) });
 *
 * Notes:
 *     - Keys are prefixes (React Query's default matching), so one key
 *       covers every filter and range of a page's list.
 */
import { useCallback, useRef } from "react";
import { useQueryClient, type QueryKey } from "@tanstack/react-query";
import { pollEvery, useRecordsChanged } from "@motet/ui-common";

export function useRecordsRefetch(records: readonly string[], queryKeys: readonly QueryKey[]) {
  const queryClient = useQueryClient();
  const keys = useRef(queryKeys);
  keys.current = queryKeys;
  const { live } = useRecordsChanged(records, () => {
    for (const queryKey of keys.current) void queryClient.invalidateQueries({ queryKey });
  });
  const every = useCallback((ms: number | false) => pollEvery(live, ms), [live]);
  return { live, every };
}
